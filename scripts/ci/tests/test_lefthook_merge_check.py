# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The pre-push merge-check job of lefthook.yml.

The job reads the refs git pushes from standard input and runs the pinned engine's
merge-check over each updated range. The engine judges the merges; these tests hold the
job's own part: which ranges it hands over, and that a refusal reaches git.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]  # hook environments omit PyYAML stubs

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import run  # noqa: E402

OLD = "1" * 40
NEW = "2" * 40
BAD = "3" * 40
ZERO = "0" * 40
REF_LIMIT = 64
# Records its arguments and refuses a range that ends in BAD, as the engine would.
FAKE_ENGINE = f"""echo "$*" >> engine.log
case "$*" in
  *..{BAD}) echo "[FAIL] merge dropped first-parent changes" >&2; exit 1 ;;
esac
"""


def job() -> dict[str, object]:
    """Return the merge-check job as lefthook.yml declares it."""
    config = yaml.safe_load((ROOT / "lefthook.yml").read_text(encoding="utf-8"))
    declared: dict[str, object] = config["pre-push"]["commands"]["merge-check"]
    return declared


def ref(old: str, new: str, name: str = "topic") -> str:
    """Return one line of git's pre-push protocol."""
    return f"refs/heads/{name} {new} refs/heads/{name} {old}\n"


class MergeCheckJobTests(unittest.TestCase):
    """Run the declared command line against a stand-in engine."""

    def push(self, refs: str) -> tuple[int, list[str], str]:
        """Feed refs to the job; return its exit code, the engine calls and stderr."""
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp) / ".config" / "lefthook" / "engine.sh"
            launcher.parent.mkdir(parents=True)
            launcher.write_text(FAKE_ENGINE, encoding="utf-8", newline="\n")
            done = run(
                ["sh", "-c", str(job()["run"])],
                allowed_executables=("sh",),
                cwd=Path(tmp),
                input_data=refs,
                capture_output=True,
                text=True,
                check=False,
                timeout_seconds=60,
            )
            log = Path(tmp) / "engine.log"
            calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return done.returncode, calls, done.stderr

    def test_job_reads_the_pushed_refs(self) -> None:
        """Without use_stdin lefthook hands the job no refs and nothing is checked."""
        self.assertIs(job()["use_stdin"], True)
        self.assertNotIn('"', str(job()["run"]))
        self.assertNotIn("\n", str(job()["run"]))

    def test_lefthook_cannot_skip_the_job_for_want_of_files(self) -> None:
        """A merge that took master whole leaves no file differing from origin/HEAD.

        Lefthook skips a pre-push command in that state unless its run line names a
        file template that is not empty.
        """
        listed = run(
            str(job()["files"]).split(),
            allowed_executables=("git",),
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=60,
        )
        self.assertEqual(listed.stdout.split(), ["lefthook.yml"])
        self.assertTrue(str(job()["run"]).startswith(": {files}; "))

    def test_updated_branch_is_checked_over_its_pushed_range(self) -> None:
        """The range runs from the remote tip to the pushed tip."""
        code, calls, _ = self.push(ref(OLD, NEW))
        self.assertEqual((code, calls), (0, [f"merge-check --range={OLD}..{NEW}"]))

    def test_refused_range_fails_the_push(self) -> None:
        """A refusal is the job's exit code, also when a later ref would pass."""
        code, calls, err = self.push(ref(OLD, BAD) + ref(OLD, NEW, "other"))
        self.assertEqual(code, 1)
        self.assertEqual(calls, [f"merge-check --range={OLD}..{BAD}"])
        self.assertIn("dropped first-parent changes", err)

    def test_second_ref_is_checked_too(self) -> None:
        """A clean first ref does not hide a bad second one."""
        code, calls, _ = self.push(ref(OLD, NEW) + ref(OLD, BAD, "other"))
        self.assertEqual((code, len(calls)), (1, 2))

    def test_new_and_deleted_branches_are_skipped_aloud(self) -> None:
        """Neither has a range on standard input; the job says that it checked nothing."""
        for refs in (ref(ZERO, NEW), ref(OLD, ZERO), ""):
            with self.subTest(refs=refs):
                code, calls, err = self.push(refs)
                self.assertEqual((code, calls), (0, []))
                self.assertIn("no pushed commit range on stdin, skipping merge-check", err)

    def test_ref_limit_is_inclusive_and_fails_closed(self) -> None:
        """64 refs are checked; the 65th refuses the push instead of going unchecked."""
        code, calls, _ = self.push(ref(OLD, NEW) * REF_LIMIT)
        self.assertEqual((code, len(calls)), (0, REF_LIMIT))
        code, calls, err = self.push(ref(OLD, NEW) * (REF_LIMIT + 1))
        self.assertEqual((code, len(calls)), (1, REF_LIMIT))
        self.assertIn(f"pushed refs exceed limit {REF_LIMIT}", err)


if __name__ == "__main__":
    unittest.main()
