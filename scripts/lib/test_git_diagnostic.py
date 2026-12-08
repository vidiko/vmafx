#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for scripts/lib/git_diagnostic.py and the gates that share it."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from scripts.lib.git_diagnostic import GIT_DIAGNOSTIC_LIMIT, git_diagnostic

ROOT = Path(__file__).resolve().parents[2]
SHARED_MODULE = "scripts.lib.git_diagnostic"
# Every gate that quotes Git output in its error messages (HISS-19: one implementation).
GATES = (
    ROOT / "scripts" / "ci" / "check-adr-status-drift.py",
    ROOT / "scripts" / "ci" / "check-source-adr-citations.py",
)


class GitDiagnosticTests(unittest.TestCase):
    def test_empty_output_reads_no_diagnostic(self) -> None:
        for output in (None, "", b"", " \n\t "):
            with self.subTest(output=output):
                self.assertEqual(git_diagnostic(output), "no diagnostic")

    def test_whitespace_collapses_to_one_line(self) -> None:
        self.assertEqual(git_diagnostic("fatal:  bad\n\trevision\r\n"), "fatal: bad revision")

    def test_invalid_utf8_is_replaced(self) -> None:
        expected = "fatal: \N{REPLACEMENT CHARACTER} path"
        self.assertEqual(git_diagnostic(b"fatal: \xff path"), expected)

    def test_text_is_cut_at_the_limit(self) -> None:
        text = "x" * (GIT_DIAGNOSTIC_LIMIT + 50)
        self.assertEqual(git_diagnostic(text), "x" * GIT_DIAGNOSTIC_LIMIT)

    def test_bytes_are_cut_at_the_limit_before_decoding(self) -> None:
        # The cut splits the two-byte UTF-8 sequence C3 A9, so C3 decodes to U+FFFD.
        raw = b"a" * (GIT_DIAGNOSTIC_LIMIT - 1) + b"\xc3\xa9"
        expected = "a" * (GIT_DIAGNOSTIC_LIMIT - 1) + "\N{REPLACEMENT CHARACTER}"
        self.assertEqual(git_diagnostic(raw), expected)


def _local_definitions(tree: ast.AST, name: str) -> list[int]:
    """Line numbers where the module defines a function or assigns a name."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = [node.name]
        elif isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        else:
            continue
        if name in names:
            lines.append(node.lineno)
    return lines


def _imports_shared_helper(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == SHARED_MODULE
        and any(alias.name == "git_diagnostic" for alias in node.names)
        for node in ast.walk(tree)
    )


class SharedHelperContractTests(unittest.TestCase):
    """Each gate imports the shared formatter and keeps no copy of it."""

    def test_gates_import_the_shared_helper(self) -> None:
        for gate in GATES:
            tree = ast.parse(gate.read_text(encoding="utf-8"), filename=str(gate))
            with self.subTest(gate=gate.name):
                for name in ("git_diagnostic", "GIT_DIAGNOSTIC_LIMIT"):
                    self.assertEqual(
                        _local_definitions(tree, name), [], f"{gate.name} defines its own {name}"
                    )
                self.assertTrue(
                    _imports_shared_helper(tree),
                    f"{gate.name} does not import git_diagnostic from {SHARED_MODULE}",
                )


if __name__ == "__main__":
    unittest.main()
