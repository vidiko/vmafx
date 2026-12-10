#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for scripts/lib/shell_lines.py and the workflow gates that share it."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from scripts.lib.shell_lines import join_continuation_lines

ROOT = Path(__file__).resolve().parents[2]
SHARED_MODULE = "scripts.lib.shell_lines"
# Every workflow gate that reads backslash-continued run text (HISS-19: one implementation).
GATES = (
    ROOT / "scripts" / "ci" / "check_job_timeout_budget.py",
    ROOT / "scripts" / "ci" / "check_release_provenance_assets.py",
)


class JoinContinuationLinesTests(unittest.TestCase):
    def test_continued_command_becomes_one_line(self) -> None:
        text = "sudo apt-get \\\n  -o Acquire::Retries=30 \\\n  update\necho done\n"
        self.assertEqual(
            join_continuation_lines(text),
            ["sudo apt-get -o Acquire::Retries=30 update", "echo done"],
        )

    def test_leading_comment_lines_are_skipped(self) -> None:
        self.assertEqual(join_continuation_lines("# apt-get update\nmake\n"), ["make"])

    def test_comment_inside_a_continuation_is_kept(self) -> None:
        # Only a comment that starts a command is skipped; once a line is open, the
        # next physical line belongs to it.
        self.assertEqual(
            join_continuation_lines("run \\\n# not a comment\n"), ["run # not a comment"]
        )

    def test_empty_and_blank_text_yield_no_lines(self) -> None:
        for text in ("", "\n", "   \n\t\n"):
            with self.subTest(text=text):
                self.assertEqual(join_continuation_lines(text), [])

    def test_trailing_backslash_at_end_of_text_keeps_the_open_command(self) -> None:
        self.assertEqual(join_continuation_lines("apt-get install \\"), ["apt-get install"])


def _defines(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        for node in ast.walk(tree)
    )


def _imports_shared_helper(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == SHARED_MODULE
        and any(alias.name == "join_continuation_lines" for alias in node.names)
        for node in ast.walk(tree)
    )


class SharedHelperContractTests(unittest.TestCase):
    """Each gate imports the shared joiner and keeps no copy of it."""

    def test_gates_import_the_shared_helper(self) -> None:
        for gate in GATES:
            tree = ast.parse(gate.read_text(encoding="utf-8"), filename=str(gate))
            with self.subTest(gate=gate.name):
                self.assertFalse(
                    _defines(tree, "join_continuation_lines"), f"{gate.name} defines its own joiner"
                )
                self.assertTrue(
                    _imports_shared_helper(tree), f"{gate.name} does not import {SHARED_MODULE}"
                )


if __name__ == "__main__":
    unittest.main()
