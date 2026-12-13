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
    if ids is not None:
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
        self.first.write_text("filelock==4.3.3\n", encoding="utf-8", newline="\n")
        self.second.write_text("nox==2026.4.10\n", encoding="utf-8", newline="\n")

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
        body.write_text(payload, encoding="utf-8", newline="\n")
        stub.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if sys.argv[1:] == ['--version']:\n"
            f"    print('osv-scanner version: {version}')\n"
            "    sys.exit(0)\n"
            f"sys.stdout.write(open({str(body)!r}, encoding='utf-8').read())\n"
            f"sys.exit({status})\n",
            encoding="utf-8",
            newline="\n",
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
        self.first.write_text("filelock==4.2.7\n", encoding="utf-8", newline="\n")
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

    def test_omitted_pin_in_scanned_lock_is_exit_2(self) -> None:
        """A two-pin lock whose report lists only one pin yields that gap and exits 2."""
        self.first.write_text(
            "# comment\n"
            "\n"
            "File.Lock==4.3.3 ; sys_platform == 'linux' \\\n"
            "    --hash=sha256:" + "0" * 64 + "\n"
            "urllib3==2.6.0 \\\n"
            "    --hash=sha256:" + "1" * 64 + "\n",
            encoding="utf-8",
            newline="\n",
        )
        partial = report(
            (self.first, [package("file_lock", "4.3.3")]),
            (self.second, [package("nox", "2026.4.10")]),
        )
        result = self.run_gate(json.dumps(partial), 0)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"{self.first}: urllib3==2.6.0 not in the report", result.stderr)
        self.assertNotIn("File.Lock==4.3.3 not in the report", result.stderr)

    def test_report_that_contradicts_the_exit_code_is_exit_2(self) -> None:
        vulnerable = report(
            (self.first, [package("filelock", "4.2.7", FILELOCK_IDS)]),
            (self.second, [package("nox", "2026.4.10")]),
        )
        cases = (
            ("filelock==4.2.7\n", json.dumps(vulnerable), 0),
            ("filelock==4.3.3\n", self.clean(), 1),
        )
        for pin, payload, status in cases:
            with self.subTest(status=status):
                self.first.write_text(pin, encoding="utf-8", newline="\n")
                result = self.run_gate(payload, status)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn("not in the report", result.stderr)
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

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="osv-gate-unit-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.first = self.tmp / "first.txt"
        self.second = self.tmp / "second.txt"
        self.third = self.tmp / "third.txt"
        self.first.write_text("filelock==4.2.7\n", encoding="utf-8", newline="\n")
        self.second.write_text("nox==2026.4.10\n", encoding="utf-8", newline="\n")
        self.third.write_text("urllib3==2.6.0\n", encoding="utf-8", newline="\n")

    def test_command_reports_every_package_of_every_lock(self) -> None:
        locks = [Path("a.txt"), Path("b.txt")]
        argv = self.gate.command("osv-scanner", locks)
        self.assertEqual(argv[:3], ["osv-scanner", "scan", "source"])
        self.assertIn("--all-packages", argv)
        self.assertEqual(argv[argv.index("--format") + 1], "json")
        self.assertEqual(argv[argv.index("--config") + 1], str(ROOT / "osv-scanner.toml"))
        lockfiles = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--lockfile"]
        self.assertEqual(lockfiles, ["requirements.txt:a.txt", "requirements.txt:b.txt"])

    def test_scanner_config_reaches_command_and_main(self) -> None:
        """--scanner-config overrides osv-scanner.toml in command() and through main()."""
        custom = self.tmp / "canary-osv-scanner.toml"
        custom.write_text("", encoding="utf-8", newline="\n")
        argv = self.gate.command("osv-scanner", [Path("a.txt")], custom)
        self.assertEqual(argv[argv.index("--config") + 1], str(custom))

        clean_payload = json.dumps(report((self.second.resolve(), [package("nox", "2026.4.10")])))
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], _timeout: int) -> tuple[int, str, str]:
            calls.append(cmd)
            if cmd[1:] == ["--version"]:
                return 0, f"osv-scanner version: {PINNED}\n", ""
            return 0, clean_payload, ""

        with (
            mock.patch.object(self.gate, "run_scanner", side_effect=fake_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            status = self.gate.main(["--lock", str(self.second), "--scanner-config", str(custom)])
        self.assertEqual(status, 0)
        scan_argv = calls[-1]
        self.assertEqual(scan_argv[scan_argv.index("--config") + 1], str(custom))

    def test_relative_scanner_config_resolves_from_the_caller_directory(self) -> None:
        """Relative --scanner-config resolves against the caller's working directory."""
        custom = self.tmp / "canary-osv-scanner.toml"
        custom.write_text("", encoding="utf-8", newline="\n")
        clean_payload = json.dumps(report((self.second.resolve(), [package("nox", "2026.4.10")])))
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], _timeout: int) -> tuple[int, str, str]:
            calls.append(cmd)
            if cmd[1:] == ["--version"]:
                return 0, f"osv-scanner version: {PINNED}\n", ""
            return 0, clean_payload, ""

        with (
            contextlib.chdir(self.tmp),
            mock.patch.object(self.gate, "run_scanner", side_effect=fake_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            status = self.gate.main(
                ["--lock", str(self.second), "--scanner-config", "canary-osv-scanner.toml"]
            )
        self.assertEqual(status, 0)
        scan_argv = calls[-1]
        self.assertEqual(scan_argv[scan_argv.index("--config") + 1], str(custom.resolve()))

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
        payload = report(
            (self.first, [package("filelock", "4.2.7", list(reversed(FILELOCK_IDS)))]),
            (self.second, [package("nox", "2026.4.10")]),
        )
        findings, gaps = self.gate.judge(payload, [self.first, self.second, self.third])
        self.assertEqual(
            findings,
            [f"{self.first}: filelock==4.2.7 has 2 advisories: {' '.join(FILELOCK_IDS)}"],
        )
        self.assertEqual(gaps, [f"{self.third}: not in the report, or no package read from it"])

    def test_judge_with_no_results_names_every_lock(self) -> None:
        locks = [self.first]
        self.assertEqual(
            self.gate.judge({"results": None}, locks)[1],
            [f"{locks[0]}: not in the report, or no package read from it"],
        )

    def test_judge_merges_duplicate_lock_results(self) -> None:
        """Multiple result blocks for one lock path keep every block's packages."""
        self.first.write_text("filelock==4.2.7\nnox==2026.4.10\n", encoding="utf-8", newline="\n")
        payload = report(
            (self.first, [package("filelock", "4.2.7", FILELOCK_IDS)]),
            (self.first, [package("nox", "2026.4.10")]),
        )
        findings, gaps = self.gate.judge(payload, [self.first])
        self.assertEqual(
            findings,
            [f"{self.first}: filelock==4.2.7 has 2 advisories: {' '.join(FILELOCK_IDS)}"],
        )
        self.assertEqual(gaps, [])

    def test_judge_reports_omitted_pin_and_folds_pep503_names(self) -> None:
        """A two-pin lock whose report lists only one pin reports the missing pin as a gap."""
        self.first.write_text(
            "# lock header\n"
            "\n"
            "Zope.Interface==8.0 ; python_version >= '3.11' \\\n"
            "    --hash=sha256:" + "a" * 64 + "\n"
            "nox==2026.4.10 \\\n"
            "    --hash=sha256:" + "b" * 64 + "\n",
            encoding="utf-8",
            newline="\n",
        )
        partial = report((self.first.resolve(), [package("zope_interface", "8.0")]))
        findings, gaps = self.gate.judge(partial, [self.first])
        self.assertEqual(findings, [])
        self.assertEqual(gaps, [f"{self.first}: nox==2026.4.10 not in the report"])

        def fake_run(cmd: list[str], _timeout: int) -> tuple[int, str, str]:
            if cmd[1:] == ["--version"]:
                return 0, f"osv-scanner version: {PINNED}\n", ""
            return 0, json.dumps(partial), ""

        stderr = io.StringIO()
        with (
            mock.patch.object(self.gate, "run_scanner", side_effect=fake_run),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(self.gate.scan([self.first]), 2)
        self.assertIn(f"{self.first}: nox==2026.4.10 not in the report", stderr.getvalue())

    @staticmethod
    def _rejected_package_rows() -> list[tuple[str, dict[str, Any]]]:
        """Return malformed package/vulnerability shapes that lock_advisories() must reject."""
        base = {"name": "nox", "version": "2026.4.10"}
        bad_vulns: tuple[Any, ...] = ("", {}, 0, False, None, 1, "GHSA-1")
        bad_text: tuple[Any, ...] = (None, "", 0, False, [], {})
        rows: list[tuple[str, dict[str, Any]]] = [
            (f"vulns={bad!r}", {"package": dict(base), "vulnerabilities": bad}) for bad in bad_vulns
        ]
        rows.extend(
            (f"name={bad!r}", {"package": {"name": bad, "version": "2026.4.10"}})
            for bad in bad_text
        )
        rows.extend(
            (f"version={bad!r}", {"package": {"name": "nox", "version": bad}}) for bad in bad_text
        )
        rows.append(("vuln_id=empty", {"package": dict(base), "vulnerabilities": [{"id": ""}]}))
        rows.append(("vuln_id=none", {"package": dict(base), "vulnerabilities": [{"id": None}]}))
        return rows

    def test_malformed_package_or_vulnerabilities_rows_exit_2(self) -> None:
        """Non-list vulnerabilities or empty/non-string name or version exit 2."""
        for label, bad_entry in self._rejected_package_rows():
            with self.subTest(case=label):
                payload = json.dumps(report((self.second.resolve(), [bad_entry])))

                def fake_run(
                    cmd: list[str],
                    _timeout: int,
                    body: str = payload,
                ) -> tuple[int, str, str]:
                    if cmd[1:] == ["--version"]:
                        return 0, f"osv-scanner version: {PINNED}\n", ""
                    return 0, body, ""

                stderr = io.StringIO()
                with (
                    mock.patch.object(self.gate, "run_scanner", side_effect=fake_run),
                    contextlib.redirect_stderr(stderr),
                ):
                    self.assertEqual(self.gate.scan([self.second]), 2)
                self.assertIn("the scan did not complete", stderr.getvalue())

        self.assertEqual(
            self.gate.lock_advisories(
                [package("nox", "2026.4.10"), package("nox", "2026.4.10", [])],
            ),
            {("nox", "2026.4.10"): set()},
        )

    def test_judge_prints_one_line_per_lock_and_package(self) -> None:
        """Repeated locks and duplicate package rows union disjoint advisory ids."""
        payload = report(
            (self.first, [package("filelock", "4.2.7", [FILELOCK_IDS[1]])]),
            (
                self.first,
                [
                    package("filelock", "4.2.7", [FILELOCK_IDS[0]]),
                    package("filelock", "4.2.7", []),
                ],
            ),
        )
        findings, gaps = self.gate.judge(payload, [self.first, self.first])
        self.assertEqual(
            findings,
            [f"{self.first}: filelock==4.2.7 has 2 advisories: {' '.join(FILELOCK_IDS)}"],
        )
        self.assertEqual(gaps, [])
        self.assertEqual(
            self.gate.judge(report(), [self.third, self.third]),
            ([], [f"{self.third}: not in the report, or no package read from it"]),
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
            scan.assert_called_once_with([path.resolve()], self.gate.SCANNER_CONFIG)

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
