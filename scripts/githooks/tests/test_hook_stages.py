#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Verify .pre-commit-config.yaml keeps stage-less hooks out of commit-msg.

Without a top-level ``default_stages``, pre-commit defaults every stage-less
hook to every stage, so ``commit-msg`` runs repository-wide ``always_run``
checks a second time (and fails in shallow clones on history-dependent hooks
such as ``check-adr-status-drift``).
"""

from __future__ import annotations

import copy
import unittest
from collections.abc import Hashable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
PRECOMMIT_CONFIG = ROOT / ".pre-commit-config.yaml"
EXPECTED_DEFAULT_STAGES: list[str] = ["pre-commit", "pre-push", "manual"]
EXPECTED_COMMIT_MSG_HOOKS: frozenset[str] = frozenset({"conventional-pre-commit"})
PRE_COMMIT_ALL_STAGES: tuple[str, ...] = (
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
MAX_YAML_NODES = 100_000
MAX_REPOS = 512
MAX_HOOKS_PER_REPO = 2_048


def _check_unique_mapping_keys(mapping: Any, loader: Any) -> None:
    """Refuse duplicate or unhashable keys in one composed YAML MappingNode."""
    loader.flatten_mapping(mapping)
    if len(mapping.value) > MAX_YAML_NODES:
        raise ValueError(f"YAML mapping exceeds {MAX_YAML_NODES} entries")
    seen: set[Hashable] = set()
    for key_node, _ in mapping.value[:MAX_YAML_NODES]:
        if isinstance(key_node, yaml.CollectionNode):
            raise ValueError("unhashable collection key in YAML mapping")
        key: object = loader.construct_object(key_node, deep=False)
        if not isinstance(key, Hashable):
            raise ValueError("unhashable scalar key in YAML mapping")
        if key in seen:
            line = int(key_node.start_mark.line) + 1
            raise ValueError(f"duplicate YAML mapping key {key!r} at line {line}")
        seen.add(key)


def _child_collections(node: Any) -> list[Any]:
    """Return direct child CollectionNodes of a sequence or mapping node."""
    if isinstance(node, yaml.SequenceNode):
        if len(node.value) > MAX_YAML_NODES:
            raise ValueError(f"YAML sequence exceeds {MAX_YAML_NODES} items")
        return [
            item for item in node.value[:MAX_YAML_NODES] if isinstance(item, yaml.CollectionNode)
        ]
    if isinstance(node, yaml.MappingNode):
        return [
            val for _, val in node.value[:MAX_YAML_NODES] if isinstance(val, yaml.CollectionNode)
        ]
    return []


def load_yaml_mapping(text: str) -> dict[str, Any]:
    """Parse a YAML mapping while refusing duplicate keys at every nesting level."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if isinstance(root, yaml.CollectionNode):
        loader = yaml.SafeLoader("")
        try:
            stack: list[Any] = [root]
            visited: set[int] = {id(root)}
            for _ in range(MAX_YAML_NODES):
                if not stack:
                    break
                current = stack.pop()
                if isinstance(current, yaml.MappingNode):
                    _check_unique_mapping_keys(current, loader)
                for child in reversed(_child_collections(current)):
                    if id(child) not in visited:
                        visited.add(id(child))
                        stack.append(child)
            else:
                raise ValueError(f"YAML document exceeds {MAX_YAML_NODES} collection nodes")
        finally:
            loader.dispose()
    loaded = yaml.safe_load(text)
    if not isinstance(loaded, dict):
        raise TypeError("top-level YAML document must be a mapping")
    return loaded


def load_precommit_config(path: Path = PRECOMMIT_CONFIG) -> dict[str, Any]:
    """Load .pre-commit-config.yaml with duplicate mapping keys refused."""
    return load_yaml_mapping(path.read_text(encoding="utf-8"))


def _effective_default_stages(config: Mapping[str, Any]) -> Sequence[str]:
    """Return configured default_stages or pre-commit's every-stage default."""
    if "default_stages" not in config:
        return PRE_COMMIT_ALL_STAGES
    raw = config["default_stages"]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [str(stage) for stage in raw]
    return PRE_COMMIT_ALL_STAGES


def effective_commit_msg_hooks(config: Mapping[str, Any]) -> set[str]:
    """Return hook ids whose effective stages include commit-msg."""
    fallback = _effective_default_stages(config)
    repos = config.get("repos", [])
    if not isinstance(repos, list) or len(repos) > MAX_REPOS:
        raise ValueError(f"repos must be a list of at most {MAX_REPOS} entries")
    selected: set[str] = set()
    for repo in repos[:MAX_REPOS]:
        hooks = repo.get("hooks", [])
        if not isinstance(hooks, list) or len(hooks) > MAX_HOOKS_PER_REPO:
            raise ValueError(f"hooks must be a list of at most {MAX_HOOKS_PER_REPO} entries")
        for hook in hooks[:MAX_HOOKS_PER_REPO]:
            raw_stages = hook.get("stages")
            stages = raw_stages if raw_stages else fallback
            if (
                isinstance(stages, Sequence)
                and not isinstance(stages, (str, bytes))
                and "commit-msg" in stages
            ):
                selected.add(str(hook["id"]))
    return selected


