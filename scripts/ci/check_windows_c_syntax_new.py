#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Report new Windows C compiler diagnostics in changed core/*.c sources.

Linux jobs do not compile Windows-gated translation units under `core/` (`_WIN32`
sources or targets inside `if host_machine.system() == 'windows'` blocks in
`meson.build`). In PR 3725, `core/test/test_mkdirp_root_lookups.c` failed the
Windows UCRT64 `-Werror` build on struct table initializer mismatches after
passing Linux checks and review.

For each changed Windows-gated `core/**/*.c` file, this check compiles the head
copy and (when head emits diagnostics) the merge-base copy with
`zig cc -target x86_64-windows-gnu -Wall -Wextra` in the C mode `core/meson.build`
selects (first accepted `c_std` entry), using include paths and defines read from
`core/**/meson.build` plus a minimal stand-in `config.h`
and `vcs_version.h`. The check reports warnings and errors absent from the
merge-base copy. The reader can miss target-specific defines and report false
positives. Findings are advisory until issue 3854 replaces the reader with
Meson introspection and makes the check blocking. Windows CI remains blocking.

A file every platform builds and that holds no `_WIN32` token is out of scope:
the Linux jobs compile the same code.

The `meson.build` reader can also skip files that Windows CI compiles.

- The `else` arm of `if host_machine.system() != 'windows'` reads as ungated, so a
  token-free source of a Windows-only target in that arm is skipped.
- A `subdir()` child sees a copy of the parent variables, but its own assignments do
  not flow back: a parent target that names a list the child fills finds no sources.

The default exit status is 0 even for new diagnostics or new fatal compile
errors. `--strict` exits 1 on those findings. Check faults exit 2 in both modes.
"""

from __future__ import annotations

import argparse
import collections
import importlib.util
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import extract_tree_blobs
from scripts.lib.new_scanner_findings import (
    Comparison,
    Finding,
    ToolError,
    added_findings,
    comparison_arguments,
    revision_entries,
)
from scripts.lib.safe_subprocess import run as run_command

COMPILE_TIMEOUT_SECONDS = 180
MAX_COMPILE_OUTPUT_BYTES = 8 * 1_048_576
MAX_MESON_BYTES = 2 * 1_048_576
MAX_MESON_FILES = 256
MAX_MESON_STATEMENTS = 20_000
MAX_SUPPORT_FILES = 10_000
MAX_CHANGED_FILES = 10_000
MAX_DIAG_LINES = 10_000
MAX_INCLUDE_DIRS = 128
MIN_QUOTED_LEN = 2

# Stand-in for core/src/meson.build's configure_file(output: 'config.h') and
# core/include/meson.build's configure_file(output: 'vcs_version.h'). Meson
# generates both in a configured build directory that a pre-commit syntax check
# does not run. Core headers (cpu.h, feature_extractor.h, built_in_model_data.h,
# brisque_model.h, simd_bitexact_test.h, tiny_ai_test_template.h) evaluate these
# configuration macros with `#if` rather than `#ifdef`, so each macro needs an
# explicit 0/1 value matching the x86_64-windows-gnu target.
STANDIN_CONFIG_H = """\
#ifndef VMAFX_SYNTAX_CHECK_CONFIG_H
#define VMAFX_SYNTAX_CHECK_CONFIG_H
#define ARCH_X86 1
#define ARCH_X86_64 1
#define ARCH_X86_32 0
#define ARCH_AARCH64 0
#define ARCH_ARM 0
#define HAVE_ASM 1
#define HAVE_AVX512 0
#define HAVE_SVE2 0
#define VMAF_FLOAT_FEATURES 1
#define VMAF_BUILT_IN_MODELS 1
#define VMAF_BRISQUE_BUILT_IN_MODEL 0
#define HAVE_RUST_FEATURES 0
#endif
"""
STANDIN_VCS_VERSION_H = '#define VMAF_VERSION "0.0.0"\n'
FALLBACK_CORE_INCLUDES = ("core/include", "core/src", "core/test")
NON_WINDOWS_DEFINES = frozenset({"-D_GNU_SOURCE", "-D_DARWIN_C_SOURCE"})
# C modes the pinned `zig cc` (Clang frontend) accepts; `none` and MSVC-only values are not
# here, so `project_c_std` skips them the way Meson skips a standard the compiler refuses.
ZIG_C_STDS = frozenset(
    {"c23", "c2x", "c17", "c18", "c11", "c99", "gnu23", "gnu2x", "gnu17", "gnu18", "gnu11"}
)
DEFAULT_C_STD = "c11"

C_CONTINUATION_RE = re.compile(r"\\\r?\n")
C_TRIVIA_RE = re.compile(
    r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'',
)
WIN32_TOKEN_RE = re.compile(r"\b_WIN32\b")

MESON_TOKEN_RE = re.compile(
    r"'''[\s\S]*?'''|'(?:\\.|[^'\\\n])*'|#[^\n]*|[()\[\]]|\\\r?\n|\n",
)
MESON_STR_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'([^']*)'$")
MESON_LIST_VAR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(\+?=)\s*(.+)$")
MESON_FILES_CALL_RE = re.compile(r"\bfiles\s*\(")
# A `files()` item is stored already resolved to its `core/...` path behind this mark,
# because Meson binds a `files()` value to the directory that defined it.
FILES_ORIGIN_MARK = "//"
MESON_INC_CALL_RE = re.compile(r"\binclude_directories\s*\(([^()]*)\)")
MESON_SUBDIR_RE = re.compile(r"^subdir\s*\(\s*'([^']+)'\s*\)")
MESON_FOREACH_RE = re.compile(
    r"^foreach\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\b",
)
MESON_QUOTED_RE = re.compile(r"'([^']*)'")
MESON_CONCAT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\+\s*'([^']*)'")
MESON_LOOP_SUFFIX_RE = re.compile(
    r"(?:'([^']*)'\s*\+\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\+\s*'([^']*\.c)'",
)
MESON_HOST_EQ_RE = re.compile(r"host_machine\.system\(\)\s*(==|!=)\s*'([^']+)'")
MESON_HOST_IN_RE = re.compile(r"host_machine\.system\(\)\s*(not\s+in|in)\s*\[([^\]]*)\]")
MESON_WIN_DEFINE_RE = re.compile(r"'(-D[A-Za-z_][A-Za-z0-9_]*(?:=[^'\s]+)?)'")
MESON_STR_MACRO_RE = re.compile(r"-D([A-Z][A-Z0-9_]*)=\"")
MESON_BOOL_TOKEN_RE = re.compile(r"'(?:\\.|[^'\\\n])*'|[()]|\b(?:or|and)\b")
MESON_OR_WORD_RE = re.compile(r"\bor\b")
MESON_NEGATED_RE = re.compile(r"^not\s*\((?P<inner>.*)\)$", re.DOTALL)
MESON_C_STD_RE = re.compile(r"""['"]c_std=([A-Za-z0-9_,]+)['"]""")
MESON_TARGET_CALL_RE = re.compile(
    r"\b(?:executable|library|static_library|shared_library|both_libraries|shared_module)\s*\(",
)
MESON_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_NEGATION_DEPTH = 8

