#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Python lock vulnerability gate: osv-scanner over every manifest hash lock.

The hash locks that ``requirements/locks/manifest.json`` names are in
Renovate's ``ignorePaths``, and Renovate's vulnerability alerts cover direct
dependencies only, so an advisory against a transitive pin stayed invisible
until the master Scorecard run counted it (filelock 4.2.7, 30 advisories in
nine locks). This gate scans each lock as a ``requirements.txt`` lockfile with
osv-scanner (``OSV_SCANNER_VERSION`` of build-config.env) and the repository's
``osv-scanner.toml``, so the pull request that adds or keeps a vulnerable pin
fails instead.

osv-scanner exit codes (docs/output.md of the pinned release): 0 packages found
and none vulnerable (after ``osv-scanner.toml`` ignores), 1 vulnerabilities
found, 127 a general error, 128 no packages found, every other code an error.
Only 0 and 1 are results. Any other code, output that is not the JSON report or
contains a malformed package row, or a lock or exact pin that is missing from
the report is exit 2, never a pass: a scan that did not run reports nothing.

Exit 0 clean, 1 a finding, 2 the scan did not complete.
Environment: ``OSV_SCANNER`` runs that executable instead of ``osv-scanner``
from PATH (tests).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.check_python_dependency_locks import ContractError, manifest_outputs
from scripts.lib.safe_subprocess import (
    CommandOutputLimitExceeded,
    CommandTimedOut,
    CommandValidationError,
)
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "build-config.env"
SCANNER_CONFIG = ROOT / "osv-scanner.toml"
# 20x the cold run over the 30 manifest locks, network lookups included: 3.0 s
# (2026-12-06); runner network is slower than the workstation.
SUBPROCESS_TIMEOUT_S = 60
VERSION_TIMEOUT_S = 30
MAX_OUTPUT_BYTES = 32 * 1_048_576
RESULT_CODES = frozenset({0, 1})
COMMENT_RE = re.compile(r"(?<!\S)#.*$")
PIN_RE = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(?:\[[A-Za-z0-9_,.\s-]+\])?==([^=\s;\\]+)"
)


def configured_version(config: Path = CONFIG) -> str:
    """Return ``OSV_SCANNER_VERSION`` of build-config.env, without the leading v."""
    match = re.search(r'^OSV_SCANNER_VERSION="v(\d+\.\d+\.\d+)"', config.read_text("utf-8"), re.M)
    if match is None:
        raise ValueError(f'{config}: no OSV_SCANNER_VERSION="vX.Y.Z"')
    return match.group(1)


def scanner() -> str:
    """Return the osv-scanner executable: ``OSV_SCANNER``, else the one on PATH."""
    return os.environ.get("OSV_SCANNER") or shutil.which("osv-scanner") or "osv-scanner"


def command(
    executable: str,
    locks: list[Path],
    scanner_config: Path = SCANNER_CONFIG,
) -> list[str]:
    """Build the osv-scanner argv that reports every package of every lock as JSON."""
    argv = [
        executable,
        "scan",
        "source",
        "--config",
        str(scanner_config),
        "--format",
        "json",
        "--all-packages",
    ]
    for lock in locks:
        argv += ["--lockfile", f"requirements.txt:{lock}"]
    return argv


