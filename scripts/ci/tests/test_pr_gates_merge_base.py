#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The pull request gates read the diff from the merge base, not from BASE_SHA.

GitHub's ``pull_request.base.sha`` is the base branch tip when the event fired.
A pull request that fell behind it was judged on every file master changed
since the fork: the deliverables gate refused it for the rendered files
(ADR-2197) master re-renders on every landing, and the ``docs/state.md`` gate
passed it for a state row master added. Each case builds a repository whose
master moved after the pull request branched, runs the gate with
``BASE_SHA`` = master's tip, and asserts the verdict the pull request's own
change deserves. A base with no merge base fails closed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import TextCommandResult  # noqa: E402
from scripts.lib.safe_subprocess import run as safe_run  # noqa: E402

CI = ROOT / "scripts" / "ci"
GIT = shutil.which("git") or "/usr/bin/git"
BASH = shutil.which("bash") or "/bin/bash"
GIT_TIMEOUT_S = 60
SCRIPT_TIMEOUT_S = 60
# A git hook exports GIT_DIR and GIT_INDEX_FILE; with them the fixture's init, commits and
# checkouts, and the gates under test, would act on the caller's repository.
CLEAN = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
IDENT = {
    "GIT_AUTHOR_NAME": "Ada",
    "GIT_AUTHOR_EMAIL": "ada@example.org",
    "GIT_COMMITTER_NAME": "Ada",
    "GIT_COMMITTER_EMAIL": "ada@example.org",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}
FULL = (
    "- [ ] **Research digest** — no digest needed: trivial\n"
    "- [ ] **Decision matrix** — no alternatives: only-one-way fix\n"
    "- [ ] **AGENTS.md invariant note** — no rebase-sensitive invariants\n"
    "- [x] **Reproducer / smoke-test command** — below\n"
    "- [x] **CHANGELOG fragment** — changelog.d/fixed/x.md\n"
    "- [ ] **Rebase note** — no rebase impact: tooling only\n"
)
SMALL = (
    "small PR (ADR-2461)\n"
    "- [x] **Reproducer / smoke-test command** — below\n"
    "- [x] **CHANGELOG fragment** — changelog.d/fixed/x.md\n"
)
WORKFLOWS = ROOT / ".github" / "workflows"
RULES = WORKFLOWS / "rule-enforcement.yml"
DOC_SUBSTANCE = ("Doc-Substance Gate", "Path-mapped docs coverage check")
ADR_BACKFILL = ("ADR-Backfill Advisory", "Scan diff for policy-surface edits without a new ADR")
DRY_RUN = WORKFLOWS / "release-dry-run.yml"
PLAN_STEP = ("Plan release dry run", "Select the dry runs the change needs")
PLAN_SCRIPT = CI / "release-dry-run-plan.sh"
MCP_SOURCE = "mcp-server/vmaf-mcp/src/vmaf_mcp/server.py"
# `git diff A..B` or `git diff A B` with BASE_SHA first: the base tip, not the fork point.
TIP_DIFF = re.compile(
    r"\$\{?BASE_SHA\}?\"?\.\.(?!\.)"
    r"|\bgit\b[^\n|;]*\sdiff\s[^\n|;]*\$\{?BASE_SHA\}?\"?\s+\"?(?:\$\{?HEAD_SHA|HEAD\b)"
)
# This step compares the base tip with the checked-out merge commit, not with the head: that
# difference is the pull request's own change.
MERGE_COMMIT_DIFFS = [
    "rule-enforcement.yml: release-script-contract: "
    "Channel linters accept the generated recipes (#2314)"
]
HEADER = "core/include/libvmaf/libvmaf.h"
PATCH = "ffmpeg-patches/0001-libvmaf.patch"


def step_run(job_name: str, step_name: str, workflow: Path = RULES) -> str:
    """The `run` text of one step of ``workflow``, found by job and step display names."""
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    for job in jobs.values():
        if job.get("name") == job_name:
            for step in job["steps"]:
                if step.get("name") == step_name:
                    return str(step["run"])
    raise AssertionError(f"no step {step_name!r} in job {job_name!r}")


