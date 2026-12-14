#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Cases for scripts/ci/check_job_timeout_budget.py.

Positive: the checked-in workflows satisfy the job budget rules; a job above
its step sum passes.
Negative: the planted job of 2026-10-22's shape with its limit below the step
sum fails with exit 1; a job without its own limit fails; an expression or a
negative limit exits 2; an unreadable workflow exits 2.
Negative: an apt-get install step without its own cap fails with exit 1, the
planted 2026-10-23 Coverage Gate shape; an expired exception no longer exempts.
Negative: direct and helper APT fetches below the retry-window floor fail.
Boundary: an unexpired exception exempts its file only; a limit equal to the
step sum passes; steps without a cap add nothing; an APT step at the floor
passes; a reusable-workflow call job (no steps) is skipped.
"""

from __future__ import annotations

import datetime
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_job_timeout_budget as budget  # the module under test, one directory up


def job(limit: str, *step_caps: str) -> str:
    """A workflow with one job; ``limit`` and each step cap are YAML scalars, "" for none."""
    head = "    timeout-minutes: " + limit + "\n" if limit else ""
    steps = "".join(
        "      - run: 'true'\n" + ("        timeout-minutes: " + cap + "\n" if cap else "")
        for cap in step_caps
    )
    return (
        "on: pull_request\njobs:\n  a:\n    runs-on: ubuntu-26.04\n" + head + "    steps:\n" + steps
    )


class JobTimeoutBudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_on(self, text: str) -> int:
        (self.dir / "w.yml").write_text(text, encoding="utf-8")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return int(budget.main(["--dir", str(self.dir)]))

    def test_checked_in_workflows_hold(self) -> None:
        """The checked-in workflows meet every rule, the APT retry-window floor included."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(budget.main([]), 0)
        self.assertEqual(budget.APT_STEP_FLOOR_MINUTES, 19)
        self.assertIn("covers the sum of its step caps", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_planted_limit_below_step_sum_is_refused(self) -> None:
        # The apt step's 20 minutes plus a capped 24-minute build in a 35-minute job.
        self.assertEqual(self.run_on(job("35", "20", "24")), 1)

    def test_finding_names_the_job_and_both_numbers(self) -> None:
        doc = {"jobs": {"mcp": {"timeout-minutes": 35, "steps": [{"timeout-minutes": 40}]}}}
        self.assertEqual(
            budget.job_findings("w.yml", doc),
            ["w.yml: job mcp: timeout-minutes 35 is below its step caps' sum 40"],
        )

    def test_missing_limit_finding_names_the_job(self) -> None:
        doc = {"jobs": {"x": {"steps": [{"run": "true"}]}}}
        self.assertEqual(
            budget.job_findings("w.yml", doc),
            ["w.yml: job x: declares no timeout-minutes (GitHub default 360 minutes)"],
        )

    def test_limit_above_step_sum_passes(self) -> None:
        self.assertEqual(self.run_on(job("55", "20", "")), 0)

    def test_limit_equal_to_step_sum_passes(self) -> None:
        self.assertEqual(self.run_on(job("30", "20", "10")), 0)

    def test_uncapped_steps_add_nothing(self) -> None:
        self.assertEqual(self.run_on(job("5", "", "", "")), 0)

    def test_missing_job_limit_is_refused(self) -> None:
        self.assertEqual(self.run_on(job("", "20")), 1)
        self.assertEqual(self.run_on(job("", "300", "61")), 1)

    def test_expression_limit_fails_closed(self) -> None:
        self.assertEqual(self.run_on(job("${{ inputs.minutes }}", "20")), 2)
        self.assertEqual(self.run_on(job("55", "${{ inputs.minutes }}")), 2)

    def test_negative_and_boolean_limits_fail_closed(self) -> None:
        self.assertEqual(self.run_on(job("-1", "20")), 2)
        self.assertEqual(self.run_on(job("true", "20")), 2)

    def test_reusable_workflow_call_is_skipped(self) -> None:
        text = "on: push\njobs:\n  a:\n    uses: ./.github/workflows/x.yml\n"
        self.assertEqual(self.run_on(text), 0)

    def test_planted_uncapped_apt_step_is_refused(self) -> None:
        # The 2026-10-23 Coverage Gate: libcudart12 fetched for 30 minutes in an uncapped step.
        text = job("75", "", "") + "      - run: sudo apt-get install -y libcudart12\n"
        self.assertEqual(self.run_on(text), 1)

    def test_capped_apt_step_passes(self) -> None:
        text = (
            job("75", "")
            + "      - run: sudo apt-get install -y libcudart12\n        timeout-minutes: 35\n"
        )
        self.assertEqual(self.run_on(text), 0)

    def test_apt_retry_window_matches_pinned_count(self) -> None:
        """Thirty retries require 781 seconds and a 19-minute step cap."""
        self.assertEqual(budget.APT_ACQUIRE_RETRIES, 30)
        self.assertEqual(budget.APT_RETRY_WINDOW_SECONDS, 781)
        self.assertEqual(budget.APT_STEP_FLOOR_MINUTES, 19)

    def test_apt_step_floor(self) -> None:
        """Reject short APT caps while accepting the floor and short non-APT caps."""
        refresh = "bash scripts/ci/apt-install-cached.sh refresh"
        cases = (
            (refresh, 10, True),
            (refresh, 19, False),
            ("apt-get install -y foo", 18, True),
            ("echo ready", 5, False),
        )
        for run, cap, too_short in cases:
            with self.subTest(run=run, cap=cap):
                step = {"name": "deps", "run": run, "timeout-minutes": cap}
                doc = {"jobs": {"build": {"timeout-minutes": 60, "steps": [step]}}}
                expected = (
                    [
                        f"w.yml: job build, deps: apt step cap {cap} is below the APT retry window "
                        "floor 19 minutes (ADR-3660)"
                    ]
                    if too_short
                    else []
                )
                self.assertEqual(budget.job_findings("w.yml", doc), expected)

    def test_apt_fetch_allow_list(self) -> None:
        """Recognise option-bearing APT calls and the exact helper names."""
        for run in (
            "apt-get --error-on=any -o Acquire::Retries=30 update -qq",
            "sudo -E apt-get -yq install foo",
            "bash scripts/ci/install-llvm.sh 22",
            "bash scripts/ci/install-intel-ocloc.sh",
            "bash scripts/ci/install-cuda-toolkit.sh",
            "bash scripts/ci/install-intel-oneapi.sh",
            "bash scripts/setup/ubuntu.sh",
        ):
            with self.subTest(run=run):
                self.assertTrue(budget.fetches_apt({"run": run}))
        for run in ("apt-get remove foo", "apt-get check && update", "bash install-llvm.sh.bak"):
            with self.subTest(run=run):
                self.assertFalse(budget.fetches_apt({"run": run}))

    def test_continued_apt_fetch_has_same_floor(self) -> None:
        """Require the floor for direct and container APT calls split across lines."""
        expected = [
            "w.yml: job build, deps: apt step cap 5 is below the APT retry window "
            "floor 19 minutes (ADR-3660)"
        ]
        for prefix in ("", "docker run --rm ubuntu:26.04 "):
            for separator in (" ", " \\\n  "):
                run = f"{prefix}apt-get{separator}--error-on=any -o Acquire::Retries=30 update"
                with self.subTest(run=run):
                    step = {"name": "deps", "run": run, "timeout-minutes": 5}
                    doc = {"jobs": {"build": {"timeout-minutes": 60, "steps": [step]}}}
                    self.assertEqual(budget.job_findings("w.yml", doc), expected)

    def test_uncapped_apt_finding_names_the_step(self) -> None:
        doc = {
            "jobs": {
                "cov": {
                    "timeout-minutes": 60,
                    "steps": [{"name": "deps", "run": "apt-get install -y x"}],
                }
            }
        }
        self.assertEqual(
            budget.job_findings("w.yml", doc),
            ["w.yml: job cov, deps: apt-get install step has no timeout-minutes"],
        )

    def test_continued_uncapped_apt_install_is_refused(self) -> None:
        """Join continued lines before looking for an uncapped install; comments run nothing."""
        refused = ["w.yml: job cov, deps: apt-get install step has no timeout-minutes"]
        for run, expected in (
            ("sudo apt-get \\\n  install -y ninja-build", refused),
            ("docker run --rm ubuntu:26.04 apt-get \\\n  install -y x", refused),
            ("# apt-get install x\necho skipped", []),
            ("apt-get remove x", []),
        ):
            with self.subTest(run=run):
                step = {"name": "deps", "run": run}
                doc = {"jobs": {"cov": {"timeout-minutes": 60, "steps": [step]}}}
                self.assertEqual(budget.job_findings("w.yml", doc), expected)

    def test_apt_exception_holds_until_expiry_only(self) -> None:
        # A stand-in entry: the real list shrinks with each capped file.
        doc = {
            "jobs": {
                "b": {
                    "timeout-minutes": 60,
                    "steps": [{"name": "deps", "run": "apt-get install -y x"}],
                }
            }
        }
        expiry = datetime.date(2026, 10, 26)
        with mock.patch.dict(budget.UNCAPPED_APT_EXCEPTIONS, {"listed.yml": expiry}):
            self.assertEqual(budget.job_findings("listed.yml", doc, expiry), [])
            late = expiry + datetime.timedelta(days=1)
            self.assertEqual(len(budget.job_findings("listed.yml", doc, late)), 1)
            self.assertEqual(len(budget.job_findings("other.yml", doc, expiry)), 1)

    def test_unreadable_workflow_exits_2(self) -> None:
        self.assertEqual(self.run_on("jobs: [unclosed\n"), 2)


if __name__ == "__main__":
    unittest.main()