DIAG_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>[0-9]+):(?P<col>[0-9]+): "
    r"(?P<kind>fatal error|error|warning): (?P<msg>.+)$",
)
# A crashed Clang frontend leaves `zig cc` with status 1 and this driver line; an
# ordinary compile error prints no such line.
DRIVER_ERROR_RE = re.compile(r"^(?:zig|clang)(?:\.exe)?: error: ", re.MULTILINE)
UNNAMED_TYPE_LOCATION_RE = re.compile(
    r"\((?P<label>(?:unnamed|anonymous)[a-z ]*) at .+?:[0-9]+:[0-9]+\)"
)
INCLUDED_FROM_RE = re.compile(r"^In file included from (?P<file>.+?):(?P<line>[0-9]+)[,:]?$")


@dataclass
class _IfFrame:
    """Active state for one Meson `if` / `elif` / `else` / `endif` chain."""

    win_only: bool
    off_win: bool
    skip_inc: bool
    pure_win_covered: bool
    pure_non_win_only: bool


@dataclass(frozen=True)
class _MesonItem:
    """A list value or expanded source with the platform gating of its origin."""

    value: str
    gating: str = "any"


@dataclass
class _LoopFrame:
    """Active state for one Meson `foreach` loop."""

    var_name: str
    items: tuple[_MesonItem, ...]
    gating: str


@dataclass
class _InheritedVars:
    """Variables a parent `meson.build` passes into a `subdir()` (Meson shares one scope)."""

    str_vars: dict[str, str] = field(default_factory=dict)
    list_items: dict[str, list[_MesonItem]] = field(default_factory=dict)


_QueueEntry = tuple[str, bool, bool, _InheritedVars]


@dataclass
class _FileParseState:
    """Mutable parse state while scanning one `meson.build` file."""

    meson_dir: str
    inherited_win: bool
    inherited_off: bool
    if_stack: list[_IfFrame] = field(default_factory=list)
    loop_stack: list[_LoopFrame] = field(default_factory=list)
    str_vars: dict[str, str] = field(default_factory=dict)
    list_items: dict[str, list[_MesonItem]] = field(default_factory=dict)


@dataclass
class MesonTree:
    """Extracted Windows gating, include directories, and defines under `core/`."""

    has_root_meson: bool = False
    win_only_files: set[str] = field(default_factory=set)
    win_only_dirs: set[str] = field(default_factory=set)
    off_win_files: set[str] = field(default_factory=set)
    off_win_dirs: set[str] = field(default_factory=set)
    any_win_files: set[str] = field(default_factory=set)
    any_win_dirs: set[str] = field(default_factory=set)
    includes_by_dir: dict[str, list[Path]] = field(default_factory=dict)
    defines: list[str] = field(default_factory=list)
    file_defines: dict[str, list[str]] = field(default_factory=dict)
    c_std: str = DEFAULT_C_STD


@dataclass
class CompileResult:
    """Parsed compiler diagnostics and first fatal error for one C translation unit."""

    findings: list[Finding]
    fatal_line: str | None = None
    fatal_key: str | None = None


def _packaged_zig_or_none() -> str | None:
    """Locate the `zig` executable inside the installed `ziglang` package."""
    spec = importlib.util.find_spec("ziglang")
    if spec is not None and spec.origin is not None:
        binary_name = "zig.exe" if os.name == "nt" else "zig"
        bundled = Path(spec.origin).resolve().parent / binary_name
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return str(bundled)
    return None


def find_zig_or_none() -> str | None:
    """Locate the `zig` executable from the installed `ziglang` package or `PATH`."""
    return _packaged_zig_or_none() or shutil.which("python-zig") or shutil.which("zig")


def has_win32_token(content: bytes) -> bool:
    """Return True when `content` contains a `_WIN32` C token outside comments and strings."""
    joined = C_CONTINUATION_RE.sub("", content.decode("latin-1"))
    stripped = C_TRIVIA_RE.sub(" ", joined)
    return WIN32_TOKEN_RE.search(stripped) is not None


def _norm_core_posix(base_dir: str, raw: str) -> str | None:
    """Normalize `raw` relative to `base_dir` into a `core/...` POSIX path."""
    cleaned = raw.strip()
    if cleaned.startswith(FILES_ORIGIN_MARK):
        base_dir, cleaned = "", cleaned[len(FILES_ORIGIN_MARK) :]
    if not cleaned:
        return None
    parts: list[str] = []
    for part in PurePosixPath(base_dir, cleaned).parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    if not parts or parts[0] != "core":
        return None
    return "/".join(parts)


def _consume_meson_token(lexeme: str, chunks: list[str], depth: int) -> tuple[int, bool]:
    """Append `lexeme` into `chunks` and return `(new_depth, flush_statement)`."""
    if lexeme.startswith("'''"):
        chunks.append("''")
        return depth, False
    if lexeme.startswith("'"):
        chunks.append(lexeme)
        return depth, False
    if lexeme in {"(", "["}:
        chunks.append(lexeme)
        return depth + 1, False
    if lexeme in {")", "]"}:
        chunks.append(lexeme)
        return max(0, depth - 1), False
    if lexeme.startswith("\\") or (lexeme == "\n" and depth > 0):
        chunks.append(" ")
        return depth, False
    return depth, lexeme == "\n"


def _logical_meson_lines(text: str) -> list[str]:
    """Strip Meson comments and join continuations and bracketed spans into statements."""
    statements: list[str] = []
    chunks: list[str] = []
    depth = 0
    cursor = 0
    for match in MESON_TOKEN_RE.finditer(text):
        chunks.append(text[cursor : match.start()])
        cursor = match.end()
        depth, flush = _consume_meson_token(match.group(0), chunks, depth)
        if flush:
            line = "".join(chunks).strip()
            chunks.clear()
            if line:
                statements.append(line)
                if len(statements) > MAX_MESON_STATEMENTS:
                    raise ToolError("meson.build exceeds statement limit")
    tail = "".join([*chunks, text[cursor:]]).strip()
    if tail:
        statements.append(tail)
    return statements


