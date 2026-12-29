#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Require every tester leg to be green on the exact head of a release candidate (ADR-2198).

    GH_TOKEN=$(gh auth token) check-candidate-legs.py --sha <40 hex> [--repo vidiko/vmafx]

A pull request builds only the legs whose inputs it changed and a master push skips them
all when nothing they read changed, so a leg can be red for days without any required
check noticing (the x64 SYCL zip failed on master from 2026-10-05 until the rc.3
publish run of 2026-10-07). The cut therefore asks the forge, per workflow of
``scripts/release/candidate-legs.json``, for runs of that exact commit and requires each
listed job to have concluded ``success`` in one of them. A run counts for the candidate
when it is a push or a schedule run on the candidate commit, or a dispatch from protected
``master`` whose title names only the candidate's full SHA. A dispatch titled for ``master`` or a
tag proves nothing about a commit. ``skipped`` is not green.

An entry with ``events`` names a workflow that always builds the commit it runs on, such
as ``release-dry-run.yml``: only a run of one of those events on the candidate counts.

``--cut-head`` is for the merge queue, where a pull request may be behind ``master``
(ADR-3672): the check runs only when the release manifest differs between ``--sha`` (the
commit the queue puts the pull request on) and that head, which is what a release cut
changes. The queue's own base is then the candidate.

Exit 0 every leg green or no cut in the range, 1 a leg is not, 2 a usage, Git or API error.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.ci_tier import TierError, api_request
from scripts.lib import safe_subprocess

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LEGS = ROOT / "scripts" / "release" / "candidate-legs.json"
RELEASE_MANIFEST = ".release-please-manifest.json"
RELEASE_CONFIG = "release-please-config.json"
FIRST_MAINTENANCE_PATCH = 3
VERIFY_VERSION = ROOT / "scripts/release/verify-release-version.sh"
EVIDENCE = ".config/lint-exceptions.d/changelog-fragment-evidence-link.toml"
ACTIVE_FRAGMENT = re.compile(
    r"changelog\.d/(?:(?:added|changed|deprecated|removed|fixed|security)/[^./][^/]*\.md|_pre_fragment_legacy\.md)"
)
FIRST_SUPPORTED_RC = 4
GIT_TIMEOUT_SECONDS = 60
API = "https://api.github.com"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RUNS_PER_PAGE = 100
MAX_RUN_PAGES = 5
MAX_JOB_PAGES = 5
MAX_RUNS_READ = 40
MAX_MARKER_FILES = 128
# A pull request reports its branch head but builds a synthetic merge commit.
SELF_TITLED_EVENTS = frozenset({"push", "schedule"})
TESTER_LABELS = {
    "windows-tester-bundle.yml": "Windows tester zips",
    "macos-tester-bundle.yml": "macOS tester bundle",
    "docker-publish-tester.yml": "Tester image",
}

Fetcher = Callable[[str], object]


class LegsError(RuntimeError):
    """The legs cannot be checked (bad input or an unreadable answer)."""