def commit_msg_stage_problems(config: Mapping[str, Any]) -> list[str]:
    """Return stage-scoping problems for .pre-commit-config.yaml (empty when valid)."""
    problems: list[str] = []
    if "default_stages" not in config:
        problems.append(f"default_stages is missing; expected {EXPECTED_DEFAULT_STAGES!r}")
    elif config["default_stages"] != EXPECTED_DEFAULT_STAGES:
        problems.append(
            f"default_stages must be {EXPECTED_DEFAULT_STAGES!r}, got {config['default_stages']!r}"
        )
    actual = effective_commit_msg_hooks(config)
    problems.extend(
        f"missing commit-msg hook: {hook_id}"
        for hook_id in sorted(EXPECTED_COMMIT_MSG_HOOKS - actual)
    )
    problems.extend(
        f"unexpected commit-msg hook: {hook_id}"
        for hook_id in sorted(actual - EXPECTED_COMMIT_MSG_HOOKS)
    )
    return problems


def _find_hook(config: Mapping[str, Any], hook_id: str) -> dict[str, Any]:
    """Locate one hook dict by id inside a parsed pre-commit config."""
    repos = config.get("repos", [])
    for repo in repos[:MAX_REPOS]:
        for hook in repo.get("hooks", [])[:MAX_HOOKS_PER_REPO]:
            if hook.get("id") == hook_id:
                result: dict[str, Any] = hook
                return result
    raise KeyError(f"hook {hook_id!r} not found")


class HookStageScopeTests(unittest.TestCase):
    """Positive, negative, and boundary checks for commit-msg hook scoping."""

    maxDiff = None

    def test_shipped_config_runs_only_conventional_pre_commit_at_commit_msg(self) -> None:
        """Positive: default_stages and effective commit-msg hooks match the contract."""
        config = load_precommit_config()
        self.assertEqual(commit_msg_stage_problems(config), [])
        self.assertEqual(config["default_stages"], ["pre-commit", "pre-push", "manual"])
        effective = {
            hook["id"]
            for repo in config["repos"]
            for hook in repo["hooks"]
            if "commit-msg" in (hook.get("stages") or config["default_stages"])
        }
        self.assertEqual(effective, {"conventional-pre-commit"})

    def test_missing_default_stages_reports_stage_less_hooks(self) -> None:
        """Negative: removing default_stages exposes stage-less hooks including check-adr-status-drift."""
        config = load_precommit_config()
        mutated = copy.deepcopy(config)
        mutated.pop("default_stages", None)
        expected_ids = sorted(
            {
                hook["id"]
                for repo in config["repos"]
                for hook in repo["hooks"]
                if not hook.get("stages")
            }
        )
        self.assertIn("check-adr-status-drift", expected_ids)
        expected = [
            f"default_stages is missing; expected {EXPECTED_DEFAULT_STAGES!r}",
            *(f"unexpected commit-msg hook: {hook_id}" for hook_id in expected_ids),
        ]
        self.assertEqual(commit_msg_stage_problems(mutated), expected)

    def test_boundary_single_always_run_commit_msg_hook_and_minimal_valid_config(self) -> None:
        """Boundary: one stage-less always_run hook given commit-msg fails by id; minimal config passes."""
        mutated = copy.deepcopy(load_precommit_config())
        mutated["default_stages"] = list(EXPECTED_DEFAULT_STAGES)
        drift_hook = _find_hook(mutated, "check-adr-status-drift")
        self.assertNotIn("stages", drift_hook)
        self.assertIs(drift_hook.get("always_run"), True)
        drift_hook["stages"] = ["commit-msg"]
        self.assertEqual(
            commit_msg_stage_problems(mutated),
            ["unexpected commit-msg hook: check-adr-status-drift"],
        )

        minimal: dict[str, Any] = {
            "default_stages": ["pre-commit", "pre-push", "manual"],
            "repos": [
                {
                    "repo": "https://github.com/compilerla/conventional-pre-commit",
                    "rev": "v4.5.0",
                    "hooks": [{"id": "conventional-pre-commit", "stages": ["commit-msg"]}],
                },
                {
                    "repo": "local",
                    "hooks": [{"id": "check-adr-status-drift", "always_run": True}],
                },
            ],
        }
        self.assertEqual(commit_msg_stage_problems(minimal), [])
        self.assertEqual(effective_commit_msg_hooks(minimal), {"conventional-pre-commit"})

    def test_yaml_loader_refuses_duplicate_mapping_keys(self) -> None:
        """Loader rejects duplicate keys at top level and in nested hook mappings."""
        with self.assertRaisesRegex(
            ValueError, r"duplicate YAML mapping key 'default_stages' at line 2"
        ):
            load_yaml_mapping("default_stages: [pre-commit]\ndefault_stages: [pre-push]\n")
        nested_dup = (
            "repos:\n"
            "  - repo: local\n"
            "    hooks:\n"
            "      - id: demo\n"
            "        stages: [pre-commit]\n"
            '        "stages": [commit-msg]\n'
        )
        with self.assertRaisesRegex(ValueError, r"duplicate YAML mapping key 'stages' at line 6"):
            load_yaml_mapping(nested_dup)
        with self.assertRaisesRegex(TypeError, r"top-level YAML document must be a mapping"):
            load_yaml_mapping("- item\n")


if __name__ == "__main__":
    unittest.main()