def _classify_host_in(cond: str) -> tuple[bool, bool]:
    """Evaluate `cond` when all of it is one `host_machine.system() [not] in [...]` test.

    A host test nested in a larger expression, as in `get_option('x') == (host test)`,
    gives no reading: the outer expression decides where the block runs.
    """
    win_only = False
    off_win = False
    whole = MESON_HOST_IN_RE.fullmatch(cond.strip())
    for op, raw_items in [whole.groups()] if whole is not None else []:
        systems = set(MESON_QUOTED_RE.findall(raw_items))
        in_set = "windows" in systems
        if (op == "in" and not in_set) or ("not" in op and in_set):
            off_win = True
        elif op == "in" and in_set and systems <= {"windows", "cygwin"}:
            win_only = True
    return win_only, off_win


def _split_top_level(expr: str, word: str) -> list[str]:
    """Split `expr` on top-level boolean operator `word` outside parentheses and quotes."""
    parts: list[str] = []
    depth = 0
    start = 0
    for match in MESON_BOOL_TOKEN_RE.finditer(expr):
        tok = match.group(0)
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and tok == word:
            parts.append(expr[start : match.start()].strip())
            start = match.end()
    parts.append(expr[start:].strip())
    return [part for part in parts if part]


def _classify_host_eq(cond: str) -> tuple[bool, bool]:
    """Evaluate `cond` when all of it is one `host_machine.system() ==|!= '...'` test."""
    win_only = False
    off_win = False
    whole = MESON_HOST_EQ_RE.fullmatch(cond.strip())
    for op, system in [whole.groups()] if whole is not None else []:
        if op == "==" and system == "windows":
            win_only = True
        elif op == "==" or system == "windows":
            off_win = True
    return win_only, off_win


def _negated_inner(atom: str) -> str | None:
    """Return the expression of `not ( ... )` when `atom` is exactly that form."""
    match = MESON_NEGATED_RE.match(atom)
    if match is None:
        return None
    inner = match.group("inner")
    depth = 0
    for tok in MESON_BOOL_TOKEN_RE.findall(inner):
        depth += {"(": 1, ")": -1}.get(tok, 0)
        if depth < 0:
            return None
    return inner.strip() if depth == 0 else None


def _enclosed_inner(expr: str) -> str | None:
    """Return the inside of `expr` when one pair of parentheses encloses all of it."""
    if not (expr.startswith("(") and expr.endswith(")")):
        return None
    inner = expr[1:-1]
    depth = 0
    for tok in MESON_BOOL_TOKEN_RE.findall(inner):
        depth += {"(": 1, ")": -1}.get(tok, 0)
        if depth < 0:
            return None
    return inner.strip() if depth == 0 else None


def _unwrap_groups(expr: str) -> str | None:
    """Remove parentheses that enclose all of `expr`, as in `((a and b))`.

    Returns None when groups remain after `MAX_NEGATION_DEPTH` removals: an expression that
    deep gets no reading, so it never narrows a block to off-Windows.
    """
    for _ in range(MAX_NEGATION_DEPTH):
        inner = _enclosed_inner(expr)
        if inner is None:
            return expr
        expr = inner
    return None if _enclosed_inner(expr) is not None else expr


def _flip_host_eq(match: re.Match[str]) -> str:
    """Rewrite one `host_machine.system() ==|!= '...'` test with the other operator."""
    op = "!=" if match.group(1) == "==" else "=="
    return f"host_machine.system() {op} '{match.group(2)}'"


def _flip_host_in(match: re.Match[str]) -> str:
    """Rewrite one `host_machine.system() [not] in [...]` test with the other operator."""
    op = "not in" if match.group(1) == "in" else "in"
    return f"host_machine.system() {op} [{match.group(2)}]"


def _negate_host_tests(expr: str) -> str:
    """Swap `==`/`!=` and `in`/`not in` in the host-system tests of `expr`."""
    return MESON_HOST_IN_RE.sub(_flip_host_in, MESON_HOST_EQ_RE.sub(_flip_host_eq, expr))


def _resolve_negation(atom: str) -> str | None:
    """Apply the outer `not ( ... )` wrappers of `atom` to its host-system tests.

    Meson's `not` binds tighter than a comparison, so only the parenthesized form negates a
    host test. A negated compound (`and`/`or` inside) returns None: it narrows nothing here.
    """
    negated = False
    for _ in range(MAX_NEGATION_DEPTH):
        unwrapped = _unwrap_groups(atom)
        if unwrapped is None:
            return None
        inner = _negated_inner(unwrapped)
        if inner is None:
            break
        atom, negated = inner, not negated
    else:
        return None
    unwrapped = _unwrap_groups(atom)
    if unwrapped is None:
        return None
    atom = unwrapped
    if not negated:
        return atom
    if len(_split_top_level(atom, "or")) > 1 or len(_split_top_level(atom, "and")) > 1:
        return None
    return _negate_host_tests(atom)


def _classify_or_branch(branch: str) -> tuple[bool, bool]:
    """Classify one top-level `or` branch (a conjunction of `and` terms)."""
    win_only = False
    off_win = False
    for raw_atom in _split_top_level(branch, "and"):
        atom = _resolve_negation(raw_atom)
        if atom is None or MESON_OR_WORD_RE.search(atom) is not None:
            continue
        in_win, in_off = _classify_host_in(atom)
        eq_win, eq_off = _classify_host_eq(atom)
        win_only = win_only or in_win or eq_win
        off_win = off_win or in_off or eq_off
    return win_only and not off_win, off_win


def _classify_meson_cond(cond: str) -> tuple[bool, bool, bool]:
    """Return `(win_only, off_win, skip_inc)` for one Meson `if` or `elif` expression."""
    skip_inc = "check_header(" in cond and "not " in cond
    branches = [_classify_or_branch(part) for part in _split_top_level(cond, "or")]
    if not branches:
        return False, False, skip_inc
    win_only = all(b_win for b_win, _ in branches)
    off_win = all(b_off for _, b_off in branches)
    return win_only and not off_win, off_win, skip_inc


