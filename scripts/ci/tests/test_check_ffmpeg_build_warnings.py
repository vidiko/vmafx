#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Exercise the one FFmpeg build-log warning scanner (issue 3361)."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "scripts/ci/check-ffmpeg-build-warnings.sh"
BASH = shutil.which("bash") or "/bin/bash"


class WarningScannerTests(unittest.TestCase):
    def run_scanner(self, *args: str, cwd: str | None = None) -> TextCommandResult:
        env = {**os.environ, "LC_ALL": "C"}
        bash_dir = str(Path(BASH).parent)
        env["PATH"] = bash_dir + os.pathsep + env.get("PATH", "")
        return run_command(
            [BASH, str(GATE), *args],
            allowed_executables=(BASH,),
            cwd=cwd,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout_seconds=60,
        )

    def test_clean_and_empty_logs_pass(self) -> None:
        for content in ("CC\tlibavfilter/vf_libvmaf.o\nLD\tffmpeg_g\n", ""):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as temporary:
                log = Path(temporary, "ffmpeg-build.log")
                log.write_text(content, encoding="utf-8")
                result = self.run_scanner(str(log))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")

    def test_warning_forms_fail_and_print_the_match(self) -> None:
        warning = "libavfilter/vf_libvmaf.c:211:13: warning: unused variable 'n'\n"
        for content in (
            warning,
            "WARNING: unknown option ignored\n",
            "vf_vmafx.c(12): warning #177: variable unused\n",
        ):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as temporary:
                log = Path(temporary, "ffmpeg-build.log")
                log.write_text(content, encoding="utf-8")
                result = self.run_scanner(str(log))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(content.strip(), result.stdout)

    def test_option_names_and_paths_are_not_warnings(self) -> None:
        for content in (
            "configure --fatal-warnings --enable-libvmafx\n",
            "CC\tlibavutil/warning_helper.o\n",
        ):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as temporary:
                log = Path(temporary, "ffmpeg-build.log")
                log.write_text(content, encoding="utf-8")
                result = self.run_scanner(str(log))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")

    def test_missing_log_is_a_scan_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = self.run_scanner(str(Path(temporary, "missing.log")))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("cannot read build log", result.stderr)

    def test_filter_keeps_only_patched_files(self) -> None:
        log_text = (
            "libavfilter/vf_libvmaf.c:211:13: warning: unused variable 'n'\n"
            "libavfilter/vf_other.c:88:5: warning: implicit conversion loses precision\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            log = directory / "ffmpeg-build.log"
            log.write_text(log_text, encoding="utf-8")
            patched = directory / "ffmpeg-patched-files.txt"
            patched.write_text("libavfilter/vf_libvmaf.c\n", encoding="utf-8")
            result = self.run_scanner(str(log), str(patched))
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("vf_libvmaf.c", result.stdout)
            self.assertNotIn("vf_other.c", result.stdout)

            patched.write_text("libavfilter/vf_unpatched.c\n", encoding="utf-8")
            result = self.run_scanner(str(log), str(patched))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout, "")

    def test_nul_byte_in_the_log_hides_no_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            log = directory / "ffmpeg-build.log"
            log.write_bytes(b"CC\tx.o\0\nlibavfilter/vf_libvmaf.c:1: warning: x\n")
            patched = directory / "ffmpeg-patched-files.txt"
            patched.write_text("libavfilter/vf_libvmaf.c\n", encoding="utf-8")
            for args in ((str(log),), (str(log), str(patched))):
                with self.subTest(arguments=len(args)):
                    result = self.run_scanner(*args)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("vf_libvmaf.c:1: warning: x", result.stdout)

    def test_empty_or_missing_filter_is_a_scan_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            log = directory / "ffmpeg-build.log"
            log.write_text("libavfilter/vf_libvmaf.c:1: warning: x\n", encoding="utf-8")
            for filter_path, content, message in (
                (directory / "empty.txt", "", "patched-file list is empty"),
                (directory / "blank.txt", " \n\t\n", "patched-file list is empty"),
                (directory / "missing.txt", None, "cannot read patched-file list"),
            ):
                with self.subTest(path=filter_path.name):
                    if content is not None:
                        filter_path.write_text(content, encoding="utf-8")
                    result = self.run_scanner(str(log), str(filter_path))
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(message, result.stderr)

    def test_unreadable_filter_is_a_scan_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            log = directory / "ffmpeg-build.log"
            log.write_text("libavfilter/vf_libvmaf.c:1: warning: x\n", encoding="utf-8")
            result = self.run_scanner(str(log), str(directory))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
