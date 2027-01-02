#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Unit tests for scripts/ci/scorecard_ci_tests_window.py (ADR-3659)."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci import scorecard_ci_tests_window as window_mod
from scripts.lib.safe_subprocess import CommandFailed, CommandResult, CommandTimedOut
from scripts.lib.safe_subprocess import run as run_command

REPO = "vidiko/vmafx"
ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
PR_3778_SHA = "c75023a1a0b3774ba838808aad4d82f79ac6eb87"
PR_3769_SHA = "fad47bc2fb49a0f98aad5dcdfd39bea7f069f161"

Row = tuple[str | None, str, str | None]

PR_3778_ROWS: tuple[Row, ...] = (
    ("coderabbitai", "COMPLETED", "NEUTRAL"),
    ("codacy-production", "QUEUED", None),
    ("sourcery-ai", "COMPLETED", "SKIPPED"),
    ("renovate", "QUEUED", None),
    ("github-actions", "COMPLETED", "FAILURE"),
    ("github-actions", "COMPLETED", "FAILURE"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "FAILURE"),
    ("github-actions", "COMPLETED", "CANCELLED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "FAILURE"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
    ("github-actions", "COMPLETED", "SKIPPED"),
)

PR_3769_ROWS: tuple[Row, ...] = (
    *(("github-actions", "COMPLETED", "SUCCESS") for _ in range(23)),
    ("github-actions", "COMPLETED", "SKIPPED"),
    *(("github-actions", "COMPLETED", "SUCCESS") for _ in range(2)),
    ("coderabbitai", "COMPLETED", "SKIPPED"),
    ("sourcery-ai", "COMPLETED", "SKIPPED"),
    ("github-advanced-security", "COMPLETED", "SUCCESS"),
)


def node(slug: str | None, status: str, conclusion: str | None) -> dict[str, object]:
    """Build one GraphQL checkSuite node fixture."""
    return {
        "app": None if slug is None else {"slug": slug},
        "status": status,
        "conclusion": conclusion,
    }


def nodes_from_rows(rows: tuple[Row, ...] | list[Row]) -> list[dict[str, object]]:
    """Build checkSuite node dicts from (slug, status, conclusion) tuples."""
    return [node(slug, status, conclusion) for slug, status, conclusion in rows]


def run_cli_with_patched_gh(side_effect: object) -> tuple[int, str]:
    """Invoke main() with patched gh path and run_command side effect."""
    argv = [
        "scorecard_ci_tests_window.py",
        "--repository",
        REPO,
        "--sha",
        PR_3778_SHA,
    ]
    buf = io.StringIO()
    with (
        mock.patch("shutil.which", return_value="/usr/bin/gh"),
        mock.patch.object(window_mod, "run_command", side_effect=side_effect),
        mock.patch.object(sys, "argv", argv),
        contextlib.redirect_stdout(buf),
    ):
        rc = window_mod.main()
    return rc, buf.getvalue()


class ScorecardCiTestsWindowTests(unittest.TestCase):
    """Positive, negative, and boundary coverage for Scorecard CI-Tests window."""

    def test_pr_3778_draft_opened_head_fails(self) -> None:
        """Measured red fixture (PR 3778 draft-opened head) fails the 30-suite check."""
        self.assertEqual(len(PR_3778_ROWS), 30)
        verdict, detail = window_mod.window_verdict(nodes_from_rows(PR_3778_ROWS))
        self.assertEqual(verdict, "fail")
        self.assertIn("30", detail)

    def test_pr_3769_ready_opened_head_passes(self) -> None:
        """Measured green fixture (PR 3769 ready-opened head) passes at suite 0."""
        self.assertEqual(len(PR_3769_ROWS), 29)
        verdict, detail = window_mod.window_verdict(nodes_from_rows(PR_3769_ROWS))
        self.assertEqual(verdict, "pass")
        self.assertIn("suite 0", detail)

    def test_window_boundary_at_index_29_and_30(self) -> None:
        """Suite 29 is inside the 30-suite window; suite 30 falls outside and fails."""
        non_test = [node("coderabbitai", "COMPLETED", "NEUTRAL") for _ in range(29)]
        at_29 = [*non_test, node("github-actions", "COMPLETED", "SUCCESS")]
        verdict_29, detail_29 = window_mod.window_verdict(at_29)
        self.assertEqual(verdict_29, "pass")
        self.assertIn("suite 29", detail_29)

        at_30 = [
            *non_test,
            node("coderabbitai", "COMPLETED", "NEUTRAL"),
            node("github-actions", "COMPLETED", "SUCCESS"),
        ]
        verdict_30, _ = window_mod.window_verdict(at_30)
        self.assertEqual(verdict_30, "fail")

    def test_draft_fix_rc1_success_at_index_22_passes(self) -> None:
        """Replacing index 22 of PR 3778 with a completed test success passes."""
        rows = list(PR_3778_ROWS)
        rows[22] = ("github-actions", "COMPLETED", "SUCCESS")
        verdict, detail = window_mod.window_verdict(nodes_from_rows(rows))
        self.assertEqual(verdict, "pass")
        self.assertIn("suite 22", detail)

    def test_pending_only_when_test_app_suite_is_open(self) -> None:
        """Open test-app suite yields pending; queued non-test bots alone yield fail."""
        with_open_test = [
            node("coderabbitai", "COMPLETED", "NEUTRAL"),
            node("github-actions", "IN_PROGRESS", None),
        ]
        verdict_open, _ = window_mod.window_verdict(with_open_test)
        self.assertEqual(verdict_open, "pending")

        bots_only = [
            node("codacy-production", "QUEUED", None),
            node("renovate", "QUEUED", None),
        ]
        verdict_bots, _ = window_mod.window_verdict(bots_only)
        self.assertEqual(verdict_bots, "fail")

    def test_is_test_matches_upstream_probe_semantics(self) -> None:
        """is_test lower-cases input text while keeping upstream pattern case."""
        self.assertTrue(window_mod.is_test("github-actions"))
        self.assertTrue(window_mod.is_test("GitHub-Actions"))
        self.assertTrue(window_mod.is_test("cirrus-ci"))
        self.assertFalse(window_mod.is_test("coderabbitai"))
        self.assertFalse(window_mod.is_test("github-advanced-security"))
        self.assertFalse(window_mod.is_test(None))
        self.assertFalse(window_mod.is_test(""))
        self.assertFalse(window_mod.is_test("cirrus ci"))
        self.assertFalse(window_mod.is_test("Cirrus CI"))

    def test_non_test_app_success_does_not_pass(self) -> None:
        """Completed success from a non-test app or missing app does not pass."""
        suites = [
            node("github-advanced-security", "COMPLETED", "SUCCESS"),
            node(None, "COMPLETED", "SUCCESS"),
        ]
        verdict, _ = window_mod.window_verdict(suites)
        self.assertEqual(verdict, "fail")

    def test_cli_suites_json_returns_one_on_fail_and_zero_on_pass(self) -> None:
        """CLI --suites-json returns 1 with ::error:: on 3778 and 0 on 3769."""
        with tempfile.TemporaryDirectory() as tmp:
            fail_file = Path(tmp) / "3778.json"
            pass_file = Path(tmp) / "3769.json"
            fail_file.write_text(json.dumps(nodes_from_rows(PR_3778_ROWS)), encoding="utf-8")
            pass_file.write_text(json.dumps(nodes_from_rows(PR_3769_ROWS)), encoding="utf-8")

            fail_buf = io.StringIO()
            fail_argv = [
                "scorecard_ci_tests_window.py",
                "--repository",
                REPO,
                "--sha",
                PR_3778_SHA,
                "--suites-json",
                str(fail_file),
            ]
            with (
                mock.patch.object(sys, "argv", fail_argv),
                contextlib.redirect_stdout(fail_buf),
            ):
                rc_fail = window_mod.main()
            self.assertEqual(rc_fail, 1)
            error_lines = [
                line
                for line in fail_buf.getvalue().splitlines()
                if line.startswith("::error::Scorecard v5.7.0")
            ]
            self.assertEqual(len(error_lines), 1)

            pass_buf = io.StringIO()
            pass_argv = [
                "scorecard_ci_tests_window.py",
                "--repository",
                REPO,
                "--sha",
                PR_3769_SHA,
                "--suites-json",
                str(pass_file),
            ]
            with (
                mock.patch.object(sys, "argv", pass_argv),
                contextlib.redirect_stdout(pass_buf),
            ):
                rc_pass = window_mod.main()
            self.assertEqual(rc_pass, 0)
            self.assertNotIn("::error::", pass_buf.getvalue())

    def test_fetch_nodes_rejects_invalid_inputs_before_subprocess(self) -> None:
        """Short SHA and owner-less repository raise ValueError before subprocess."""
        with mock.patch.object(window_mod, "run_command") as mock_run:
            with self.assertRaises(ValueError):
                window_mod.fetch_nodes(REPO, "abc123")
            with self.assertRaises(ValueError):
                window_mod.fetch_nodes("vmafx", PR_3769_SHA)
            mock_run.assert_not_called()

    def test_cli_fetch_failures_emit_single_error_and_return_two(self) -> None:
        """Timeout, malformed JSON, and non-zero exit return 2 with one ::error::."""
        timeout_exc = CommandTimedOut(("/usr/bin/gh", "api"), 60.0, "", "")
        rc_timeout, out_timeout = run_cli_with_patched_gh(timeout_exc)
        self.assertEqual(rc_timeout, 2)
        timeout_errors = [line for line in out_timeout.splitlines() if line.startswith("::error::")]
        self.assertEqual(len(timeout_errors), 1)

        bad_json = CommandResult(
            argv=("/usr/bin/gh", "api"),
            returncode=0,
            stdout="not json",
            stderr="",
        )
        rc_json, out_json = run_cli_with_patched_gh([bad_json])
        self.assertEqual(rc_json, 2)
        json_errors = [line for line in out_json.splitlines() if line.startswith("::error::")]
        self.assertEqual(len(json_errors), 1)

        failed_exc = CommandFailed(
            CommandResult(
                argv=("/usr/bin/gh", "api"),
                returncode=1,
                stdout="",
                stderr="graphql error",
            )
        )
        rc_failed, out_failed = run_cli_with_patched_gh(failed_exc)
        self.assertEqual(rc_failed, 2)
        failed_errors = [line for line in out_failed.splitlines() if line.startswith("::error::")]
        self.assertEqual(len(failed_errors), 1)

    def run_rows(self, rows: list[Row]) -> tuple[int, str, str]:
        """Run main() on the rows; returns exit code, standard output and GITHUB_OUTPUT."""
        with tempfile.TemporaryDirectory() as tmp:
            suites = Path(tmp) / "suites.json"
            suites.write_text(json.dumps(nodes_from_rows(rows)), encoding="utf-8")
            output = Path(tmp) / "output"
            output.touch()
            argv = ["window", "--repository", REPO, "--sha", PR_3778_SHA]
            buf = io.StringIO()
            with (
                mock.patch.object(sys, "argv", [*argv, "--suites-json", str(suites)]),
                mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(output)}),
                contextlib.redirect_stdout(buf),
            ):
                rc = window_mod.main()
            return rc, buf.getvalue(), output.read_text(encoding="utf-8")

    def test_only_a_definite_failure_counts_as_judged(self) -> None:
        """An open suite stays undecided, so the aggregator restart looks at the head again."""
        open_suite: Row = ("github-actions", "IN_PROGRESS", None)
        cases = (
            (list(PR_3778_ROWS), 1, "judged=true\n"),
            ([*PR_3778_ROWS[:29], open_suite], 1, ""),
            (list(PR_3769_ROWS), 0, ""),
        )
        # HISS-02: bounded by the three cases above.
        for rows, expected_rc, expected_output in cases:
            rc, text, output = self.run_rows(rows)
            self.assertEqual((rc, output), (expected_rc, expected_output), text)

    def test_cli_unreadable_suites_json_returns_two(self) -> None:
        """A missing file, a non-list document and a non-object node each return 2."""
        with tempfile.TemporaryDirectory() as tmp:
            not_list = Path(tmp) / "object.json"
            not_list.write_text(json.dumps({"nodes": []}), encoding="utf-8")
            bad_node = Path(tmp) / "node.json"
            bad_node.write_text(json.dumps(["suite"]), encoding="utf-8")
            cases = (Path(tmp) / "missing.json", not_list, bad_node)
            # HISS-02: bounded by the three cases above.
            for path in cases:
                buf = io.StringIO()
                argv = [
                    "scorecard_ci_tests_window.py",
                    "--repository",
                    REPO,
                    "--sha",
                    PR_3769_SHA,
                    "--suites-json",
                    str(path),
                ]
                with (
                    mock.patch.object(sys, "argv", argv),
                    contextlib.redirect_stdout(buf),
                ):
                    rc = window_mod.main()
                self.assertEqual(rc, 2, path.name)
                errors = [
                    line for line in buf.getvalue().splitlines() if line.startswith("::error::")
                ]
                self.assertEqual(len(errors), 1, path.name)


