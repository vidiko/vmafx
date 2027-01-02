#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Contract tests for scripts/ci/git_clone_retry.py (issue 3392)."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import signal
import stat
import subprocess  # nosec B404 - CompletedProcess is the mock return type only.
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "git_clone_retry", ROOT / "scripts/ci/git_clone_retry.py"
)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeProcess:
    """Small Popen stand-in that can fail, time out, or succeed."""

    pid = 4242

    def __init__(
        self, status: int = 0, *, timeout: bool = False, action: Callable[[], None] | None = None
    ) -> None:
        self.status = status
        self.timeout = timeout
        self.action = action
        self.wait_calls = 0
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self.action is not None:
            action, self.action = self.action, None
            action()
        if self.timeout and self.wait_calls == 1:
            raise subprocess.TimeoutExpired(["git"], timeout or 1)
        return self.status

    def kill(self) -> None:
        self.killed = True


class GitCloneRetryTests(unittest.TestCase):
    def result(self, status: int) -> FakeProcess:
        return FakeProcess(status)

    def test_second_attempt_returns_success(self) -> None:
        with mock.patch.object(
            MODULE.subprocess, "Popen", side_effect=[self.result(1), self.result(0)]
        ) as popen:
            self.assertEqual(
                MODULE.main(["--attempts=3", "--delay=0", "--", "--depth=1", "url", "dest"]),
                0,
            )
        self.assertEqual(popen.call_count, 2)
        self.assertEqual(
            popen.call_args_list[0].args[0][1:],
            ["clone", "--depth=1", "url", "dest"],
        )

    def test_all_attempts_fail_with_the_last_status(self) -> None:
        with mock.patch.object(
            MODULE.subprocess, "Popen", side_effect=[self.result(1), self.result(2), self.result(3)]
        ) as popen:
            self.assertEqual(
                MODULE.main(["--attempts=3", "--delay=0", "--", "url", "dest"]),
                3,
            )
        self.assertEqual(popen.call_count, 3)

    def test_signal_terminated_git_uses_shell_exit_status(self) -> None:
        """A negative wait status becomes 128 + signal instead of wrapping around."""
        with mock.patch.object(MODULE.subprocess, "Popen", return_value=self.result(-15)):
            self.assertEqual(
                MODULE.main(["--attempts=1", "--delay=0", "--", "url", "dest"]),
                143,
            )

    def test_attempts_are_bounded(self) -> None:
        for value in ("0", "11", "not-a-number"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    MODULE.parse_args([f"--attempts={value}", "--", "url", "dest"])

    def test_timeout_is_bounded_and_returns_124(self) -> None:
        for value in ("0", "3601", "not-a-number"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    MODULE.parse_args([f"--timeout={value}", "--", "url", "dest"])
        process = FakeProcess(timeout=True)
        with (
            mock.patch.object(MODULE.subprocess, "Popen", return_value=process),
            mock.patch.object(MODULE, "_kill_process_group") as kill_group,
        ):
            self.assertEqual(
                MODULE.main(["--attempts=1", "--delay=0", "--timeout=1", "--", "url", "dest"]),
                124,
            )
        kill_group.assert_called_once_with(process)

    def test_timeout_ends_the_whole_process_group(self) -> None:
        process = FakeProcess(timeout=True)
        with (
            mock.patch.object(MODULE.os, "name", "posix"),
            mock.patch.object(MODULE.os, "killpg", create=True) as killpg,
        ):
            MODULE._kill_process_group(process)
        killpg.assert_called_once_with(process.pid, MODULE.KILL_SIGNAL)

    @unittest.skipIf(os.name == "nt", "named pipes and process groups are POSIX only")
    def test_timeout_stops_a_running_descendant(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            pipe = Path(temporary) / "alive"
            os.mkfifo(pipe)
            reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
            self.addCleanup(os.close, reader)
            started: list[subprocess.Popen[bytes]] = []
            start_clone = MODULE._start_clone

            def start(command: list[str]) -> subprocess.Popen[bytes]:
                started.append(start_clone(command))
                return started[-1]

            # The descendant holds the pipe open for as long as it lives.
            script = '(printf x; exec sleep 60) > "$1" & wait'
            closed = False
            try:
                with mock.patch.object(MODULE, "_start_clone", side_effect=start):
                    status = MODULE._run_clone(["sh", "-c", script, "sh", str(pipe)], 3, 1, 1)
                self.assertEqual(os.read(reader, 1), b"x")
                closed = self._pipe_closed(reader)
            finally:
                if started and not closed:
                    self._stop_group(started[0])
            self.assertEqual(status, 124)
            self.assertTrue(closed, "the descendant survived the timeout")

    @staticmethod
    def _stop_group(process: subprocess.Popen[bytes]) -> None:
        """End a clone group that the code under test left running."""
        pid = process.pid
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid == os.getpgrp():
            return
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
        process.wait(timeout=5)

    @staticmethod
    def _pipe_closed(reader: int) -> bool:
        """Whether every writer of the pipe is gone within five seconds."""
        for _ in range(100):
            try:
                return os.read(reader, 1) == b""
            except BlockingIOError:
                time.sleep(0.05)
        return False

    def test_invalid_process_groups_are_not_signaled(self) -> None:
        for pid in (0, 1, True, "4242"):
            with self.subTest(pid=pid):
                process = FakeProcess(timeout=True)
                process.pid = pid  # type: ignore[assignment]
                with (
                    mock.patch.object(MODULE.os, "name", "posix"),
                    mock.patch.object(MODULE.os, "killpg", create=True) as killpg,
                ):
                    MODULE._kill_process_group(process)
                killpg.assert_not_called()

    def test_windows_taskkill_timeout_falls_back_to_process_kill(self) -> None:
        process = FakeProcess(timeout=True)
        with (
            mock.patch.object(MODULE.os, "name", "nt"),
            mock.patch.object(MODULE.shutil, "which", return_value="taskkill"),
            mock.patch.object(
                MODULE.subprocess, "run", side_effect=subprocess.TimeoutExpired(["taskkill"], 5)
            ) as run,
        ):
            MODULE._kill_process_group(process)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        self.assertTrue(process.killed)

    def test_timed_out_attempt_removes_the_destination_it_created(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "clone"
            attempts: list[list[str]] = []

            def start(command: list[str], **kwargs: object) -> FakeProcess:
                attempts.append(command)
                if len(attempts) == 1:
                    destination.mkdir()
                    return FakeProcess(timeout=True)
                return FakeProcess(0)

            with (
                mock.patch.object(MODULE.subprocess, "Popen", side_effect=start),
                mock.patch.object(MODULE, "_kill_process_group"),
            ):
                self.assertEqual(
                    MODULE.main(
                        [
                            "--attempts=2",
                            "--delay=0",
                            "--timeout=1",
                            "--",
                            "url",
                            str(destination),
                        ]
                    ),
                    0,
                )
            self.assertEqual(len(attempts), 2)
            self.assertFalse(destination.exists())

    def test_timed_out_attempt_removes_the_separate_git_dir_it_created(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            destination = root / "clone"
            separate = root / "clone.git"
            attempts: list[list[str]] = []

            def start(command: list[str], **kwargs: object) -> FakeProcess:
                attempts.append(command)
                if len(attempts) == 1:
                    destination.mkdir()
                    (destination / "partial").write_text("leftover", encoding="utf-8")
                    separate.mkdir()
                    (separate / "objects").mkdir()
                    return FakeProcess(timeout=True)
                self.assertFalse(separate.exists())
                return FakeProcess(0)

            with (
                mock.patch.object(MODULE.subprocess, "Popen", side_effect=start),
                mock.patch.object(MODULE, "_kill_process_group"),
            ):
                self.assertEqual(
                    MODULE.main(
                        [
                            "--attempts=2",
                            "--delay=0",
                            "--timeout=1",
                            "--",
                            "--separate-git-dir",
                            str(separate),
                            "url",
                            str(destination),
                        ]
                    ),
                    0,
                )
            self.assertEqual(len(attempts), 2)
            self.assertFalse(destination.exists())
            self.assertFalse(separate.exists())

    def test_dangling_link_as_separate_git_dir_survives_the_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target.git"
            link = root / "meta"
            try:
                link.symlink_to(target)
            except OSError as error:
                self.skipTest(f"no symbolic links here: {error}")
            attempts: list[list[str]] = []

            def start(command: list[str], **kwargs: object) -> FakeProcess:
                attempts.append(command)
                self.assertTrue(link.is_symlink())
                self.assertFalse(target.exists())
                target.mkdir()
                (target / "partial").write_text("leftover", encoding="utf-8")
                return FakeProcess(1 if len(attempts) == 1 else 0)

            arguments = ["--attempts=2", "--delay=0", "--", "--separate-git-dir", str(link)]
            with mock.patch.object(MODULE.subprocess, "Popen", side_effect=start):
                self.assertEqual(MODULE.main([*arguments, "url", str(root / "clone")]), 0)
            self.assertEqual(len(attempts), 2)
            self.assertTrue(link.is_symlink())
            self.assertTrue(target.is_dir())

    def test_existing_separate_git_dir_survives_a_failed_clone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            destination = root / "clone"
            separate = root / "clone.git"
            separate.mkdir()
            sentinel = separate / "keep.txt"
            sentinel.write_text("kept", encoding="utf-8")
            with mock.patch.object(
                MODULE.subprocess, "Popen", side_effect=[FakeProcess(1), FakeProcess(0)]
            ):
                self.assertEqual(
                    MODULE.main(
                        [
                            "--attempts=2",
                            "--delay=0",
                            "--",
                            "--separate-git-dir",
                            str(separate),
                            "url",
                            str(destination),
                        ]
                    ),
                    0,
                )
            self.assertTrue(separate.is_dir())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "kept")

    def test_read_only_clone_files_are_removed_for_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "clone"
            destination.mkdir()
            read_only = destination / "object"
            read_only.write_text("locked", encoding="utf-8")
            read_only.chmod(stat.S_IREAD)
            MODULE._remove_destination(destination)
            self.assertFalse(destination.exists())

    def test_separate_git_dir_resolves_under_the_worktree(self) -> None:
        self.assertEqual(
            MODULE._separate_git_dir(
                ["--separate-git-dir=meta.git", "url", "dest"], Path("scratch")
            ),
            Path("scratch") / "meta.git",
        )
        self.assertIsNone(
            MODULE._separate_git_dir(["--", "--separate-git-dir", "ignored", "url", "dest"], None)
        )

    def test_existing_destination_survives_a_failed_clone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "clone"
            destination.mkdir()
            sentinel = destination / "keep.txt"
            sentinel.write_text("kept", encoding="utf-8")
            with mock.patch.object(
                MODULE.subprocess, "Popen", side_effect=[FakeProcess(1), FakeProcess(0)]
            ):
                self.assertEqual(
                    MODULE.main(["--attempts=2", "--delay=0", "--", "url", str(destination)]),
                    0,
                )
            self.assertTrue(destination.is_dir())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "kept")

    def test_clone_uses_the_cleaned_environment(self) -> None:
        with (
            mock.patch.dict(
                MODULE.os.environ,
                {"GIT_DIR": "leak", "GIT_WORK_TREE": "leak", "KEEP_ME": "1"},
                clear=False,
            ),
            mock.patch.object(MODULE.subprocess, "Popen", return_value=FakeProcess(0)) as popen,
        ):
            self.assertEqual(MODULE.main(["url", "dest"]), 0)
        env = popen.call_args.kwargs["env"]
        self.assertFalse(any(key.startswith("GIT_") for key in env))
        self.assertEqual(env["KEEP_ME"], "1")

    def test_missing_destination_is_refused(self) -> None:
        with mock.patch.object(MODULE.subprocess, "Popen") as popen:
            self.assertEqual(MODULE.main(["url"]), 2)
        popen.assert_not_called()

    def test_clone_arguments_need_no_separator(self) -> None:
        attempts, delay, timeout, arguments, config = MODULE.parse_args(
            ["--attempts", "4", "--branch", "v1.34.0", "url", "dest"]
        )
        self.assertEqual((attempts, delay, timeout), (4, 1, 600))
        self.assertEqual(arguments, ["--branch", "v1.34.0", "url", "dest"])
        self.assertEqual(config, [])

    def test_clone_arguments_are_preserved(self) -> None:
        attempts, delay, timeout, arguments, config = MODULE.parse_args(
            ["--attempts", "4", "--delay", "2", "--", "--filter=blob:none", "url", "dest"]
        )
        self.assertEqual((attempts, delay, timeout), (4, 2, 600))
        self.assertEqual(arguments, ["--filter=blob:none", "url", "dest"])
        self.assertEqual(config, [])

    def test_leading_clone_subcommand_is_dropped(self) -> None:
        _, _, _, arguments, config = MODULE.parse_args(["clone", "--quiet", "url", "dest"])
        self.assertEqual(arguments, ["--quiet", "url", "dest"])
        self.assertEqual(config, [])

    def test_git_config_options_are_hoisted_in_front_of_clone(self) -> None:
        # The compat scripts write `git -c advice.detachedHead=false clone`;
        # the helper must keep those options where Git expects them (issue #3392).
        attempts, delay, timeout, arguments, config = MODULE.parse_args(
            ["-c", "advice.detachedHead=false", "clone", "--quiet", "url", "dest"]
        )
        self.assertEqual((attempts, delay, timeout), (3, 1, 600))
        self.assertEqual(arguments, ["--quiet", "url", "dest"])
        self.assertEqual(config, ["-c", "advice.detachedHead=false"])

    def test_worktree_option_is_hoisted_with_its_value(self) -> None:
        _, _, _, arguments, config = MODULE.parse_args(
            ["-C", "scratch/src", "clone", "--depth=1", "url"]
        )
        self.assertEqual(arguments, ["--depth=1", "url"])
        self.assertEqual(config, ["-C", "scratch/src"])

    def test_hoisted_options_repeat_and_interleave(self) -> None:
        _, _, _, arguments, config = MODULE.parse_args(
            ["-c", "a=b", "-C", "scratch/src", "-c", "c=d", "clone", "url"]
        )
        self.assertEqual(arguments, ["url"])
        self.assertEqual(config, ["-c", "a=b", "-C", "scratch/src", "-c", "c=d"])

    def test_trailing_option_without_a_value_is_a_usage_error(self) -> None:
        with self.assertRaises(ValueError):
            MODULE.parse_args(["-c"])

    def test_config_option_without_the_subcommand_is_not_hoisted(self) -> None:
        _, _, _, arguments, config = MODULE.parse_args(
            ["-c", "advice.detachedHead=false", "url", "dest"]
        )
        self.assertEqual(arguments, ["-c", "advice.detachedHead=false", "url", "dest"])
        self.assertEqual(config, [])

    def test_main_keeps_config_option_after_the_subcommand(self) -> None:
        with mock.patch.object(MODULE.subprocess, "Popen", return_value=self.result(0)) as popen:
            self.assertEqual(
                MODULE.main(["-c", "a=b", "url", "dest"]),
                0,
            )
        self.assertEqual(
            popen.call_args.args[0][1:],
            ["clone", "-c", "a=b", "url", "dest"],
        )

    def test_main_hoists_config_before_the_subcommand(self) -> None:
        with mock.patch.object(MODULE.subprocess, "Popen", return_value=self.result(0)) as popen:
            self.assertEqual(
                MODULE.main(["-c", "a=b", "clone", "url", "dest"]),
                0,
            )
        self.assertEqual(
            popen.call_args.args[0][1:],
            ["-c", "a=b", "clone", "url", "dest"],
        )

    def test_worktree_destination_is_resolved_under_the_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary) / "scratch"
            worktree.mkdir()
            destination = worktree / "dest"
            attempts: list[list[str]] = []

            def start(command: list[str], **kwargs: object) -> FakeProcess:
                attempts.append(command)
                if len(attempts) == 1:
                    destination.mkdir()
                    return FakeProcess(timeout=True)
                return FakeProcess(0)

            with (
                mock.patch.object(MODULE.subprocess, "Popen", side_effect=start),
                mock.patch.object(MODULE, "_kill_process_group"),
            ):
                self.assertEqual(
                    MODULE.main(
                        [
                            "--attempts=2",
                            "--delay=0",
                            "--timeout=1",
                            "-C",
                            str(worktree),
                            "clone",
                            "url",
                            "dest",
                        ]
                    ),
                    0,
                )
            self.assertEqual(len(attempts), 2)
            self.assertFalse(destination.exists())

    def test_repeated_worktree_options_resolve_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            worktree = Path(temporary) / "work"
            config = ["-C", str(worktree), "-C", "nested"]
            self.assertEqual(MODULE._worktree(config), worktree / "nested")
            self.assertEqual(
                MODULE._clone_destination(["url", "dest"], MODULE._worktree(config)),
                worktree / "nested" / "dest",
            )

    def test_destination_after_separator_is_positional(self) -> None:
        self.assertEqual(MODULE._clone_destination(["url", "--", "-dest"], None), Path("-dest"))

    def test_initially_empty_destination_is_cleaned_for_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "clone"
            destination.mkdir()
            calls: list[list[str]] = []

            def start(command: list[str], **kwargs: object) -> FakeProcess:
                calls.append(command)
                if len(calls) == 1:
                    partial = destination / "partial"
                    partial.mkdir()
                    (partial / "file").write_text("leftover", encoding="utf-8")
                    return FakeProcess(1)
                self.assertEqual(list(destination.iterdir()), [])
                return FakeProcess(0)

            with mock.patch.object(MODULE.subprocess, "Popen", side_effect=start):
                self.assertEqual(
                    MODULE.main(["--attempts=2", "--delay=0", "--", "url", str(destination)]),
                    0,
                )
            self.assertEqual(len(calls), 2)
            self.assertTrue(destination.is_dir())
            self.assertEqual(list(destination.iterdir()), [])

    def test_clone_starts_in_its_own_session(self) -> None:
        process = FakeProcess(0)
        command = MODULE._clone_command("git", [], ["--quiet", "url", "dest"])
        with (
            mock.patch.object(MODULE.os, "name", "posix"),
            mock.patch.object(MODULE.subprocess, "Popen", return_value=process) as popen,
        ):
            self.assertIs(MODULE._start_clone(command), process)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        with (
            mock.patch.object(MODULE.os, "name", "nt"),
            mock.patch.object(MODULE.subprocess, "Popen", return_value=process) as popen,
        ):
            MODULE._start_clone(command)
        self.assertEqual(
            popen.call_args.kwargs["creationflags"],
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )

    def test_cancellation_kills_process_group(self) -> None:
        def interrupt() -> None:
            raise KeyboardInterrupt

        process = FakeProcess(0, action=interrupt)
        with (
            mock.patch.object(MODULE.subprocess, "Popen", return_value=process),
            mock.patch.object(MODULE, "_kill_process_group") as kill_group,
            self.assertRaises(KeyboardInterrupt),
        ):
            MODULE.main(["--attempts=2", "--delay=0", "--", "url", "dest"])
        kill_group.assert_called_once_with(process)
        self.assertEqual(process.wait_calls, 2)

    def test_sigterm_handler_raises_system_exit(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            MODULE._handle_sigterm(15, None)
        self.assertEqual(caught.exception.code, 143)

    def test_clone_option_values_are_not_mistaken_for_the_destination(self) -> None:
        self.assertEqual(
            MODULE._clone_destination(["--branch", "v1", "url", "dest"], None),
            Path("dest"),
        )

    def test_option_value_does_not_stand_in_for_a_missing_destination(self) -> None:
        for option in (
            "--bundle-uri",
            "--object-storage-format",
            "--ref-format",
            "--ref-storage-format",
            "--revision",
            "--server-option",
        ):
            with self.subTest(option=option):
                arguments = [option, "value", "https://example.invalid/source.git"]
                self.assertIsNone(MODULE._clone_destination(arguments, None))
                self.assertEqual(
                    MODULE._clone_destination([*arguments, "dest"], None), Path("dest")
                )

    def test_missing_executable_is_a_clean_error(self) -> None:
        with mock.patch.object(MODULE.subprocess, "Popen", side_effect=FileNotFoundError("git")):
            self.assertEqual(
                MODULE.main(["--attempts=2", "--delay=0", "url", "dest"]),
                1,
            )


if __name__ == "__main__":
    unittest.main()