def load_legs(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    workflows = data.get("workflows")
    if not isinstance(workflows, list) or not workflows:
        raise LegsError(f"{path}: no workflows")
    for entry in workflows:
        jobs = entry.get("jobs") if isinstance(entry, dict) else None
        if not (isinstance(entry.get("file"), str) and isinstance(jobs, list) and jobs):
            raise LegsError(f"{path}: every workflow needs a file and jobs: {entry}")
    return list(workflows)


def _pages(fetch: Fetcher, url: str, key: str, limit: int) -> list[dict[str, Any]]:
    """Every object under ``key`` of up to ``limit`` pages of ``url``."""
    found: list[dict[str, Any]] = []
    joiner = "&" if "?" in url else "?"
    for page in range(1, limit + 1):
        body = fetch(f"{url}{joiner}per_page={RUNS_PER_PAGE}&page={page}")
        rows = body.get(key) if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise LegsError(f"{url}: the answer has no list {key!r}")
        found.extend(row for row in rows if isinstance(row, dict))
        if len(rows) < RUNS_PER_PAGE:
            break
    return found


def git_bytes(root: Path, *args: str) -> bytes:
    """Read committed objects without inheriting the calling hook's repository."""
    result = safe_subprocess.run(
        ["git", "-C", str(root), *args],
        allowed_executables={"git"},
        capture_output=True,
        check=False,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        timeout_seconds=GIT_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise LegsError(f"cannot read release input: {result.stderr!r}")
    return bytes(result.stdout)


def release_markers(config: bytes) -> set[str]:
    """Only the verified parent's configuration can grant a marker exception."""
    try:
        package = json.loads(config)["packages"]["."]
        if not isinstance(package, dict) or any(
            package.get(key) is not True for key in ("draft", "force-tag-creation")
        ):
            raise LegsError("release package requires draft and force-tag-creation")
        entries = package["extra-files"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_MARKER_FILES:
            raise LegsError("expected coordinated release markers")
        paths = {e if isinstance(e, str) else e["path"] for e in entries}
        if any(
            not isinstance(p, str)
            or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", p)
            or {"..", ".", ".git"}.intersection(p.split("/"))
            for p in paths
        ):
            raise LegsError("invalid release marker path")
        return paths
    except (TypeError, KeyError) as exc:
        raise LegsError("invalid coordinated release markers") from exc


def check_cut_paths(
    root: Path, base: str, head: str, markers: set[str], receipt: str, archive: str
) -> None:
    raw = git_bytes(root, "diff", "--raw", "--no-renames", "-z", base, head, "--")
    fields = raw.removesuffix(b"\0").split(b"\0")
    for info, filename in zip(fields[::2], fields[1::2], strict=True):
        source, target, _, _, status = info.decode().removeprefix(":").split()
        name = filename.decode()
        if status == "D" and ACTIVE_FRAGMENT.fullmatch(name):
            continue
        if status == "A" and name in (receipt, archive) and target == "100644":
            continue
        if status == "M" and source == target and target in ("100644", "100755"):
            if name in markers or name in (
                RELEASE_MANIFEST,
                "CHANGELOG.md",
                RELEASE_CONFIG,
                EVIDENCE,
            ):
                continue
        raise LegsError(f"release cut includes an unverified change to {name}")


def check_release_target(target: str, old: str, version: str) -> None:
    """Keep the patch line on the next 0.1 fix and require progress on master."""

    def key(value: str) -> tuple[int, int, int, bool, int]:
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-rc\.(?:0|[1-9][0-9]*))?",
            value,
        ):
            raise LegsError("invalid release version")
        core, _, candidate = value.partition("-rc.")
        major, minor, patch = map(int, core.split("."))
        return major, minor, patch, not candidate, int(candidate or 0)

    before, after = key(old), key(version)
    if after <= before:
        raise LegsError("release version must advance")
    if not after[3] and (after[:3] != (1, 0, 0) or after[4] < FIRST_SUPPORTED_RC):
        raise LegsError("release candidates are reserved for 1.0.0 starting at 1.0.0-rc.4")
    branch = target.removeprefix("refs/heads/")
    if branch == "release-0.1.x":
        if before[:2] != (0, 1) or not before[3] or version != f"0.1.{before[2] + 1}":
            raise LegsError("release-0.1.x requires the next stable patch")
    elif branch != "master":
        raise LegsError("unknown release target")
    elif after[:2] == (0, 1) and after[2] >= FIRST_MAINTENANCE_PATCH:
        raise LegsError("0.1 patch tags after v0.1.2 are reserved for release-0.1.x")


def verify_source(root: Path, base: str, head: str, source: str, rendered: bytes) -> str:
    """Verify the original pre-rollover tree even if signing changed the PR's commit IDs."""
    commit = git_bytes(root, "rev-parse", "--verify", f"{source}^{{commit}}").decode().strip()
    if commit != source or git_bytes(root, "merge-base", base, commit).decode().strip() != base:
        raise LegsError("release receipt does not descend from the candidate")
    markers = sorted(release_markers(git_bytes(root, "show", f"{base}:{RELEASE_CONFIG}")))
    coordinated = [RELEASE_MANIFEST, *markers]
    excluded = [f":(exclude,literal){name}" for name in [*coordinated, "CHANGELOG.md"]]
    git_bytes(root, "diff", "--quiet", base, commit, "--", ".", *excluded)
    git_bytes(root, "diff", "--quiet", commit, head, "--", *coordinated)
    for revision in (base, commit):
        entry = git_bytes(root, "ls-tree", revision, "--", "CHANGELOG.md")
        if not entry.startswith(b"100644 blob "):
            raise LegsError("release receipt requires a regular non-executable changelog")
    if git_bytes(root, "show", f"{commit}:CHANGELOG.md") != rendered:
        raise LegsError("release receipt does not identify the rendered notes")
    return commit


def replay_rollover(root: Path, base: str, head: str, snapshot: Path, version: str) -> None:
    """Compare every generated artifact with a fresh rollover of the parent's notes."""
    receipt = f"changelog.d/releases/{version}.json"
    archive = f"docs/changelog-archive/{version}.md"
    actual = json.loads(git_bytes(root, "show", f"{head}:{receipt}"))
    if (
        not isinstance(actual, dict)
        or not isinstance(actual.get("source_commit"), str)
        or not SHA_RE.fullmatch(actual["source_commit"])
    ):
        raise LegsError("release receipt lacks the original release-please commit")
    date = actual.get("date")
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date, re.ASCII):
        raise LegsError("invalid release receipt date")
    files = {"CHANGELOG.md", RELEASE_CONFIG}
    if git_bytes(root, "ls-tree", base, "--", EVIDENCE):
        files.add(EVIDENCE)
    for name in files:
        dest = snapshot / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(git_bytes(root, "show", f"{base}:{name}"))
    fragments = git_bytes(root, "archive", "--format=zip", base, "--", "changelog.d")
    with zipfile.ZipFile(io.BytesIO(fragments)) as source:
        for name in source.namelist():
            if ACTIVE_FRAGMENT.fullmatch(name):
                dest = snapshot / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(source.read(name))
    # The receipt records the body hash, not the chosen line limit. Reproduce
    # the selected layout and compare both the full text and index below.
    archived = bool(git_bytes(root, "ls-tree", head, "--", archive))
    rendered = run_rollover(snapshot, version, date, archived)
    expected = json.loads((snapshot / receipt).read_bytes())
    # The release-please head is neither the queue base nor its synthetic merge.
    expected["source_commit"] = verify_source(root, base, head, actual["source_commit"], rendered)
    if actual != expected or type(actual.get("source_count")) is not int:
        raise LegsError("release receipt does not match the parent fragments")
    for name in files | {archive}:
        output = snapshot / name
        if output.is_file():
            if output.read_bytes() != git_bytes(root, "show", f"{head}:{name}"):
                raise LegsError(f"release rollover mismatch in {name}")
        elif git_bytes(root, "ls-tree", head, "--", name):
            raise LegsError(f"unexpected release artifact {name}")