def _advance_elif_or_else(stmt: str, stack: list[_IfFrame]) -> bool:
    """Handle `elif`, `else`, or `endif` on `stack`; return True when matched."""
    if stmt.startswith(("elif ", "elif(")):
        if stack:
            cond = stmt[4:].strip()
            win_only, off_win, skip_inc = _classify_meson_cond(cond)
            top = stack[-1]
            top.win_only = win_only and not top.pure_win_covered
            top.off_win = off_win or top.pure_win_covered
            top.skip_inc = skip_inc
            top.pure_win_covered = top.pure_win_covered or (
                cond == "host_machine.system() == 'windows'"
            )
            top.pure_non_win_only = False
        return True
    if stmt == "else":
        if stack:
            top = stack[-1]
            top.win_only = top.pure_non_win_only
            top.off_win = top.pure_win_covered
            top.skip_inc = False
        return True
    if stmt == "endif":
        if stack:
            stack.pop()
        return True
    return False


def _update_if_stack(stmt: str, stack: list[_IfFrame]) -> bool:
    """Update `stack` when `stmt` is an `if`/`elif`/`else`/`endif` control line."""
    if stmt.startswith(("if ", "if(")):
        cond = stmt[2:].strip()
        win_only, off_win, skip_inc = _classify_meson_cond(cond)
        stack.append(
            _IfFrame(
                win_only=win_only,
                off_win=off_win,
                skip_inc=skip_inc,
                pure_win_covered=cond == "host_machine.system() == 'windows'",
                pure_non_win_only=cond == "host_machine.system() != 'windows'",
            )
        )
        return True
    return _advance_elif_or_else(stmt, stack)


def _eval_meson_str(expr: str, str_vars: dict[str, str]) -> str | None:
    """Evaluate a simple Meson string literal, variable, or `var + 'suffix'` expression."""
    cleaned = expr.strip()
    if len(cleaned) >= MIN_QUOTED_LEN and cleaned.startswith("'") and cleaned.endswith("'"):
        return cleaned[1:-1]
    if cleaned in str_vars:
        return str_vars[cleaned]
    concat = MESON_CONCAT_RE.fullmatch(cleaned)
    if concat is not None and concat.group(1) in str_vars:
        return str_vars[concat.group(1)] + concat.group(2)
    return None


def _active_gating(state: _FileParseState) -> tuple[bool, bool, bool]:
    """Return `(in_win_only, in_off_win, in_skip_inc)` for the current statement."""
    loop_gatings = {loop.gating for loop in state.loop_stack}
    frame_off = any(frame.off_win for frame in state.if_stack)
    frame_win = any(frame.win_only for frame in state.if_stack)
    in_off_win = state.inherited_off or ("off" in loop_gatings) or frame_off
    in_win_only = not in_off_win and (state.inherited_win or ("win" in loop_gatings) or frame_win)
    in_skip_inc = any(frame.skip_inc for frame in state.if_stack)
    return in_win_only, in_off_win, in_skip_inc


def _list_item_gating(rhs: str, in_win_only: bool, in_off_win: bool) -> str:
    """Account for ternaries whose Windows branch contributes no items."""
    ternary_off = "?" in rhs and (
        "host_machine.system() != 'linux' ? []" in rhs
        or "host_machine.system() != 'darwin' ? []" in rhs
        or "host_machine.system() == 'windows' ? []" in rhs
    )
    return "off" if (in_off_win or ternary_off) else ("win" if in_win_only else "any")


def _record_list_assignment(
    stmt: str, state: _FileParseState, in_win_only: bool, in_off_win: bool
) -> None:
    """Keep each item's assignment gating for targets and `foreach` loops."""
    assign = MESON_LIST_VAR_RE.match(stmt)
    if assign is None:
        return
    name, op, rhs = assign.groups()
    gating = _list_item_gating(rhs, in_win_only, in_off_win)
    quoted = MESON_QUOTED_RE.findall(rhs)
    if MESON_FILES_CALL_RE.search(rhs) is not None:
        resolved = (_norm_core_posix(state.meson_dir, item) for item in quoted)
        quoted = [FILES_ORIGIN_MARK + path for path in resolved if path is not None]
    # Windows skips the entire assignment in an off-Windows block.
    if op == "=" and not in_off_win:
        state.list_items[name] = []
    state.list_items.setdefault(name, []).extend(_MesonItem(item, gating) for item in quoted)


def _loop_c_candidates(stmt: str, state: _FileParseState) -> list[_MesonItem]:
    """Expand `foreach` variable `.c` concatenations in `stmt`."""
    loop_vars = {loop.var_name: loop.items for loop in state.loop_stack}
    fallback_items = state.loop_stack[-1].items if state.loop_stack else ()
    expanded: list[_MesonItem] = []
    for prefix, var_name, suffix in MESON_LOOP_SUFFIX_RE.findall(stmt):
        for item in loop_vars.get(var_name, fallback_items):
            expanded.append(_MesonItem(f"{prefix}{item.value}{suffix}", item.gating))
    return expanded


def _list_var_c_candidates(stmt: str, state: _FileParseState) -> list[_MesonItem]:
    """Expand the Windows-visible items of source lists named by a target."""
    call = MESON_TARGET_CALL_RE.search(stmt)
    if call is None:
        return []
    names = MESON_IDENT_RE.findall(MESON_QUOTED_RE.sub("''", stmt[call.start() :]))
    return [
        item
        for name in dict.fromkeys(names)
        for item in state.list_items.get(name, ())
        if item.gating != "off" and item.value.endswith(".c")
    ]


def _collect_c_sources(stmt: str, state: _FileParseState) -> list[_MesonItem]:
    """Collect literal and expanded C sources with their original gating."""
    candidates = [_MesonItem(item) for item in MESON_QUOTED_RE.findall(stmt) if item.endswith(".c")]
    for var_name, suffix in MESON_CONCAT_RE.findall(stmt):
        if suffix.endswith(".c") and var_name in state.str_vars:
            candidates.append(_MesonItem(state.str_vars[var_name] + suffix))
    candidates.extend(_loop_c_candidates(stmt, state))
    candidates.extend(_list_var_c_candidates(stmt, state))
    return candidates


def _record_c_sources(
    stmt: str, state: _FileParseState, meson_tree: MesonTree, in_win_only: bool, in_off_win: bool
) -> list[str]:
    """Combine statement and item gating and return normalized paths for target defines."""
    resolved: list[str] = []
    for item in _collect_c_sources(stmt, state):
        norm = _norm_core_posix(state.meson_dir, item.value)
        if norm is None:
            continue
        resolved.append(norm)
        if in_off_win:
            meson_tree.off_win_files.add(norm)
        else:
            meson_tree.any_win_files.add(norm)
            if in_win_only or item.gating == "win":
                meson_tree.win_only_files.add(norm)
    return resolved


