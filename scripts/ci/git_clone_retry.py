#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Run `git clone` with a bounded retry for transient connection failures.

The CI downloads use one helper so every network clone retries the same way
(issue 3392): at most three attempts, pausing one, then two, seconds between
them. The clone arguments are passed through unchanged, so a caller keeps its
branch, depth and destination exactly as before.

Usage:
    git_clone_retry.py [--attempts N] [--delay SECONDS] [--timeout SECONDS] -- GIT_CLONE_ARGS...

`--attempts` must be 1..10; `--delay` defaults to 1 second and may be zero.
`--timeout` defaults to 600 seconds and must be 1..3600.
Git's `-c <name>=<value>` and `-C <path>` options may immediately precede
`clone` in GIT_CLONE_ARGS; the helper hoists them in front of the subcommand,
exactly where Git expects them. The clone arguments are otherwise passed
through unchanged, so a caller keeps its branch, depth and destination exactly
as before.
The exit status is the last clone's status, 124 when a clone times out, or 2
for a usage error.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import stat
import subprocess  # nosec B404 - argv list, no shell; see the call below.
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple

DEFAULT_ATTEMPTS = 3
DEFAULT_DELAY = 1
DEFAULT_TIMEOUT = 600
MAX_ATTEMPTS = 10
MAX_TIMEOUT = 3600
KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)
# A destination is explicit only when the URL and directory are both present.
CLONE_POSITIONAL_MIN = 2
# git -c <name>=<value> and git -C <path>: option token plus its value.
OPTION_VALUE_TOKENS = 2
HELPER_OPTIONS = frozenset({"--attempts", "--delay", "--timeout"})
# Clone options that consume the following token; their value is not positional.
CLONE_OPTIONS_WITH_VALUE = frozenset(
    {
        "--branch",
        "-b",
        "--bundle-uri",
        "--config",
        "-c",
        "--depth",
        "--filter",
        "--jobs",
        "-j",
        "--object-storage-format",
        "--origin",
        "-o",
        "--ref-format",
        "--ref-storage-format",
        "--reference",
        "--reference-if-able",
        "--revision",
        "--separate-git-dir",
        "--server-option",
        "--shallow-exclude",
        "--shallow-since",
        "--template",
        "--upload-pack",
        "-u",
    }
)


def _option(argv: list[str], index: int) -> tuple[str, str, int]:
    argument = argv[index]
    if argument.startswith("--") and "=" in argument:
        name, value = argument.split("=", 1)
        return name, value, index + 1
    if index + 1 >= len(argv):
        raise ValueError(f"{argument} needs a value")
    return argument, argv[index + 1], index + 2


def _parse_helper_options(argv: list[str]) -> tuple[int, int, int, int]:
    """Return the three knobs and the index of the first git argument."""
    attempts = DEFAULT_ATTEMPTS
    delay = DEFAULT_DELAY
    timeout = DEFAULT_TIMEOUT
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            return attempts, delay, timeout, index + 1
        if argument.split("=", 1)[0] not in HELPER_OPTIONS:
            break
        name, value, index = _option(argv, index)
        if name == "--attempts":
            attempts = _bounded(value, name, MAX_ATTEMPTS)
        elif name == "--delay":
            delay = _non_negative(value, name)
        else:
            timeout = _bounded(value, name, MAX_TIMEOUT)
    return attempts, delay, timeout, index


def _hoist_options(arguments: list[str]) -> tuple[list[str], list[str]]:
    """Hoist `-c`/`-C` pairs only when `clone` follows them immediately."""
    config: list[str] = []
    index = 0
    while index < len(arguments) and arguments[index] in ("-c", "-C"):
        if index + 1 >= len(arguments):
            raise ValueError(f"{arguments[index]} needs a value")
        config.extend([arguments[index], arguments[index + 1]])
        index += OPTION_VALUE_TOKENS
    if index < len(arguments) and arguments[index] == "clone":
        return config, arguments[index + 1 :]
    return [], arguments


