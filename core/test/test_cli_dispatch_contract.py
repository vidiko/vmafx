# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Every CLI option handled in a cli_parse.cpp switch helper is routed there.

Prevents adding a case ARG_...: arm to a handle_*() switch in
core/tools/cli_parse.cpp without adding the matching case label to the dispatch
group in process_single_cli_opt(), which causes getopt_long() to accept the
option while the parser ignores it. Helpers invoked outside switch case groups
(handle_primary_cli_opt, handle_conversion_cli_opt) are excluded by design.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI_PARSE_CPP = ROOT / "core" / "tools" / "cli_parse.cpp"

CASE_LABEL_RE = re.compile(r"case\s+(ARG_[A-Z0-9_]+|'.'):")
HANDLE_CALL_RE = re.compile(r"(handle_[a-z0-9_]+)\s*\(")
HANDLED_ARG_RE = re.compile(r"\bcase\s+(ARG_[A-Z0-9_]+)\s*:")

EXPECTED_ROUTED_HELPERS: frozenset[str] = frozenset(
    {
        "handle_frame_flag",
        "handle_backend_device_flag",
        "handle_tiny_flag",
        "handle_misc_flag",
    }
)

SYNTHETIC_CPP = """
bool handle_outside_flag(const int o)
{
    switch (o) {
    case ARG_OUTSIDE_ONLY:
        return true;
    default:
        return false;
    }
}

void handle_split_flag(const int o)
{
    switch (o) {
    case ARG_SPLIT_FIRST:
    case ARG_SPLIT_SECOND:
        break;
    default:
        break;
    }
}

void process_single_cli_opt(const int o)
{
    if (handle_outside_flag(o))
        return;

    switch (o) {
    case ARG_SPLIT_FIRST:
        handle_split_flag(o);
        break;
    case ARG_INLINE_ONLY:
        break;
    case ARG_SPLIT_SECOND:
        handle_split_flag(o);
        break;
    default:
        break;
    }
}
"""


def function_body(text: str, name: str) -> str:
    """Return the body of the column-0 definition of name; indented call sites never match."""
    pattern = re.compile(rf"(?m)^[^\s#/][^\n]*?\b{re.escape(name)}\s*\([^;{{]*\)\s*\{{")
    match = pattern.search(text)
    if match is None:
        msg = f"function definition not found: {name}"
        raise ValueError(msg)
    start = match.end()
    depth = 1
    for idx in range(start, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:idx]
    msg = f"unbalanced braces in function definition: {name}"
    raise ValueError(msg)


def routed_labels(body: str) -> dict[str, set[str]]:
    """Map each switch-routed handle_* helper in body to its routed case labels."""
    routed: dict[str, set[str]] = {}
    pending: list[str] = []
    for raw_line in body.splitlines():
        stripped = raw_line.split("//", 1)[0].strip()
        case_match = CASE_LABEL_RE.fullmatch(stripped)
        if case_match is not None:
            pending.append(case_match.group(1))
            continue
        call_match = HANDLE_CALL_RE.match(stripped)
        if call_match is not None and pending:
            routed.setdefault(call_match.group(1), set()).update(pending)
        if stripped.startswith(("break", "return")):
            pending = []
    return routed


def unrouted_options(text: str) -> list[str]:
    """Return sorted '<helper>: <ARG_...>' items handled by a helper but unrouted."""
    routed = routed_labels(function_body(text, "process_single_cli_opt"))
    findings: list[str] = []
    for helper, labels in sorted(routed.items()):
        helper_body = function_body(text, helper)
        lines = [line.split("//", 1)[0] for line in helper_body.splitlines()]
        handled = set(HANDLED_ARG_RE.findall("\n".join(lines)))
        for arg in sorted(handled - labels):
            findings.append(f"{helper}: {arg}")
    return findings


def _drop_first_dispatch_line(text: str, target_stripped: str) -> str:
    """Remove the first line matching target_stripped inside process_single_cli_opt."""
    body = function_body(text, "process_single_cli_opt")
    kept: list[str] = []
    removed = False
    for line in body.splitlines(keepends=True):
        if not removed and line.strip() == target_stripped:
            removed = True
            continue
        kept.append(line)
    if not removed:
        msg = f"line not found in process_single_cli_opt: {target_stripped}"
        raise ValueError(msg)
    return text.replace(body, "".join(kept), 1)


class CliDispatchContract(unittest.TestCase):
    """Contract tests for switch-routed handle_* helpers in cli_parse.cpp."""

    def test_all_switch_helper_options_are_routed(self) -> None:
        """Every real handle_* case label in cli_parse.cpp is routed by dispatch."""
        text = CLI_PARSE_CPP.read_text(encoding="utf-8")
        routed = routed_labels(function_body(text, "process_single_cli_opt"))
        self.assertTrue(EXPECTED_ROUTED_HELPERS.issubset(routed.keys()))
        self.assertNotIn("handle_primary_cli_opt", routed)
        self.assertNotIn("handle_conversion_cli_opt", routed)
        self.assertEqual(unrouted_options(text), [])

    def test_dropping_routed_case_label_reports_helper_and_arg(self) -> None:
        """Removing case ARG_NO_SYCL: from process_single_cli_opt is caught."""
        text = CLI_PARSE_CPP.read_text(encoding="utf-8")
        mutated = _drop_first_dispatch_line(text, "case ARG_NO_SYCL:")
        expected = ["handle_backend_device_flag: ARG_NO_SYCL"]
        self.assertEqual(unrouted_options(mutated), expected)

    def test_split_case_groups_and_outside_helpers_in_synthetic_cpp(self) -> None:
        """Split case groups merge cleanly and non-switch helpers stay unchecked."""
        body = function_body(SYNTHETIC_CPP, "process_single_cli_opt")
        routed = routed_labels(body)
        expected = {"handle_split_flag": {"ARG_SPLIT_FIRST", "ARG_SPLIT_SECOND"}}
        self.assertEqual(routed, expected)
        self.assertEqual(unrouted_options(SYNTHETIC_CPP), [])

    def test_function_body_rejects_missing_or_unbalanced_definition(self) -> None:
        """Missing or brace-unbalanced definitions raise ValueError with the name."""
        with self.assertRaisesRegex(ValueError, "missing_fn"):
            function_body("void present_fn(int o) { return; }\n", "missing_fn")
        with self.assertRaisesRegex(ValueError, "unbalanced_fn"):
            function_body("void unbalanced_fn(int o) { if (o) {\n", "unbalanced_fn")

    def test_function_body_skips_call_site_before_definition(self) -> None:
        """An indented 'if (name(o)) {' call above the definition is not taken as it."""
        text = (
            "void caller(int o)\n{\n    if (target_fn(o)) {\n        o++;\n    }\n}\n"
            "void target_fn(int o)\n{\n    return;\n}\n"
        )
        self.assertEqual(function_body(text, "target_fn"), "\n    return;\n")


if __name__ == "__main__":
    unittest.main()