def _extract_include_paths(
    stmt: str, state: _FileParseState, tree_root: Path, bucket: list[Path]
) -> None:
    """Append `include_directories(...)` arguments from `stmt` into `bucket`."""
    for call_args in MESON_INC_CALL_RE.findall(stmt):
        for raw_arg in call_args.strip().strip("[]").split(","):
            if ":" in raw_arg:
                continue
            evaluated = _eval_meson_str(raw_arg, state.str_vars)
            norm = _norm_core_posix(state.meson_dir, evaluated) if evaluated else None
            if norm is not None:
                candidate = tree_root / norm
                if candidate not in bucket and len(bucket) < MAX_INCLUDE_DIRS:
                    bucket.append(candidate)


def _record_includes_and_defines(
    stmt: str,
    state: _FileParseState,
    tree_root: Path,
    meson_tree: MesonTree,
    *,
    in_win_only: bool,
    in_off_win: bool,
    in_skip_inc: bool,
    target_sources: list[str] | None,
) -> None:
    """Extract active `include_directories(...)` and `-D` flags from `stmt`.

    The `-D` flags of a target call (its `c_args`) go to that target's sources only, and
    to none when its sources are not quoted paths (a source set, a generated list);
    other statements (`target_sources` None), such as project arguments, add flags for
    every source.
    """
    if in_off_win:
        return
    if not in_skip_inc:
        bucket = meson_tree.includes_by_dir.setdefault(state.meson_dir, [])
        _extract_include_paths(stmt, state, tree_root, bucket)
    flags = _statement_defines(stmt, include_plain=in_win_only or state.meson_dir == "core")
    if not flags:
        return
    for define_list in _define_buckets(meson_tree, target_sources):
        for flag in flags:
            if flag not in define_list:
                define_list.append(flag)


def _statement_defines(stmt: str, *, include_plain: bool) -> list[str]:
    """Collect eligible plain flags and string stubs before assigning them to sources."""
    flags = []
    if include_plain:
        flags = [
            flag for flag in MESON_WIN_DEFINE_RE.findall(stmt) if flag not in NON_WINDOWS_DEFINES
        ]
    flags.extend(f'-D{macro}=""' for macro in MESON_STR_MACRO_RE.findall(stmt))
    return flags


def _define_buckets(meson_tree: MesonTree, target_sources: list[str] | None) -> list[list[str]]:
    """Return the define lists a flag joins: each target source's own, or the shared one."""
    if target_sources is None:
        return [meson_tree.defines]
    return [meson_tree.file_defines.setdefault(path, []) for path in target_sources]


def _update_loop_stack(stmt: str, state: _FileParseState) -> bool:
    """Update `state.loop_stack` for `foreach` or `endforeach`; return True when matched."""
    foreach_match = MESON_FOREACH_RE.match(stmt)
    if foreach_match is not None:
        loop_var, list_var = foreach_match.groups()
        items = state.list_items.get(list_var, ())
        # Preserve an entirely off-Windows loop so its body records exclusions.
        visible = tuple(item for item in items if item.gating != "off") or tuple(items)
        gates = {item.gating for item in visible}
        gating = gates.pop() if len(gates) == 1 else "any"
        state.loop_stack.append(_LoopFrame(loop_var, visible, gating))
        return True
    if stmt == "endforeach":
        if state.loop_stack:
            state.loop_stack.pop()
        return True
    return False


def _snapshot_vars(state: _FileParseState) -> _InheritedVars:
    """Copy the variables visible at a `subdir()` call for the child file."""
    return _InheritedVars(
        str_vars=dict(state.str_vars),
        list_items={name: list(items) for name, items in state.list_items.items()},
    )


def _enqueue_subdir(
    stmt: str,
    state: _FileParseState,
    in_win_only: bool,
    in_off_win: bool,
    meson_tree: MesonTree,
    queue: collections.deque[_QueueEntry],
) -> bool:
    """Queue `subdir(...)` when matched and record directory-level platform gating."""
    subdir_match = MESON_SUBDIR_RE.match(stmt)
    if subdir_match is None:
        return False
    sub_norm = _norm_core_posix(state.meson_dir, subdir_match.group(1))
    if sub_norm is not None:
        if in_off_win:
            meson_tree.off_win_dirs.add(sub_norm)
        else:
            meson_tree.any_win_dirs.add(sub_norm)
            if in_win_only:
                meson_tree.win_only_dirs.add(sub_norm)
        queue.append((sub_norm, in_win_only, in_off_win, _snapshot_vars(state)))
    return True


def _process_meson_statement(
    stmt: str,
    state: _FileParseState,
    tree_root: Path,
    meson_tree: MesonTree,
    queue: collections.deque[_QueueEntry],
) -> None:
    """Apply one logical Meson statement to `state`, `meson_tree`, and `queue`."""
    if _update_if_stack(stmt, state.if_stack) or _update_loop_stack(stmt, state):
        return
    in_win_only, in_off_win, in_skip_inc = _active_gating(state)
    str_assign = MESON_STR_ASSIGN_RE.match(stmt)
    if str_assign is not None and not in_off_win:
        state.str_vars[str_assign.group(1)] = str_assign.group(2)
    _record_list_assignment(stmt, state, in_win_only, in_off_win)
    if _enqueue_subdir(stmt, state, in_win_only, in_off_win, meson_tree, queue):
        return
    c_paths = _record_c_sources(stmt, state, meson_tree, in_win_only, in_off_win)
    _record_includes_and_defines(
        stmt,
        state,
        tree_root,
        meson_tree,
        in_win_only=in_win_only,
        in_off_win=in_off_win,
        in_skip_inc=in_skip_inc,
        target_sources=c_paths if MESON_TARGET_CALL_RE.search(stmt) else None,
    )


def _seed_meson_queue(tree_root: Path, meson_tree: MesonTree) -> collections.deque[_QueueEntry]:
    """Create the initial worklist of `core/**/meson.build` directories."""
    queue: collections.deque[_QueueEntry] = collections.deque()
    if (tree_root / "core" / "meson.build").is_file():
        meson_tree.has_root_meson = True
        queue.append(("core", False, False, _InheritedVars()))
    elif (tree_root / "core").is_dir():
        for extra in sorted((tree_root / "core").rglob("meson.build"))[:MAX_MESON_FILES]:
            queue.append(
                (extra.parent.relative_to(tree_root).as_posix(), False, False, _InheritedVars())
            )
    return queue


