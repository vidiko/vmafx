#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The declared lint exception list.

A standard binds every tracked file. A file that cannot meet one (a byte-locked mirror, a
third-party source that carries no notice) is named here, once, per rule:

    .config/lint-exceptions.d/<rule>.toml

    [[exception]]
    path = "core/src/interop/pelorus_version.c"     # one tracked file, never a pattern
    reason = "byte-identical mirror of vidiko/pelorus (ADR-1113)"
    expires = 2026-12-31                            # the day the exception stops holding

An exception stops holding on its ``expires`` date: ``filter`` no longer drops the file, so
the gate that consulted the list fails on it, and ``check`` reports the entry. ``check`` also
fails on a missing field, a rule that differs from the file name, a path that is not one
tracked file, a duplicate, and an expiry further out than ``MAX_DAYS`` (an exception is a
debt with a due date, not a tier).

A rule has one entry per file. A rule listed in ``PART_KEYS`` excepts one named part of a
file instead (``hosted-runner-label``: one job of a workflow file, key ``job``), so two
entries of that rule may name the same file when their parts differ; the same file and part
twice is a duplicate.

The root ``osv-scanner.toml`` carries advisory exceptions. osv-scanner reads ``ignoreUntil``
itself, but no CI job runs osv-scanner, so the date is enforced here.

The root ``exceptions.yaml`` carries code-scanning findings that name no file. ``check``
holds each entry to its fields, its praetor category (A-D) with the interval of that
category, and its ``expires`` date.

Usage:
    lint_exceptions.py check
    lint_exceptions.py filter <rule> -- <file>...   # print the files the rule still reads
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
LIST_DIR = Path(".config/lint-exceptions.d")
OSV_FILE = Path("osv-scanner.toml")
ROOT_FILE = Path("exceptions.yaml")
ROOT_REQUIRED = ("rule", "category", "entered", "expires", "reason")
# Longest interval per praetor category; an A entry states its own, up to MAX_DAYS.
CATEGORY_DAYS = {"A": None, "B": 3, "C": 10, "D": 120}
MAX_DAYS = 400
MAX_ENTRIES = 4096
YAML_MERGE_TAG = "tag:yaml.org,2002:merge"
MAX_NODES = 65536  # YAML nodes read from the root exceptions.yaml
CHECK_ARGC = 2  # lint_exceptions.py check
FILTER_ARGC = 4  # lint_exceptions.py filter <rule> --
REQUIRED = ("path", "reason", "expires")
GLOB_CHARS = frozenset("*?[]{}")
# Rules whose entry excepts one part of a file, and the key that names the part.
PART_KEYS = {"hosted-runner-label": "job"}


@dataclass(frozen=True)
class Entry:
    """One declared exception."""

    rule: str
    path: str
    reason: str
    expires: dt.date
    part: str = ""  # the part of the file a ``PART_KEYS`` rule excepts, else empty
    category: str = ""  # praetor's rectification category (A-D), when the rule needs one
    entered: dt.date | None = None  # the day the entry was written, with ``category``


def today() -> dt.date:
    """Today's date; ``LINT_EXCEPTIONS_TODAY`` (ISO) overrides it for tests."""
    override = os.environ.get("LINT_EXCEPTIONS_TODAY")
    return dt.date.fromisoformat(override) if override else dt.date.today()


def load(root: Path = ROOT) -> tuple[list[Entry], list[str]]:
    """Read every rule file; return the entries and the findings of malformed ones."""
    entries: list[Entry] = []
    findings: list[str] = []
    for file in sorted((root / LIST_DIR).glob("*.toml")):
        rule = file.stem
        try:
            data = tomllib.loads(file.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, OSError) as exc:
            findings.append(f"{file.name}: unreadable: {exc}")
            continue
        for index, raw in enumerate(data.get("exception", [])[:MAX_ENTRIES], start=1):
            where = f"{file.name} entry {index}"
            missing = [key for key in REQUIRED if not raw.get(key)]
            if missing or not isinstance(raw.get("expires"), dt.date):
                findings.append(f"{where}: needs {', '.join(REQUIRED)} (expires a TOML date)")
                continue
            if raw.get("rule", rule) != rule:
                findings.append(
                    f"{where}: rule {raw['rule']!r} differs from the file name {rule!r}"
                )
                continue
            key = PART_KEYS.get(rule)
            part = str(raw.get(key, "")) if key else ""
            entered = raw.get("entered")
            entries.append(
                Entry(
                    rule,
                    str(raw["path"]),
                    str(raw["reason"]),
                    raw["expires"],
                    part,
                    str(raw.get("category", "")),
                    entered if isinstance(entered, dt.date) else None,
                )
            )
    return entries, findings


