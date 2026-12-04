#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Adversarial controls for the repository process-execution boundary."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import ctypes
import errno
import gc
import os
import signal
import sys
import tempfile
import time
import unittest
import warnings
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from scripts.lib import safe_subprocess
from scripts.lib.safe_subprocess import (
    MAX_ARG_BYTES,
    CommandFailed,
    CommandOutputLimitExceeded,
    CommandResult,
    CommandTimedOut,
    CommandValidationError,
    executable_argument,
    resolve_executable,
    run,
    run_async,
    signal_process_group,
    terminate_windows_process_tree,
)

PYTHON = str(Path(sys.executable).resolve(strict=True))
ALLOW_PYTHON = (PYTHON,)
STREAM_PAUSE_BYTES = 2 * 65_536 + 1  # asyncio pauses above twice its default reader limit.
_LIMIT_PROBE = safe_subprocess._MAX_CLEANUP_CANCELLATIONS + 1  # one cancellation past the limit.


@contextlib.contextmanager
def _hold_capture(*, release_on_pause: bool) -> Iterator[asyncio.Event]:
    """Let the stream hit backpressure before the capture task can consume it."""
    paused = asyncio.Event()
    blocked = asyncio.Event()
    feed_data = asyncio.StreamReader.feed_data
    read_bounded = safe_subprocess._read_bounded
    received = 0

    def count_data(reader: asyncio.StreamReader, data: bytes) -> None:
        """Signal after stdout has filled the reader buffer."""
        nonlocal received
        feed_data(reader, data)
        received += len(data)
        if received >= STREAM_PAUSE_BYTES:
            paused.set()

    async def hold(reader: asyncio.StreamReader, *args: Any) -> None:
        """Resume the original reader at backpressure or keep it blocked until timeout."""
        await (paused if release_on_pause else blocked).wait()
        await read_bounded(reader, *args)

    with (
        mock.patch.object(asyncio.StreamReader, "feed_data", count_data),
        mock.patch.object(safe_subprocess, "_read_bounded", hold),
    ):
        yield paused


@contextlib.contextmanager
def _capture_unraisable() -> Iterator[mock.Mock]:
    """Turn resource warnings into hook calls and collect while the hook is installed."""
    gc.collect()
    with warnings.catch_warnings(), mock.patch.object(sys, "unraisablehook") as hook:
        warnings.simplefilter("error", ResourceWarning)
        try:
            yield hook
        finally:
            gc.collect()


def _procfs_state(pid: int) -> str | None:
    """Return the procfs state letter of pid, or None once its stat file is gone.

    A process reaped while its stat file is read raises ESRCH (ProcessLookupError) rather than
    FileNotFoundError, so both mean the process has vanished. Without procfs the read raises
    FileNotFoundError as well.
    """
    try:
        status = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return status.rsplit(")", 1)[1].split()[0]


_WINDOWS_WAIT_TIMEOUT = 0x102  # winbase.h WAIT_TIMEOUT: the process has not exited.


def _windows_process_running(pid: int) -> bool:
    """Report whether process `pid` still runs, without signalling it; Windows only."""
    if sys.platform != "win32":
        raise OSError(errno.ENOSYS, "Windows process probe requires Windows")
    kernel32 = safe_subprocess._kernel32()
    kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel32.WaitForSingleObject(handle, 0) == _WINDOWS_WAIT_TIMEOUT)
    finally:
        safe_subprocess._close_handle(kernel32, handle)


def _process_stopped(pid: int) -> bool:
    """Detect a vanished process or, where procfs is available, a zombie.

    On Windows the probe is ``OpenProcess`` plus ``WaitForSingleObject``: ``os.kill(pid, 0)``
    would call ``TerminateProcess`` there and kill the process it probes.
    """
    if os.name == "nt":
        return not _windows_process_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    if not Path("/proc/self/stat").is_file():
        return False
    return _procfs_state(pid) in (None, "Z")


def _kill_published_leader_group(pid_file: Path) -> None:
    """Test clean-up: SIGKILL the group of the leader that `pid_file` names, POSIX only."""
    if sys.platform == "win32":
        return
    if not pid_file.exists():
        return
    signal_process_group(int(pid_file.read_text().split()[0]), signal.SIGKILL)


def _kill_process(pid: int) -> None:
    """Test clean-up: end one process; ``SIGTERM`` is ``TerminateProcess`` on Windows."""
    with contextlib.suppress(ProcessLookupError):
        if sys.platform == "win32":
            os.kill(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGKILL)


def _clean_exit_child_source(pid_file: Path) -> str:
    """Return a child program that starts a stdio-detached descendant, then exits 0.

    The descendant shares the child's process group, publishes its pid in pid_file through an
    atomic rename and sleeps 30 s. The child waits for pid_file, so the captured pipes reach end
    of file and the run finishes cleanly while the descendant still runs.
    """
    descendant = (
        "import os, pathlib, sys, time; "
        "pids = pathlib.Path(sys.argv[1]); pending = pids.with_suffix('.pending'); "
        "pending.write_text(str(os.getpid())); "
        "pending.replace(pids); time.sleep(30)"
    )
    return "\n".join(
        [
            "import pathlib, subprocess, sys, time",
            "devnull = subprocess.DEVNULL",
            f"subprocess.Popen([sys.executable, '-c', {descendant!r}, {str(pid_file)!r}],",
            "                 stdin=devnull, stdout=devnull, stderr=devnull)",
            "for _ in range(1000):",
            f"    if pathlib.Path({str(pid_file)!r}).exists():",
            "        break",
            "    time.sleep(0.01)",
        ]
    )


def _sigterm_resistant_tree_source(pid_file: Path) -> str:
    """Return a child program whose descendant ignores SIGTERM and publishes both pids.

    The leader starts the descendant and sleeps 30 s; the descendant writes its parent and own pid
    to `pid_file` through an atomic rename.
    """
    descendant = (
        "import os, pathlib, signal, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pids = pathlib.Path(sys.argv[1]); pending = pids.with_suffix('.pending'); "
        "pending.write_text(f'{os.getppid()} {os.getpid()}'); "
        "pending.replace(pids); time.sleep(30)"
    )
    return (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}, {str(pid_file)!r}]); "
        "time.sleep(30)"
    )


def _stdout_holding_tree_source(pid_file: Path) -> str:
    """Return a child program that exits while its descendant keeps the captured stdout open.

    The leader exits 0 once `pid_file` appears, so the run cannot finish on its own.
    """
    descendant = (
        "import os, pathlib, sys, time; "
        "pids = pathlib.Path(sys.argv[1]); pending = pids.with_suffix('.pending'); "
        "pending.write_text(f'{os.getppid()} {os.getpid()}'); "
        "pending.replace(pids); time.sleep(30)"
    )
    return "\n".join(
        [
            "import pathlib, subprocess, sys, time",
            f"subprocess.Popen([sys.executable, '-c', {descendant!r}, {str(pid_file)!r}],",
            "                 stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL)",
            "for _ in range(1000):",
            f"    if pathlib.Path({str(pid_file)!r}).exists():",
            "        break",
            "    time.sleep(0.01)",
        ]
    )


class ProcessStateHelperTests(unittest.TestCase):
    """The procfs polling helpers count a process reaped during the stat read as gone."""

    def test_reaped_during_stat_read_counts_as_stopped(self) -> None:
        """os.kill still finds the pid, then the stat read raises ESRCH: the process is gone."""
        reaped = ProcessLookupError(errno.ESRCH, "No such process")
        with (
            mock.patch.object(os, "kill") as kill,
            mock.patch.object(Path, "is_file", return_value=True),
            mock.patch.object(Path, "read_text", side_effect=reaped),
        ):
            self.assertIsNone(_procfs_state(4242))
            self.assertTrue(_process_stopped(4242))
        kill.assert_called_once_with(4242, 0)

    def test_missing_stat_file_counts_as_stopped(self) -> None:
        """A stat file that is already gone means the process is gone."""
        with (
            mock.patch.object(os, "kill"),
            mock.patch.object(Path, "is_file", return_value=True),
            mock.patch.object(Path, "read_text", side_effect=FileNotFoundError),
        ):
            self.assertIsNone(_procfs_state(4242))
            self.assertTrue(_process_stopped(4242))

    def test_state_letter_follows_the_last_parenthesis(self) -> None:
        """A command name holding ') ' does not shift the state field."""
        with (
            mock.patch.object(os, "kill"),
            mock.patch.object(Path, "is_file", return_value=True),
            mock.patch.object(Path, "read_text", return_value="4242 (odd) name) Z 1 4242 4242"),
        ):
            self.assertEqual(_procfs_state(4242), "Z")
            self.assertTrue(_process_stopped(4242))
        with (
            mock.patch.object(os, "kill"),
            mock.patch.object(Path, "is_file", return_value=True),
            mock.patch.object(Path, "read_text", return_value="4242 (odd) name) S 1 4242 4242"),
        ):
            self.assertEqual(_procfs_state(4242), "S")
            self.assertFalse(_process_stopped(4242))

    @unittest.skipUnless(Path("/proc/self/stat").is_file(), "a live procfs read needs procfs")
    def test_live_process_is_not_stopped(self) -> None:
        """The running test process reads as a live, non-zombie state."""
        self.assertNotIn(_procfs_state(os.getpid()), (None, "Z"))
        self.assertFalse(_process_stopped(os.getpid()))