def project_c_std(tree_root: Path) -> str:
    """Return the first `c_std` value in `core/meson.build` that `zig cc` accepts.

    Meson takes the first standard of `c_std=c23,c2x,c17,none` the compiler accepts;
    the pinned `zig cc` accepts every value in `ZIG_C_STDS`, so the first such entry is
    the mode the Windows build compiles in. No list, or none known, keeps `DEFAULT_C_STD`.
    """
    meson_file = tree_root / "core" / "meson.build"
    if not meson_file.is_file() or meson_file.stat().st_size > MAX_MESON_BYTES:
        return DEFAULT_C_STD
    match = MESON_C_STD_RE.search(meson_file.read_text(encoding="utf-8", errors="replace"))
    if match is None:
        return DEFAULT_C_STD
    for value in match.group(1).split(","):
        if value.strip() in ZIG_C_STDS:
            return value.strip()
    return DEFAULT_C_STD


def parse_meson_tree(tree_root: Path) -> MesonTree:
    """Parse `core/**/meson.build` under `tree_root` without recursion."""
    meson_tree = MesonTree(c_std=project_c_std(tree_root))
    queue = _seed_meson_queue(tree_root, meson_tree)
    visited: set[tuple[str, bool]] = set()
    steps = 0
    while queue:
        steps += 1
        if steps > MAX_MESON_FILES:
            raise ToolError("meson.build traversal exceeds file limit")
        meson_dir, inherited_win, inherited_off, inherited_vars = queue.popleft()
        meson_file = tree_root / meson_dir / "meson.build"
        visit = (meson_dir, inherited_off)
        if visit in visited or not meson_file.is_file():
            continue
        visited.add(visit)
        if meson_file.stat().st_size > MAX_MESON_BYTES:
            raise ToolError(f"{meson_file} exceeds {MAX_MESON_BYTES} bytes")
        text = meson_file.read_text(encoding="utf-8", errors="replace")
        state = _FileParseState(
            meson_dir,
            inherited_win,
            inherited_off,
            str_vars=inherited_vars.str_vars,
            list_items=inherited_vars.list_items,
        )
        for stmt in _logical_meson_lines(text):
            _process_meson_statement(stmt, state, tree_root, meson_tree, queue)
    return meson_tree


def _under_any_dir(relative: str, dirs: set[str]) -> bool:
    """Return True when `relative` lies beneath any directory prefix in `dirs`."""
    return any(relative.startswith(f"{prefix}/") for prefix in dirs)


def is_windows_compiled_c(relative: str, content: bytes, meson_tree: MesonTree) -> bool:
    """Return True when `relative` is a Windows-gated `core/**/*.c` file.

    Gated means a `_WIN32` token in the source or a target inside a Windows-only
    `meson.build` block. A file of an ungated target without the token returns False,
    although Windows builds it too: the Linux jobs compile the same code.
    """
    if not (relative.startswith("core/") and relative.endswith(".c")):
        return False
    if relative in meson_tree.win_only_files:
        return True
    pure_off_dirs = meson_tree.off_win_dirs - meson_tree.any_win_dirs
    if _under_any_dir(relative, pure_off_dirs):
        return False
    if relative in (meson_tree.off_win_files - meson_tree.any_win_files):
        return False
    if _under_any_dir(relative, meson_tree.win_only_dirs):
        return True
    return has_win32_token(content)


def _ancestor_meson_dirs(relative: str) -> list[str]:
    """List `core`, `core/src`, and ancestor directories along `relative`."""
    dirs = ["core", "core/src"]
    ancestors = PurePosixPath(relative).parts[:-1]
    for depth in range(1, len(ancestors) + 1):
        ancestor = "/".join(ancestors[:depth])
        if ancestor not in dirs:
            dirs.append(ancestor)
    return dirs


def _append_fallback_includes(ordered: list[Path], tree_root: Path) -> None:
    """Append default `core/` include directories when a fixture has no `meson.build`."""
    for fallback in FALLBACK_CORE_INCLUDES:
        candidate = tree_root / fallback
        if candidate.is_dir() and candidate not in ordered:
            ordered.append(candidate)


def include_flags_for(
    relative: str, tree_root: Path, gen_inc: Path, meson_tree: MesonTree
) -> list[str]:
    """Build `-I` compiler flags for `relative` from `meson_tree` and `gen_inc`."""
    ordered: list[Path] = [gen_inc, tree_root / PurePosixPath(relative).parent]
    for meson_dir in _ancestor_meson_dirs(relative):
        for inc_path in meson_tree.includes_by_dir.get(meson_dir, ()):
            if inc_path not in ordered and len(ordered) < MAX_INCLUDE_DIRS:
                ordered.append(inc_path)
    if not meson_tree.has_root_meson and not meson_tree.includes_by_dir:
        _append_fallback_includes(ordered, tree_root)
    return [f"-I{directory}" for directory in ordered]


def _write_standin_headers(gen_inc: Path) -> None:
    """Write minimal generated `config.h` and `vcs_version.h` stand-ins into `gen_inc`."""
    gen_inc.mkdir(parents=True, exist_ok=True)
    (gen_inc / "config.h").write_text(STANDIN_CONFIG_H, encoding="utf-8", newline="\n")
    (gen_inc / "vcs_version.h").write_text(STANDIN_VCS_VERSION_H, encoding="utf-8", newline="\n")


def _wanted_core_support_entries(comparison: Comparison, rev: str) -> dict[str, tuple[str, str]]:
    """Keep the modes and object IDs of regular support files under `core/`."""
    entries = revision_entries(comparison.git, comparison.root, rev, pathspecs=["core"])
    return {
        path: entry
        for path, entry in entries.items()
        if entry[0] in extract_tree_blobs.REGULAR_BLOB_MODES
        and path.startswith("core/")
        and ".." not in PurePosixPath(path).parts
        and path.endswith((".h", ".cuh", ".inc", ".c", "/meson.build"))
    }


def _materialize_core_tree(comparison: Comparison, rev: str, dest: Path) -> Path:
    """Read raw blobs in one batch so archive attributes cannot alter compiler inputs."""
    wanted = _wanted_core_support_entries(comparison, rev)
    specs = extract_tree_blobs._select_regular_blobs(wanted, MAX_SUPPORT_FILES)
    blobs = extract_tree_blobs._read_batch_blobs(comparison.git, comparison.root, specs)
    extract_tree_blobs._write_blobs(dest, blobs)
    return dest