def tracked_files(root: Path = ROOT) -> frozenset[str]:
    """Every tracked path of the repository."""
    git = shutil.which("git")
    if git is None:
        raise SystemExit("lint_exceptions: git not found on PATH")
    out = subprocess.run(  # noqa: S603 -- resolved git, fixed argv
        [git, "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    return frozenset(p for p in out.decode("utf-8", "surrogateescape").split("\0") if p)


def validate(entries: list[Entry], tracked: frozenset[str], now: dt.date) -> list[str]:
    """Findings for a parsed list: stale, expired, over-long, pattern or duplicate entries."""
    findings: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in entries:
        label = f"{entry.rule}: {entry.path}" + (f" ({entry.part})" if entry.part else "")
        if (entry.rule, entry.path, entry.part) in seen:
            findings.append(f"{label}: declared twice")
        seen.add((entry.rule, entry.path, entry.part))
        if (
            GLOB_CHARS & set(entry.path)
            or entry.path.startswith("/")
            or ".." in entry.path.split("/")
        ):
            findings.append(f"{label}: a path names one tracked file, not a pattern")
        elif entry.path not in tracked:
            findings.append(f"{label}: not a tracked file (remove the entry)")
        if entry.expires < now:
            findings.append(f"{label}: expired on {entry.expires}")
        elif (entry.expires - now).days > MAX_DAYS:
            findings.append(f"{label}: expires {entry.expires}, more than {MAX_DAYS} days out")
    return findings


def _check_osv_entry(raw: object, index: int, seen: set[str], now: dt.date) -> list[str]:
    """Validate one IgnoredVulns entry from osv-scanner.toml."""
    if not isinstance(raw, dict):
        return [f"osv-scanner.toml entry {index}: needs id, reason, ignoreUntil (a TOML date)"]
    raw_id = raw.get("id")
    vuln_id = raw_id.strip() if isinstance(raw_id, str) else ""
    where = f"osv-scanner.toml {vuln_id}" if vuln_id else f"osv-scanner.toml entry {index}"
    raw_reason = raw.get("reason")
    reason_ok = isinstance(raw_reason, str) and bool(raw_reason.strip())
    until = raw.get("ignoreUntil")
    if not vuln_id or not reason_ok or type(until) is not dt.date:
        return [f"{where}: needs id, reason, ignoreUntil (a TOML date)"]
    findings: list[str] = []
    if vuln_id in seen:
        findings.append(f"osv-scanner.toml {vuln_id}: declared twice")
    seen.add(vuln_id)
    if until < now:
        findings.append(f"osv-scanner.toml {vuln_id}: expired on {until}")
    elif (until - now).days > MAX_DAYS:
        findings.append(
            f"osv-scanner.toml {vuln_id}: expires {until}, more than {MAX_DAYS} days out"
        )
    return findings


def osv_findings(root: Path, now: dt.date) -> list[str]:
    """Findings for root osv-scanner.toml: missing fields, expired or over-long dates."""
    target = root / OSV_FILE
    if not target.is_file():
        return []
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError) as exc:
        return [f"osv-scanner.toml: unreadable: {exc}"]
    raw_list = data.get("IgnoredVulns", [])
    if not isinstance(raw_list, list):
        return ["osv-scanner.toml: IgnoredVulns must be a list"]
    findings: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_list[:MAX_ENTRIES], start=1):
        findings.extend(_check_osv_entry(raw, index, seen, now))
    return findings


def _iso_date(value: object) -> dt.date | None:
    """A date from a YAML date or an ISO string, else ``None``."""
    if type(value) is dt.date:
        return value
    try:
        return dt.date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _check_root_entry(raw: object, index: int, seen: set[str], now: dt.date) -> list[str]:
    """Validate one entry of the root exceptions.yaml."""
    fields = raw if isinstance(raw, dict) else {}
    rule = str(fields.get("rule") or "").strip()
    where = f"{ROOT_FILE} {rule}" if rule else f"{ROOT_FILE} entry {index}"
    entered, expires = _iso_date(fields.get("entered")), _iso_date(fields.get("expires"))
    texts = [fields.get(key) for key in ("rule", "category", "reason")]
    if (
        entered is None
        or expires is None
        or not all(isinstance(t, str) and t.strip() for t in texts)
    ):
        return [f"{where}: needs {', '.join(ROOT_REQUIRED)} (entered and expires ISO dates)"]
    if set(fields) != set(ROOT_REQUIRED):
        return [f"{where}: unknown key (a finding with a file belongs in {LIST_DIR})"]
    category = str(fields["category"])
    if category not in CATEGORY_DAYS:
        return [f"{where}: category {category!r} is not one of {', '.join(CATEGORY_DAYS)}"]
    findings = [f"{where}: declared twice"] if rule in seen else []
    seen.add(rule)
    days = (expires - entered).days
    cap = CATEGORY_DAYS[category] or MAX_DAYS
    if not 0 <= days <= cap:
        findings.append(
            f"{where}: {days} days from entered to expires, category {category}: 0 to {cap}"
        )
    if entered > now:
        findings.append(f"{where}: entered {entered} is in the future")
    if expires < now:
        findings.append(f"{where}: expired on {expires}")
    return findings


