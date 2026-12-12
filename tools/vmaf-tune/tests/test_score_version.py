# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Version capture for a piped run (#3733).

``print_cli_banner`` in the CLI returns early when stderr is not a terminal,
and every runner here captures stderr through a pipe, so the banner these
drivers used to parse is never present on a real run. The version therefore
comes from the JSON report the binary writes, then from the banner (VMAF or
VMAFX spelling), then from a ``vmaf --version`` probe.
"""

from __future__ import annotations

import gc
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vmaftune.score import (
    _VERSION_LINE_LIMIT,
    _VERSION_OUTPUT_LIMIT,
    ScoreRequest,
    _run_probe_process,
    parse_version_text,
    probe_vmaf_version,
    run_score,
    version_from_report,
)

REPORT_VERSION = "v1.0.0-rc.3-858-g7a1f53bbca"


def _request(tmp_path: Path) -> ScoreRequest:
    ref = tmp_path / "ref.yuv"
    dist = tmp_path / "dist.yuv"
    ref.touch()
    dist.touch()
    return ScoreRequest(reference=ref, distorted=dist, width=320, height=240, pix_fmt="yuv420p")


def _write_report(cmd: list[str], *, version: Any = None) -> None:
    out = Path(cmd[cmd.index("--output") + 1])
    out.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"pooled_metrics": {"vmaf": {"mean": 91.5}}}
    if version is not None:
        payload["version"] = version
    out.write_text(json.dumps(payload), encoding="utf-8")


def test_piped_run_records_the_report_version(tmp_path: Path) -> None:
    """The regression: empty stderr, version straight out of the report."""
    probes: list[list[str]] = []

    def _runner(cmd: list[str], **kw: Any) -> Any:
        if cmd[1:] == ["--version"]:
            probes.append(cmd)
        _write_report(cmd, version=REPORT_VERSION)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    result = run_score(_request(tmp_path), vmaf_bin="vmaf-report", runner=_runner, workdir=tmp_path)
    assert result.vmaf_binary_version == REPORT_VERSION
    assert result.exit_status == 0
    assert probes == [], "the probe must not run when the report carries a version"


def test_vmafx_banner_form_is_parsed(tmp_path: Path) -> None:
    """VMAFx mode spells the banner ``VMAFX version``; the old regex missed it."""

    def _runner(cmd: list[str], **kw: Any) -> Any:
        _write_report(cmd)
        return SimpleNamespace(
            returncode=0, stdout="", stderr="VMAFX version 3.2.1 (precision=max)\n"
        )

    result = run_score(_request(tmp_path), vmaf_bin="vmaf-banner", runner=_runner, workdir=tmp_path)
    assert result.vmaf_binary_version == "3.2.1"


def test_failed_run_falls_back_to_the_version_probe(tmp_path: Path) -> None:
    """A crash row still names the binary that produced it."""
    binary = tmp_path / "vmaf-probe"
    binary.write_text("one", encoding="utf-8")
    calls: list[list[str]] = []

    def _runner(cmd: list[str], **kw: Any) -> Any:
        calls.append(cmd)
        if cmd[1:] == ["--version"]:
            return SimpleNamespace(
                returncode=0,
                stdout="",
                stderr=f"VMAFX {REPORT_VERSION} (auto-backend, precision=max)\n",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    result = run_score(_request(tmp_path), vmaf_bin=str(binary), runner=_runner, workdir=tmp_path)
    assert result.vmaf_binary_version == REPORT_VERSION
    assert result.exit_status == 1
    assert sum(1 for c in calls if c[1:] == ["--version"]) == 1

    # A second failed row reuses the cached probe.
    run_score(_request(tmp_path), vmaf_bin=str(binary), runner=_runner, workdir=tmp_path)
    assert sum(1 for c in calls if c[1:] == ["--version"]) == 1


def test_unknown_is_kept_when_no_read_succeeds(tmp_path: Path) -> None:
    def _runner(cmd: list[str], **kw: Any) -> Any:
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    result = run_score(_request(tmp_path), vmaf_bin="vmaf-silent", runner=_runner, workdir=tmp_path)
    assert result.vmaf_binary_version == "unknown"


def test_failed_report_still_records_version(tmp_path: Path) -> None:
    """A usable report names the binary even when scoring exits non-zero."""

    def _runner(cmd: list[str], **kw: Any) -> Any:
        _write_report(cmd, version=REPORT_VERSION)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    result = run_score(
        _request(tmp_path), vmaf_bin="vmaf-report-fail", runner=_runner, workdir=tmp_path
    )
    assert result.vmaf_binary_version == REPORT_VERSION
    assert result.exit_status == 1


def test_probe_is_bounded_and_empty_results_are_retried(tmp_path: Path) -> None:
    binary = tmp_path / "vmaf"
    binary.write_text("one", encoding="utf-8")
    calls: list[float | None] = []

    def _runner(cmd: list[str], **kw: Any) -> Any:
        calls.append(kw.get("timeout"))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    assert probe_vmaf_version(str(binary), _runner) == ""
    assert probe_vmaf_version(str(binary), _runner) == ""
    assert calls == [5.0, 5.0], "empty results must not be cached as final"


def test_probe_reprobes_a_replaced_binary(tmp_path: Path) -> None:
    binary = tmp_path / "vmaf"
    binary.write_text("3.0.1", encoding="utf-8")
    calls = 0

    def _runner(cmd: list[str], **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            returncode=0, stdout=binary.read_text(encoding="utf-8") + "\n", stderr=""
        )

    assert probe_vmaf_version(str(binary), _runner) == "3.0.1"
    binary.write_text("3.0.20", encoding="utf-8")
    assert probe_vmaf_version(str(binary), _runner) == "3.0.20"
    assert calls == 2


def test_parse_version_text_ignores_unbounded_noise() -> None:
    assert parse_version_text("x" * (70 * 1024)) == ""


def test_parse_version_text_drops_version_past_line_cap() -> None:
    assert parse_version_text("noise\n" * _VERSION_LINE_LIMIT + "3.2.1\n") == ""


def test_parse_version_text_drops_version_past_byte_cap() -> None:
    assert parse_version_text("x" * _VERSION_OUTPUT_LIMIT + "\n3.2.1\n") == ""


def test_parse_version_text_requires_a_version_shape() -> None:
    for text in ("3\n", "abc3\n", "version3\n"):
        assert parse_version_text(text) == ""


def test_probe_capture_is_bounded() -> None:
    script = (
        "import sys\n" f"sys.stdout.write('x' * {_VERSION_OUTPUT_LIMIT + 4096} + '\\n3.2.1\\n')\n"
    )
    completed = _run_probe_process([sys.executable, "-c", script], 5.0)
    assert len(completed.stdout) <= _VERSION_OUTPUT_LIMIT
    assert "3.2.1" not in completed.stdout


def test_probe_drain_is_bounded_when_descendant_holds_pipes() -> None:
    """A grandchild holding stdout must not make the probe outlive its timeout."""
    script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'])\n"
        "time.sleep(30)\n"
    )
    start = time.monotonic()
    _run_probe_process([sys.executable, "-c", script], 0.5)
    elapsed = time.monotonic() - start
    assert elapsed < 5.0, f"probe took {elapsed:.2f}s with a descendant holding the pipes"
    # The grandchild exits next; the readers then reach EOF and must leave no pipe open.
    time.sleep(3.0)
    gc.collect()


def test_probe_single_flight_python(tmp_path: Path) -> None:
    binary = tmp_path / "vmaf"
    binary.write_text("one", encoding="utf-8")
    entered = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def _runner(cmd: list[str], **kw: Any) -> Any:
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        assert release.wait(2.0)
        return SimpleNamespace(returncode=0, stdout="3.2.1\n", stderr="")

    results: list[str] = []

    def _worker() -> None:
        results.append(probe_vmaf_version(str(binary), _runner))

    workers = [threading.Thread(target=_worker) for _ in range(8)]
    for worker in workers:
        worker.start()
    assert entered.wait(2.0)
    release.set()
    for worker in workers:
        worker.join(timeout=3.0)
    assert calls == 1
    assert results == ["3.2.1"] * 8


def test_probe_deleted_binary_is_a_miss(tmp_path: Path) -> None:
    binary = tmp_path / "vmaf"
    binary.write_text("one", encoding="utf-8")
    calls = 0

    def _runner(cmd: list[str], **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        return SimpleNamespace(returncode=0, stdout=f"3.0.{calls}\n", stderr="")

    assert probe_vmaf_version(str(binary), _runner) == "3.0.1"
    binary.unlink()
    assert probe_vmaf_version(str(binary), _runner) == "3.0.2"


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("v1.0.0-rc.3-858-g7a1f53bbca\n", "v1.0.0-rc.3-858-g7a1f53bbca"),
        ("3.2.0\n", "3.2.0"),
        (
            "VMAFX v1.0.0-rc.3-858-g7a1f53bbca (auto-backend, precision=max)\n",
            "v1.0.0-rc.3-858-g7a1f53bbca",
        ),
        ("VMAFX version 3.2.1\n", "3.2.1"),
        ("warning: something\n3.1.0\n", "3.1.0"),
        ("", ""),
        ("usage: vmaf [options]\n", ""),
    ],
)
def test_parse_version_text(text: str, want: str) -> None:
    assert parse_version_text(text) == want


def test_version_from_report_rejects_non_strings() -> None:
    assert version_from_report({"version": 3}) == ""
    assert version_from_report({"version": "  3.2.1  "}) == "3.2.1"
    assert version_from_report({}) == ""


def test_probe_survives_a_failing_runner() -> None:
    """The probe is best effort: a broken runner must not break scoring."""

    def _runner(cmd: list[str], **kw: Any) -> Any:
        raise OSError("vmaf missing")

    assert probe_vmaf_version("vmaf-missing-binary", _runner) == ""
