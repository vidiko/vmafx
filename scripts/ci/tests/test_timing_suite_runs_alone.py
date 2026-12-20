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
import re
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
NO_SUITE = re.compile(r"--no-suite[= ](\S+)")
ONE_PROCESS = re.compile(r"--num-processes[= ]1(?!\S)")
TIMING = "timing"


def load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SUITE = load(Path(__file__).with_name("test_meson_suite_checkout_history.py"), "suite_steps")


def unquoted(values: list[str]) -> list[str]:
    """Suite names as the shell passes them: `"timing"` and `'timing'` are `timing`."""
    return [v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v for v in values]


def command_problem(arguments: str) -> str:
    """Why one runner command breaks the contract, or "" when it keeps it."""
    suites = unquoted(SUITE.SUITE.findall(arguments))
    if TIMING in suites:
        if suites != [TIMING]:
            return "runs the timing suite next to " + ", ".join(s for s in suites if s != TIMING)
        if not ONE_PROCESS.search(arguments):
            return "runs the timing suite without --num-processes 1"
        return ""
    whole = not suites and not SUITE.NAMED_TEST.search(arguments)
    if whole and TIMING not in unquoted(NO_SUITE.findall(arguments)):
        return "runs the whole suite without --no-suite timing"
    return ""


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
        self.assertTrue(any(SUITE.SUITE.findall(a) == [TIMING] for a in commands))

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