def run_rollover(snapshot: Path, version: str, date: str, archived: bool) -> bytes:
    """Only trusted checkout tools execute. The queue supplies data files only."""
    release = snapshot / "scripts/release"
    release.mkdir(parents=True, exist_ok=True)
    (snapshot / "scripts/docs").mkdir(exist_ok=True)
    for name in (
        "release/concat-changelog-fragments.sh",
        "release/archive_links.py",
        "docs/check_doc_links.py",
    ):
        shutil.copy(VERIFY_VERSION.parent.parent / name, snapshot / "scripts" / name)
    rendered = b""
    for command in (
        ["bash", str(release / "concat-changelog-fragments.sh"), "--write"],
        [
            "bash",
            str(VERIFY_VERSION.with_name("rollover-changelog-fragments.sh")),
            "--version",
            version,
            "--date",
            date,
            "--archive-over",
            "1" if archived else "0",
        ],
    ):
        checked = safe_subprocess.run(
            command,
            allowed_executables={"bash"},
            capture_output=True,
            check=False,
            env={"PATH": os.environ["PATH"], "VMAFX_REPO_ROOT": str(snapshot)},
            timeout_seconds=GIT_TIMEOUT_SECONDS,
        )
        if checked.returncode:
            raise LegsError(f"cannot reproduce release rollover: {checked.stderr!r}")
        if command[-1] == "--write":
            rendered = (snapshot / "CHANGELOG.md").read_bytes()
    return rendered


