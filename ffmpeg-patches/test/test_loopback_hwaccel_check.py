# Copyright 2026 luoye-cpu
# SPDX-License-Identifier: EUPL-1.2
"""Behaviour tests for the loopback hwaccel checker, using a stub ffmpeg."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

CHECKER = REPO / "ffmpeg-patches/test/loopback_hwaccel_check.py"

STUB = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys

args = sys.argv[1:]
if os.environ.get("STUB_ARGV_LOG"):
    with open(os.environ["STUB_ARGV_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(args) + "\\n")


def fail(text):
    sys.stderr.write(text + "\\n")
    raise SystemExit(1)


def reject(text):
    sys.stderr.write(text + "\\n")
    if os.environ.get("STUB_REFUSED_SIGNAL"):
        os.kill(os.getpid(), 11)
    raise SystemExit(int(os.environ.get("STUB_REFUSED_RC", "1")))


def value(flag):
    try:
        return args[args.index(flag) + 1]
    except (ValueError, IndexError):
        return ""


if "-version" in args:
    if os.environ.get("STUB_VERSION_FAIL"):
        fail("boom")
    print("ffmpeg version 9.0.2")
    raise SystemExit(0)

if "-dec" not in args and value("-c:v") == "libx264":
    if os.environ.get("STUB_ENCODE_FAIL"):
        fail("Unknown encoder 'libx264'")
    out = pathlib.Path(args[-1])
    out.write_bytes(b"h264")
    raise SystemExit(0)

if "-init_hw_device" in args:
    if os.environ.get("STUB_GPU"):
        raise SystemExit(0)
    if os.environ.get("STUB_GPU_TEXT"):
        sys.stderr.write(os.environ["STUB_GPU_TEXT"] + "\\n")
    raise SystemExit(int(os.environ.get("STUB_GPU_RC", "1")))

if "-dec" in args and "-" not in args[: args.index("-dec")]:
    # FFmpeg's scheduler refuses a loopback decoder fed by its own filtergraph's output.
    fail("[SchFilterGraph] Transcoding graph has a cycle")

if value("-hwaccel").startswith("no-such"):
    reject(
        os.environ.get(
            "STUB_HWACCEL_TEXT",
            "Unrecognized hwaccel for a loopback decoder: " + value("-hwaccel"),
        )
    )

if value("-hwaccel_output_format").startswith("no-such"):
    reject(
        os.environ.get(
            "STUB_HWFMT_TEXT",
            "Unrecognised hwaccel output format: " + value("-hwaccel_output_format"),
        )
    )

if value("-hwaccel") == "vaapi" and value("-hwaccel_device"):
    # hwcontext_vaapi names the device it was asked to open.
    reject(
        os.environ.get(
            "STUB_VAAPI_TEXT",
            "No VA display found for device " + value("-hwaccel_device") + ".",
        )
    )

if value("-hwaccel_device") == "99":
    if not os.environ.get("STUB_GPU"):
        raise SystemExit(1)
    if os.environ.get("STUB_BAD_DEVICE_SIGNAL"):
        sys.stderr.write("Device creation failed: -2.\\n")
        os.kill(os.getpid(), 11)
    fail(os.environ.get("STUB_BAD_DEVICE_TEXT", "Device creation failed: -2."))

if value("-hwaccel") and value("-filter_complex") == "[dec:0]copy[f]":
    # GPU frames do not pass through copy in FFmpeg: exits 218 with no output.
    raise SystemExit(218)

if "hwdownload" in value("-filter_complex") and not value("-hwaccel"):
    text = os.environ.get(
        "STUB_HWDOWNLOAD_TEXT",
        "Impossible to convert between the formats supported by the filter and hwdownload",
    )
    if os.environ.get("STUB_HWDOWNLOAD_SIGNAL"):
        sys.stderr.write(text + "\\n")
        os.kill(os.getpid(), 11)
    if os.environ.get("STUB_HWDOWNLOAD_RC"):
        sys.stderr.write(text + "\\n")
        raise SystemExit(int(os.environ["STUB_HWDOWNLOAD_RC"]))
    fail(text)

frames = os.environ.get(
    "STUB_GPU_FRAMES" if value("-hwaccel") else "STUB_LOOPBACK_FRAMES", "6"
)
sys.stderr.write("frame=    6 fps=0.0 q=-1.0 size=N/A time=00:00:00.24 bitrate=N/A\\n")
sys.stderr.write(f"Output stream #1:0 (video): {frames} frames encoded; {frames} packets muxed\\n")
raise SystemExit(0)
"""