def run_scanner(argv: list[str], timeout: int) -> tuple[int, str, str]:
    """Run osv-scanner from the repository root; return its exit code, stdout and stderr."""
    result = run_command(
        argv,
        allowed_executables=(argv[0],),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout_seconds=timeout,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    return result.returncode, result.stdout, result.stderr


def version_note(executable: str) -> str | None:
    """Name a scanner whose version differs from the pin, or that does not say its version."""
    expected = configured_version()
    code, out, _ = run_scanner([executable, "--version"], VERSION_TIMEOUT_S)
    match = re.search(r"^osv-scanner version: (\S+)\r?$", out, re.M)
    found = match.group(1) if code == 0 and match else "unknown"
    if found == expected:
        return None
    return f"osv-scanner {found} runs instead of the pinned {expected} (build-config.env)"


def sources(report: dict[str, Any]) -> dict[Path, list[dict[str, Any]]]:
    """Map each scanned lock path to its package entries."""
    found: dict[Path, list[dict[str, Any]]] = {}
    for result in report.get("results") or []:
        path = Path(result["source"]["path"]).resolve()
        found.setdefault(path, []).extend(result.get("packages") or [])
    return found


def _non_empty_str(value: Any, label: str) -> str:
    """Return a non-empty string field or raise ValueError."""
    if isinstance(value, str) and value:
        return value
    raise ValueError(f"{label} must be a non-empty string")


def _advisory_ids(entry: dict[str, Any]) -> tuple[str, str, list[str]]:
    """Validate one package row and return its (name, version, advisory ids)."""
    package = entry["package"]
    if not isinstance(package, dict):
        raise ValueError("package must be an object")
    name = _non_empty_str(package["name"], "package name")
    version = _non_empty_str(package["version"], "package version")
    vulns = entry.get("vulnerabilities", [])
    if not isinstance(vulns, list):
        raise ValueError("vulnerabilities must be a list")
    return name, version, [_non_empty_str(vuln["id"], "vulnerability id") for vuln in vulns]


def lock_advisories(entries: list[dict[str, Any]]) -> dict[tuple[str, str], set[str]]:
    """Group one lock's package rows by (name, version) and union their advisory ids."""
    merged: dict[tuple[str, str], set[str]] = {}
    for entry in entries:
        name, version, ids = _advisory_ids(entry)
        merged.setdefault((name, version), set()).update(ids)
    return merged


def pep503_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _logical_lock_lines(text: str) -> list[str]:
    """Join backslash-continued requirement lines and strip pip comments."""
    logical: list[str] = []
    pending: list[str] = []
    for raw in text.splitlines():
        if not raw.lstrip().startswith("#"):
            if raw.endswith("\\"):
                pending.append(raw[:-1])
                continue
            pending.append(raw)
        line = COMMENT_RE.sub("", " ".join(pending)).strip()
        pending.clear()
        if line:
            logical.append(line)
    if pending and (line := COMMENT_RE.sub("", " ".join(pending)).strip()):
        logical.append(line)
    return logical


def lock_pins(lock: Path) -> list[tuple[str, str]]:
    """Return the unique exact (name, version) pins of a requirements lock."""
    pins: dict[tuple[str, str], tuple[str, str]] = {}
    for line in _logical_lock_lines(lock.read_text("utf-8")):
        head = line.split(";", 1)[0].strip()
        match = PIN_RE.match(head)
        if match:
            name, version = match.group(1), match.group(2)
            pins.setdefault((pep503_name(name), version), (name, version))
    return list(pins.values())


def _judge_lock(lock: Path, entries: list[dict[str, Any]] | None) -> tuple[list[str], list[str]]:
    """Return (findings, scan gaps) for one requested lock."""
    if not entries:
        return [], [f"{lock}: not in the report, or no package read from it"]
    advisories_by_pkg = lock_advisories(entries)
    reported = {(pep503_name(name), version) for name, version in advisories_by_pkg}
    gaps = [
        f"{lock}: {name}=={version} not in the report"
        for name, version in lock_pins(lock)
        if (pep503_name(name), version) not in reported
    ]
    findings: list[str] = []
    for (name, version), advisories in advisories_by_pkg.items():
        if advisories:
            ids = sorted(advisories)
            findings.append(
                f"{lock}: {name}=={version} has {len(ids)} advisories: {' '.join(ids)}",
            )
    return findings, gaps


def judge(report: dict[str, Any], locks: list[Path]) -> tuple[list[str], list[str]]:
    """Return (findings, scan gaps) of a JSON report for the requested locks."""
    scanned = sources(report)
    unique_locks: dict[Path, Path] = {}
    for lock in locks:
        unique_locks.setdefault(lock.resolve(), lock)
    gaps: list[str] = []
    findings: list[str] = []
    for resolved, lock in unique_locks.items():
        lock_findings, lock_gaps = _judge_lock(lock, scanned.get(resolved))
        findings.extend(lock_findings)
        gaps.extend(lock_gaps)
    return findings, gaps


def default_locks() -> list[Path]:
    """Return every lock output the manifest names, as absolute paths."""
    return [ROOT / output for output in manifest_outputs(ROOT)]


def scan(locks: list[Path], scanner_config: Path = SCANNER_CONFIG) -> int:
    """Scan the locks; print findings and gaps; return the gate exit code."""
    executable = scanner()
    try:
        note = version_note(executable)
        code, out, err = run_scanner(
            command(executable, locks, scanner_config),
            SUBPROCESS_TIMEOUT_S,
        )
        report = json.loads(out) if code in RESULT_CODES else None
        verdict = judge(report, locks) if isinstance(report, dict) else None
    except (
        AttributeError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        TimeoutError,
        CommandValidationError,
        CommandTimedOut,
        CommandOutputLimitExceeded,
    ) as error:
        print(f"osv-lockfile-gate: the scan did not complete: {error!r}", file=sys.stderr)
        return 2
    if note:
        print(f"osv-lockfile-gate: {note}", file=sys.stderr)
    if verdict is None:
        sys.stderr.write(err)
        print(
            f"osv-lockfile-gate: osv-scanner exited {code} without a report",
            file=sys.stderr,
        )
        return 2
    findings, gaps = verdict
    for line in [*gaps, *findings]:
        print(f"osv-lockfile-gate: {line}", file=sys.stderr)
    if gaps or (code == 1) != bool(findings):
        print(
            f"osv-lockfile-gate: incomplete scan (osv-scanner exited {code})",
            file=sys.stderr,
        )
        return 2
    if findings:
        return 1
    print(f"osv-lockfile-gate: OK ({len(locks)} locks, no known vulnerability)")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the gate over the manifest locks or the named ones."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--lock",
        action="append",
        type=Path,
        default=[],
        help="scan this lock instead of the manifest locks (repeatable)",
    )
    parser.add_argument(
        "--scanner-config",
        type=Path,
        default=SCANNER_CONFIG,
        metavar="PATH",
        help="osv-scanner config file to pass as --config (default: osv-scanner.toml)",
    )
    args = parser.parse_args(argv)
    try:
        raw_locks = args.lock or default_locks()
        locks = list(dict.fromkeys(lock.resolve() for lock in raw_locks))
    except (ContractError, OSError, ValueError, KeyError) as error:
        print(
            f"osv-lockfile-gate: cannot read the lock manifest: {error}",
            file=sys.stderr,
        )
        return 2
    if not locks:
        print("osv-lockfile-gate: no lock to scan", file=sys.stderr)
        return 2
    return scan(locks, args.scanner_config.resolve())


if __name__ == "__main__":
    sys.exit(main())
