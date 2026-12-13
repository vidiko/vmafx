# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for the packaged process-group and output bounds."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "src"))

from vmaf_rc1_tester import safe_process
from vmaf_rc1_tester.safe_process import (
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
    cleanup_failure,
    run_bounded,
)

CLEANUP_ERROR = "unable to end the job of process 4242"


def test_real_child_timeout_is_fail_closed() -> None:
    with pytest.raises(CommandTimedOut, match="timed out"):
        run_bounded(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            timeout_seconds=0.05,
            max_output_bytes=1024,
        )


def test_real_child_combined_output_limit_is_fail_closed() -> None:
    with pytest.raises(CommandOutputLimitExceeded) as exc:
        run_bounded(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 2048)"],
            timeout_seconds=2.0,
            max_output_bytes=64,
        )
    assert len(exc.value.stdout.encode()) <= 64
    assert exc.value.stderr == ""


def test_relative_executable_path_is_rejected() -> None:
    with pytest.raises(CommandValidationError, match="absolute or bare"):
        run_bounded(
            ["build/tools/vmaf", "--version"],
            timeout_seconds=1.0,
            max_output_bytes=1024,
        )


def _run_raising(monkeypatch: pytest.MonkeyPatch, error: Exception, cleanup: bool) -> Exception:
    """What run_bounded raises when the runner raises error, chained from a cleanup failure."""

    def run(*_args: object, **_kwargs: object) -> None:
        if cleanup:
            raise error from RuntimeError(CLEANUP_ERROR)
        raise error

    monkeypatch.setattr(safe_process.shared, "run", run)
    with pytest.raises((CommandTimedOut, CommandOutputLimitExceeded)) as exc:
        run_bounded([sys.executable, "-c", "pass"], timeout_seconds=1.0, max_output_bytes=64)
    return exc.value


def test_timeout_keeps_the_failed_job_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    argv = (sys.executable,)
    error = _run_raising(
        monkeypatch, safe_process.shared.CommandTimedOut(argv, 1.0, "out", "err"), cleanup=True
    )
    assert isinstance(error, CommandTimedOut)
    assert (error.stdout, error.stderr, str(error)) == ("out", "err", "command timed out after 1s")
    assert str(cleanup_failure(error)) == CLEANUP_ERROR


def test_output_limit_keeps_the_failed_job_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    argv = (sys.executable,)
    limit_error = safe_process.shared.CommandOutputLimitExceeded(argv, 64, "x" * 64, "")
    error = _run_raising(monkeypatch, limit_error, cleanup=True)
    assert isinstance(error, CommandOutputLimitExceeded)
    assert (error.stdout, error.stderr) == ("x" * 64, "")
    assert str(cleanup_failure(error)) == CLEANUP_ERROR


def test_limit_with_an_ended_job_has_no_cleanup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    argv = (sys.executable,)
    error = _run_raising(
        monkeypatch, safe_process.shared.CommandTimedOut(argv, 1.0, "", ""), cleanup=False
    )
    assert cleanup_failure(error) is None


def test_real_child_timeout_has_no_cleanup_failure() -> None:
    with pytest.raises(CommandTimedOut) as exc:
        run_bounded(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            timeout_seconds=0.05,
            max_output_bytes=1024,
        )
    assert cleanup_failure(exc.value) is None