def tip_diff_steps(workflows: Path) -> list[str]:
    """Each `workflow: job: step` whose `run` diffs from the base tip in the two-dot or two-argument form."""
    found = []
    for path in sorted(workflows.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_id, job in (data.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if TIP_DIFF.search(str(step.get("run", "")).replace("\\\n", " ")):
                    found.append(f"{path.name}: {job_id}: {step.get('name', '?')}")
    return found


class BehindBase(unittest.TestCase):
    """A pull request branched from ``fork``; master then moved to ``tip``."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        self.git("init", "-q", "-b", "master")
        self.commit(
            "base",
            {
                "README.md": "base\n",
                "CHANGELOG.md": "# Changelog\n",
                "docs/adr/README.md": "# ADRs\n",
                "docs/state.md": "# state\n",
                HEADER: "int vmaf_widget_open(void);\n",
                PATCH: "+  ret = vmaf_widget_open();\n",
                # The surface check refuses a series without a test script.
                "ffmpeg-patches/test/check-widget.sh": "#!/bin/sh\nexit 0\n",
            },
        )
        self.fork = self.rev("HEAD")

    def git(self, *args: str) -> str:
        """Execute a git command within the test repository and return its output."""
        env = {**CLEAN, **IDENT}
        done = subprocess.run(  # noqa: S603 -- fixed argv, no shell, fixture repo
            [GIT, *args],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=GIT_TIMEOUT_S,
        )
        return done.stdout

    def rev(self, ref: str) -> str:
        return self.git("rev-parse", ref).strip()

    def commit(self, message: str, files: dict[str, str]) -> None:
        for rel, content in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def pull_request(self, files: dict[str, str]) -> str:
        """Branch from the fork point, commit ``files``; return the head."""
        self.git("checkout", "-q", "-b", "pr", self.fork)
        self.commit("change", {"changelog.d/fixed/x.md": "- fixed a thing\n", **files})
        head = self.rev("HEAD")
        self.git("checkout", "-q", "master")
        return head

    def master_moves(self, files: dict[str, str]) -> str:
        self.git("checkout", "-q", "master")
        self.commit("landed elsewhere", files)
        return self.rev("HEAD")

    def run_gate(
        self, script: str, base: str, head: str, **env: str
    ) -> subprocess.CompletedProcess[str]:
        """Execute a CI gate script against the fixture repository with base and head."""
        clean = {k: v for k, v in CLEAN.items() if k not in ("PR_BODY", "PR_TITLE")}
        clean.update(BASE_SHA=base, HEAD_SHA=head, **env)
        return subprocess.run(  # noqa: S603 -- fixed argv, no shell, gate under test
            [BASH, str(CI / script)],
            cwd=self.repo,
            env=clean,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=SCRIPT_TIMEOUT_S,
        )

    # --- deliverables-check.sh ---------------------------------------------

    def test_rendered_files_master_changed_are_not_the_pull_requests(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        tip = self.master_moves(
            {"CHANGELOG.md": "# Changelog\n\n## 1.0\n", "docs/adr/README.md": "x\n"}
        )
        res = self.run_gate("deliverables-check.sh", tip, head, PR_BODY=FULL)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("ADR-2197 rendered file", res.stdout)

    def test_a_pull_request_that_edits_a_rendered_file_still_fails(self) -> None:
        head = self.pull_request({"CHANGELOG.md": "# Changelog\n\nhand edit\n"})
        tip = self.master_moves({"README.md": "moved\n"})
        res = self.run_gate("deliverables-check.sh", tip, head, PR_BODY=FULL)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("ADR-2197 rendered file", res.stdout)
        self.assertIn("CHANGELOG.md", res.stdout)

    def test_the_small_pr_counter_counts_only_the_pull_requests_lines(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        big = "".join(f"line {i}\n" for i in range(300))
        tip = self.master_moves({"core/src/landed.c": big, "python/test/landed.py": big})
        res = self.run_gate("deliverables-check.sh", tip, head, PR_BODY=SMALL)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("small PR track", res.stdout)

    def test_no_merge_base_fails_closed(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        self.git("checkout", "-q", "--orphan", "elsewhere")
        self.commit("unrelated", {"README.md": "unrelated\n"})
        unrelated = self.rev("HEAD")
        self.git("checkout", "-q", "master")
        for script in (
            "deliverables-check.sh",
            "state-md-touch-check.sh",
            "ffmpeg-patches-surface-check.sh",
        ):
            with self.subTest(script=script):
                res = self.run_gate(script, unrelated, head, PR_BODY=FULL, PR_TITLE="fix: x")
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn("no merge base", res.stderr)

    # --- state-md-touch-check.sh -------------------------------------------

    def test_a_state_row_master_added_does_not_count_for_the_pull_request(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        tip = self.master_moves(
            {"docs/state.md": "# state\n\n| **T-X-2026-10-10** | closed by PR #1 | x |\n"}
        )
        res = self.run_gate(
            "state-md-touch-check.sh", tip, head, PR_TITLE="fix: a bug", PR_BODY="Body."
        )
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)

    def test_the_pull_requests_own_state_row_still_counts(self) -> None:
        head = self.pull_request(
            {"docs/state.md": "# state\n\n| **T-Y-2026-10-10** | closed by PR #2 | y |\n"}
        )
        tip = self.master_moves({"README.md": "moved\n"})
        res = self.run_gate(
            "state-md-touch-check.sh", tip, head, PR_TITLE="fix: a bug", PR_BODY="Body."
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # --- ffmpeg-patches-surface-check.sh -----------------------------------

    def test_a_header_change_master_landed_needs_no_patch_update(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        tip = self.master_moves({HEADER: "int vmaf_widget_open(int flags);\n"})
        res = self.run_gate("ffmpeg-patches-surface-check.sh", tip, head, PR_BODY="Body.")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_the_pull_requests_own_header_change_still_needs_one(self) -> None:
        head = self.pull_request({HEADER: "int vmaf_widget_open(int flags);\n"})
        tip = self.master_moves({"README.md": "moved\n"})
        res = self.run_gate("ffmpeg-patches-surface-check.sh", tip, head, PR_BODY="Body.")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)

    # --- classify-dependency-pr.sh and release-pr-exempt.sh ----------------

    def test_the_bot_classifier_has_no_silent_two_dot_fallback(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        self.git("checkout", "-q", "--orphan", "elsewhere")
        self.commit("unrelated", {"README.md": "unrelated\n"})
        unrelated = self.rev("HEAD")
        self.git("checkout", "-q", "master")
        res = self.run_gate(
            "classify-dependency-pr.sh",
            unrelated,
            head,
            PR_AUTHOR="renovate[bot]",
            HEAD_REF="renovate/x",
        )
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("no merge base", res.stderr)
        res = self.run_gate(
            "release-pr-exempt.sh",
            unrelated,
            head,
            HEAD_REF="release-please--branches--master--components--vmafx",
            PR_AUTHOR="lusoris",
            PR_AUTHOR_TYPE="User",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("exempt=false", res.stdout)
        self.assertIn("no merge base", res.stderr)

    # --- rule-enforcement.yml: Doc-Substance Gate, ADR-Backfill Advisory ---

    def run_step(
        self, step: tuple[str, str], base: str, head: str, body: str = "Body."
    ) -> TextCommandResult:
        """Execute the real step text of ``step`` in the fixture repository.

        The step writes its file list under /tmp; the text is run with that directory
        replaced by a scratch one so the test never touches the shared /tmp.
        """
        scratch = self.repo / ".scratch"
        scratch.mkdir(exist_ok=True)
        text = step_run(*step).replace(f"{tempfile.gettempdir()}/", f"{scratch}/")
        (self.repo / "scripts" / "ci").mkdir(parents=True, exist_ok=True)
        shutil.copy(CI / "pr-diff-base.sh", self.repo / "scripts" / "ci" / "pr-diff-base.sh")
        clean = {k: v for k, v in CLEAN.items() if k not in ("PR_BODY", "PR_TITLE")}
        clean.update(BASE_SHA=base, HEAD_SHA=head, PR_BODY=body)
        return safe_run(
            [BASH, "-e", "-o", "pipefail", "-c", text],
            allowed_executables=(BASH,),
            cwd=self.repo,
            env=clean,
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=SCRIPT_TIMEOUT_S,
        )

    def test_doc_substance_ignores_a_file_master_changed(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        tip = self.master_moves({MCP_SOURCE: "# landed elsewhere\n"})
        res = self.run_step(DOC_SUBSTANCE, tip, head)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("doc-drift", res.stdout)

    def test_doc_substance_still_fails_the_pull_requests_own_surface_change(self) -> None:
        head = self.pull_request({MCP_SOURCE: "# own change\n"})
        tip = self.master_moves({"README.md": "moved\n"})
        res = self.run_step(DOC_SUBSTANCE, tip, head)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("MCP server", res.stdout)

    def test_doc_substance_without_a_merge_base_fails_closed(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        self.git("checkout", "-q", "--orphan", "elsewhere")
        self.commit("unrelated", {"README.md": "unrelated\n"})
        unrelated = self.rev("HEAD")
        self.git("checkout", "-q", "master")
        res = self.run_step(DOC_SUBSTANCE, unrelated, head)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("doc-substance: no merge base of", res.stderr)

    def test_adr_backfill_ignores_a_policy_file_master_changed(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        tip = self.master_moves({".github/landed.yml": "name: landed\n"})
        res = self.run_step(ADR_BACKFILL, tip, head)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("no policy surface changed", res.stdout)

    def test_adr_backfill_still_sees_the_pull_requests_own_policy_file(self) -> None:
        head = self.pull_request({".github/own.yml": "name: own\n"})
        tip = self.master_moves({"README.md": "moved\n"})
        res = self.run_step(ADR_BACKFILL, tip, head)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(".github/own.yml", res.stdout)

    def test_adr_backfill_without_a_merge_base_fails_closed(self) -> None:
        head = self.pull_request({"scripts/tool.py": "print(1)\n"})
        self.git("checkout", "-q", "--orphan", "elsewhere")
        self.commit("unrelated", {"README.md": "unrelated\n"})
        unrelated = self.rev("HEAD")
        self.git("checkout", "-q", "master")
        res = self.run_step(ADR_BACKFILL, unrelated, head)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("adr-backfill-advisory: no merge base of", res.stderr)

    # --- release-dry-run.yml: the plan step --------------------------------

    def wheels_of_plan_step(self, change: dict[str, str], moved: tuple[str, str] = ("", "")) -> str:
        """Run the real plan step on a light-tier pull request; return its `wheels` output."""
        self.master_moves(
            {
                "bindings/python/a.py": "print(1)\n" * 20,
                "scripts/ci/release-dry-run-plan.sh": PLAN_SCRIPT.read_text(encoding="utf-8"),
            }
        )
        base = self.rev("HEAD")
        self.git("checkout", "-q", "-b", "pr", base)
        if moved[0]:
            (self.repo / moved[1]).parent.mkdir(parents=True, exist_ok=True)
            self.git("mv", *moved)
        self.commit("change", change)
        output = self.repo / ".git" / "output"
        done = safe_run(
            [BASH, "-e", "-o", "pipefail", "-c", step_run(*PLAN_STEP, DRY_RUN)],
            allowed_executables=(BASH,),
            cwd=self.repo,
            env={
                **CLEAN,
                "EVENT_NAME": "pull_request",
                "FULL_TIER": "false",
                "BASE_SHA": base,
                "HEAD_SHA": self.rev("HEAD"),
                "GITHUB_OUTPUT": str(output),
                "GITHUB_STEP_SUMMARY": str(self.repo / ".git" / "summary"),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=SCRIPT_TIMEOUT_S,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        lines = dict(line.split("=", 1) for line in output.read_text("utf-8").splitlines())
        return lines["wheels"]

    def test_the_plan_sees_a_wheel_input_moved_away(self) -> None:
        self.assertEqual(
            self.wheels_of_plan_step({}, moved=("bindings/python/a.py", "tools/a.py")), "true"
        )

    def test_the_plan_sees_a_wheel_input_with_a_non_ascii_name(self) -> None:
        self.assertEqual(self.wheels_of_plan_step({"bindings/python/\u00e4.py": "x = 1\n"}), "true")

    def test_the_plan_of_an_unrelated_change_has_no_wheels(self) -> None:
        self.assertEqual(self.wheels_of_plan_step({"tools/b.py": "x = 1\n"}), "false")


class NoTipDiffInWorkflows(unittest.TestCase):
    """No workflow step diffs ``${BASE_SHA}..${HEAD_SHA}``: that range starts at the base tip."""

    def test_no_workflow_step_diffs_from_the_base_tip(self) -> None:
        self.assertEqual(tip_diff_steps(WORKFLOWS), MERGE_COMMIT_DIFFS)

    def test_a_planted_base_tip_diff_is_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            planted = Path(tmp) / "planted.yml"
            for form in (
                'git diff --name-only "${BASE_SHA}".."${HEAD_SHA}"',
                'git diff --name-only "$BASE_SHA".."$HEAD_SHA"',
                "git diff --name-only ${BASE_SHA}..${HEAD_SHA}",
                'git diff -z -M "${BASE_SHA}" "${HEAD_SHA}" -- docs/',
                'git -c core.quotePath=false diff --name-only "$BASE_SHA" "$HEAD_SHA"',
                'git diff --name-only \\\n            "$BASE_SHA" \\\n            HEAD',
            ):
                planted.write_text(
                    "jobs:\n  j:\n    steps:\n      - name: s\n"
                    f"        run: |\n          {form} > files.txt\n",
                    encoding="utf-8",
                )
                with self.subTest(form=form):
                    self.assertEqual(tip_diff_steps(Path(tmp)), ["planted.yml: j: s"])

    def test_the_merge_base_forms_are_not_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = Path(tmp) / "ok.yml"
            for form in (
                'git diff --name-only "${BASE_SHA}...${HEAD_SHA}"',
                'git diff --name-only "${diff_base}..${HEAD_SHA}"',
                'git diff --name-only "${diff_base}" "${HEAD_SHA}"',
                'diff_base="$(pr_diff_base "${BASE_SHA}" "${HEAD_SHA}" x)"',
                'git merge-base "${BASE_SHA}" "${HEAD_SHA}"',
            ):
                ok.write_text(
                    f"jobs:\n  j:\n    steps:\n      - name: s\n        run: |\n          {form}\n",
                    encoding="utf-8",
                )
                with self.subTest(form=form):
                    self.assertEqual(tip_diff_steps(Path(tmp)), [])


if __name__ == "__main__":
    unittest.main()
