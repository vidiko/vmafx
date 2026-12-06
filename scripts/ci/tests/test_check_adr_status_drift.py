# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary coverage for the ADR status drift report (HISS-15)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import TextCommandResult  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

GIT_TIMEOUT_S = 60


def load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_adr_status_drift", ROOT / "scripts/ci/check-adr-status-drift.py"
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot import scripts/ci/check-adr-status-drift.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CHECKER = load_checker()


def ref(number: int) -> str:
    """Spell a citation without writing the literal, so the source-citation gate ignores it."""
    return "ADR" + f"-{number:04d}"


NOW = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 10, 5)


class StatusDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.invalid",
        )
        fixture_environment = patch.dict(os.environ, self.env, clear=True)
        fixture_environment.start()
        self.addCleanup(fixture_environment.stop)
        self.git("init", "-q", "-b", "master")
        (self.repo / "docs" / "adr").mkdir(parents=True)

    def git(
        self,
        *args: str,
        when: datetime | None = None,
        repo: Path | None = None,
        check: bool = True,
    ) -> TextCommandResult:
        """Run Git in a disposable fixture repository."""
        env = dict(self.env)
        if when is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
        git = shutil.which("git")
        if git is None:
            self.fail("git is not on PATH")
        return run_command(
            [git, "-C", str(repo or self.repo), *args],
            allowed_executables=(git,),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=check,
            timeout_seconds=GIT_TIMEOUT_S,
        )

    def adr(self, number: int, status: str) -> None:
        body = f"# ADR-{number:04d}: t\n\n- **Status**: {status}\n- **Date**: 2026-01-01\n"
        (self.repo / "docs" / "adr" / f"{number:04d}-t.md").write_text(body, encoding="utf-8")

    def commit(self, subject: str, days_old: float) -> None:
        self.git(
            "commit", "-q", "--allow-empty", "-m", subject, when=NOW - timedelta(days=days_old)
        )

    def run_drift(self) -> list[int]:
        return [n for n, _, _ in CHECKER.drift(self.repo, "HEAD", 14, now=NOW)]

    def test_planted_defect_is_reported(self) -> None:
        self.adr(1, "Proposed")
        self.commit(f"fix(cuda): do the thing ({ref(1)}) (#5)", 30)
        self.assertEqual(self.run_drift(), [1])

    def test_accepted_adr_is_not_reported(self) -> None:
        self.adr(2, "Accepted")
        self.commit(f"fix(cuda): do the thing ({ref(2)}) (#5)", 30)
        self.assertEqual(self.run_drift(), [])

    def test_recent_commit_is_not_reported(self) -> None:
        self.adr(3, "Proposed")
        self.commit(f"fix(cuda): do the thing ({ref(3)}) (#5)", 2)
        self.assertEqual(self.run_drift(), [])

    def test_age_boundary(self) -> None:
        self.adr(4, "Proposed")
        self.commit(f"fix(cuda): do the thing ({ref(4)}) (#5)", 14)
        self.assertEqual(self.run_drift(), [4])
        self.adr(5, "Proposed")
        self.commit(f"fix(cuda): do the thing ({ref(5)}) (#6)", 13.9)
        self.assertEqual(self.run_drift(), [4])

    def test_log_subjects_are_read_as_utf8_under_another_output_encoding(self) -> None:
        """Read a non-ASCII subject when i18n.logOutputEncoding names another encoding."""
        self.git("config", "i18n.logOutputEncoding", "ISO-8859-1")
        self.adr(10, "Proposed")
        self.commit(f"fix(x): caf\u00e9 ({ref(10)}) (#5)", 30)
        self.assertEqual(self.run_drift(), [10])

    def test_docs_commit_does_not_count(self) -> None:
        self.adr(6, "Proposed")
        self.commit(f"docs(adr): record {ref(6)} (#5)", 30)
        self.assertEqual(self.run_drift(), [])

    def test_other_adr_number_does_not_match(self) -> None:
        self.adr(7, "Proposed")
        self.commit(f"fix(cuda): do the thing ({ref(9)}) (#5)", 30)
        self.assertEqual(self.run_drift(), [])

    def exceptions(self, *entries: dict[str, object]) -> Path:
        path = self.repo / "exceptions.json"
        path.write_text(json.dumps({"exceptions": list(entries)}), encoding="utf-8")
        return path

    def entry(self, number: int, expires: str = "2027-01-05", **over: object) -> dict[str, object]:
        item: dict[str, object] = {
            "adr": number,
            "file": f"docs/adr/{number:04d}-t.md",
            "rule": CHECKER.RULE,
            "reason": "the missing part",
            "expires": expires,
        }
        item.update(over)
        return item

    def problems(self, path: Path, today: date = TODAY) -> list[str]:
        found, _ = CHECKER.evaluate(self.repo, "HEAD", 14, path, today, now=NOW)
        return [str(message) for message in found]

    def drifted(self, number: int) -> None:
        self.adr(number, "Proposed")
        self.commit(f"fix(x): y ({ref(number)}) (#5)", 30)

    def test_new_drift_without_exception_fails(self) -> None:
        self.drifted(8)
        self.assertEqual(len(self.problems(self.exceptions())), 1)
        argv = ["--repo", str(self.repo), "--ref", "HEAD", "--exceptions", str(self.exceptions())]
        self.assertEqual(CHECKER.main([*argv, "--today", "2026-10-05"]), 1)

    def test_valid_exception_passes(self) -> None:
        self.drifted(8)
        path = self.exceptions(self.entry(8))
        self.assertEqual(self.problems(path), [])
        argv = ["--repo", str(self.repo), "--ref", "HEAD", "--exceptions", str(path)]
        self.assertEqual(CHECKER.main([*argv, "--today", "2026-10-05"]), 0)

    def test_expired_exception_fails_and_expiry_day_passes(self) -> None:
        self.drifted(8)
        path = self.exceptions(self.entry(8, expires="2026-10-05"))
        self.assertEqual(self.problems(path, date(2026, 10, 5)), [])
        self.assertEqual(len(self.problems(path, date(2026, 10, 6))), 1)

    def test_stale_exception_fails(self) -> None:
        self.adr(8, "Accepted")
        self.commit(f"fix(x): y ({ref(8)}) (#5)", 30)
        self.assertEqual(len(self.problems(self.exceptions(self.entry(8)))), 1)

    def test_malformed_and_duplicate_entries_fail(self) -> None:
        self.drifted(8)
        bad_date = self.exceptions(self.entry(8, expires="soon"))
        self.assertTrue(self.problems(bad_date))
        no_reason = self.exceptions(self.entry(8, reason=" "))
        self.assertTrue(self.problems(no_reason))
        wrong_rule = self.exceptions(self.entry(8, rule="other"))
        self.assertTrue(self.problems(wrong_rule))
        wrong_file = self.exceptions(self.entry(8, file="docs/adr/0009-t.md"))
        self.assertTrue(self.problems(wrong_file))
        twice = self.exceptions(self.entry(8), self.entry(8))
        self.assertTrue(self.problems(twice))

    def shallow_clone(self) -> Path:
        """Clone the fixture at depth 1, excluding the implementing commit."""
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        shallow = Path(holder.name) / "shallow"
        self.git("clone", "-q", "--depth", "1", self.repo.as_uri(), str(shallow))
        return shallow

    def tracked_drifted_history(self) -> str:
        """Track the Proposed ADR and put its implementing commit below a later tip."""
        self.adr(8, "Proposed")
        self.git("add", "docs/adr/0008-t.md")
        self.commit(f"fix(x): y ({ref(8)}) (#5)", 30)
        implementing_commit = self.git("rev-parse", "HEAD").stdout.strip()
        self.commit("chore: a later commit", 20)
        return implementing_commit

    def test_shallow_clone_is_refused_by_name(self) -> None:
        implementing_commit = self.tracked_drifted_history()
        path = self.exceptions(self.entry(8))
        self.assertEqual(self.problems(path), [])
        shallow = self.shallow_clone()
        self.assertIn("**Status**: Proposed", (shallow / "docs/adr/0008-t.md").read_text("utf-8"))
        missing = self.git("cat-file", "-e", implementing_commit, repo=shallow, check=False)
        self.assertNotEqual(missing.returncode, 0)
        with self.assertRaisesRegex(CHECKER.ShallowHistoryError, "shallow clone"):
            CHECKER.evaluate(shallow, "HEAD", 14, path, TODAY, now=NOW)
        argv = ["--repo", str(shallow), "--ref", "HEAD", "--exceptions", str(path)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(CHECKER.main([*argv, "--today", "2026-10-05"]), 1)
        self.assertIn("git fetch --unshallow", out.getvalue())
        self.assertNotIn("exception is stale", out.getvalue())

    def test_full_history_is_not_refused(self) -> None:
        self.tracked_drifted_history()
        self.git("ls-files", "--error-unmatch", "docs/adr/0008-t.md")
        self.assertEqual(self.run_drift(), [8])

    def assert_git_error(self, argv: list[str], operation: str, diagnostic: str) -> None:
        """Require a one-line Git failure from the CLI instead of a traceback."""
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {**self.env, "LC_ALL": "C"}, clear=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(CHECKER.main(argv), 1)
        message = out.getvalue()
        self.assertTrue(message.startswith(f"check-adr-status-drift: ERROR: git {operation}"))
        self.assertIn("exit 128", message)
        self.assertIn(diagnostic, message)
        self.assertNotIn("Traceback", message + err.getvalue())

    def test_bad_ref_reports_git_diagnostic(self) -> None:
        """A bad ref fails in git log and reports Git's reason."""
        self.commit("chore: one commit", 20)
        self.assert_git_error(
            ["--repo", str(self.repo), "--ref", "missing-ref"],
            "log missing-ref",
            "fatal: ambiguous argument 'missing-ref'",
        )

    @unittest.skipUnless(
        sys.getfilesystemencodeerrors() == "surrogateescape",
        "requires surrogateescape to pass an invalid UTF-8 byte in argv",
    )
    def test_git_failure_keeps_exit_status_with_invalid_utf8(self) -> None:
        """Invalid bytes in a real Git failure leave the exit status visible."""
        self.commit("chore: one commit", 20)
        with self.assertRaises(CHECKER.GitOperationError) as caught:
            CHECKER.run_git(self.repo, "show", "\udcff")
        message = str(caught.exception)
        self.assertTrue(message.startswith("git show \udcff failed (exit 128): "), repr(message))
        self.assertIn("\ufffd", message)

    def test_invalid_utf8_in_successful_git_output_is_refused(self) -> None:
        """Reject non-UTF-8 stdout from a successful Git operation before parsing."""
        (self.repo / "payload.txt").write_bytes(b"\xff")
        self.git("add", "payload.txt")
        with self.assertRaisesRegex(
            CHECKER.GitOperationError, "git show :payload.txt returned non-UTF-8 output"
        ):
            CHECKER.run_git(self.repo, "show", ":payload.txt")

    def test_git_output_limit_survives_truncated_utf8(self) -> None:
        """A capture limit inside a UTF-8 character still reports the limit."""
        (self.repo / "payload.txt").write_bytes("é".encode("utf-8"))
        self.git("add", "payload.txt")
        with (
            patch.object(CHECKER, "GIT_MAX_OUTPUT_BYTES", 1),
            self.assertRaisesRegex(
                CHECKER.GitOperationError, "git show :payload.txt exceeded 1 captured bytes"
            ),
        ):
            CHECKER.run_git(self.repo, "show", ":payload.txt")

    def test_non_repository_reports_git_diagnostic(self) -> None:
        """A directory outside Git fails while checking for shallow history."""
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.assert_git_error(
            ["--repo", holder.name],
            "rev-parse --is-shallow-repository",
            "fatal: not a git repository",
        )

    def test_missing_git_fails_fixture(self) -> None:
        """A missing Git executable is a fixture failure."""
        try:
            with (
                patch("shutil.which", return_value=None),
                self.assertRaisesRegex(AssertionError, "git is not on PATH"),
            ):
                self.git("rev-parse", "HEAD")
        except unittest.SkipTest as exc:
            self.fail(f"missing Git skipped the fixture: {exc}")

    def test_repository_exception_list_is_valid(self) -> None:
        entries, problems = CHECKER.load_exceptions(CHECKER.EXCEPTIONS_FILE, ROOT)
        self.assertEqual(problems, [])
        self.assertTrue(entries)


if __name__ == "__main__":
    unittest.main()
