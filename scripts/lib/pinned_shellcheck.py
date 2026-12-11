# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Resolve the ShellCheck executable pinned by the repository's pre-commit config."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from scripts.lib.safe_subprocess import (
    CommandFailed,
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
    resolve_executable,
    run,
)

CONFIG = Path(__file__).resolve().parents[2] / ".pre-commit-config.yaml"
SHELLCHECK_REPO = "https://github.com/shellcheck-py/shellcheck-py"
REVISION = re.compile(r"v\d+\.\d+\.\d+\.\d+", re.ASCII)
VERSION_LINE = re.compile(r"^version:[ \t]*(\d+\.\d+\.\d+)[ \t]*\r?$", re.MULTILINE | re.ASCII)
VERSION_TIMEOUT_S = 10


class ShellCheckError(RuntimeError):
    """The configured ShellCheck pin or the selected executable is invalid."""

    def __init__(self, message: str, *, not_found: bool = False) -> None:
        """Record whether the selected executable was unavailable."""
        super().__init__(message)
        self.not_found = not_found


def read_pin(config: Path) -> tuple[str, str]:
    """Read the binary version and Python package version from the ShellCheck revision."""
    try:
        data = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ShellCheckError(f"{config}: cannot read the ShellCheck pin: {exc}") from exc
    repos = data.get("repos") if isinstance(data, dict) else None
    if isinstance(repos, list):
        for repo in repos:
            if not isinstance(repo, dict) or repo.get("repo") != SHELLCHECK_REPO:
                continue
            rev = repo.get("rev")
            if not isinstance(rev, str) or not REVISION.fullmatch(rev):
                raise ShellCheckError(f"{config}: invalid rev for {SHELLCHECK_REPO}: {rev!r}")
            package = rev.removeprefix("v")
            return package.rsplit(".", 1)[0], package
    raise ShellCheckError(f"{config}: missing repo {SHELLCHECK_REPO}")


def _binary_error(
    binary: str, found: str, pinned: str, package: str, *, not_found: bool = False
) -> ShellCheckError:
    """Explain which binary was checked and how to get the required version."""
    return ShellCheckError(
        f"{binary}: {found} (pinned ShellCheck version: {pinned}). "
        f"Run pip install shellcheck-py=={package} in the active environment "
        f"or set SHELLCHECK_BIN to a shellcheck {pinned}.",
        not_found=not_found,
    )


def resolve_shellcheck() -> str:
    """Return the absolute executable path after checking its pinned version."""
    pinned, package = read_pin(CONFIG)
    configured = os.environ.get("SHELLCHECK_BIN")
    binary = configured if configured is not None else shutil.which("shellcheck")
    if not binary:
        location = (
            "shellcheck on PATH" if configured is None else "shellcheck (empty SHELLCHECK_BIN)"
        )
        raise _binary_error(location, "not found", pinned, package, not_found=True)
    path = str(Path(binary).expanduser().absolute())
    try:
        executable = resolve_executable(path)
        result = run(
            [executable, "--version"],
            allowed_executables=(executable,),
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=VERSION_TIMEOUT_S,
        )
    except (CommandValidationError, FileNotFoundError, PermissionError) as exc:
        raise _binary_error(path, "not found", pinned, package, not_found=True) from exc
    except (
        CommandFailed,
        CommandOutputLimitExceeded,
        CommandTimedOut,
        OSError,
        UnicodeError,
    ) as exc:
        raise _binary_error(path, f"version check failed: {exc}", pinned, package) from exc
    match = VERSION_LINE.search(result.stdout)
    if match is None:
        raise _binary_error(path, "unparseable version output", pinned, package)
    if match[1] != pinned:
        raise _binary_error(path, f"found version {match[1]}", pinned, package)
    return executable
