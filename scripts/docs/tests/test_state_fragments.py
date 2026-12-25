#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A state change is one new file, applied to docs/state.md at landing (ADR-3668).

Cases: a row lands at the top of its section's table, `replaces:` moves a row,
a malformed or colliding fragment is refused, the row gate runs on the result,
two branches that each add a fragment merge without a conflict while two direct
edits do not, the render consumes its fragments, and the real ledger takes a
row in every section.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import state_fragments as sf

from scripts.docs.tests.test_render_at_landing import git, init_repository, python

ROOT = Path(__file__).resolve().parents[3]
LEDGER = """# State

_Updated: 2026-01-01 (older)._

## Open bugs

| Bug | Summary | Reproducer | Owner | Target |
|---|---|---|---|---|
| **T-OLD-OPEN** | still broken | `t` | me | 0.1 |

## Deferred (waiting on external dataset access)

| Bug ID | What | Trigger |

## Recently closed

| ID and symptom | Resolution | Source | Branch or PR | Date | Status |
| --- | --- | --- | --- | --- | --- |
| **T-OLD-CLOSED** | done | ADR | PR #1 | 2026-01-01 | closed |

## Confirmed not-affected (or already-fixed upstream of the fork's master)

| Report | Verdict | Verification |
|---|---|---|

## Deferred (waiting on external trigger)

| ID | Item | Why deferred | Trigger to start |
|---|---|---|---|
"""


def open_row(bug: str) -> str:
    return f"| **{bug}** | symptom | `t` | me | 0.1 |"


def closed_row(bug: str) -> str:
    return f"| **{bug}** | fixed | ADR | PR #2 | 2026-12-24 | closed |"


def fragment(section: str, row: str, replaces: str = "", updated: str = "") -> str:
    header = f"---\nsection: {section}\n" + (f"replaces: {replaces}\n" if replaces else "")
    return header + "---\n\n" + (f"{updated}\n\n" if updated else "") + row + "\n"


def apply(*contents: str, ledger: str = LEDGER) -> str:
    parsed = [sf.parse_fragment(f"f{i}.md", text) for i, text in enumerate(contents)]
    return sf.apply_all(ledger, parsed)


class Apply(unittest.TestCase):
    def test_a_row_lands_at_the_top_of_its_table(self) -> None:
        result = apply(fragment("open", open_row("T-NEW")))
        self.assertIn(f"|---|---|---|---|---|\n{open_row('T-NEW')}\n| **T-OLD-OPEN**", result)

    def test_updated_line_goes_above_the_newest(self) -> None:
        line = "_Updated: 2026-12-24 (new)._"
        result = apply(fragment("open", open_row("T-NEW"), updated=line))
        self.assertIn(f"{line}\n\n_Updated: 2026-01-01 (older)._", result)

    def test_replaces_moves_an_open_row_to_closed(self) -> None:
        result = apply(fragment("closed", closed_row("T-OLD-OPEN"), replaces="T-OLD-OPEN"))
        self.assertNotIn("still broken", result)
        self.assertEqual(result.count("**T-OLD-OPEN**"), 1)
        self.assertGreater(result.index("**T-OLD-OPEN**"), result.index("## Recently closed"))

    def test_a_table_without_separator_takes_a_row(self) -> None:
        result = apply(fragment("deferred-dataset", "| **T-DATA** | what | when |"))
        self.assertIn("| Bug ID | What | Trigger |\n| **T-DATA** | what | when |", result)

    def test_add_then_close_in_one_render(self) -> None:
        result = apply(
            fragment("open", open_row("T-NEW")),
            fragment("closed", closed_row("T-NEW"), replaces="T-NEW"),
        )
        self.assertEqual(result.count("**T-NEW**"), 1)

    def test_an_escaped_pipe_is_one_cell(self) -> None:
        row = "| **T-PIPE** | a \\| b | `t` | me | 0.1 |"
        self.assertIn(row, apply(fragment("open", row)))


class Refuse(unittest.TestCase):
    def refused(self, needle: str, *contents: str) -> None:
        with self.assertRaisesRegex(sf.FragmentError, needle):
            apply(*contents)

    def test_header_and_body(self) -> None:
        row = open_row("T-X")
        self.refused("header block", row)
        self.refused("section must be", fragment("opne", row))
        self.refused("keys are", "---\nsection: open\ncloses: T-X\n---\n" + row)
        self.refused("exactly one", fragment("open", row + "\n" + open_row("T-Y")))
        self.refused("exactly one", fragment("open", ""))
        self.refused("exactly one", fragment("open", "| **T-X** | unterminated"))
        self.refused("bug id", fragment("open", "| no id | a | b | c | d |"))
        self.refused("replaces must", fragment("open", row, replaces="T-A, T-B"))

    def test_cell_count_at_the_boundary(self) -> None:
        self.refused("4 cells", fragment("open", "| **T-X** | a | b | c |"))
        self.refused("6 cells", fragment("open", "| **T-X** | a | b | c | d | e |"))

    def test_an_id_that_has_a_row_needs_replaces(self) -> None:
        self.refused("add 'replaces: T-OLD-OPEN'", fragment("closed", closed_row("T-OLD-OPEN")))

    def test_replaces_must_name_a_row(self) -> None:
        self.refused("has 0 rows", fragment("closed", closed_row("T-X"), replaces="T-GONE"))

    def test_two_fragments_may_not_replace_one_row(self) -> None:
        move = fragment("closed", closed_row("T-OLD-OPEN"), replaces="T-OLD-OPEN")
        self.refused("both replace T-OLD-OPEN", move, move)


