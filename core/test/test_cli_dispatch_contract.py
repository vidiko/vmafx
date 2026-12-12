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

HANDLED_ARG_RE = re.compile(r"\bcase\s+(ARG_[A-Z0-9_]+)\s*:")
DISPATCH_TOKEN_RE = re.compile(
    r"(?P<case>\bcase\s+(?P<label>ARG_[A-Z0-9_]+|'.')\s*:)"
    r"|(?P<default>\bdefault\s*:)"
    r"|(?P<handle>\b(?P<helper>handle_[a-z0-9_]+)\s*\()"
    r"|(?P<term>\b(?:break|return)\b)"
)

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


SYNTHETIC_INLINE_CPP = """
void handle_inline_flag(const int o)
{
    switch (o) {
    case ARG_INLINE_ONLY:
    case ARG_INLINE_EXTRA:
        break;
    default:
        break;
    }
}

void process_single_cli_opt(const int o)
{
    switch (o) {
    case ARG_INLINE_ONLY: handle_inline_flag(o); break;
    default:
        break;
    }
}
"""

SYNTHETIC_MALFORMED_CPP = """
void process_single_cli_opt(const int o)
{
    switch (o) {
    case ARG_MALFORMED
        break;
    default:
        break;
    }
}
"""

SYNTHETIC_BLOCK_COMMENT_CPP = """
void process_single_cli_opt(const int o)
{
    /* case ARG_COMMENTED: handle_commented(o); break; */
    switch (o) {
    default:
        break;
    }
}
"""

SYNTHETIC_CASE_IN_IDENTIFIER_CPP = """
void handle_word_boundary_flag(const int o)
{
    switch (o) {
    case ARG_WORD_BOUNDARY:
        break;
    default:
        break;
    }
}

void process_single_cli_opt(const int o)
{
    switch (o) {
    case ARG_WORD_BOUNDARY:
        settings->use_case = 1;
        settings->use_default_model = 1;
        handle_word_boundary_flag(o);
        break;
    default:
        break;
    }
}
"""

SYNTHETIC_STRING_DISPATCH_CPP = """
void handle_string_flag(const int o)
{
    switch (o) {
    case ARG_STRING_FIRST:
    case ARG_STRING_SECOND:
    case ARG_STRING_THIRD:
        break;
    default:
        break;
    }
}

void process_single_cli_opt(const int o)
{
    switch (o) {
    case ARG_STRING_FIRST:
        handle_string_flag(o);
        break;
    case ARG_STRING_SECOND:
        log_msg("case ARG_STRING_THIRD: handle_string_flag(o);");
        break;
    default:
        break;
    }
}
"""


SYNTHETIC_CHAR_LITERAL_CPP = """
void handle_inline_flag(const int o)
{
    switch (o) {
    case ARG_INLINE_ONLY:
    case ARG_INLINE_EXTRA:
        break;
    default:
        break;
    }
}

void process_single_cli_opt(const int o)
{
    switch (o) {
    case ARG_INLINE_ONLY:
        sep = '"';
        handle_inline_flag(o);
        break;
    case ARG_INLINE_EXTRA:
        log_msg("z");
        break;
    default:
        break;
    }
}
"""


def _read_cpp_string(text: str, index: int) -> tuple[str, int]:
    """Copy a C/C++ string or character literal, including its quotes."""
    quote = text[index]
    out = [quote]
    index += 1
    while index < len(text):
        out.append(text[index])
        if text[index] == "\\" and index + 1 < len(text):
            index += 1
            out.append(text[index])
        elif text[index] == quote:
            index += 1
            break
        index += 1
    return "".join(out), index


def _skip_cpp_block_comment(text: str, index: int) -> tuple[str, int]:
    """Return spaces/newlines for a block comment, preserving offsets."""
    out = ["  "]
    index += 2
    while index < len(text) and not text.startswith("*/", index):
        out.append("\n" if text[index] == "\n" else " ")
        index += 1
    if index < len(text):
        out.extend("  ")
        index += 2
    return "".join(out), index


def _strip_cpp_comments(text: str, *, blank_strings: bool = False) -> str:
    """Blank C/C++ comments while preserving strings, newlines and offsets."""
    out: list[str] = []
    index = 0
    while index < len(text):
        if text.startswith("//", index):
            while index < len(text) and text[index] != "\n":
                out.append(" ")
                index += 1
        elif text.startswith("/*", index):
            chunk, index = _skip_cpp_block_comment(text, index)
            out.append(chunk)
        elif text[index] in "'\"":
            chunk, index = _read_cpp_string(text, index)
            if blank_strings and chunk.startswith('"'):
                chunk = '"' + "".join("\n" if ch == "\n" else " " for ch in chunk[1:-1]) + '"'
            out.append(chunk)
        else:
            out.append(text[index])
            index += 1
    return "".join(out)