def parse_args(argv: list[str]) -> tuple[int, int, int, list[str], list[str]]:
    """Split the helper's options from the arguments passed to git.

    Returns the helper's three knobs, the clone arguments, and the git
    `-c`/`-C` options that precede `clone` hoisted out of them.
    """
    attempts, delay, timeout, index = _parse_helper_options(argv)
    if index == len(argv):
        raise ValueError("no git clone arguments")
    config, clone_args = _hoist_options(argv[index:])
    if not clone_args:
        raise ValueError("no git clone arguments")
    return attempts, delay, timeout, clone_args, config


def _bounded(value: str, option: str, maximum: int) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise ValueError(f"{option} must be a positive integer, got {value!r}") from error
    if number < 1 or number > maximum:
        raise ValueError(f"{option} must be 1..{maximum}, got {number}")
    return number


def _non_negative(value: str, option: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise ValueError(f"{option} must be a non-negative integer, got {value!r}") from error
    if number < 0:
        raise ValueError(f"{option} must be non-negative, got {number}")
    return number


def _worktree(config: list[str]) -> Path | None:
    """Resolve successive hoisted `-C` paths in the order Git applies them."""
    worktree: Path | None = None
    for index in range(0, len(config) - 1, OPTION_VALUE_TOKENS):
        if config[index] != "-C":
            continue
        path = Path(config[index + 1])
        worktree = path if path.is_absolute() or worktree is None else worktree / path
    return worktree


def _split_clone_arguments(arguments: list[str]) -> tuple[dict[str, str], list[str]]:
    """Return the long and short options that carry a value, and the positionals."""
    values: dict[str, str] = {}
    positional: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument == "--":
            positional.extend(arguments[index:])
            break
        if not argument.startswith("-"):
            positional.append(argument)
        elif "=" in argument:
            name, value = argument.split("=", 1)
            values[name] = value
        elif argument in CLONE_OPTIONS_WITH_VALUE and index < len(arguments):
            values[argument] = arguments[index]
            index += 1
    return values, positional


def _under_worktree(path: str, worktree: Path | None) -> Path:
    """Resolve a clone path the way Git does after its `-C` options."""
    return Path(path) if worktree is None else worktree / path


def _clone_destination(arguments: list[str], worktree: Path | None) -> Path | None:
    """The explicit destination of a clone, if the caller supplied one."""
    _values, positional = _split_clone_arguments(arguments)
    if len(positional) < CLONE_POSITIONAL_MIN:
        return None
    return _under_worktree(positional[-1], worktree)


def _separate_git_dir(arguments: list[str], worktree: Path | None) -> Path | None:
    """Return the --separate-git-dir path of a clone, if one was supplied."""
    values, _positional = _split_clone_arguments(arguments)
    value = values.get("--separate-git-dir")
    return _under_worktree(value, worktree) if value else None


def _clone_command(git: str, config: list[str], clone_args: list[str]) -> list[str]:
    """Build the argv with the subcommand after the hoisted git options."""
    command = [git, *config]
    command.append("clone")
    command.extend(clone_args)
    return command


def _clean_env() -> dict[str, str]:
    """Drop the caller's GIT_* variables so a clone cannot inherit a fixture repo."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _clear_read_only(func: Any, path: str, _exc: BaseException) -> None:
    """Clear a read-only bit, then retry the failed removal (Windows git objects)."""
    Path(path).chmod(stat.S_IWRITE)
    func(path)


def _remove_destination(destination: Path) -> None:
    """Remove a destination that this attempt created before the process died."""
    if destination.is_symlink() or destination.is_file():
        destination.unlink()
    elif destination.is_dir():
        shutil.rmtree(destination, onexc=_clear_read_only)


def _empty_destination(destination: Path) -> None:
    """Remove what a failed attempt wrote into an initially empty destination."""
    for child in destination.iterdir():
        _remove_destination(child)


class _ClonePath(NamedTuple):
    """A path the clone writes, with its state before the first attempt."""

    label: str
    path: Path
    existed: bool
    was_empty: bool


def _record_path(label: str, path: Path) -> _ClonePath:
    was_empty = path.is_dir() and not any(path.iterdir())
    return _ClonePath(label, path, path.exists(), was_empty)


def _clone_paths(
    clone_args: list[str], destination: Path, worktree: Path | None
) -> list[_ClonePath]:
    """Record every path a failed attempt may leave behind."""
    paths = [_record_path("destination", destination)]
    separate = _separate_git_dir(clone_args, worktree)
    if separate is not None and separate.resolve() != destination.resolve():
        # Git writes through a link, so own the target and never the link itself.
        paths.append(_record_path("separate git dir", separate.resolve()))
    return paths


def _clean_partial_path(partial: _ClonePath) -> None:
    """Clean only what a failed attempt created, preserving pre-existing data."""
    try:
        if partial.was_empty:
            _empty_destination(partial.path)
        elif not partial.existed and partial.path.exists():
            _remove_destination(partial.path)
    except OSError as error:
        print(
            f"git_clone_retry: cannot remove partial {partial.label} {partial.path}: {error}",
            file=sys.stderr,
        )


def _start_clone(command: list[str]) -> subprocess.Popen[bytes]:
    """Start one clone in its own process group so a timeout can stop children."""
    # argv form, no shell; workflow-owned clone arguments.
    if os.name == "nt":
        return subprocess.Popen(  # noqa: S603  # nosec B603
            command,
            env=_clean_env(),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    return subprocess.Popen(  # noqa: S603  # nosec B603
        command,
        env=_clean_env(),
        start_new_session=True,
    )


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate a timed-out clone and any helpers it spawned."""
    if os.name == "nt":
        taskkill = shutil.which("taskkill")
        if taskkill is not None:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(  # noqa: S603  # nosec B603
                    [taskkill, "/F", "/T", "/PID", str(process.pid)],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
        with contextlib.suppress(OSError):
            process.kill()
        return
    pid = process.pid
    getpgrp = getattr(os, "getpgrp", None)
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 1
        or (getpgrp is not None and pid == getpgrp())
    ):
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, KILL_SIGNAL)