class Repository(unittest.TestCase):
    """A temporary repository that holds the scripts, the gate and a small ledger."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="vmafx-state-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for relative in (
            "scripts/docs/fragment-order.py",
            "scripts/docs/state_fragments.py",
            "scripts/ci/check-state-md-rows.sh",
        ):
            (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, self.root / relative)
        shutil.copytree(ROOT / "scripts/lib", self.root / "scripts/lib")
        (self.root / "scripts/__init__.py").write_text("")
        (self.root / "docs/state.d").mkdir(parents=True)
        (self.root / "docs/state.d/_README.md").write_text("# not a fragment\n")
        (self.root / "docs/state.md").write_text(LEDGER)
        init_repository(self.root)
        self.commit("start")

    def commit(self, message: str) -> None:
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)

    def add(self, name: str, content: str) -> None:
        (self.root / "docs/state.d" / name).write_text(content)
        self.commit(f"add {name}")

    def run_mode(self, *args: str) -> tuple[int, str]:
        result = python(self.root, "state_fragments.py", *args)
        return result.returncode, f"{result.stdout}{result.stderr}"

    def ledger(self) -> str:
        return (self.root / "docs/state.md").read_text()

    def branches(self, change) -> int:
        """Two branches from master each run `change`; the exit code of their merge."""
        for bug in ("T-LEFT", "T-RIGHT"):
            git(self.root, "switch", "-q", "-c", bug, "master")
            change(bug)
        return git(self.root, "merge", "--no-edit", "T-LEFT", check=False).returncode

    def test_two_branches_adding_an_entry_merge(self) -> None:
        def add_fragment(bug: str) -> None:
            updated = f"_Updated: 2026-12-24 ({bug})._"
            self.add(f"{bug}.md", fragment("open", open_row(bug), updated=updated))

        self.assertEqual(self.branches(add_fragment), 0)
        self.assertEqual(self.run_mode("--write")[0], 0)
        for bug in ("T-LEFT", "T-RIGHT"):
            self.assertEqual(self.ledger().count(f"**{bug}**"), 1)

    def test_two_direct_edits_conflict(self) -> None:
        def edit_ledger(bug: str) -> None:
            text = apply(fragment("open", open_row(bug)), ledger=self.ledger())
            (self.root / "docs/state.md").write_text(text)
            self.commit(f"edit {bug}")

        self.assertNotEqual(self.branches(edit_ledger), 0)

    def test_render_takes_the_oldest_first_and_consumes(self) -> None:
        self.add("z-first.md", fragment("open", open_row("T-FIRST")))
        self.add("a-second.md", fragment("open", open_row("T-SECOND")))
        self.assertEqual(self.run_mode("--check")[0], 1)
        self.assertEqual(self.run_mode("--write")[0], 0)
        rendered = self.ledger()
        self.assertLess(rendered.index("T-SECOND"), rendered.index("T-FIRST"))
        left = sorted(p.name for p in (self.root / "docs/state.d").iterdir())
        self.assertEqual(left, ["_README.md"])
        self.assertEqual(self.run_mode("--write")[0], 0)
        self.assertEqual(self.ledger(), rendered)
        self.assertEqual(self.run_mode("--check")[0], 0)

    def test_lint_runs_the_row_gate_on_the_result_and_writes_nothing(self) -> None:
        self.add("wrong.md", fragment("open", "| **T-WRONG** | a | b | c | closed |"))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("check-state-md-rows", out)
        self.assertEqual(self.ledger(), LEDGER)
        self.assertEqual(self.run_mode("--write")[0], 1)
        self.assertTrue((self.root / "docs/state.d/wrong.md").is_file())

    def test_a_direct_edit_of_the_row_is_reported(self) -> None:
        self.add("new.md", fragment("open", open_row("T-OLD-OPEN")))
        code, out = self.run_mode("--lint")
        self.assertEqual(code, 1, out)
        self.assertIn("replaces: T-OLD-OPEN", out)

    def test_verify_render_accepts_the_render_and_nothing_else(self) -> None:
        self.add("new.md", fragment("open", open_row("T-NEW")))
        base = str(git(self.root, "rev-parse", "HEAD").stdout).strip()
        self.assertEqual(self.run_mode("--write")[0], 0)
        self.assertEqual(self.run_mode("--verify-render", base)[0], 0)
        (self.root / "docs/state.md").write_text(self.ledger() + "\nhand edit\n")
        self.assertEqual(self.run_mode("--verify-render", base)[0], 1)


class RealLedger(unittest.TestCase):
    def test_every_section_takes_a_row(self) -> None:
        ledger = (ROOT / "docs/state.md").read_text(encoding="utf-8")
        cells = {"open": 5, "closed": 6, "not-affected": 3}
        cells.update({"deferred-dataset": 3, "deferred-trigger": 4})
        self.assertEqual(set(cells), set(sf.SECTIONS))
        rows = [
            fragment(section, f"| **T-PROBE-{i}** " + "| x " * (count - 1) + "|")
            for i, (section, count) in enumerate(cells.items())
        ]
        result = apply(*rows, ledger=ledger)
        sf.row_gate(result)
        self.assertEqual(len(result.split("\n")), len(ledger.split("\n")) + len(cells))


if __name__ == "__main__":
    unittest.main()