def _repeated_keys(document: Any) -> list[str]:
    """Keys a YAML mapping repeats or merges; ``safe_load`` keeps one value and drops the others."""
    repeated: list[str] = []
    pending = [document]
    for _ in range(MAX_NODES):
        if not pending:
            return repeated
        node = pending.pop()
        children = node.value if node is not None and isinstance(node.value, list) else []
        if node is not None and node.id == "mapping":
            keys = [str(key.value) for key, _value in children]
            merged = {str(key.value) for key, _value in children if key.tag == YAML_MERGE_TAG}
            repeated += sorted(merged | {key for key in keys if keys.count(key) > 1})
            children = [value for _key, value in children]
        pending.extend(children)
    raise ValueError(f"more than {MAX_NODES} YAML nodes")


def root_findings(root: Path, now: dt.date) -> list[str]:
    """Findings for the root exceptions.yaml: bad fields, intervals or expired dates."""
    target = root / ROOT_FILE
    if not target.is_file():
        present = target.is_symlink() or target.exists()
        return [f"{ROOT_FILE}: not a regular file"] if present else []
    # Here, not at the top: ``filter`` also runs in jobs that install no PyYAML.
    import yaml  # type: ignore[import-untyped]  # noqa: PLC0415 -- see above; no stubs

    try:
        text = target.read_text(encoding="utf-8")
        repeated = _repeated_keys(yaml.compose(text, Loader=yaml.SafeLoader))
        data = yaml.safe_load(text)
    except (
        yaml.YAMLError,
        OSError,
        ValueError,
        RecursionError,
        # PyYAML raises these two for ``!!bool abc`` and ``!!timestamp abc``.
        KeyError,
        AttributeError,
    ) as exc:
        return [f"{ROOT_FILE}: unreadable: {exc}"]
    if repeated:
        return [f"{ROOT_FILE}: repeated or merged key {key!r}" for key in repeated]
    rows = data.get("exceptions") if isinstance(data, dict) else None
    if not isinstance(rows, list) or set(data) != {"exceptions"}:
        return [f"{ROOT_FILE}: needs one key, exceptions, with a list"]
    if len(rows) > MAX_ENTRIES:
        return [f"{ROOT_FILE}: more than {MAX_ENTRIES} entries"]
    findings: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(rows, start=1):
        findings.extend(_check_root_entry(raw, index, seen, now))
    return findings


def relative(path: str, root: Path) -> str:
    """The repository-relative form of ``path`` (unchanged when it is outside the root)."""
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(root).as_posix()
        except ValueError:
            return path
    return candidate.as_posix().removeprefix("./")


def still_read(
    rule: str, files: list[str], root: Path = ROOT, now: dt.date | None = None
) -> list[str]:
    """The files ``rule`` still checks: the list minus the live exceptions of ``rule``."""
    entries, _ = load(root)
    day = now or today()
    live = {e.path for e in entries if e.rule == rule and e.expires >= day}
    return [f for f in files if relative(f, root) not in live]


def main(argv: list[str]) -> int:
    """Entry point: ``check`` or ``filter <rule> -- files...``."""
    if len(argv) >= CHECK_ARGC and argv[1] == "check":
        entries, findings = load()
        findings += validate(entries, tracked_files(), today())
        findings += osv_findings(ROOT, today())
        findings += root_findings(ROOT, today())
        for finding in findings:
            print(f"error: {finding}", file=sys.stderr)
        print(f"lint_exceptions: {len(entries)} exception(s), {len(findings)} finding(s)")
        return 1 if findings else 0
    if len(argv) >= FILTER_ARGC and argv[1] == "filter" and argv[3] == "--":
        kept = still_read(argv[2], argv[4:])
        # Write bytes with LF line endings on every platform. Text-mode stdout on
        # Windows translates '\n' to CRLF, which would make a POSIX caller strip a
        # real trailing CR from a filename (HISS-21).
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is None:
            for path in kept:
                print(path)
        else:
            for path in kept:
                buffer.write(os.fsencode(path) + b"\n")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
