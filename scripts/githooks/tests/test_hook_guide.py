#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tie the Git hook stages in ``lefthook.yml`` to the hook guide's upgrade paragraph.

Lefthook writes one Git hook shim per stage it manages, so a checkout installed
before a stage was added can miss that stage until ``lefthook install`` runs
again.  The upgrade paragraph in ``docs/development/pre-commit-hooks.md`` tells
contributors to do that and names every stage; these tests fail when
``lefthook.yml`` and that paragraph disagree, and prove on planted inputs that
the check catches a missing stage or a missing paragraph.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
GUIDE = ROOT / "docs" / "development" / "pre-commit-hooks.md"
LEFTHOOK = ROOT / "lefthook.yml"
UPGRADE_LEAD = "After pulling a change to `lefthook.yml`"
INSTALL = "`lefthook install`"
# Lefthook's AvailableHooks (internal/config/available_hooks.go), the names in githooks(5).
GIT_HOOK_NAMES = frozenset(
    (
        "applypatch-msg",
        "pre-applypatch",
        "post-applypatch",
        "pre-commit",
        "pre-merge-commit",
        "prepare-commit-msg",
        "commit-msg",
        "post-commit",
        "pre-rebase",
        "post-checkout",
        "post-merge",
        "pre-push",
        "pre-receive",
        "update",
        "proc-receive",
        "post-receive",
        "post-update",
        "reference-transaction",
        "push-to-checkout",
        "pre-auto-gc",
        "post-rewrite",
        "sendemail-validate",
        "fsmonitor-watchman",
        "p4-changelist",
        "p4-prepare-changelist",
        "p4-post-changelist",
        "p4-pre-submit",
        "post-index-change",
    )
)
BACKTICKED = re.compile(r"`([a-z0-9-]+)`")


def lefthook_git_stages(config: object) -> frozenset[str]:
    """Return the top-level ``lefthook.yml`` keys that name a Git hook."""
    if not isinstance(config, dict):
        return frozenset()
    return frozenset(key for key in config if key in GIT_HOOK_NAMES)


def upgrade_paragraph(guide: str) -> str | None:
    """Return the paragraph that opens with UPGRADE_LEAD and names ``lefthook install``."""
    for paragraph in guide.split("\n\n"):
        if paragraph.startswith(UPGRADE_LEAD) and INSTALL in paragraph:
            return paragraph
    return None


def named_stages(paragraph: str) -> frozenset[str]:
    """Return the Git hook names that a paragraph writes in backticks."""
    return frozenset(BACKTICKED.findall(paragraph)) & GIT_HOOK_NAMES


class HookGuideStageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = yaml.safe_load(LEFTHOOK.read_text(encoding="utf-8"))
        self.guide = GUIDE.read_text(encoding="utf-8")

    def shipped_paragraph(self) -> str:
        paragraph = upgrade_paragraph(self.guide)
        self.assertIsNotNone(paragraph, f"{GUIDE}: no paragraph opens with {UPGRADE_LEAD!r}")
        assert paragraph is not None
        return paragraph

    # --- positive -------------------------------------------------------

    def test_upgrade_paragraph_names_every_lefthook_git_stage(self) -> None:
        stages = lefthook_git_stages(self.config)
        self.assertIn("pre-commit", stages)
        self.assertEqual(named_stages(self.shipped_paragraph()), stages)

    def test_upgrade_paragraph_names_the_rc_entry(self) -> None:
        self.assertIsInstance(self.config, dict)
        self.assertIn("rc", self.config)
        self.assertIn("`rc:`", self.shipped_paragraph())

    # --- negative: planted inputs ---------------------------------------

    def test_planted_stage_missing_from_the_paragraph_is_caught(self) -> None:
        # Fixed synthetic inputs: a stage later added to both shipped files leaves this case unchanged.
        config = {"rc": "x.rc", "pre-commit": {}, "pre-push": {}, "post-merge": {}}
        paragraph = f"{UPGRADE_LEAD}, run {INSTALL} once to rewrite `pre-commit` and `pre-push`."
        self.assertEqual(upgrade_paragraph(paragraph), paragraph)
        missing = lefthook_git_stages(config) - named_stages(paragraph)
        self.assertEqual(missing, frozenset({"post-merge"}))

    def test_planted_guide_without_the_paragraph_is_caught(self) -> None:
        paragraph = self.shipped_paragraph()
        self.assertIsNone(upgrade_paragraph(self.guide.replace(paragraph, "")))
        self.assertIsNone(upgrade_paragraph(self.guide.replace(INSTALL, "`lefthook`")))

    # --- boundary -------------------------------------------------------

    def test_stage_reader_ignores_non_hook_keys_and_non_mappings(self) -> None:
        config = {"rc": "x.rc", "agent-checkpoint-tool": {}, "pre-push": {}}
        self.assertEqual(lefthook_git_stages(config), frozenset({"pre-push"}))
        self.assertEqual(lefthook_git_stages(None), frozenset())
        self.assertEqual(lefthook_git_stages(["pre-commit"]), frozenset())
        self.assertIsNone(upgrade_paragraph(""))
        self.assertEqual(named_stages("`lefthook install` reads `lefthook.yml`"), frozenset())


if __name__ == "__main__":
    unittest.main()
