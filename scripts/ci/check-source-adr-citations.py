#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Bind source ``ADR-NNNN`` citations to exact decisions (ADR-1311).

Markdown links carry a slug and are checked by ``check-adr-links.py``. Plain
source citations carry only a number. The gate derives the live binding
(number, exact ADR filename, source sites and counts) from the tree on every
run, so a change that adds or moves a citation edits no shared file (ADR-2200).
The registry keeps only what no tree can derive and a reviewer must author:
retired identities (a number cited for a decision that no longer has its file)
and the exact-path fixture exemptions (synthetic numbers). The gate refuses a
citation of a number that has no ADR file and no record, a retired number that
was reallocated, and a fixture number cited outside its recorded paths.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import ntpath
import os
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Literal, overload

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import (  # noqa: E402
    BinaryCommandResult,
    CommandOutputLimitExceeded,
    CommandResult,
    CommandTimedOut,
    CommandValidationError,
    TextCommandResult,
)
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

TOKEN_BYTES = re.compile(rb"\bADR-([0-9]{4})\b")
NUMBER = re.compile(r"[0-9]{4}")
COMMIT = re.compile(r"[0-9a-f]{40}")

# This is deliberately an allowlist. Human prose, changelogs, patches, model
# data and generated reports are governed by their own checks and must not turn
# into source-citation false positives.
SOURCE_SUFFIXES = frozenset(
    {
        ".bash",
        ".build",
        ".c",
        ".cc",
        ".cpp",
        ".cu",
        ".cuh",
        ".cxx",
        ".go",
        ".h",
        ".hh",
        ".hip",
        ".hpp",
        ".in",
        ".ini",
        ".lua",
        ".m",
        ".metal",
        ".mk",
        ".mm",
        ".proto",
        ".ps1",
        ".pxd",
        ".py",
        ".pyx",
        ".rs",
        ".sh",
        ".sql",
        ".toml",
        ".yaml",
        ".yml",
        ".zsh",
    }
)
SOURCE_BASENAMES = frozenset({"CMakeLists.txt", "Makefile", "meson.build", "meson_options.txt"})
SOURCE_NAME_PREFIXES = ("Containerfile", "Dockerfile")
PROSE_CONTROL_FILES = frozenset({"mkdocs.yml"})
DEFAULT_REGISTRY = Path("scripts/ci/source-adr-citations.json")
VALID_RETIREMENT_STATUSES = frozenset({"abandoned", "superseded", "unfiled-historical"})
REGISTRY_SCHEMA_VERSION = 2
RETIREMENT_KEYS = frozenset(
    {"status", "reason", "evidence", "git_commits", "successor", "related", "sites"}
)
MIN_ADR_FILENAME_LENGTH = len("0000-a.md")
MIN_RETIREMENT_REASON_LENGTH = 20
MIN_FIXTURE_REASON_LENGTH = 12
GIT = shutil.which("git") or "/usr/bin/git"
GIT_TIMEOUT_S = 60
# The largest capture is `git ls-files -z` (0.54 MB on 2026-12-04); same bound as the drift check.
GIT_MAX_OUTPUT_BYTES = 32 * 1_048_576
# Limit the Git excerpt before adding the ADR label, full SHA, operation, and status.
GIT_DIAGNOSTIC_LIMIT = 2_000


class GateError(RuntimeError):
    """A deterministic repository or registry contract failure."""


def git_diagnostic(output: str | bytes | None) -> str:
    """Return a bounded, single-line Git excerpt.

    The ADR label, full SHA, operation, and status sit outside the excerpt limit.
    """
    detail = (output or "")[:GIT_DIAGNOSTIC_LIMIT]
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", errors="replace")
    return " ".join(detail.split()) or "no diagnostic"


@overload
def git_result(root: Path, args: list[str], *, text: Literal[True] = True) -> TextCommandResult: ...


@overload
def git_result(root: Path, args: list[str], *, text: Literal[False]) -> BinaryCommandResult: ...


