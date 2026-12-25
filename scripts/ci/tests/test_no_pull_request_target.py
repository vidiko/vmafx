#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""No workflow may start on ``pull_request_target`` (ADR-3666).

GitHub blocks that trigger on public repositories by default since 2026-12-02,
so such a workflow ends in ``startup_failure`` and its job never runs. The
trigger also hands a write token to a run a fork pull request starts.

``ALLOWED`` maps a workflow file name to the ledger answer that permits it. It
is empty; a new entry needs a recorded operator answer for that file.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pr_workflow_budget as budget  # shares the reader of the three `on:` forms

TRIGGER = "pull_request_target"
ALLOWED: dict[str, str] = {}


def offenders(directory: Path, allowed: dict[str, str]) -> list[str]:
    """Names of the workflows in ``directory`` that use the trigger without an answer."""
    names: list[str] = []
    for path in sorted(directory.iterdir()):
        if path.suffix not in (".yml", ".yaml") or not path.is_file():
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if TRIGGER in budget.triggers(doc) and not allowed.get(path.name):
            names.append(path.name)
    return names


class NoPullRequestTargetTest(unittest.TestCase):
    """The checked-in tree passes and every planted form is refused."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def plant(self, name: str, on_block: str) -> None:
        text = f"name: x\n{on_block}\njobs:\n  a:\n    runs-on: ubuntu-26.04\n"
        (self.dir / name).write_text(text, encoding="utf-8")

    def test_checked_in_workflows_do_not_use_the_trigger(self) -> None:
        """Positive: the repository's own workflows are read and none offends."""
        self.assertGreater(len(list(budget.WORKFLOW_DIR.glob("*.yml"))), 0)
        self.assertEqual(offenders(budget.WORKFLOW_DIR, ALLOWED), [])

    def test_every_trigger_form_is_refused(self) -> None:
        """Negative: string, list and mapping forms, in both file suffixes."""
        self.plant("a.yml", "on: pull_request_target")
        self.plant("b.yaml", "on: [push, pull_request_target]")
        self.plant("c.yml", "on:\n  pull_request_target:\n    types: [auto_merge_enabled]")
        self.assertEqual(offenders(self.dir, {}), ["a.yml", "b.yaml", "c.yml"])

    def test_other_events_and_mentions_pass(self) -> None:
        """Boundary: ``pull_request`` and a comment naming the trigger are fine."""
        self.plant("a.yml", "# not pull_request_target\non:\n  pull_request:")
        self.assertEqual(offenders(self.dir, {}), [])

    def test_an_answer_covers_only_its_own_file(self) -> None:
        """Boundary: an entry without an answer id, or for another file, permits nothing."""
        self.plant("a.yml", "on: pull_request_target")
        self.plant("b.yml", "on: pull_request_target")
        self.assertEqual(offenders(self.dir, {"a.yml": "example-answer", "b.yml": ""}), ["b.yml"])


if __name__ == "__main__":
    unittest.main()