class SafeSubprocessTests(unittest.TestCase):
    def python(self, source: str, **kwargs: Any) -> CommandResult:
        return cast(
            CommandResult,
            run([PYTHON, "-c", source], allowed_executables=ALLOW_PYTHON, **kwargs),
        )

    def test_text_and_binary_capture_are_distinct(self) -> None:
        binary = self.python("import sys; sys.stdout.buffer.write(b'\\xffok')", capture_output=True)
        self.assertEqual(binary.stdout, b"\xffok")
        text = self.python("print('ok')", capture_output=True, text=True)
        self.assertEqual(text.stdout, "ok\n")
        self.assertEqual(text.stderr, "")

    def test_uncaptured_streams_use_typed_empty_values(self) -> None:
        binary = self.python("pass")
        self.assertEqual(binary.stdout, b"")
        self.assertEqual(binary.stderr, b"")
        text = self.python("pass", text=True)
        self.assertEqual(text.stdout, "")
        self.assertEqual(text.stderr, "")

    def test_cwd_and_replacement_environment_are_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = self.python(
                "import os; from pathlib import Path; print(Path.cwd().name, os.environ['ONLY'])",
                cwd=temporary,
                env={"ONLY": "fixture"},
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.stdout, f"{Path(temporary).name} fixture\n")

    def test_check_preserves_the_result(self) -> None:
        with self.assertRaises(CommandFailed) as raised:
            self.python(
                "import sys; print('bad', file=sys.stderr); raise SystemExit(7)",
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(raised.exception.result.returncode, 7)
        self.assertEqual(raised.exception.result.stderr, "bad\n")

    def test_stdin_is_closed_unless_bounded_input_is_supplied(self) -> None:
        result = self.python(
            "import sys; sys.stdout.write(sys.stdin.read())",
            input_data="payload",
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "payload")

    def test_asyncio_timeouts_use_the_asyncio_exception(self) -> None:
        """Reject timeout handlers that miss asyncio.TimeoutError on Python 3.10."""
        source = Path(safe_subprocess.__file__).read_text(encoding="utf-8")
        bare_timeouts: list[int] = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ExceptHandler) and node.type is not None:
                exception_types = [node.type]
            elif isinstance(node, ast.Call) and ast.unparse(node.func) == "contextlib.suppress":
                exception_types = node.args
            else:
                continue
            bare_timeouts.extend(
                name.lineno
                for exception_type in exception_types
                for name in ast.walk(exception_type)
                if isinstance(name, ast.Name) and name.id == "TimeoutError"
            )
        self.assertEqual(sorted(bare_timeouts), [], "bare TimeoutError handlers by line")

    @unittest.skipUnless(os.name == "posix", "process-group assertion requires POSIX signals")
    def test_timeout_waits_for_stdin_held_by_descendant(self) -> None:
        """Time out if a descendant holds unread stdin after the direct child exits."""
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "processes.pid"
            source = (
                "import os, pathlib, subprocess, sys; "
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                f"pathlib.Path({str(pid_file)!r}).write_text(f'{{os.getpid()}} {{child.pid}}')"
            )
            try:
                # With a 64 KiB pipe, drain() returns with 32 KiB still buffered.
                with self.assertRaises(CommandTimedOut):
                    self.python(
                        source,
                        capture_output=False,
                        input_data=b"x" * (96 * 1024),
                        timeout_seconds=2,
                    )
                _, child_pid = map(int, pid_file.read_text().split())
                for _ in range(100):
                    if _process_stopped(child_pid):
                        break
                    time.sleep(0.05)
                else:
                    self.fail(f"descendant {child_pid} survived stdin timeout")
            finally:
                if pid_file.exists():
                    leader_pid = int(pid_file.read_text().split()[0])
                    signal_process_group(leader_pid, signal.SIGKILL)

    @unittest.skipIf(os.name == "nt", "symbolic links need privileges on Windows")
    def test_symlink_keeps_the_invoked_name_as_argv0(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            link = Path(temporary) / "renamed-python"
            link.symlink_to(PYTHON)
            result = run(
                [str(link), "-c", "import sys; print(sys.orig_argv[0])"],
                allowed_executables=(str(link),),
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.stdout.strip(), str(link))

    @unittest.skipIf(os.name == "nt", "symbolic links need privileges on Windows")
    def test_launch_path_keeps_the_links_the_caller_named(self) -> None:
        """The file is launched by the named path, not its resolution, absolute or on PATH."""
        with tempfile.TemporaryDirectory() as temporary:
            real, links = Path(temporary) / "real", Path(temporary) / "links"
            real.mkdir()
            links.mkdir()
            links.chmod(0o755)
            script = real / "tool"
            # A script's interpreter receives the path the kernel executed as $0.
            script.write_text("#!/bin/sh\nprintf '%s' \"$0\"\n", encoding="utf-8")
            script.chmod(0o755)
            link = links / "tool"
            link.symlink_to(script)
            absolute = run([str(link)], allowed_executables=(str(link),), capture_output=True)
            bare = run(
                ["tool"],
                allowed_executables=("tool",),
                env={"PATH": str(links)},
                capture_output=True,
            )
        self.assertEqual(absolute.stdout, os.fsencode(link))
        self.assertEqual(bare.stdout, os.fsencode(link))
        self.assertEqual(absolute.argv[0], str(link))

    @unittest.skipIf(os.name == "nt", "a Windows venv copies its interpreter, it does not link it")
    def test_venv_interpreter_link_keeps_its_venv(self) -> None:
        """A venv's python link runs with the venv's prefix (macOS lost it in #3386)."""
        with tempfile.TemporaryDirectory() as temporary:
            venv = Path(temporary) / "venv"
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").write_text(
                f"home = {Path(PYTHON).parent}\ninclude-system-site-packages = false\n",
                encoding="utf-8",
            )
            interpreter = venv / "bin" / "python"
            interpreter.symlink_to(PYTHON)
            result = run(
                [str(interpreter), "-I", "-c", "import sys; print(sys.prefix)"],
                allowed_executables=(str(interpreter),),
                capture_output=True,
                text=True,
            )
            self.assertEqual(Path(result.stdout.strip()).resolve(), venv.resolve())

    def test_argv_is_read_once(self) -> None:
        class Flipping(Sequence[str]):
            """argv whose first entry changes after it has been read once."""

            def __init__(self, items: list[str]) -> None:
                self.items, self.reads = items, 0

            def __len__(self) -> int:
                return len(self.items)

            def __getitem__(self, index: int) -> str:  # type: ignore[override]
                if index == 0:
                    self.reads += 1
                    if self.reads > 1:
                        return "swapped-name"
                return self.items[index]

        result = run(
            Flipping([PYTHON, "-c", "import sys; print(sys.orig_argv[0])"]),
            allowed_executables=ALLOW_PYTHON,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stdout.strip(), PYTHON)

    def test_unallowlisted_relative_and_nul_arguments_are_rejected(self) -> None:
        with self.assertRaises(CommandValidationError):
            run([PYTHON, "-V"], allowed_executables=("definitely-not-python",))
        with self.assertRaises(CommandValidationError):
            run(["../python", "-V"], allowed_executables=("python",))
        with self.assertRaises(CommandValidationError):
            self.python("print('ok')", env={"BAD\0KEY": "x"})
        with self.assertRaises(CommandValidationError):
            run([PYTHON, "x\0y"], allowed_executables=ALLOW_PYTHON)
        with self.assertRaises(CommandValidationError):
            run([PYTHON, "x" * (MAX_ARG_BYTES + 1)], allowed_executables=ALLOW_PYTHON)

    def test_executable_argument_resolves_relative_paths_only(self) -> None:
        root = Path(PYTHON).parent
        # Positive: a path with a directory part becomes absolute under `root`,
        # and run() then accepts it where the relative form is refused.
        relative = Path(PYTHON).relative_to(root.parent).as_posix()
        self.assertIn("/", relative)
        resolved = executable_argument(relative, root.parent)
        self.assertEqual(resolved, str((root.parent / relative).resolve()))
        with self.assertRaises(CommandValidationError):
            run([relative, "-V"], allowed_executables=(relative,))
        self.assertEqual(run([resolved, "-V"], allowed_executables=(resolved,)).returncode, 0)
        # Boundary: a bare name stays for the PATH lookup; an absolute path stays.
        self.assertEqual(executable_argument("vmaf", root), "vmaf")
        self.assertEqual(executable_argument(PYTHON, "/elsewhere"), PYTHON)
        self.assertEqual(executable_argument("./vmaf", root), str((root / "vmaf").resolve()))
        self.assertEqual(
            executable_argument("../vmaf", root), str((root / ".." / "vmaf").resolve())
        )
        # Negative: a NUL byte is refused, as run() refuses it.
        with self.assertRaises(CommandValidationError):
            executable_argument("bin/x\0y", root)

    @unittest.skipUnless(hasattr(os, "symlink"), "symbolic links unavailable")
    @unittest.skipIf(os.name == "nt", "symbolic links need privileges on Windows")
    def test_executable_argument_preserves_symlink_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "vmaf").touch()
            (Path(tmp) / "vmafx").symlink_to("vmaf")
            # The CLI picks vmafx mode from argv0, so the alias must survive.
            self.assertEqual(executable_argument("./vmafx", root=tmp), str(Path(tmp) / "vmafx"))

    def test_resolve_executable_bare_name_and_relative_path(self) -> None:
        """Bare names on PATH and relative paths against root resolve to absolute files."""
        # Bare name on PATH -> absolute path that exists; PATH holds only the running interpreter
        python = Path(PYTHON)
        with mock.patch.dict(os.environ, {"PATH": str(python.parent)}):
            resolved_python = resolve_executable(python.name)
        self.assertEqual(resolved_python, PYTHON)
        self.assertTrue(Path(resolved_python).is_absolute())
        self.assertTrue(Path(resolved_python).is_file())
        self.assertTrue(os.access(resolved_python, os.X_OK))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            tool = bin_dir / "runner"
            tool.touch()
            tool.chmod(0o755)

            # Relative path with a directory part -> resolved against root
            rel_path = Path("bin") / "runner"
            resolved_rel = resolve_executable(rel_path, root=root)
            self.assertEqual(resolved_rel, str(tool.resolve()))

            # Bare name in custom PATH
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                resolved_bare = resolve_executable("runner")
                self.assertEqual(resolved_bare, str(tool.resolve()))

    def test_resolve_executable_missing_name_raises(self) -> None:
        """Missing executable name raises CommandValidationError."""
        with self.assertRaises(CommandValidationError):
            resolve_executable("nonexistent-tool-binary-xyz")

    @unittest.skipIf(os.name == "nt", "POSIX execute permissions are not enforced on Windows")
    def test_resolve_executable_non_executable_file_raises(self) -> None:
        """Existing file without execute permission raises CommandValidationError."""
        with tempfile.TemporaryDirectory() as tmp:
            unexecutable = Path(tmp) / "plain_file.txt"
            unexecutable.touch()
            unexecutable.chmod(0o644)
            with self.assertRaises(CommandValidationError):
                resolve_executable(unexecutable)

    def test_capture_limit_terminates_a_flooding_child(self) -> None:
        with self.assertRaises(CommandOutputLimitExceeded) as raised:
            self.python(
                "import sys, time; sys.stdout.write('x' * 100000); sys.stdout.flush(); time.sleep(30)",
                capture_output=True,
                text=True,
                max_output_bytes=1024,
                timeout_seconds=5,
            )
        captured = raised.exception.stdout
        self.assertIsNotNone(captured)
        assert captured is not None
        self.assertEqual(len(captured), 1024)

    def test_capture_overflow_closes_paused_pipe(self) -> None:
        """Close a paused reader after overflow while retaining exactly the allowed prefix."""
        with (
            _hold_capture(release_on_pause=True) as paused,
            _capture_unraisable() as hook,
            self.assertRaises(CommandOutputLimitExceeded) as raised,
        ):
            self.python(
                "import sys, time; sys.stdout.buffer.write(b'x' * 1048576); time.sleep(30)",
                capture_output=True,
                max_output_bytes=1024,
                timeout_seconds=5,
            )
        self.assertTrue(paused.is_set())
        self.assertEqual(raised.exception.stdout, b"x" * 1024)
        self.assertEqual(raised.exception.stderr, b"")
        hook.assert_not_called()

    def test_timeout_closes_paused_pipe(self) -> None:
        """Close a paused reader when the child has written past backpressure and sleeps."""
        with (
            _hold_capture(release_on_pause=False) as paused,
            _capture_unraisable() as hook,
            self.assertRaises(CommandTimedOut) as raised,
        ):
            self.python(
                "import sys, time; "
                f"sys.stdout.buffer.write(b'x' * {STREAM_PAUSE_BYTES}); "
                "sys.stdout.flush(); time.sleep(30)",
                capture_output=True,
                timeout_seconds=1,
            )
        self.assertTrue(paused.is_set())
        self.assertEqual(raised.exception.stdout, b"")
        hook.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "escaping the process group requires POSIX sessions")
    def test_timeout_closes_pipes_held_by_escaped_descendant(self) -> None:
        """Return promptly and close both read ends while an escaped process holds them open."""
        with tempfile.TemporaryDirectory() as temporary:
            release = Path(temporary) / "release"
            result = Path(temporary) / "closed"
            pending = result.with_suffix(".pending")
            descendant = (
                "import os, pathlib, time\n"
                f"release = pathlib.Path({str(release)!r})\n"
                "for _ in range(1500):\n"
                "    if release.exists():\n"
                "        break\n"
                "    time.sleep(0.01)\n"
                "else:\n"
                "    raise SystemExit(1)\n"
                "closed = []\n"
                "for fd in (1, 2):\n"
                "    try:\n"
                "        os.write(fd, b'x')\n"
                "    except BrokenPipeError:\n"
                "        closed.append(str(fd))\n"
                f"pending = pathlib.Path({str(pending)!r})\n"
                "pending.write_text(' '.join(closed))\n"
                f"pending.replace({str(result)!r})\n"
            )
            source = (
                "import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable, '-c', {descendant!r}], start_new_session=True); "
                "print('escaped', flush=True); time.sleep(30)"
            )
            started = time.monotonic()
            try:
                with self.assertRaises(CommandTimedOut) as raised:
                    self.python(source, capture_output=True, timeout_seconds=1)
                self.assertLess(time.monotonic() - started, 10)
                self.assertEqual(raised.exception.stdout, b"escaped\n")
            finally:
                release.touch()
                deadline = time.monotonic() + 3
                while not result.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            self.assertTrue(result.exists(), "escaped descendant did not report pipe state")
            self.assertEqual(result.read_text(), "1 2")

    def test_timeout_terminates_the_child_and_returns_partial_output(self) -> None:
        started = time.monotonic()
        with self.assertRaises(CommandTimedOut) as raised:
            self.python(
                "import time; print('started', flush=True); time.sleep(30)",
                capture_output=True,
                text=True,
                timeout_seconds=0.2,
            )
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(raised.exception.stdout, "started\n")

    @unittest.skipUnless(os.name == "posix", "process-group assertion requires POSIX signals")
    def test_timeout_terminates_descendants_in_the_same_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "child.pid"
            source = (
                "import pathlib, subprocess, sys, time; "
                "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); "
                "time.sleep(30)"
            )
            with self.assertRaises(CommandTimedOut):
                self.python(source, timeout_seconds=0.3)
            child_pid = int(pid_file.read_text())
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if _procfs_state(child_pid) in (None, "Z"):
                    break
                time.sleep(0.05)
            else:
                self.fail(f"descendant {child_pid} survived process-group timeout")

    @unittest.skipUnless(os.name == "posix", "process-group assertion requires POSIX signals")
    def test_timeout_kills_descendant_after_session_leader_exits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "child.pid"
            source = (
                "import pathlib, subprocess, sys; "
                "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); "
                "print('leader exited', flush=True)"
            )
            with self.assertRaises(CommandTimedOut) as raised:
                self.python(source, capture_output=True, text=True, timeout_seconds=0.3)
            self.assertEqual(raised.exception.stdout, "leader exited\n")
            child_pid = int(pid_file.read_text())
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if _procfs_state(child_pid) in (None, "Z"):
                    break
                time.sleep(0.05)
            else:
                self.fail(f"descendant {child_pid} survived after its session leader exited")


