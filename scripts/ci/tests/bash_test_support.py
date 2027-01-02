#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Probe a host bash before a test runs shell scripts through it.

On Windows ``shutil.which("bash")`` can return ``C:\\Windows\\System32\\bash.exe``,
the WSL launcher. Without an installed distribution it exits nonzero and writes
UTF-16 diagnostics, so its name on PATH does not make it a usable interpreter
for the POSIX fixtures. Run a small script before using bash; skip with the
probe reason when it cannot run one on Windows, and fail on POSIX so a CI host
cannot lose the tests silently.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from scripts.lib.safe_subprocess import CommandOutputLimitExceeded, CommandTimedOut
from scripts.lib.safe_subprocess import run as run_command

PROBE_MARKER = "vmafx-bash-probe-ok"
PROBE_TIMEOUT_SECONDS = 10
_MIN_PRINTABLE_CODE = 0x20


def _output_excerpt(data: bytes) -> str:
    """Return one printable line from captured bytes, or a byte-count placeholder."""
    if not data:
        return ""
    text = data.decode("utf-8", errors="replace").replace("\x00", " ").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    first = lines[0]
    if "\ufffd" in first or any(ord(char) < _MIN_PRINTABLE_CODE for char in first):
        return f"{len(data)} bytes of non-text output"
    return first[:160]


def bash_probe_failure(candidate: str) -> str | None:
    """Return why ``candidate`` cannot run a small script, or None when it works."""
    with tempfile.TemporaryDirectory(prefix="bash-probe-") as directory:
        script = Path(directory) / "probe.sh"
        script.write_text(f"printf '%s\\n' {PROBE_MARKER}\n", encoding="utf-8", newline="\n")
        try:
            result = run_command(
                [candidate, str(script)],
                allowed_executables=(candidate,),
                capture_output=True,
                text=False,
                timeout_seconds=PROBE_TIMEOUT_SECONDS,
            )
        except CommandOutputLimitExceeded as error:
            return f"{candidate} exceeded the probe output limit: {error}"
        except CommandTimedOut:
            return f"{candidate} did not run the probe script within {PROBE_TIMEOUT_SECONDS}s"
        except OSError as error:
            return f"{candidate} could not be executed: {error}"
    stdout = result.stdout.decode("utf-8", errors="replace").strip()
    if result.returncode == 0 and stdout == PROBE_MARKER:
        return None
    detail = f"exit {result.returncode}"
    output = _output_excerpt(result.stdout or result.stderr)
    if output:
        detail += f", output: {output}"
    if result.returncode == 0:
        detail = f"missing probe output ({detail})"
    return f"{candidate} did not run a probe script ({detail})"


def probe_bash() -> tuple[str | None, str]:
    """Return ``(path, "")`` for a bash that runs a script, else ``(None, reason)``."""
    candidate = shutil.which("bash")
    if candidate is None:
        return None, "bash not on PATH"
    # A relative PATH entry gives a relative match, which the command wrapper refuses.
    candidate = str(Path.cwd() / candidate)
    failure = bash_probe_failure(candidate)
    if failure is not None:
        return None, failure
    return candidate, ""


def usable_bash_or_skip() -> str:
    """Return a probed bash path, or fail on POSIX / skip elsewhere with the reason."""
    bash, reason = probe_bash()
    if bash is None:
        message = f"no usable bash: {reason}"
        if os.name == "posix":
            raise RuntimeError(message)
        raise unittest.SkipTest(message)
    return bash