class DraftTestJobTests(unittest.TestCase):
    """The workflow side: one test job runs on a draft, and its run survives the ready event."""

    def setUp(self) -> None:
        """Read the workflow that holds the draft test job."""
        text = (WORKFLOWS / "tests-and-quality-gates.yml").read_text(encoding="utf-8")
        self.workflow = yaml.safe_load(text)

    def test_only_the_tester_report_job_runs_on_a_draft(self) -> None:
        """One job names the draft case; it must override the skipped tier job."""
        on_draft = {
            name: job["if"]
            for name, job in self.workflow["jobs"].items()
            if "draft == true" in str(job.get("if", ""))
        }
        self.assertEqual(
            on_draft,
            {
                "rc1-tester-report": "${{ !cancelled() && (needs.tier.outputs.light == 'true' || "
                "(github.event_name == 'pull_request' && "
                "github.event.pull_request.draft == true)) }}"
            },
        )

    def test_ready_event_does_not_cancel_the_draft_run(self) -> None:
        """A draft run has its own concurrency group."""
        self.assertTrue(
            self.workflow["concurrency"]["group"].endswith(
                "${{ github.event.pull_request.draft == true && '-draft' || '' }}"
            )
        )


class WindowGateWiringTests(unittest.TestCase):
    """The aggregator side: the gate runs, blocks, and has every file it imports."""

    def setUp(self) -> None:
        """Read the steps of the aggregator job."""
        text = (WORKFLOWS / "required-aggregator.yml").read_text(encoding="utf-8")
        self.steps = yaml.safe_load(text)["jobs"]["aggregator"]["steps"]

    def test_window_step_runs_the_script_and_blocks(self) -> None:
        """The whole step is pinned: a changed command, input or blocking state fails here."""
        found = [dict(step) for step in self.steps if step.get("id") == "window"]
        self.assertEqual(
            [sorted(step.pop("env").items()) for step in found],
            [
                [
                    ("GH_TOKEN", "${{ github.token }}"),
                    ("HEAD_SHA", "${{ github.event.pull_request.head.sha }}"),
                    ("REPOSITORY", "${{ github.repository }}"),
                ]
            ],
        )
        self.assertEqual(
            found,
            [
                {
                    "name": "Scorecard CI-Tests window (ADR-3659)",
                    "id": "window",
                    "if": "github.event_name == 'pull_request' && "
                    "github.event.pull_request.draft == false",
                    "run": "python3 scripts/ci/scorecard_ci_tests_window.py "
                    '--repository "$REPOSITORY" --sha "$HEAD_SHA"',
                }
            ],
        )

    def test_script_runs_from_the_sparse_checkout_alone(self) -> None:
        """The script starts and judges with only the files the aggregator checks out."""
        listed = [
            step["with"]["sparse-checkout"].split()
            for step in self.steps
            if "sparse-checkout" in step.get("with", {})
        ]
        self.assertEqual(len(listed), 1)
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            for name in listed[0]:
                source, target = ROOT / name, tree / name
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.is_dir():
                    shutil.copytree(source, target)
                else:
                    shutil.copy2(source, target)
            suites = Path(tmp) / "suites.json"
            suites.write_text(json.dumps([node("github-actions", "COMPLETED", "SUCCESS")]))
            script = tree / "scripts" / "ci" / "scorecard_ci_tests_window.py"
            argv = [sys.executable, "-I", "-B", str(script), "--repository", REPO]
            argv += ["--sha", PR_3778_SHA, "--suites-json", str(suites)]
            result = run_command(
                argv,
                allowed_executables=(sys.executable,),
                cwd=tree,
                capture_output=True,
                text=True,
                timeout_seconds=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pass: suite 0 (github-actions)", result.stdout)


class FetchNodesTests(unittest.TestCase):
    """The live query: what is asked, and what each answer becomes."""

    def fetch(self, answer: object) -> tuple[list[dict[str, object]], list[str]]:
        """Run fetch_nodes against one stubbed GraphQL answer; return nodes and argv."""
        result = CommandResult(argv=(), returncode=0, stdout=json.dumps(answer), stderr="")
        with (
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
            mock.patch.object(window_mod, "run_command", return_value=result) as runner,
        ):
            nodes = window_mod.fetch_nodes(REPO, PR_3778_SHA)
        return nodes, list(runner.call_args.args[0])

    @staticmethod
    def answer(head_object: object) -> dict[str, object]:
        """Wrap a head object the way GitHub answers the query."""
        return {"data": {"repository": {"object": head_object}}}

    def test_query_and_answer(self) -> None:
        """The first 30 suites of exactly this commit are asked for and returned in order."""
        suites = nodes_from_rows(PR_3778_ROWS)
        nodes, argv = self.fetch(self.answer({"checkSuites": {"nodes": suites}}))
        self.assertEqual(nodes, suites)
        query = next(arg for arg in argv if arg.startswith("query="))
        self.assertIn("checkSuites(first: 30)", query)
        for field in ("owner=vidiko", "name=vmafx", f"oid={PR_3778_SHA}"):
            self.assertIn(field, argv)

    def test_unusable_answers_raise(self) -> None:
        """No commit, a missing key or wrong nodes never read as an empty window."""
        cases: tuple[tuple[object, type[Exception]], ...] = (
            (self.answer(None), ValueError),
            (self.answer({}), KeyError),
            (self.answer({"checkSuites": {"nodes": None}}), TypeError),
            (self.answer({"checkSuites": {"nodes": [None]}}), TypeError),
            ({"errors": [{"message": "x"}]}, KeyError),
        )
        for answer, error in cases:
            with self.subTest(answer=answer), self.assertRaises(error):
                self.fetch(answer)


if __name__ == "__main__":
    unittest.main()
