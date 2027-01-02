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

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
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


def credits_page(
    summary: str, rows: str, prose: str = "Hand-written prose outside the generated blocks.\n"
) -> str:
    """Build the two-block generator shape used by docs/credits.md."""
    return f"""# Credits

<!-- credits:table summary -->
{summary}
<!-- credits:end -->

<!-- credits:table code -->
| Item |
| --- |
{rows}
<!-- credits:end -->

{prose}"""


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

    def test_generated_block_regeneration_is_clean(self) -> None:
        """A merge that regenerates repeated marker blocks is not a silent revert."""
        seed = credits_page("1 entries. By kind: code 1.", "| row-zero |")
        self.write("docs/credits.md", seed)
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed the credits page")

        self.write(
            "docs/credits.md",
            credits_page(
                "2 entries. By kind: code 2.",
                "| row-zero |\n| row-master |",
            ),
        )
        base = self.commit("docs: add the master credit")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write(
            "docs/credits.md",
            credits_page(
                "2 entries. By kind: code 2.",
                "| row-zero |\n| row-branch |",
            ),
        )
        self.commit("docs: add the branch credit")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write(
            "docs/credits.md",
            credits_page(
                "3 entries. By kind: code 3.",
                "| row-zero |\n| row-branch |\n| row-master |",
            ),
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_generated_block_does_not_hide_prose_removal(self) -> None:
        """A hand-written line outside the markers is still protected."""
        seed = credits_page("1 entries. By kind: code 1.", "| row-zero |")
        self.write("docs/credits.md", seed)
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed the credits page")

        self.write(
            "docs/credits.md",
            credits_page("2 entries. By kind: code 2.", "| row-zero |\n| row-master |"),
        )
        base = self.commit("docs: add the master credit")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write(
            "docs/credits.md",
            credits_page("2 entries. By kind: code 2.", "| row-zero |\n| row-branch |"),
        )
        self.commit("docs: add the branch credit")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write(
            "docs/credits.md",
            credits_page(
                "3 entries. By kind: code 3.",
                "| row-zero |\n| row-branch |\n| row-master |",
                prose="",
            ),
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn("Hand-written prose outside the generated blocks", result.stdout)

    def test_removed_generated_row_does_not_excuse_prose_removal(self) -> None:
        """A generated row the branch removed is no intent to remove the same prose."""
        line = "Shared sentence that is both a generated row and prose."
        prose = f"{line}\n"
        self.write("docs/credits.md", credits_page("2 entries.", f"| row-zero |\n{line}", prose))
        start = self.commit("docs: seed the credits page")

        self.write("README.md", "# fixture\n")
        base = self.commit("docs: add a readme on master")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("docs/credits.md", credits_page("1 entry.", "| row-zero |", prose))
        self.commit("docs: remove one generated credit")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("docs/credits.md", credits_page("1 entry.", "| row-zero |", prose=""))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn("Shared sentence that is both", result.stdout)

    def test_generated_row_does_not_hide_same_prose_dropped_in_merge(self) -> None:
        """A generated row surviving with the same text must not excuse dropped prose."""
        line = "Shared sentence that is both a generated row and prose."
        with_prose = credits_page("1 entry.", f"| row-zero |\n{line}", prose=f"{line}\n")
        without_prose = credits_page("1 entry.", f"| row-zero |\n{line}", prose="")
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed readme")

        self.write("docs/credits.md", with_prose)
        base = self.commit("docs: add credits with shared sentence")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("extra.txt", "feature work\n")
        self.commit("feat: branch work")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("docs/credits.md", without_prose)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn(line, result.stdout)

    def test_lone_carriage_return_does_not_shift_generated_block_ranges(self) -> None:
        """Git's LF-based line numbers stay aligned when a block contains lone CRs."""
        with_prose = (
            b"# Credits\r\rX\n"
            b"<!-- credits:table code -->\n"
            b"| row-zero |\n"
            b"<!-- credits:end -->\n"
            b"Handwritten prose stays protected.\n"
        )
        without_prose = with_prose.replace(b"Handwritten prose stays protected.\n", b"")
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed readme")

        target = self.repo / "docs" / "credits.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(with_prose)
        base = self.commit("docs: add the credits page")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("extra.txt", "feature work\n")
        self.commit("feat: branch work")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        target.write_bytes(without_prose)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertIn("Handwritten prose stays protected.", result.stdout)

    def test_hardware_needs_begin_marker_is_generated(self) -> None:
        """The `hardware-needs:begin` form is treated like `credits:table`."""
        page = """# Hardware we need

<!-- hardware-needs:begin (generated by scripts/docs/generate-hardware-reports.py) -->
| family |
| --- |
| row-zero |
<!-- hardware-needs:end -->

Hand-written prose outside the generated block.
"""
        self.write("docs/usage/hardware-we-need.md", page)
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed the hardware page")

        self.write("docs/usage/hardware-we-need.md", page.replace("row-zero", "row-master"))
        base = self.commit("docs: add the master hardware row")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("docs/usage/hardware-we-need.md", page.replace("row-zero", "row-branch"))
        self.commit("docs: add the branch hardware row")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("docs/usage/hardware-we-need.md", page.replace("row-zero", "row-final"))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_unrecognised_marker_family_is_not_exempt(self) -> None:
        """An `example:begin` block in docs/credits.md stays protected prose."""
        page = """# Credits

<!-- example:begin -->
{body}
<!-- example:end -->
"""
        self.write("docs/credits.md", page.format(body=""))
        self.write("README.md", "# fixture\n")
        self.commit("docs: seed the credits page")

        self.write("docs/credits.md", page.format(body="hand-written line"))
        base = self.commit("docs: add hand-written prose")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("docs/credits.md", page.format(body=""))
        head = self.commit("docs: drop hand-written prose")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("docs/credits.md", result.stdout)
        self.assertIn("silent revert", result.stdout.lower())

    def test_generated_marker_line_is_not_exempt(self) -> None:
        """Deleting a marker itself leaves an unterminated block, never a clean pass."""
        page = """# Credits

<!-- credits:table summary -->
1 entries. By kind: code 1.
<!-- credits:end -->
"""
        self.write("docs/credits.md", page)
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed the credits page")

        self.write("docs/credits.md", page.replace("1 entries", "2 entries"))
        base = self.commit("docs: add the master credit")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("docs/credits.md", page.replace("1 entries", "2 entries"))
        self.commit("docs: add the branch credit")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write(
            "docs/credits.md",
            page.replace("2 entries", "3 entries").replace("<!-- credits:end -->", ""),
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unterminated generated block", result.stdout)
        self.assertNotIn("clean", result.stdout)

    def test_end_marker_only_deletion_checks_the_merged_file(self) -> None:
        """A diff with no new-side rows must still validate the merged tree."""
        page = """# Credits

<!-- credits:table summary -->
1 entries. By kind: code 1.
<!-- credits:end -->
"""
        self.write("docs/credits.md", page)
        self.write("README.md", "# fixture\n")
        base = self.commit("docs: seed the credits page")

        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("docs/credits.md", page.replace("<!-- credits:end -->\n", ""))
        head = self.commit("docs: drop the credits end marker")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unterminated generated block", result.stdout)
        self.assertNotIn("clean", result.stdout)

    def test_nested_generated_block_fails_closed(self) -> None:
        """A nested start marker is malformed input, not an exemption."""
        page = """# Credits

<!-- credits:table summary -->
1 entries. By kind: code 1.
<!-- credits:end -->
"""
        self.write("docs/credits.md", page)
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed the credits page")

        self.write("docs/credits.md", page.replace("1 entries", "2 entries"))
        base = self.commit("docs: add the master credit")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("docs/credits.md", page.replace("1 entries", "2 entries"))
        self.commit("docs: add the branch credit")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write(
            "docs/credits.md",
            """# Credits

<!-- credits:table summary -->
2 entries. By kind: code 2.
<!-- credits:table nested -->
<!-- credits:end -->
""",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("nested generated block", result.stdout)
        self.assertNotIn("clean", result.stdout)

    def test_generated_block_stray_end_marker_fails_closed(self) -> None:
        """An end marker without a start is malformed input, not an exemption."""
        page = """# Credits

<!-- credits:end -->

Hand-written prose.
"""
        self.write("docs/credits.md", page)
        self.write("README.md", "# fixture\n")
        base = self.commit("docs: seed the malformed credits page")

        self.write("docs/credits.md", page + "Extra prose.\n")
        head = self.commit("docs: add a line")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("has no start marker", result.stdout)
        self.assertNotIn("clean", result.stdout)

    def test_marker_the_renderer_does_not_own_is_not_exempt(self) -> None:
        """Look-alike start markers enclose prose, so the merged page is refused."""
        page = "# Credits\n\n{}\nHand-written prose.\n<!-- credits:end -->\n"
        self.write("docs/credits.md", "# Credits\n")
        self.write("README.md", "# fixture\n")
        base = self.commit("docs: seed the credits page")
        for marker in (
            "<!-- credits:table code2 -->",
            "<!--  credits:table code -->",
            "<!-- credits:table -->",
            "<!-- credits:table code (x) -->",
            "<!-- credits:begin -->",
            "<!-- credits:table Code -->",
        ):
            with self.subTest(marker=marker):
                self.write("docs/credits.md", page.format(marker))
                head = self.commit("docs: add a look-alike marker")
                result = run_gate(self.repo, base, head)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("has no start marker", result.stdout)

    def test_start_markers_on_the_real_pages_are_recognised(self) -> None:
        """Every start marker the two generators render today opens a block."""
        for path, needle in (
            ("docs/credits.md", "<!-- credits:table "),
            ("docs/usage/hardware-we-need.md", "<!-- hardware-needs:begin "),
        ):
            with self.subTest(path=path):
                text = (ROOT / path).read_text(encoding="utf-8")
                ranges = runpy.run_path(str(GATE))["generated_block_ranges"](text, path)
                self.assertGreater(text.count(needle), 0)
                self.assertEqual(len(ranges), text.count(needle))

    def _malformed_target(self) -> tuple[str, str]:
        """A target whose credits page lost an end marker; returns page and base."""
        page = credits_page("1 entries. By kind: code 1.", "| row-zero |")
        self.write("docs/credits.md", page)
        self.write("README.md", "# fixture\n")
        self.commit("docs: seed the credits page")
        self.write("docs/credits.md", page.replace("<!-- credits:end -->\n", "", 1))
        return page, self.commit("docs: break the credits page")

    def test_repair_of_a_malformed_target_page_passes(self) -> None:
        """The pull request that repairs the page is judged by its merged result."""
        page, base = self._malformed_target()
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("docs/credits.md", page)
        head = self.commit("docs: repair the credits page")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_repaired_page_is_still_checked_for_lost_prose(self) -> None:
        """A malformed commit in the history neither stops nor blinds the gate."""
        page, _broken = self._malformed_target()
        self.write("docs/credits.md", page)
        start = self.commit("docs: repair the credits page")
        self.write("docs/credits.md", page + "First sentence.\nSecond sentence.\n")
        base = self.commit("docs: add two sentences")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write("extra.txt", "feature work\n")
        self.commit("feat: branch work")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("docs/credits.md", page)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("First sentence.", result.stdout)

    def test_repair_after_a_malformed_branch_commit_passes(self) -> None:
        """A page broken for one branch commit does not outlive its repair."""
        page = credits_page("1 entries. By kind: code 1.", "| row-zero |")
        self.write("docs/credits.md", page)
        base = self.commit("docs: seed the credits page")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("docs/credits.md", page.replace("<!-- credits:end -->\n", "", 1))
        self.commit("docs: break the credits page")
        self.write("docs/credits.md", page + "One more sentence.\n")
        head = self.commit("docs: repair the credits page")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_revert_of_a_commit_on_a_malformed_page_is_caught(self) -> None:
        """Rows regenerated on a broken page do not hide the prose undone with them."""
        prose = "First sentence.\nSecond sentence.\n"
        old = credits_page("1 entries. By kind: code 1.", "| old-a |\n| old-b |")
        new = credits_page("2 entries. By kind: code 2.", "| new-a |\n| new-b |")
        for name, cut in (
            ("last end marker", lambda text: "".join(text.rsplit("<!-- credits:end -->\n", 1))),
            ("first end marker", lambda text: text.replace("<!-- credits:end -->\n", "", 1)),
            ("start marker", lambda text: text.replace("<!-- credits:table code -->\n", "")),
        ):
            with self.subTest(missing=name):
                git(self.repo, "checkout", "-q", "--orphan", name.replace(" ", "-"))
                self.write("docs/credits.md", cut(old))
                self.commit("docs: seed a broken page")
                self.write("docs/credits.md", cut(new) + prose)
                self.commit("docs: add prose and regenerate")
                self.write("docs/credits.md", new + "Kept line.\n" + prose)
                base = self.commit("docs: repair the page")
                self.write("docs/credits.md", old + "Kept line.\n")
                head = self.commit("docs: undo the prose")
                result = run_gate(self.repo, base, head)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("reverse-hunk", result.stdout)

    def test_repair_does_not_hide_an_undone_commit(self) -> None:
        """The marker a repair restores is no replacement for prose it undoes."""
        prose = "First sentence.\nSecond sentence.\n"
        credits_old = credits_page(
            "1 entries. By kind: code 1.", "| generated-old-a |\n| generated-old-b |"
        )
        credits_new = credits_page(
            "2 entries. By kind: code 2.", "| generated-new-a |\n| generated-new-b |"
        )
        begin = (
            "<!-- hardware-needs:begin (generated by scripts/docs/generate-hardware-reports.py) -->"
        )
        needs = f"# Hardware\n\n{begin}\n{{rows}}\n<!-- hardware-needs:end -->\n\nProse.\n"
        needs_old = needs.format(rows="| generated-old-a |\n| generated-old-b |")
        needs_new = needs.format(rows="| generated-new-a |\n| generated-new-b |")
        for path, old, new, marker in (
            ("docs/credits.md", credits_old, credits_new, "<!-- credits:table code -->\n"),
            ("docs/credits.md", credits_old, credits_new, "<!-- credits:end -->\n"),
            ("docs/usage/hardware-we-need.md", needs_old, needs_new, f"{begin}\n"),
            (
                "docs/usage/hardware-we-need.md",
                needs_old,
                needs_new,
                "<!-- hardware-needs:end -->\n",
            ),
        ):
            for own in ("", "An own line.\n"):
                with self.subTest(marker=marker.strip(), own=own):
                    name = f"case-{len(path)}-{len(marker)}-{len(own)}"
                    git(self.repo, "checkout", "-q", "--orphan", name)
                    self.write(path, old.replace(marker, "", 1))
                    self.commit("docs: seed a broken page")
                    self.write(path, new.replace(marker, "", 1) + prose)
                    self.commit("docs: add prose and regenerate")
                    self.write(path, new.replace(marker, "", 1) + "Kept line.\n" + prose)
                    base = self.commit("docs: later work")
                    self.write(path, new + "Kept line.\n" + prose)
                    repair = self.commit("docs: repair only")
                    self.assertEqual(run_gate(self.repo, base, repair).returncode, 0)
                    self.write(path, old + "Kept line.\n" + own)
                    head = self.commit("docs: repair the page and undo the prose")
                    result = run_gate(self.repo, base, head)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("reverse-hunk", result.stdout)
                    self.assertIn("First sentence.", result.stdout)

    def test_old_page_that_restores_deleted_prose_is_caught(self) -> None:
        """An old page put back is a loss when prose the target deleted returns."""
        begin = (
            "<!-- hardware-needs:begin (generated by scripts/docs/generate-hardware-reports.py) -->"
        )
        needs = f"# Hardware\n\n{begin}\n{{rows}}\n<!-- hardware-needs:end -->\n\nProse.\n"
        old_rows, new_rows = "| old-a |\n| old-b |", "| new-a |\n| new-b |"
        wrong = "Wrong sentence one.\nWrong sentence two.\nWrong sentence three.\n"
        pages = {
            "docs/credits.md": (
                credits_page("1 entries. By kind: code 1.", old_rows),
                credits_page("2 entries. By kind: code 2.", new_rows),
            ),
            "docs/usage/hardware-we-need.md": (
                needs.format(rows=old_rows),
                needs.format(rows=new_rows),
            ),
        }
        for number, (path, (old, new)) in enumerate(pages.items()):
            for name, prose, steps, expected in (
                ("one-commit", wrong, (new,), 1),
                ("two-commits", wrong, (old, new), 1),
                ("rows-only", "", (new,), 0),
            ):
                with self.subTest(path=path, shape=name):
                    git(self.repo, "checkout", "-q", "--orphan", f"{name}-{number}")
                    self.write(path, old + prose)
                    self.commit("docs: seed the page")
                    for text in steps:
                        self.write(path, text)
                        base = self.commit("docs: drop wrong prose, regenerate")
                    self.write(path, old + prose)
                    head = self.commit("docs: ship the old page")
                    result = run_gate(self.repo, base, head)
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                    self.assertEqual("rewind" in result.stdout, bool(expected), result.stdout)

    def test_generated_rows_count_beside_undone_prose_only(self) -> None:
        """Rows complete the evidence of an undone prose line, never replace it."""
        one, two = "1 entries. By kind: code 1.", "2 entries. By kind: code 2."
        old, new = (
            "| generated-old-a |\n| generated-old-b |",
            "| generated-new-a |\n| generated-new-b |",
        )
        for name, before, after, expected in (
            ("one prose line", "Kept.\n", "Kept.\nAdded sentence.\n", 1),
            ("two for one", "Kept.\nOld sentence.\n", "Kept.\nAdded one.\nAdded two.\n", 1),
            ("rows only", "Kept.\n", "Kept.\n", 0),
        ):
            with self.subTest(shape=name):
                git(self.repo, "checkout", "-q", "--orphan", name.replace(" ", "-"))
                self.write("docs/credits.md", credits_page(one, old, before))
                self.commit("docs: seed the credits page")
                self.write("docs/credits.md", credits_page(two, new, after))
                self.commit("docs: edit and regenerate")
                self.write("docs/credits.md", credits_page(two, new, "Later line.\n" + after))
                base = self.commit("docs: later work")
                own = "Later line.\nAn own sentence.\n"
                self.write("docs/credits.md", credits_page(one, old, own + before))
                head = self.commit("docs: put the old text back")
                result = run_gate(self.repo, base, head)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                self.assertNotIn("generated-new-a", result.stdout)

    def test_row_removed_on_a_malformed_page_does_not_excuse_prose(self) -> None:
        """Removing a rendered row is no intent to drop the same text in prose."""
        shared = "| Shared line text |"
        page = credits_page("1 entries. By kind: code 1.", shared, f"Prose.\n\n{shared}\n")
        self.write("docs/credits.md", "".join(page.rsplit("<!-- credits:end -->\n", 1)))
        start = self.commit("docs: seed a broken page")
        self.write("docs/credits.md", page + "Target line.\n")
        base = self.commit("docs: repair the page on the target")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        other = credits_page("1 entries. By kind: code 1.", "| other |", f"Prose.\n\n{shared}\n")
        self.write("docs/credits.md", other)
        self.commit("docs: repair and regenerate")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("docs/credits.md", other.replace(shared + "\n", "Target line.\n"))
        head = self.commit("merge master into feature")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Shared line text", result.stdout)

    def test_marker_repair_with_regenerated_old_rows_is_clean(self) -> None:
        """Restoring only a marker and regenerated rows is not a prose reversal."""
        old = credits_page("1 entries. By kind: code 1.", "| old-a |\n| old-b |")
        broken_new = credits_page("2 entries. By kind: code 2.", "| new-a |\n| new-b |").replace(
            "<!-- credits:end -->\n", "", 1
        )
        self.write("docs/credits.md", old)
        self.commit("docs: seed the credits page")
        self.write("docs/credits.md", broken_new)
        base = self.commit("docs: regenerate rows and break the end marker")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("docs/credits.md", old)
        head = self.commit("docs: restore the marker and old rows")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_generated_row_that_was_once_prose_is_not_lost_prose(self) -> None:
        """A prose line moved inside a block is a row change at the merge endpoint."""
        old = credits_page(
            "1 entries. By kind: code 1.", "| old-a |\n| old-b |", "Original prose.\n"
        )
        added = credits_page(
            "2 entries. By kind: code 2.",
            "| new-a |\n| new-b |",
            "Original prose.\nMoved generated sentence.\n",
        )
        moved = credits_page(
            "2 entries. By kind: code 2.",
            "| new-a |\n| new-b |\nMoved generated sentence.",
            "Original prose.\n",
        )
        self.write("docs/credits.md", old)
        self.commit("docs: seed the credits page")
        self.write("docs/credits.md", added)
        self.commit("docs: add prose and regenerate")
        self.write("docs/credits.md", moved)
        base = self.commit("docs: move the sentence into the generated rows")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write(
            "docs/credits.md",
            credits_page(
                "1 entries. By kind: code 1.",
                "| old-a |\n| old-b |",
                "Original prose.\nUnrelated handwritten sentence.\n",
            ),
        )
        head = self.commit("docs: regenerate old rows and add new prose")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clean", result.stdout)

    def test_moved_generated_row_does_not_hide_remaining_lost_prose(self) -> None:
        """The fallback still reports the historical prose that stayed handwritten."""
        old = credits_page(
            "1 entries. By kind: code 1.", "| old-a |\n| old-b |", "Original prose.\n"
        )
        added = credits_page(
            "2 entries. By kind: code 2.",
            "| new-a |\n| new-b |",
            "Original prose.\nMoved generated sentence.\nRemaining handwritten sentence.\n",
        )
        moved = credits_page(
            "2 entries. By kind: code 2.",
            "| new-a |\n| new-b |\nMoved generated sentence.",
            "Original prose.\nRemaining handwritten sentence.\n",
        )
        self.write("docs/credits.md", old)
        self.commit("docs: seed the credits page")
        self.write("docs/credits.md", added)
        self.commit("docs: add prose and regenerate")
        self.write("docs/credits.md", moved)
        base = self.commit("docs: move one sentence into the generated rows")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write(
            "docs/credits.md",
            credits_page(
                "1 entries. By kind: code 1.",
                "| old-a |\n| old-b |",
                "Original prose.\nUnrelated handwritten sentence.\n",
            ),
        )
        head = self.commit("docs: regenerate old rows and drop the remaining prose")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("reverse-hunk", result.stdout)
        self.assertIn("Remaining handwritten sentence.", result.stdout)
        self.assertNotIn("Moved generated sentence.", result.stdout)

    def test_prose_mentioning_an_end_marker_is_still_evidence(self) -> None:
        """A handwritten line quoting an end marker remains prose evidence."""
        marker_line = "Use `<!-- credits:end -->` to close the block."
        old = credits_page(
            "1 entries. By kind: code 1.",
            "| row-zero |",
            "Original prose.\n",
        )
        self.write("docs/credits.md", old)
        self.commit("docs: seed the credits page")
        self.write(
            "docs/credits.md",
            credits_page(
                "1 entries. By kind: code 1.",
                "| row-zero |",
                f"Original prose.\n{marker_line}\n",
            ),
        )
        base = self.commit("docs: add prose that quotes the end marker")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        self.write("docs/credits.md", old)
        head = self.commit("docs: restore the page without the quote")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("rewind", result.stdout)

    def test_nested_hardware_marker_while_open_fails_closed(self) -> None:
        """A second start inside the hardware page's open first block is malformed."""
        self.write("README.md", "# fixture\n")
        base = self.commit("docs: seed the fixture")
        git(self.repo, "checkout", "-q", "-b", "feature", base)
        begin = (
            "<!-- hardware-needs:begin "
            "(generated by scripts/docs/generate-hardware-reports.py) -->"
        )
        self.write(
            "docs/usage/hardware-we-need.md",
            f"# Hardware\n\n{begin}\n| row-one |\n{begin}\n| row-two |\n"
            "<!-- hardware-needs:end -->\n",
        )
        head = self.commit("docs: add nested hardware markers")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("nested generated block", result.stdout + result.stderr)

    def test_recovery_leaves_prose_and_second_tables_checked(self) -> None:
        """Only the rendered-looking run next to a lone marker is exempt."""
        ranges = runpy.run_path(str(GATE))["generated_block_ranges"]
        start, end = "<!-- credits:table code -->", "<!-- credits:end -->"
        summary = "3 entries. By kind: code 3."
        for name, lines, expected in (
            ("prose follows", [start, "| a |", "| b |", "Prose."], [(2, 3)]),
            ("second table", [start, "", "| a |", "", "| hand |"], [(2, 3)]),
            ("prose first", [start, "Prose.", "| hand |"], [(2, 1)]),
            ("summary then table", [start, summary, "", "| hand |"], [(2, 2)]),
            ("no unknown licence", [start, summary, "", "Every entry states a licence."], [(2, 4)]),
            ("stray end", ["| hand |", "", "| a |", "| b |", end], [(3, 4)]),
            ("nested", [start, "| a |", start, "| b |", end], [(2, 2), (4, 4)]),
            ("foreign end", [start, "| a |", "<!--credits:end-->", "Prose."], [(2, 2)]),
        ):
            with self.subTest(name=name):
                text = "\n".join(lines)
                self.assertEqual(ranges(text, "docs/credits.md", recover=True), expected)
                with self.assertRaises(RuntimeError):
                    ranges(text, "docs/credits.md")

    def test_markers_are_found_as_the_renderers_find_them(self) -> None:
        """Compare the guard's blocks with the text each renderer replaces."""
        ranges = runpy.run_path(str(GATE))["generated_block_ranges"]
        credits, needs = "docs/credits.md", "docs/usage/hardware-we-need.md"
        table, end = "<!-- credits:table code -->", "<!-- credits:end -->"
        begin = (
            "<!-- hardware-needs:begin (generated by scripts/docs/generate-hardware-reports.py) -->"
        )
        needs_end = "<!-- hardware-needs:end -->"
        for path, lines, expected in (
            (credits, [table + " ", "x", end], None),
            (credits, [table + "\t", "x", end], None),
            (credits, [table + "\u00a0", "x", end], None),
            (credits, [table, "x", "<!--credits:end-->", "y", end], None),
            (credits, ["  - " + table, "x", "  " + end + "  "], [(2, 2)]),
            (credits, [table + "\r", "x\r", end + "\r"], [(2, 2)]),
            (credits, [table, "x", end + " tail", "y"], [(2, 2)]),
            (credits, ["Prose.", "<!--credits:end-->"], None),
            (credits, ["Text about " + end + " here."], []),
            (needs, [begin + " tail", "x", needs_end], [(2, 2)]),
            (needs, [begin, "x", needs_end, begin, "y", needs_end], None),
            (needs, [begin.replace("generated", "written"), "x", needs_end], None),
            ("docs/other.md", [table, "x"], []),
        ):
            with self.subTest(path=path, lines=lines):
                text = "\n".join(lines)
                if expected is None:
                    with self.assertRaises(RuntimeError):
                        ranges(text, path)
                else:
                    self.assertEqual(ranges(text, path), expected)

    def test_rows_regenerated_before_the_target_broke_are_no_loss(self) -> None:
        """The branch that repairs the page is not blamed for its own rows."""
        page = credits_page("1 entries. By kind: code 1.", "| row-zero |")
        self.write("docs/credits.md", page)
        start = self.commit("docs: seed the credits page")
        self.write("docs/credits.md", "".join(page.rsplit("<!-- credits:end -->\n", 1)))
        base = self.commit("docs: break the credits page")
        git(self.repo, "checkout", "-q", "-b", "feature", start)
        fresh = page.replace("| row-zero |", "| row-new |")
        self.write("docs/credits.md", fresh)
        self.commit("docs: regenerate")
        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write("docs/credits.md", fresh)
        head = self.commit("merge master into feature and repair")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("removes no target work.", result.stdout)

    def test_each_side_of_a_diff_uses_the_blocks_of_its_own_version(self) -> None:
        """Line numbers move with a block, so one version cannot serve both sides."""
        end = "<!-- credits:end -->\n"
        above, below = "".join(f"Above {n}.\n" for n in range(9)), "Below 1.\nBelow 2.\n"
        rows = "\n".join(f"| old-{n} |" for n in range(6))
        small = credits_page("1 entries. By kind: code 1.", rows).replace(end + "\n", end)
        self.write("docs/credits.md", small.replace("# Credits\n", "# Credits\n" + above))
        first = self.commit("docs: seed the credits page")
        self.write("docs/credits.md", small.replace("old-", "new-"))
        second = self.commit("docs: remove the text above the block")
        self.write("docs/credits.md", small.replace("old-", "third-") + below)
        third = self.commit("docs: add text below the block")

        gate = runpy.run_path(str(GATE))
        with mock.patch.dict(os.environ, git_env(), clear=True):
            repo = gate["Repo"](self.repo)
            for before, after, gained, lost in (
                (first, second, "", above),
                (second, first, above, ""),
                (first, third, below, above),
                (third, first, above, below),
            ):
                with self.subTest(before=before, after=after):
                    added, removed = gate["diff_pair"](repo, before, after, skip_generated=True)
                    self.assertEqual(sorted(added.get("docs/credits.md", {})), gained.splitlines())
                    self.assertEqual(sorted(removed.get("docs/credits.md", {})), lost.splitlines())
            history = gate["commit_diffs"](repo, third, "docs/credits.md", 3)
            self.assertEqual(
                [sorted(added) for _, added, _ in history][:2], [below.splitlines(), []]
            )
            self.assertEqual(
                [sorted(removed) for _, _, removed in history][:2], [[], above.splitlines()]
            )

    def test_generated_block_mismatched_end_marker_fails_closed(self) -> None:
        """An end marker must name the block its start marker opened."""
        page = """# Credits

<!-- credits:table summary -->
1 entries. By kind: code 1.
<!-- hardware-we-need:end -->

Hand-written prose.
"""
        self.write("docs/credits.md", page)
        self.write("README.md", "# fixture\n")
        base = self.commit("docs: seed the mismatched credits page")

        self.write("docs/credits.md", page + "Extra prose.\n")
        head = self.commit("docs: add a line")

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("does not match", result.stdout)
        self.assertNotIn("clean", result.stdout)

    def test_generated_marker_edit_is_not_exempt(self) -> None:
        """Editing a marker line keeps it a marker but is still a removal."""
        seed = credits_page("1 entries. By kind: code 1.", "| row-zero |")
        self.write("docs/credits.md", seed)
        self.write("README.md", "# fixture\n")
        start = self.commit("docs: seed the credits page")

        self.write(
            "docs/credits.md",
            credits_page("2 entries. By kind: code 2.", "| row-zero |\n| row-master |"),
        )
        base = self.commit("docs: add the master credit")

        git(self.repo, "checkout", "-q", "-b", "feature", start)
        self.write(
            "docs/credits.md",
            credits_page("1 entries. By kind: code 1.", "| row-zero |\n| row-branch |"),
        )
        self.commit("docs: add the branch credit")

        git(self.repo, "merge", "--no-commit", "--no-ff", base, check=False)
        self.write(
            "docs/credits.md",
            credits_page(
                "3 entries. By kind: code 3.",
                "| row-zero |\n| row-branch |\n| row-master |",
            ).replace(
                "<!-- credits:table summary -->",
                "<!-- credits:table summary-renamed -->",
            ),
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "merge master into feature")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()

        result = run_gate(self.repo, base, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("dropped", result.stdout)
        self.assertNotIn("clean", result.stdout)

    def test_excluded_separator_lines_advance_positions(self) -> None:
        """A removed `---` separator must still advance the old-line counter."""
        gate_module = runpy.run_path(str(GATE))
        seen: list[tuple[str, int]] = []
        diff = (
            "diff --git a/docs/credits.md b/docs/credits.md\n"
            "--- a/docs/credits.md\n"
            "+++ b/docs/credits.md\n"
            "@@ -10,3 +10,1 @@\n"
            "----\n"
            "----\n"
            "-removed prose\n"
            "+new line\n"
        )
        gate_module["parse_diff"](
            diff, lambda path, side, line_number: seen.append((side, line_number))
        )
        self.assertEqual(
            seen,
            [("old", 10), ("old", 11), ("old", 12), ("new", 10)],
        )

    def test_deleted_file_header_is_not_added_content(self) -> None:
        """A deletion's `+++ /dev/null` header must not become an added row."""
        gate_module = runpy.run_path(str(GATE))
        diff = (
            "diff --git a/docs/gone.md b/docs/gone.md\n"
            "deleted file mode 100644\n"
            "index 1111111..0000000\n"
            "--- a/docs/gone.md\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-line one\n"
            "-line two\n"
        )
        added, removed = gate_module["parse_diff"](diff)
        self.assertEqual(added, {})
        self.assertEqual(dict(removed["docs/gone.md"]), {"line one": 1, "line two": 1})

    def test_commit_diffs_filters_generated_rows(self) -> None:
        """Historical commit bags exclude marker-block rows but keep prose."""
        self.write(
            "docs/credits.md",
            credits_page("1 entries. By kind: code 1.", "| row-zero |"),
        )
        self.commit("docs: seed the credits table")
        self.write(
            "docs/credits.md",
            credits_page(
                "2 entries. By kind: code 2.",
                "| row-master |",
                "Master prose added.\n",
            ),
        )
        head = self.commit("docs: update the credits table")

        gate_module = runpy.run_path(str(GATE))
        repo = gate_module["Repo"](self.repo)
        with mock.patch.dict(os.environ, git_env(), clear=True):
            bags = gate_module["commit_diffs"](repo, "master", "docs/credits.md", 10)
        added = next(added for sha, added, _removed in bags if sha == head)
        self.assertNotIn("| row-master |", added)
        self.assertIn("Master prose added.", added)

    def test_reverse_hunk_survives_generated_row_filtering(self) -> None:
        """A later merge can undo a commit that changed prose and generated rows."""
        self.write(
            "docs/credits.md",
            credits_page(
                "1 entries. By kind: code 1.",
                "| row-zero |",
                "Seed prose one.\nSeed prose two.\n",
            ),
        )
        seed = self.commit("docs: seed the credits table")
        self.write(
            "docs/credits.md",
            credits_page(
                "2 entries. By kind: code 2.",
                "| row-master |",
                "Master prose one.\nMaster prose two.\n",
            ),
        )
        target = self.commit("docs: add prose and a generated row")

        git(self.repo, "checkout", "-q", "-b", "feature", target)
        self.write(
            "docs/credits.md",
            credits_page(
                "2 entries. By kind: code 2.",
                "| row-master |",
                "Master prose one.\nMaster prose two.\nFeature prose three.\n",
            ),
        )
        self.commit("chore: feature marker")

        git(self.repo, "checkout", "-q", "-b", "rollback", seed)
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", "rollback", check=False)
        self.write(
            "docs/credits.md",
            credits_page(
                "1 entries. By kind: code 1.",
                "| row-zero |",
                "Seed prose one.\nSeed prose two.\nFeature prose three.\n",
            ),
        )
        git(self.repo, "add", "-A")
        head = self.commit("merge rollback into feature")

        result = run_gate(self.repo, target, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("reverse-hunk", result.stdout)
        self.assertIn(target[:9], result.stdout, "the report must name the undone commit")

    def test_reverse_hunk_survives_lines_moved_into_generated_block(self) -> None:
        """Prose a target commit added stays protected after some of it moves into a block."""
        seed_prose = "Seed prose one stays.\nSeed prose two stays.\n"
        four = (
            "Alpha handwritten line.\nBravo handwritten line.\n"
            "Papa handwritten line.\nQuebec handwritten line.\n"
        )
        moved_rows = "| row-zero |\nAlpha handwritten line.\nBravo handwritten line."
        self.write(
            "docs/credits.md",
            credits_page("1 entries. By kind: code 1.", "| row-zero |", seed_prose),
        )
        seed = self.commit("docs: seed the credits table")
        self.write(
            "docs/credits.md",
            credits_page("1 entries. By kind: code 1.", "| row-zero |", seed_prose + four),
        )
        target = self.commit("docs: add four prose lines")
        self.write(
            "docs/credits.md",
            credits_page(
                "3 entries. By kind: code 3.",
                moved_rows,
                seed_prose + "Papa handwritten line.\nQuebec handwritten line.\n",
            ),
        )
        moved = self.commit("docs: move two lines into the generated block")

        git(self.repo, "checkout", "-q", "-b", "feature", moved)
        self.write("README.md", "# fixture\n")
        self.commit("chore: feature marker")
        git(self.repo, "checkout", "-q", "-b", "rollback", seed)
        git(self.repo, "checkout", "-q", "feature")
        git(self.repo, "merge", "--no-commit", "--no-ff", "rollback", check=False)
        self.write(
            "docs/credits.md",
            credits_page("3 entries. By kind: code 3.", moved_rows, seed_prose),
        )
        git(self.repo, "add", "-A")
        head = self.commit("merge rollback into feature")

        result = run_gate(self.repo, moved, head)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("reverse-hunk", result.stdout)
        self.assertIn(target[:9], result.stdout)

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
