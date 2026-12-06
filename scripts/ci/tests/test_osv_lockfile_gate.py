#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""scripts/ci/osv-lockfile-gate.py against a stand-in osv-scanner.

The stand-in prints an osv-scanner 2.7.1 JSON report (``--format json
--all-packages``) and exits as told, so every branch of the gate runs without
the network: a vulnerable pin fails, a clean scan passes, and every way a scan
can fail to complete (another exit code, no report, a lock missing from the
report or read as empty, a report that contradicts the exit code) is exit 2.
The real scanner's run against a planted filelock 4.2.7 lock is the canary step
of the security-scans workflow, recorded in
docs/development/dependency-advisories.md.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci.check_python_dependency_locks import ContractError
from scripts.lib.safe_subprocess import TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "scripts/ci/osv-lockfile-gate.py"
SCRIPT_TIMEOUT_S = 60
PINNED = "2.7.1"
FILELOCK_IDS = ["GHSA-22wc-j8c9-7gxg", "GHSA-386w-3w6q-9c53"]
STAND_IN_SKIP = (
    "the stand-in scanner is a shebang script; the in-process tests cover the report logic"
)


def load_gate() -> Any:
    """Import the hyphenated gate script as a module for in-process tests."""
    spec = importlib.util.spec_from_file_location("osv_lockfile_gate", GATE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def package(name: str, version: str, ids: list[str] | None = None) -> dict[str, Any]:
    """Return one package entry of an osv-scanner JSON result."""
    entry: dict[str, Any] = {"package": {"name": name, "version": version, "ecosystem": "PyPI"}}
    if ids:
        entry["vulnerabilities"] = [{"id": osv_id} for osv_id in ids]
    return entry


def report(*sources: tuple[Path, list[dict[str, Any]]]) -> dict[str, Any]:
    """Return an osv-scanner JSON report with one result per (lock, packages)."""
    return {
        "results": [
            {"source": {"path": str(path), "type": "lockfile"}, "packages": packages}
            for path, packages in sources
        ]
    }


@unittest.skipIf(os.name == "nt", STAND_IN_SKIP)
class OsvLockfileGate(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="osv-gate-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.first = self.tmp / "first.txt"
        self.second = self.tmp / "second.txt"
        self.first.write_text("filelock==4.2.7\n", encoding="utf-8")
        self.second.write_text("nox==2026.4.10\n", encoding="utf-8")

    def run_gate(
        self,
        payload: str,
        status: int,
        version: str = PINNED,
        scanner: Path | None = None,
    ) -> TextCommandResult:
        """Execute the gate over the two temporary locks with a stand-in scanner."""
        stub = self.tmp / "osv-scanner"
        body = self.tmp / "out.json"
        body.write_text(payload, encoding="utf-8")
        stub.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if sys.argv[1:] == ['--version']:\n"
            f"    print('osv-scanner version: {version}')\n"
            "    sys.exit(0)\n"
            f"sys.stdout.write(open({str(body)!r}, encoding='utf-8').read())\n"
            f"sys.exit({status})\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, OSV_SCANNER=str(scanner or stub))
        return run_command(
            [
                sys.executable,
                str(GATE),
                "--lock",
                str(self.first),
                "--lock",
                str(self.second),
            ],
            allowed_executables=(sys.executable,),
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout_seconds=SCRIPT_TIMEOUT_S,
        )

    def clean(self) -> str:
        return json.dumps(
            report(
                (self.first, [package("filelock", "4.3.3")]),
                (self.second, [package("nox", "2026.4.10")]),
            )
        )

    def test_clean_scan_passes(self) -> None:
        result = self.run_gate(self.clean(), 0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK (2 locks, no known vulnerability)", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_planted_vulnerable_pin_fails(self) -> None:
        payload = report(
            (self.first, [package("filelock", "4.2.7", FILELOCK_IDS)]),
            (self.second, [package("nox", "2026.4.10")]),
        )
        result = self.run_gate(json.dumps(payload), 1)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"{self.first}: filelock==4.2.7 has 2 advisories: ", result.stderr)
        self.assertIn(" ".join(FILELOCK_IDS), result.stderr)
        self.assertNotIn("OK", result.stdout)

    def test_scanner_errors_never_pass(self) -> None:
        for status in (2, 126, 127, 128, 129, 255):
            with self.subTest(status=status):
                result = self.run_gate(self.clean(), status)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"osv-scanner exited {status} without a report", result.stderr)

    def test_output_that_is_not_a_report_is_exit_2(self) -> None:
        for payload in ("", "not json", "[]", '{"results": [{"packages": []}]}'):
            with self.subTest(payload=payload):
                result = self.run_gate(payload, 0)
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_non_dict_package_entry_is_exit_2(self) -> None:
        """A non-dict element in a lock's packages list exits 2 instead of crashing."""
        payload = json.dumps(
            {
                "results": [
                    {"source": {"path": str(self.first), "type": "lockfile"}, "packages": [1]},
                    {
                        "source": {"path": str(self.second), "type": "lockfile"},
                        "packages": [package("nox", "2026.4.10")],
                    },
                ]
            }
        )
        result = self.run_gate(payload, 1)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("the scan did not complete", result.stderr)

    def test_package_row_without_a_package_is_exit_2(self) -> None:
        """A package row missing its package mapping exits 2 on a clean scanner code."""
        payload = report((self.first, [{}]), (self.second, [package("nox", "2026.4.10")]))
        result = self.run_gate(json.dumps(payload), 0)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("the scan did not complete", result.stderr)

    def test_lock_missing_from_the_report_is_exit_2(self) -> None:
        payload = report((self.first, [package("filelock", "4.3.3")]))
        result = self.run_gate(json.dumps(payload), 0)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(
            f"{self.second}: not in the report, or no package read from it",
            result.stderr,
        )

    def test_lock_read_as_empty_is_exit_2(self) -> None:
        payload = report((self.first, [package("filelock", "4.3.3")]), (self.second, []))
        result = self.run_gate(json.dumps(payload), 0)
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_report_that_contradicts_the_exit_code_is_exit_2(self) -> None:
        vulnerable = report(
            (self.first, [package("filelock", "4.2.7", FILELOCK_IDS)]),
            (self.second, [package("nox", "2026.4.10")]),
        )
        for payload, status in ((json.dumps(vulnerable), 0), (self.clean(), 1)):
            with self.subTest(status=status):
                result = self.run_gate(payload, status)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(f"incomplete scan (osv-scanner exited {status})", result.stderr)

    def test_missing_scanner_is_exit_2(self) -> None:
        result = self.run_gate(self.clean(), 0, scanner=self.tmp / "absent")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("the scan did not complete", result.stderr)

    def test_other_scanner_version_is_named(self) -> None:
        result = self.run_gate(self.clean(), 0, version="2.6.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("osv-scanner 2.6.0 runs instead of the pinned 2.7.1", result.stderr)


class OsvLockfileGateInProcess(unittest.TestCase):
    gate = load_gate()

    def test_command_reports_every_package_of_every_lock(self) -> None:
        locks = [Path("a.txt"), Path("b.txt")]
        argv = self.gate.command("osv-scanner", locks)
        self.assertEqual(argv[:3], ["osv-scanner", "scan", "source"])
        self.assertIn("--all-packages", argv)
        self.assertEqual(argv[argv.index("--format") + 1], "json")
        self.assertEqual(argv[argv.index("--config") + 1], str(ROOT / "osv-scanner.toml"))
        lockfiles = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--lockfile"]
        self.assertEqual(lockfiles, ["requirements.txt:a.txt", "requirements.txt:b.txt"])

    def test_default_locks_are_every_manifest_output(self) -> None:
        manifest = json.loads((ROOT / "requirements/locks/manifest.json").read_text("utf-8"))
        expected = [ROOT / entry["output"] for entry in manifest["locks"]]
        self.assertEqual(self.gate.default_locks(), expected)
        self.assertTrue(all(path.is_file() for path in expected))

    def test_configured_version_is_the_build_config_pin(self) -> None:
        self.assertEqual(self.gate.configured_version(), PINNED)

    def test_configured_version_refuses_a_missing_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "build-config.env"
            config.write_text('OSV_SCANNER_VERSION="2.7.1"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                self.gate.configured_version(config)

    def test_judge_sorts_findings_and_gaps(self) -> None:
        first, second, third = (
            Path("/x/first.txt"),
            Path("/x/second.txt"),
            Path("/x/third.txt"),
        )
        payload = report(
            (first, [package("filelock", "4.2.7", list(reversed(FILELOCK_IDS)))]),
            (second, [package("nox", "2026.4.10")]),
        )
        findings, gaps = self.gate.judge(payload, [first, second, third])
        self.assertEqual(
            findings,
            [f"{first}: filelock==4.2.7 has 2 advisories: {' '.join(FILELOCK_IDS)}"],
        )
        self.assertEqual(gaps, [f"{third}: not in the report, or no package read from it"])

    def test_judge_with_no_results_names_every_lock(self) -> None:
        locks = [Path("/x/first.txt")]
        self.assertEqual(
            self.gate.judge({"results": None}, locks)[1],
            [f"{locks[0]}: not in the report, or no package read from it"],
        )

    def test_judge_merges_duplicate_lock_results(self) -> None:
        """Multiple result blocks for one lock path keep every block's packages."""
        first = Path("/x/first.txt")
        payload = report(
            (first, [package("filelock", "4.2.7", FILELOCK_IDS)]),
            (first, [package("nox", "2026.4.10")]),
        )
        findings, gaps = self.gate.judge(payload, [first])
        self.assertEqual(
            findings,
            [f"{first}: filelock==4.2.7 has 2 advisories: {' '.join(FILELOCK_IDS)}"],
        )
        self.assertEqual(gaps, [])

    def test_judge_prints_one_line_per_lock_and_package(self) -> None:
        """Repeated locks and duplicate package rows produce one finding or gap per lock."""
        first = Path("/x/first.txt")
        third = Path("/x/third.txt")
        payload = report(
            (first, [package("filelock", "4.2.7", [FILELOCK_IDS[0]])]),
            (first, [package("filelock", "4.2.7", FILELOCK_IDS)]),
        )
        findings, gaps = self.gate.judge(payload, [first, first])
        self.assertEqual(
            findings,
            [f"{first}: filelock==4.2.7 has 2 advisories: {' '.join(FILELOCK_IDS)}"],
        )
        self.assertEqual(gaps, [])
        self.assertEqual(
            self.gate.judge(report(), [third, third]),
            ([], [f"{third}: not in the report, or no package read from it"]),
        )

    def test_repeated_lock_is_scanned_once(self) -> None:
        """Repeating --lock for the same file scans its resolved path once."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock.txt"
            path.write_text("nox==2026.4.10\n", encoding="utf-8", newline="\n")
            with mock.patch.object(self.gate, "scan", return_value=0) as scan:
                self.assertEqual(
                    self.gate.main(["--lock", str(path), "--lock", str(path)]),
                    0,
                )
            scan.assert_called_once_with([path.resolve()])

    def test_manifest_contract_error_is_exit_2(self) -> None:
        """A manifest ContractError exits 2 rather than crashing with exit 1."""
        with (
            mock.patch.object(
                self.gate,
                "manifest_outputs",
                side_effect=ContractError("bad manifest"),
            ),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(self.gate.main([]), 2)

    def test_empty_manifest_is_exit_2(self) -> None:
        """An empty manifest lock list exits 2 before invoking scan()."""
        stderr = io.StringIO()
        with (
            mock.patch.object(self.gate, "manifest_outputs", return_value=[]),
            mock.patch.object(self.gate, "scan") as scan,
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(self.gate.main([]), 2)
        scan.assert_not_called()
        self.assertIn("osv-lockfile-gate: no lock to scan", stderr.getvalue())

    def test_version_note_accepts_crlf_version_line(self) -> None:
        """Windows CRLF --version output matches the pin and names any other version."""
        with mock.patch.object(
            self.gate,
            "run_scanner",
            return_value=(0, "osv-scanner version: 2.7.1\r\n", ""),
        ):
            self.assertIsNone(self.gate.version_note("osv-scanner"))
        with mock.patch.object(
            self.gate,
            "run_scanner",
            return_value=(0, "osv-scanner version: 2.6.0\r\n", ""),
        ):
            note = self.gate.version_note("osv-scanner")
        self.assertIsNotNone(note)
        self.assertIn("2.6.0", note or "")


if __name__ == "__main__":
    unittest.main()