def git_result(root: Path, args: list[str], *, text: bool = True) -> CommandResult:
    """Run Git with the alias guard, dropping trace variables and disabling Trace2 targets."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_TRACE")}
    env.update(GIT_TRACE2="0", GIT_TRACE2_EVENT="0", GIT_TRACE2_PERF="0")
    operation = f"git {' '.join(args)}"
    try:
        return run_command(
            [GIT, "-c", "alias.ls-files=", *args],
            allowed_executables=(GIT,),
            cwd=root,
            env=env,
            capture_output=True,
            text=text,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout_seconds=GIT_TIMEOUT_S,
            max_output_bytes=GIT_MAX_OUTPUT_BYTES,
        )
    except CommandTimedOut as exc:
        raise GateError(
            f"{operation} timed out after {exc.timeout_seconds:g}s: {git_diagnostic(exc.stderr)}"
        ) from exc
    except CommandOutputLimitExceeded as exc:
        raise GateError(
            f"{operation} exceeded {exc.max_output_bytes} captured bytes: {git_diagnostic(exc.stderr)}"
        ) from exc
    except (CommandValidationError, OSError, UnicodeError) as exc:
        raise GateError(f"{operation} failed: {exc}") from exc


def git_failure(args: list[str], proc: CommandResult) -> GateError:
    """Describe a failed Git operation using its captured diagnostic."""
    detail = git_diagnostic(proc.stderr if proc.stderr.strip() else proc.stdout)
    return GateError(f"git {' '.join(args)} failed (exit {proc.returncode}): {detail}")


def run_git(root: Path, args: list[str]) -> str:
    """Return Git output or raise on a nonzero exit status."""
    proc = git_result(root, args)
    if proc.returncode != 0:
        raise git_failure(args, proc)
    return proc.stdout


def is_ambiguous_on_windows(value: str, posix_path: PurePosixPath) -> bool:
    """Whether Windows can interpret the tracked name as a different path or device."""
    windows_path = PureWindowsPath(value)
    return (
        windows_path.parts != posix_path.parts
        or windows_path.anchor != ""
        or ntpath.isreserved(value)
    )


def refuse_ascii_case_aliases(paths: Iterable[str]) -> None:
    """Refuse two tracked names that differ only in ASCII letter case."""
    seen: dict[bytes, str] = {}
    for value in paths:
        # bytes.lower() changes only A-Z, where every case-insensitive filesystem agrees.
        first = seen.setdefault(value.encode("utf-8").lower(), value)
        if first != value:
            raise GateError(
                "git ls-files -z returned tracked paths that differ only in ASCII letter "
                "case, which a case-insensitive checkout stores as one file: "
                f"{first.encode('utf-8')!r} and {value.encode('utf-8')!r}"
            )


def tracked_paths(root: Path) -> list[str]:
    """Return normalized UTF-8 tracked paths from Git, rejecting unsafe names."""
    args = ["ls-files", "-z"]
    proc = git_result(root, args, text=False)
    if proc.returncode != 0:
        raise git_failure(args, proc)
    paths: list[str] = []
    for raw_path in proc.stdout.split(b"\0"):
        if not raw_path:
            continue
        try:
            value = raw_path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GateError(
                f"git ls-files -z returned a tracked path that is not valid UTF-8: {raw_path!r}"
            ) from exc
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts:
            raise GateError(f"git returned unsafe tracked path: {value!r}")
        if is_ambiguous_on_windows(value, path):
            raise GateError(
                "git ls-files -z returned a tracked path that Windows would read as "
                f"a different path: {raw_path!r}"
            )
        encoding_error: UnicodeEncodeError | None = None
        try:
            matches_filesystem = os.fsencode(value) == raw_path
        except UnicodeEncodeError as exc:
            matches_filesystem = False
            encoding_error = exc
        if not matches_filesystem:
            raise GateError(
                "git ls-files -z returned a tracked path that does not round-trip through "
                f"the filesystem encoding ({sys.getfilesystemencoding()}): {raw_path!r}"
            ) from encoding_error
        paths.append(path.as_posix())
    refuse_ascii_case_aliases(paths)
    return sorted(paths)


def is_source_path(relative: str) -> bool:
    """Whether a tracked path belongs to the source/control citation corpus."""
    path = PurePosixPath(relative)
    if not path.parts or path.parts[0] in {"docs", "changelog.d"}:
        return False
    if relative in PROSE_CONTROL_FILES:
        return False
    name = path.name
    return (
        path.suffix.lower() in SOURCE_SUFFIXES
        or name in SOURCE_BASENAMES
        or name.startswith(SOURCE_NAME_PREFIXES)
    )


def read_tracked_source(path: Path, relative: str, owners: dict[tuple[int, int], str]) -> bytes:
    """Read one tracked file and refuse a second tracked name for the same file."""
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            data = handle.read()
    except OSError as exc:
        raise GateError(f"cannot open, stat or read tracked path {relative!r}: {exc}") from exc
    if info.st_ino == 0:
        raise GateError(
            f"cannot tell tracked path {relative!r} apart from other files: "
            "the filesystem reports file ID 0"
        )
    first = owners.setdefault((info.st_dev, info.st_ino), relative)
    if first != relative:
        raise GateError(
            f"tracked paths {first!r} and {relative!r} are one file in this checkout "
            "(same device and file ID), so their citations would be counted twice"
        )
    return data


def discover_sites(root: Path, paths: Iterable[str]) -> tuple[dict[str, dict[str, int]], int]:
    """Collect every citation count by number and source path."""
    sites: dict[str, dict[str, int]] = defaultdict(dict)
    owners: dict[tuple[int, int], str] = {}
    scanned = 0
    for relative in paths:
        if not is_source_path(relative):
            continue
        scanned += 1
        path = root / relative
        # The inherited MATLAB corpus contains Windows-1252 comments. ADR
        # tokens are ASCII, so byte scanning covers it without decoding
        # unrelated prose or silently dropping invalid bytes.
        counts = Counter(
            value.decode("ascii")
            for value in TOKEN_BYTES.findall(read_tracked_source(path, relative, owners))
        )
        for number, count in sorted(counts.items()):
            sites[number][relative] = count
    return {
        number: dict(sorted(by_path.items())) for number, by_path in sorted(sites.items())
    }, scanned


def adr_corpus(root: Path) -> dict[str, str]:
    """Map each live ADR number to its one exact filename."""
    directory = root / "docs/adr"
    if not directory.is_dir():
        raise GateError(f"ADR directory does not exist: {directory}")
    by_number: dict[str, list[str]] = defaultdict(list)
    for path in sorted(directory.glob("[0-9][0-9][0-9][0-9]-*.md")):
        by_number[path.name[:4]].append(path.name)
    duplicates = {number: names for number, names in by_number.items() if len(names) != 1}
    if duplicates:
        rendered = ", ".join(
            f"ADR-{number}={names}" for number, names in sorted(duplicates.items())
        )
        raise GateError(f"ADR corpus has duplicate numbers: {rendered}")
    return {number: names[0] for number, names in sorted(by_number.items())}


def load_registry(path: Path) -> tuple[dict[str, Any], bytes]:
    """Load the checked registry with a precise diagnostic."""
    try:
        raw_bytes = path.read_bytes()
        value = json.loads(raw_bytes.decode("utf-8"))
    except FileNotFoundError as exc:
        raise GateError(f"registry does not exist: {path}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError(f"registry is not valid UTF-8 JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise GateError("registry root must be an object")
    if "live" in value:
        raise GateError(
            "registry has a 'live' section: live bindings are derived from the tree "
            "(ADR-2200); delete it and set schema_version to 2"
        )
    if value.get("schema_version") != REGISTRY_SCHEMA_VERSION:
        raise GateError(f"registry schema_version must be {REGISTRY_SCHEMA_VERSION}")
    expected = {"schema_version", "retired", "fixtures"}
    extra = set(value) - expected
    missing = expected - set(value)
    if extra or missing:
        raise GateError(f"registry keys differ: missing={sorted(missing)} extra={sorted(extra)}")
    for section in ("retired", "fixtures"):
        if not isinstance(value[section], dict):
            raise GateError(f"registry {section!r} must be an object")
    return value, raw_bytes


def validate_number(number: str, section: str) -> None:
    if not NUMBER.fullmatch(number):
        raise GateError(f"{section} contains invalid ADR number {number!r}")


def validate_sites(
    value: Any, label: str, tracked: set[str], *, allow_empty: bool
) -> dict[str, int]:
    if not isinstance(value, dict) or (not value and not allow_empty):
        qualifier = "an object" if allow_empty else "a non-empty object"
        raise GateError(f"{label}.sites must be {qualifier}")
    result: dict[str, int] = {}
    for path, count in value.items():
        if not isinstance(path, str) or path not in tracked:
            raise GateError(f"{label}.sites names untracked path {path!r}")
        if not is_source_path(path):
            raise GateError(f"{label}.sites names out-of-scope path {path!r}")
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise GateError(f"{label}.sites[{path!r}] must be a positive integer")
        result[path] = count
    return dict(sorted(result.items()))


def validate_adr_filename(value: Any, label: str, corpus: dict[str, str]) -> str:
    if (
        not isinstance(value, str)
        or len(value) < MIN_ADR_FILENAME_LENGTH
        or not NUMBER.fullmatch(value[:4])
    ):
        raise GateError(f"{label} must be an exact NNNN-slug.md filename")
    number = value[:4]
    actual = corpus.get(number)
    if actual != value:
        if actual is None:
            raise GateError(f"{label} points to missing ADR file {value!r}")
        raise GateError(
            f"{label} expected {value!r}, but ADR-{number} is now {actual!r} (reallocated)"
        )
    return value


def validate_retirement_evidence(value: Any, label: str, tracked: set[str]) -> list[str]:
    if not isinstance(value, list) or not value:
        raise GateError(f"{label}.evidence must be a non-empty path list")
    for path in value:
        if not isinstance(path, str) or path not in tracked:
            raise GateError(f"{label}.evidence names untracked path {path!r}")
    return value


def retirement_commit_present(root: Path, lookup: list[str]) -> bool:
    """Return whether the lookup found the commit; raise on anything but a clean miss."""
    result = git_result(root, lookup)
    if result.returncode == 0 and result.stdout and not result.stderr:
        return True
    if result.returncode != 1 or result.stdout or result.stderr:
        raise git_failure(lookup, result)
    return False


def require_retirement_commit(root: Path, commit: str, label: str) -> None:
    """Distinguish a missing retirement commit from a failed Git lookup."""
    citation = f"{label} cites commit {commit}"
    lookup = [
        "-c",
        "core.warnAmbiguousRefs=false",
        "rev-parse",
        "--verify",
        "--quiet",
        f"{commit}^{{commit}}",
    ]
    try:
        if retirement_commit_present(root, lookup):
            return
        shallow = run_git(root, ["rev-parse", "--is-shallow-repository"]).strip()
        # A fetch can add the commit between the first lookup and the shallow read.
        if retirement_commit_present(root, lookup):
            return
    except GateError as exc:
        raise GateError(f"{citation}, but the lookup failed: {exc}") from exc
    if shallow == "true":
        raise GateError(
            f"{citation}, which this shallow clone does not hold "
            "(git rev-parse --is-shallow-repository: true); fetch the full "
            "history (git fetch --unshallow) and run the check again"
        )
    if shallow == "false":
        raise GateError(f"{citation}, which the full history does not hold")
    raise GateError(f"{citation}, but git rev-parse --is-shallow-repository printed {shallow!r}")


def validate_retirement_commits(root: Path, value: Any, label: str) -> list[str]:
    """Validate the list and require every retirement commit to be readable."""
    if not isinstance(value, list) or not value:
        raise GateError(f"{label}.git_commits must be a non-empty list")
    for commit in value:
        if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
            raise GateError(f"{label} has invalid full commit id {commit!r}")
        require_retirement_commit(root, commit, label)
    return value


def validate_retirement_targets(
    successor: Any, related: Any, label: str, corpus: dict[str, str]
) -> tuple[str | None, list[str]]:
    if successor is not None:
        successor = validate_adr_filename(successor, f"{label}.successor", corpus)
    if not isinstance(related, list):
        raise GateError(f"{label}.related must be a list")
    normalized_related = [
        validate_adr_filename(target, f"{label}.related", corpus) for target in related
    ]
    if successor is None and not normalized_related:
        raise GateError(f"{label} needs a successor or at least one related ADR")
    return successor, normalized_related


def validate_retirement_entry(
    root: Path,
    number: str,
    value: Any,
    corpus: dict[str, str],
    tracked: set[str],
) -> dict[str, Any]:
    label = f"retired ADR-{number}"
    if not isinstance(value, dict) or set(value) != RETIREMENT_KEYS:
        raise GateError(f"{label} must contain exactly {sorted(RETIREMENT_KEYS)}")
    status = value["status"]
    if status not in VALID_RETIREMENT_STATUSES:
        raise GateError(f"{label}.status is invalid: {status!r}")
    reason = value["reason"]
    if not isinstance(reason, str) or len(reason.strip()) < MIN_RETIREMENT_REASON_LENGTH:
        raise GateError(f"{label}.reason must be a substantive sentence")
    evidence = validate_retirement_evidence(value["evidence"], label, tracked)
    commits = validate_retirement_commits(root, value["git_commits"], label)
    successor, related = validate_retirement_targets(
        value["successor"], value["related"], label, corpus
    )
    sites = validate_sites(value["sites"], label, tracked, allow_empty=True)
    return {
        "status": status,
        "reason": reason,
        "evidence": evidence,
        "git_commits": commits,
        "successor": successor,
        "related": related,
        "sites": sites,
    }


def validate_retired(
    root: Path,
    retired: dict[str, Any],
    corpus: dict[str, str],
    tracked: set[str],
) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    for number, value in sorted(retired.items()):
        validate_number(number, "retired")
        if number in corpus:
            raise GateError(
                f"retired number ADR-{number} was reallocated to {corpus[number]!r}; "
                "retired identities are reserved"
            )
        normalized[number] = validate_retirement_entry(root, number, value, corpus, tracked)
    return normalized


def validate_fixtures(fixtures: dict[str, Any], tracked: set[str]) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    for number, value in sorted(fixtures.items()):
        validate_number(number, "fixtures")
        if not isinstance(value, dict) or set(value) != {"reason", "sites"}:
            raise GateError(f"fixture ADR-{number} must contain only reason and sites")
        reason = value["reason"]
        if not isinstance(reason, str) or len(reason.strip()) < MIN_FIXTURE_REASON_LENGTH:
            raise GateError(f"fixture ADR-{number}.reason must explain the synthetic use")
        sites = validate_sites(value["sites"], f"fixture ADR-{number}", tracked, allow_empty=False)
        normalized[number] = {"reason": reason, "sites": sites}
    return normalized


def take_fixture_sites(
    discovered: dict[str, dict[str, int]], fixtures: dict[str, dict[str, Any]]
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """Separate exact fixture path/number pairs from decision citations."""
    remaining = {number: dict(sites) for number, sites in discovered.items()}
    actual: dict[str, dict[str, int]] = {}
    for number, entry in fixtures.items():
        actual[number] = {}
        for path in entry["sites"]:
            count = remaining.get(number, {}).pop(path, None)
            if count is not None:
                actual[number][path] = count
        if number in remaining and not remaining[number]:
            del remaining[number]
    return remaining, actual


def expected_live(
    discovered: dict[str, dict[str, int]],
    corpus: dict[str, str],
    retired: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, int]], list[str]]:
    live: dict[str, dict[str, Any]] = {}
    retired_sites: dict[str, dict[str, int]] = {number: {} for number in retired}
    unknown: list[str] = []
    for number, sites in sorted(discovered.items()):
        if number in retired:
            retired_sites[number] = sites
        elif number in corpus:
            live[number] = {"target": corpus[number], "sites": sites}
        else:
            rendered = ", ".join(f"{path} ({count})" for path, count in sites.items())
            unknown.append(f"ADR-{number}: {rendered}")
    return live, retired_sites, unknown


def compare_sites(
    label: str, expected: dict[str, dict[str, int]], actual_entries: dict[str, dict[str, Any]]
) -> list[str]:
    errors: list[str] = []
    for number, entry in actual_entries.items():
        actual = expected.get(number, {})
        if entry["sites"] != actual:
            errors.append(
                f"{label} ADR-{number} site drift: registry={entry['sites']} source={actual}"
            )
    return errors


def atomic_write_json(
    path: Path, value: dict[str, Any], *, expected_bytes: bytes | None = None
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
        if expected_bytes is not None and (
            not path.is_file() or path.read_bytes() != expected_bytes
        ):
            raise GateError(f"registry was modified concurrently: {path}")
        temporary.replace(path)
    except BaseException:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        raise


def check(root: Path, registry_path: Path, *, write: bool = False) -> int:
    tracked_list = tracked_paths(root)
    tracked = set(tracked_list)
    corpus = adr_corpus(root)
    registry, original_bytes = load_registry(registry_path)
    retired = validate_retired(root, registry["retired"], corpus, tracked)
    fixtures = validate_fixtures(registry["fixtures"], tracked)

    discovered, scanned = discover_sites(root, tracked_list)
    decision_sites, actual_fixture_sites = take_fixture_sites(discovered, fixtures)
    live, actual_retired_sites, unknown = expected_live(decision_sites, corpus, retired)
    if unknown:
        detail = "\n  ".join(unknown)
        raise GateError(
            "source cites a number that has no ADR file and no retirement record "
            "(file the ADR, or audit and record the retirement):\n  " + detail
        )

    errors = compare_sites("retired", actual_retired_sites, retired)
    errors.extend(compare_sites("fixture", actual_fixture_sites, fixtures))
    if errors:
        raise GateError(
            "\n".join(errors) + "\nretired and fixture records are hand-governed: correct them"
        )

    if write:
        atomic_write_json(registry_path, registry, expected_bytes=original_bytes)
        print(f"check-source-adr-citations: wrote {registry_path}")
        return 0

    occurrences = sum(sum(entry["sites"].values()) for entry in live.values())
    occurrences += sum(sum(entry["sites"].values()) for entry in retired.values())
    print(
        "check-source-adr-citations: OK "
        f"({len(live)} live derived, {len(retired)} retired, {len(fixtures)} fixture identities; "
        f"{occurrences} governed occurrences in {scanned} source/control files)"
    )
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument(
        "--write", action="store_true", help="rewrite registry with canonical formatting"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    root = args.root.resolve()
    registry_path = args.registry if args.registry.is_absolute() else root / args.registry
    try:
        return check(root, registry_path, write=bool(args.write))
    except GateError as exc:
        print(f"check-source-adr-citations: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
