#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A merge group waits for a sibling that starts late; its limits fit the queue."""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci import required_aggregator_harness as harness
from scripts.ci.required_aggregator_harness import SimulationControls, run_required_aggregator

ROOT = Path(__file__).resolve().parents[3]
CONFIG = json.loads((ROOT / ".github/ci-tier.json").read_text(encoding="utf-8"))
POLICY = json.loads((ROOT / ".github/repository-security-policy.json").read_text(encoding="utf-8"))
ENV = {
    "CI_TIER": "full",
    "CI_TIER_ALWAYS": json.dumps(CONFIG["always"]),
    "CI_TIER_FULL_ONLY": json.dumps(CONFIG["full_only"]),
}
CHECK = "Coverage Gate"
# Past the old deadline of 240 minutes and before the new one of 340.
LATE_MIN = 300


def listing(conclusion: str | None) -> list[dict[str, object]]:
    """Every required check green, ``CHECK`` with this conclusion or queued."""
    script = harness._embedded_script(harness.AGGREGATOR_PATH.read_text(encoding="utf-8"))
    return [
        {
            "name": name,
            "status": "queued" if name == CHECK and conclusion is None else "completed",
            "conclusion": conclusion if name == CHECK else "success",
            "check_suite": {"id": 1},
        }
        for name in harness._required_names(script)
    ]


def merge_group(late: list[dict[str, object]], from_min: int = LATE_MIN) -> list[str]:
    """Judge a group whose ``CHECK`` is queued until ``from_min`` minutes passed."""
    return run_required_aggregator(
        CHECK,
        None,
        env=ENV,
        event="merge_group",
        ref="refs/heads/gh-readonly-queue/master/pr-1-abc",
        extra_checks=[item for item in listing(None) if item["name"] == CHECK],
        later_checks=late,
        controls=SimulationControls(advance_sleep=True, later_checks_from_min=from_min),
    )


def queue_response_minutes() -> list[int]:
    """Return every merge queue response time that the recorded ruleset names."""
    return [
        rule["parameters"]["check_response_timeout_minutes"]
        for rule in POLICY["ruleset"]["rules"]
        if rule["type"] == "merge_queue"
    ]


class LateSibling(unittest.TestCase):
    def test_late_green_sibling_passes(self) -> None:
        self.assertEqual(merge_group(listing("success")), [])

    def test_late_red_sibling_fails(self) -> None:
        for conclusion in ("failure", "cancelled", "timed_out"):
            with self.subTest(conclusion=conclusion):
                failures = merge_group(listing(conclusion))
                self.assertTrue(
                    any(f"{CHECK}: {conclusion}" in line for line in failures), failures
                )

    def test_vanished_sibling_fails(self) -> None:
        late = [item for item in listing("success") if item["name"] != CHECK]
        failures = merge_group(late)
        self.assertTrue(any(CHECK in line for line in failures), failures)

    def test_sibling_still_queued_at_the_deadline_fails(self) -> None:
        failures = merge_group(listing("success"), from_min=345)
        self.assertTrue(any(CHECK in line for line in failures), failures)


class LimitsFitTheQueue(unittest.TestCase):
    def test_deadline_budget_job_and_queue_are_ordered(self) -> None:
        text = harness.AGGREGATOR_PATH.read_text(encoding="utf-8")
        job = re.findall(r"^    timeout-minutes: (\d+)$", text, re.MULTILINE)
        budget = re.findall(r"scriptStartMs \+ (\d+) \* 60 \* 1000", text)
        deadline = re.findall(r"Date\.now\(\) \+ (\d+) \* 60 \* 1000, budgetEndMs", text)
        queue = queue_response_minutes()
        self.assertEqual([len(job), len(budget), len(deadline), len(queue)], [1, 1, 1, 1])
        limits = [int(deadline[0]), int(budget[0]), int(job[0]), queue[0]]
        self.assertEqual(limits, sorted(set(limits)), "deadline < budget < job < queue")
        self.assertLessEqual(queue[0] - limits[0], 30, "the wait follows the queue")


if __name__ == "__main__":
    unittest.main()