def function_body(text: str, name: str) -> str:
    """Return the body of the column-0 definition of name; indented call sites never match."""
    pattern = re.compile(rf"(?m)^[^\s#/][^\n]*?\b{re.escape(name)}\s*\([^;{{]*\)\s*\{{")
    masked = _strip_cpp_comments(text)
    match = pattern.search(masked)
    if match is None:
        msg = f"function definition not found: {name}"
        raise ValueError(msg)
    start = match.end()
    depth = 1
    for idx in range(start, len(masked)):
        ch = masked[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:idx]
    msg = f"unbalanced braces in function definition: {name}"
    raise ValueError(msg)


def routed_labels(body: str) -> dict[str, set[str]]:
    """Map each switch-routed handle_* helper in body to its routed case labels.

    Handles both split groups and the inline ``case ARG_X: handle_x(o); break;``
    form. A switch line the tokenizer cannot classify raises instead of silently
    dropping the helper from the contract.
    """
    routed: dict[str, set[str]] = {}
    pending: list[str] = []
    scanned = _strip_cpp_comments(body, blank_strings=True)
    for raw_line in scanned.splitlines():
        stripped = raw_line.strip()
        if re.search(r"\b(?:case|default)\b", stripped) and (
            DISPATCH_TOKEN_RE.search(stripped) is None
        ):
            raise ValueError(f"unparsed switch line: {stripped!r}")
        for match in DISPATCH_TOKEN_RE.finditer(stripped):
            if match.group("case") is not None:
                pending.append(match.group("label"))
            elif match.group("default") is not None:
                pending = []
            elif match.group("handle") is not None and pending:
                routed.setdefault(match.group("helper"), set()).update(pending)
            elif match.group("term") is not None:
                pending = []
    return routed


def unrouted_options(text: str) -> list[str]:
    """Return sorted '<helper>: <ARG_...>' items handled by a helper but unrouted."""
    routed = routed_labels(function_body(text, "process_single_cli_opt"))
    findings: list[str] = []
    for helper, labels in sorted(routed.items()):
        helper_body = function_body(text, helper)
        lines = _strip_cpp_comments(helper_body).splitlines()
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

    def test_inline_case_and_handle_call_are_routed(self) -> None:
        """The inline 'case ARG_X: handle_x(o); break;' form is routed."""
        body = function_body(SYNTHETIC_INLINE_CPP, "process_single_cli_opt")
        routed = routed_labels(body)
        self.assertEqual(routed, {"handle_inline_flag": {"ARG_INLINE_ONLY"}})
        self.assertEqual(
            unrouted_options(SYNTHETIC_INLINE_CPP),
            ["handle_inline_flag: ARG_INLINE_EXTRA"],
        )

    def test_unparsed_switch_line_is_rejected(self) -> None:
        """A case line without a recognized label/colon fails instead of being ignored."""
        body = function_body(SYNTHETIC_MALFORMED_CPP, "process_single_cli_opt")
        with self.assertRaisesRegex(ValueError, "unparsed switch line"):
            routed_labels(body)

    def test_block_comment_text_is_not_routed(self) -> None:
        """Dispatch-like text inside a block comment is not a live case arm."""
        body = function_body(SYNTHETIC_BLOCK_COMMENT_CPP, "process_single_cli_opt")
        self.assertEqual(routed_labels(body), {})

    def test_case_and_default_substrings_in_identifiers_are_not_switch_lines(self) -> None:
        """use_case and use_default_model do not trigger the unparsed-line guard."""
        body = function_body(SYNTHETIC_CASE_IN_IDENTIFIER_CPP, "process_single_cli_opt")
        self.assertEqual(routed_labels(body), {"handle_word_boundary_flag": {"ARG_WORD_BOUNDARY"}})
        self.assertEqual(unrouted_options(SYNTHETIC_CASE_IN_IDENTIFIER_CPP), [])

    def test_dispatch_text_in_double_quoted_string_is_not_routed(self) -> None:
        """A string literal containing a case arm and helper call routes nothing."""
        body = function_body(SYNTHETIC_STRING_DISPATCH_CPP, "process_single_cli_opt")
        self.assertEqual(routed_labels(body), {"handle_string_flag": {"ARG_STRING_FIRST"}})
        self.assertEqual(
            unrouted_options(SYNTHETIC_STRING_DISPATCH_CPP),
            [
                "handle_string_flag: ARG_STRING_SECOND",
                "handle_string_flag: ARG_STRING_THIRD",
            ],
        )

    def test_character_literal_with_quote_does_not_open_a_string(self) -> None:
        """A '"' character literal before a routed call does not blank later arms."""
        body = function_body(SYNTHETIC_CHAR_LITERAL_CPP, "process_single_cli_opt")
        self.assertEqual(routed_labels(body), {"handle_inline_flag": {"ARG_INLINE_ONLY"}})
        self.assertEqual(
            unrouted_options(SYNTHETIC_CHAR_LITERAL_CPP),
            ["handle_inline_flag: ARG_INLINE_EXTRA"],
        )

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