def check_release_cut(root: Path, base: str, head: str, old: str, version: str) -> None:
    """Recheck the queued objects before release-please can create a public tag."""
    config = git_bytes(root, "show", f"{base}:{RELEASE_CONFIG}")
    markers = release_markers(config)
    receipt = f"changelog.d/releases/{version}.json"
    check_cut_paths(root, base, head, markers, receipt, f"docs/changelog-archive/{version}.md")
    fragments = git_bytes(root, "ls-tree", "-r", "--name-only", "-z", head, "--", "changelog.d")
    if any(ACTIVE_FRAGMENT.fullmatch(name) for name in fragments.decode().split("\0")):
        raise LegsError("changelog fragments remain in the release cut")
    # The existing publication verifier checks an untagged snapshot without
    # requiring a Git tag. Its tag-time checks on a real checkout stay intact.
    with tempfile.TemporaryDirectory() as snapshot:
        for name in sorted(markers | {RELEASE_MANIFEST}):
            blob = git_bytes(root, "show", f"{head}:{name}")
            if name in markers:
                before = git_bytes(root, "show", f"{base}:{name}")
                lines = before.splitlines(keepends=True)
                wanted = b"".join(
                    (
                        line.replace(old.encode(), version.encode(), 1)
                        if b"x-release-please-version" in line
                        else line
                    )
                    for line in lines
                )
                if blob != wanted:
                    raise LegsError(f"non-version change in {name}")
            path = Path(snapshot) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)
        replay_rollover(root, base, head, Path(snapshot), version)
        checked = safe_subprocess.run(
            ["bash", str(VERIFY_VERSION), f"v{version}"],
            allowed_executables={"bash"},
            capture_output=True,
            check=False,
            env={"PATH": os.environ["PATH"], "VMAFX_REPO_ROOT": snapshot},
            timeout_seconds=GIT_TIMEOUT_SECONDS,
        )
        if checked.returncode:
            raise LegsError(f"release cut is incomplete: {checked.stderr!r}")


def is_cut(root: Path, base: str, head: str, target: str) -> bool:
    """Whether a release is cut between two commits: the release manifest differs."""
    for sha in (base, head):
        if not SHA_RE.match(sha):
            raise LegsError(f"not a full lower-case 40 hex commit id: {sha!r}")
    # A Git hook exports GIT_DIR; it would point the reads at the caller's repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    manifests = []
    for sha in (base, head):
        shown = safe_subprocess.run(
            ["git", "-C", str(root), "show", f"{sha}:{RELEASE_MANIFEST}"],
            allowed_executables={"git"},
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
        )
        if shown.returncode != 0:
            raise LegsError(f"cannot read {RELEASE_MANIFEST} at {sha}: {shown.stderr.strip()}")
        manifests.append(json.loads(shown.stdout))
    if manifests[0] == manifests[1]:
        return False
    parent = safe_subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"{head}^1"],
        allowed_executables={"git"},
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout_seconds=GIT_TIMEOUT_SECONDS,
    )
    if parent.returncode or parent.stdout.strip() != base:
        raise LegsError("queue the release cut alone so the candidate is its immediate parent")
    if not all(isinstance(m, dict) and set(m) == {"."} for m in manifests):
        raise LegsError("expected one root release version")
    check_release_target(target, manifests[0]["."], manifests[1]["."])
    check_release_cut(root, base, head, manifests[0]["."], manifests[1]["."])
    return True


def counts_for(run: Mapping[str, Any], sha: str, filename: str, events: Sequence[str] = ()) -> bool:
    """Whether a run is evidence about the commit ``sha``."""
    if run.get("status") != "completed":
        return False
    if events:
        return run.get("event") in events and run.get("head_sha") == sha
    if run.get("event") == "workflow_dispatch":
        label = TESTER_LABELS.get(filename)
        return (
            label is not None
            and run.get("head_branch") == "master"
            and run.get("display_title") == f"{label}, source {sha}"
        )
    return run.get("event") in SELF_TITLED_EVENTS and run.get("head_sha") == sha