@unittest.skipUnless(
    os.name == "posix" and Path("/proc").is_dir(),
    "process-group cancellation assertion requires procfs and POSIX signals",
)
class SignalTargetTests(unittest.TestCase):
    """The group-signal guard; ``os.killpg`` is a recorder here, so no signal is ever sent."""

    def test_refuses_targets_that_are_not_a_child_group(self) -> None:
        refused: list[object] = [
            0,
            1,
            -1,
            True,
            2.0,
            "5",
            None,
            mock.MagicMock(),
            mock.MagicMock().pid,
        ]
        refused.append(os.getpgrp())
        with mock.patch("os.killpg") as killpg:
            for target in refused:
                with self.subTest(target=repr(target)), self.assertRaises(ValueError):
                    signal_process_group(target, signal.SIGKILL)
        killpg.assert_not_called()

    def test_signals_a_child_group(self) -> None:
        target = os.getpgrp() + 1 if os.getpgrp() > 1 else 2
        with mock.patch("os.killpg") as killpg:
            self.assertTrue(signal_process_group(target, signal.SIGTERM))
        killpg.assert_called_once_with(target, signal.SIGTERM)

    def test_vanished_group_is_reported_not_raised(self) -> None:
        target = os.getpgrp() + 1 if os.getpgrp() > 1 else 2
        with mock.patch("os.killpg", side_effect=ProcessLookupError) as killpg:
            self.assertFalse(signal_process_group(target, signal.SIGKILL))
        killpg.assert_called_once_with(target, signal.SIGKILL)


class SafeSubprocessAsyncTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.name == "posix", "process-group assertion requires POSIX signals")
    async def test_second_cancellation_cannot_interrupt_process_group_cleanup(self) -> None:
        """Kill a SIGTERM-resistant descendant when cancellation arrives during the grace period."""
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "processes.pid"
            source = _sigterm_resistant_tree_source(pid_file)
            task = asyncio.create_task(
                run_async(
                    [PYTHON, "-c", source],
                    allowed_executables=ALLOW_PYTHON,
                    timeout_seconds=30,
                )
            )
            try:
                for _ in range(300):
                    if pid_file.exists():
                        break
                    await asyncio.sleep(0.01)
                else:
                    self.fail("descendant did not publish its process IDs")
                _, child_pid = map(int, pid_file.read_text().split())
                task.cancel()
                await asyncio.sleep(0.2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

                for _ in range(100):
                    if _process_stopped(child_pid):
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail(f"descendant {child_pid} survived repeated cancellation")
            finally:
                _kill_published_leader_group(pid_file)
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    async def test_await_cleanup_orders_group_termination_per_scenario(self) -> None:
        """Pin when ``_await_cleanup`` terminates the group relative to the pipe close."""
        enter_discard_input = "close entered discard_input=True"
        enter_keep_input = "close entered discard_input=False"
        scenarios: tuple[tuple[str, bool, bool, list[str]], ...] = (
            (
                "finished run, no cancellation",
                True,
                False,
                [enter_keep_input, "close finished", "returned"],
            ),
            (
                "finished run, cancelled during close",
                True,
                True,
                [
                    enter_keep_input,
                    "caller cancelled",
                    "close finished",
                    "terminate group",
                    "cancellation propagated",
                ],
            ),
            (
                "unfinished run, no cancellation",
                False,
                False,
                ["terminate group", enter_discard_input, "close finished", "returned"],
            ),
        )
        for name, finished, cancel, expected in scenarios:
            with self.subTest(scenario=name):
                stub = _StubProcessGroupChild()

                async def terminate(process: Any, stub: _StubProcessGroupChild = stub) -> None:
                    stub.call_order.append("terminate group")

                with mock.patch.object(safe_subprocess, "_terminate_process_group", terminate):
                    await _drive_await_cleanup(
                        stub, finished=finished, cancellations=1 if cancel else 0
                    )
                self.assertEqual(stub.call_order, expected)

    async def test_await_cleanup_drains_cleanup_after_cancellation_limit(self) -> None:
        """Hold the cancellation until the cleanup future ends, even past the deferral limit."""
        stub = _StubProcessGroupChild()
        signals: list[tuple[object, int]] = []

        async def terminate(process: Any) -> None:
            """Record the group termination in the stub's call order."""
            stub.call_order.append("terminate group")

        def record_signal(group: object, selected_signal: int) -> bool:
            """Record the signal instead of sending it to the stub pid."""
            signals.append((group, selected_signal))
            return True

        with (
            mock.patch.object(safe_subprocess, "_terminate_process_group", terminate),
            mock.patch.object(safe_subprocess, "signal_process_group", record_signal),
        ):
            await _drive_await_cleanup(stub, finished=False, cancellations=_LIMIT_PROBE)
        self.assertEqual(
            stub.call_order,
            [
                "terminate group",
                "close entered discard_input=True",
                *["caller cancelled"] * _LIMIT_PROBE,
                "close finished",
                "cancellation propagated",
            ],
        )
        expected_signals: list[tuple[object, int]]
        if sys.platform == "win32":
            expected_signals = []
        else:
            expected_signals = [(4242, signal.SIGKILL)]
        self.assertEqual(signals, expected_signals)

    @unittest.skipUnless(os.name == "posix", "process-group assertion requires POSIX signals")
    async def test_cancellation_limit_reaps_leader_before_propagating(self) -> None:
        """Reap the direct child before ``CancelledError`` escapes past the deferral limit."""
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "processes.pid"
            task = asyncio.create_task(
                run_async(
                    [PYTHON, "-c", _sigterm_resistant_tree_source(pid_file)],
                    allowed_executables=ALLOW_PYTHON,
                    timeout_seconds=30,
                )
            )
            try:
                for _ in range(300):
                    if pid_file.exists():
                        break
                    await asyncio.sleep(0.01)
                else:
                    self.fail("descendant did not publish its process IDs")
                leader_pid, child_pid = map(int, pid_file.read_text().split())
                for _ in range(_LIMIT_PROBE):
                    task.cancel()
                    await asyncio.sleep(0.01)
                with self.assertRaises(asyncio.CancelledError):
                    await task
                # A zombie still answers the probe, so only a reaped leader raises here.
                with self.assertRaises(ProcessLookupError):
                    os.kill(leader_pid, 0)

                for _ in range(100):
                    if _process_stopped(child_pid):
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail(f"descendant {child_pid} survived the cancellation limit")
            finally:
                _kill_published_leader_group(pid_file)
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    async def test_cancellation_terminates_process_group_and_reaps_leader(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "processes.pid"
            source = (
                "import os, pathlib, subprocess, sys, time; "
                "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(f'{{os.getpid()}} {{child.pid}}'); "
                "time.sleep(30)"
            )
            task = asyncio.create_task(
                run_async(
                    [PYTHON, "-c", source],
                    allowed_executables=ALLOW_PYTHON,
                    timeout_seconds=30,
                )
            )
            leader_pid: int | None = None
            child_pid: int | None = None
            try:
                deadline = asyncio.get_running_loop().time() + 3
                while not pid_file.exists() and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.01)
                self.assertTrue(pid_file.exists(), "child did not publish its process IDs")
                leader_pid, child_pid = (int(value) for value in pid_file.read_text().split())

                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

                deadline = asyncio.get_running_loop().time() + 3
                while asyncio.get_running_loop().time() < deadline:
                    leader_exists = Path(f"/proc/{leader_pid}").exists()
                    child_stopped = _procfs_state(child_pid) in (None, "Z")
                    if not leader_exists and child_stopped:
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail(
                        f"cancelled process group survived: leader={leader_pid}, child={child_pid}"
                    )
            finally:
                if leader_pid is not None:
                    signal_process_group(leader_pid, signal.SIGKILL)
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task


class ProcessTreeContainmentTests(unittest.IsolatedAsyncioTestCase):
    """Cancellation ends descendants after the leader exited, on every platform."""

    async def test_cancellation_after_clean_exit_terminates_descendants(self) -> None:
        """End a stdio-detached descendant when cancellation lands after a clean child exit."""
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "descendant.pid"
            source = _clean_exit_child_source(pid_file)
            entered = asyncio.Event()
            release = asyncio.Event()
            recorded: list[bool] = []
            original = safe_subprocess._cleanup_process

            async def wrapper(process: Any, tasks: Any, *, finished: bool) -> None:
                recorded.append(finished)
                entered.set()
                await release.wait()
                await original(process, tasks, finished=finished)

            descendant_pid: int | None = None
            with mock.patch.object(safe_subprocess, "_cleanup_process", wrapper):
                task = asyncio.create_task(
                    run_async(
                        [PYTHON, "-c", source],
                        allowed_executables=ALLOW_PYTHON,
                        timeout_seconds=30,
                    )
                )
                try:
                    await asyncio.wait_for(entered.wait(), timeout=20)
                    self.assertEqual(recorded, [True])
                    descendant_pid = int(pid_file.read_text())
                    task.cancel()
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

                    for _ in range(100):
                        if _process_stopped(descendant_pid):
                            break
                        await asyncio.sleep(0.05)
                    else:
                        self.fail(f"descendant {descendant_pid} survived cancellation")
                finally:
                    if descendant_pid is not None and not _process_stopped(descendant_pid):
                        _kill_process(descendant_pid)
                    release.set()
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task

    async def test_cancellation_after_leader_exit_terminates_descendant_holding_stdout(
        self,
    ) -> None:
        """End a descendant that holds the captured stdout after its leader exited."""
        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "descendant.pid"
            task = asyncio.create_task(
                run_async(
                    [PYTHON, "-c", _stdout_holding_tree_source(pid_file)],
                    allowed_executables=ALLOW_PYTHON,
                    capture_output=True,
                    timeout_seconds=30,
                )
            )
            descendant_pid: int | None = None
            try:
                for _ in range(400):
                    if pid_file.exists():
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail("descendant did not publish its process IDs")
                leader_pid, descendant_pid = map(int, pid_file.read_text().split())
                for _ in range(200):
                    if _process_stopped(leader_pid):
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail(f"leader {leader_pid} did not exit")
                self.assertFalse(task.done())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

                for _ in range(100):
                    if _process_stopped(descendant_pid):
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail(f"descendant {descendant_pid} holding stdout survived cancellation")
            finally:
                if descendant_pid is not None and not _process_stopped(descendant_pid):
                    _kill_process(descendant_pid)
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task


@unittest.skipUnless(os.name == "nt", "job objects exist only on Windows")
class WindowsJobObjectTests(unittest.IsolatedAsyncioTestCase):
    """The Windows job object holds the child, resumes it and stays inert once closed."""

    async def test_contained_child_runs_to_completion(self) -> None:
        """A child started suspended is resumed after the job assignment."""
        result = await run_async(
            [PYTHON, "-c", "print('contained')"],
            allowed_executables=ALLOW_PYTHON,
            capture_output=True,
            text=True,
            timeout_seconds=30,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "contained")

    async def test_terminate_after_close_is_a_noop(self) -> None:
        """A closed job refuses to terminate and tolerates a second close."""
        kernel32 = safe_subprocess._kernel32()
        handle = kernel32.CreateJobObjectW(None, None)
        self.assertTrue(handle)
        job = safe_subprocess._WindowsJob(kernel32, handle)
        job.close()
        self.assertFalse(job.terminate())
        job.close()


class _StubTaskkillProcess:
    def __init__(self, returncode: int = 0) -> None:
        """Record the stub returncode for taskkill simulation."""
        self.returncode = returncode

    async def wait(self) -> int:
        """Return the recorded taskkill exit status."""
        return self.returncode

    def kill(self) -> None:
        """Stub kill invocation on the taskkill process."""


async def _drive_await_cleanup(
    stub: _StubProcessGroupChild, *, finished: bool, cancellations: int
) -> None:
    """Run ``_await_cleanup`` against ``stub`` and record the caller-visible events."""
    stub.close_release.clear()
    task = asyncio.create_task(
        safe_subprocess._await_cleanup(cast(Any, stub), [], finished=finished)
    )
    try:
        await asyncio.wait_for(stub.close_entered.wait(), timeout=2)
        for _ in range(cancellations):
            stub.call_order.append("caller cancelled")
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        stub.close_release.set()
        try:
            await asyncio.wait_for(task, timeout=2)
            stub.call_order.append("returned")
        except asyncio.CancelledError:
            stub.call_order.append("cancellation propagated")
    finally:
        stub.close_release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


class _StubProcessGroupChild:
    def __init__(self, pid: int = 4242) -> None:
        """Record the child PID and initialize call order tracking."""
        self.transport = self
        self.exited = asyncio.Event()
        self._pid = pid
        self.call_order: list[str] = []
        self.close_entered = asyncio.Event()
        self.close_release = asyncio.Event()
        self.close_release.set()
        self.windows_job: Any = None

    async def close(self, *, discard_input: bool) -> None:
        """Record the pipe close, pausing until ``close_release`` is set."""
        self.call_order.append(f"close entered discard_input={discard_input}")
        self.close_entered.set()
        await self.close_release.wait()
        self.call_order.append("close finished")

    def get_pid(self) -> int:
        """Return the process ID reported by the subprocess transport."""
        return self._pid

    def get_returncode(self) -> int | None:
        """Report an exit status once the process has terminated."""
        return 1 if self.exited.is_set() else None

    def terminate(self) -> None:
        """Record terminate invocation in call order."""
        self.call_order.append("terminate")
        self.exited.set()

    def kill(self) -> None:
        """Record kill invocation in call order."""
        self.call_order.append("kill")
        self.exited.set()


class _StubWindowsJob:
    """Stand-in job object that records its termination on the owning stub child."""

    def __init__(self, owner: _StubProcessGroupChild, *, result: bool) -> None:
        """Remember the stub child the job ends and what ``terminate`` reports."""
        self._owner = owner
        self._result = result

    def terminate(self) -> bool:
        """Record the job termination; a successful one takes the leader with it."""
        self._owner.call_order.append("job terminate")
        if self._result:
            self._owner.exited.set()
        return self._result


class _StubSuspendedChild:
    """Stand-in process and transport for the suspended Windows child."""

    def __init__(self) -> None:
        """Create the stub inside a running loop; it stands in for a process and its transport."""
        self.transport = self
        self.exited = asyncio.Event()
        self.windows_job: Any = None
        self.call_order: list[str] = []

    def get_pid(self) -> int:
        """Return the process ID of the suspended child."""
        return 4242

    def kill(self) -> None:
        """Record the kill and mark the child exited."""
        self.call_order.append("kill")
        self.exited.set()

    def close(self) -> None:
        """Record the transport close."""
        self.call_order.append("close")


class WindowsTreeTerminationTests(unittest.TestCase):
    def test_windows_tree_termination_invokes_taskkill_with_exact_argv(self) -> None:
        """Assert that taskkill is invoked with exact PID and flags."""
        stub_proc = _StubTaskkillProcess(returncode=0)
        exec_stub = mock.AsyncMock(return_value=stub_proc)
        with (
            mock.patch(
                "scripts.lib.safe_subprocess.resolve_executable",
                return_value="C:/Windows/System32/taskkill.exe",
            ),
            mock.patch("scripts.lib.safe_subprocess.asyncio.create_subprocess_exec", exec_stub),
        ):
            result = terminate_windows_process_tree(4242)

        self.assertTrue(result)
        exec_stub.assert_called_once()
        self.assertEqual(
            exec_stub.call_args[0],
            ("C:/Windows/System32/taskkill.exe", "/PID", "4242", "/T", "/F"),
        )

    def test_windows_tree_termination_nonzero_exit_status_returns_false(self) -> None:
        """Assert that a non-zero taskkill exit status returns False."""
        stub_proc = _StubTaskkillProcess(returncode=128)
        exec_stub = mock.AsyncMock(return_value=stub_proc)
        with (
            mock.patch(
                "scripts.lib.safe_subprocess.resolve_executable",
                return_value="C:/Windows/System32/taskkill.exe",
            ),
            mock.patch("scripts.lib.safe_subprocess.asyncio.create_subprocess_exec", exec_stub),
        ):
            result = terminate_windows_process_tree(4242)

        self.assertFalse(result)

    def test_windows_tree_termination_missing_taskkill_returns_false_and_starts_nothing(
        self,
    ) -> None:
        """Assert that missing taskkill returns False and starts nothing."""
        exec_stub = mock.AsyncMock()
        with (
            mock.patch(
                "scripts.lib.safe_subprocess.resolve_executable",
                side_effect=CommandValidationError("taskkill is unavailable"),
            ),
            mock.patch("scripts.lib.safe_subprocess.asyncio.create_subprocess_exec", exec_stub),
        ):
            result = terminate_windows_process_tree(4242)

        self.assertFalse(result)
        exec_stub.assert_not_called()

    def test_terminate_windows_process_tree_boundary_validation(self) -> None:
        """Assert that invalid process IDs are rejected and positive PID succeeds."""
        invalid_targets: list[Any] = [0, -1, True, "12"]
        for target in invalid_targets:
            with self.subTest(target=repr(target)), self.assertRaises(CommandValidationError):
                terminate_windows_process_tree(target)

        stub_proc = _StubTaskkillProcess(returncode=0)
        exec_stub = mock.AsyncMock(return_value=stub_proc)
        with (
            mock.patch(
                "scripts.lib.safe_subprocess.resolve_executable",
                return_value="C:/Windows/System32/taskkill.exe",
            ),
            mock.patch("scripts.lib.safe_subprocess.asyncio.create_subprocess_exec", exec_stub),
        ):
            result = terminate_windows_process_tree(1)

        self.assertTrue(result)
        exec_stub.assert_called_once()
        self.assertEqual(
            exec_stub.call_args[0],
            ("C:/Windows/System32/taskkill.exe", "/PID", "1", "/T", "/F"),
        )

    def test_terminate_process_group_windows_terminates_tree_before_direct_child(self) -> None:
        """Assert that process tree is terminated before the direct child."""
        fake = _StubProcessGroupChild(pid=4242)
        recorded_pids: list[int] = []

        async def record_tree_terminate(pid: int) -> bool:
            """Record the tree termination PID and call order."""
            recorded_pids.append(pid)
            fake.call_order.append("tree_terminate")
            return True

        with (
            mock.patch("scripts.lib.safe_subprocess.os.name", "nt"),
            mock.patch(
                "scripts.lib.safe_subprocess._terminate_windows_process_tree",
                side_effect=record_tree_terminate,
            ),
        ):
            asyncio.run(safe_subprocess._terminate_process_group(cast(Any, fake)))

        self.assertEqual(recorded_pids, [4242])
        self.assertIn("terminate", fake.call_order)
        tree_idx = fake.call_order.index("tree_terminate")
        term_idx = fake.call_order.index("terminate")
        self.assertLess(tree_idx, term_idx)

    def _terminate_with_job(self, *, leader_exited: bool, job_result: bool) -> list[str]:
        """Run the Windows termination path against a stub job and return the call order."""
        fake = _StubProcessGroupChild(pid=4242)
        fake.windows_job = _StubWindowsJob(fake, result=job_result)
        if leader_exited:
            fake.exited.set()

        async def record_tree_terminate(pid: int) -> bool:
            """Record the taskkill fallback."""
            fake.call_order.append("tree_terminate")
            return True

        with (
            mock.patch("scripts.lib.safe_subprocess.os.name", "nt"),
            mock.patch(
                "scripts.lib.safe_subprocess._terminate_windows_process_tree",
                side_effect=record_tree_terminate,
            ),
        ):
            asyncio.run(safe_subprocess._terminate_process_group(cast(Any, fake)))
        return fake.call_order

    def test_terminate_process_group_windows_ends_job_after_leader_exit(self) -> None:
        """Assert that the job ends descendants although the leader already exited."""
        order = self._terminate_with_job(leader_exited=True, job_result=True)
        self.assertEqual(order, ["job terminate"])

    def test_terminate_process_group_windows_ends_job_of_running_leader(self) -> None:
        """Assert that a successful job termination needs no taskkill and no direct kill."""
        order = self._terminate_with_job(leader_exited=False, job_result=True)
        self.assertEqual(order, ["job terminate"])

    def test_terminate_process_group_windows_falls_back_to_tree_when_job_fails(self) -> None:
        """Assert that a failed job termination falls back to taskkill, then the direct child."""
        order = self._terminate_with_job(leader_exited=False, job_result=False)
        self.assertEqual(order, ["job terminate", "tree_terminate", "terminate"])


class WindowsSpawnContainmentTests(unittest.TestCase):
    """The Windows launch path holds the child in a job and starts it suspended."""

    def test_contain_windows_child_stores_job(self) -> None:
        """Assert that the contained job is kept on the process and nothing is killed."""
        sentinel = object()

        async def body() -> None:
            """Contain a stub child with a stub job."""
            stub = _StubSuspendedChild()
            with mock.patch.object(
                safe_subprocess._WindowsJob, "contain", mock.Mock(return_value=sentinel)
            ) as contain:
                await safe_subprocess._contain_windows_child(cast(Any, stub))
            self.assertIs(stub.windows_job, sentinel)
            contain.assert_called_once_with(4242)
            self.assertEqual(stub.call_order, [])

        asyncio.run(body())

    def test_contain_windows_child_kills_and_closes_on_failure(self) -> None:
        """Assert that a failed containment kills the suspended child and closes its transport."""

        async def body() -> None:
            """Fail the containment of a stub child."""
            stub = _StubSuspendedChild()
            denied = OSError(errno.EACCES, "denied")
            with (
                mock.patch.object(safe_subprocess._WindowsJob, "contain", side_effect=denied),
                self.assertRaises(OSError),
            ):
                await safe_subprocess._contain_windows_child(cast(Any, stub))
            self.assertEqual(stub.call_order, ["kill", "close"])
            self.assertIsNone(stub.windows_job)

        asyncio.run(body())

    def test_windows_child_starts_suspended_in_new_group(self) -> None:
        """Assert that the Windows launch flags are a new group plus a suspended start."""
        settings = safe_subprocess._RunSettings(False, "strict", False, 1.0, 1024)
        with mock.patch("scripts.lib.safe_subprocess.os.name", "nt"):
            configuration = safe_subprocess._prepare_run_configuration(
                cwd=None,
                environment={},
                input_data=None,
                capture_output=True,
                stdout=None,
                stderr=None,
                stderr_to_stdout=False,
                settings=settings,
                encoding="utf-8",
            )
        kwargs = configuration.process_kwargs
        self.assertEqual(kwargs["creationflags"], 0x00000200 | 0x00000004)
        self.assertNotIn("start_new_session", kwargs)


class DarwinAclTests(unittest.TestCase):
    """Replay native ACL return conventions without requiring a macOS host."""

    def fake_libc(self, tags: Sequence[int]) -> mock.Mock:
        """Supply native-shaped ACL functions and bounded synthetic entry enumeration."""
        libc = mock.Mock()
        position = 0

        def get_entry(_acl: int, _selector: int, entry: Any) -> int:
            """Return entries in order, then the native EINVAL end marker."""
            nonlocal position
            if position == len(tags):
                ctypes.set_errno(errno.EINVAL)
                return -1
            position += 1
            ctypes.cast(entry, ctypes.POINTER(ctypes.c_void_p))[0] = position
            return 0

        def get_tag(_entry: Any, tag: Any) -> int:
            """Write the enumerated tag through the native output pointer."""
            ctypes.cast(tag, ctypes.POINTER(ctypes.c_int))[0] = tags[position - 1]
            return 0

        libc.acl_get_link_np.return_value = 42
        libc.acl_get_entry.side_effect = get_entry
        libc.acl_get_tag_type.side_effect = get_tag
        libc.acl_free.return_value = 0
        self.factory = self.enterContext(mock.patch.object(ctypes, "CDLL", return_value=libc))
        return libc

    def test_missing_acl_is_not_a_grant(self) -> None:
        """ENOENT with a NULL ACL is the native representation of no extended ACL."""
        libc = self.fake_libc([])
        libc.acl_get_link_np.side_effect = lambda *_: ctypes.set_errno(errno.ENOENT)
        self.assertFalse(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
        libc.acl_free.assert_not_called()

    def test_null_acl_errors_fail_closed(self) -> None:
        """Unreadable or unspecified NULL results cannot authorize a directory."""
        libc = self.fake_libc([])
        for error in (errno.EACCES, 0):
            with self.subTest(error=error):
                libc.acl_get_link_np.side_effect = lambda *_, error=error: ctypes.set_errno(error)
                self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
        libc.acl_free.assert_not_called()

    def test_library_or_symbol_unavailable_fails_closed(self) -> None:
        """Library and symbol lookup errors cannot silently bypass ACL inspection."""
        for error in (OSError("planted load error"), AttributeError("acl_get_link_np")):
            with (
                self.subTest(error=error),
                mock.patch.object(ctypes, "CDLL", side_effect=error),
            ):
                self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))

    def test_missing_symbol_fails_closed_before_allocating_acl(self) -> None:
        """An incomplete native ACL interface cannot leave a live allocation behind."""
        libc = self.fake_libc([])
        del libc.acl_get_entry
        self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
        libc.acl_get_link_np.assert_not_called()
        libc.acl_free.assert_not_called()

    def test_empty_and_deny_only_acls_are_not_grants(self) -> None:
        """Zero through exactly the native entry bound of deny entries remain trusted."""
        self.assertEqual(safe_subprocess.MAX_DARWIN_ACL_ENTRIES, 128)
        for count in (0, 1, 128):
            with self.subTest(count=count):
                libc = self.fake_libc([2] * count)
                self.assertFalse(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
                libc.acl_free.assert_called_once_with(42)
                selectors = [call.args[1] for call in libc.acl_get_entry.call_args_list]
                self.assertEqual(selectors, [0] + [-1] * count)

    def test_allow_or_unknown_tag_fails_closed(self) -> None:
        """Any allow entry or unrecognized tag prevents named-path authorization."""
        for tags in ([1], [2, 1], [99]):
            with self.subTest(tags=tags):
                libc = self.fake_libc(tags)
                self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
                libc.acl_free.assert_called_once_with(42)

    def test_tag_read_failure_fails_closed_and_frees_acl(self) -> None:
        """Unreadable tags do not hide permissions or leak the native ACL allocation."""
        libc = self.fake_libc([2])
        libc.acl_get_tag_type.side_effect = None
        libc.acl_get_tag_type.return_value = -1
        self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
        libc.acl_free.assert_called_once_with(42)

    def test_entry_read_failure_fails_closed_and_frees_acl(self) -> None:
        """Only the native EINVAL end marker terminates a successful enumeration."""
        libc = self.fake_libc([2])

        def denied_entry(*_args: Any) -> int:
            """Plant an entry read error distinct from the end marker."""
            ctypes.set_errno(errno.EACCES)
            return -1

        libc.acl_get_entry.side_effect = denied_entry
        self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
        libc.acl_free.assert_called_once_with(42)

    def test_acl_over_bound_fails_closed_and_frees_acl(self) -> None:
        """The first extra entry rejects the ACL without reading beyond the bound."""
        libc = self.fake_libc([2] * 129)
        self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
        self.assertEqual(libc.acl_get_entry.call_count, 129)
        self.assertEqual(libc.acl_get_tag_type.call_count, 128)
        libc.acl_free.assert_called_once_with(42)

    def test_acl_free_failure_fails_closed(self) -> None:
        """An unsuccessful native cleanup cannot report complete ACL inspection."""
        libc = self.fake_libc([2])
        libc.acl_free.return_value = -1
        self.assertTrue(safe_subprocess._darwin_acl_allows_entries(Path("/directory")))
        libc.acl_free.assert_called_once_with(42)

    def test_native_signatures_and_encoded_path(self) -> None:
        """Native pointers retain their width and paths use filesystem encoding."""
        libc = self.fake_libc([])
        directory = Path("/directory-ä")
        self.assertFalse(safe_subprocess._darwin_acl_allows_entries(directory))
        self.factory.assert_called_once_with(None, use_errno=True)
        libc.acl_get_link_np.assert_called_once_with(os.fsencode(directory), 0x100)
        self.assertEqual(libc.acl_get_link_np.argtypes, [ctypes.c_char_p, ctypes.c_int])
        self.assertIs(libc.acl_get_link_np.restype, ctypes.c_void_p)
        self.assertEqual(
            libc.acl_get_entry.argtypes,
            [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
        )
        self.assertIs(libc.acl_get_entry.restype, ctypes.c_int)
        self.assertEqual(
            libc.acl_get_tag_type.argtypes, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        )
        self.assertIs(libc.acl_get_tag_type.restype, ctypes.c_int)
        self.assertEqual(libc.acl_free.argtypes, [ctypes.c_void_p])
        self.assertIs(libc.acl_free.restype, ctypes.c_int)
        libc.acl_free.assert_called_once_with(42)


@unittest.skipUnless(sys.platform == "darwin", "native extended ACLs require macOS")
class DarwinAclLinkTests(unittest.TestCase):
    """Validate real directory ACLs through the executable launch selector on macOS."""

    def setUp(self) -> None:
        """Create a mode-protected link directory with no inherited ACL entries."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.root.chmod(0o755)
        self.link = self.root / "python-link"
        self.link.symlink_to(PYTHON)
        run(["/bin/chmod", "-N", str(self.root)], allowed_executables=("/bin/chmod",), check=True)
        self.addCleanup(
            run,
            ["/bin/chmod", "-N", str(self.root)],
            allowed_executables=("/bin/chmod",),
            check=True,
        )

    def assert_launch(self, expected: str) -> None:
        """Require the actual launch path chosen for the real directory permissions."""
        result = run([str(self.link), "-V"], allowed_executables=ALLOW_PYTHON, check=True)
        self.assertEqual(result.argv[0], expected)

    def test_no_acl_keeps_named_launch(self) -> None:
        """A trusted mode without an extended ACL preserves the interpreter link."""
        self.assert_launch(str(self.link))

    def test_allow_entries_launch_resolved_file(self) -> None:
        """Real add/delete-child grants force resolved launch despite mode 0755."""
        run(
            ["/bin/chmod", "+a", "everyone allow add_file,delete_child", str(self.root)],
            allowed_executables=("/bin/chmod",),
            check=True,
        )
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o755)
        self.assert_launch(PYTHON)

    def test_deny_only_acl_keeps_named_launch(self) -> None:
        """A real deny entry grants no right to replace the interpreter link."""
        run(
            ["/bin/chmod", "+a", "everyone deny delete", str(self.root)],
            allowed_executables=("/bin/chmod",),
            check=True,
        )
        self.assert_launch(str(self.link))


@unittest.skipUnless(hasattr(os, "getuid"), "POSIX link ownership requires os.getuid")
class ExecutableLinkTrustTests(unittest.TestCase):
    """Exercise trusted launch paths and bounded traversal without elevated privileges."""

    def setUp(self) -> None:
        """Create an owned link without inherited temporary-directory links."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.root.chmod(0o755)
        self.link = self.root / "python-link"
        self.link.symlink_to(PYTHON)
        self.shell_target: Path | None = None

    def assert_resolved_launch(self, launch: Path, resolved: Path = Path(PYTHON)) -> None:
        """Require the allowlisted resolved file while preserving the caller's argument name."""
        allowed = (str(resolved),)
        self.assertEqual(
            safe_subprocess._checked_executable(str(launch), allowed, ""),
            (str(resolved), resolved),
        )
        result = run(
            [str(launch), "-c", "import sys; print(sys.orig_argv[0])"],
            allowed_executables=allowed,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.argv[0], str(resolved))
        expected = resolved if resolved == self.shell_target else launch
        self.assertEqual(result.stdout.strip(), str(expected))

    def same_directory_target(self, directory: Path) -> Path:
        """Copy an interpreter beside its link; use a shell fixture if it cannot relocate."""
        target = directory / "python-file"
        target.write_bytes(Path(PYTHON).read_bytes())
        target.chmod(0o755)
        result = run(
            [str(target), "-c", "pass"],
            allowed_executables=(str(target),),
            capture_output=True,
        )
        if result.returncode != 0:
            target.write_text('#!/bin/sh\nprintf "%s\\n" "$0"\n', encoding="utf-8")
            self.shell_target = target
        return target

    def assert_named_launch(self, launch: Path, resolved: Path) -> None:
        """Require named-path selection and observe that path in the launched process."""
        allowed = (str(resolved),)
        self.assertEqual(
            safe_subprocess._checked_executable(str(launch), allowed, ""),
            (str(launch), resolved),
        )
        result = run(
            [str(launch), "-c", "import sys; print(sys.orig_argv[0])"],
            allowed_executables=allowed,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.argv[0], str(launch))
        self.assertEqual(result.stdout.strip(), str(launch))

    def same_directory_link(self, mode: int = 0o775) -> Path:
        """Place a runnable file beside the owned link in the requested directory mode."""
        target = self.same_directory_target(self.root)
        self.link.unlink()
        self.link.symlink_to(target.name)
        self.root.chmod(mode)
        return target

    @contextlib.contextmanager
    def darwin_flags(self, target: Path, flags: int, link_flags: int = 0) -> Iterator[None]:
        """Inject entry flags through the real macOS reader without changing host flags."""
        reader = safe_subprocess._darwin_entry_protected

        def read_flags(entry: Path) -> bool | None:
            """Supply only the flag reader's lstat result; retain real ownership metadata."""
            value = flags if entry == target else link_flags
            with mock.patch.object(os, "lstat", return_value=mock.Mock(st_flags=value)):
                return reader(entry)

        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(safe_subprocess, "_darwin_entry_protected", side_effect=read_flags),
            mock.patch.object(safe_subprocess, "_darwin_acl_allows_entries", return_value=False),
        ):
            yield

    @contextlib.contextmanager
    def linux_flags(
        self, flags: int = 0, error: int | None = None, machine: str = "x86_64"
    ) -> Iterator[mock.MagicMock]:
        """Inject Linux ioctl replies or errors on a selected architecture, offline."""
        reply = flags.to_bytes(ctypes.sizeof(ctypes.c_long), sys.byteorder)
        failure = OSError(error, "planted flag-read error") if error is not None else None
        reader = mock.MagicMock(name="ioctl", return_value=reply, side_effect=failure)
        with (
            mock.patch.object(sys, "platform", "linux"),
            mock.patch("scripts.lib.safe_subprocess.platform.machine", return_value=machine),
            mock.patch.object(safe_subprocess, "fcntl", SimpleNamespace(ioctl=reader), create=True),
        ):
            yield reader

    def test_darwin_protected_file_unprotected_link_launches_resolved_file(self) -> None:
        """Each unlink/rename protection bit defeats the writable-directory exemption."""
        target = self.same_directory_link()
        for flag in (0x2, 0x4, 0x20000, 0x40000, 0x100000, 0x80000):
            with self.subTest(flag=hex(flag)), self.darwin_flags(target, flag):
                self.assert_resolved_launch(self.link, target)

    def test_darwin_matching_protection_keeps_named_launch(self) -> None:
        """Unprotected pairs and pairs protected by each flag have matching exposure."""
        target = self.same_directory_link()
        for flag in (0, 0x2, 0x4, 0x20000, 0x40000, 0x100000, 0x80000):
            with self.subTest(flag=hex(flag)), self.darwin_flags(target, flag, flag):
                self.assert_named_launch(self.link, target)

    def test_darwin_protected_file_in_owned_directory_keeps_named_launch(self) -> None:
        """Owned mode 0755 directories still protect links to immutable files."""
        target = self.same_directory_link(0o755)
        with self.darwin_flags(target, 0x2):
            self.assert_named_launch(self.link, target)

    def test_darwin_unreadable_flags_use_directory_trust(self) -> None:
        """Missing or unreadable macOS flags deny only the directory exemption."""
        target = self.same_directory_link()
        reader = safe_subprocess._darwin_entry_protected
        for failure in (AttributeError("st_flags"), OSError(errno.EIO, "planted flags")):
            with (
                self.subTest(failure=type(failure).__name__),
                mock.patch.object(sys, "platform", "darwin"),
                mock.patch.object(
                    safe_subprocess, "_darwin_acl_allows_entries", return_value=False
                ),
                mock.patch.object(safe_subprocess, "_darwin_entry_protected", return_value=None),
            ):
                with mock.patch.object(os, "lstat", side_effect=failure):
                    # Exercise the actual reader separately from link ownership lookups.
                    self.assertIsNone(reader(self.link))
                self.root.chmod(0o775)
                self.assert_resolved_launch(self.link, target)
                self.root.chmod(0o755)
                self.assert_named_launch(self.link, target)

    def test_darwin_unknown_entry_protection_denies_exemption(self) -> None:
        """A protected peer cannot compensate for unknown resolved-file or link flags."""
        target = self.same_directory_link()
        for file_flags, link_flags in ((None, True), (True, None)):
            with (
                self.subTest(file_flags=file_flags, link_flags=link_flags),
                mock.patch.object(sys, "platform", "darwin"),
                mock.patch.object(
                    safe_subprocess,
                    "_darwin_entry_protected",
                    side_effect=lambda entry, resolved=file_flags, link=link_flags: (
                        resolved if entry == target else link
                    ),
                ),
            ):
                self.assert_resolved_launch(self.link, target)

    def test_darwin_protected_file_checks_directory_acl(self) -> None:
        """When the exemption is denied, ACL grants can defeat owned mode 0755."""
        target = self.same_directory_link(0o755)
        with (
            self.darwin_flags(target, 0x2),
            mock.patch.object(safe_subprocess, "_darwin_acl_allows_entries", return_value=True),
        ):
            self.assert_resolved_launch(self.link, target)

    def test_linux_protected_file_launches_resolved_file(self) -> None:
        """Immutable and append-only inode flags make Linux symlinks less protected."""
        target = self.same_directory_link()
        for flag in (0x10, 0x20):
            with self.subTest(flag=hex(flag)), self.linux_flags(flag):
                self.assert_resolved_launch(self.link, target)
        self.root.chmod(0o755)
        with self.linux_flags(0x10):
            self.assert_named_launch(self.link, target)

    def test_linux_unsupported_flags_keep_named_launch(self) -> None:
        """Filesystems without inode flags give the file and link matching exposure."""
        target = self.same_directory_link()
        for error in (errno.ENOTTY, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
            with self.subTest(error=error), self.linux_flags(error=error):
                self.assert_named_launch(self.link, target)

    def test_linux_unreadable_flags_launch_resolved_file(self) -> None:
        """I/O and permission failures cannot authorize a writable-directory exemption."""
        target = self.same_directory_link()
        for error in (errno.EIO, errno.EACCES):
            with self.subTest(error=error), self.linux_flags(error=error):
                self.assert_resolved_launch(self.link, target)

    def test_linux_unknown_ioctl_architecture_uses_directory_trust(self) -> None:
        """Unknown ioctl layouts deny the exemption, retaining owned-directory trust."""
        target = self.same_directory_link()
        for machine in ("mips64", "arm", "armv7b"):
            with self.subTest(machine=machine), self.linux_flags(machine=machine) as reader:
                self.root.chmod(0o775)
                self.assert_resolved_launch(self.link, target)
                self.root.chmod(0o755)
                self.assert_named_launch(self.link, target)
            reader.assert_not_called()

    def test_linux_flag_request_and_descriptor_are_bounded(self) -> None:
        """Use the native-long generic request and a no-follow, nonblocking descriptor."""
        target = self.same_directory_link()
        original = os.open
        for machine in ("x86_64", "aarch64", "riscv64", "armv6l", "armv7l", "armv8l", "i686"):
            with (
                self.subTest(machine=machine),
                self.linux_flags(machine=machine) as reader,
                mock.patch.object(os, "open", wraps=original) as opened,
            ):
                self.assertFalse(safe_subprocess._linux_file_protected(target))
                opened.assert_called_once_with(
                    target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                )
                size = ctypes.sizeof(ctypes.c_long)
                request = (2 << 30) | (size << 16) | (ord("f") << 8) | 1
                reader.assert_called_once_with(mock.ANY, request, bytes(size))
                with self.assertRaises(OSError):
                    os.fstat(reader.call_args.args[0])

    def test_linux_unreadable_descriptor_uses_directory_trust(self) -> None:
        """Even unsupported-ioctl errnos during open leave protection unknown."""
        target = self.same_directory_link()
        original = os.open

        def unreadable(path: Any, *args: Any, **kwargs: Any) -> int:
            """Refuse only the protected-file descriptor, preserving child stream setup."""
            if path == target:
                raise OSError(errno.ENOTTY, "planted open")
            return original(path, *args, **kwargs)

        with (
            self.linux_flags() as reader,
            mock.patch.object(os, "open", side_effect=unreadable),
        ):
            self.assert_resolved_launch(self.link, target)
            self.root.chmod(0o755)
            self.assert_named_launch(self.link, target)
        reader.assert_not_called()

    def test_linux_malformed_flag_reply_uses_directory_trust(self) -> None:
        """Truncated or non-byte replies cannot authorize the directory exemption."""
        target = self.same_directory_link()
        for reply in (b"", b"\x00", None, 0):
            with self.subTest(reply=reply), self.linux_flags() as reader:
                reader.return_value = reply
                self.root.chmod(0o775)
                self.assert_resolved_launch(self.link, target)
                self.root.chmod(0o755)
                self.assert_named_launch(self.link, target)

    def test_two_hop_chain_reads_resolved_flags_once(self) -> None:
        """A launch reads the resolved inode once even when two links need trust checks."""
        target = self.same_directory_link()
        second = self.root / "second"
        second.symlink_to(target.name)
        self.link.unlink()
        self.link.symlink_to(second.name)
        with self.linux_flags() as reader:
            self.assertEqual(
                safe_subprocess._checked_executable(str(self.link), (str(target),), ""),
                (str(self.link), target),
            )
        reader.assert_called_once()

    def test_linux_flags_without_host_fcntl_binding(self) -> None:
        """Hosts that skip importing fcntl still run Linux ioctl flag cases offline."""
        with mock.patch.dict(safe_subprocess.__dict__):
            safe_subprocess.__dict__.pop("fcntl", None)
            self.assertFalse(hasattr(safe_subprocess, "fcntl"))
            self.test_linux_does_not_inspect_darwin_acls()
            target = self.same_directory_link()
            with self.linux_flags(0x10) as reader:
                self.assert_resolved_launch(self.link, target)
            self.assertFalse(hasattr(safe_subprocess, "fcntl"))
        size = ctypes.sizeof(ctypes.c_long)
        request = (2 << 30) | (size << 16) | (ord("f") << 8) | 1
        self.assertIsNotNone(reader.call_args)
        assert reader.call_args is not None
        self.assertIsInstance(reader.call_args.args[0], int)
        self.assertEqual(reader.call_args, mock.call(mock.ANY, request, bytes(size)))

    def test_same_directory_writable_modes_keep_named_launch(self) -> None:
        """A writable link directory adds no exposure when it also contains the file."""
        target = self.same_directory_target(self.root)
        self.link.unlink()
        self.link.symlink_to(target.name)
        for mode in (0o775, 0o770, 0o2775, 0o777):
            with self.subTest(mode=oct(mode)):
                self.root.chmod(mode)
                self.assert_named_launch(self.link, target)

    def test_two_hop_same_directory_target_keeps_named_launch(self) -> None:
        """An owned protected first hop can reach a group-writable final directory."""
        nested = self.root / "framework-bin"
        nested.mkdir()
        nested.chmod(0o775)
        target = self.same_directory_target(nested)
        second = nested / "python"
        second.symlink_to(target.name)
        self.link.unlink()
        self.link.symlink_to(second)
        self.assert_named_launch(self.link, target)

    def test_untrusted_first_hop_with_same_directory_target_launches_resolved_file(self) -> None:
        """The final link's exemption cannot excuse an unprotected earlier hop."""
        nested = self.root / "framework-bin"
        nested.mkdir()
        target = self.same_directory_target(nested)
        second = nested / "python"
        second.symlink_to(target.name)
        self.link.unlink()
        self.link.symlink_to(second)
        self.root.chmod(0o777)
        self.assert_resolved_launch(self.link, target)

    def test_same_directory_foreign_link_owner_launches_resolved_file(self) -> None:
        """The directory exemption never exempts link ownership."""
        target = self.same_directory_target(self.root)
        self.link.unlink()
        self.link.symlink_to(target.name)
        original = Path.lstat

        def foreign_owner(path: Path) -> os.stat_result:
            """Plant foreign ownership only on the same-directory link."""
            metadata = original(path)
            if path == self.link:
                fields = list(metadata)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return metadata

        with mock.patch.object(Path, "lstat", foreign_owner):
            self.assert_resolved_launch(self.link, target)

    def test_same_directory_foreign_directory_owner_launches_resolved_file(self) -> None:
        """The directory exemption never exempts directory ownership."""
        target = self.same_directory_target(self.root)
        self.link.unlink()
        self.link.symlink_to(target.name)
        original = Path.stat

        def foreign_owner(path: Path, **kwargs: Any) -> os.stat_result:
            """Plant foreign ownership on the shared containing directory."""
            metadata = original(path, **kwargs)
            if path == self.root:
                fields = list(metadata)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return metadata

        with mock.patch.object(Path, "stat", foreign_owner):
            self.assert_resolved_launch(self.link, target)

    def test_darwin_same_directory_skips_acl_inspection(self) -> None:
        """ACL grants on the resolved file's directory add no link-specific exposure."""
        target = self.same_directory_target(self.root)
        self.link.unlink()
        self.link.symlink_to(target.name)
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(safe_subprocess, "_darwin_entry_protected", return_value=False),
            mock.patch.object(
                safe_subprocess, "_darwin_acl_allows_entries", return_value=True
            ) as acl,
        ):
            self.assert_named_launch(self.link, target)
        acl.assert_not_called()

    def test_resolved_parent_stat_failure_launches_resolved_file(self) -> None:
        """Unreadable resolved-parent metadata cannot authorize the exemption."""
        original = Path.stat

        def unreadable_parent(path: Path, **kwargs: Any) -> os.stat_result:
            """Fail only the resolved file's parent, leaving file validation intact."""
            if path == Path(PYTHON).parent:
                raise PermissionError("planted resolved-parent stat failure")
            return original(path, **kwargs)

        with mock.patch.object(Path, "stat", unreadable_parent):
            self.assert_resolved_launch(self.link)

    def test_same_inode_on_another_device_launches_resolved_file(self) -> None:
        """Matching inode numbers on different devices do not identify one directory."""
        self.root.chmod(0o775)
        resolved_directory = Path(PYTHON).parent.stat()
        original = Path.stat

        def another_device(path: Path, **kwargs: Any) -> os.stat_result:
            """Give the link directory the target inode number on a different device."""
            metadata = original(path, **kwargs)
            if path == self.root:
                fields = list(metadata)
                fields[1] = resolved_directory.st_ino
                fields[2] = resolved_directory.st_dev + 1
                return os.stat_result(fields)
            return metadata

        with mock.patch.object(Path, "stat", another_device):
            self.assert_resolved_launch(self.link)

    def test_directory_identity_ignores_path_spelling(self) -> None:
        """Different path spellings can still identify the resolved file's directory."""
        self.root.chmod(0o775)
        resolved_directory = Path(PYTHON).parent.stat()
        original = Path.stat

        def same_identity(path: Path, **kwargs: Any) -> os.stat_result:
            """Model an alias by giving the link directory the resolved directory identity."""
            metadata = original(path, **kwargs)
            if path == self.root:
                fields = list(metadata)
                fields[1] = resolved_directory.st_ino
                fields[2] = resolved_directory.st_dev
                return os.stat_result(fields)
            return metadata

        with mock.patch.object(Path, "stat", same_identity):
            self.assert_named_launch(self.link, Path(PYTHON))

    def test_sticky_world_writable_link_directory_is_accepted(self) -> None:
        """Sticky directories protect an owned link despite world write permission."""
        self.root.chmod(0o1777)
        result = run([str(self.link), "-V"], allowed_executables=ALLOW_PYTHON)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.argv[0], str(self.link))

    def test_nonsticky_world_writable_link_directory_launches_resolved_file(self) -> None:
        """Hosted tool-cache permissions select resolved launch and retain caller argv[0]."""
        self.root.chmod(0o777)
        self.assert_resolved_launch(self.link)

    def test_nonsticky_world_writable_path_link_launches_resolved_file(self) -> None:
        """Bare-name lookup also avoids writable links while retaining the bare argv[0]."""
        self.root.chmod(0o777)
        self.assertEqual(
            safe_subprocess._checked_executable(self.link.name, (self.link.name,), str(self.root)),
            (PYTHON, Path(PYTHON)),
        )
        result = run(
            [self.link.name, "-c", "import sys; print(sys.orig_argv[0])"],
            allowed_executables=(self.link.name,),
            env={"PATH": str(self.root)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.argv[0], PYTHON)
        self.assertEqual(result.stdout.strip(), self.link.name)

    def test_group_writable_link_directory_launches_resolved_file(self) -> None:
        """Group write is untrusted regardless of membership, including setgid directories."""
        self.assertFalse(hasattr(safe_subprocess, "grp"))
        self.assertFalse(hasattr(safe_subprocess, "pwd"))
        for mode in (0o775, 0o770, 0o2775):
            with self.subTest(mode=oct(mode)):
                self.root.chmod(mode)
                self.assert_resolved_launch(self.link)

    def test_other_posix_platform_launches_resolved_file(self) -> None:
        """Uninspected ACL models cannot authorize a named launch through trusted modes."""
        with mock.patch.object(sys, "platform", "freebsd14"):
            self.assert_resolved_launch(self.link)

    def test_linux_does_not_inspect_darwin_acls(self) -> None:
        """Linux mode bits cover the POSIX ACL mask without loading the macOS interface."""
        with (
            self.linux_flags(),
            mock.patch.object(safe_subprocess, "_darwin_acl_allows_entries") as acl,
        ):
            self.assertEqual(
                safe_subprocess._checked_executable(str(self.link), ALLOW_PYTHON, ""),
                (str(self.link), Path(PYTHON)),
            )
        acl.assert_not_called()

    def test_darwin_checks_each_link_directory(self) -> None:
        """Each followed link's parent receives one ACL check per validation."""
        nested = self.root / "nested"
        nested.mkdir(mode=0o755)
        second = nested / "second"
        second.symlink_to(PYTHON)
        self.link.unlink()
        self.link.symlink_to("nested/second")
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(
                safe_subprocess, "_darwin_acl_allows_entries", return_value=False
            ) as acl,
        ):
            self.assertEqual(
                safe_subprocess._checked_executable(str(self.link), ALLOW_PYTHON, ""),
                (str(self.link), Path(PYTHON)),
            )
        self.assertEqual(acl.call_args_list, [mock.call(self.root), mock.call(nested)])

    def test_darwin_acl_grant_launches_resolved_file(self) -> None:
        """An ACL grant overrides trusted modes and sticky directory protection."""
        for mode in (0o755, 0o1777):
            with self.subTest(mode=oct(mode)):
                self.root.chmod(mode)
                with (
                    mock.patch.object(sys, "platform", "darwin"),
                    mock.patch.object(
                        safe_subprocess, "_darwin_acl_allows_entries", return_value=True
                    ) as acl,
                ):
                    self.assert_resolved_launch(self.link)
                self.assertEqual(acl.call_args_list, [mock.call(self.root)] * 2)

    def test_second_link_in_untrusted_directory_launches_resolved_file(self) -> None:
        """Every hop needs protection, including a relative target in another directory."""
        unsafe = self.root / "unsafe"
        unsafe.mkdir()
        unsafe.chmod(0o777)
        second = unsafe / "second"
        second.symlink_to(PYTHON)
        self.link.unlink()
        self.link.symlink_to("unsafe/second")
        self.assert_resolved_launch(self.link)

    def test_foreign_link_owner_launches_resolved_file(self) -> None:
        """A foreign-owned link selects the resolved file even inside an owned directory."""
        original = Path.lstat

        def foreign_owner(path: Path) -> os.stat_result:
            """Plant foreign ownership only on the fixture link."""
            metadata = original(path)
            if path == self.link:
                fields = list(metadata)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return metadata

        with mock.patch.object(Path, "lstat", foreign_owner):
            self.assert_resolved_launch(self.link)

    def test_foreign_directory_owner_launches_resolved_file(self) -> None:
        """A third-user directory owner can replace links even in sticky directories."""
        self.root.chmod(0o1777)
        original = Path.stat

        def foreign_owner(path: Path, **kwargs: Any) -> os.stat_result:
            """Plant foreign ownership only on the fixture directory."""
            metadata = original(path, **kwargs)
            if path == self.root:
                fields = list(metadata)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return metadata

        with mock.patch.object(Path, "stat", foreign_owner):
            self.assert_resolved_launch(self.link)

    def test_link_metadata_lookup_failure_is_untrusted(self) -> None:
        """Link and directory metadata errors cannot authorize named-path execution."""
        for method in ("lstat", "stat"):
            with self.subTest(method=method):
                with mock.patch.object(Path, method, side_effect=PermissionError("planted")):
                    self.assertFalse(
                        safe_subprocess._executable_links_trusted((self.link,), Path(PYTHON))
                    )

    def test_link_walk_follows_targets_before_dotdot(self) -> None:
        """Directory links, absolute targets, dots and dotdots retain kernel order."""
        nested = self.root / "nested"
        nested.mkdir()
        directory = self.root / "directory"
        directory.symlink_to(nested, target_is_directory=True)
        self.link.unlink()
        self.link.symlink_to("./directory/../last")
        last = self.root / "last"
        last.symlink_to(PYTHON)
        self.assertEqual(safe_subprocess._executable_links(self.link), (self.link, directory, last))
        self.assertEqual(
            run([str(self.link), "-V"], allowed_executables=ALLOW_PYTHON).returncode, 0
        )

    def test_link_chain_40_accepted_and_41_refused(self) -> None:
        """The named hop bound admits forty links and rejects the forty-first."""
        for number in range(1, safe_subprocess.MAX_EXECUTABLE_LINK_HOPS):
            link = self.root / f"hop-{number}"
            link.symlink_to(self.link.name)
            self.link = link
        self.assertEqual(len(safe_subprocess._executable_links(self.link)), 40)
        # Some POSIX kernels permit fewer hops; validation must still accept forty.
        launch, resolved = safe_subprocess._checked_executable(str(self.link), ALLOW_PYTHON, "")
        self.assertEqual(launch, str(self.link))
        self.assertEqual(str(resolved), PYTHON)
        if os.access(self.link, os.X_OK):
            self.assertEqual(
                run([str(self.link), "-V"], allowed_executables=ALLOW_PYTHON).returncode, 0
            )
        extra = self.root / "hop-40"
        extra.symlink_to(self.link.name)
        with self.assertRaisesRegex(CommandValidationError, "MAX_EXECUTABLE_LINK_HOPS=40"):
            run([str(extra), "-V"], allowed_executables=ALLOW_PYTHON)

    def test_link_cycle_reaches_named_hop_bound(self) -> None:
        """A cycle stops at the hop bound instead of looping forever."""
        self.link.unlink()
        self.link.symlink_to(self.link.name)
        with self.assertRaisesRegex(CommandValidationError, "MAX_EXECUTABLE_LINK_HOPS=40"):
            run([str(self.link)], allowed_executables=ALLOW_PYTHON)

    def test_walk_step_bound_is_enforced(self) -> None:
        """The total step limit fails closed independently of the link limit."""
        with mock.patch.object(safe_subprocess, "MAX_EXECUTABLE_WALK_STEPS", 1):
            with self.assertRaisesRegex(CommandValidationError, "MAX_EXECUTABLE_WALK_STEPS=1"):
                run([str(self.link), "-V"], allowed_executables=ALLOW_PYTHON)

    def test_walk_exact_step_bound_is_accepted(self) -> None:
        """Finishing on the last permitted component is accepted."""
        with mock.patch.object(
            safe_subprocess, "MAX_EXECUTABLE_WALK_STEPS", len(Path(PYTHON).parts)
        ):
            self.assertEqual(safe_subprocess._executable_links(Path(PYTHON)), ())

    def test_link_chain_does_not_bypass_allowlist(self) -> None:
        """Trusted ownership grants no permission to execute an unallowlisted file."""
        other = self.root / "other"
        other.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        other.chmod(0o755)
        self.link.unlink()
        self.link.symlink_to(other.name)
        chain = self.root / "chain"
        chain.symlink_to(self.link.name)
        with self.assertRaisesRegex(CommandValidationError, "executable is not allowlisted"):
            run([str(chain)], allowed_executables=ALLOW_PYTHON)

    def test_without_getuid_launches_resolved_file(self) -> None:
        """The Windows ownership fallback launches the checked file, not a link."""
        with mock.patch.object(os, "getuid", create=True):
            del os.getuid
            self.assertEqual(
                safe_subprocess._checked_executable(str(self.link), ALLOW_PYTHON, ""),
                (PYTHON, Path(PYTHON)),
            )


if __name__ == "__main__":
    unittest.main()
