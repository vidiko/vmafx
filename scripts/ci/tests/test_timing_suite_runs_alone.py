#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A CI step runs the Meson `timing` suite alone, one test at a time.

The `timing` suite holds a wall-clock budget (two frame periods, maintainer
decision Q-325) that only means something on an idle host, so
docs/development/test-suites.md runs it as its own step after every other
suite. The CPU legs of the build matrix ran it inside the whole-suite run, in
parallel with the other tests, and a docs-only pull request failed the budget
(issue 3896, run 50547724354 attempt 1).

The contract, over every run_meson_test.py command of every workflow:

- a command that runs the whole suite (no `--suite`, no named test) excludes
  the timing suite with `--no-suite timing`;
- a command that names the timing suite names no other suite and passes
  `--num-processes 1`.
"""

from __future__ import annotations

import importlib.util
import shlex
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
TIMING = "timing"


def load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SUITE = load(Path(__file__).with_name("test_meson_suite_checkout_history.py"), "suite_steps")


def option_values(words: list[str], option: str) -> list[str]:
    """The values of `option` (`--opt value` or `--opt=value`) among shell words."""
    values = []
    for i, word in enumerate(words):
        if word == option and i + 1 < len(words):
            values.append(words[i + 1])
        elif word.startswith(option + "="):
            values.append(word[len(option) + 1 :])
    return values


def command_problem(arguments: str) -> str:
    """Why one runner command breaks the contract, or "" when it keeps it.

    The arguments are split into words as the shell splits them, so quoting
    in any form (`"timing"`, `ti"ming"`, `--num-processes '1'`) is read as
    the runner receives it; an unbalanced quote is a problem of its own.
    """
    try:
        words = shlex.split(arguments)
    except ValueError:
        return "has an unbalanced quote, so its suites cannot be read"
    suites = option_values(words, "--suite")
    if TIMING in suites:
        if suites != [TIMING]:
            return "runs the timing suite next to " + ", ".join(s for s in suites if s != TIMING)
        if option_values(words, "--num-processes")[-1:] != ["1"]:
            return "runs the timing suite without --num-processes 1"
        return ""
    whole = not suites and not SUITE.NAMED_TEST.search(arguments)
    if whole and TIMING not in option_values(words, "--no-suite"):
        return "runs the whole suite without --no-suite timing"
    return ""


def timing_suites(arguments: str) -> list[str]:
    """The suites a runner command selects, as the shell passes them."""
    try:
        return option_values(shlex.split(arguments), "--suite")
    except ValueError:
        return []


def offenders(workflow: dict[str, Any], name: str) -> list[str]:
    out = []
    for job_id, job in (workflow.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            for arguments in SUITE.suite_commands(str(step.get("run", ""))):
                problem = command_problem(arguments)
                if problem:
                    out.append(f"{name}: job {job_id}, step {step.get('name', '?')}: {problem}")
    return out


def all_offenders() -> list[str]:
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        found += offenders(workflow, path.name)
    return found


class TimingSuiteRunsAlone(unittest.TestCase):
    def test_every_workflow_keeps_the_timing_suite_alone(self) -> None:
        self.assertEqual(all_offenders(), [])

    def test_the_build_matrix_runs_the_timing_suite(self) -> None:
        # The budget must still be held somewhere: the CPU legs run it alone.
        workflow = yaml.safe_load((WORKFLOWS / "libvmaf-build-matrix.yml").read_text())
        commands = [
            arguments
            for job in (workflow.get("jobs") or {}).values()
            for step in job.get("steps") or []
            for arguments in SUITE.suite_commands(str(step.get("run", "")))
        ]
        self.assertTrue(any(timing_suites(a) == [TIMING] for a in commands))

    def test_planted_whole_suite_without_exclusion_is_refused(self) -> None:
        self.assertIn("--no-suite timing", command_problem(" -- -C core/build --print-errorlogs"))

    def test_planted_whole_suite_with_exclusion_passes(self) -> None:
        self.assertEqual(command_problem(" -- -C core/build --no-suite timing"), "")
        self.assertEqual(command_problem(" -- -C core/build --no-suite=timing"), "")

    def test_planted_timing_next_to_fast_is_refused(self) -> None:
        problem = command_problem(" -- -C b --suite fast --suite timing --num-processes 1")
        self.assertIn("next to fast", problem)

    def test_planted_quoted_suites_are_read_as_the_shell_passes_them(self) -> None:
        problem = command_problem(' -- -C b --suite="fast" --suite="timing" --num-processes 1')
        self.assertIn("next to fast", problem)
        problem = command_problem(" -- -C b --suite 'timing' --suite fast --num-processes 1")
        self.assertIn("next to fast", problem)
        self.assertIn("--num-processes 1", command_problem(' -- -C b --suite="timing"'))
        self.assertEqual(command_problem(' -- -C b --suite="timing" --num-processes 1'), "")
        self.assertEqual(command_problem(" -- -C core/build --no-suite 'timing'"), "")
        problem = command_problem(""" -- -C b --suite ti"ming" --suite fast --num-processes 1""")
        self.assertIn("next to fast", problem)
        self.assertIn(
            "--num-processes 1", command_problem(""" -- -C b --suite=ti"ming" --num-processes 10""")
        )
        self.assertEqual(command_problem(" -- -C b --no-suite tim'ing'"), "")
        self.assertEqual(command_problem(' -- -C b --suite timing --num-processes "1"'), "")
        self.assertIn(
            "--num-processes 1", command_problem(' -- -C b --suite timing --num-processes "10"')
        )

    def test_planted_unbalanced_quote_is_refused(self) -> None:
        self.assertIn(
            "unbalanced quote", command_problem(' -- -C b --suite "timing --num-processes 1')
        )

    def test_the_presence_check_reads_quoted_suites(self) -> None:
        self.assertEqual(timing_suites(' -- -C b --suite="timing" --num-processes 1'), [TIMING])
        self.assertEqual(timing_suites(' -- -C b --suite "timing'), [])

    def test_planted_parallel_timing_is_refused(self) -> None:
        self.assertIn("--num-processes 1", command_problem(" -- -C b --suite timing"))
        self.assertIn(
            "--num-processes 1", command_problem(" -- -C b --suite timing --num-processes 10")
        )

    def test_boundary_named_test_and_other_suite_are_not_whole_runs(self) -> None:
        self.assertEqual(command_problem(" -- -C b test_icx_system_libm"), "")
        self.assertEqual(command_problem(" -- -C b --suite=dnn --print-errorlogs"), "")
        self.assertEqual(command_problem(" -- -C b --suite timing --num-processes 1"), "")


if __name__ == "__main__":
    unittest.main()
