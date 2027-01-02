#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Contract test for ADR Collision Guard job in rule-enforcement.yml."""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

yaml = importlib.import_module("yaml")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
run = importlib.import_module("scripts.lib.safe_subprocess").run
DEFAULT_WORKFLOW = ROOT / ".github" / "workflows" / "rule-enforcement.yml"
PHASE_ONE_STEP = "Check for ADR number collisions with origin/master"
PHASE_TWO_STEP = "Check for ADR number collisions with open PRs (ADR-0628)"
GIT = shutil.which("git") or "git"
BASH = shutil.which("bash") or ""
DIFF_BASE_LIB = "scripts/ci/pr-diff-base.sh"
# The first diff end of both phases, and the base tip it replaced.
MERGE_BASE_DIFF = '--diff-filter=AR "${diff_base}" "${HEAD_SHA}"'
SAME_ENTRY = 'pr_same_entry "${BASE_SHA}" "${HEAD_SHA}" "${f}"'
BASE_TIP_DIFF = '--diff-filter=AR "${BASE_SHA}" "${HEAD_SHA}"'
CARRIED_ADR = "docs/adr/0900-carried.md"
OTHER_ADR = "docs/adr/0900-other.md"
REPLACEMENT_ADR = "docs/adr/0900-replacement.md"
# The skips of phase 2 and the duplicate check of phase 1; a planted
# mutation replaces each with `false`.
CONTAINS_SKIP = 'git merge-base --is-ancestor "${pr_sha}" "${HEAD_SHA}"'
DESCENDANT_SKIP = 'git merge-base --is-ancestor "${HEAD_SHA}" "${pr_sha}"'
# Inside a contained head, phase 2 passes only ADR paths this head holds as
# blobs; `true` in its place is the skip of the whole pull request before the
# squash-replacement case.
HELD_CHECK = '[ "${held}" = "blob" ]'
# The check before the blob test also passes a directory at the path.
OLD_HELD_CHECK = '[ -n "${held}" ]'
CONTAINED = (
    "PR #2 (pr-2): this head contains its head; only ADR files this head removed can collide"
)
SAME_ENTRY_SKIP = '[ "${other}" = "${f}" ]'
DUPLICATE_CHECK = '[ -n "${num}" ]'
STACKED_SKIP = '[ "${is_descendant}" = "1" ]'
# The listings of both phases count top-level ADR Markdown files only; the
# planted mutation drops the filter and counts every file with a number.
ADR_FILTER = "adr_re='^docs/adr/[0-9]{4}-[^/]*\\.md$'"
UNFILTERED = "adr_re='^docs/adr/[0-9]{4}-'"
NOTES_FILE = "docs/adr/0900-notes.txt"
NESTED_FILE = "docs/adr/0900-folder/0900-nested.md"
MD_DIRECTORY_FILE = "docs/adr/0900-folder.md/inner.txt"
KEPT_ADR = "docs/adr/0901-kept.md"
SPACED_ADR = "docs/adr/0900-design notes.md"
# Phase 1 lists the base recursively, so a directory named like an ADR file
# is no entry; without -r its tree entry would claim the number.
BASE_BLOB_SCAN = 'git ls-tree -z -r --name-only "${BASE_SHA}"'
BASE_TREE_SCAN = 'git ls-tree -z --name-only "${BASE_SHA}"'
# A base branch is a branch of this repository: a fork head named like one
# marks no pull request as stacked.
SAME_REPO_HEAD = "if os.environ.get('THIS_HEAD_REPO', '') != os.environ.get('BASE_REPO', ''):"
CROSS_REPO_FILTER = " if not pr['isCrossRepository']"
BASE_REPO = "vidiko/vmafx"
FORK_REPO = "contributor/vmafx"
# The phase-2 comparison before ADR-3648: blob only, blind to the file mode.
ENTRY_COMPARISON = {
    'git ls-tree "${HEAD_SHA}" -- "${f}"': 'git rev-parse "${HEAD_SHA}:${f}"',
    'git ls-tree "${pr_sha}" -- "${other}"': 'git rev-parse "${pr_sha}:${other}"',
}


def extract_job(workflow_text: str, job_id: str = "adr-collision-check") -> str:
    """Return one top-level job block by its identifier."""
    pattern = rf"(?ms)^  {re.escape(job_id)}:\n(?P<body>.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)"
    match = re.search(pattern, workflow_text)
    if match is None:
        raise AssertionError(f"workflow job not found: {job_id}")
    return match.group(0)