def workflow_runs(
    fetch: Fetcher, repo: str, filename: str, sha: str, events: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """Completed runs that count for ``sha``: its own push or schedule runs, newest first,
    and the recent dispatches (their head is the dispatching commit, the title names the source)."""
    base = f"/repos/{repo}/actions/workflows/{filename}/runs"
    own = _pages(fetch, f"{base}?head_sha={sha}&status=completed", "workflow_runs", MAX_RUN_PAGES)
    # Event-bound legs always require this exact head. Only tester workflows
    # can build a source named in the title of a dispatch from another ref.
    if not events:
        own.extend(
            _pages(
                fetch,
                f"{base}?event=workflow_dispatch&status=completed",
                "workflow_runs",
                MAX_RUN_PAGES,
            )
        )
    unique: dict[int, dict[str, Any]] = {}
    for run in own:
        if not counts_for(run, sha, filename, events):
            continue
        run_id = run.get("id")
        if type(run_id) is not int or run_id < 1:
            raise LegsError(f"{filename}: invalid run id")
        unique[run_id] = run
    runs = list(unique.values())
    runs.sort(key=lambda run: str(run.get("created_at", "")), reverse=True)
    return runs[:MAX_RUNS_READ]


def job_conclusions(fetch: Fetcher, repo: str, run_id: object) -> dict[str, str]:
    """Job name -> conclusion of one run (the latest attempt)."""
    url = f"/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest"
    rows = _pages(fetch, url, "jobs", MAX_JOB_PAGES)
    return {str(row.get("name")): str(row.get("conclusion")) for row in rows}


def check_workflow(fetch: Fetcher, repo: str, entry: Mapping[str, Any], sha: str) -> list[str]:
    """Problems of one workflow's legs on ``sha``; empty when each listed job is green."""
    filename = str(entry["file"])
    events = [str(event) for event in entry.get("events", [])]
    runs = workflow_runs(fetch, repo, filename, sha, events)
    if not runs:
        wanted = " or ".join(events) or "push, schedule or a dispatch titled with the full SHA"
        return [f"{filename}: no completed run for {sha[:12]} ({wanted})"]
    best: dict[str, str] = {}
    for run in runs:
        for name, conclusion in job_conclusions(fetch, repo, run.get("id")).items():
            if best.get(name) != "success":
                best[name] = conclusion
    problems = []
    for job in entry["jobs"]:
        state = best.get(str(job), "absent or skipped (a skipped matrix job carries no leg name)")
        if state != "success":
            problems.append(f"{filename}: {job!r} is {state} on {sha[:12]}")
    return problems


def check(fetch: Fetcher, repo: str, legs: Sequence[Mapping[str, Any]], sha: str) -> list[str]:
    if not SHA_RE.match(sha):
        raise LegsError(f"--sha must be a full lower-case 40 hex commit id, not {sha!r}")
    problems: list[str] = []
    for entry in legs:
        problems.extend(check_workflow(fetch, repo, entry, sha))
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sha", required=True, help="the candidate's full commit id")
    parser.add_argument(
        "--cut-head", help="merge queue: check only if a release is cut between --sha and this head"
    )
    parser.add_argument("--repo", default="vidiko/vmafx")
    parser.add_argument("--cut-target", default="", help="protected merge-group base ref")
    parser.add_argument("--legs", type=Path, default=DEFAULT_LEGS)
    args = parser.parse_args(argv)
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print("check-candidate-legs: set GH_TOKEN (GH_TOKEN=$(gh auth token))", file=sys.stderr)
        return 2
    try:
        if args.cut_head is not None and not is_cut(ROOT, args.sha, args.cut_head, args.cut_target):
            print(f"check-candidate-legs: no release is cut between {args.sha} and {args.cut_head}")
            return 0
        legs = load_legs(args.legs)
        problems = check(
            lambda path: api_request("GET", API + path, token), args.repo, legs, args.sha
        )
    except (LegsError, TierError, OSError, ValueError, RuntimeError) as exc:
        print(f"check-candidate-legs: {exc}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"check-candidate-legs: {problem}", file=sys.stderr)
    if problems:
        print(
            f"check-candidate-legs: {len(problems)} leg(s) not green on {args.sha}", file=sys.stderr
        )
        return 1
    print(f"check-candidate-legs: every listed leg is green on {args.sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
