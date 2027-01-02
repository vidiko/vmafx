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

RENAME_BASE = """int scale_of(int value)
{
    int accumulator = 0;
    const int multiplier = 4;
    int doubled = value * 2;
    int offset = 16;
    accumulator += value * multiplier;
    accumulator += offset;
    int result = accumulator >> 2;
    return result;
}
"""

RENAME_BRANCH_EDIT = RENAME_BASE.replace("    int accumulator = 0;", "    int64_t accumulator = 0;")
RENAME_TARGET_EDIT = RENAME_BASE.replace("    int offset = 16;", "    int offset = 32;")
RENAME_TARGET_LINE = RENAME_BASE.replace(
    "    int offset = 16;", "    int offset = 16;\n    const int target_owned_offset = 99;"
)

SWAP_OTHER = """int other_of(int value)
{
    int other = 1;
    int offset = 3;
    int result = other * value;
    result += offset;
    return result;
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

    def commit_index(self, message: str) -> str:
        """Commit the index as staged, for gitlink entries with no worktree."""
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

    def test_git_diff_noprefix_config_is_ignored(self) -> None:
        """A user diff.noprefix setting must not break strict header parsing."""
        self.seed()
        self.write("core/src/scale.c", FIXED)
        base = self.commit("fix(core): accumulate the scaler in int64 (ADR-9999)")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("core/src/extra.c", "int extra(void) { return 7; }\n")
        head = self.commit("feat(core): add an extra helper")
        git(self.repo, "config", "diff.noprefix", "true")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    @unittest.skipIf(os.name == "nt", "Windows does not allow control characters in file names")
    def test_filename_with_carriage_return_is_clean(self) -> None:
        """NUL-delimited path listings must not normalize CR in a file name."""
        self.write("core/src/car\ridge.c", RENAME_BASE)
        start = self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/car\ridge.c", RENAME_BRANCH_EDIT)
        head = self.commit("fix(core): widen the accumulator")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def seed_rename_fixture(self) -> str:
        self.write("core/src/scale.c", RENAME_BASE)
        self.write("README.md", "# fixture\n")
        return self.commit("feat(core): add the scaler")

    def test_branch_edit_then_rename_is_clean(self) -> None:
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/scale.c", RENAME_BRANCH_EDIT)
        self.commit("fix(core): widen the accumulator")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        head = self.commit("refactor(core): rename the scaler")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_branch_edit_and_rename_with_later_target_edit_is_clean(self) -> None:
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/scale.c", RENAME_BRANCH_EDIT)
        self.commit("fix(core): widen the accumulator")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        head = self.commit("refactor(core): rename the scaler")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_EDIT)
        base = self.commit("fix(core): raise the scaler offset")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_branch_merge_after_edit_and_rename_is_clean(self) -> None:
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/scale.c", RENAME_BRANCH_EDIT)
        self.commit("fix(core): widen the accumulator")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.commit("refactor(core): rename the scaler")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_EDIT)
        base = self.commit("fix(core): raise the scaler offset")

        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", base, check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_target_rename_of_branch_edited_file_is_clean(self) -> None:
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/scale.c", RENAME_BRANCH_EDIT)
        head = self.commit("fix(core): widen the accumulator")

        git(self.repo, "checkout", "-q", "master")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        base = self.commit("refactor(core): rename the scaler")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_branch_swap_with_target_edit_carried_over_is_clean(self) -> None:
        self.write("core/src/scale.c", RENAME_BASE)
        self.write("core/src/other.c", SWAP_OTHER)
        start = self.commit("feat(core): add two scalers")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", "core/src/scale.c", "core/src/tmp.c")
        self.commit("refactor(core): move the scaler aside")
        git(self.repo, "mv", "core/src/other.c", "core/src/scale.c")
        self.commit("refactor(core): move the other scaler")
        git(self.repo, "mv", "core/src/tmp.c", "core/src/other.c")
        self.commit("refactor(core): finish the swap")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_EDIT)
        base = self.commit("fix(core): raise the scaler offset")

        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-edit", base, check=False)
        self.write("core/src/scale.c", SWAP_OTHER)
        self.write("core/src/other.c", RENAME_TARGET_EDIT)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_lost_target_line_after_rename_is_reported(self) -> None:
        self.write("core/src/scale.c", RENAME_BASE)
        start = self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.commit("refactor(core): rename the scaler")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_LINE)
        base = self.commit("fix(core): add the target-owned offset")

        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", "--no-ff", base, check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        self.write("core/src/scale_renamed.c", RENAME_BASE)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--amend", "--no-edit")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn("core/src/scale_renamed.c", result.stdout)
        self.assertIn("target_owned_offset", result.stdout)

    def test_lost_target_line_before_rename_is_reported(self) -> None:
        self.write("core/src/scale.c", RENAME_BASE)
        start = self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature", start)

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_LINE)
        base = self.commit("fix(core): add the target-owned offset")

        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", "--no-ff", base, check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        self.write("core/src/scale.c", RENAME_BASE)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--amend", "--no-edit")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        head = self.commit("refactor(core): rename the scaler")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn("core/src/scale_renamed.c", result.stdout)
        self.assertIn("target_owned_offset", result.stdout)

    def test_rename_then_delete_is_clean(self) -> None:
        old_path = "core/src/café.c"
        new_path = "core/src/café_renamed.c"
        self.write(old_path, RENAME_BASE)
        start = self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", old_path, new_path)
        self.commit("refactor(core): rename the scaler")
        (self.repo / new_path).unlink()
        head = self.commit("chore(core): remove the renamed scaler")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_merge_carried_rename_keeps_branch_edit_intent(self) -> None:
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/scale.c", RENAME_BRANCH_EDIT)
        self.commit("fix(core): widen the accumulator")

        git(self.repo, "checkout", "-q", "master")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        base = self.commit("refactor(core): rename the scaler")

        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", base, check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_merge_carried_rename_keeps_side_edit_intent(self) -> None:
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        base = self.commit("refactor(core): rename the scaler")

        git(self.repo, "checkout", "-q", "-b", "side", start)
        self.write("core/src/scale.c", RENAME_BRANCH_EDIT)
        self.commit("fix(core): widen the accumulator")

        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", "side", check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_merge_does_not_take_rename_pairs_from_target_parent(self) -> None:
        """A target-side merge parent must not move branch intent to another file."""
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "rm", "-q", "core/src/scale.c")
        self.commit("chore(core): drop the old scaler")
        self.write("core/src/fresh_scaler.c", RENAME_BASE)
        self.commit("feat(core): add the replacement scaler")

        git(self.repo, "checkout", "-q", "master")
        self.write("README.md", "# fixture\n\nmore context\n")
        base = self.commit("docs: expand the readme")

        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", "--no-ff", base, check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        (self.repo / "core/src/fresh_scaler.c").unlink()
        head = self.commit("chore(core): drop the replacement scaler")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_reused_filename_keeps_first_rename_mapping(self) -> None:
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", "core/src/scale.c", "core/src/renamed_b.c")
        self.commit("refactor(core): rename the scaler")
        self.write("core/src/scale.c", "int fresh_helper(void) { return 11; }\n")
        self.commit("feat(core): add a new scaler")
        git(self.repo, "mv", "core/src/scale.c", "core/src/renamed_c.c")
        head = self.commit("refactor(core): rename the new scaler")

        result = run_gate(self.repo, start, head)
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

    def test_deleted_binary_yuv_fixture_is_clean(self) -> None:
        """A flat raw frame removed with the branch must not be diffed as text."""
        self.write(".gitattributes", "*.yuv binary\n")
        frame = self.repo / "test/fixtures/flat.yuv"
        frame.parent.mkdir(parents=True, exist_ok=True)
        frame.write_bytes(b"A" * 32 + b"B" * 32 + b"\n")
        start = self.commit("test: add a flat frame")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        frame.unlink()
        head = self.commit("test: drop the flat frame")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_branch_rename_then_stale_source_restored_is_reported(self) -> None:
        """Restoring a stale copy at the old path after a rename still loses edits."""
        self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_EDIT)
        base = self.commit("fix(core): raise the scaler offset")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.commit("refactor(core): rename the scaler")
        self.write("core/src/scale.c", RENAME_BASE)
        head = self.commit("feat(core): restore the old scaler")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("core/src/scale.c", result.stdout)

    def test_lost_target_edit_raises_when_cat_file_blob_fails(self) -> None:
        """A failed blob read is an error, not an empty/binary file."""
        self.write("core/src/scale.c", RENAME_BASE)
        self.write("README.md", "# fixture\n")
        start = self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/extra.c", "int extra(void) { return 7; }\n")
        self.commit("feat(core): add an extra helper")
        git(self.repo, "rm", "-q", "core/src/scale.c")
        self.commit("chore(core): delete the scaler")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_EDIT)
        base = self.commit("fix(core): raise the scaler offset")

        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        git(self.repo, "rm", "-q", "--ignore-unmatch", "core/src/scale.c")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master and keep the deletion")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        spec = importlib.util.spec_from_file_location(
            "check_silent_revert_gate_cat_file_failure", GATE
        )
        assert spec is not None and spec.loader is not None
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        original_run = gate.safe_subprocess.run

        def failing_run(command: Any, **kwargs: Any) -> Any:
            if "cat-file" in command and "blob" in command:
                return subprocess.CompletedProcess(
                    command, 128, stdout=b"", stderr=b"injected cat-file blob failure"
                )
            return original_run(command, **kwargs)

        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, git_env(), clear=True),
            mock.patch.dict(os.environ, {"GIT_DIR": str(ROOT / ".git")}, clear=False),
            mock.patch.object(gate.safe_subprocess, "run", failing_run),
            contextlib.redirect_stdout(output),
        ):
            code = gate.main(["--repo", str(self.repo), "--base", base, "--head", head])
        text = output.getvalue()
        self.assertEqual(code, 2, text)
        self.assertNotIn("clean", text)
        self.assertIn("::error", text)
        self.assertIn("cat-file", text)

    def test_forced_text_attribute_keeps_nul_file_in_comparison(self) -> None:
        """An explicit diff attribute overrides Git's NUL-byte binary heuristic."""
        self.write(".gitattributes", "*.dat diff\n")
        stale = b"int alpha = 1;\x00\nint beta = 2;\n"
        fixed = b"int alpha = 1;\x00\nint beta = 42;\n"
        target = self.repo / "core/src/data.dat"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(stale)
        self.commit("feat(core): add a binary-looking data file")
        target.write_bytes(fixed)
        base = self.commit("fix(core): raise beta")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        target.write_bytes(stale)
        head = self.commit("chore(core): restore old beta")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("core/src/data.dat", result.stdout)
        self.assertIn("Silent revert", result.stdout)

    def test_stale_rename_after_target_adds_same_path_is_clean(self) -> None:
        """A target file added at a previously renamed path is not that rename's source."""
        self.write("core/src/scale.c", RENAME_BASE)
        self.write("README.md", "# fixture\n")
        start = self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "checkout", "-q", "master")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        renamed = self.commit("refactor(core): rename the scaler")
        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", renamed, check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", "int fresh_scaler(void) { return 3; }\n")
        base = self.commit("feat(core): add a fresh scaler")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_target_added_file_is_not_captured_by_branch_rename(self) -> None:
        """A branch add-and-rename does not claim the target's independent same-name file."""
        self.write("README.md", "# fixture\n")
        start = self.commit("chore: seed the fixture")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("core/src/note.c", "int branch_note(void) { return 1; }\n")
        self.commit("feat(core): add a branch file")
        git(self.repo, "mv", "core/src/note.c", "core/src/branch_note.c")
        head = self.commit("refactor(core): rename the branch file")
        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/note.c", "int target_note(void) { return 2; }\n")
        base = self.commit("feat(core): add a target file at the same path")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_delete_readd_then_branch_edit_is_clean(self) -> None:
        """A deleted then re-added target path is not missing for history lookups."""
        self.write("core/src/scale.c", RENAME_BASE)
        self.write("README.md", "# fixture\n")
        self.commit("feat(core): add the scaler")
        (self.repo / "core/src/scale.c").unlink()
        self.commit("chore(core): drop the scaler")
        self.write("core/src/scale.c", RENAME_TARGET_EDIT)
        self.commit("fix(core): restore the scaler")
        self.write("core/src/scale.c", RENAME_TARGET_LINE)
        base = self.commit("fix(core): add a target-owned offset")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        edited = RENAME_TARGET_LINE.replace("target_owned_offset = 99", "branch_owned_offset = 99")
        self.write("core/src/scale.c", edited)
        head = self.commit("feat(core): rename the target-owned offset")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_branch_add_rename_after_merge_does_not_capture_target_file(self) -> None:
        """A branch-local add-and-rename must not claim the target's same-name file."""
        for action in ("edit", "delete", "rename"):
            with self.subTest(action=action):
                self.reset_repo()
                self.write("README.md", "# fixture\n")
                self.commit("chore: seed the fixture")
                git(self.repo, "checkout", "-q", "-b", "feature")
                self.write(
                    "notes/entry.txt",
                    "branch entry alpha line one\nbranch entry alpha line two\n",
                )
                self.commit("feat(notes): add a branch entry")
                git(self.repo, "mv", "notes/entry.txt", "notes/branch_entry.txt")
                self.commit("refactor(notes): rename the branch entry")
                git(self.repo, "checkout", "-q", "master")
                self.write(
                    "notes/entry.txt",
                    "target entry beta line one\ntarget entry beta line two\n",
                )
                base = self.commit("feat(notes): add a target entry")
                git(self.repo, "checkout", "-q", "feature")
                merge = git(self.repo, "merge", "--no-edit", base, check=False)
                self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
                if action == "edit":
                    self.write(
                        "notes/entry.txt",
                        "target entry beta line one\ntarget edited by branch\n",
                    )
                    self.commit("feat(notes): edit the target entry")
                elif action == "delete":
                    git(self.repo, "rm", "-q", "notes/entry.txt")
                    self.commit("chore(notes): remove the target entry")
                else:
                    git(self.repo, "mv", "notes/entry.txt", "notes/renamed_entry.txt")
                    self.commit("refactor(notes): rename the target entry")
                head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
                result = run_gate(self.repo, base, head)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("clean", result.stdout)

    def test_target_rename_then_new_file_deleted_by_branch_is_clean(self) -> None:
        """Deleting the target's freshly added file after merges is branch intent."""
        self.write("notes/a.txt", RENAME_BASE)
        self.write("README.md", "# fixture\n")
        start = self.commit("feat(notes): add the original note")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("notes/feature.txt", "branch feature line one\nbranch feature line two\n")
        self.commit("feat(notes): add branch work")
        git(self.repo, "checkout", "-q", "master")
        git(self.repo, "mv", "notes/a.txt", "notes/b.txt")
        renamed = self.commit("refactor(notes): rename the original note")
        self.write("notes/a.txt", "small new target note\n")
        base = self.commit("feat(notes): add a fresh small note")
        git(self.repo, "checkout", "-q", "feature")
        merge1 = git(self.repo, "merge", "--no-edit", renamed, check=False)
        self.assertEqual(merge1.returncode, 0, merge1.stdout + merge1.stderr)
        merge2 = git(self.repo, "merge", "--no-edit", base, check=False)
        self.assertEqual(merge2.returncode, 0, merge2.stdout + merge2.stderr)
        git(self.repo, "rm", "-q", "notes/a.txt")
        head = self.commit("chore(notes): drop the fresh small note")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_branch_rename_then_compat_shim_is_clean(self) -> None:
        """A new file at the renamed source path is not compared with the old file."""
        self.write("core/src/scale.c", RENAME_BASE)
        self.write("README.md", "# fixture\n")
        base = self.commit("feat(core): add the scaler")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.commit("refactor(core): rename the scaler")
        self.write(
            "core/src/scale.c",
            '/* compatibility shim for old callers */\n#include "scale_renamed.c"\n',
        )
        head = self.commit("feat(core): restore a compatibility shim")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_deleted_rename_with_source_shim_is_clean(self) -> None:
        """Deleting a renamed file and adding a new shim at the source path is clean."""
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.commit("refactor(core): rename the scaler")
        git(self.repo, "rm", "-q", "core/src/scale_renamed.c")
        self.write("core/src/scale.c", "int compatibility_shim(void) { return 0; }\n")
        head = self.commit("chore(core): drop renamed scaler and add shim")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_independent_rename_destinations_stay_distinct(self) -> None:
        """Renaming b to c then a to b does not fold a into c and report dropped lines."""
        self.write("notes/a.txt", RENAME_BASE)
        self.write("notes/b.txt", SWAP_OTHER)
        start = self.commit("feat(notes): add two notes")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", "notes/b.txt", "notes/c.txt")
        self.commit("refactor(notes): move the second note")
        git(self.repo, "mv", "notes/a.txt", "notes/b.txt")
        head = self.commit("refactor(notes): move the first note")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_surviving_source_lines_are_not_reported_dropped(self) -> None:
        """Lines kept at a copied-back source path are not losses from the deleted rename."""
        self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", "master")
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.commit("refactor(core): rename the scaler")
        self.write("core/src/scale.c", RENAME_BASE)
        self.commit("refactor(core): copy the scaler back")
        git(self.repo, "rm", "-q", "core/src/scale_renamed.c")
        self.commit("refactor(core): remove the renamed copy")
        self.write("core/src/scale.c", RENAME_BRANCH_EDIT)
        head = self.commit("fix(core): edit the surviving scaler")

        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/scale.c", RENAME_TARGET_EDIT)
        base = self.commit("fix(core): raise the scaler offset")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_target_added_files_swap_after_merge_is_clean(self) -> None:
        """Files added by the target after divergence can be swapped by the branch."""
        self.write("README.md", "# fixture\n")
        start = self.commit("chore: seed fixture")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("feature.txt", "branch feature work line one\nbranch feature work line two\n")
        self.commit("feat: branch work")
        git(self.repo, "checkout", "-q", "master")
        self.write("notes/a.txt", RENAME_BASE)
        self.write("notes/b.txt", SWAP_OTHER)
        base = self.commit("feat(notes): add target notes")
        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", base, check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        git(self.repo, "mv", "notes/a.txt", "notes/tmp.txt")
        self.commit("refactor(notes): move first target note aside")
        git(self.repo, "mv", "notes/b.txt", "notes/a.txt")
        git(self.repo, "mv", "notes/tmp.txt", "notes/b.txt")
        head = self.commit("refactor(notes): swap target notes")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_merge_carried_rename_then_delete_is_clean(self) -> None:
        """A rename carried through a merge still moves a later branch deletion."""
        start = self.seed_rename_fixture()
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("feature.txt", "branch feature work line one\nbranch feature work line two\n")
        self.commit("feat: branch work")
        git(self.repo, "checkout", "-q", "-b", "side", start)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.commit("refactor(core): rename the scaler on side")
        git(self.repo, "checkout", "-q", "feature")
        merge = git(self.repo, "merge", "--no-edit", "side", check=False)
        self.assertEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        git(self.repo, "rm", "-q", "core/src/scale_renamed.c")
        head = self.commit("chore(core): drop renamed scaler")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_branch_rename_manual_revert_is_reported(self) -> None:
        """Renaming a target file must not hide a rewind of its target history."""
        target_edit = RENAME_BASE.replace(
            "    int offset = 16;",
            "    int offset = 16;\n"
            "    const int target_offset_one = 16;\n"
            "    const int target_offset_two = 32;",
        )
        self.write("core/src/scale.c", RENAME_BASE)
        self.write("README.md", "# fixture\n")
        self.commit("feat(core): add the scaler")
        self.write("core/src/scale.c", target_edit)
        base = self.commit("fix(core): add target-owned offsets")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "mv", "core/src/scale.c", "core/src/scale_renamed.c")
        self.write("core/src/scale_renamed.c", RENAME_BASE)
        head = self.commit("refactor(core): rename and restore stale scaler")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("core/src/scale_renamed.c", result.stdout)
        self.assertIn("rewind", result.stdout)
        self.assertIn("reverse-hunk", result.stdout)

    def test_binary_source_renamed_to_text_path_reports_dropped_target_line(self) -> None:
        """A text-classified rename destination still measures target losses."""
        self.write(".gitattributes", "*.bin binary\n")
        old = "int old_bin_value = 1;\n"
        target_text = old + "int target_bin_evidence = 42;\n"
        self.write("core/data/frame.bin", old)
        self.write("README.md", "# fixture\n")
        start = self.commit("test(data): add a binary-attributed frame")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        git(self.repo, "mv", "core/data/frame.bin", "core/data/frame.c")
        self.commit("refactor(data): rename the frame to a text path")
        git(self.repo, "checkout", "-q", "master")
        self.write("core/data/frame.bin", target_text)
        base = self.commit("test(data): extend the frame")
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("core/data/frame.c", old)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master keeping stale frame")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("core/data/frame.c", result.stdout)
        self.assertIn("dropped", result.stdout)
        self.assertIn("target_bin_evidence", result.stdout)

    def test_target_binary_change_dropped_by_merge_is_clean(self) -> None:
        """Binary-attributed paths are excluded even when the merge loses target bytes."""
        self.write(".gitattributes", "*.yuv binary\n")
        target = self.repo / "test/fixtures/grey.yuv"
        target.parent.mkdir(parents=True, exist_ok=True)
        old_bytes = b"frame_alpha_line_one\nframe_alpha_line_two\n"
        target_bytes = b"target_gamma_line_one\ntarget_gamma_line_two\n"
        target.write_bytes(old_bytes)
        self.write("README.md", "# fixture\n")
        start = self.commit("test(data): add binary frame")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("feature.txt", "branch feature work line one\nbranch feature work line two\n")
        self.commit("feat: branch work")
        git(self.repo, "checkout", "-q", "master")
        target.write_bytes(target_bytes)
        base = self.commit("test(data): replace binary frame")
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        target.write_bytes(old_bytes)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master keeping old binary frame")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_named_diff_driver_is_not_forced_text(self) -> None:
        """A named diff driver leaves Git's binary classification unchanged."""
        self.write(".gitattributes", "*.txt diff=mydriver\n")
        stale = b"int alpha = 1;\x00\nint beta = 2;\n"
        fixed = b"int alpha = 1;\x00\nint beta = 42;\n"
        target = self.repo / "core/src/data.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(stale)
        self.commit("test(core): add a driver-attributed data file")
        target.write_bytes(fixed)
        base = self.commit("fix(core): raise beta")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        target.write_bytes(stale)
        head = self.commit("chore(core): restore old beta")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_forced_text_source_renamed_without_attribute_is_clean(self) -> None:
        """A rename compares with destination attributes, matching branch intent."""
        self.write(".gitattributes", "*.txt diff\n")
        stale = b"int alpha = 1;\x00\nint beta = 2;\n"
        fixed = b"int alpha = 1;\x00\nint beta = 42;\n"
        target = self.repo / "core/data/source.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(stale)
        base = self.commit("test(core): add a forced-text data file")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "mv", "core/data/source.txt", "core/data/destination.dat")
        (self.repo / "core/data/destination.dat").write_bytes(fixed)
        head = self.commit("chore(core): rename and edit the data file")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_lost_target_submodule_update_is_reported(self) -> None:
        """A merge resetting a gitlink to its old commit is a silent rewind."""
        self.write("README.md", "# fixture\n")
        self.commit("chore: seed the fixture")
        old = "1" * 40
        new = "2" * 40
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{old},sub")
        self.commit_index("feat: add the submodule pointer")
        git(self.repo, "update-index", "--cacheinfo", f"160000,{new},sub")
        base = self.commit_index("fix: update the submodule pointer")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "update-index", "--cacheinfo", f"160000,{old},sub")
        head = self.commit_index("chore: reset the submodule pointer")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("sub", result.stdout)
        self.assertIn("rewind", result.stdout)

    def test_branch_submodule_update_is_clean(self) -> None:
        """An intentional branch gitlink update is ordinary branch intent."""
        self.write("README.md", "# fixture\n")
        self.commit("chore: seed the fixture")
        old = "1" * 40
        new = "2" * 40
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{old},sub")
        base = self.commit_index("feat: add the submodule pointer")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        git(self.repo, "update-index", "--cacheinfo", f"160000,{new},sub")
        head = self.commit_index("fix: update the submodule pointer")
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_submodule_diff_config_does_not_hide_branch_intent(self) -> None:
        """User diff.submodule / diff.ignoreSubmodules settings cannot fake a loss."""
        for key, value in (("diff.submodule", "log"), ("diff.ignoreSubmodules", "all")):
            with self.subTest(key=key):
                self.reset_repo()
                self.write("README.md", "# fixture\n")
                self.commit("chore: seed the fixture")
                old = "1" * 40
                new = "2" * 40
                git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{old},sub")
                base = self.commit_index("feat: add the submodule pointer")
                git(self.repo, "checkout", "-q", "-b", "feature", base)
                git(self.repo, "update-index", "--cacheinfo", f"160000,{new},sub")
                head = self.commit_index("fix: update the submodule pointer")
                git(self.repo, "config", key, value)

                result = run_gate(self.repo, base, head)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("clean", result.stdout)

    def test_replacing_target_file_with_gitlink_is_reported(self) -> None:
        """A merge resolution replacing a target text file with a gitlink loses lines."""
        self.write("README.md", "# fixture\n")
        start = self.commit("chore: seed the fixture")
        self.write("core/src/mod.c", RENAME_BASE)
        base = self.commit("feat(core): add the module source")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        pointer = "3" * 40
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{pointer},core/src/mod.c")
        self.commit_index("feat(core): add the module pointer")
        merge = git(self.repo, "merge", "--no-edit", "--no-ff", base, check=False)
        self.assertNotEqual(merge.returncode, 0, merge.stdout + merge.stderr)
        unmerged = {
            line.split("\t", 1)[1]
            for line in git(self.repo, "ls-files", "-u").stdout.splitlines()
            if "\t" in line
        }
        for path in unmerged:
            git(self.repo, "rm", "-q", "-f", "--", path)
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{pointer},core/src/mod.c")
        head = self.commit_index("merge master into feature")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("core/src/mod.c", result.stdout)
        self.assertIn("dropped", result.stdout)

    def test_literal_pathspec_history_ignores_wildcard_siblings(self) -> None:
        """Glob metacharacters in a tracked filename must not select sibling files."""
        bracketed = "core/src/[ab].c"
        self.write(bracketed, STALE)
        self.write("core/src/a.c", FIXED)
        first = self.commit("feat(core): add bracketed and sibling files")
        self.write("core/src/a.c", FIXED + "// branch edit\n")
        second = self.commit("fix(core): touch the sibling only")
        spec = importlib.util.spec_from_file_location(
            "check_silent_revert_gate_literal_pathspec", GATE
        )
        assert spec is not None and spec.loader is not None
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        repo = gate.Repo(self.repo)
        blob = git(self.repo, "rev-parse", f"{first}:{bracketed}").stdout.strip()

        self.assertEqual(gate.history_blobs(repo, second, bracketed, 10), {blob: first})
        self.assertEqual(
            [sha for sha, _added, _removed in gate.commit_diffs(repo, second, bracketed, 10)],
            [first],
        )

    def test_deleting_carriage_return_text_file_is_clean(self) -> None:
        """Raw-byte line counting agrees on a file with a lone carriage return."""
        target = self.repo / "core/src/notes.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"alpha line one\rbeta line two\n")
        start = self.commit("docs(core): add notes with a lone carriage return")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        target.unlink()
        head = self.commit("docs(core): delete the old notes")

        result = run_gate(self.repo, start, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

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

    def test_commit_diffs_keeps_marker_like_hunk_content(self) -> None:
        """History bags must not mistake ``---``/``+++`` hunk content for headers."""
        self.write("core/src/query.sql", "-- old comment\nSELECT 1;\n")
        self.commit("feat(core): add the query")
        self.write("core/src/query.sql", "++ new marker\nSELECT 2;\n")
        second = self.commit("refactor(core): rewrite the query")
        spec = importlib.util.spec_from_file_location("check_silent_revert_gate_history", GATE)
        assert spec is not None and spec.loader is not None
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        diffs = {
            sha: (added, removed)
            for sha, added, removed in gate.commit_diffs(
                gate.Repo(self.repo), second, "core/src/query.sql", 10
            )
        }
        added, removed = diffs[second]
        self.assertEqual(added.get("++ new marker"), 1)
        self.assertEqual(removed.get("-- old comment"), 1)
        self.assertNotIn("a/core/src/query.sql", added)
        self.assertNotIn("b/core/src/query.sql", removed)

    def test_deleted_sql_comment_is_in_resurrection_history(self) -> None:
        """Restoring a deleted ``--`` line is a resurrection, not new authorship."""
        self.write("core/src/query.sql", "-- keep note\nSELECT 1;\n")
        self.write("README.md", "# fixture\n")
        start = self.commit("feat(core): add the query")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("README.md", "# fixture\n\nbranch note\n")
        self.commit("docs: note the fixture")
        git(self.repo, "checkout", "-q", "master")
        self.write("core/src/query.sql", "SELECT 1;\n")
        base = self.commit("refactor(core): drop the old comment")
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("core/src/query.sql", "-- keep note\nSELECT 1;\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("resurrected", result.stdout)
        self.assertIn("-- keep note", result.stdout)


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

    def test_parse_diff_accepts_rename_headers(self) -> None:
        diff = (
            "diff --git a/core/src/old.c b/core/src/new.c\n"
            "similarity index 80%\n"
            "rename from core/src/old.c\n"
            "rename to core/src/new.c\n"
            "index 1111111..2222222 100644\n"
            "--- a/core/src/old.c\n"
            "+++ b/core/src/new.c\n"
            "@@ -1 +1 @@\n"
            "-old line long enough\n"
            "+new line long enough\n"
        )
        added, removed, renames = self.gate.parse_diff_details(diff)
        self.assertEqual(renames, [("core/src/old.c", "core/src/new.c")])
        self.assertEqual(set(added), {"core/src/new.c"})
        self.assertEqual(set(removed), {"core/src/new.c"})
        self.assertEqual(added["core/src/new.c"]["new line long enough"], 1)
        self.assertEqual(removed["core/src/new.c"]["old line long enough"], 1)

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
            ("diff --git a/foo b/foo\n--- a/foo\n@@ -1 +1 @@\n-x\n+y\n", "both file headers"),
            ("diff --git a/foo b/foo\n+++ b/foo\n@@ -1 +1 @@\n-x\n+y\n", "both file headers"),
        )
        for diff, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(self.gate.DiffHeaderError, message):
                    self.gate.parse_diff(diff)

    def test_parse_diff_accepts_headerless_sections_without_hunks(self) -> None:
        """Mode-only changes and pure renames have no file headers and no hunk."""
        diff = (
            "diff --git a/core/src/old.c b/core/src/new.c\n"
            "similarity index 100%\n"
            "rename from core/src/old.c\n"
            "rename to core/src/new.c\n"
            "diff --git a/core/src/mode.c b/core/src/mode.c\n"
            "old mode 100644\n"
            "new mode 100755\n"
        )
        added, removed, renames = self.gate.parse_diff_details(diff)
        self.assertEqual(renames, [("core/src/old.c", "core/src/new.c")])
        self.assertEqual(added, {})
        self.assertEqual(removed, {})

    def test_malformed_ls_tree_record_raises_git_error(self) -> None:
        fake = mock.Mock()
        fake.run_bytes.return_value = mock.Mock(stdout=b"blob-without-tab\0", stderr=b"")
        with self.assertRaisesRegex(self.gate.GitError, "cannot parse ls-tree record"):
            self.gate._tree_blobs(fake, "HEAD")

    def test_failed_check_attr_raises_git_error(self) -> None:
        with self.assertRaises(self.gate.GitError):
            self.gate._path_attributes(self.gate.Repo(ROOT), {"README.md"}, "not-a-revision")

    def test_real_cat_file_failure_raises_git_error(self) -> None:
        """A real git cat-file failure exits through the checked wrapper."""
        with self.assertRaisesRegex(self.gate.GitError, "cat-file"):
            self.gate._blob_content_lines(self.gate.Repo(ROOT), "0" * 40)

    def test_history_blobs_queries_line_break_paths_nul_delimited(self) -> None:
        """CR/LF paths, including a trailing CR, use NUL-delimited cat-file -Z."""
        rev = "a" * 40
        blob = "b" * 40
        for path in ("core/src/car\rridge.c", "core/src/trailing\r", "core/src/new\nline.c"):
            repo = mock.Mock()
            repo.out.return_value = rev + "\n"
            proc = subprocess.CompletedProcess([], 0, stdout=blob.encode() + b"\0", stderr=b"")
            with (
                self.subTest(path=path),
                mock.patch.object(self.gate.safe_subprocess, "run", return_value=proc) as run,
            ):
                got = self.gate.history_blobs(repo, "HEAD", path, 5)
                self.assertEqual(got, {blob: rev})
                self.assertIn("-Z", run.call_args.args[0])
                self.assertEqual(
                    run.call_args.kwargs["input_data"], f"{rev}:{path}".encode() + b"\0"
                )

    def test_history_blobs_rejects_unexpected_cat_file_responses(self) -> None:
        """Extra, misaligned, or truncated cat-file rows fail closed."""
        rev = "a" * 40
        blob = "b" * 40
        repo = mock.Mock()
        repo.out.return_value = rev + "\n"
        for stdout in (
            f"{blob}\0not-a-real-path missing\0".encode(),
            f"{'c' * 40}:missing missing\0".encode(),
            blob.encode(),
            b"",
        ):
            proc = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b"")
            with self.subTest(stdout=stdout):
                with mock.patch.object(self.gate.safe_subprocess, "run", return_value=proc):
                    with self.assertRaises(self.gate.GitError):
                        self.gate.history_blobs(repo, "HEAD", "core/src/scale.c", 5)

    def test_history_blobs_uses_bounded_output(self) -> None:
        """Oversized cat-file output is rejected through the bounded wrapper."""
        repo = mock.Mock()
        repo.root = ROOT
        repo.out.return_value = "a" * 40 + "\n"
        limit = self.gate.safe_subprocess.CommandOutputLimitExceeded(["git"], 1024, None, None)
        with mock.patch.object(self.gate.safe_subprocess, "run", side_effect=limit):
            with self.assertRaisesRegex(self.gate.GitError, "cat-file"):
                self.gate.history_blobs(repo, "HEAD", "core/src/scale.c", 5)

    def test_git_version_requirement(self) -> None:
        """The gate fails clearly before merge-tree on Git older than 2.42."""
        fake = mock.Mock()
        fake.run.return_value = subprocess.CompletedProcess(
            [], 0, stdout="git version 2.41.0\n", stderr=""
        )
        with self.assertRaisesRegex(self.gate.GitError, "git >= 2.42 is required"):
            self.gate.require_git_version(fake)
        fake.run.return_value = subprocess.CompletedProcess(
            [], 0, stdout="git version 2.56.1.windows.2\n", stderr=""
        )
        self.gate.require_git_version(fake)

    def test_repo_calls_ignore_ambient_git_dir(self) -> None:
        """An exported GIT_DIR cannot redirect git -C at another repository."""
        missing_git_dir = ROOT / "no-such-ambient-git-dir"
        with (
            mock.patch.dict(os.environ, git_env(), clear=True),
            mock.patch.dict(os.environ, {"GIT_DIR": str(missing_git_dir)}, clear=False),
        ):
            top = self.gate.Repo(ROOT).out("rev-parse", "--show-toplevel").strip()
        self.assertEqual(Path(top).resolve(), ROOT.resolve())

    def test_origin_paths_fails_closed_on_lookup_error(self) -> None:
        """A failed merge-base lookup cannot silently drop rename origins."""
        fake = mock.Mock()
        fake.run.return_value = subprocess.CompletedProcess(
            [], 128, stdout="", stderr="fatal: bad object"
        )
        with self.assertRaisesRegex(self.gate.GitError, "merge-base"):
            self.gate._origin_paths(fake, "parent", "target", {})
        fake.run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        self.assertEqual(self.gate._origin_paths(fake, "parent", "target", {}), set())

    def test_swap_renames_keep_both_directions_in_batch(self) -> None:
        """Batch rename handling preserves a swap's two directions and bags."""
        pairs = [("a.c", "b.c"), ("b.c", "a.c")]
        added = {"a.c": self.gate.Lines({"int alpha = 1;": 1})}
        removed = {"b.c": self.gate.Lines({"int beta = 2;": 1})}
        self.gate._move_path_bags_batch(added, removed, pairs)
        self.assertEqual(added, {"b.c": self.gate.Lines({"int alpha = 1;": 1})})
        self.assertEqual(removed, {"a.c": self.gate.Lines({"int beta = 2;": 1})})
        path_renames: dict[str, str] = {}
        self.gate._record_renames(pairs, path_renames, {"a.c", "b.c"})
        self.assertEqual(path_renames, {"a.c": "b.c", "b.c": "a.c"})

    def test_map_tree_paths_uses_composed_rename_destinations(self) -> None:
        """A chained rename is composed once; independent files keep distinct destinations."""
        chained: dict[str, str] = {}
        self.gate._record_renames([("a.c", "b.c")], chained, {"a.c"})
        self.gate._record_renames([("b.c", "c.c")], chained, {"a.c"})
        self.assertEqual(chained, {"a.c": "c.c"})
        mapping, claimed = self.gate._map_tree_paths({"a.c": "blob-a"}, {"c.c": "blob-a"}, chained)
        self.assertEqual(mapping, {"a.c": "c.c"})
        self.assertEqual(claimed, {"c.c"})
        independent: dict[str, str] = {}
        self.gate._record_renames([("b.c", "c.c")], independent, {"b.c"})
        self.gate._record_renames([("a.c", "b.c")], independent, {"a.c"})
        self.assertEqual(independent, {"b.c": "c.c", "a.c": "b.c"})
        mapping, claimed = self.gate._map_tree_paths(
            {"a.c": "blob-a", "b.c": "blob-b"},
            {"b.c": "blob-a", "c.c": "blob-b"},
            independent,
        )
        self.assertEqual(mapping, {"a.c": "b.c", "b.c": "c.c"})
        self.assertEqual(claimed, {"b.c", "c.c"})

    def test_printable_escapes_annotation_control_characters(self) -> None:
        """Untrusted file names and report lines cannot forge workflow annotations."""
        self.assertEqual(
            self.gate.printable("path\n::error title=x::injected\r"),
            "path\\n::error title=x::injected\\r",
        )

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
