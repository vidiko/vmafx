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

import os
import shutil
import subprocess  # nosec B404 - argv list, no shell; see the call below.
import sys
import time
from pathlib import Path

DEFAULT_ATTEMPTS = 3
DEFAULT_DELAY = 1
DEFAULT_TIMEOUT = 600
MAX_ATTEMPTS = 10
MAX_TIMEOUT = 3600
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
        "--config",
        "-c",
        "--depth",
        "--filter",
        "--jobs",
        "-j",
        "--origin",
        "-o",
        "--reference",
        "--reference-if-able",
        "--separate-git-dir",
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
    if config and index < len(arguments) and arguments[index] == "clone":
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
    """The path from a hoisted `-C`, if any."""
    for index in range(0, len(config) - 1, OPTION_VALUE_TOKENS):
        if config[index] == "-C":
            return Path(config[index + 1])
    return None


def _clone_destination(arguments: list[str], worktree: Path | None) -> Path | None:
    """The explicit destination of a clone, if the caller supplied one."""
    positional: list[str] = []
    skip_value = False
    for argument in arguments:
        if skip_value:
            skip_value = False
            continue
        if argument == "--":
            continue
        if argument.startswith("-"):
            if "=" not in argument and argument in CLONE_OPTIONS_WITH_VALUE:
                skip_value = True
            continue
        positional.append(argument)
    if len(positional) < CLONE_POSITIONAL_MIN:
        return None
    destination = Path(positional[-1])
    if worktree is not None and not destination.is_absolute():
        destination = worktree / destination
    return destination


def _clone_command(git: str, config: list[str], clone_args: list[str]) -> list[str]:
    """Build the argv with the subcommand after the hoisted git options."""
    command = [git, *config]
    command.append("clone")
    command.extend(clone_args)
    return command


def _clean_env() -> dict[str, str]:
    """Drop the caller's GIT_* variables so a clone cannot inherit a fixture repo."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _remove_destination(destination: Path) -> None:
    """Remove a destination that this attempt created before the process died."""
    if destination.is_symlink() or destination.is_file():
        destination.unlink()
    elif destination.is_dir():
        shutil.rmtree(destination)


def _run_clone(command: list[str], timeout: int, attempt: int, attempts: int) -> int:
    """Run one clone attempt and name a timeout or an unavailable git."""
    try:
        # argv form, no shell; workflow-owned clone arguments.
        return subprocess.run(  # noqa: S603  # nosec B603
            command, check=False, timeout=timeout, env=_clean_env()
        ).returncode
    except subprocess.TimeoutExpired:
        print(
            f"git_clone_retry: attempt {attempt} of {attempts} timed out after " f"{timeout}s",
            file=sys.stderr,
        )
        return 124
    except OSError as error:
        print(f"git_clone_retry: cannot run git: {error}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        attempts, delay, timeout, clone_args, config = parse_args(argv)
    except ValueError as error:
        print(f"git_clone_retry: {error}", file=sys.stderr)
        return 2
    git = shutil.which("git") or "git"
    destination = _clone_destination(clone_args, _worktree(config))
    command = _clone_command(git, config, clone_args)
    status = 1
    for attempt in range(1, attempts + 1):
        destination_existed = destination is not None and destination.exists()
        status = _run_clone(command, timeout, attempt, attempts)
        if status == 0:
            return 0
        if destination is not None and not destination_existed and destination.exists():
            try:
                _remove_destination(destination)
            except OSError as error:
                print(
                    f"git_clone_retry: cannot remove partial destination "
                    f"{destination}: {error}",
                    file=sys.stderr,
                )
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
    raise SystemExit(main())