def _zig_environment(cache_root: Path) -> dict[str, str]:
    """Build an isolated environment for `zig cc` that never writes to the worktree."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    local_cache = cache_root / "local"
    local_cache.mkdir(parents=True, exist_ok=True)
    env["ZIG_LOCAL_CACHE_DIR"] = str(local_cache)
    if "ZIG_GLOBAL_CACHE_DIR" not in env:
        xdg_cache = env.get("XDG_CACHE_HOME")
        default_base = Path(xdg_cache) if xdg_cache else (Path.home() / ".cache")
        if not (default_base.is_dir() and os.access(default_base, os.W_OK)):
            global_cache = cache_root / "global"
            global_cache.mkdir(parents=True, exist_ok=True)
            env["ZIG_GLOBAL_CACHE_DIR"] = str(global_cache)
    return env


def _format_fatal_line(
    diag_file: str, line_no: int, col_no: int, msg: str, source: Path, tree_root: Path
) -> str:
    """Format `<first fatal line>` without leaking temporary staging directory prefixes."""
    diag_path = Path(diag_file).resolve()
    if diag_path == source.resolve():
        return f"{line_no}:{col_no}: fatal error: {msg}"
    resolved_tree = tree_root.resolve()
    if diag_path.is_relative_to(resolved_tree):
        rel_hdr = diag_path.relative_to(resolved_tree).as_posix()
        return f"{rel_hdr}:{line_no}:{col_no}: fatal error: {msg}"
    return f"{Path(diag_file).name}:{line_no}:{col_no}: fatal error: {msg}"


def _without_type_location(msg: str) -> str:
    """Drop the staging path and position Clang puts into the name of an unnamed type."""
    return UNNAMED_TYPE_LOCATION_RE.sub(r"(\g<label>)", msg)


def _line_at(lines: list[str], line_no: int) -> str:
    """Return stripped 1-indexed line `line_no` from `lines`, or empty string."""
    return lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else ""


def _build_finding(
    diag_path: Path,
    line_no: int,
    kind: str,
    msg: str,
    included_line: int,
    source_resolved: Path,
    source_lines: list[str],
    roots: tuple[Path, ...],
) -> Finding:
    """Convert one non-fatal diagnostic into a `Finding` tuple.

    `roots` are the support tree and the staging root of the compiled source; a file
    under either is named by its repository path and quoted from its own line, so a
    staged changed sibling and its merge-base copy give the same finding.
    """
    if diag_path == source_resolved:
        return (line_no, f"{kind}: {msg}", _line_at(source_lines, line_no))
    root = next((r for r in roots if diag_path.is_relative_to(r)), None)
    if root is not None:
        rel_hdr = diag_path.relative_to(root).as_posix()
        hdr_lines = (
            diag_path.read_bytes().decode("latin-1").splitlines() if diag_path.is_file() else []
        )
        return (included_line, f"{kind}: {rel_hdr}: {msg}", _line_at(hdr_lines, line_no))
    return (
        included_line,
        f"{kind}: {diag_path.name}: {msg}",
        _line_at(source_lines, included_line),
    )


def _staging_root(source: Path, relative: str) -> Path:
    """Return the directory `source` was staged under as `<root>/<relative>`."""
    root = source.resolve()
    for _ in PurePosixPath(relative).parts:
        root = root.parent
    return root


def _parse_diagnostics(
    stderr_text: str, source: Path, relative: str, tree_root: Path
) -> tuple[list[Finding], str | None, str | None, bool]:
    """Parse `zig cc` stderr into `(findings, fatal_line, fatal_key, saw_error)`."""
    raw_lines = stderr_text.splitlines()
    if len(raw_lines) > MAX_DIAG_LINES:
        raise ToolError(f"compiler output exceeds {MAX_DIAG_LINES} lines")
    source_resolved = source.resolve()
    roots = (tree_root.resolve(), _staging_root(source, relative))
    source_lines = source.read_bytes().decode("latin-1").splitlines()
    findings: list[Finding] = []
    fatal_line: str | None = None
    fatal_key: str | None = None
    saw_error = False
    included_line = 1
    for raw in raw_lines:
        inc_match = INCLUDED_FROM_RE.match(raw)
        if inc_match is not None:
            if Path(inc_match.group("file")).resolve() == source_resolved:
                included_line = int(inc_match.group("line"))
            continue
        diag = DIAG_RE.match(raw)
        if diag is None:
            continue
        kind, msg = diag.group("kind"), _without_type_location(diag.group("msg").strip())
        line_no, col_no = int(diag.group("line")), int(diag.group("col"))
        saw_error = saw_error or kind in {"error", "fatal error"}
        finding = _build_finding(
            Path(diag.group("file")).resolve(),
            line_no,
            kind,
            msg,
            included_line,
            source_resolved,
            source_lines,
            roots,
        )
        if kind != "fatal error":
            findings.append(finding)
        elif fatal_line is None:
            fatal_line = _format_fatal_line(
                diag.group("file"), line_no, col_no, msg, source, tree_root
            )
            # The file and the directive text, not the line number: the same missing
            # header asked for from another file is a new failure, a moved one is not.
            fatal_key = f"{finding[1]}: {finding[2]}"
    return findings, fatal_line, fatal_key, saw_error


def compile_unit(
    zig: str,
    source: Path,
    relative: str,
    tree_root: Path,
    gen_inc: Path,
    meson_tree: MesonTree,
    scratch: Path,
) -> CompileResult:
    """Compile `source` for `x86_64-windows-gnu` and return its parsed diagnostics."""
    obj_path = scratch / "syntax_check.obj"
    include_flags = include_flags_for(relative, tree_root, gen_inc, meson_tree)
    # Zig 0.17.1's `zig cc` wrapper does not recognize `-fsyntax-only`: Clang skips
    # emitting the temporary object file and Zig fails renaming it into its cache
    # (`FileNotFound`, rc 1). Compiling with `-c -o <temp_obj>` runs the same
    # `x86_64-windows-gnu` `-Wall -Wextra` frontend check without linking, in the C mode
    # `core/meson.build` selects (`project_c_std`).
    argv = [
        zig,
        "cc",
        "-target",
        "x86_64-windows-gnu",
        "-c",
        "-o",
        str(obj_path),
        "-fno-sanitize=all",
        "-fno-color-diagnostics",
        "-fno-caret-diagnostics",
        # Clang stops after 20 errors by default, which hides a new error behind old ones.
        "-ferror-limit=0",
        "-Wno-unused-command-line-argument",
        f"-std={meson_tree.c_std}",
        "-Wall",
        "-Wextra",
        *meson_tree.defines,
        *meson_tree.file_defines.get(relative, []),
        *include_flags,
        str(source),
    ]
    proc = run_command(
        argv,
        allowed_executables=(zig,),
        env=_zig_environment(scratch / "zig-cache"),
        capture_output=True,
        text=True,
        timeout_seconds=COMPILE_TIMEOUT_SECONDS,
        max_output_bytes=MAX_COMPILE_OUTPUT_BYTES,
    )
    found, fatal_line, fatal_key, saw_error = _parse_diagnostics(
        proc.stderr, source, relative, tree_root
    )
    # A crash can stop the compiler after its first error, so the rest is unchecked.
    crashed = proc.returncode < 0 or DRIVER_ERROR_RE.search(proc.stderr) is not None
    if crashed or (proc.returncode != 0 and not saw_error):
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit status {proc.returncode}"
        raise ToolError(f"zig cc failed on {relative}: {detail}")
    return CompileResult(findings=found, fatal_line=fatal_line, fatal_key=fatal_key)


def _compile_base_unit(
    zig: str,
    relative: str,
    old_bytes: bytes,
    base_loader: list[tuple[Path, MesonTree]],
    comparison: Comparison,
    temp_dir: Path,
    gen_inc: Path,
) -> CompileResult:
    """Materialize the merge-base tree lazily and compile `old_bytes`."""
    if not old_bytes:
        return CompileResult(findings=[])
    if not base_loader:
        base_tree = _materialize_core_tree(comparison, comparison.base, temp_dir / "base_tree")
        base_loader.append((base_tree, parse_meson_tree(base_tree)))
    base_tree, base_meson = base_loader[0]
    base_rel = comparison.moved.get(relative, relative)
    base_src = temp_dir / "base_src" / base_rel
    base_src.parent.mkdir(parents=True, exist_ok=True)
    base_src.write_bytes(old_bytes)
    return compile_unit(zig, base_src, base_rel, base_tree, gen_inc, base_meson, temp_dir / "work")


def _compare_unit(
    zig: str,
    relative: str,
    head_source: Path,
    head_ctx: tuple[Path, MesonTree],
    base_loader: list[tuple[Path, MesonTree]],
    comparison: Comparison,
    temp_dir: Path,
    gen_inc: Path,
) -> int:
    """Compile head (and base if needed) for `relative`; print and count new findings.

    The merge-base bytes are read only after the head compile reports a diagnostic, so
    a clean replacement never depends on reading the old file.
    """
    head_tree, head_meson = head_ctx
    head_res = compile_unit(
        zig, head_source, relative, head_tree, gen_inc, head_meson, temp_dir / "work"
    )
    if not head_res.findings and head_res.fatal_line is None:
        return 0
    old_bytes = comparison.old_bytes(relative)
    base_res = _compile_base_unit(
        zig, relative, old_bytes, base_loader, comparison, temp_dir, gen_inc
    )
    failed = 0
    for line_no, rule, context in added_findings(head_res.findings, base_res.findings):
        suffix = f": {context}" if context else ""
        print(f"{relative}:{line_no}: {rule}{suffix}")
        failed += 1
    if head_res.fatal_line is not None:
        print(f"not checked: {relative}: {head_res.fatal_line}")
        if not old_bytes or base_res.fatal_key != head_res.fatal_key:
            failed += 1
    return failed


def _select_windows_c_units(
    comparison: Comparison,
    paths: list[Path],
    head_meson: MesonTree,
    head_src_dir: Path,
) -> list[tuple[str, Path]]:
    """Copy and filter `paths` down to unique Windows-compiled `core/**/*.c` units."""
    selected: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for path in paths:
        if path.suffix != ".c":
            continue
        copied = comparison.copy(path, head_src_dir)
        if copied is None:
            continue
        relative, head_source = copied
        if relative in seen:
            continue
        seen.add(relative)
        if is_windows_compiled_c(relative, head_source.read_bytes(), head_meson):
            selected.append((relative, head_source))
    return selected


def _core_c_paths(comparison: Comparison, paths: list[Path]) -> list[Path]:
    """Keep the changed paths that name a `core/**/*.c` file, before any file is read."""
    root = comparison.root.resolve()
    kept: list[Path] = []
    for path in paths:
        if path.suffix != ".c":
            continue
        if ".." in path.parts:
            raise ToolError(f"source path escapes repository: {path}")
        if path.absolute().relative_to(root).as_posix().startswith("core/"):
            kept.append(path)
    return kept


def scan_changes(zig: str, comparison: Comparison, paths: list[Path]) -> int:
    """Scan selected Windows-gated `core/**/*.c` files and return the new-finding count."""
    if len(paths) > MAX_CHANGED_FILES:
        raise ToolError(f"path list exceeds {MAX_CHANGED_FILES} entries")
    if not paths:
        print("no changed files in diff; 0 Windows-gated C files checked")
        return 0
    paths = _core_c_paths(comparison, paths)
    if not paths:
        print("no core/*.c files in diff; 0 Windows-gated C files checked")
        return 0
    failed = 0
    with tempfile.TemporaryDirectory(prefix="windows-c-syntax-") as temp:
        temp_dir = Path(temp).resolve()
        gen_inc = temp_dir / "gen_inc"
        _write_standin_headers(gen_inc)
        head_tree = (
            _materialize_core_tree(comparison, comparison.ref, temp_dir / "head_tree")
            if comparison.ref
            else comparison.root.resolve()
        )
        head_meson = parse_meson_tree(head_tree)
        units = _select_windows_c_units(comparison, paths, head_meson, temp_dir / "head_src")
        if not units:
            print("no Windows-gated core/*.c files in diff; 0 files checked")
            return 0
        base_loader: list[tuple[Path, MesonTree]] = []
        for relative, head_source in units:
            failed += _compare_unit(
                zig,
                relative,
                head_source,
                (head_tree, head_meson),
                base_loader,
                comparison,
                temp_dir,
                gen_inc,
            )
    return failed


def main(argv: list[str] | None = None) -> int:
    """Report findings, exiting 1 for strict findings or 2 for check faults."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 on new diagnostics (advisory by default until issue 3854)",
    )
    args = argparse.Namespace()
    try:
        zig, comparison, paths = comparison_arguments(
            parser, argv, find_zig_or_none() or "zig", namespace=args
        )
        if _packaged_zig_or_none() is None:
            print(
                f"check_windows_c_syntax_new: ziglang is not installed; using {zig} from PATH, "
                "whose version is not pinned",
                file=sys.stderr,
            )
        count = scan_changes(zig, comparison, paths)
    except (ToolError, OSError, ValueError, RuntimeError) as error:
        print(f"check_windows_c_syntax_new: {error}", file=sys.stderr)
        return 2
    if not count:
        return 0
    summary = f"{count} new Windows C diagnostic(s)"
    if args.strict:
        print(summary, file=sys.stderr)
        return 1
    print(
        f"{summary} (advisory until issue 3854). This check does not block commits or pushes. "
        "Windows CI remains blocking. --strict exits 1.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