@unittest.skipIf(os.name == "nt", "the checker and its stub run on POSIX hosts")
class LoopbackHwaccelCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.stub = self.root / "ffmpeg"
        self.stub.write_text(STUB, encoding="utf-8")
        self.stub.chmod(0o755)
        yuv_dir = self.root / "yuv"
        yuv_dir.mkdir()
        (yuv_dir / "src01_hrc01_576x324.yuv").write_bytes(b"\0" * (576 * 324 * 3 // 2 * 6))
        self.yuv = yuv_dir
        self.summary = self.root / "summary.txt"

    def run_checker(
        self, ffmpeg: str | None = None, *extra: str, env: dict[str, str] | None = None
    ) -> object:
        command = [
            sys.executable,
            str(CHECKER),
            "--ffmpeg",
            ffmpeg or str(self.stub),
            "--yuv",
            str(self.yuv),
            "--summary-out",
            str(self.summary),
            *extra,
        ]
        environment = dict(os.environ)
        if env:
            environment.update(env)
        return run_command(
            command,
            allowed_executables=(sys.executable,),
            check=False,
            capture_output=True,
            text=True,
            timeout_seconds=30,
            env=environment,
        )

    def test_positive_software_path_reports_only_rows_that_ran(self) -> None:
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SKIP gpu branch", result.stdout)
        self.assertIn("software loopback round trip decodes 6 frames", result.stdout)
        self.assertNotIn("evidence=none", result.stdout)
        self.assertNotIn("loopback refuses a bogus -hwaccel_device", result.stdout)

    def test_version_failure_reports_no_evidence(self) -> None:
        result = self.run_checker(env={"STUB_VERSION_FAIL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL ffmpeg binary runs (-version)", result.stdout)
        self.assertIn("evidence=none", result.stdout)
        self.assertNotIn("loopback refuses an unrecognised", result.stdout)

    def test_missing_binary_is_a_fail_row_with_summary(self) -> None:
        result = self.run_checker("/nonexistent/ffmpeg-3351")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL ffmpeg binary runs (-version)", result.stdout)
        self.assertIn("No such file or directory", result.stdout)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assertIn("evidence=none", self.summary.read_text(encoding="utf-8"))

    def test_gpu_probe_failure_skip_reports_probe_reason(self) -> None:
        result = self.run_checker(env={"STUB_GPU_TEXT": "Cannot load libcuda.so.1"})
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("SKIP gpu branch", result.stdout)
        self.assertIn("Cannot load libcuda.so.1", result.stdout)
        self.assertNotIn("no cuda device on this runner", result.stdout)
        summary = self.summary.read_text(encoding="utf-8")
        self.assertIn("SKIP gpu branch", summary)
        self.assertIn("Cannot load libcuda.so.1", summary)

    def test_failing_rows_and_skip_reason_are_in_summary(self) -> None:
        result = self.run_checker(env={"STUB_LOOPBACK_FRAMES": "0"})
        self.assertEqual(result.returncode, 1, result.stdout)
        summary = self.summary.read_text(encoding="utf-8")
        self.assertIn("FAIL software loopback round trip decodes 6 frames", summary)
        self.assertIn("frames=0", summary)
        self.assertIn("SKIP gpu branch", summary)

    def test_gpu_round_trip_requires_hwdownload_nv12_filtergraph(self) -> None:
        log = self.root / "argv.jsonl"
        env = {"STUB_GPU": "1", "STUB_ARGV_LOG": str(log)}
        result = self.run_checker(None, "--require-gpu", env=env)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("FAIL", self.summary.read_text(encoding="utf-8"))
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        # The round trip is the last FFmpeg call; the bogus-device row runs before it.
        gpu = calls[-1]
        dec = gpu.index("-dec")
        self.assertEqual(
            gpu[dec - 4 : dec], ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"], gpu
        )
        graph = gpu[gpu.index("-filter_complex") + 1]
        self.assertEqual(graph, "[dec:0]hwdownload,format=nv12[f]")

    def test_nonexistent_device_is_checked_without_a_gpu(self) -> None:
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("SKIP gpu branch", result.stdout)
        self.assertIn("ok   loopback refuses a nonexistent -hwaccel_device", result.stdout)

    def test_nonexistent_device_must_be_named_in_the_diagnostic(self) -> None:
        for text in (
            "Device creation failed: -22.",
            "No VA display found for device (null).",
            "Unrecognised hwaccel output format: vaapi",
        ):
            with self.subTest(text=text):
                result = self.run_checker(env={"STUB_VAAPI_TEXT": text})
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("FAIL loopback refuses a nonexistent -hwaccel_device", result.stdout)

    def test_gpu_skip_can_be_required(self) -> None:
        result = self.run_checker(None, "--require-gpu")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL gpu device of type cuda usable", result.stdout)

    def test_round_trip_counts_the_loopback_output_not_the_encode(self) -> None:
        result = self.run_checker(env={"STUB_LOOPBACK_FRAMES": "0"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL software loopback round trip decodes 6 frames", result.stdout)
        self.assertIn("frames=0", result.stdout)

    def test_hwdownload_needs_its_own_diagnostic(self) -> None:
        result = self.run_checker(env={"STUB_HWDOWNLOAD_TEXT": "Error opening output file"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL software loopback frames are refused by hwdownload", result.stdout)

    def test_hwdownload_signal_death_is_a_fail(self) -> None:
        result = self.run_checker(env={"STUB_HWDOWNLOAD_SIGNAL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL software loopback frames are refused by hwdownload", result.stdout)

    def test_hwdownload_timeout_is_a_fail(self) -> None:
        result = self.run_checker(env={"STUB_HWDOWNLOAD_RC": "124"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL software loopback frames are refused by hwdownload", result.stdout)

    def test_refused_option_signal_death_is_a_fail(self) -> None:
        result = self.run_checker(env={"STUB_REFUSED_SIGNAL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL loopback refuses an unrecognised -hwaccel name", result.stdout)

    def test_refused_option_timeout_is_a_fail(self) -> None:
        result = self.run_checker(env={"STUB_REFUSED_RC": "124"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL loopback refuses an unrecognised -hwaccel name", result.stdout)

    def test_unknown_hwaccel_needs_the_patch_diagnostic(self) -> None:
        result = self.run_checker(env={"STUB_HWACCEL_TEXT": "Option not found"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL loopback refuses an unrecognised -hwaccel name", result.stdout)

    def test_unknown_output_format_needs_the_patch_diagnostic(self) -> None:
        result = self.run_checker(env={"STUB_HWFMT_TEXT": "Option not found"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL loopback refuses an unrecognised -hwaccel_output_format", result.stdout)

    def test_gpu_probe_timeout_is_a_fail(self) -> None:
        result = self.run_checker(env={"STUB_GPU_RC": "124"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL gpu probe of cuda could not run", result.stdout)

    def test_gpu_probe_launch_failure_is_a_fail(self) -> None:
        result = self.run_checker(env={"STUB_GPU_RC": "127"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL gpu probe of cuda could not run", result.stdout)

    def test_missing_fixture_is_a_fail_row(self) -> None:
        (self.yuv / "src01_hrc01_576x324.yuv").unlink()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL fixture present", result.stdout)
        self.assertIn("evidence=none", result.stdout)

    def test_failed_encode_is_a_fail_row(self) -> None:
        result = self.run_checker(env={"STUB_ENCODE_FAIL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL fixture encodes through libx264", result.stdout)
        self.assertNotIn("loopback refuses an unrecognised", result.stdout)

    def test_gpu_branch_runs_when_a_device_exists(self) -> None:
        result = self.run_checker(None, "--require-gpu", env={"STUB_GPU": "1"})
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ok   gpu round trip (-hwaccel cuda)", result.stdout)
        self.assertIn("ok   loopback refuses a bogus -hwaccel_device", result.stdout)
        self.assertIn("gpu=cuda ok", result.stdout)

    def test_gpu_round_trip_frame_mismatch_is_a_fail(self) -> None:
        result = self.run_checker(
            None, "--require-gpu", env={"STUB_GPU": "1", "STUB_GPU_FRAMES": "5"}
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL gpu round trip (-hwaccel cuda)", result.stdout)
        self.assertIn("frames=5, want=6", result.stdout)

    def test_bogus_device_needs_the_device_diagnostic(self) -> None:
        env = {"STUB_GPU": "1", "STUB_BAD_DEVICE_TEXT": "Error opening output file"}
        result = self.run_checker(None, "--require-gpu", env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL loopback refuses a bogus -hwaccel_device", result.stdout)

    def test_bogus_device_signal_death_is_a_fail(self) -> None:
        env = {"STUB_GPU": "1", "STUB_BAD_DEVICE_SIGNAL": "1"}
        result = self.run_checker(None, "--require-gpu", env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL loopback refuses a bogus -hwaccel_device", result.stdout)
