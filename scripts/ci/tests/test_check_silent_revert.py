#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Fixture coverage for the silent-revert gate (ADR-1284).

Every case builds a disposable repository, reproduces one merge shape, and
asserts what ``scripts/ci/check-silent-revert.py`` reports for it.  The suite is
positive / negative / boundary per HISS-15: a reproduced silent revert must be
caught, ordinary work must stay clean, and everything that makes the analysis
unsound must exit non-zero rather than print "clean".

``test_real_history_replay`` re-runs the gate against the pair that motivated
it — ``31a51afb2`` (#101, ADR-0759) and ``92ea978a4`` (#102), where an unrelated
CUDA change reset three HIP files to their pre-#101 blobs.  It skips when those
commits are not in the clone (a shallow checkout), because a skip is honest and
a silent pass is not.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "scripts" / "ci" / "check-silent-revert.py"
GIT = shutil.which("git") or "/usr/bin/git"
GIT_TIMEOUT_S = 60
SCRIPT_TIMEOUT_S = 60

# The historical pair the gate was built from; see
# .workingdir/evidence/silent-reverts-2026-09-18.md and ADR-1284.
ADR_0759_LANDED = "31a51afb2"
ADR_0759_REVERTED = "92ea978a4"


# The pull-request scope check-silent-revert.py reads from the environment. A caller that
# exports its own (a pre-push run of a pull request that declares a revert) must not
# declare or re-target the fixtures.
PR_SCOPE = frozenset({"PR_TITLE", "PR_BODY", "BASE_SHA", "HEAD_SHA"})


def git_env() -> dict[str, str]:
    """A git environment that reaches neither the developer's configuration nor their PR."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for key in PR_SCOPE:
        clean.pop(key, None)
    clean.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Fixture",
        GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Fixture",
        GIT_COMMITTER_EMAIL="fixture@example.invalid",
        LC_ALL="C",
    )
    return clean


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run fixture Git operations for scripts/ci/check-silent-revert.py.

    Executes Git commands in disposable fixture repositories.
    """
    return subprocess.run(  # noqa: S603 -- fixed argv, no shell, disposable fixture repo
        [GIT, "-C", str(repo), *args],
        env=git_env(),
        text=True,
        capture_output=True,
        check=check,
        timeout=GIT_TIMEOUT_S,
    )


def run_gate(repo: Path, base: str, head: str, **env: str) -> TextCommandResult:
    """Run scripts/ci/check-silent-revert.py between base and head revisions.

    ADR-1284: runs the gate against commits between base and head.
    """
    return run_command(
        [sys.executable, str(GATE), "--repo", str(repo), "--base", base, "--head", head],
        allowed_executables=(sys.executable,),
        env={**git_env(), **env},
        text=True,
        capture_output=True,
        check=False,
        timeout_seconds=SCRIPT_TIMEOUT_S,
    )


FIXED = """int scale_of(int value)
{
    /* ADR-9999: the accumulator overflows int32 on bright 16-bit input. */
    int64_t accumulator = 0;
    accumulator += (int64_t)value * 4;
    return (int)(accumulator >> 2);
}
"""

STALE = """int scale_of(int value)
{
    int accumulator = 0;
    accumulator += value * 4;
    return accumulator >> 2;
}
"""


class SilentRevertGateTest(unittest.TestCase):
    """Each test owns one disposable repository."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "master")

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def seed(self) -> str:
        """Common history: a file in its stale form, plus an unrelated file."""
        self.write("core/src/scale.c", STALE)
        self.write("README.md", "# fixture\n")
        return self.commit("feat(core): add the scaler")

    # ---------- positive: the defect the gate exists for ----------

    def test_reproduced_silent_revert_is_caught(self) -> None:
        """A branch that carries the pre-fix copy of a file must fail the gate."""
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        # The branch is rebased onto the fix — merge-base == base, so its own
        # diff and the merge result are the same thing.  Only history can show
        # that the file it ships is the pre-fix copy.  This is the shape
        # 92ea978a4 had.
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/scale.c", STALE)
        self.write("core/src/unrelated.c", "void unrelated(void) { }\n")
        head = self.commit("perf(core): unrelated tweak")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("core/src/scale.c", result.stdout)
        self.assertIn("rewind", result.stdout)
        self.assertIn("reverse-hunk", result.stdout)
        self.assertIn(base[:9], result.stdout, "the report must name the commit being undone")

    @unittest.skipIf(os.name == "nt", "Windows file names are UTF-16, not arbitrary bytes")
    def test_non_utf8_filename_is_reported(self) -> None:
        """A path decoded from Git octal quoting must survive rewind history lookups."""
        bad = os.fsdecode(b"core/src/bad\xff.c")
        self.write(bad, STALE)
        self.commit("feat(core): add the scaler")
        self.write(bad, FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write(bad, STALE)
        self.write("core/src/unrelated.c", "void unrelated(void) { }\n")
        head = self.commit("perf(core): unrelated tweak")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("rewind", result.stdout)

    def test_merge_resolution_dropping_target_lines_is_caught(self) -> None:
        """A merge commit inside the branch that resolves against the target fails."""
        self.seed()
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("core/src/scale.c", STALE + "void branch_only(void) { }\n")
        self.commit("feat(core): branch-only helper")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        # Merge master into the branch and resolve by keeping the branch side:
        # the resolution lives in the merge commit, not in any commit of the
        # branch's own work, so it is not intent.
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("core/src/scale.c", STALE + "void branch_only(void) { }\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn("int64_t accumulator", result.stdout)

    # ---------- negative: ordinary work must not be flagged ----------

    def test_ordinary_branch_is_clean(self) -> None:
        """Adding new work on top of the target reports nothing."""
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/extra.c", "int extra(void) { return 7; }\n")
        head = self.commit("feat(core): add an extra helper")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_rename_and_edit_is_clean(self) -> None:
        """A rename-and-edit diff must not fail on differing old and new paths."""
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        renamed = FIXED.replace(
            "return (int)(accumulator >> 2);", "return (int)(accumulator >> 2) + 1;"
        )
        self.write("core/src/scale_renamed.c", renamed)
        head = self.commit("refactor(core): rename the scaler and tweak rounding")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_non_utf8_text_file_change_does_not_crash(self) -> None:
        """A text-classified file holding non-UTF-8 bytes (a flat raw frame) is diffed."""
        self.seed()
        frame = self.repo / "test/fixtures/grey.raw"
        frame.parent.mkdir(parents=True, exist_ok=True)
        frame.write_bytes(b"\x80" * 64 + b"\n")
        base = self.commit("test: add a flat grey frame")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        frame.write_bytes(b"\x79" * 64 + b"\n")
        head = self.commit("test: regenerate the grey frame")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_carriage_return_inside_a_line_does_not_split_it(self) -> None:
        """Text after a lone CR belongs to its line and is never read as a diff header."""
        lines = [f"int keep_line_{index}(void);\n" for index in range(40)]
        target = self.repo / "scaler.c"
        target.write_bytes("".join(lines).encode())
        self.commit("feat(core): add the declarations")
        git(self.repo, "branch", "feature")
        self.write("notes.txt", "a note on the target\n")
        base = self.commit("docs: add a note")
        git(self.repo, "checkout", "-q", "feature")
        lines[2] = "int first_change(void);\rdiff --git in a comment\n"
        lines[30] = "int second_change(void);\n"
        target.write_bytes("".join(lines).encode())
        head = self.commit("refactor(core): change two declarations")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("removes no target work.", result.stdout)

    def test_stale_branch_that_does_not_touch_the_file_is_clean(self) -> None:
        """Being behind the target is not by itself a revert."""
        start = self.seed()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/extra.c", "int extra(void) { return 7; }\n")
        head = self.commit("feat(core): add an extra helper")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dropping_conflict_markers_is_clean(self) -> None:
        """Deleting markers the target committed must not read as a revert.

        Master really has carried them: ``0c494cca0`` left three in
        ``core/src/feature/cuda/integer_vif_cuda.c`` and the PR that removed
        them reset the file to its pre-marker blob.
        """
        self.seed()
        self.write(
            "core/src/scale.c", STALE.replace("{\n", "{\n<<<<<<< HEAD\n=======\n>>>>>>> x\n")
        )
        base = self.commit("chore(core): merge-train artefact")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/scale.c", STALE)
        head = self.commit("fix(core): drop stray conflict markers")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_generated_paths_are_exempt(self) -> None:
        """A rewound rendered file is a regeneration artefact, not a lost commit."""
        self.write("CHANGELOG.md", "# changelog\n\nold body\n")
        self.commit("chore: seed the changelog")
        self.write("CHANGELOG.md", "# changelog\n\nrendered body\nwith more text here\n")
        base = self.commit("chore(release): render the changelog")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("CHANGELOG.md", "# changelog\n\nold body\n")
        head = self.commit("chore(release): re-render the changelog")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_branch_deletion_is_not_a_reverse_hunk(self) -> None:
        """A file the branch deletes on purpose is not a partial rewind of it.

        The shape that used to fire is a target commit that only *added* the
        file: every line it wrote is live, the merge removes all of them, and
        it puts nothing in their place — which is precisely what ``_undone``
        asks of a pure-addition commit.  Every deliberate file removal in a
        branch therefore read as a reverse-hunk against whoever wrote it.
        """
        self.write("README.md", "# fixture\n")
        self.commit("chore: seed the fixture")

        self.write("testdata/retired_helper.py", FIXED)
        base = self.commit("test: add the retired helper (ADR-9997)")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "rm", "-q", "testdata/retired_helper.py")
        head = self.commit("chore(testdata): remove what ADR-9998 retired")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("reverse-hunk", result.stdout)

    def test_deletion_the_branch_never_asked_for_is_still_caught(self) -> None:
        """Skipping deleted paths in reverse-hunk must not blind `dropped`."""
        self.seed()
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("core/src/extra.c", "int extra(void) { return 7; }\n")
        self.commit("feat(core): add an extra helper")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        # The merge resolves by deleting a file only master wrote; no commit of
        # the branch's own work removed it.
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        (self.repo / "core" / "src" / "scale.c").unlink()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn("int64_t accumulator", result.stdout)

    def test_text_first_written_in_a_merge_is_not_a_resurrection(self) -> None:
        """New text a conflict resolution authors never stood on the target."""
        base = self.seed()
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/extra.c", "int extra(void) { return 7; }\n")
        self.commit("feat(core): add an extra helper")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/extra.c", "int extra(void) { return 8; }\n")
        base = self.commit("feat(core): add a different extra helper")

        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        # The resolution is neither side: it is text this merge invents, which
        # is why no non-merge commit of the branch carries it.
        self.write(
            "core/src/extra.c",
            "int extra(void) { return 7; }\nint reconciled_helper(void) { return 15; }\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertNotIn("resurrected", result.stdout)

    def test_text_the_target_deleted_coming_back_is_caught(self) -> None:
        """The other half of the definition still has to fire."""
        self.write("core/src/scale.c", FIXED)
        self.write("README.md", "# fixture\n")
        start = self.commit("feat(core): add the scaler")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("README.md", "# fixture\n\nbranch note about the fixture\n")
        self.commit("docs: note the fixture")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", STALE)
        base = self.commit("revert(core): drop the int64 accumulator for now")

        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        # The resolution brings back exactly what the target deleted.
        self.write("core/src/scale.c", FIXED)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("resurrected", result.stdout)
        self.assertIn("int64_t accumulator", result.stdout)

    # ---------- boundary: declaration and fail-closed ----------

    def test_declaration_turns_findings_into_notices(self) -> None:
        """`reverts: #N` in the body passes the same tree the gate just failed."""
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/scale.c", STALE)
        head = self.commit("perf(core): unrelated tweak")

        self.assertEqual(run_gate(self.repo, base, head).returncode, 1)

        declared = run_gate(self.repo, base, head, PR_BODY="reverts: #4242 — the fix regressed")
        self.assertEqual(declared.returncode, 0, declared.stdout + declared.stderr)
        self.assertIn("::notice", declared.stdout)
        self.assertNotIn("::error", declared.stdout)

    def test_template_placeholder_is_not_a_declaration(self) -> None:
        """An unedited `intentional revert: REASON` placeholder must not exempt."""
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/scale.c", STALE)
        head = self.commit("perf(core): unrelated tweak")

        result = run_gate(self.repo, base, head, PR_BODY="intentional revert: REASON")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_caller_pull_request_environment_does_not_reach_the_gate(self) -> None:
        """A declaring PR body exported by the caller does not declare the fixture's revert."""
        read = set(re.findall(r'os\.environ\.get\("([A-Z_]+)"', GATE.read_text(encoding="utf-8")))
        self.assertEqual(read, set(PR_SCOPE))
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/scale.c", STALE)
        head = self.commit("perf(core): unrelated tweak")
        leaked = {
            "PR_TITLE": "fix(ci): the caller's own pull request",
            "PR_BODY": "intentional revert: the caller's own pull request drops a fix",
            "BASE_SHA": head,
            "HEAD_SHA": head,
        }
        with mock.patch.dict(os.environ, leaked):
            self.assertEqual(set(), set(leaked) & set(git_env()))
            result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("::notice", result.stdout)

    # ---------- boundary: the in-tree declared-reversal allowlist ----------

    def partial_rewind(self) -> tuple[str, str]:
        """A branch that undoes one commit's hunks but ships no historical blob."""
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/scale.c", STALE + "void added_by_the_branch(void) { }\n")
        head = self.commit("refactor(core): take the scaler back to int arithmetic")
        return base, head

    def allowlist(self, text: str) -> None:
        target = self.repo / "scripts" / "ci" / "silent-revert-allowlist.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def entry(self, **overrides: object) -> str:
        entry = {
            "adr": "ADR-9998",
            "kind": "reverse-hunk",
            "undoes": overrides.pop("undoes", ""),
            "evidence": "(?:accumulator|ADR-9999)",
            "reason": "ADR-9998 supersedes the int64 accumulator.",
            "paths": ["core/src/scale.c"],
        }
        entry.update(overrides)
        return json.dumps({"reversals": [entry]})

    def test_allowlist_entry_declares_its_own_finding(self) -> None:
        base, head = self.partial_rewind()
        self.assertEqual(run_gate(self.repo, base, head).returncode, 1)

        self.allowlist(self.entry(undoes=base))
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ADR-9998", result.stdout)
        self.assertIn("::notice", result.stdout)
        self.assertNotIn("::error", result.stdout)

    def test_allowlist_entry_for_another_commit_does_not_declare(self) -> None:
        """`undoes` is what keeps an entry from becoming a path exclusion."""
        base, head = self.partial_rewind()
        self.allowlist(self.entry(undoes="0" * 40))
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("ADR-9998", result.stdout)

    def test_allowlist_entry_covering_only_some_evidence_does_not_declare(self) -> None:
        """One undeclared line in a finding leaves the whole finding blocking."""
        base, head = self.partial_rewind()
        self.allowlist(self.entry(undoes=base, evidence="ADR-9999"))
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("ADR-9998", result.stdout)

    def test_allowlist_entry_for_another_path_does_not_declare(self) -> None:
        base, head = self.partial_rewind()
        self.allowlist(self.entry(undoes=base, paths=["core/src/other.c"]))
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("ADR-9998", result.stdout)

    def test_reverse_hunk_entry_without_a_commit_is_rejected(self) -> None:
        base, head = self.partial_rewind()
        self.allowlist(self.entry())
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no `undoes` commit", result.stdout)

    def test_unreadable_allowlist_fails_closed(self) -> None:
        base, head = self.partial_rewind()
        self.allowlist("{ this is not json")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("clean", result.stdout)

    def test_unresolvable_ref_fails_closed(self) -> None:
        self.seed()
        result = run_gate(self.repo, "0000000000000000000000000000000000000000", "master")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("::error", result.stdout)
        self.assertNotIn("clean", result.stdout)

    def test_unrelated_histories_fail_closed(self) -> None:
        """No merge base means the merge result cannot be established."""
        base = self.seed()
        git(self.repo, "checkout", "-q", "--orphan", "other")
        git(self.repo, "rm", "-rqf", ".")
        self.write("other.txt", "unrelated root\n")
        head = self.commit("chore: unrelated root")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no merge base", result.stdout)

    def test_conflicting_merge_fails_closed(self) -> None:
        """An unmergeable pair is reported, never silently passed."""
        start = self.seed()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/scale.c", STALE.replace("value * 4", "value * 5"))
        head = self.commit("perf(core): branch edit")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", STALE.replace("value * 4", "value * 6"))
        base = self.commit("perf(core): master edit")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("does not resolve cleanly", result.stdout)

    # ---------- special file names in diff headers (#4030) ----------

    def reset_repo(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="repo-", dir=self.tmp.name))
        git(self.repo, "init", "-q", "-b", "master")

    def dropped_fixture(self, filename: str) -> TextCommandResult:
        self.reset_repo()
        self.write(filename, STALE)
        self.write("README.md", "# fixture\n")
        self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write(filename, STALE + "void branch_only(void) { }\n")
        self.commit("feat(core): branch-only helper")
        git(self.repo, "checkout", "-q", "master")
        self.write(filename, FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write(filename, STALE + "void branch_only(void) { }\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        return run_gate(self.repo, base, head)

    def resurrected_fixture(self, filename: str) -> TextCommandResult:
        self.reset_repo()
        self.write(filename, FIXED)
        self.write("README.md", "# fixture\n")
        self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("README.md", "# fixture\n\nbranch note about the fixture\n")
        self.commit("docs: note the fixture")
        git(self.repo, "checkout", "-q", "master")
        self.write(filename, STALE)
        base = self.commit("revert(core): drop the int64 accumulator for now")
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write(filename, FIXED)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        return run_gate(self.repo, base, head)

    def reverse_hunk_fixture(self, filename: str) -> TextCommandResult:
        self.reset_repo()
        self.write(filename, STALE)
        self.write("README.md", "# fixture\n")
        self.commit("feat(core): add the scaler")
        self.write(filename, FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write(filename, STALE)
        self.write("unrelated.txt", "void unrelated(void) { }\n")
        head = self.commit("perf(core): unrelated tweak")
        return run_gate(self.repo, base, head)

    def deleted_file_fixture(self, filename: str) -> TextCommandResult:
        self.reset_repo()
        self.write(filename, STALE)
        self.write("README.md", "# fixture\n")
        self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("unrelated.txt", "void unrelated(void) { }\n")
        self.commit("feat(core): add an unrelated helper")
        git(self.repo, "checkout", "-q", "master")
        self.write(filename, FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        (self.repo / filename).unlink()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        return run_gate(self.repo, base, head)

    def assert_all_shapes_report(self, filename: str) -> None:
        cases = (
            ("dropped", "dropped", self.dropped_fixture),
            ("resurrected", "resurrected", self.resurrected_fixture),
            ("reverse-hunk", "reverse-hunk", self.reverse_hunk_fixture),
            ("deleted file", "dropped", self.deleted_file_fixture),
        )
        for label, kind, fixture in cases:
            with self.subTest(shape=label):
                result = fixture(filename)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"Silent revert ({kind})::{filename}:", result.stdout)

    def test_plain_filename_is_reported_by_all_shapes(self) -> None:
        self.assert_all_shapes_report("plain.c")

    def test_space_in_filename_is_reported_by_all_shapes(self) -> None:
        self.assert_all_shapes_report("a file.c")

    def test_non_ascii_filename_is_reported_by_all_shapes(self) -> None:
        self.assert_all_shapes_report("caf\u00e9.c")

    @unittest.skipIf(os.name == "nt", "Windows forbids double quotes in file names")
    def test_quote_in_filename_is_reported_by_all_shapes(self) -> None:
        self.assert_all_shapes_report('qu"ote.c')

    @unittest.skipIf(os.name == "nt", "Windows forbids newlines in file names")
    def test_newline_filename_rewind_is_reported(self) -> None:
        filename = "line\nbreak.c"
        result = self.reverse_hunk_fixture(filename)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Silent revert (rewind)::line\\nbreak.c:", result.stdout)
        self.assertIn("Silent revert (reverse-hunk)::line\\nbreak.c:", result.stdout)

    def rename_fixture(self, steps: str, names: tuple[str, str] = ("old.c", "new.c")) -> None:
        """Play *steps* on two branches: upper case on the target, lower case on the branch.

        ``R``/``r`` renames the file, ``E`` edits it, ``b`` renames and edits it in
        one commit, ``N`` changes another file and ``m`` merges the target.  ``l``
        amends that merge so that the target's edit is lost, ``d`` so that the file is.
        """
        old, new = names
        self.reset_repo()
        self.write(old, "".join(f"int keep_line_{index}(void);\n" for index in range(40)))
        self.write("notes.txt", "first note on the target\n")
        self.commit("feat(core): add the declarations")
        git(self.repo, "branch", "feature")
        for step in steps:
            git(self.repo, "checkout", "-q", "master" if step.isupper() else "feature")
            self.play_rename_step(step, old, new)

    def play_rename_step(self, step: str, old: str, new: str) -> None:
        if step == "m":
            git(self.repo, "merge", "-q", "--no-ff", "-m", "merge master", "master")
            return
        if step in "Rrb":
            git(self.repo, "mv", old, new)
        path = new if (self.repo / new).exists() else old
        text = (self.repo / path).read_text(encoding="utf-8")
        if step == "E":
            self.write(path, text.replace("keep_line_20(void)", "fixed_line_20(int64_t v)"))
        elif step == "b":
            self.write(path, text.replace("keep_line_5(void)", "branch_line_5(int v)"))
        elif step == "N":
            self.write("notes.txt", "first note on the target\nsecond note on the target\n")
        elif step == "l":
            self.write(path, text.replace("fixed_line_20(int64_t v)", "keep_line_20(void)"))
        elif step == "d":
            git(self.repo, "rm", "-q", path)
        if step in "ld":
            git(self.repo, "commit", "-q", "--amend", "-a", "-m", "merge master")
        else:
            self.commit(f"refactor(core): step {step}")

    def test_sound_rename_is_clean(self) -> None:
        """A rename on either side loses nothing, also with an edit around it."""
        for steps in ("rE", "Er", "rEm", "Emr", "bE", "rR", "bR", "bRm"):
            with self.subTest(steps=steps):
                self.rename_fixture(steps)
                result = run_gate(self.repo, "master", "feature")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("removes no target work.", result.stdout)

    @unittest.skipIf(os.name == "nt", "Windows forbids quotes in file names")
    def test_rename_between_quoted_names_is_followed(self) -> None:
        names = ('caf\u00e9 "a".c', 'caf\u00e9 "b".c')
        for steps, code in (("bR", 0), ("bE", 0), ("EmrNml", 1)):
            with self.subTest(steps=steps):
                self.rename_fixture(steps, names)
                result = run_gate(self.repo, "master", "feature")
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)

    def test_loss_in_a_renamed_file_is_caught(self) -> None:
        """The branch's own rename is no intent to remove the lines of the file."""
        for steps, path in (("rEml", "new.c"), ("EmrNml", "new.c"), ("rNmd", "old.c")):
            with self.subTest(steps=steps):
                self.rename_fixture(steps)
                result = run_gate(self.repo, "master", "feature")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"Silent revert (dropped)::{path}: ", result.stdout)

    def test_diff_prefix_settings_do_not_change_the_verdict(self) -> None:
        self.assertEqual(self.reverse_hunk_fixture("plain.c").returncode, 1)
        base = git(self.repo, "rev-parse", "master").stdout.strip()
        head = git(self.repo, "rev-parse", "feature").stdout.strip()
        for key in ("diff.noprefix", "diff.mnemonicPrefix"):
            git(self.repo, "config", key, "true")
            with self.subTest(setting=key):
                result = run_gate(self.repo, base, head)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            git(self.repo, "config", "--unset", key)


class DiffHeaderParsingTest(unittest.TestCase):
    """Direct parsing and fail-closed checks for diff headers (#4030)."""

    gate: ClassVar[Any]

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("check_silent_revert_gate", GATE)
        assert spec is not None and spec.loader is not None
        cls.gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gate)

    def test_parse_diff_decodes_quoted_and_spaced_paths(self) -> None:
        diff = (
            "diff --git a/a file.txt b/a file.txt\n"
            "--- a/a file.txt\t\n"
            "+++ b/a file.txt\t\n"
            "@@ -1 +1 @@\n"
            "-old line long enough\n"
            "+new line long enough\n"
            'diff --git "a/caf\\303\\251.txt" "b/caf\\303\\251.txt"\n'
            '--- "a/caf\\303\\251.txt"\n'
            '+++ "b/caf\\303\\251.txt"\n'
            "@@ -1 +1 @@\n"
            "-old line long enough\n"
            "+new line long enough\n"
            'diff --git "a/qu\\"ote.txt" "b/qu\\"ote.txt"\n'
            '--- "a/qu\\"ote.txt"\n'
            '+++ "b/qu\\"ote.txt"\n'
            "@@ -1 +1 @@\n"
            "-old line long enough\n"
            "+new line long enough\n"
            'diff --git "a/del\\303\\251.txt" "b/del\\303\\251.txt"\n'
            "deleted file mode 100644\n"
            '--- "a/del\\303\\251.txt"\n'
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-gone line long enough\n"
            'diff --git "a/bad\\377.txt" "b/bad\\377.txt"\n'
            '--- "a/bad\\377.txt"\n'
            '+++ "b/bad\\377.txt"\n'
            "@@ -1 +1 @@\n"
            "-old line long enough\n"
            "+new line long enough\n"
        )
        added, removed = self.gate.parse_diff(diff)
        self.assertEqual(set(added), {"a file.txt", "caf\u00e9.txt", 'qu"ote.txt', "bad\udcff.txt"})
        self.assertEqual(
            set(removed),
            {"a file.txt", "caf\u00e9.txt", 'qu"ote.txt', "del\u00e9.txt", "bad\udcff.txt"},
        )
        self.assertEqual(added["a file.txt"]["new line long enough"], 1)
        self.assertEqual(removed["del\u00e9.txt"]["gone line long enough"], 1)
        self.assertEqual(added["bad\udcff.txt"]["new line long enough"], 1)

    def test_parse_diff_keys_a_renamed_file_by_its_new_name(self) -> None:
        body = "--- a/old.c\n+++ b/new.c\n@@ -1 +1 @@\n-int before;\n+int after;\n"
        renamed = "diff --git a/old.c b/new.c\nrename from old.c\nrename to new.c\n" + body
        added, removed = self.gate.parse_diff(renamed)
        self.assertEqual((list(added), list(removed)), (["new.c"], ["new.c"]))
        with self.assertRaises(self.gate.DiffHeaderError):
            self.gate.parse_diff("diff --git a/old.c b/new.c\n" + body)
        with self.assertRaises(self.gate.DiffHeaderError):
            self.gate.parse_diff(renamed + "diff --git a/old.c b/new.c\n" + body)

    def test_parse_diff_rejects_unreadable_headers(self) -> None:
        cases = (
            (
                "diff --git a/foo b/foo\n--- a/foo\n+++ b/other\n@@ -1 +1 @@\n-x\n+y\n",
                "mismatched diff header paths",
            ),
            (
                'diff --git "a/foo" "b/foo"\n--- "a/foo\n+++ "b/foo"\n@@ -1 +1 @@\n',
                "unterminated quoted diff path",
            ),
            (
                'diff --git a/foo b/foo\n--- a/foo\n+++ "b/foo" trailing\n@@ -1 +1 @@\n',
                "unexpected text after quoted diff path",
            ),
            ("@@ -1 +1 @@\n-x\n+y\n", "no readable file header"),
            ("diff --git a/foo b/foo\n--- a/foo\n+++ b/\n@@ -1 +1 @@\n", "unreadable diff header"),
        )
        for diff, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(self.gate.DiffHeaderError, message):
                    self.gate.parse_diff(diff)

    def test_parse_diff_counts_removed_marker_looking_lines_as_content(self) -> None:
        diff = (
            "diff --git a/foo.c b/foo.c\n"
            "--- a/foo.c\n"
            "+++ b/foo.c\n"
            "@@ -1 +1 @@\n"
            "--- removed line long enough\n"
            "+++ added line long enough\n"
        )
        added, removed = self.gate.parse_diff(diff)
        self.assertEqual(added["foo.c"]["++ added line long enough"], 1)
        self.assertEqual(removed["foo.c"]["-- removed line long enough"], 1)

    def test_printable_escapes_line_breaks_in_annotations(self) -> None:
        self.assertEqual(self.gate.printable("a\r\nb\rc\nd\udcff"), "a\\r\\nb\\rc\\nd\\xff")

    def test_history_blobs_queries_newline_paths_with_nul_framing(self) -> None:
        rev = "a" * 40
        blob = "b" * 40
        repo = mock.Mock(root=Path())
        repo.out.return_value = rev + "\n"
        proc = subprocess.CompletedProcess(
            args=["git", "cat-file"], returncode=0, stdout=blob.encode() + b"\0", stderr=b""
        )
        with mock.patch.object(self.gate.subprocess, "run", return_value=proc) as run:
            seen = self.gate.history_blobs(repo, "master", "line\nbreak.c", 40)
        self.assertEqual(seen, {blob: rev})
        command = run.call_args.args[0]
        self.assertIn("-Z", command)
        self.assertEqual(run.call_args.kwargs["input"], rev.encode() + b":line\nbreak.c\0")
        self.assertFalse(run.call_args.kwargs["text"])
        self.assertIn("--literal-pathspecs", repo.out.call_args.args)

    def history_response(self, stdout: bytes, returncode: int = 0) -> dict[str, str]:
        """Feed ``history_blobs`` one raw cat-file response for a two-commit history."""
        repo = mock.Mock(root=Path())
        repo.out.return_value = "a" * 40 + "\n" + "c" * 40 + "\n"
        proc = subprocess.CompletedProcess(["git"], returncode, stdout, b"fatal: broken pack")
        with mock.patch.object(self.gate.subprocess, "run", return_value=proc):
            seen: dict[str, str] = self.gate.history_blobs(repo, "master", "x.c", 40)
        return seen

    def test_history_blobs_reads_missing_and_submodule_rows(self) -> None:
        missing = b"a" * 40 + b":x.c missing\0"
        blob = b"b" * 40
        for row in (blob, blob + b" submodule"):
            with self.subTest(row=row):
                seen = self.history_response(missing + row + b"\0")
                self.assertEqual(seen, {"b" * 40: "c" * 40})

    def test_history_blobs_rejects_a_response_it_cannot_trust(self) -> None:
        row = b"b" * 40
        cases = (
            (row + b"\0" + row + b"\0", 128, r"failed \(128\): fatal: broken pack"),
            (row + b"\0" + row, 0, "unterminated history response"),
            (b"", 0, "returned 0 rows for 2 history queries"),
            (row + b"\0", 0, "returned 1 rows for 2 history queries"),
            (row + b"\0" + row + b"\0" + row + b"\0", 0, "returned 3 rows for 2"),
            (row + b"\0" + b"a1b2 ambiguous\0", 0, "unexpected response"),
            (row + b"\0" + b"c" * 40 + b":other.c missing\0", 0, "unexpected response"),
        )
        for stdout, code, message in cases:
            with self.subTest(message=message, rows=stdout.count(b"\0")):
                with self.assertRaisesRegex(self.gate.GitError, message):
                    self.history_response(stdout, code)

    def version_repo(self, stdout: str, returncode: int = 0) -> mock.Mock:
        repo = mock.Mock()
        repo.run.return_value = subprocess.CompletedProcess(["git"], returncode, stdout, "no git")
        return repo

    def test_git_version_floor(self) -> None:
        for text in ("git version 2.42.0\n", "git version 2.43.1.windows.1\n", "git version 3.0\n"):
            with self.subTest(accepted=text):
                self.gate.require_git_version(self.version_repo(text))
        cases = (
            ("git version 2.41.9\n", 0, r"git >= 2\.42 is required \(found 2\.41\)"),
            ("git version 1.99\n", 0, r"found 1\.99"),
            ("something else\n", 0, "cannot parse git version"),
            ("", 127, "cannot determine git version: no git"),
        )
        for text, code, message in cases:
            with self.subTest(refused=text):
                with self.assertRaisesRegex(self.gate.GitError, message):
                    self.gate.require_git_version(self.version_repo(text, code))

    def test_old_git_stops_the_gate(self) -> None:
        old = self.gate.GitError("git >= 2.42 is required (found 2.41)\nsecond line")
        with tempfile.TemporaryDirectory() as tmp:
            git(Path(tmp), "init", "-q", "-b", "master")
            git(Path(tmp), "commit", "-q", "--allow-empty", "-m", "chore: start")
            output = io.StringIO()
            with (
                mock.patch.object(self.gate, "require_git_version", side_effect=old),
                contextlib.redirect_stdout(output),
            ):
                code = self.gate.main(["--repo", tmp, "--base", "HEAD", "--head", "HEAD"])
        self.assertEqual(code, 2)
        self.assertIn("(found 2.41)%0Asecond line\n", output.getvalue())

    def test_history_queries_use_literal_pathspecs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git(repo, "init", "-q", "-b", "master")
            (repo / "x[1].c").write_text(STALE, encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "feat(core): add root file")
            (repo / "x1.c").write_text("int sibling_only(void) { return 1; }\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "feat(core): add sibling file")
            sibling = git(repo, "rev-parse", "HEAD").stdout.strip()
            self.assertTrue(sibling)
            gate_repo = self.gate.Repo(repo)
            blobs = self.gate.history_blobs(gate_repo, "HEAD", "x[1].c", 40)
            self.assertNotIn(sibling, blobs.values())
            diffs = self.gate.commit_diffs(gate_repo, "HEAD", "x[1].c", 40)
            added = {line for _sha, lines, _removed in diffs for line in lines}
            self.assertNotIn("int sibling_only(void) { return 1; }", added)

    def test_unreadable_diff_header_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(self.gate, "load_allowlist", return_value=[]),
                mock.patch.object(
                    self.gate, "resolve_endpoints", return_value=("a" * 40, "b" * 40)
                ),
                mock.patch.object(
                    self.gate,
                    "analyse",
                    side_effect=self.gate.DiffHeaderError("unreadable diff header: '+++ b/'"),
                ),
            ):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = self.gate.main(["--repo", tmp])
        self.assertEqual(code, 2)
        self.assertIn("::error", output.getvalue())
        self.assertNotIn("clean", output.getvalue())


class RealHistoryReplayTest(unittest.TestCase):
    """Replay the silent revert that motivated the gate, from this repo's history."""

    def test_real_history_replay(self) -> None:
        """Prove silent revert detection by replaying commits 31a51afb2 and 92ea978a4.

        ADR-1284: replays historical commits to verify scripts/ci/check-silent-revert.py.
        """
        probe = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            [GIT, "-C", str(ROOT), "cat-file", "-e", f"{ADR_0759_REVERTED}^{{commit}}"],
            env=git_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
        if probe.returncode != 0:
            self.skipTest(f"{ADR_0759_REVERTED} not in this clone (shallow checkout)")

        result = run_gate(ROOT, ADR_0759_LANDED, ADR_0759_REVERTED)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for path in (
            "core/src/feature/hip/integer_adm_hip.c",
            "core/src/feature/hip/integer_adm/adm_cm.hip",
            "core/src/feature/hip/integer_adm/adm_csf.hip",
        ):
            self.assertIn(path, result.stdout)
        self.assertIn("the merge undoes 31a51afb2", result.stdout)
        self.assertIn("AdmBufferHip", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
