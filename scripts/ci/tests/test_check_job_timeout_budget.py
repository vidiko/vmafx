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
Checkout rule: a short job with a full-history checkout needs an own limit and
one retry on it. The job of 2026-12-25 without them is refused, and a planted
stalled checkout leaves that job red and the repaired one green, while a real
lint error keeps both red.
"""

from __future__ import annotations

import datetime
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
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


def checkout_steps(
    first_cap: int = 3, retry_cap: int = 3, *, depth: int | str = 0, **change: Any
) -> list[dict[str, Any]]:
    """Build two attempts with the same depth, independent caps and optional retry edits."""
    base = {"uses": "actions/checkout@abc", "with": {"fetch-depth": depth, "filter": "blob:none"}}
    first = {"id": "checkout", "continue-on-error": True, "timeout-minutes": first_cap, **base}
    again = {
        "if": "steps.checkout.outcome != 'success'",
        "timeout-minutes": retry_cap,
        **base,
        **change,
    }
    return [first, again]


def run_job(steps: list[dict[str, Any]], minutes_of: list[int], lint_rc: int, limit: int) -> str:
    """The job conclusion GitHub gives: each checkout takes the next of ``minutes_of``.

    A step over its own limit fails, a job over its limit is cancelled, and a
    failed step with ``continue-on-error`` does not fail the job. Only literal
    ``if: false`` and the checkout retry condition are modelled.
    """
    left, taken, failed = limit, iter(minutes_of), False
    outcomes: dict[str, str] = {}
    for step in steps:
        condition = step.get("if")
        is_retry = condition == "steps.checkout.outcome != 'success'"
        if failed or condition is False or (is_retry and outcomes.get("checkout") == "success"):
            continue
        is_fetch = budget.is_checkout(step)
        needs = next(taken) if is_fetch else 0
        cap = step.get("timeout-minutes", limit)
        left -= min(needs, cap)
        if left <= 0:
            return "cancelled"
        ok = needs < cap if is_fetch else lint_rc == 0
        outcomes[step.get("id", "")] = "success" if ok else "failure"
        failed = not ok and not step.get("continue-on-error")
    return "failure" if failed else "success"


class CheckoutRuleTest(unittest.TestCase):
    def findings(self, steps: list[dict[str, Any]], limit: int = 9) -> list[str]:
        doc = {"jobs": {"lint": {"timeout-minutes": limit, "steps": steps}}}
        found: list[str] = budget.job_findings("w.yml", doc)
        return found

    def test_planted_unbounded_checkout_is_refused(self) -> None:
        """The Python Lint job of 2026-12-25: a full history in a 5-minute job."""
        step = {"uses": "actions/checkout@abc", "with": {"fetch-depth": 0}}
        self.assertEqual(
            self.findings([step, {"run": "lint"}], limit=5),
            [
                "w.yml: job lint, step 0: full-history checkout in a job of up to 10 minutes"
                " has no own time limit with one retry (ADR-3671)"
            ],
        )

    def test_bounded_checkout_with_retry_passes(self) -> None:
        """Each attempt may use any whole minute limit from one through three."""
        for first, retry in ((3, 3), (1, 2), (2, 1)):
            with self.subTest(first=first, retry=retry):
                steps = checkout_steps(first, retry)
                self.assertEqual(self.findings([*steps, {"run": "lint"}], limit=8), [])

    def test_dynamic_depth_requires_bounded_pair_only_in_short_jobs(self) -> None:
        """A working Meson leg can select full history even when idle legs fetch one commit."""
        depth = "${{ steps.leg.outputs.run != 'true' && 1 || 0 }}"
        single = {"uses": "actions/checkout@abc", "with": {"fetch-depth": depth}}
        found = self.findings([single], limit=budget.SHORT_JOB_MINUTES)
        self.assertEqual(len(found), 1)
        self.assertIn("one retry (ADR-3671)", found[0])
        self.assertEqual(self.findings(checkout_steps(depth=depth)), [])
        self.assertEqual(self.findings([single], limit=budget.SHORT_JOB_MINUTES + 1), [])

    def test_only_omitted_or_positive_integer_depth_is_shallow(self) -> None:
        """Reject unknown depths, including YAML booleans and non-ASCII digits."""
        checkout = {"uses": "actions/checkout@abc"}
        self.assertEqual(self.findings([{**checkout, "with": {"filter": "blob:none"}}]), [])
        self.assertTrue(self.findings([{**checkout, "with": "${{ inputs.checkout }}"}]))
        for depth in (1, 23, "1", "23", "01"):
            with self.subTest(depth=depth):
                self.assertEqual(self.findings([{**checkout, "with": {"fetch-depth": depth}}]), [])
        for unknown in ("${{ inputs.depth }}", "0", "00", -1, True, None, 1.5, "", "1\u0662"):
            with self.subTest(depth=unknown):
                self.assertTrue(self.findings([{**checkout, "with": {"fetch-depth": unknown}}]))

    def test_conditional_first_checkout_is_refused(self) -> None:
        """Skipping the first attempt leaves only the retry to absorb a stall."""
        first, retry = checkout_steps()
        skipped = [{**first, "if": False}, retry]
        self.assertEqual(run_job(skipped, [99, 1], 0, 9), "failure")
        self.assertEqual(run_job([first, retry], [99, 1], 0, 9), "success")
        for condition in (False, "steps.leg.outputs.run == 'true'"):
            with self.subTest(condition=condition):
                found = self.findings([{**first, "if": condition}, retry])
                self.assertEqual(len(found), 1)
                self.assertIn("step 0", found[0])
                self.assertIn("unconditional", found[0])

    def test_checkout_limits_are_enforced_per_attempt(self) -> None:
        """Reject invalid attempts even when their sum fits the eight-minute job."""
        for first, retry in ((0, 3), (3, 0), (4, 3), (3, 4), (4, 4)):
            with self.subTest(first=first, retry=retry):
                self.assertEqual(
                    self.findings(checkout_steps(first, retry), limit=8),
                    [
                        f"w.yml: job lint, step {index}: full-history checkout requires"
                        " timeout-minutes from 1 to 3 (ADR-3671)"
                        for index, cap in enumerate((first, retry))
                        if cap in (0, 4)
                    ],
                )

    def test_each_missing_part_is_refused(self) -> None:
        first, again = checkout_steps()
        for key in ("id", "timeout-minutes", "continue-on-error"):
            with self.subTest(first=key):
                short = {name: value for name, value in first.items() if name != key}
                self.assertTrue(self.findings([short, again]))
        retries: tuple[dict[str, Any], ...] = (
            {"if": "always()"},
            {"continue-on-error": True},
            {"uses": "actions/checkout@def"},
            {"with": {"fetch-depth": 1}},
        )
        for change in retries:
            with self.subTest(again=change):
                self.assertTrue(self.findings(checkout_steps(**change)))
        unbounded = {name: value for name, value in again.items() if name != "timeout-minutes"}
        self.assertTrue(self.findings([first, unbounded]))
        self.assertTrue(self.findings([first]))
        self.assertTrue(self.findings([first, {"run": "true"}, again]))

    def test_the_action_name_is_read_in_any_letter_case(self) -> None:
        step = {"uses": "Actions/Checkout@abc", "with": {"fetch-depth": 0}}
        self.assertEqual(len(self.findings([step])), 1)

    def test_shallow_checkouts_and_longer_jobs_are_not_held(self) -> None:
        shallow = {"uses": "actions/checkout@abc", "with": {"fetch-depth": 1}}
        full = {"uses": "actions/checkout@abc", "with": {"fetch-depth": 0}}
        self.assertEqual(self.findings([shallow, {"uses": "actions/checkout@abc"}]), [])
        self.assertEqual(self.findings([full], limit=budget.SHORT_JOB_MINUTES + 1), [])
        self.assertTrue(self.findings([full], limit=budget.SHORT_JOB_MINUTES))

    def test_checked_in_short_jobs_use_the_bounded_checkout(self) -> None:
        """Every retry in the tree sits in a job that can hold both attempts."""
        jobs = 0
        for path in sorted(budget.WORKFLOW_DIR.glob("*.yml")):
            doc = budget.yaml.safe_load(path.read_text(encoding="utf-8"))
            for job_id, body in doc["jobs"].items():
                steps = body.get("steps") or []
                if not any(step.get("id") == "checkout" for step in steps):
                    continue
                jobs += 1
                with self.subTest(job=f"{path.name}:{job_id}"):
                    limit = body["timeout-minutes"]
                    self.assertEqual(run_job(steps, [99, 1, 1], 0, limit), "success")
                    self.assertEqual(run_job(steps, [99, 1, 1], 1, limit), "failure")
        self.assertEqual(jobs, 33)

    def test_quality_jobs_keep_history_without_waiting_out_the_job(self) -> None:
        """A stalled full fetch must not consume the tooling or Python package budget."""
        path = budget.WORKFLOW_DIR / "tests-and-quality-gates.yml"
        jobs = budget.yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
        for name in ("tooling-tests", "python-package-tests", "vmaf-tune-tests"):
            with self.subTest(job=name):
                job_body = jobs[name]
                steps = job_body["steps"]
                pair = [step for step in steps if budget.is_checkout(step)]
                self.assertEqual(len(pair), 2)
                self.assertEqual(steps[:2], pair)
                self.assertEqual(pair[0]["with"]["fetch-depth"], 0)
                self.assertEqual(pair[0]["with"]["filter"], "blob:none")
                self.assertIs(pair[0]["with"]["persist-credentials"], False)
                self.assertTrue(budget.repeats_checkout(pair[1], pair[0]))
                for attempt in pair:
                    self.assertIn(
                        attempt["timeout-minutes"], range(1, budget.CHECKOUT_MAX_MINUTES + 1)
                    )
                limit = job_body["timeout-minutes"]
                self.assertEqual(run_job(steps, [64, 1], 0, limit), "success")
                self.assertEqual(run_job(steps, [64, 64], 0, limit), "failure")

    def test_the_landed_commit_check_gets_every_old_file(self) -> None:
        """``check-dco.py --landed`` reads an old manifest and forbids a later fetch of it."""
        readers = [
            path.name
            for path in sorted((budget.ROOT / "scripts" / "ci").glob("*.py"))
            if "--no-lazy-fetch" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(readers, ["check-dco.py"], "a new reader needs an unfiltered checkout")
        jobs = 0
        for path in sorted(budget.WORKFLOW_DIR.glob("*.yml")):
            doc = budget.yaml.safe_load(path.read_text(encoding="utf-8"))
            for job_id, body in doc["jobs"].items():
                steps = body.get("steps") or []
                if not any("check-dco.py --landed" in str(step.get("run")) for step in steps):
                    continue
                jobs += 1
                for step in filter(budget.is_checkout, steps):
                    with self.subTest(job=f"{path.name}:{job_id}", step=step["name"]):
                        self.assertNotIn("filter", step["with"])
        self.assertEqual(jobs, 1)

    def locked_findings(self, day: str) -> list[str]:
        """The checkout findings of the tree on ``day``, declared exceptions applied."""
        with mock.patch.dict(os.environ, {"LINT_EXCEPTIONS_TODAY": day}):
            return [line for line in budget.check(budget.WORKFLOW_DIR) if "ADR-3671" in line]

    def test_the_locked_workflow_is_excepted_until_its_date(self) -> None:
        """The one file the engine locks is named, dated and reported again afterwards."""
        self.assertEqual(self.locked_findings("2027-04-24"), [])
        late = self.locked_findings("2027-04-25")
        self.assertEqual(len(late), 1)
        self.assertIn("praetor-docs.yml", late[0])

    def test_an_exception_does_not_cover_a_file_elsewhere(self) -> None:
        source = budget.WORKFLOW_DIR / "praetor-docs.yml"
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / source.name
            copy.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(len(budget.check(Path(folder))), 1)

    def test_stalled_checkout_ends_red_only_without_the_retry(self) -> None:
        lint: dict[str, Any] = {"run": "lint"}
        old: list[dict[str, Any]] = [
            {"uses": "actions/checkout@abc", "with": {"fetch-depth": 0}},
            lint,
        ]
        new = [*checkout_steps(), lint]
        self.assertEqual(run_job(old, [99], 0, 5), "cancelled")
        self.assertEqual(run_job(new, [99, 1], 0, 9), "success")
        self.assertEqual(run_job(new, [1], 0, 9), "success")

    def test_lint_error_and_two_stalls_stay_red(self) -> None:
        steps = [*checkout_steps(), {"run": "lint"}]
        self.assertEqual(run_job(steps, [1], 1, 9), "failure")
        self.assertEqual(run_job(steps, [99, 1], 1, 9), "failure")
        self.assertEqual(run_job(steps, [99, 99], 0, 9), "failure")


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
