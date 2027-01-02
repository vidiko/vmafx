# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for scripts/ci/check-hardware-reports.py and the index generator."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

jsonschema = pytest.importorskip("jsonschema")

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT / "tools" / "rc1-tester" / "src"))

from vmaf_rc1_tester.hw_report import report_digest
from vmaf_rc1_tester.safe_process import run_bounded


def load(path: str):
    spec = importlib.util.spec_from_file_location(Path(path).stem.replace("-", "_"), _ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load("scripts/ci/check-hardware-reports.py")
index = load("scripts/docs/generate-hardware-reports.py")

CELL = {"status": "identical", "fixtures": []}
SUITE = {"status": "pass", "total": 2, "passed": 2, "failed": 0, "skipped": 0, "failures": []}


def good_report() -> dict:
    report = {
        "schema_version": "1",
        "tool": {"name": "vmaf-tester-report", "version": "0.1.0"},
        "generated_utc": "2026-10-03T10:00:00Z",
        "image": {
            "kind": "container-image", "source_commit": "a" * 40, "recipe_commit": "a" * 40, "source_ref": "refs/tags/v1.0.0-rc.2",
            "built_by_workflow": True, "image_arch": "aarch64", "compiler": "gcc",
            "libc": "glibc", "base_image": "debian", "tag": "v1.0.0-rc.2-tester",
            "digest": None, "vmaf_version": "1.0.0-rc.2", "vmaf_sha256": "b" * 64,
            "libvmaf_sha256": "c" * 64, "files_match_build": True, "python": "3.14.8",
        },
        "host": {
            "platform": "linux", "machine": "aarch64", "kernel_release": "6.1", "in_container": True,
            "cpu_model": "implementer 0x61, part 0x32", "cpuinfo": {"cpu part": "0x32"},
            "cpu_features": ["asimd"], "hwcap": 1, "hwcap2": 0, "sve_in_hwcap": False,
            "dispatch_flags": ["neon"], "dispatch_flags_source": "x", "logical_cores": 4,
        },
        "dispatch_equivalence": CELL,
        "metal_equivalence": {"status": "not_applicable"},
        "reference_equivalence": {"status": "identical"},
        "unit_tests": SUITE,
        "golden_gate": SUITE,
        "not_exercised": [{"item": "Metal", "reason": "Linux"}],
        "verdict": "pass",
        "failed_checks": [],
        "note": "",
    }  # fmt: skip
    report["report_sha256"] = report_digest(report)
    return report


def write(directory: Path, name: str, report: dict) -> None:
    schema = _ROOT / "docs" / "hardware-reports" / "report.schema.json"
    (directory / "report.schema.json").write_text(schema.read_text())
    (directory / name).write_text(json.dumps(report))


GOOD_NAME = "2026-10-03-apple-m4.json"


def run(directory: Path) -> int:
    return gate.check(directory)


def test_good_report_is_accepted(tmp_path: Path) -> None:
    write(tmp_path, GOOD_NAME, good_report())
    assert run(tmp_path) == 0


def test_no_reports_is_clean(tmp_path: Path) -> None:
    assert run(tmp_path) == 0


def test_hand_edit_breaks_the_hash(tmp_path: Path) -> None:
    report = good_report()
    report["host"]["cpu_model"] = "edited"
    write(tmp_path, GOOD_NAME, report)
    assert run(tmp_path) == 1


def test_note_may_be_edited_after_the_run(tmp_path: Path) -> None:
    report = good_report()
    report["note"] = "Apple M4, Docker Desktop"
    write(tmp_path, GOOD_NAME, report)
    assert run(tmp_path) == 0


@pytest.mark.parametrize(
    "name", ["report.json", "2026-10-03.json", "2026-10-04-apple-m4.json", "2026-10-03-A.json"]
)
def test_bad_file_names_are_refused(tmp_path: Path, name: str) -> None:
    write(tmp_path, name, good_report())
    assert run(tmp_path) == 1


def test_schema_violation_and_foreign_image_are_refused(tmp_path: Path) -> None:
    report = good_report()
    del report["host"]
    write(tmp_path, GOOD_NAME, report)
    assert run(tmp_path) == 1
    foreign = good_report()
    foreign["image"]["built_by_workflow"] = False
    foreign["report_sha256"] = report_digest(foreign)
    write(tmp_path, GOOD_NAME, foreign)
    assert run(tmp_path) == 1


def test_cpuinfo_key_outside_allow_list_is_refused(tmp_path: Path) -> None:
    report = good_report()
    report["host"]["cpuinfo"]["serial"] = "123"
    report["report_sha256"] = report_digest(report)
    write(tmp_path, GOOD_NAME, report)
    assert run(tmp_path) == 1


def test_verdicts(tmp_path: Path) -> None:
    lying = good_report()
    lying["unit_tests"] = {**SUITE, "status": "fail", "failed": 1}
    lying["report_sha256"] = report_digest(lying)
    write(tmp_path, GOOD_NAME, lying)
    assert run(tmp_path) == 1  # verdict pass with a failing section
    honest = good_report()
    honest["unit_tests"] = {**SUITE, "status": "fail", "failed": 1, "failures": ["test_x"]}
    honest["verdict"], honest["failed_checks"] = "fail", ["unit_tests"]
    honest["report_sha256"] = report_digest(honest)
    write(tmp_path, GOOD_NAME, honest)
    assert run(tmp_path) == 0  # a failing report is accepted: it is a finding
    incomplete = good_report()
    incomplete["verdict"] = "incomplete"
    incomplete["report_sha256"] = report_digest(incomplete)
    write(tmp_path, GOOD_NAME, incomplete)
    assert run(tmp_path) == 1


def test_index_lists_reports_and_is_empty_without(tmp_path: Path) -> None:
    assert "No reports" in index.render(tmp_path)
    write(tmp_path, GOOD_NAME, good_report())
    text = index.render(tmp_path)
    assert "<td>2026-10-03</td>" in text
    assert "<td>implementer 0x61, part 0x32</td>" in text
    assert "<td>cpu identical</td>" in text
    assert 'data-backend="cpu"' in text
    assert f'href="{GOOD_NAME}"' in text
    write(tmp_path, GOOD_NAME, good_gpu_report())
    text = index.render(tmp_path)
    assert "<td>Intel(R) UHD Graphics 770</td>" in text
    assert "<td>sycl identical</td>" in text  # Exactness is the twins' verdict
    assert 'data-result="pass"' in text
    assert 'data-backend="sycl"' in text


def test_index_is_filterable_and_keeps_exactness_per_backend(tmp_path: Path) -> None:
    report = good_gpu_report()
    report["gpu"]["devices"][0]["twins"]["status"] = "within_bound"
    write(tmp_path, GOOD_NAME, report)
    text = index.render(tmp_path)
    for marker in (
        "data-hardware-filter",
        "data-hardware-search",
        "data-hardware-backend",
        "data-hardware-exactness",
        "data-hardware-result",
        "data-hardware-platform",
        "data-hardware-count",
    ):
        assert marker in text
    assert "<td>cpu identical</td>" in text
    assert "<td>sycl within_bound</td>" in text
    assert 'data-exactness="within_bound"' in text


def test_failed_twin_shows_failure_for_that_backend(tmp_path: Path) -> None:
    report = good_gpu_report()
    report["gpu"]["devices"][0]["status"] = "fail"
    report["gpu"]["status"] = "fail"
    report["verdict"], report["failed_checks"] = "fail", ["gpu"]
    write(tmp_path, GOOD_NAME, report)
    text = index.render(tmp_path)
    assert "<td>sycl identical</td>" in text  # the twins still agree
    assert 'data-backend="sycl" data-exactness="identical" data-result="fail"' in text
    assert "<td>cpu identical</td>" in text


def test_newest_duplicate_device_wins_and_links_the_older_report(tmp_path: Path) -> None:
    older = good_gpu_report()
    older["generated_utc"] = "2026-10-01T10:00:00Z"
    newer = good_gpu_report()
    newer["generated_utc"] = "2026-10-05T10:00:00Z"
    write(tmp_path, "2026-10-01-old.json", older)
    write(tmp_path, "2026-10-05-new.json", newer)
    text = index.render(tmp_path)
    assert text.count("data-hardware-row") == 2  # one CPU row, one GPU row
    assert "<td>2026-10-05</td>" in text
    assert 'older: <a href="2026-10-01-old.json">2026-10-01</a>' in text
    assert "<td>2026-10-01</td>" not in text


def test_two_identical_devices_in_one_report_are_two_rows(tmp_path: Path) -> None:
    """A second card of the same model in one report keeps its row: a failure on
    it must not disappear behind the first card's row (#2325 review)."""
    report = good_gpu_report()
    first, second = gpu_device(), gpu_device(status="fail")
    second["index"] = 1
    for device in (first, second):
        device["facts"]["vendor_id"] = "0x8086"
        device["facts"]["device_id"] = "0x4680"
    report["gpu"]["devices"] = [first, second]
    report["gpu"]["status"] = "fail"
    report["verdict"], report["failed_checks"] = "fail", ["gpu"]
    write(tmp_path, GOOD_NAME, report)
    text = index.render(tmp_path)
    assert text.count("data-hardware-row") == 3  # one CPU row, two SYCL cards
    assert 'data-result="fail"' in text  # the second card's failure is visible
    assert "older:" not in text  # a same-report device is not an older report


def test_same_gpu_model_on_two_hosts_is_two_rows(tmp_path: Path) -> None:
    """The GPU key carries the host like the CPU key: the same model on another
    machine is its own row, not an "older" link (#2325 review)."""
    first = good_gpu_report()
    first["generated_utc"] = "2026-10-05T10:00:00Z"
    other = good_gpu_report()
    other["generated_utc"] = "2026-10-06T10:00:00Z"
    other["host"]["machine"] = "x86_64"
    other["host"]["cpu_model"] = "13th Gen Intel(R) Core(TM) i5-13500"
    other["host"]["kernel_release"] = "6.7"
    write(tmp_path, "2026-10-05-i9.json", first)
    write(tmp_path, "2026-10-06-i5.json", rehash(other))
    text = index.render(tmp_path)
    assert text.count("data-hardware-row") == 4  # two CPU rows, two SYCL rows
    assert "<td>13th Gen Intel(R) Core(TM) i5-13500</td>" in text
    assert "older:" not in text  # different hosts never collapse


def test_gpu_result_reflects_a_failing_state_row(tmp_path: Path) -> None:
    """The Result column counts a failing state row like `_gpu_verdicts` does, so
    both tables of the page agree on the device (#2325 review)."""
    report = good_gpu_report()
    device = report["gpu"]["devices"][0]
    device["status"] = "pass"
    device["rows"]["status"] = "fail"
    report["gpu"]["status"] = "fail"
    report["verdict"], report["failed_checks"] = "fail", ["gpu"]
    write(tmp_path, GOOD_NAME, report)
    text = index.render(tmp_path)
    assert 'data-result="fail"' in text
    assert "<td>sycl identical</td>" in text  # the twins stay identical
    assert 'data-exactness="identical"' in text


@pytest.mark.parametrize("gate_status", ["fail", "error", "not_run"])
def test_a_non_passing_metal_gate_fails_the_metal_row(tmp_path: Path, gate_status: str) -> None:
    report = v2_report(
        metal_equivalence={"status": "identical", "fixtures": []},
        metal_gate={"status": gate_status, "fixtures": []},
    )
    write(tmp_path, GOOD_NAME, report)
    text = index.render(tmp_path)
    assert "(Metal)" in text  # the Metal row exists...
    assert "<td>metal identical</td>" in text  # ...with the equivalence as Exactness
    assert 'data-result="fail"' in text  # and the gate's failure as the Result


@pytest.mark.parametrize(("metal_test", "expected"), [("fail", "fail"), ("pass", "pass")])
def test_a_failing_metal_unit_test_fails_only_the_metal_row(
    tmp_path: Path, metal_test: str, expected: str
) -> None:
    """The CPU row leaves the `test_metal_*` tests out, so the Metal row counts them."""
    report = v2_report(
        metal_equivalence={"status": "identical", "fixtures": []},
        metal_gate={"status": "pass", "fixtures": []},
    )
    results = {"test_scalar_parity": "pass", "test_metal_integer_adm_parity": metal_test}
    report["unit_tests"] = {**report["unit_tests"], "status": metal_test, "results": results}
    write(tmp_path, GOOD_NAME, report)
    rows = [line for line in index.render(tmp_path).splitlines() if "data-result=" in line]
    metal = [line for line in rows if 'data-backend="metal"' in line]
    cpu = [line for line in rows if 'data-backend="cpu"' in line]
    assert len(metal) == len(cpu) == 1
    assert f'data-result="{expected}"' in metal[0]
    assert 'data-result="pass"' in cpu[0]


def test_cpu_only_and_a_device_without_a_driver_version(tmp_path: Path) -> None:
    cpu = good_report()
    write(tmp_path, GOOD_NAME, cpu)
    text = index.render(tmp_path)
    assert "<td>cpu identical</td>" in text
    assert "<td>-</td>" not in text  # every field is named, even when absent
    gpu = good_gpu_report()
    assert "driver_version" not in gpu["gpu"]["devices"][0]["facts"]
    write(tmp_path, "2026-10-04-gpu.json", gpu)
    text = index.render(tmp_path)
    assert "<td>not reported</td>" in text


def test_metal_exactness_is_its_own_backend_row(tmp_path: Path) -> None:
    mac = good_report()
    mac["host"]["platform"] = "darwin"
    mac["host"]["machine"] = "arm64"
    mac["host"]["cpu_model"] = "Apple M4 Pro"
    mac["metal_equivalence"] = {"status": "error", "fixtures": []}
    write(tmp_path, "2026-10-06-apple-m4-pro.json", mac)
    text = index.render(tmp_path)
    assert "Apple M4 Pro (Metal)" in text
    assert "<td>metal error</td>" in text
    assert 'data-backend="metal"' in text


def v2_report(**sections) -> dict:
    """A schema 2 report (ADR-1496): the Metal gate and the state-row map."""
    report = good_report()
    report["schema_version"] = "2"
    report["metal_gate"] = {"status": "not_applicable"}
    report["metal_rows"] = {"status": "not_applicable", "rows": []}
    report["unit_tests"] = {**SUITE, "cases": {"test_metal_x_parity": {"test_x": "skip"}}}
    report.update(sections)
    report["report_sha256"] = report_digest(report)
    return report


def test_schema_2_report_with_gate_and_rows_is_accepted(tmp_path: Path) -> None:
    rows = {
        "status": "fail",
        "counts": {"pass": 0, "fail": 1, "not_measured": 0},
        "rows": [{"id": "T-X-2026-10-03", "verdict": "fail", "evidence": [
            {"kind": "case", "test": "test_metal_x_parity", "case": "test_x", "result": "fail"},
            {"kind": "metric", "fixture": "f", "extractor": "x_metal", "metric": "x",
             "result": "differing", "max_abs_diff": "1e-07"},
        ]}],
    }  # fmt: skip
    gate_cells = {"status": "fail", "fixtures": [{"fixture": "f", "left_out": [], "exit_code": 1,
        "cells": [{"feature": "x", "status": "FAIL", "tolerance": "0", "frames": 2,
                   "tolerance_source": "held-exact:ADR-1496", "max_abs_diff": "1e-07",
                   "mismatches": 1, "note": ""}]}]}  # fmt: skip
    report = v2_report(metal_rows=rows, metal_gate=gate_cells, verdict="fail",
                       failed_checks=["metal_gate"])  # fmt: skip
    write(tmp_path, GOOD_NAME, report)
    assert run(tmp_path) == 0


def test_schema_2_report_needs_its_sections(tmp_path: Path) -> None:
    report = v2_report()
    del report["metal_rows"]
    report["report_sha256"] = report_digest(report)
    write(tmp_path, GOOD_NAME, report)
    assert run(tmp_path) == 1


def test_failing_metal_gate_cannot_pass(tmp_path: Path) -> None:
    report = v2_report(metal_gate={"status": "fail", "fixtures": []})
    write(tmp_path, GOOD_NAME, report)
    assert run(tmp_path) == 1


# ---- schema 3: the GPU section --------------------------------------------------------------


def gpu_device(status: str = "pass") -> dict:
    return {
        "index": 0, "selector": {"ONEAPI_DEVICE_SELECTOR": "level_zero:0"},
        "facts": {"name": "Intel(R) UHD Graphics 770", "family": "xe-lp", "ip_version": "12.2.0",
                  "sub_group_sizes": [8, 16, 32], "integrated": True},
        "device_lines": ["libvmaf INFO SYCL: using device: Intel(R) UHD Graphics 770"],
        "status": status,
        "twins": {"status": "identical", "fixtures": [], "features": [
            {"feature": "psnr", "bound": "0", "source": "exact:ADR-1397", "status": "identical",
             "values": 3, "differing_values": 0, "max_abs_diff": "0"}]},
        "gate": {"status": "pass", "fixtures": []},
        "device_tests": {**SUITE, "results": {"test_a": "pass", "test_b": "pass"}},
        "audits": {"test_sycl_kernel_scratch": {"status": "pass", "row_result": "pass",
                                                "kernels_audited": 127, "kernels_in_scratch": 0}},
        "rows": {"status": "pass", "counts": {"pass": 1, "fail": 0, "not_measured": 0,
                                               "not_applicable": 2},
                 "rows": [{"id": "T-SYCL-ROW-KERNELS-SG16-OTHER-DEVICES-2026-10-02", "part": "Xe-LP",
                           "verdict": "pass", "evidence": [
                               {"kind": "test", "test": "test_a", "result": "pass"},
                               {"kind": "audit", "test": "test_sycl_kernel_scratch", "result": "pass"}]}]},
    }  # fmt: skip


def good_gpu_report() -> dict:
    report = good_report()
    report["schema_version"] = "3"
    report["image"]["gpu_backend"] = "sycl"
    report["image"]["image_arch"] = "x86_64"
    report["metal_gate"] = {"status": "not_applicable"}
    report["metal_rows"] = {"status": "not_applicable", "rows": []}
    report["gpu"] = {"status": "pass", "backend": "sycl", "access": {"path": "drm"},
                     "runtime": {"libze1": "1.34.0"}, "devices": [gpu_device()]}  # fmt: skip
    report["report_sha256"] = report_digest(report)
    return report


def rehash(report: dict) -> dict:
    report["report_sha256"] = report_digest(report)
    return report


def test_schema_3_gpu_report_is_accepted_and_older_ones_stay_valid(tmp_path: Path) -> None:
    write(tmp_path, GOOD_NAME, good_gpu_report())
    assert run(tmp_path) == 0
    write(tmp_path, GOOD_NAME, good_report())  # schema 1
    assert run(tmp_path) == 0
    no_device = good_gpu_report()
    no_device["gpu"] = {"status": "no_device", "backend": "sycl", "access": {"path": "none"},
                        "reason": "no GPU device node is visible", "devices": []}  # fmt: skip
    write(tmp_path, GOOD_NAME, rehash(no_device))
    assert run(tmp_path) == 0  # nothing measured is not a failure


def test_schema_3_requires_the_gpu_section(tmp_path: Path) -> None:
    report = good_gpu_report()
    del report["gpu"]
    write(tmp_path, GOOD_NAME, rehash(report))
    assert run(tmp_path) == 1


def test_identifying_device_facts_are_refused(tmp_path: Path) -> None:
    report = good_gpu_report()
    report["gpu"]["devices"][0]["facts"]["uuid"] = "86800be2-0000-0000-0100-000000000000"
    write(tmp_path, GOOD_NAME, rehash(report))
    assert run(tmp_path) == 1


def test_gpu_statuses_must_follow_from_the_measurements(tmp_path: Path) -> None:
    lying_device = good_gpu_report()
    lying_device["gpu"]["devices"][0]["audits"]["test_sycl_kernel_scratch"]["status"] = "fail"
    write(tmp_path, GOOD_NAME, rehash(lying_device))
    assert run(tmp_path) == 1  # device says pass, its audit failed
    lying_section = good_gpu_report()
    lying_section["gpu"]["devices"][0]["status"] = "fail"
    lying_section["gpu"]["devices"][0]["twins"]["status"] = "differing"
    write(tmp_path, GOOD_NAME, rehash(lying_section))
    assert run(tmp_path) == 1  # section says pass, a device failed
    honest = good_gpu_report()
    honest["gpu"]["status"] = "fail"
    honest["gpu"]["devices"][0]["status"] = "fail"
    honest["gpu"]["devices"][0]["twins"]["status"] = "differing"
    honest["verdict"], honest["failed_checks"] = "fail", ["gpu"]
    write(tmp_path, GOOD_NAME, rehash(honest))
    assert run(tmp_path) == 0
    lying_verdict = good_gpu_report()
    lying_verdict["gpu"] = honest["gpu"]
    write(tmp_path, GOOD_NAME, rehash(lying_verdict))
    assert run(tmp_path) == 1  # verdict pass with a failing GPU section


# ---- schema 4: library identity and the executed dispatch level ----------------------------


def library_block(pair: str = "libvmaf.so.3") -> dict:
    return {"pair": pair, "pair_source": "NEEDED names in the vmaf binary's dynamic string table",
            "version": "1.0.0", "commit": "abc1234", "build_id": "b1", "abi": "1.0.2",
            "provenance_digest": "d" * 64, "conformance_mode": "not_reported"}  # fmt: skip


def executed_section(status: str = "match") -> dict:
    return {"status": status, "reported": "neon",
            "reported_source": "host dispatch_flags (mirror of the library's CPU rules)",
            "fixtures": [{"fixture": "f", "default_simd": "neon", "scalar_simd": "scalar",
                          "status": status}]}  # fmt: skip


def v4_report(pair: str = "libvmaf.so.3", executed: dict | None = None, **sections) -> dict:
    report = good_gpu_report()
    report["schema_version"] = "4"
    report["library"] = library_block(pair)
    report["executed_dispatch"] = executed or executed_section()
    report.update(sections)
    return rehash(report)


@pytest.mark.parametrize("pair", ["libvmaf.so.3", "libvmafx.so.1", "unknown"])
def test_schema_4_reports_of_both_library_pairs_validate(tmp_path: Path, pair: str) -> None:
    write(tmp_path, GOOD_NAME, v4_report(pair))
    assert run(tmp_path) == 0


def test_schema_4_needs_its_sections_and_known_values(tmp_path: Path) -> None:
    report = v4_report()
    del report["library"]
    write(tmp_path, GOOD_NAME, rehash(report))
    assert run(tmp_path) == 1
    report = v4_report()
    del report["executed_dispatch"]
    write(tmp_path, GOOD_NAME, rehash(report))
    assert run(tmp_path) == 1
    write(tmp_path, GOOD_NAME, v4_report("libvmaf.so.2"))  # a pair no release ships
    assert run(tmp_path) == 1


def test_a_mismatched_executed_level_cannot_pass(tmp_path: Path) -> None:
    for status in ("mismatch", "not_reported"):
        write(tmp_path, GOOD_NAME, v4_report(executed=executed_section(status)))
        assert run(tmp_path) == 1
    failing = v4_report(executed=executed_section("mismatch"), verdict="fail",
                        failed_checks=["executed_dispatch"])  # fmt: skip
    write(tmp_path, GOOD_NAME, failing)
    assert run(tmp_path) == 0  # an honest failing report is accepted as a record


def test_errored_gpu_section_without_devices_renders_fail_row(tmp_path: Path) -> None:
    """An errored GPU section with `devices: []` (missing or malformed gpu-twins.json)
    still emits a failing row of that backend, keyed per host + backend."""
    older = good_gpu_report()
    older["generated_utc"] = "2026-10-01T10:00:00Z"
    older["gpu"] = {
        "status": "error",
        "backend": "sycl",
        "access": {"path": "drm"},
        "reason": "image/gpu-twins.json is absent or malformed",
        "devices": [],
    }
    older["verdict"], older["failed_checks"] = "fail", ["gpu"]
    newer = json.loads(json.dumps(older))
    newer["generated_utc"] = "2026-10-05T10:00:00Z"
    write(tmp_path, "2026-10-01-sycl-err.json", rehash(older))
    write(tmp_path, "2026-10-05-sycl-err.json", rehash(newer))
    assert run(tmp_path) == 0
    rows = [line for line in index.render(tmp_path).splitlines() if "data-hardware-row" in line]
    assert len(rows) == 2
    sycl = [line for line in rows if 'data-backend="sycl"' in line]
    cpu = [line for line in rows if 'data-backend="cpu"' in line]
    assert len(sycl) == len(cpu) == 1
    assert 'data-exactness="error" data-result="fail"' in sycl[0]
    assert "<td>sycl error</td>" in sycl[0]
    assert "no device result" in sycl[0]
    assert 'older: <a href="2026-10-01-sycl-err.json">2026-10-01</a>' in sycl[0]
    assert 'data-result="pass"' in cpu[0]


def test_no_device_gpu_section_renders_no_gpu_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`no_device` stays without a GPU row via `PASSING["gpu"]`; dropping it from
    `PASSING["gpu"]` (planted check) emits the fallback row."""
    report = good_gpu_report()
    report["gpu"] = {
        "status": "no_device",
        "backend": "sycl",
        "access": {"path": "none"},
        "reason": "no GPU device node is visible",
        "devices": [],
    }
    write(tmp_path, GOOD_NAME, rehash(report))
    assert run(tmp_path) == 0
    text = index.render(tmp_path)
    assert text.count("data-hardware-row") == 1
    assert 'data-backend="sycl"' not in text
    monkeypatch.setitem(index.PASSING, "gpu", ("pass", "not_applicable"))
    assert 'data-backend="sycl"' in index.render(tmp_path)


def _rendered_rows(directory: Path, backend: str | None = None) -> list[str]:
    """Rendered `<tr>` lines of `directory`, optionally filtered to one backend."""
    rows = [line for line in index.render(directory).splitlines() if "data-hardware-row" in line]
    if backend is None:
        return rows
    return [line for line in rows if f'data-backend="{backend}"' in line]


def test_failing_metal_without_equivalence_status_renders_fail_row(tmp_path: Path) -> None:
    """A failing `metal_gate` or `test_metal_*` unit test still emits a failing Metal
    row when `metal_equivalence` is absent or lacks `status`."""
    gate_fail = v2_report(
        metal_equivalence={},
        metal_gate={"status": "fail", "fixtures": []},
        verdict="fail",
        failed_checks=["metal_gate"],
    )
    write(tmp_path, GOOD_NAME, gate_fail)
    metal = _rendered_rows(tmp_path, "metal")
    assert len(metal) == 1
    assert 'data-exactness="not_measured" data-result="fail"' in metal[0]
    assert "<td>metal not_measured</td>" in metal[0]

    unit_fail = v2_report(metal_gate={"status": "pass", "fixtures": []})
    del unit_fail["metal_equivalence"]
    unit_fail["unit_tests"] = {
        **unit_fail["unit_tests"],
        "status": "fail",
        "results": {"test_scalar_parity": "pass", "test_metal_integer_adm_parity": "fail"},
    }
    unit_fail["verdict"], unit_fail["failed_checks"] = "fail", ["unit_tests"]
    write(tmp_path, GOOD_NAME, unit_fail)
    metal = _rendered_rows(tmp_path, "metal")
    cpu = _rendered_rows(tmp_path, "cpu")
    assert len(metal) == len(cpu) == 1
    assert 'data-exactness="not_measured" data-result="fail"' in metal[0]
    assert 'data-result="pass"' in cpu[0]


def _failed_check_fixtures() -> list[tuple[str, dict[str, Any], tuple[str, ...]]]:
    """Fixtures covering every `failed_checks` section name and unmapped names."""
    cases: list[tuple[str, dict[str, Any], tuple[str, ...]]] = []
    for section in ("dispatch_equivalence", "reference_equivalence", "golden_gate"):
        item = good_report()
        item[section] = {"status": "error"}
        item["verdict"], item["failed_checks"] = "fail", [section]
        cases.append((section, item, ("cpu",)))
    exec_fail = v4_report(
        executed=executed_section("mismatch"), verdict="fail", failed_checks=["executed_dispatch"]
    )
    cases.append(("executed_dispatch", exec_fail, ("cpu",)))
    tampered = good_report()
    tampered["image"]["files_match_build"] = False
    tampered["verdict"], tampered["failed_checks"] = "fail", ["image_files_match_build"]
    cases.append(("image_files_match_build", tampered, ("cpu",)))
    suite_only = good_report()
    suite_only["unit_tests"] = {
        **SUITE,
        "status": "fail",
        "results": {"test_scalar_parity": "pass"},
    }
    suite_only["verdict"], suite_only["failed_checks"] = "fail", ["unit_tests"]
    cases.append(("unit_tests_suite_only", suite_only, ("cpu",)))
    metal_equiv = v2_report(
        metal_equivalence={}, verdict="fail", failed_checks=["metal_equivalence"]
    )
    cases.append(("metal_equivalence_no_status", metal_equiv, ("metal",)))
    gpu_err = good_gpu_report()
    gpu_err["gpu"] = {"status": "error", "devices": []}
    gpu_err["image"]["gpu_backend"] = None
    gpu_err["verdict"], gpu_err["failed_checks"] = "fail", ["gpu"]
    cases.append(("gpu_without_backend", gpu_err, ("gpu",)))
    both = good_gpu_report()
    both["gpu"] = {"status": "error", "backend": "sycl", "devices": []}
    both["verdict"], both["failed_checks"] = "fail", ["gpu", "future_unmapped_section"]
    cases.append(("gpu_plus_unmapped_section", both, ("sycl", "cpu")))
    return cases


def test_every_failed_check_name_is_carried_by_a_failing_row(tmp_path: Path) -> None:
    """No name in `failed_checks` may vanish without an owning failing row."""
    for label, report, expected_backends in _failed_check_fixtures():
        for stale in tmp_path.glob("*.json"):
            stale.unlink()
        write(tmp_path, GOOD_NAME, report)
        rows = [line for line in index.render(tmp_path).splitlines() if "data-hardware-row" in line]
        failing = {
            match.group(1)
            for line in rows
            if 'data-result="fail"' in line
            and (match := re.search(r'data-backend="([^"]+)"', line))
        }
        assert set(expected_backends) <= failing, f"{label}: {failing}"


class _FragmentParser(HTMLParser):
    """Minimal HTML tree builder for exercising `hardware-reports.js` under Node."""

    VOID_TAGS = frozenset({"br", "input"})

    def __init__(self) -> None:
        """Initialize the synthetic `<article>` root and open-element stack."""
        super().__init__()
        self.root: dict[str, Any] = {"tag": "article", "attrs": {}, "text": "", "children": []}
        self.stack: list[dict[str, Any]] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Append an element node and push non-void elements onto the open stack."""
        node: dict[str, Any] = {
            "tag": tag,
            "attrs": {key: ("" if val is None else val) for key, val in attrs},
            "text": "",
            "children": [],
        }
        self.stack[-1]["children"].append(node)
        if tag not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        """Pop back to the matching open element."""
        if len(self.stack) > 1 and self.stack[-1]["tag"] == tag:
            self.stack.pop()

    def handle_data(self, data: str) -> None:
        """Accumulate text content on the current element."""
        self.stack[-1]["text"] += data


def _wrap_material_table(root: dict[str, Any]) -> dict[str, Any]:
    """Wrap `table:not([class])` in `.md-typeset__scrollwrap > .md-typeset__table`
    as Material for MkDocs does in the browser."""
    wrapped: list[dict[str, Any]] = []
    for child in root["children"]:
        if child["tag"] == "table" and "class" not in child["attrs"]:
            inner = {
                "tag": "div",
                "attrs": {"class": "md-typeset__table"},
                "text": "",
                "children": [child],
            }
            outer = {
                "tag": "div",
                "attrs": {"class": "md-typeset__scrollwrap"},
                "text": "",
                "children": [inner],
            }
            wrapped.append(outer)
        else:
            wrapped.append(child)
    return {**root, "children": wrapped}


_FILTER_HARNESS_JS = """\
"use strict";
const assert = require("node:assert");
const fs = require("node:fs");

class El {
  constructor(raw, parent) {
    this.tag = raw.tag.toLowerCase();
    this.attrs = Object.assign({}, raw.attrs || {});
    this.parentElement = parent || null;
    this.textContent = raw.text || "";
    this.listeners = {};
    this.children = (raw.children || []).map((c) => new El(c, this));
    this.value = this.attrs.value !== undefined ? this.attrs.value : "";
    if (this.tag === "select" && !("value" in this.attrs)) {
      const first = this.children.find((c) => c.tag === "option");
      this.value = first ? first.value : "";
    }
  }
  get hidden() { return Object.prototype.hasOwnProperty.call(this.attrs, "hidden"); }
  set hidden(v) { if (v) { this.attrs.hidden = ""; } else { delete this.attrs.hidden; } }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  dispatch(t) { for (const fn of this.listeners[t] || []) fn(); }
  matchesSingle(s) {
    const m = /^([a-z0-9]*)?(?:\\[([a-z0-9-]+)\\])?$/.exec(s);
    if (!m || (m[1] && this.tag !== m[1])) return false;
    return !m[2] || Object.prototype.hasOwnProperty.call(this.attrs, m[2]);
  }
  matchesSelector(sel) {
    return sel.split(",").some((part) => {
      const s = part.trim();
      if (!s.includes(" ")) return this.matchesSingle(s);
      const [anc, leaf] = s.split(/\\s+/);
      if (!this.matchesSingle(leaf)) return false;
      for (let p = this.parentElement; p; p = p.parentElement) {
        if (p.matchesSingle(anc)) return true;
      }
      return false;
    });
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      for (const c of n.children) {
        if (c.matchesSelector(sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const root = new El(JSON.parse(fs.readFileSync(process.argv[3], "utf8")), null);
globalThis.window = {};
globalThis.document = {
  readyState: "complete",
  querySelectorAll: (s) => root.querySelectorAll(s),
  querySelector: (s) => root.querySelector(s),
};
const panel = root.querySelector("[data-hardware-filter]");
assert.strictEqual(panel.hidden, true);
require(process.argv[2]);
assert.strictEqual(panel.hidden, false);
assert.strictEqual(panel.querySelector("[data-hardware-count]").textContent, "2 of 2 rows shown");
const backend = panel.querySelector("[data-hardware-backend]");
backend.value = "sycl";
backend.dispatch("change");
assert.strictEqual(panel.querySelector("[data-hardware-count]").textContent, "1 of 2 rows shown");
const rows = root.querySelectorAll("tbody tr[data-hardware-row]");
assert.strictEqual(rows.filter((r) => !r.hidden).length, 1);
const search = panel.querySelector("[data-hardware-search]");
search.value = "no-such-device";
search.dispatch("input");
assert.strictEqual(root.querySelector("[data-hardware-empty]").hidden, false);
"""


def test_filter_controls_hidden_in_html_and_unhidden_by_script(tmp_path: Path) -> None:
    """Controls render `hidden` for no-JS readers, CSS respects `[hidden]`, and
    `hardware-reports.js` unhides and filters the table after Material wraps it."""
    write(tmp_path, GOOD_NAME, good_gpu_report())
    rendered = index.render(tmp_path)
    assert '<div class="vx-hardware-filter" data-hardware-filter hidden>' in rendered
    css = (_ROOT / "docs" / "stylesheets" / "vmafx.css").read_text(encoding="utf-8")
    assert ".vx-hardware-filter:not([hidden])" in css
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    start = rendered.index("<div ")
    parser = _FragmentParser()
    parser.feed(rendered[start:])
    dom_path = tmp_path / "dom.json"
    dom_path.write_text(json.dumps(_wrap_material_table(parser.root)), encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(_FILTER_HARNESS_JS, encoding="utf-8")
    script = _ROOT / "docs" / "javascripts" / "hardware-reports.js"
    result = run_bounded(
        [node, str(harness), str(script), str(dom_path)],
        timeout_seconds=10.0,
        max_output_bytes=65536,
    )
    assert result.returncode == 0, result.stderr


def test_hardware_table_has_no_class_attribute(tmp_path: Path) -> None:
    """The table carries `data-hardware-table` and no `class`, so Material and
    `vmafx.css` style and wrap `table:not([class])`."""
    write(tmp_path, GOOD_NAME, good_gpu_report())
    rendered = index.render(tmp_path)
    assert "<table data-hardware-table>" in rendered
    assert "vx-hardware-table" not in rendered
    tables = re.findall(r"<table\b[^>]*>", rendered)
    assert tables == ["<table data-hardware-table>"]
