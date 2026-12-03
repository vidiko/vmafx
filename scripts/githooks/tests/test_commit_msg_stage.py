# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Pin which hooks of .pre-commit-config.yaml run at the commit-msg stage.

pre-commit gives a hook without `stages` the config's `default_stages`, and
every stage when that key is absent (pre_commit/repository.py, `_hook`). The
squash judge runs `git hook run commit-msg` in a depth-1 clone, so a history
check that reaches this stage refuses every message there. Only the hooks that
read the message file run at commit-msg.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / ".pre-commit-config.yaml"

# Every stage pre-commit knows (pre_commit/clientlib.py, STAGES): the stages a
# hook gets when neither the hook nor the config names any.
ALL_STAGES = (
    "commit-msg",
    "post-checkout",
    "post-commit",
    "post-merge",
    "post-rewrite",
    "pre-commit",
    "pre-merge-commit",
    "pre-push",
    "pre-rebase",
    "prepare-commit-msg",
    "manual",
)

# conventional-pre-commit validates the message. The other four receive the
# message file as their file argument at commit-msg and check it like any
# staged text file.
MESSAGE_HOOKS = frozenset(
    {
        "conventional-pre-commit",
        "check-merge-conflict",
        "mixed-line-ending",
        "detect-private-key",
        "check-old-org-refs",
    }
)

# History checks that need the full history and must stay off commit-msg.
HISTORY_HOOKS = ("check-adr-status-drift", "check-source-adr-citations")

MAX_REPOS = 500
MAX_HOOKS = 500


def load_config(text: str) -> dict[str, Any]:
    raw = yaml.safe_load(text)
    if not isinstance(raw, dict):
        raise AssertionError(".pre-commit-config.yaml is not a mapping")
    return raw


def effective_stages(config: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """Map each hook id to the stages pre-commit runs it at."""
    default = config.get("default_stages") or ALL_STAGES
    stages: dict[str, tuple[str, ...]] = {}
    for repo in config.get("repos", [])[:MAX_REPOS]:
        for hook in repo.get("hooks", [])[:MAX_HOOKS]:
            stages[hook["id"]] = tuple(hook.get("stages") or default)
    return stages


def commit_msg_hooks(config: dict[str, Any]) -> frozenset[str]:
    return frozenset(
        hook_id for hook_id, stages in effective_stages(config).items() if "commit-msg" in stages
    )


class CommitMsgStageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(CONFIG.read_text(encoding="utf-8"))

    def test_default_stages_leave_out_commit_msg(self) -> None:
        self.assertEqual(self.config.get("default_stages"), ["pre-commit", "pre-push", "manual"])

    def test_only_message_hooks_run_at_commit_msg(self) -> None:
        self.assertEqual(commit_msg_hooks(self.config), MESSAGE_HOOKS)

    def test_history_hooks_stay_off_commit_msg(self) -> None:
        stages = effective_stages(self.config)
        for hook_id in HISTORY_HOOKS:
            with self.subTest(hook=hook_id):
                self.assertIn(hook_id, stages)
                self.assertNotIn("commit-msg", stages[hook_id])
                self.assertIn("pre-commit", stages[hook_id])

    def test_message_hooks_keep_their_other_stages(self) -> None:
        stages = effective_stages(self.config)
        for hook_id in sorted(MESSAGE_HOOKS - {"conventional-pre-commit"}):
            with self.subTest(hook=hook_id):
                self.assertEqual(
                    stages[hook_id], ("pre-commit", "pre-push", "commit-msg", "manual")
                )

    def test_without_default_stages_every_stage_less_hook_runs_at_commit_msg(self) -> None:
        """Boundary: the resolver above reads default_stages, as pre-commit does."""
        config = dict(self.config)
        config.pop("default_stages", None)
        hooks = commit_msg_hooks(config)
        for hook_id in HISTORY_HOOKS:
            self.assertIn(hook_id, hooks)
        self.assertGreater(len(hooks), len(MESSAGE_HOOKS))


if __name__ == "__main__":
    unittest.main()