def strip_comments(text: str) -> str:
    """Return text with full-line comments removed."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


# Every git fetch option that makes the clone shallow and so cuts the ancestry.
SHALLOW_FETCH_FLAG = re.compile(r"--(depth|deepen|shallow-since|shallow-exclude)\b")


def join_continuations(text: str) -> list[str]:
    """Return shell lines with backslash continuations joined into one command line."""
    joined: list[str] = []
    pending = ""
    for line in text.splitlines():
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        joined.append(pending + line)
        pending = ""
    if pending:
        joined.append(pending)
    return joined


def verify_adr_collision_guard(job_text: str) -> None:
    """Verify that ADR Collision Guard preserves ancestry and full history."""
    # 1. Checkout fetch-depth must be 0 (full clone)
    checkout_match = re.search(
        r"(?ms)uses:\s+actions/checkout@\S+.*?with:\s*.*?\bfetch-depth:\s*0\b",
        job_text,
    )
    if not checkout_match:
        raise AssertionError("ADR Collision Guard must use fetch-depth: 0")

    # 2. Descendant check requires merge-base --is-ancestor
    exec_body = strip_comments(job_text)
    if "merge-base --is-ancestor" not in exec_body:
        raise AssertionError(
            "ADR Collision Guard must use merge-base --is-ancestor for descendant checks"
        )

    # 3. No git fetch command may make the clone shallow when ancestry is tested,
    #    including a flag on a continuation line of the command.
    depth_fetch_lines = [
        " ".join(line.split())
        for line in join_continuations(exec_body)
        if "git fetch" in line and SHALLOW_FETCH_FLAG.search(line)
    ]
    if depth_fetch_lines:
        raise AssertionError(
            "git fetch in ADR Collision Guard must not use --depth (grafts tip and cuts ancestry):\n"
            + "\n".join(f"  {ln}" for ln in depth_fetch_lines)
        )


class AdrCollisionGuardWorkflowContract(unittest.TestCase):
    def workflow_text(self, path: Path) -> str:
        limit = 128 * 1024
        with path.open("rb") as stream:
            content = stream.read(limit)
        self.assertLess(len(content), limit)
        return content.decode("utf-8")

    def test_workflow_contract(self) -> None:
        workflow_path = Path(os.environ.get("VMAFX_RULE_ENFORCEMENT_WORKFLOW", DEFAULT_WORKFLOW))
        content = self.workflow_text(workflow_path)
        job = extract_job(content)
        self.assertIn("name: ADR Collision Guard", job)
        verify_adr_collision_guard(job)

    def freeze_steps(self) -> list[dict[str, object]]:
        content = self.workflow_text(DEFAULT_WORKFLOW)
        steps: list[dict[str, object]] = yaml.safe_load(content)["jobs"]["adr-collision-check"][
            "steps"
        ]
        return steps

    def test_body_freeze_step(self) -> None:
        self.assert_freeze_step(self.freeze_steps())

    def test_planted_nonblocking_freeze_step(self) -> None:
        steps = self.freeze_steps()
        step = next(step for step in steps if step.get("name") == "Check frozen ADR bodies")
        step["continue-on-error"] = True
        with self.assertRaisesRegex(AssertionError, "continue-on-error"):
            self.assert_freeze_step(steps)

    def assert_freeze_step(self, steps: list[dict[str, object]]) -> None:
        names = [step.get("name") for step in steps]
        name = "Check frozen ADR bodies"
        self.assertEqual(names.count(name), 1)
        self.assertLess(
            names.index("Check for ADR number collisions with origin/master"), names.index(name)
        )
        step = steps[names.index(name)]
        self.assertNotIn("continue-on-error", step)
        self.assertEqual(
            step["env"],
            {
                "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
                "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
            },
        )
        self.assertEqual(
            step["run"],
            'python3 scripts/ci/check-adr-body-freeze.py --base "${BASE_SHA}" --head "${HEAD_SHA}"',
        )

    def test_planted_depth_fetch_rejected(self) -> None:
        """Planted negative case: a shallow git fetch must fail the contract."""
        synthetic_job = (
            "  adr-collision-check:\n"
            "    name: ADR Collision Guard\n"
            "    steps:\n"
            "      - uses: actions/checkout@v7\n"
            "        with:\n"
            "          fetch-depth: 0\n"
            "      - name: Fetch PR tip\n"
            "        run: |\n"
            '          git fetch --depth=1 origin "${pr_sha}"\n'
            '          git merge-base --is-ancestor "${HEAD_SHA}" "${pr_sha}"\n'
        )
        with self.assertRaises(AssertionError) as ctx:
            verify_adr_collision_guard(synthetic_job)
        self.assertIn(
            "git fetch in ADR Collision Guard must not use --depth",
            str(ctx.exception),
        )

    def test_planted_continued_depth_fetch_rejected(self) -> None:
        """Planted negative case: a depth flag on a continuation line must fail the contract."""
        for flag in ("--depth=1", "--shallow-since=2026-01-01", "--deepen 5"):
            synthetic_job = (
                "  adr-collision-check:\n"
                "    name: ADR Collision Guard\n"
                "    steps:\n"
                "      - uses: actions/checkout@v7\n"
                "        with:\n"
                "          fetch-depth: 0\n"
                "      - name: Fetch PR tip\n"
                "        run: |\n"
                "          git fetch --no-tags \\\n"
                f'            {flag} origin "${{pr_sha}}"\n'
                '          git merge-base --is-ancestor "${HEAD_SHA}" "${pr_sha}"\n'
            )
            with self.subTest(flag=flag), self.assertRaises(AssertionError) as ctx:
                verify_adr_collision_guard(synthetic_job)
            self.assertIn(flag.split("=")[0].split()[0], str(ctx.exception))

    def test_continued_full_fetch_passes(self) -> None:
        """Boundary case: a continued fetch without a shallow flag keeps the contract."""
        synthetic_job = (
            "  adr-collision-check:\n"
            "    name: ADR Collision Guard\n"
            "    steps:\n"
            "      - uses: actions/checkout@v7\n"
            "        with:\n"
            "          fetch-depth: 0\n"
            "      - name: Fetch PR tip\n"
            "        run: |\n"
            "          git fetch --no-tags \\\n"
            '            origin "${pr_sha}"\n'
            '          git merge-base --is-ancestor "${HEAD_SHA}" "${pr_sha}"\n'
        )
        verify_adr_collision_guard(synthetic_job)

    def test_planted_nonzero_checkout_depth_rejected(self) -> None:
        """Planted negative case: non-zero checkout depth must fail."""
        synthetic_job = (
            "  adr-collision-check:\n"
            "    name: ADR Collision Guard\n"
            "    steps:\n"
            "      - uses: actions/checkout@v7\n"
            "        with:\n"
            "          fetch-depth: 1\n"
            "      - name: Check\n"
            "        run: |\n"
            '          git merge-base --is-ancestor "${HEAD_SHA}" "${pr_sha}"\n'
        )
        with self.assertRaises(AssertionError) as ctx:
            verify_adr_collision_guard(synthetic_job)
        self.assertIn("fetch-depth: 0", str(ctx.exception))


def step_script(workflow_text: str, name: str) -> str:
    """Return the run script of the guard step called `name`."""
    steps = yaml.safe_load(workflow_text)["jobs"]["adr-collision-check"]["steps"]
    scripts = [str(step["run"]) for step in steps if step.get("name") == name]
    if len(scripts) != 1:
        raise AssertionError(f"expected one step named {name!r}, found {len(scripts)}")
    return scripts[0]


@unittest.skipIf(not BASH, "the guard steps are bash scripts and this host has no bash")
class AdrCollisionGuardPhaseTwo(unittest.TestCase):
    """Run the phase-1 and phase-2 steps against planted pull requests in a scratch repository.

    Pull request 1 is the one under check; the stub `gh` lists it with the
    planted open pull requests, and `origin` is the scratch repository itself.
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        stub_dir = self.root / "bin"
        stub_dir.mkdir()
        self.stub = stub_dir / "gh"
        self.write_stub()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.org",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@example.org",
            ADR_GUARD_OPEN_PRS=str(self.root / "open-prs.json"),
            PATH=str(stub_dir) + os.pathsep + os.environ.get("PATH", ""),
        )
        self.git("init", "-q")
        self.git("remote", "add", "origin", str(self.repo))
        self.write("docs/adr/0001-base.md", "base\n")
        # Both steps source it from the checkout.
        self.write(DIFF_BASE_LIB, (ROOT / DIFF_BASE_LIB).read_text(encoding="utf-8"))
        self.base = self.commit("base")
        workflow = DEFAULT_WORKFLOW.read_text(encoding="utf-8")
        self.script = step_script(workflow, PHASE_TWO_STEP)
        self.phase_one = step_script(workflow, PHASE_ONE_STEP)

    def write_stub(self) -> None:
        """Write the stub `gh` that lists the planted open pull requests, with LF newlines."""
        self.stub.write_text(
            '#!/bin/sh\ncat "$ADR_GUARD_OPEN_PRS"\n', encoding="utf-8", newline="\n"
        )
        self.stub.chmod(0o755)

    def git(self, *args: str) -> str:
        return str(
            run(
                [GIT, "-c", "commit.gpgsign=false", *args],
                allowed_executables=(GIT,),
                cwd=self.repo,
                env=self.env,
                text=True,
                capture_output=True,
                check=True,
                timeout_seconds=30,
            ).stdout
        )

    def write(self, name: str, content: str) -> None:
        """Write a fixture file with LF newlines, whatever the platform default."""
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def branch(self, name: str, files: dict[str, str], start: str = "") -> str:
        """Commit `files` on a new branch from `start` (the base by default); return the head."""
        self.git("checkout", "-q", "-b", name, start or self.base)
        for path, content in files.items():
            self.write(path, content)
        return self.commit(name)

    def scan(
        self,
        head: str,
        open_prs: dict[int, str],
        script: str = "",
        bases: dict[int, str] | None = None,
        names: dict[int, str] | None = None,
        forks: frozenset[int] = frozenset(),
        env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """Run phase 2 for pull request 1 at `head`.

        `open_prs` maps number to head; `bases` maps number to base branch
        (master by default). Pull request N has the head branch `pr-N`
        unless `names` gives another; its head lives in a fork when N is in
        `forks`.
        """
        listed = {1: head, **open_prs}
        table = [
            {
                "number": n,
                "headRefName": (names or {}).get(n, f"pr-{n}"),
                "headRefOid": sha,
                "baseRefName": (bases or {}).get(n, "master"),
                "isCrossRepository": n in forks,
            }
            for n, sha in listed.items()
        ]
        self.list_prs(table)
        this = {
            "THIS_HEAD_REF": str(table[0]["headRefName"]),
            "THIS_HEAD_REPO": FORK_REPO if 1 in forks else BASE_REPO,
            **(env or {}),
        }
        return self.run_step(script or self.script, head, this)

    def list_prs(self, table: list[dict[str, object]]) -> None:
        """Write the open pull requests the stub `gh` lists."""
        (self.root / "open-prs.json").write_text(json.dumps(table), encoding="utf-8")

    def check_added(self, head: str, script: str = "") -> tuple[int, str]:
        """Run phase 1 for pull request 1 at `head`."""
        return self.run_step(script or self.phase_one, head)

    def run_step(
        self, script: str, head: str, extra: dict[str, str] | None = None
    ) -> tuple[int, str]:
        """Run one guard step script for pull request 1 at `head`."""
        step = self.root / "step.sh"
        step.write_text(script, encoding="utf-8", newline="\n")
        env = dict(
            self.env,
            BASE_SHA=self.base,
            HEAD_SHA=head,
            THIS_PR="1",
            THIS_HEAD_REF="pr-1",
            THIS_HEAD_REPO=BASE_REPO,
            BASE_REPO=BASE_REPO,
        )
        env.update(extra or {})
        result = run(
            [BASH, "--noprofile", "--norc", "-eo", "pipefail", str(step)],
            allowed_executables=(BASH,),
            cwd=self.repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout_seconds=60,
        )
        return int(result.returncode), str(result.stdout) + str(result.stderr)

    def unfiltered(self, script: str) -> str:
        """A step script whose ADR filter counts every docs/adr/ file with a number."""
        self.assertEqual(script.count(ADR_FILTER), 1, ADR_FILTER)
        return script.replace(ADR_FILTER, UNFILTERED)

    def failing_git(self, args: str) -> dict[str, str]:
        """Environment with a `git` first on PATH that fails the one call with `args`."""
        wrapper_dir = self.root / "failing-git"
        wrapper_dir.mkdir(exist_ok=True)
        wrapper = wrapper_dir / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$*" = "$ADR_GUARD_FAIL_ARGS" ]; then\n'
            '  echo "fatal: planted lookup failure" >&2\n'
            "  exit 128\n"
            "fi\n"
            'exec "$ADR_GUARD_REAL_GIT" "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        wrapper.chmod(0o755)
        return {
            "PATH": str(wrapper_dir) + os.pathsep + self.env["PATH"],
            "ADR_GUARD_FAIL_ARGS": args,
            "ADR_GUARD_REAL_GIT": GIT,
        }

    def mutated(self, skip: str, script: str = "") -> str:
        """A step script (phase 2 by default) with one condition replaced by `false`."""
        script = script or self.script
        self.assertEqual(script.count(skip), 1, skip)
        return script.replace(skip, "false")

    def behind_a_deletion(self) -> tuple[str, str]:
        """This PR, which adds no ADR, and a base tip that dropped an ADR after the fork."""
        head = self.branch("this", {"notes.md": "this\n"})
        self.git("checkout", "-q", "-b", "moved", self.base)
        self.git("rm", "-q", "docs/adr/0001-base.md")
        return head, self.commit("drop an ADR")

    def from_base_tip(self, script: str) -> str:
        """A step script that lists the added files from the base tip."""
        self.assertEqual(script.count(MERGE_BASE_DIFF), 1, MERGE_BASE_DIFF)
        return script.replace(MERGE_BASE_DIFF, BASE_TIP_DIFF)

    def carried_pair(self) -> tuple[str, str]:
        """A sibling PR and this PR that each add the same ADR file, same content."""
        sibling = self.branch("sibling", {CARRIED_ADR: "carried\n"})
        head = self.branch("this", {CARRIED_ADR: "carried\n", "notes.md": "this\n"})
        return sibling, head

    def merged_pair(self) -> tuple[str, str]:
        """A PR whose head this PR merged, after which this PR changed the ADR."""
        merged = self.branch("merged", {CARRIED_ADR: "first\n"})
        self.branch("this", {"notes.md": "this\n"})
        self.git("merge", "-q", "--no-ff", "--no-edit", merged)
        self.write(CARRIED_ADR, "changed\n")
        return merged, self.commit("change the carried ADR")

    def test_same_adr_carried_by_a_sibling_pr_passes(self) -> None:
        sibling, head = self.carried_pair()
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 0, out)
        self.assertIn(f"PR #2 (pr-2) carries {CARRIED_ADR} unchanged", out)

    def test_shell_files_stay_lf_where_python_writes_crlf(self) -> None:
        """Native Windows Python writes CRLF unless told otherwise; stub, step and fixtures stay LF."""
        write_text = Path.write_text

        def windows_write(
            path: Path,
            data: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            return write_text(path, data, encoding, errors, "\r\n" if newline is None else newline)

        with mock.patch.object(Path, "write_text", windows_write):
            self.write_stub()
            sibling, head = self.carried_pair()
            code, out = self.scan(head, {2: sibling})
        self.assertNotIn(b"\r", self.stub.read_bytes())
        self.assertNotIn(b"\r", (self.root / "step.sh").read_bytes())
        self.assertEqual((self.repo / CARRIED_ADR).read_bytes(), b"carried\n")
        self.assertEqual(self.git("cat-file", "-s", f"{head}:{CARRIED_ADR}").strip(), "8")
        self.assertEqual(code, 0, out)
        self.assertIn(f"PR #2 (pr-2) carries {CARRIED_ADR} unchanged", out)

    def test_same_name_with_other_content_fails(self) -> None:
        sibling = self.branch("sibling", {CARRIED_ADR: "theirs\n"})
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)
        self.assertIn(f"Open PR #2 also contains: {CARRIED_ADR}", out)

    def test_other_file_with_the_same_number_fails(self) -> None:
        sibling = self.branch("sibling", {OTHER_ADR: "carried\n"})
        head = self.branch("this", {CARRIED_ADR: "carried\n"})
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 1, out)
        self.assertIn(f"Open PR #2 also contains: {OTHER_ADR}", out)

    def executable_sibling(self) -> str:
        """A sibling PR that adds the carried ADR with the same blob, mode 100755."""
        self.git("checkout", "-q", "-b", "sibling", self.base)
        self.write(CARRIED_ADR, "carried\n")
        self.git("add", CARRIED_ADR)
        self.git("update-index", "--chmod=+x", CARRIED_ADR)
        self.git("commit", "-q", "-m", "sibling")
        # The file on disk keeps mode 100644: match it to the commit.
        self.git("reset", "-q", "--hard")
        return self.git("rev-parse", "HEAD").strip()

    def test_same_path_and_blob_with_another_mode_fails(self) -> None:
        sibling = self.executable_sibling()
        head = self.branch("this", {CARRIED_ADR: "carried\n"})
        self.assertIn("100755", self.git("ls-tree", sibling, "--", CARRIED_ADR))
        self.assertIn("100644", self.git("ls-tree", head, "--", CARRIED_ADR))
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)
        script = self.script
        for new, old in ENTRY_COMPARISON.items():
            self.assertEqual(script.count(new), 1, new)
            script = script.replace(new, old)
        code, out = self.scan(head, {2: sibling}, script)
        self.assertEqual(code, 0, out)
        self.assertIn(f"carries {CARRIED_ADR} unchanged", out)

    def test_two_new_adrs_with_one_number_fail(self) -> None:
        head = self.branch("this", {CARRIED_ADR: "carried\n", OTHER_ADR: "other\n"})
        code, out = self.check_added(head)
        self.assertEqual(code, 1, out)
        self.assertIn(
            f"ADR number collision inside this PR: prefix 0900 is used by {CARRIED_ADR} {OTHER_ADR}",
            out,
        )

    def test_new_adrs_with_distinct_numbers_pass(self) -> None:
        head = self.branch("this", {CARRIED_ADR: "carried\n", "docs/adr/0901-next.md": "next\n"})
        code, out = self.check_added(head)
        self.assertEqual(code, 0, out)
        self.assertIn("all 2 ADR file(s) have unique prefix(es)", out)

    def test_merged_pr_adr_with_our_number_fails_in_phase_one(self) -> None:
        """Phase 2 passes over a PR this head contains; phase 1 compares its ADR with ours."""
        merged = self.branch("merged", {CARRIED_ADR: "first\n"})
        self.branch("this", {OTHER_ADR: "ours\n"})
        self.git("merge", "-q", "--no-ff", "--no-edit", merged)
        head = self.git("rev-parse", "HEAD").strip()
        code, out = self.scan(head, {2: merged})
        self.assertEqual(code, 0, out)
        self.assertIn(CONTAINED, out)
        code, out = self.check_added(head)
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision inside this PR: prefix 0900", out)

    def test_pr_whose_head_this_head_contains_is_skipped(self) -> None:
        merged, head = self.merged_pair()
        code, out = self.scan(head, {2: merged})
        self.assertEqual(code, 0, out)
        self.assertIn(CONTAINED, out)
        self.assertIn(f"this head holds {CARRIED_ADR} of PR #2 (pr-2); not a collision", out)
        code, out = self.scan(head, {2: merged}, self.mutated(HELD_CHECK))
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)

    def test_contained_pr_adr_this_head_removed_fails(self) -> None:
        """This head merged PR 2, removed its ADR and added another with the number.

        The merge queue squashes: if PR 2 lands first, its ADR stays on master
        next to the replacement, so phase 2 fails although phase 1 passes.
        """
        merged = self.branch("merged", {CARRIED_ADR: "first\n"})
        self.branch("this", {"notes.md": "this\n"})
        self.git("merge", "-q", "--no-ff", "--no-edit", merged)
        self.git("rm", "-q", CARRIED_ADR)
        self.write(REPLACEMENT_ADR, "replacement\n")
        head = self.commit("replace the merged ADR")
        code, out = self.check_added(head)
        self.assertEqual(code, 0, out)
        code, out = self.scan(head, {2: merged})
        self.assertEqual(code, 1, out)
        self.assertIn(CONTAINED, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)
        self.assertIn(f"Open PR #2 also contains: {CARRIED_ADR}", out)
        skip_whole_pr = self.script.replace(HELD_CHECK, "true")
        self.assertEqual(self.script.count(HELD_CHECK), 1, HELD_CHECK)
        code, out = self.scan(head, {2: merged}, skip_whole_pr)
        self.assertEqual(code, 0, out)

    def test_contained_pr_adr_replaced_by_a_directory_fails(self) -> None:
        """This head merged PR 2, replaced its ADR with a directory and added another ADR
        with the same number.

        A directory is no ADR file, so the removed file still collides.
        """
        merged = self.branch("merged", {CARRIED_ADR: "first\n"})
        self.branch("this", {"notes.md": "this\n"})
        self.git("merge", "-q", "--no-ff", "--no-edit", merged)
        self.git("rm", "-q", CARRIED_ADR)
        self.write(CARRIED_ADR + "/inner.txt", "inner\n")
        self.write(REPLACEMENT_ADR, "replacement\n")
        head = self.commit("replace the merged ADR file with a directory")
        code, out = self.check_added(head)
        self.assertEqual(code, 0, out)
        code, out = self.scan(head, {2: merged})
        self.assertEqual(code, 1, out)
        self.assertIn(CONTAINED, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)
        self.assertIn(f"Open PR #2 also contains: {CARRIED_ADR}", out)
        self.assertNotIn(f"this head holds {CARRIED_ADR}", out)
        self.assertEqual(self.script.count(HELD_CHECK), 1, HELD_CHECK)
        code, out = self.scan(head, {2: merged}, self.script.replace(HELD_CHECK, OLD_HELD_CHECK))
        self.assertEqual(code, 0, out)
        self.assertIn(f"this head holds {CARRIED_ADR} of PR #2 (pr-2); not a collision", out)

    def test_descendant_pr_is_still_skipped(self) -> None:
        head = self.branch("this", {CARRIED_ADR: "carried\n"})
        child = self.branch("child", {"docs/adr/0900-child.md": "child\n"}, start=head)
        code, out = self.scan(head, {2: child})
        self.assertEqual(code, 0, out)
        self.assertIn("skipping descendant commit PR #2 (pr-2)", out)

    def test_pr_without_new_adr_skips_the_scan(self) -> None:
        sibling = self.branch("sibling", {CARRIED_ADR: "carried\n"})
        head = self.branch("this", {"notes.md": "this\n"})
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 0, out)
        self.assertIn("no new ADR files, skipping open-PR scan", out)

    def stacked_chain(self) -> tuple[str, str, str]:
        """This PR and two PRs with our ADR number whose commits do not descend from its head."""
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        child = self.branch("child", {OTHER_ADR: "child\n"})
        grandchild = self.branch("grandchild", {"docs/adr/0900-grandchild.md": "grandchild\n"})
        for pr in (child, grandchild):
            self.assertNotEqual(self.git("merge-base", head, pr).strip(), head)
        return head, child, grandchild

    def test_stacked_pr_chain_with_divergent_history_is_skipped(self) -> None:
        """The base branch chain alone marks a stacked PR, whatever its commit ancestry."""
        head, child, grandchild = self.stacked_chain()
        code, out = self.scan(head, {2: child, 3: grandchild}, bases={2: "pr-1", 3: "pr-2"})
        self.assertEqual(code, 0, out)
        self.assertIn("skipping stacked descendant PR #2 (pr-2)", out)
        self.assertIn("skipping stacked descendant PR #3 (pr-3)", out)

    def test_pr_on_a_chain_that_leaves_this_branch_fails(self) -> None:
        """A chain that never reaches this branch is no stack: the collision fails."""
        head, child, grandchild = self.stacked_chain()
        code, out = self.scan(head, {2: child, 3: grandchild}, bases={3: "pr-2"})
        self.assertEqual(code, 1, out)
        self.assertNotIn("skipping stacked descendant", out)
        self.assertIn(f"Open PR #2 also contains: {OTHER_ADR}", out)
        self.assertIn("Open PR #3 also contains: docs/adr/0900-grandchild.md", out)

    def test_base_adr_with_our_number_fails_in_phase_one(self) -> None:
        head = self.branch("this", {"docs/adr/0001-other.md": "ours\n"})
        code, out = self.check_added(head)
        self.assertEqual(code, 1, out)
        self.assertIn(
            "ADR number collision: docs/adr/0001-other.md uses prefix 0001, "
            "but the PR base already has: docs/adr/0001-base.md",
            out,
        )

    def test_adr_the_base_dropped_after_the_fork_is_not_ours_in_phase_one(self) -> None:
        head, tip = self.behind_a_deletion()
        code, out = self.run_step(self.phase_one, head, {"BASE_SHA": tip})
        self.assertEqual(code, 0, out)
        self.assertIn("no new ADR files in this PR", out)
        code, out = self.run_step(self.from_base_tip(self.phase_one), head, {"BASE_SHA": tip})
        self.assertNotIn("no new ADR files in this PR", out)

    def test_adr_the_base_dropped_after_the_fork_is_not_ours_in_phase_two(self) -> None:
        head, tip = self.behind_a_deletion()
        code, out = self.scan(head, {}, env={"BASE_SHA": tip})
        self.assertEqual(code, 0, out)
        self.assertIn("no new ADR files, skipping open-PR scan", out)
        code, out = self.scan(
            head, {}, script=self.from_base_tip(self.script), env={"BASE_SHA": tip}
        )
        self.assertNotIn("no new ADR files, skipping open-PR scan", out)

    def test_both_phases_fail_without_a_merge_base(self) -> None:
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        self.git("checkout", "-q", "--orphan", "unrelated")
        tip = self.commit("unrelated root")
        self.git("checkout", "-q", "this")
        message = "adr-collision-check: no merge base of"
        code, out = self.run_step(self.phase_one, head, {"BASE_SHA": tip})
        self.assertNotEqual(code, 0, out)
        self.assertIn(message, out)
        code, out = self.scan(head, {}, env={"BASE_SHA": tip})
        self.assertNotEqual(code, 0, out)
        self.assertIn(message, out)

    def landed_parent(self, landed: str, mode: str = "") -> tuple[str, str]:
        """A stacked PR that carries its parent's ADR, and a base tip with the parent squashed."""
        head = self.branch("this", {CARRIED_ADR: "carried\n", "notes.md": "this\n"})
        self.git("checkout", "-q", "-b", "moved", self.base)
        self.write(CARRIED_ADR, landed)
        self.git("add", CARRIED_ADR)
        if mode:
            self.git("update-index", f"--chmod={mode}", CARRIED_ADR)
        self.git("commit", "-q", "-m", "squash the parent")
        return head, self.git("rev-parse", "HEAD").strip()

    def test_parents_adr_on_the_base_is_not_ours_in_phase_one(self) -> None:
        head, tip = self.landed_parent("carried\n")
        code, out = self.run_step(self.phase_one, head, {"BASE_SHA": tip})
        self.assertEqual(code, 0, out)
        self.assertIn("no new ADR files in this PR", out)
        code, out = self.run_step(self.mutated(SAME_ENTRY, self.phase_one), head, {"BASE_SHA": tip})
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision", out)

    def test_parents_adr_on_the_base_is_not_ours_in_phase_two(self) -> None:
        head, tip = self.landed_parent("carried\n")
        code, out = self.scan(head, {}, env={"BASE_SHA": tip})
        self.assertEqual(code, 0, out)
        self.assertIn("no new ADR files, skipping open-PR scan", out)
        code, out = self.scan(head, {}, script=self.mutated(SAME_ENTRY), env={"BASE_SHA": tip})
        self.assertNotIn("no new ADR files, skipping open-PR scan", out)

    def assert_still_collides(self, landed: str, mode: str = "") -> None:
        """Phase 1 refuses our ADR when the base holds another file at its path."""
        head, tip = self.landed_parent(landed, mode)
        code, out = self.run_step(self.phase_one, head, {"BASE_SHA": tip})
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision", out)

    def test_adr_the_base_holds_with_other_content_fails_in_phase_one(self) -> None:
        self.assert_still_collides("other\n")

    def test_adr_the_base_holds_with_another_mode_fails_in_phase_one(self) -> None:
        self.assert_still_collides("carried\n", "+x")

    def non_markdown_base(self) -> str:
        """A base with a non-Markdown file that carries our ADR number, and our head on it."""
        self.write(NOTES_FILE, "notes\n")
        self.write(NESTED_FILE, "nested\n")
        self.base = self.commit("notes with an ADR number")
        return self.branch("this", {CARRIED_ADR: "ours\n"})

    def test_non_markdown_base_file_with_our_number_passes(self) -> None:
        head = self.non_markdown_base()
        code, out = self.check_added(head)
        self.assertEqual(code, 0, out)
        self.assertIn("all 1 ADR file(s) have unique prefix(es)", out)

    def test_non_markdown_open_pr_file_with_our_number_passes(self) -> None:
        sibling = self.branch(
            "sibling",
            {NOTES_FILE: "notes\n", NESTED_FILE: "nested\n"},
        )
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 0, out)
        self.assertIn("no collisions with open PRs", out)

    def test_planted_mutation_of_the_scan_filter_fails(self) -> None:
        """Without the Markdown filter, a non-Markdown file with our number collides."""
        sibling = self.branch("sibling", {NOTES_FILE: "notes\n"})
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        code, out = self.scan(head, {2: sibling}, self.unfiltered(self.script))
        self.assertEqual(code, 1, out)
        self.assertIn(f"Open PR #2 also contains: {NOTES_FILE}", out)
        self.git("checkout", "-q", self.base)
        self.git("branch", "-q", "-D", "this")
        head = self.non_markdown_base()
        code, out = self.check_added(head, self.unfiltered(self.phase_one))
        self.assertEqual(code, 1, out)
        self.assertIn("but the PR base already has: docs/adr/0900-folder", out)
        self.assertIn(NOTES_FILE, out)

    def test_planted_mutations_of_the_skips_fail(self) -> None:
        """Each skip is what turns its planted case green: without it the case fails."""
        sibling, head = self.carried_pair()
        code, out = self.scan(head, {2: sibling}, self.mutated(SAME_ENTRY_SKIP))
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)
        self.git("checkout", "-q", self.base)
        self.git("branch", "-q", "-D", "this")
        merged, head = self.merged_pair()
        code, out = self.scan(head, {2: merged}, self.mutated(CONTAINS_SKIP))
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)
        self.git("checkout", "-q", self.base)
        self.git("branch", "-q", "-D", "this")
        head, child, _ = self.stacked_chain()
        code, out = self.scan(head, {2: child}, self.mutated(STACKED_SKIP), bases={2: "pr-1"})
        self.assertEqual(code, 1, out)
        self.assertIn("ADR number collision with open PR #2 (pr-2)", out)

    def test_planted_mutation_of_the_duplicate_check_passes(self) -> None:
        """Without the phase-1 comparison, two new ADRs with one number pass."""
        head = self.branch("this", {CARRIED_ADR: "carried\n", OTHER_ADR: "other\n"})
        code, out = self.check_added(head, self.mutated(DUPLICATE_CHECK, self.phase_one))
        self.assertEqual(code, 0, out)
        self.assertNotIn("inside this PR: prefix", out)

    def test_planted_mutation_of_the_descendant_skip_fails(self) -> None:
        """Without the commit-ancestry skip, a PR rebased onto this head collides."""
        head = self.branch("this", {CARRIED_ADR: "carried\n"})
        child = self.branch("child", {"docs/adr/0900-child.md": "child\n"}, start=head)
        code, out = self.scan(head, {2: child}, self.mutated(DESCENDANT_SKIP))
        self.assertEqual(code, 1, out)
        self.assertIn("Open PR #2 also contains: docs/adr/0900-child.md", out)

    def test_checked_head_counts_top_level_adr_files_only(self) -> None:
        """A note or a nested file this PR adds with our number holds no ADR number."""
        head = self.branch(
            "this", {CARRIED_ADR: "ours\n", NOTES_FILE: "notes\n", NESTED_FILE: "nested\n"}
        )
        code, out = self.check_added(head)
        self.assertEqual(code, 0, out)
        self.assertIn("all 1 ADR file(s) have unique prefix(es)", out)
        code, out = self.check_added(head, self.unfiltered(self.phase_one))
        self.assertEqual(code, 1, out)
        self.assertIn(f"prefix 0900 is used by {CARRIED_ADR} {NESTED_FILE} {NOTES_FILE}", out)

    def test_checked_head_without_an_adr_file_skips_the_open_pr_scan(self) -> None:
        sibling = self.branch("sibling", {CARRIED_ADR: "theirs\n"})
        head = self.branch("this", {NOTES_FILE: "notes\n", NESTED_FILE: "nested\n"})
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 0, out)
        self.assertIn("no new ADR files, skipping open-PR scan", out)
        code, out = self.scan(head, {2: sibling}, self.unfiltered(self.script))
        self.assertEqual(code, 1, out)
        self.assertIn(f"Open PR #2 also contains: {CARRIED_ADR}", out)

    def test_adr_name_with_a_space_counts_in_both_phases(self) -> None:
        sibling = self.branch("sibling", {OTHER_ADR: "theirs\n"})
        head = self.branch("this", {SPACED_ADR: "ours\n"})
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 1, out)
        self.assertIn(f"This PR adds {SPACED_ADR} (ADR number 0900).", out)
        self.assertIn(f"Open PR #2 also contains: {OTHER_ADR}", out)
        self.write(CARRIED_ADR, "second\n")
        head = self.commit("a second ADR with the number")
        code, out = self.check_added(head)
        self.assertEqual(code, 1, out)
        self.assertIn(f"prefix 0900 is used by {CARRIED_ADR} {SPACED_ADR}", out)

    def test_open_pr_adr_name_with_a_space_collides(self) -> None:
        sibling = self.branch("sibling", {SPACED_ADR: "theirs\n"})
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        code, out = self.scan(head, {2: sibling})
        self.assertEqual(code, 1, out)
        self.assertIn(f"Open PR #2 also contains: {SPACED_ADR}", out)

    def test_base_directory_named_like_an_adr_file_passes(self) -> None:
        """A base directory docs/adr/NNNN-*.md/ is a tree entry and holds no ADR number."""
        self.write(MD_DIRECTORY_FILE, "inner\n")
        self.base = self.commit("a directory named like an ADR file")
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        code, out = self.check_added(head)
        self.assertEqual(code, 0, out)
        self.assertIn("all 1 ADR file(s) have unique prefix(es)", out)
        self.assertEqual(self.phase_one.count(BASE_BLOB_SCAN), 1, BASE_BLOB_SCAN)
        code, out = self.check_added(head, self.phase_one.replace(BASE_BLOB_SCAN, BASE_TREE_SCAN))
        self.assertEqual(code, 1, out)
        self.assertIn("but the PR base already has: docs/adr/0900-folder.md", out)

    def test_contained_pr_with_a_kept_and_a_removed_adr(self) -> None:
        """Only the ADR file this head removed collides; the one it kept passes."""
        merged = self.branch("merged", {CARRIED_ADR: "first\n", KEPT_ADR: "kept\n"})
        self.branch("this", {"notes.md": "this\n"})
        self.git("merge", "-q", "--no-ff", "--no-edit", merged)
        self.git("rm", "-q", CARRIED_ADR)
        self.write(REPLACEMENT_ADR, "replacement\n")
        head = self.commit("replace one merged ADR")
        code, out = self.check_added(head)
        self.assertEqual(code, 0, out)
        code, out = self.scan(head, {2: merged})
        self.assertEqual(code, 1, out)
        self.assertIn(f"this head holds {KEPT_ADR} of PR #2 (pr-2); not a collision", out)
        self.assertIn(f"This PR adds {REPLACEMENT_ADR} (ADR number 0900).", out)
        self.assertIn(f"Open PR #2 also contains: {CARRIED_ADR}", out)
        self.assertNotIn(f"also contains: {KEPT_ADR}", out)

    def test_failed_held_lookup_fails_the_step(self) -> None:
        """A failed tree lookup is an error, not an absent entry that reads as a collision."""
        merged = self.branch("merged", {OTHER_ADR: "merged\n"})
        self.branch("this", {CARRIED_ADR: "ours\n"})
        self.git("merge", "-q", "--no-ff", "--no-edit", merged)
        head = self.git("rev-parse", "HEAD").strip()
        code, out = self.scan(head, {2: merged})
        self.assertEqual(code, 0, out)
        self.assertIn(f"this head holds {OTHER_ADR} of PR #2 (pr-2)", out)
        failing = self.failing_git(f"ls-tree --format=%(objecttype) {head} -- {OTHER_ADR}")
        code, out = self.scan(head, {2: merged}, env=failing)
        self.assertEqual(code, 128, out)
        self.assertIn("planted lookup failure", out)
        self.assertNotIn("ADR number collision", out)

    def test_failed_entry_lookup_fails_the_step(self) -> None:
        sibling, head = self.carried_pair()
        failing = self.failing_git(f"ls-tree {sibling} -- {CARRIED_ADR}")
        code, out = self.scan(head, {2: sibling}, env=failing)
        self.assertEqual(code, 128, out)
        self.assertIn("planted lookup failure", out)
        self.assertNotIn("ADR number collision", out)

    def test_fork_head_named_like_the_base_branch_is_no_stack(self) -> None:
        """A fork head branch named master does not make every PR on master a stacked child."""
        sibling = self.branch("sibling", {OTHER_ADR: "theirs\n"})
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        names, forks = {1: "master"}, frozenset({1})
        code, out = self.scan(head, {2: sibling}, names=names, forks=forks)
        self.assertEqual(code, 1, out)
        self.assertNotIn("skipping stacked descendant", out)
        self.assertIn(f"Open PR #2 also contains: {OTHER_ADR}", out)
        self.assertEqual(self.script.count(SAME_REPO_HEAD), 1, SAME_REPO_HEAD)
        same_repo = self.script.replace(SAME_REPO_HEAD, "if False:")
        code, out = self.scan(head, {2: sibling}, same_repo, names=names, forks=forks)
        self.assertEqual(code, 0, out)
        self.assertIn("skipping stacked descendant PR #2 (pr-2)", out)

    def test_fork_head_named_like_a_chain_link_is_no_stack(self) -> None:
        """Only head branches of this repository link a stack chain."""
        sibling = self.branch("sibling", {OTHER_ADR: "theirs\n"})
        stacked = self.branch("stacked", {"notes.md": "stacked\n"})
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        prs = {2: sibling, 3: stacked}
        bases, names, forks = {2: "feature", 3: "pr-1"}, {3: "feature"}, frozenset({3})
        code, out = self.scan(head, prs, bases=bases, names=names, forks=forks)
        self.assertEqual(code, 1, out)
        self.assertIn("skipping stacked descendant PR #3 (feature)", out)
        self.assertNotIn("skipping stacked descendant PR #2", out)
        self.assertIn(f"Open PR #2 also contains: {OTHER_ADR}", out)
        self.assertEqual(self.script.count(CROSS_REPO_FILTER), 1, CROSS_REPO_FILTER)
        unqualified = self.script.replace(CROSS_REPO_FILTER, "")
        code, out = self.scan(head, prs, unqualified, bases=bases, names=names, forks=forks)
        self.assertEqual(code, 0, out)
        self.assertIn("skipping stacked descendant PR #2 (pr-2)", out)

    def test_empty_open_pr_listing_with_a_new_adr_passes(self) -> None:
        head = self.branch("this", {CARRIED_ADR: "ours\n"})
        self.list_prs([])
        code, out = self.run_step(self.script, head)
        self.assertEqual(code, 0, out)
        self.assertIn("no collisions with open PRs", out)


if __name__ == "__main__":
    unittest.main()