def _run_clone(command: list[str], timeout: int, attempt: int, attempts: int) -> int:
    """Run one clone attempt and name a timeout or an unavailable git."""
    try:
        process = _start_clone(command)
    except OSError as error:
        print(f"git_clone_retry: cannot run git: {error}", file=sys.stderr)
        return 1
    try:
        status = process.wait(timeout=timeout)
        return 128 - status if status < 0 else status
    except subprocess.TimeoutExpired:
        _kill_process_group(process)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=5)
        print(
            f"git_clone_retry: attempt {attempt} of {attempts} timed out after " f"{timeout}s",
            file=sys.stderr,
        )
        return 124
    except BaseException:
        _kill_process_group(process)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=5)
        raise


def _handle_sigterm(signum: int, _frame: object) -> None:
    """Turn SIGTERM into an exception so _run_clone kills the clone group."""
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        attempts, delay, timeout, clone_args, config = parse_args(argv)
    except ValueError as error:
        print(f"git_clone_retry: {error}", file=sys.stderr)
        return 2
    git = shutil.which("git") or "git"
    worktree = _worktree(config)
    destination = _clone_destination(clone_args, worktree)
    if destination is None:
        print(
            "git_clone_retry: git clone needs an explicit destination directory",
            file=sys.stderr,
        )
        return 2
    command = _clone_command(git, config, clone_args)
    paths = _clone_paths(clone_args, destination, worktree)
    status = 1
    for attempt in range(1, attempts + 1):
        status = _run_clone(command, timeout, attempt, attempts)
        if status == 0:
            return 0
        for partial in paths:
            _clean_partial_path(partial)
        if attempt < attempts:
            pause = attempt * delay
            print(
                f"git_clone_retry: attempt {attempt} of {attempts} failed "
                f"(status {status}); retrying in {pause}s",
                file=sys.stderr,
            )
            if pause:
                time.sleep(pause)
    print(
        f"git_clone_retry: git clone failed {attempts} times, last status {status}",
        file=sys.stderr,
    )
    return status


if __name__ == "__main__":
    if hasattr(signal, "SIGTERM"):
        with contextlib.suppress(OSError, ValueError):
            signal.signal(signal.SIGTERM, _handle_sigterm)
    raise SystemExit(main())
