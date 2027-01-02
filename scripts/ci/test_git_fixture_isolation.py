#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Run Git fixture helpers under caller redirection without touching a real repo.

Also guards the fixture identity: no test script may write ``user.email`` or
``user.name`` into a git config, and every script that builds a scratch
repository must leave a hook-exported ``GIT_DIR`` repository untouched.

Three nets, because each one misses what another catches:

* the identity rule: no tracked script persists ``user.*``;
* the isolation rule: a tracked script that creates a repository (``git init``,
  ``git clone``) or persists any git config key (``core.bare``,
  ``uploadpack.*``, ...) must drop the caller's ``GIT_*`` variables in the
  same file, or be a declared exception. This is the net for a pytest-only
  test and for a script that is not a test, which the third net cannot run;
* the sentinel run: every scratch-repository test script that runs on its
  own is executed the way a hook runs it, and must leave the hook's
  repository byte-identical and exit successfully.
"""

from __future__ import annotations

import ast
import concurrent.futures
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment, as in scripts/ci/check_fixture_bundle_jobs.py

try:  # the hooks run this file with plain `python3`; only the tooling suite brings pytest
    import pytest
except ImportError:
    pytest = None

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.tests import bash_test_support as shells
from scripts.lib.safe_subprocess import CommandResult, CommandTimedOut
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which("git") or "/usr/bin/git"
VARIABLES = (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_CONFIG_PARAMETERS",
)


# `git config user.email|user.name` written to a config file. Per-command `-c user.*=`
# and GIT_AUTHOR_* / GIT_COMMITTER_* variables are the allowed ways to give a fixture an
# identity: they never persist, so they cannot leak into a caller's shared .git/config.
IDENTITY_WRITE = re.compile(
    r"""config\s+(?:--(?:local|global|worktree|system)\s+)?user\.(?:email|name)\b"""
    r"""|["']config["']\s*,\s*(?:["']--(?:local|global|worktree|system)["']\s*,\s*)?["']user\.(?:email|name)["']"""
)
# Scripts that create a scratch repository: a `git ... init` command or an "init" argument.
SCRATCH_REPOSITORY = re.compile(r"""git[^\n]*\binit\b|["']init["']""")
TEST_SCRIPT = re.compile(r"(^|/)test[-_][^/]*\.(sh|py)$")
# Workflow steps and Containerfiles are out of scope: a CI runner or an image build has no hook
# environment, and the clone they configure is ephemeral.
SUFFIXES = (".sh", ".py", ".mjs", ".go", ".rs", ".mk", "Makefile")

# An exception names one file, one rule, a reason and an expiry (ISO date) and fails like a
# missing exception once it expires (category D: 120 days from the entry date 2026-12-23).
# The reason names the category, so the window can be judged from the entry alone.
EXCEPTION_CATEGORY = re.compile(r"\ACategory [A-D]: \S")
IDENTITY_EXCEPTION_REASON = "Category D: holds the planted identity writes that prove the rule"
IDENTITY_EXCEPTION_EXPIRY = "2027-04-22"
IDENTITY_EXCEPTION_FILES = ("scripts/ci/test_git_fixture_isolation.py",)


# The isolation rule. A script that runs one of these acts on the CALLER's repository when a
# hook's GIT_DIR / GIT_INDEX_FILE are still set, whatever its working directory is.
SHELL_SUFFIXES = (".sh", ".mk", "Makefile")
_GIT_OPTIONS = r"(?:\s+-[cC]\s*\S+|\s+--[\w-]+(?:=\S+)?)*"
_READ_ONLY = r"(?:get|get-all|get-regexp|get-urlmatch|list|show-origin|show-scope|name-only)"
SHELL_GIT_WRITE = re.compile(
    r"(?m)^(?!\s*#)[^\n#]*?\bgit\b" + _GIT_OPTIONS + r"\s+(?:(?:init|clone)\b"
    r"|config\s+(?!--" + _READ_ONLY + r"\b)"
    r"(?:--(?:local|global|worktree|system|add|replace-all|file\s+\S+)\s+)*[\w.-]+\.[\w.-]+[ \t]+\S)"
)
# Before the subcommand, a Git call may hold code, option literals ("-q", or "-C"/"-c" and
# their value) and strings inside an expression (root / "repo", "repo-%d" % n, Path("repo"),
# f"{root}/repo"), never a standalone string: in git("commit", "-m", "init") the subcommand is
# commit.
_QUOTED = r"""["'][^"'\n]*["']"""
_CODE_GIT_PREFIX = (
    r"""(?:[^"'\n]"""
    + rf"""|["']-[cC]["']\s*,\s*{_QUOTED}"""
    + r"""|["']-[^"'\n]*["']"""
    + rf"""|[/+%]\s*{_QUOTED}|{_QUOTED}\s*[/+%]"""
    + rf"""|\w\(\s*{_QUOTED}\s*\)"""
    + rf"""|\b[rRbB]?[fF][rR]?{_QUOTED})"""
)
# Match git at a word boundary or after an underscore (e.g. run_git), never inside digit.
CODE_GIT_WRITE = re.compile(
    r"""(?im)^(?!\s*(?:#|//))[^\n]*(?:\b|_)git\w*["']?"""
    + _CODE_GIT_PREFIX
    + r"""{0,80}?["'](?:init|clone)["']\s*[,)\]]"""
    r"""|["']config["']\s*,\s*(?:["']--(?:local|global|worktree|system|add|replace-all)["']\s*,\s*)*"""
    r"""["'][\w.-]+\.[\w.-]+["']\s*,\s*\S"""
)
# What counts as dropping the caller's variables in shell, Node and Go; Python uses AST checks.
ISOLATION_MARKER = re.compile(
    r"""(?:clean|drop)-git-env\.sh|compgen -A variable GIT_"""
    r"""|startsWith\(\s*["']GIT_|HasPrefix\([^)\n]*"GIT_"""
)
PYTHON_HELPERS = ("clean_git_environment", "git_environment")
COMPREHENSION_NODES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
FILTER_NODES = (*COMPREHENSION_NODES, ast.Call)
BARRIER_NULL_KEYS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM")
BARRIER_KEYS = (*BARRIER_NULL_KEYS, "GIT_CONFIG_NOSYSTEM")
PAIR_LENGTH = 2
# One file, one reason, one expiry: a file whose git runs isolated in a way the marker cannot
# see, with the place that does it. The sentinel run covers every test script among them.
# Reasons re-read against the code on 2026-12-23 (category D: 120 days).
ISOLATION_EXCEPTION_EXPIRY = "2027-04-22"
ISOLATION_EXCEPTIONS = {
    ".config/lefthook/scripts/common.py": (
        "Category D: clean_env() removes the repository variables by name"
    ),
    "scripts/ci/tests/test_research_digest_ids.py": (
        "Category D: git runs through check-research-digest-ids._git, which drops GIT_*"
    ),
    "scripts/ci/tests/test_pr_time_verify_workflows.py": (
        "Category D: env_base is built from a fixed allow-list, never caller GIT_*"
    ),
    "scripts/dev/tests/test_merge_train_guard.py": (
        "Category D: git runs through merge_train_guard.environment(), which drops GIT_*"
    ),
    "scripts/dev/tests/test_upstream_pr_sweep_hardening.py": (
        "Category D: git runs through upstream_pr_sweep_fixture.git_run and git_environment()"
    ),
    "scripts/docs/tests/test_render_at_landing.py": (
        "Category D: every git call gets a fixed environment (ENV) that holds no caller variable"
    ),
    "tools/apicompat/gate/main.go": (
        "Category D: main() unsets gitRepositoryVariables before any git call"
    ),
}


def is_str_constant(node: ast.AST | None, expected: str | None = None) -> bool:
    """True when node is a str Constant, optionally equal to expected."""
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return False
    return expected is None or node.value == expected


def is_os_attr(node: ast.AST, attr: str) -> bool:
    """True when node is the attribute expression os.<attr>."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def is_environ_copy(node: ast.expr) -> bool:
    """True when node is os.environ.copy()."""
    return (
        isinstance(node, ast.Call)
        and not node.args
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "copy"
        and is_os_attr(node.func.value, "environ")
    )


def is_environ_dict_arg(node: ast.expr) -> bool:
    """True when node is os.environ, os.environ.copy() or .items() on either."""
    if is_os_attr(node, "environ") or is_environ_copy(node):
        return True
    return (
        isinstance(node, ast.Call)
        and not node.args
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "items"
        and (is_os_attr(node.func.value, "environ") or is_environ_copy(node.func.value))
    )


def is_environ_mapping(node: ast.expr) -> bool:
    """True when node evaluates to os.environ, os.environ.copy() or dict(os.environ)."""
    if is_os_attr(node, "environ") or is_environ_copy(node):
        return True
    if not (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict"
    ):
        return False
    if len(node.args) == 1 and is_environ_dict_arg(node.args[0]):
        return True
    return any(
        kw.arg is None and (is_os_attr(kw.value, "environ") or is_environ_copy(kw.value))
        for kw in node.keywords
    )


def environ_iterable_kind(node: ast.expr) -> str | None:
    """Classify an iterable derived from os.environ, or None when unrelated."""
    if is_environ_mapping(node):
        return "mapping"
    if (
        isinstance(node, ast.Call)
        and not node.args
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("items", "keys", "values")
        and is_environ_mapping(node.func.value)
    ):
        return node.func.attr
    return None


def startswith_prefix_arg(node: ast.expr, receiver: str | None = None) -> ast.expr | None:
    """Return the sole prefix argument of <receiver>.startswith(arg), else None."""
    if not (isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords):
        return None
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "startswith"):
        return None
    if receiver is not None and not (
        isinstance(node.func.value, ast.Name) and node.func.value.id == receiver
    ):
        return None
    return node.args[0]


def is_canonical_prefix(arg: ast.expr) -> bool:
    """True for 'GIT_' or a tuple of str constants starting with 'GIT_'."""
    if is_str_constant(arg, "GIT_"):
        return True
    return (
        isinstance(arg, ast.Tuple)
        and bool(arg.elts)
        and all(is_str_constant(elt) for elt in arg.elts)
        and is_str_constant(arg.elts[0], "GIT_")
    )


def is_canonical_exclusion(cond: ast.expr, key: str) -> bool:
    """True when cond is exclusively `not <key>.startswith('GIT_' | ('GIT_', ...))`."""
    if not (isinstance(cond, ast.UnaryOp) and isinstance(cond.op, ast.Not)):
        return False
    prefix = startswith_prefix_arg(cond.operand, key)
    return prefix is not None and is_canonical_prefix(prefix)


def is_config_key_slice(elt: ast.expr, key: str) -> bool:
    """True when elt is `<key>[len('GIT_CONFIG_KEY_'):]`."""
    if not (
        isinstance(elt, ast.Subscript)
        and isinstance(elt.value, ast.Name)
        and elt.value.id == key
        and isinstance(elt.slice, ast.Slice)
        and elt.slice.upper is None
        and elt.slice.step is None
    ):
        return False
    lower = elt.slice.lower
    return (
        isinstance(lower, ast.Call)
        and isinstance(lower.func, ast.Name)
        and lower.func.id == "len"
        and len(lower.args) == 1
        and not lower.keywords
        and is_str_constant(lower.args[0], "GIT_CONFIG_KEY_")
    )


def is_config_key_lookup(elt: ast.expr, cond: ast.expr, key: str, value: str) -> bool:
    """Allow extracting one planted GIT_CONFIG_KEY_* suffix by exact value match."""
    if not is_config_key_slice(elt, key):
        return False
    if not (
        isinstance(cond, ast.BoolOp)
        and isinstance(cond.op, ast.And)
        and len(cond.values) == PAIR_LENGTH
    ):
        return False
    prefix = startswith_prefix_arg(cond.values[0], key)
    compare = cond.values[1]
    return (
        prefix is not None
        and is_str_constant(prefix, "GIT_CONFIG_KEY_")
        and isinstance(compare, ast.Compare)
        and isinstance(compare.left, ast.Name)
        and compare.left.id == value
        and len(compare.ops) == 1
        and isinstance(compare.ops[0], ast.Eq)
        and len(compare.comparators) == 1
        and is_str_constant(compare.comparators[0])
    )


def comprehension_targets(target: ast.expr, kind: str) -> tuple[str | None, str | None]:
    """Extract (key_name, value_name) bound by an os.environ comprehension target."""
    if kind in ("mapping", "keys") and isinstance(target, ast.Name):
        return target.id, None
    if (
        kind == "items"
        and isinstance(target, (ast.Tuple, ast.List))
        and len(target.elts) == PAIR_LENGTH
        and isinstance(target.elts[0], ast.Name)
        and isinstance(target.elts[1], ast.Name)
    ):
        return target.elts[0].id, target.elts[1].id
    return None, None


def comprehension_violation(
    name: str,
    text: str,
    node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
) -> str:
    """Validate any comprehension iterating over an os.environ-derived iterable."""
    kinds = [environ_iterable_kind(gen.iter) for gen in node.generators]
    if not any(kind is not None for kind in kinds):
        return ""
    gen = node.generators[0]
    if len(node.generators) != 1 or gen.is_async or len(gen.ifs) != 1 or kinds[0] is None:
        segment = ast.get_source_segment(text, node) or ""
        return f"{name}:{node.lineno}: noncanonical environment filter: {segment}"
    cond = gen.ifs[0]
    key_name, value_name = comprehension_targets(gen.target, kinds[0])
    allowed = key_name is not None and (
        is_canonical_exclusion(cond, key_name)
        or (
            not isinstance(node, ast.DictComp)
            and value_name is not None
            and is_config_key_lookup(node.elt, cond, key_name, value_name)
        )
    )
    if allowed:
        return ""
    segment = ast.get_source_segment(text, cond) or ""
    return f"{name}:{cond.lineno}: noncanonical environment condition: {segment}"


def is_filter_call(node: ast.Call) -> bool:
    """True when node calls builtin filter(...)."""
    if isinstance(node.func, ast.Name):
        return node.func.id == "filter"
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "filter"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "builtins"
    )


def plain_lambda_parameter(node: ast.expr) -> str | None:
    """Return the sole parameter name of a plain single-argument lambda, else None."""
    if not isinstance(node, ast.Lambda):
        return None
    params = node.args
    if (
        len(params.args) != 1
        or params.posonlyargs
        or params.kwonlyargs
        or params.vararg is not None
        or params.kwarg is not None
        or params.defaults
        or params.kw_defaults
    ):
        return None
    return params.args[0].arg


def filter_call_violation(name: str, text: str, node: ast.Call) -> str:
    """Validate filter(...) calls whose iterable derives from os.environ."""
    if not is_filter_call(node):
        return ""
    kinds = [environ_iterable_kind(arg) for arg in node.args]
    kw_environ = any(environ_iterable_kind(kw.value) is not None for kw in node.keywords)
    if not any(kind is not None for kind in kinds) and not kw_environ:
        return ""
    key_name = plain_lambda_parameter(node.args[0]) if node.args else None
    if (
        len(node.args) == PAIR_LENGTH
        and not node.keywords
        and kinds[1] in ("mapping", "keys")
        and key_name is not None
        and isinstance(node.args[0], ast.Lambda)
        and is_canonical_exclusion(node.args[0].body, key_name)
    ):
        return ""
    focus: ast.AST = node
    if node.args:
        focus = node.args[0].body if isinstance(node.args[0], ast.Lambda) else node.args[0]
    line = getattr(focus, "lineno", node.lineno)
    segment = ast.get_source_segment(text, focus) or ""
    return f"{name}:{line}: noncanonical environment condition: {segment}"


def python_filter_violation(name: str, text: str, tree: ast.AST) -> str:
    """Allow only complete canonical GIT_* exclusion filters over os.environ."""
    candidates = sorted(
        (node for node in ast.walk(tree) if isinstance(node, FILTER_NODES)),
        key=lambda node: (node.lineno, node.col_offset),
    )
    for node in candidates:
        violation = (
            filter_call_violation(name, text, node)
            if isinstance(node, ast.Call)
            else comprehension_violation(name, text, node)
        )
        if violation:
            return violation
    return ""


def is_marker_prefix(arg: ast.expr) -> bool:
    """True when arg is a GIT_* str constant or a tuple containing one."""
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value.startswith("GIT_")
    return isinstance(arg, ast.Tuple) and any(
        isinstance(elt, ast.Constant)
        and isinstance(elt.value, str)
        and elt.value.startswith("GIT_")
        for elt in arg.elts
    )


def has_python_marker(tree: ast.AST) -> bool:
    """True when tree calls an environment helper or startswith('GIT_*')."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in PYTHON_HELPERS:
            return True
        if isinstance(node.func, ast.Attribute) and node.func.attr in PYTHON_HELPERS:
            return True
        prefix = startswith_prefix_arg(node)
        if prefix is not None and is_marker_prefix(prefix):
            return True
    return False


def is_barrier_value(key: str, value: ast.expr) -> bool:
    """True when value assigns the accepted barrier target for key."""
    if key in BARRIER_NULL_KEYS:
        return is_os_attr(value, "devnull") or is_str_constant(value, "/dev/null")
    if key == "GIT_CONFIG_NOSYSTEM":
        return is_str_constant(value, "1")
    return False


def is_mapping_call(node: ast.AST) -> TypeGuard[ast.Call]:
    """True when node is a dict(...) or <mapping>.update(...) call."""
    if not isinstance(node, ast.Call):
        return False
    return (isinstance(node.func, ast.Name) and node.func.id == "dict") or (
        isinstance(node.func, ast.Attribute) and node.func.attr == "update"
    )


def subscript_str_key(target: ast.AST) -> str | None:
    """Return the string constant slice of target['KEY'], else None."""
    if not isinstance(target, ast.Subscript):
        return None
    if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
        return target.slice.value
    return None


def unpack_mapping_item(
    value: ast.expr,
) -> ast.Dict | ast.Call | tuple[str | None, ast.expr]:
    """Expand nested dict displays or mapping calls; keep environ or opaque unpacks."""
    if isinstance(value, ast.Dict):
        return value
    if is_mapping_call(value):
        return (None, value) if not value.keywords and is_environ_mapping(value) else value
    return (None, value)


def positional_mapping_item(
    arg: ast.expr,
) -> ast.Dict | ast.Call | tuple[str | None, ast.expr] | None:
    """Classify a positional mapping-call argument for ordered entry extraction."""
    if (
        isinstance(arg, ast.Dict)
        or is_mapping_call(arg)
        or is_environ_mapping(arg)
        or is_environ_dict_arg(arg)
    ):
        return unpack_mapping_item(arg)
    return None


def push_dict_display_children(
    node: ast.Dict,
    stack: list[ast.Dict | ast.Call | tuple[str | None, ast.expr]],
) -> None:
    """Push dict display pairs and nested **unpacks onto stack in reverse evaluation order."""
    for key, val in zip(reversed(node.keys), reversed(node.values), strict=True):
        if key is None:
            stack.append(unpack_mapping_item(val))
        elif isinstance(key, ast.Constant) and isinstance(key.value, str):
            stack.append((key.value, val))


def push_mapping_call_children(
    call: ast.Call,
    stack: list[ast.Dict | ast.Call | tuple[str | None, ast.expr]],
) -> None:
    """Push call's positional and keyword entries onto stack in reverse evaluation order."""
    for kw in reversed(call.keywords):
        stack.append(unpack_mapping_item(kw.value) if kw.arg is None else (kw.arg, kw.value))
    for arg in reversed(call.args):
        item = positional_mapping_item(arg)
        if item is not None:
            stack.append(item)


def node_mapping_entries(node: ast.AST) -> list[tuple[str | None, ast.expr]]:
    """Ordered (key, value) entries for a dict display or dict/update call; None marks **unpack."""
    if not (isinstance(node, ast.Dict) or is_mapping_call(node)):
        return []
    entries: list[tuple[str | None, ast.expr]] = []
    stack: list[ast.Dict | ast.Call | tuple[str | None, ast.expr]] = [node]
    for _ in range(len(list(ast.walk(node)))):
        if not stack:
            break
        current = stack.pop()
        if isinstance(current, tuple):
            entries.append(current)
        elif isinstance(current, ast.Dict):
            push_dict_display_children(current, stack)
        else:
            push_mapping_call_children(current, stack)
    return entries


def node_barrier_pairs(node: ast.AST) -> list[tuple[str, ast.expr]]:
    """Extract executable (key, value) candidate assignments from one AST node."""
    if isinstance(node, ast.Dict) or is_mapping_call(node):
        return [(key, val) for key, val in node_mapping_entries(node) if key is not None]
    if isinstance(node, ast.Assign):
        return [
            (key, node.value)
            for target in node.targets
            if (key := subscript_str_key(target)) is not None
        ]
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        key = subscript_str_key(node.target)
        return [(key, node.value)] if key is not None else []
    return []


def mapping_expression_nodes(tree: ast.AST) -> list[ast.Dict | ast.Call]:
    """Return dict displays and dict/update calls in tree ordered by source position."""
    return sorted(
        (node for node in ast.walk(tree) if isinstance(node, ast.Dict) or is_mapping_call(node)),
        key=lambda node: (node.lineno, node.col_offset),
    )


def post_barrier_unpack_line(node: ast.AST) -> int | None:
    """Line of the first **os.environ unpack placed after a barrier key in node, else None."""
    seen_barrier = False
    for key, value in node_mapping_entries(node):
        if key is not None and is_barrier_value(key, value):
            seen_barrier = True
        elif (
            key is None
            and seen_barrier
            and (is_environ_mapping(value) or is_environ_dict_arg(value))
        ):
            return value.lineno
    return None


def overridden_barrier_entry(node: ast.AST) -> tuple[str, int] | None:
    """First barrier key set and later overridden by a non-barrier in node, with line."""
    seen_barrier: set[str] = set()
    overridden: dict[str, int] = {}
    for key, value in node_mapping_entries(node):
        if key is None or key not in BARRIER_KEYS:
            continue
        if is_barrier_value(key, value):
            seen_barrier.add(key)
            overridden.pop(key, None)
        elif key in seen_barrier:
            overridden[key] = value.lineno
    return next(iter(overridden.items()), None)


def barrier_order_violation(name: str, tree: ast.AST) -> str:
    """Refuse **os.environ unpacking placed after GIT_CONFIG_* barrier keys."""
    for node in mapping_expression_nodes(tree):
        lineno = post_barrier_unpack_line(node)
        if lineno is not None:
            return (
                f"{name}:{lineno}: **os.environ after GIT_CONFIG_* barrier keys "
                "lets the caller override them; place the expansion first"
            )
    return ""


def barrier_override_violation(name: str, tree: ast.AST) -> str:
    """Refuse barrier keys set and then overridden by a non-barrier in one expression."""
    for node in mapping_expression_nodes(tree):
        overridden = overridden_barrier_entry(node)
        if overridden is not None:
            key, lineno = overridden
            return (
                f"{name}:{lineno}: {key} is set to a barrier and then overridden "
                "in the same expression; keep the barrier value last"
            )
    return ""


def barrier_expression_violation(name: str, tree: ast.AST) -> str:
    """First barrier order or same-expression override violation in tree, else empty."""
    return barrier_order_violation(name, tree) or barrier_override_violation(name, tree)


def fixture_config_violation(name: str, tree: ast.AST) -> str:
    """Require explicit global and system config isolation in Python fixture files."""
    path = Path(name)
    fixture = TEST_SCRIPT.search(name) or "tests" in path.parts or "fixture" in path.name
    if not fixture:
        return ""
    barrier_violation = barrier_expression_violation(name, tree)
    if barrier_violation:
        return barrier_violation
    assigned = {
        key
        for node in ast.walk(tree)
        for key, value in node_barrier_pairs(node)
        if is_barrier_value(key, value)
    }
    if "GIT_CONFIG_GLOBAL" not in assigned:
        return f"{name}: missing GIT_CONFIG_GLOBAL assignment to os.devnull"
    if not assigned.intersection(("GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")):
        return f"{name}: missing GIT_CONFIG_SYSTEM=os.devnull or GIT_CONFIG_NOSYSTEM=1 assignment"
    return ""


def python_isolation_violation(name: str, text: str, *, require_marker: bool = True) -> str:
    """Validate Python syntax, os.environ filters, isolation markers and fixture barriers."""
    try:
        tree = ast.parse(text, filename=name)
    except SyntaxError as error:
        return f"{name}:{error.lineno or 1}: cannot parse Python source: {error.msg}"
    found = CODE_GIT_WRITE.search(text)
    if found is None:
        return ""
    violation = python_filter_violation(name, text, tree)
    if violation:
        return violation
    if require_marker and not has_python_marker(tree):
        return found.group(0).strip()[:100]
    return fixture_config_violation(name, tree)


def unisolated_git(name: str, text: str) -> str:
    """Return the first unsafe Git write, filter condition or missing fixture config key."""
    if name.endswith(".py"):
        return python_isolation_violation(name, text)
    found = (SHELL_GIT_WRITE if name.endswith(SHELL_SUFFIXES) else CODE_GIT_WRITE).search(text)
    if found is None or ISOLATION_MARKER.search(text):
        return ""
    return found.group(0).strip()[:100]


def unisolated_offenders(root: Path, names: list[str], today: str) -> list[str]:
    """Diagnostics for every listed script under root that writes Git state unisolated."""
    offenders = []
    for name in names:
        if not name.endswith(SUFFIXES) or name == "scripts/ci/test_git_fixture_isolation.py":
            continue
        path = root / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        excepted = name in ISOLATION_EXCEPTIONS and today <= ISOLATION_EXCEPTION_EXPIRY
        if excepted and not name.endswith(".py"):
            continue
        sample = (
            python_isolation_violation(name, text, require_marker=not excepted)
            if name.endswith(".py")
            else unisolated_git(name, text)
        )
        if sample:
            offenders.append(sample if sample.startswith(name + ":") else f"{name}: {sample}")
    return offenders


# The sentinel run checks for changed files and nonzero exits. It is split into shards: the
# tooling suite stops a single test after 300 s (suite_registry.PER_TEST_TIMEOUT_SECONDS), and
# a hosted runner needed more than that for all 63 scripts in one test. The scripts named
# here are the measured slow ones (seconds: hosted runner standalone / this host under the
# sentinel); every other script falls into one of REST_SHARDS shards by its position in the
# sorted list, so a new script is always in a shard.
SLOW_SHARDS = {
    # 396 / 125 before its scratch tree was built once; 90 here after.
    "default_model": ("scripts/ci/tests/test-default-model-single-source.sh",),
    # 68 / 64 and 28 / 28.
    "hooks": (
        "scripts/git-hooks/test-pre-push-pr-body-lint.py",
        "scripts/githooks/tests/test_install.py",
    ),
}
CHECKOUT_READER_REASON = (
    "reads this checkout's tracked files through the hook's GIT_DIR, which the sentinel replaces "
    "with its one-file repository; a real hook names this checkout"
)
SENTINEL_EXPECTED_FAILURES: dict[str, tuple[str, frozenset[str]]] = {
    "scripts/ci/tests/test_ci_impact.py": (
        CHECKOUT_READER_REASON,
        frozenset({"test_every_top_level_repo_entry_is_known"}),
    ),
    "scripts/ci/tests/test_cuda_pin_single_source.py": (
        CHECKOUT_READER_REASON,
        frozenset(
            {
                "test_every_matchstring_hits_a_real_line_in_the_tree",
                "test_the_tree_has_sites_to_protect",
            }
        ),
    ),
    "scripts/ci/tests/test_check_licence_metadata.py": (
        CHECKOUT_READER_REASON,
        frozenset({"test_the_repository_passes"}),
    ),
    "scripts/ci/tests/test_check_tidy_coverage.py": (
        CHECKOUT_READER_REASON,
        frozenset({"test_the_repository_is_covered_today"}),
    ),
    "scripts/ci/tests/test_ci_tier.py": (
        CHECKOUT_READER_REASON,
        frozenset({"test_current_tree_passes_full_paths_drift_check"}),
    ),
}
REST_SHARDS = 2
MAX_REPORTED_FAILURE_NAMES = 10
# The one shard that cannot stay under the suite's limit on a hosted runner: its script alone
# took 396 s there. sentinel_damage() bounds the script itself at 600 s.
DEFAULT_MODEL_SHARD_TIMEOUT_SECONDS = 900


def per_test_timeout(seconds: int) -> Callable[[Any], Any]:
    """Give one test its own limit in the tooling suite; a no-op without pytest."""
    if pytest is None:
        return lambda function: function
    return pytest.mark.timeout(seconds)  # type: ignore[no-any-return]


def sentinel_shards(scripts: list[str]) -> dict[str, list[str]]:
    """Split the scratch-repository scripts into the shards the sentinel tests run."""
    slow = {name for names in SLOW_SHARDS.values() for name in names}
    shards = {
        label: [name for name in names if name in scripts] for label, names in SLOW_SHARDS.items()
    }
    rest = sorted(name for name in scripts if name not in slow)
    for index in range(REST_SHARDS):
        shards[f"rest_{index}"] = rest[index::REST_SHARDS]
    return shards


def partition_faults(scripts: list[str], shards: dict[str, list[str]]) -> list[str]:
    """Every script in exactly one shard, and no shard entry that is not a script."""
    placed = [name for names in shards.values() for name in names]
    faults = [f"{name}: in no shard" for name in sorted(set(scripts) - set(placed))]
    faults += [f"{name}: not a scratch script" for name in sorted(set(placed) - set(scripts))]
    faults += [
        f"{name}: in {placed.count(name)} shards"
        for name in sorted(set(placed))
        if placed.count(name) > 1
    ]
    return faults


def tracked_files() -> list[str]:
    """List tracked files without inheriting a caller's repository."""
    done = run_git(ROOT, "ls-files", "-z", environment=clean_git_environment())
    listing = done.stdout
    assert isinstance(listing, str)
    return [name for name in listing.split("\0") if name]


def identity_writes(text: str) -> bool:
    """True when the text writes a fixture identity into a git config."""
    return IDENTITY_WRITE.search(text) is not None


def scratch_scripts() -> list[str]:
    """Tracked test scripts that build a scratch repository and can run on their own."""
    found = []
    for name in tracked_files():
        if not TEST_SCRIPT.search(name) or name == "scripts/ci/test_git_fixture_isolation.py":
            continue
        text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
        runnable = name.endswith(".sh") or "__main__" in text
        if runnable and SCRATCH_REPOSITORY.search(text):
            found.append(name)
    return found


# No git process may start background work in the sentinel or the caller fixtures:
# see make_sentinel() and commit_caller_baseline().
SENTINEL_CONFIG = (("maintenance.auto", "false"), ("gc.auto", "0"))
BACKGROUND_WORK = re.compile(r"run_command: git (?:maintenance run|gc --auto)")


def traced_commit_starts_background_work(
    repository: Path, commit_args: Sequence[str], environment: dict[str, str]
) -> bool:
    """Run `git` `commit_args` with `GIT_TRACE=1` and report background maintenance or gc."""
    done = run_git(repository, *commit_args, environment={**environment, "GIT_TRACE": "1"})
    return BACKGROUND_WORK.search(str(done.stderr)) is not None


def commit_starts_background_work(repository: Path) -> bool:
    """True when an empty commit in `repository` makes git start maintenance or gc."""
    return traced_commit_starts_background_work(
        repository,
        (
            "-c",
            "user.name=Sentinel",
            "-c",
            "user.email=sentinel@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "probe",
        ),
        clean_git_environment(),
    )


def sentinel_environment(sentinel: Path) -> dict[str, str]:
    """The environment a git hook gives its children: GIT_DIR and GIT_INDEX_FILE."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_DIR=str(sentinel / ".git"), GIT_INDEX_FILE=str(sentinel / ".git/index"))
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    # Auto-maintenance would race the snapshot with a transient objects/maintenance.lock.
    environment.update(
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="maintenance.auto",
        GIT_CONFIG_VALUE_0="false",
        GIT_CONFIG_KEY_1="gc.auto",
        GIT_CONFIG_VALUE_1="0",
    )
    return environment


def make_sentinel(root: Path) -> Path:
    """A committed repository whose files must be byte-identical after a hook-run script."""
    sentinel = root / "sentinel"
    sentinel.mkdir()
    clean = clean_git_environment()
    run_git(sentinel, "init", "-q", "-b", "master", environment=clean)
    # A commit starts `git maintenance run --auto --detach`. The detached process holds
    # objects/maintenance.lock for a moment after the commit returned; on a hosted runner the
    # first snapshot caught it and the script under test was blamed for the difference. Switch
    # auto-maintenance off in the sentinel itself, before its baseline commit.
    for key, value in SENTINEL_CONFIG:
        run_git(sentinel, "config", key, value, environment=clean)
    (sentinel / "tracked").write_text("caller work\n")
    run_git(sentinel, "add", "tracked", environment=clean)
    run_git(
        sentinel,
        "-c", "user.name=Sentinel", "-c", "user.email=sentinel@example.invalid",
        "commit", "-qm", "sentinel baseline",
        environment=clean,
    )  # fmt: skip
    return sentinel


def unittest_failure_names(lines: list[str]) -> set[str]:
    """Collect test names from unittest failure and error headers."""
    return {
        match.group(1)
        for line in lines
        if (match := re.match(r"^(?:FAIL|ERROR): (test\w*) \(", line))
    }


def commit_caller_baseline(repository: Path, user_name: str, message: str) -> None:
    """Initialise a caller fixture repository with background maintenance disabled."""
    repository.mkdir(exist_ok=True)
    clean = clean_git_environment()
    run_git(repository, "init", "-q", "-b", "master", environment=clean)
    for key, value in SENTINEL_CONFIG:
        run_git(repository, "config", key, value, environment=clean)
    (repository / "tracked").write_text("committed caller work\n")
    run_git(repository, "add", "tracked", environment=clean)
    identity = ("-c", f"user.name={user_name}", "-c", "user.email=fixture@example.invalid")
    if traced_commit_starts_background_work(
        repository, (*identity, "commit", "-qm", message), clean
    ):
        raise AssertionError(
            f"caller baseline commit started background maintenance in {repository}"
        )


def declared_failure_report(stderr: str, returncode: int, declared: frozenset[str]) -> str:
    """Validate the unittest report before accepting a declared failure."""
    lines = stderr.splitlines()
    ran = any(re.match(r"^Ran [1-9][0-9]* tests? in ", line) for line in lines)
    if not ran:
        last = next((line.strip() for line in reversed(lines) if line.strip()), "")
        return f"exit {returncode} before unittest ran: {last[:200]}"
    found = unittest_failure_names(lines)
    if found != declared:
        return f"declared failures {sorted(declared)}, got {sorted(found)}"
    return ""


# What the scratch scripts import when the sentinel runs them with the hook's
# interpreter: flawfinder, identify and PyYAML directly; pre-commit for the hook
# installer tests; pytest with its timeout plugin for the suite runners.
SENTINEL_HOOK_ROOTS = frozenset(
    {"flawfinder", "identify", "pyyaml", "pre-commit", "pytest-timeout"}
)
LOCK_PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^ \\;]+)")
LOCK_VIA = re.compile(r"^\s+#\s+(?:via\s+)?([A-Za-z0-9_.-]+)\s*$")
MAX_LOCK_LINES = 20000
MAX_CONFIG_REPOS = 200
MAX_REPO_HOOKS = 500
MAX_TOTAL_HOOKS = 1000
MAX_HOOK_DEPS = 200
MAX_JSON_PAIRS = 2000
MAX_PACKAGE_RULES = 500
MAX_RULE_DEPS = 500
PATTERN_VALUE = re.compile(r"^/|[*!{]")
ALLOWED_SKIP_RULE_KEYS = frozenset(
    {"description", "matchManagers", "matchDepTypes", "matchDepNames", "enabled"}
)


def package_key(name: str) -> str:
    """Normalise a distribution name to its PEP 503 key."""
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_graph(lock: str) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Read each pinned version and the packages its pip-compile "# via" lines name."""
    pins: dict[str, str] = {}
    parents: dict[str, set[str]] = {}
    current = ""
    for line in lock.splitlines()[:MAX_LOCK_LINES]:
        if pin := LOCK_PIN.match(line):
            current = package_key(pin.group(1))
            pins[current] = pin.group(2)
            parents[current] = set()
        elif (via := LOCK_VIA.match(line)) and current and via.group(1) != "via":
            parents[current].add(package_key(via.group(1)))
    return pins, parents


def sentinel_hook_requirements(lock: str) -> dict[str, str]:
    """Pin every root and everything the lock installs for it, at the lock versions."""
    pins, parents = lock_graph(lock)
    needed = set(SENTINEL_HOOK_ROOTS)
    for _ in range(len(pins) + 1):
        grown = needed | {name for name, via in parents.items() if via & needed}
        if grown == needed:
            break
        needed = grown
    return {name: pins.get(name, "") for name in needed}


def repo_hook_dicts(repo: object) -> list[dict[object, object]] | None:
    """Return hook dicts from one pre-commit repo entry, or None if over bound."""
    if not isinstance(repo, dict) or not isinstance(repo.get("hooks"), list):
        return []
    entries = repo["hooks"]
    if len(entries) > MAX_REPO_HOOKS:
        return None
    return [hook for hook in entries[:MAX_REPO_HOOKS] if isinstance(hook, dict)]


def pre_commit_hooks(config: str) -> list[dict[object, object]] | None:
    """Return hook mappings from a pre-commit config, or None when malformed."""
    try:
        data: object = yaml.safe_load(config)
    except yaml.YAMLError:
        return None
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, list) or len(repos) > MAX_CONFIG_REPOS:
        return None
    hooks: list[dict[object, object]] = []
    for repo in repos[:MAX_CONFIG_REPOS]:
        found = repo_hook_dicts(repo)
        if found is None:
            return None
        hooks.extend(found)
    return hooks


def sentinel_hook_dependencies(config: str) -> list[object] | None:
    """Return the sentinel hook's additional_dependencies when it is a python hook."""
    hooks = pre_commit_hooks(config)
    if hooks is None or len(hooks) > MAX_TOTAL_HOOKS:
        return None
    for hook in hooks[:MAX_TOTAL_HOOKS]:
        if hook.get("id") != "test-git-fixture-isolation":
            continue
        deps = hook.get("additional_dependencies")
        if hook.get("language") != "python" or not isinstance(deps, list):
            return None
        return deps
    return None


def sentinel_hook_matches_lock(config: str, lock: str) -> bool:
    """The hook pins exactly the lock closure of its roots, at the lock versions."""
    deps = sentinel_hook_dependencies(config)
    if deps is None:
        return False
    parsed = [
        re.fullmatch(r"([A-Za-z0-9_.-]+)==([^ \\]+)", dep) for dep in deps if isinstance(dep, str)
    ]
    if len(parsed) != len(deps) or any(match is None for match in parsed):
        return False
    versions = {
        package_key(match.group(1)): match.group(2) for match in parsed if match is not None
    }
    wanted = sentinel_hook_requirements(lock)
    return len(versions) == len(deps) and all(wanted.values()) and versions == wanted


def unique_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Build a JSON object while refusing duplicate keys."""
    if len(pairs) > MAX_JSON_PAIRS:
        raise ValueError("JSON object exceeds pair bound")
    mapping = dict(pairs[:MAX_JSON_PAIRS])
    if len(mapping) != len(pairs):
        raise ValueError("duplicate JSON key")
    return mapping


def lock_tied_pin(dep: str, lock_pins: dict[str, str]) -> tuple[str, str, str] | None:
    """Return (key, hook_version, lock_version) when dep is an exact pin in lock_pins."""
    match = LOCK_PIN.fullmatch(dep)
    if match is None or "=" in match.group(2):
        return None
    key = package_key(match.group(1))
    lock_version = lock_pins.get(key)
    return (key, match.group(2), lock_version) if lock_version is not None else None


def hook_exact_pin_keys(
    hook: dict[object, object],
    lock_pins: dict[str, str],
    mismatches: list[str] | None = None,
) -> set[str] | None:
    """Return lock-pinned exact dependency keys for one python hook, or None if invalid."""
    if hook.get("language") != "python":
        return set()
    deps = hook.get("additional_dependencies", [])
    if not isinstance(deps, list) or len(deps) > MAX_HOOK_DEPS:
        return None
    tied: set[str] = set()
    for dep in deps[:MAX_HOOK_DEPS]:
        if not isinstance(dep, str):
            return None
        tied_pin = lock_tied_pin(dep, lock_pins)
        if tied_pin is None:
            continue
        key, version, lock_version = tied_pin
        if version != lock_version:
            if mismatches is not None:
                mismatches.append(f"{hook.get('id', '?')}: {key}=={version} != {lock_version}")
            return None
        tied.add(key)
    return tied


def lock_tied_hook_pins(
    config: str, lock: str, mismatches: list[str] | None = None
) -> set[str] | None:
    """Collect package keys of exact python-hook pins matching the lock versions."""
    hooks = pre_commit_hooks(config)
    pins, _ = lock_graph(lock)
    if hooks is None or not pins or len(hooks) > MAX_TOTAL_HOOKS:
        return None
    tied: set[str] = set()
    ok = True
    for hook in hooks[:MAX_TOTAL_HOOKS]:
        keys = hook_exact_pin_keys(hook, pins, mismatches)
        if keys is None:
            ok = False
        else:
            tied |= keys
    return tied if ok else None


def renovate_package_rules(renovate: str) -> list[dict[str, object]] | None:
    """Parse renovate.json without duplicate keys and return its packageRules dicts."""
    try:
        doc: object = json.loads(renovate, object_pairs_hook=unique_json_pairs)
    except ValueError:
        return None
    rules = doc.get("packageRules") if isinstance(doc, dict) else None
    if not isinstance(rules, list) or len(rules) > MAX_PACKAGE_RULES:
        return None
    parsed = [rule for rule in rules[:MAX_PACKAGE_RULES] if isinstance(rule, dict)]
    return parsed if len(parsed) == len(rules) else None


def is_lock_tied_skip_rule(rule: dict[str, object], tied: set[str]) -> bool:
    """True when a Renovate packageRule disables pre-commit-python for the lock-tied set."""
    required = (rule.get("matchManagers"), rule.get("matchDepTypes"))
    if required != (["pre-commit"], ["pre-commit-python"]) or rule.get("enabled") is not False:
        return False
    names = rule.get("matchDepNames")
    if (
        not isinstance(names, list)
        or len(names) > MAX_RULE_DEPS
        or not (set(rule) <= ALLOWED_SKIP_RULE_KEYS)
    ):
        return False
    normalised = {package_key(name) for name in names[:MAX_RULE_DEPS] if isinstance(name, str)}
    return len(normalised) == len(names) and normalised == tied


def selector_can_match(
    values: object,
    allowed: set[str] | frozenset[str],
    normalise: Callable[[str], str] = str,
) -> bool:
    """True when a Renovate match* value is absent, non-literal, or intersects allowed."""
    if values is None:
        return True
    if not isinstance(values, list) or not (0 < len(values) <= MAX_RULE_DEPS):
        return True
    for item in values[:MAX_RULE_DEPS]:
        if (
            not isinstance(item, str)
            or PATTERN_VALUE.search(item) is not None
            or normalise(item) in allowed
        ):
            return True
    return False


def rule_can_override_lock_tied(rule: dict[str, object], tied: set[str]) -> bool:
    """True when a later packageRule can re-enable a lock-tied pre-commit-python pin."""
    if rule.get("enabled") is not True:
        return False
    return (
        selector_can_match(rule.get("matchManagers"), {"pre-commit"})
        and selector_can_match(rule.get("matchDepTypes"), {"pre-commit-python"})
        and selector_can_match(rule.get("matchDepNames"), tied, package_key)
        and selector_can_match(rule.get("matchPackageNames"), tied, package_key)
    )


def renovate_skips_lock_tied_hook_pins(config: str, lock: str, renovate: str) -> bool:
    """The lock-tied python-hook pins match one disabled pre-commit-python rule."""
    tied = lock_tied_hook_pins(config, lock)
    rules = renovate_package_rules(renovate)
    if not tied or rules is None:
        return False
    matches = [
        index
        for index, rule in enumerate(rules[:MAX_PACKAGE_RULES])
        if is_lock_tied_skip_rule(rule, tied)
    ]
    if len(matches) != 1:
        return False
    later = rules[matches[0] + 1 : MAX_PACKAGE_RULES]
    return not any(rule_can_override_lock_tied(rule, tied) for rule in later[:MAX_PACKAGE_RULES])


def sentinel_damage(script: str, directory: Path) -> list[str]:
    """List sentinel changes and unexpected exit statuses from a hook-run script."""
    sentinel = make_sentinel(directory)
    before = snapshot(sentinel)
    path = Path(script) if Path(script).is_absolute() else ROOT / script
    executable = sys.executable if path.suffix == ".py" else shells.usable_bash_or_skip()
    result = run_command(
        [executable, str(path)],
        allowed_executables=(executable,),
        cwd=ROOT,
        env=sentinel_environment(sentinel),
        text=True,
        capture_output=True,
        timeout_seconds=600,
        check=False,
    )
    after = snapshot(sentinel)
    damage = sorted(
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    )
    if result.returncode != 0 and script in SENTINEL_EXPECTED_FAILURES:
        issue = declared_failure_report(
            str(result.stderr), result.returncode, SENTINEL_EXPECTED_FAILURES[script][1]
        )
        if issue:
            damage.append(issue)
    if result.returncode != 0 and script not in SENTINEL_EXPECTED_FAILURES:
        lines = str(result.stderr).splitlines()
        last = next((line.strip() for line in reversed(lines) if line.strip()), "")
        names = sorted(unittest_failure_names(lines))
        if names:
            listed = ", ".join(names[:MAX_REPORTED_FAILURE_NAMES])
            if len(names) > MAX_REPORTED_FAILURE_NAMES:
                listed += ", ..."
            last += f"; failing: {listed}"
        else:
            last = last[:200]
        damage.append(f"exit {result.returncode}: {last}")
    if result.returncode == 0 and script in SENTINEL_EXPECTED_FAILURES:
        damage.append("declared expected-fail, but exit 0")
    return damage


def snapshot(directory: Path) -> dict[str, bytes]:
    """Capture config, refs, object store, index and work without refreshing Git."""
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


def clean_git_environment() -> dict[str, str]:
    """Return a deterministic environment with all caller Git state removed."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
    return clean


def run_git(path: Path, *args: str, environment: dict[str, str]) -> CommandResult:
    """Run Git only inside a disposable fixture repository."""
    return run_command(
        [GIT, "-C", str(path), *args],
        allowed_executables=(GIT,),
        env=environment,
        text=True,
        capture_output=True,
        check=True,
        timeout_seconds=60,
    )


def linked_hook_command(root: Path, old_command: bool) -> list[str]:
    """Select the destructive control or the isolated fixed helper."""
    if old_command:
        return [GIT, "init", "-q", str(root / "old-fixture")]
    return [
        sys.executable,
        str(ROOT / "scripts/ci/tests/test_level_zero_single_source.py"),
        "LevelZeroSingleSource.test_workflow_checker_entrypoint_retains_container_validation",
    ]


# Only the runs of this script are skipped on Windows; the static gate and the other
# fixtures do not depend on it and keep running there.
CLEANUP_FIXTURE = "scripts/dev/test-cleanup-agent-state.sh"
ON_WINDOWS = os.name == "nt"
skip_cleanup_fixture_on_windows = unittest.skipIf(
    ON_WINDOWS,
    "the Git Bash fixture quotes spaces in the scratch worktree path, so git "
    "refuses to register it on Windows ('agent-clean\\ space: not a registered "
    "worktree'); the Tooling Tests job (ubuntu-26.04) holds the evidence "
    "(HISS-21)",
)


def hook_scripts(scripts: list[str]) -> list[str]:
    """Drop the fixture Git Bash cannot register on Windows."""
    selected = list(scripts)
    if ON_WINDOWS and CLEANUP_FIXTURE in selected:  # see skip_cleanup_fixture_on_windows
        selected.remove(CLEANUP_FIXTURE)
    return selected


# Only the unfiltered hook runs every shard in this process. Pytest and
# explicit unittest selections retain their independent shard budgets.
FULL_HOOK = __name__ == "__main__" and len(sys.argv) == 1


class SkippedSentinel:
    """A script whose run skipped (for example, no usable Bash on Windows)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


SentinelResult = list[str] | SkippedSentinel


def run_sentinels(scripts: list[str]) -> dict[str, SentinelResult]:
    """Run independent scripts with one disposable repository per invocation.

    A script that times out or cannot run is a finding of that script alone: raising
    here would discard the results of every other script. A SkipTest is kept with its
    script too, so one shell skip cannot discard a Python script's finding.
    """

    def damage(script: str) -> SentinelResult:
        try:
            with tempfile.TemporaryDirectory(prefix="git-identity-sentinel-") as directory:
                return sentinel_damage(script, Path(directory))
        except unittest.SkipTest as skip:
            return SkippedSentinel(str(skip))
        except Exception as error:
            return [f"did not finish: {type(error).__name__}: {str(error)[:200]}"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(scripts, pool.map(damage, scripts), strict=True))


class GitFixtureIsolation(unittest.TestCase):
    _hook_results: dict[str, SentinelResult] | None = None

    def exercise(self, helper: str, variables: tuple[str, ...]) -> None:
        with tempfile.TemporaryDirectory(prefix="git-fixture-isolation-") as directory:
            root = Path(directory)
            caller = root / "caller"
            caller.mkdir()
            temporary = root / "scratch"
            temporary.mkdir()
            # Even the adversarial test's setup must never inherit a real
            # caller's repository, index, object store or config overrides.
            commit_caller_baseline(caller, "Isolation Test", "test: caller baseline")
            clean = clean_git_environment()
            (caller / "staged").write_text("unique staged caller work\n")
            run_git(caller, "add", "staged", environment=clean)
            (caller / "tracked").write_text("unique unstaged caller work\n")
            poison = {
                "GIT_DIR": str(caller / ".git"),
                "GIT_COMMON_DIR": str(caller / ".git"),
                "GIT_WORK_TREE": str(caller),
                "GIT_INDEX_FILE": str(caller / ".git/index"),
                "GIT_CONFIG_PARAMETERS": "'core.bare=true' 'fixture.marker=inherited'",
            }
            environment = {
                **clean,
                **{key: poison[key] for key in variables},
                "TMPDIR": str(temporary),
            }
            before = snapshot(caller)
            executable = sys.executable if helper.endswith(".py") else shells.usable_bash_or_skip()
            result = run_command(
                [executable, str(ROOT / helper)],
                allowed_executables=(executable,),
                cwd=root,
                env=environment,
                text=True,
                capture_output=True,
                timeout_seconds=90,
                check=False,
            )
            after = snapshot(caller)
            changed = sorted(
                key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
            )
            self.assertEqual(
                changed, [], f"{helper} changed caller files under {variables}: {changed}"
            )
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])

    def check_helper(self, helper: str) -> None:
        for variables in (*((variable,) for variable in VARIABLES), VARIABLES):
            with self.subTest(helper=helper, variables=variables):
                self.exercise(helper, variables)

    def test_python_helper_runs_without_a_bash_probe(self) -> None:
        module = sys.modules[__name__]
        executed: list[list[str]] = []

        def record_run(argv: list[str], **_kwargs: object) -> CommandResult:
            executed.append(argv)
            return CommandResult(tuple(argv), 0, "", "")

        with (
            patch.object(
                shells,
                "usable_bash_or_skip",
                side_effect=AssertionError("Python helper probed bash"),
            ),
            patch.object(module, "commit_caller_baseline"),
            patch.object(module, "run_git"),
            patch.object(module, "run_command", side_effect=record_run),
        ):
            self.check_helper("scripts/ci/test_ffmpeg_patch_stack.py")
        self.assertEqual(len(executed), len(VARIABLES) + 1)
        self.assertTrue(all(argv[0] == sys.executable for argv in executed))
        helper = module.ROOT / "scripts/ci/test_ffmpeg_patch_stack.py"
        self.assertTrue(all(Path(argv[1]) == helper for argv in executed))

    def test_replay_fixture(self) -> None:
        self.check_helper("scripts/ci/test_ffmpeg_patch_stack.py")

    def test_smoke_fixture(self) -> None:
        self.check_helper("scripts/ci/test_ffmpeg_patch_smoke_safety.py")

    @skip_cleanup_fixture_on_windows
    def test_cleanup_fixture(self) -> None:
        self.check_helper(CLEANUP_FIXTURE)

    def test_state_md_resolver_fixture(self) -> None:
        self.check_helper("scripts/dev/test-resolve-state-md-conflict.py")

    def test_dependency_classifier_fixture(self) -> None:
        self.check_helper("scripts/ci/test-classify-dependency-pr.sh")

    def test_level_zero_fixture(self) -> None:
        self.check_helper("scripts/ci/tests/test_level_zero_single_source.py")

    def test_real_linked_worktree_hook_preserves_shared_repository(self) -> None:
        # A real Git hook supplies GIT_DIR even when its caller has no Git
        # variables. Keep both the old-command control and fixed helper inside
        # fresh disposable linked repositories, never the developer's checkout.
        for old_command in (True, False):
            with (
                self.subTest(old_command=old_command),
                tempfile.TemporaryDirectory(prefix="git-linked-hook-") as directory,
            ):
                root = Path(directory)
                caller = root / "caller"
                linked = root / "linked"
                caller.mkdir()
                commit_caller_baseline(caller, "Linked Hook Test", "test: linked hook baseline")
                git = partial(run_git, environment=clean_git_environment())
                git(caller, "worktree", "add", "-q", "-b", "linked", str(linked))
                for path in (caller, linked):
                    (path / "staged").write_text("unique staged work\n")
                    git(path, "add", "staged")
                    (path / "tracked").write_text("unique unstaged work\n")
                self.assertEqual(
                    git(caller, "config", "--local", "--get", "core.bare").stdout, "false\n"
                )
                marker = root / "hook-environment.json"
                command = linked_hook_command(root, old_command)
                hook = caller / ".git/hooks/pre-commit"
                hook.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, subprocess\nfrom pathlib import Path\n"
                    f"Path({str(marker)!r}).write_text(json.dumps({{'GIT_DIR': os.environ.get('GIT_DIR')}}))\n"
                    f"subprocess.run({command!r}, check=True)\n"
                )
                hook.chmod(0o700)
                before_caller, before_linked = snapshot(caller), snapshot(linked)
                git(linked, "hook", "run", "pre-commit")
                inherited = json.loads(marker.read_text())["GIT_DIR"]
                self.assertEqual((linked / inherited).resolve(), caller / ".git/worktrees/linked")
                after_caller, after_linked = snapshot(caller), snapshot(linked)
                if old_command:
                    self.assertNotEqual(after_caller[".git/config"], before_caller[".git/config"])
                    self.assertIn(b"bare = true", after_caller[".git/config"])
                else:
                    self.assertEqual(after_caller, before_caller)
                    self.assertEqual(after_linked, before_linked)

    def test_no_script_writes_a_fixture_identity_into_a_git_config(self) -> None:
        today = datetime.date.today().isoformat()
        offenders = []
        for name in tracked_files():
            if not name.endswith(SUFFIXES) and Path(name).name != "Makefile":
                continue
            path = ROOT / name
            if not path.is_file():
                continue
            if not identity_writes(path.read_text(encoding="utf-8", errors="replace")):
                continue
            if name not in IDENTITY_EXCEPTION_FILES or today > IDENTITY_EXCEPTION_EXPIRY:
                offenders.append(name)
        self.assertEqual(
            offenders,
            [],
            "fixture identity written to a git config; use GIT_AUTHOR_*/GIT_COMMITTER_* "
            "(scripts/lib/clean-git-env.sh) or `git -c user.*=`: " + ", ".join(offenders),
        )

    def test_identity_exceptions_are_live_and_needed(self) -> None:
        self.assertGreaterEqual(
            IDENTITY_EXCEPTION_EXPIRY, datetime.date.today().isoformat(), "exceptions expired"
        )
        self.assertRegex(IDENTITY_EXCEPTION_REASON, EXCEPTION_CATEGORY)
        for name in IDENTITY_EXCEPTION_FILES:
            with self.subTest(name=name):
                text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
                self.assertTrue(identity_writes(text), "no longer needed: remove the exception")

    def test_identity_rule_refuses_the_planted_old_scripts(self) -> None:
        # Negative controls: the exact lines of the scripts that leaked `t@t` on 2026-10-08.
        for planted in (
            'cd "$tmp"\ngit init -q\ngit config user.email t@t\ngit config user.name t\n',
            'git -C "$dst" config user.email t@t\n',
            '        self.git("config", "user.email", "test@example.invalid")\n',
        ):
            with self.subTest(planted=planted):
                self.assertTrue(identity_writes(planted))
        for allowed in (
            "git -c user.name=t -c user.email=t@example.invalid commit -qm x\n",
            "export GIT_AUTHOR_EMAIL=t@example.invalid\n",
            "git config --get user.email\n",
        ):
            with self.subTest(allowed=allowed):
                self.assertFalse(identity_writes(allowed))

    def test_planted_leaking_script_damages_the_sentinel(self) -> None:
        # Runtime negative controls, each run the way a hook runs it: the old
        # test-preflight-msvcism.sh pattern (identity), the two other keys that reached the
        # shared config (core.bare, uploadpack.*), and a clone. Each must change the sentinel;
        # the gate below must be able to see that.
        head = '#!/usr/bin/env bash\nset -euo pipefail\ntmp=$(mktemp -d)\ncd "$tmp"\ngit init -q\n'
        planted = {
            "identity": (
                head + "git config user.email t@t\ngit config user.name t\n",
                ".git/config",
            ),
            "core.bare": (head + "git config core.bare true\n", ".git/config"),
            "uploadpack": (
                head + "git config uploadpack.allowAnySHA1InWant true\n",
                ".git/config",
            ),
            "clone": (
                head + "git -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty"
                ' -m x\ngit clone -q "$tmp" "$tmp/copy"\n',
                "",
            ),
        }
        for label, (body, expected) in planted.items():
            with (
                self.subTest(leak=label),
                tempfile.TemporaryDirectory(prefix="git-identity-planted-") as directory,
            ):
                root = Path(directory)
                leak = root / "test-planted-leak.sh"
                leak.write_text(body)
                changed = sentinel_damage(str(leak), root)
                self.assertNotEqual(changed, [], f"{label}: the sentinel saw nothing")
                if expected:
                    self.assertIn(expected, changed)

    def test_sentinel_reports_python_import_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sentinel-python-failure-") as directory:
            root = Path(directory)
            script = root / "test-failure.py"
            script.write_text("import vmafx_planted_missing_module\n")
            self.assertEqual(
                sentinel_damage(str(script), root),
                ["exit 1: ModuleNotFoundError: No module named 'vmafx_planted_missing_module'"],
            )

    def test_sentinel_reports_bash_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sentinel-bash-failure-") as directory:
            root = Path(directory)
            script = root / "test-failure.sh"
            script.write_text("exit 1\n")
            self.assertEqual(sentinel_damage(str(script), root), ["exit 1: "])

    def planted_unittest_damage(self, methods: str) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="sentinel-unittest-") as directory:
            root = Path(directory)
            script = root / "test-planted.py"
            script.write_text(
                "import unittest\nclass Planted(unittest.TestCase):\n"
                + methods
                + "unittest.main()\n"
            )
            return sentinel_damage(str(script), root)

    def test_sentinel_names_failing_test(self) -> None:
        damage = self.planted_unittest_damage("    def test_planted_fail(self): self.fail()\n")
        self.assertEqual(damage, ["exit 1: FAILED (failures=1); failing: test_planted_fail"])

    def test_sentinel_accepts_passing_unittest(self) -> None:
        damage = self.planted_unittest_damage("    def test_planted_pass(self): pass\n")
        self.assertEqual(damage, [])

    def test_sentinel_names_failure_and_error(self) -> None:
        damage = self.planted_unittest_damage(
            "    def test_alpha(self): self.fail()\n    def test_zulu(self): raise RuntimeError()\n"
        )
        self.assertEqual(
            damage, ["exit 1: FAILED (failures=1, errors=1); failing: test_alpha, test_zulu"]
        )

    def test_sentinel_names_first_ten_failures(self) -> None:
        methods = "".join(f"    def test_{i:02d}(self): self.fail()\n" for i in range(11))
        self.assertEqual(
            self.planted_unittest_damage(methods),
            [
                "exit 1: FAILED (failures=11); failing: test_00, test_01, test_02, test_03, "
                "test_04, test_05, test_06, test_07, test_08, test_09, ..."
            ],
        )

    def test_sentinel_accepts_successful_python(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sentinel-python-success-") as directory:
            root = Path(directory)
            script = root / "test-success.py"
            script.write_text("pass\n")
            self.assertEqual(sentinel_damage(str(script), root), [])

    def test_sentinel_declared_failure_matches(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sentinel-declared-") as directory:
            root = Path(directory)
            script = root / "test-expected.py"
            script.write_text(
                "import unittest\nclass Planted(unittest.TestCase):\n"
                "    def test_planted(self): self.fail('planted')\n"
                "unittest.main()\n"
            )
            with patch.dict(
                SENTINEL_EXPECTED_FAILURES, {str(script): ("planted", frozenset({"test_planted"}))}
            ):
                self.assertEqual(sentinel_damage(str(script), root), [])

    def test_sentinel_declared_crash_before_unittest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sentinel-declared-crash-") as directory:
            root = Path(directory)
            script = root / "test-crash.py"
            script.write_text("import vmafx_planted_missing_module\n")
            with patch.dict(
                SENTINEL_EXPECTED_FAILURES, {str(script): ("planted", frozenset({"test_planted"}))}
            ):
                self.assertEqual(
                    sentinel_damage(str(script), root),
                    [
                        "exit 1 before unittest ran: ModuleNotFoundError: No module named 'vmafx_planted_missing_module'"
                    ],
                )

    def test_sentinel_declared_failure_differs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sentinel-declared-diff-") as directory:
            root = Path(directory)
            script = root / "test-diff.py"
            script.write_text(
                "import unittest\nclass Planted(unittest.TestCase):\n"
                "    def test_other(self): self.fail('planted')\n"
                "unittest.main()\n"
            )
            with patch.dict(
                SENTINEL_EXPECTED_FAILURES, {str(script): ("planted", frozenset({"test_planted"}))}
            ):
                self.assertEqual(
                    sentinel_damage(str(script), root),
                    ["declared failures ['test_planted'], got ['test_other']"],
                )

    def test_sentinel_declared_failure_is_stale(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sentinel-declared-stale-") as directory:
            root = Path(directory)
            script = root / "test-success.py"
            script.write_text("pass\n")
            with patch.dict(
                SENTINEL_EXPECTED_FAILURES, {str(script): ("planted", frozenset({"test_planted"}))}
            ):
                self.assertEqual(
                    sentinel_damage(str(script), root), ["declared expected-fail, but exit 0"]
                )

    def test_the_sentinel_starts_no_background_maintenance(self) -> None:
        with tempfile.TemporaryDirectory(prefix="git-identity-maintenance-") as directory:
            root = Path(directory)
            # Negative control: a repository without the two settings starts maintenance on
            # every commit, which is the process that raced the snapshot.
            plain = root / "plain"
            plain.mkdir()
            run_git(plain, "init", "-q", "-b", "master", environment=clean_git_environment())
            self.assertTrue(commit_starts_background_work(plain))
            sentinel = make_sentinel(root)
            self.assertFalse(commit_starts_background_work(sentinel))
            # Two snapshots with nothing in between are equal: no lock file comes or goes.
            self.assertEqual(snapshot(sentinel), snapshot(sentinel))

    def test_the_caller_baseline_starts_no_background_maintenance(self) -> None:
        with tempfile.TemporaryDirectory(prefix="git-caller-maintenance-") as directory:
            root = Path(directory)
            clean = clean_git_environment()
            plain = root / "plain"
            plain.mkdir()
            run_git(plain, "init", "-q", "-b", "master", environment=clean)
            self.assertTrue(commit_starts_background_work(plain))
            unconfigured = root / "unconfigured"
            with (
                patch.object(sys.modules[__name__], "SENTINEL_CONFIG", ()),
                self.assertRaisesRegex(AssertionError, re.escape(str(unconfigured))),
            ):
                commit_caller_baseline(
                    unconfigured, "Unconfigured Caller Test", "test: unconfigured caller"
                )
            caller = root / "caller"
            caller.mkdir()
            commit_caller_baseline(caller, "Caller Baseline Test", "test: caller baseline")
            self.assertIs(commit_starts_background_work(caller), False)
            self.assertEqual(snapshot(caller), snapshot(caller))
            maintenance = run_git(
                caller, "config", "--local", "--get", "maintenance.auto", environment=clean
            )
            gc_auto = run_git(caller, "config", "--local", "--get", "gc.auto", environment=clean)
            self.assertEqual(maintenance.stdout, "false\n")
            self.assertEqual(gc_auto.stdout, "0\n")

    def test_the_fixture_helper_starts_no_background_maintenance(self) -> None:
        # A detached repack deleted the loose objects of a scratch repository while
        # test-default-model-single-source.sh copied it (`cp: cannot stat .git/objects/..`).
        # A commit after scripts/lib/clean-git-env.sh must start neither maintenance nor gc;
        # the same commit after drop-git-env.sh alone is the control that does.
        script = (
            'set -euo pipefail\n. "$1"\ntmp=$(mktemp -d)\ncd "$tmp"\ngit init -q\n'
            "GIT_TRACE=1 git -c user.name=F -c user.email=f@example.invalid "
            'commit -q --allow-empty -m x 2>&1\nrm -rf "$tmp"\n'
        )

        bash = shells.usable_bash_or_skip()

        def trace(helper: str) -> str:
            done = run_command(
                [bash, "-c", script, "trace", str(ROOT / "scripts/lib" / helper)],
                allowed_executables=(bash,),
                env=clean_git_environment(),
                text=True,
                capture_output=True,
                check=True,
                timeout_seconds=60,
            )
            return str(done.stdout)

        self.assertRegex(trace("drop-git-env.sh"), BACKGROUND_WORK)
        self.assertNotRegex(trace("clean-git-env.sh"), BACKGROUND_WORK)

    def test_the_isolated_form_of_each_planted_script_leaves_the_sentinel_alone(self) -> None:
        # The same commands after scripts/lib/clean-git-env.sh: the controls above fail for
        # the missing isolation, not for the commands.
        helper = ROOT / "scripts/lib/clean-git-env.sh"
        body = (
            f'#!/usr/bin/env bash\nset -euo pipefail\n. "{helper}"\ntmp=$(mktemp -d)\ncd "$tmp"\n'
            "git init -q\ngit config core.bare false\n"
            "git config uploadpack.allowAnySHA1InWant true\n"
            'git commit -q --allow-empty -m x\ngit clone -q "$tmp" "$tmp/copy"\n'
        )
        with tempfile.TemporaryDirectory(prefix="git-identity-isolated-") as directory:
            root = Path(directory)
            script = root / "test-planted-isolated.sh"
            script.write_text(body)
            self.assertEqual(sentinel_damage(str(script), root), [])

    def test_no_script_creates_or_configures_a_repository_unisolated(self) -> None:
        self.check_python_isolation_controls()
        today = datetime.date.today().isoformat()
        offenders = unisolated_offenders(ROOT, tracked_files(), today)
        self.assertEqual(
            offenders,
            [],
            "git creates or configures a repository with the caller's GIT_* still set; source "
            "scripts/lib/clean-git-env.sh (or drop-git-env.sh), or build the environment "
            'without keys that start with "GIT_":\n' + "\n".join(offenders),
        )

    def check_python_isolation_controls(self) -> None:
        """Replay rejected filters, required config keys and accepted fixture forms."""
        self.test_isolation_rule_refuses_underscore_git_helpers()
        self.test_isolation_rule_ignores_read_only_and_unrelated_helpers()
        name = "tests/test_fixture.py"
        create = 'git("init", "-q")\n'
        canonical = '{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}'
        config = 'env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")\n'
        for condition in (
            'not k.startswith("GIT_") or k.startswith("GIT_CONFIG_")',
            'not k.startswith("GIT_") and not k.startswith("GIT_CONFIG")',
            'k.startswith("GIT_CONFIG_")',
            'not k.startswith("GIT_CONFIG_")',
        ):
            for expression in (
                canonical.replace('not k.startswith("GIT_")', condition),
                f"filter(lambda k: {condition}, os.environ)",
                f"[k for k in os.environ if {condition}]",
                f"(k for k in os.environ if {condition})",
            ):
                text = "env = " + expression + "\n"
                with self.subTest(condition=condition, expression=expression):
                    diagnostic = unisolated_git(name, text + config + create)
                    self.assertIn(f"{name}:1", diagnostic)
                    self.assertIn(condition, diagnostic)
                    self.assertIn(
                        f"{name}:2", unisolated_git(name, canonical + "\n" + text + create)
                    )
        for config_text, missing in (
            ('env.update(GIT_CONFIG_NOSYSTEM="1")\n', "GIT_CONFIG_GLOBAL"),
            ("env.update(GIT_CONFIG_GLOBAL=os.devnull)\n", "GIT_CONFIG_SYSTEM"),
        ):
            with self.subTest(missing=missing):
                diagnostic = unisolated_git(
                    name, "env = " + canonical + "\n" + config_text + create
                )
                self.assertIn(name, diagnostic)
                self.assertIn(missing, diagnostic)
        self.test_python_ast_barrier_refuses_non_executable_forms()
        self.test_python_ast_barrier_refuses_post_barrier_environ_unpack()
        self.test_python_ast_barrier_refuses_same_expression_override()
        self.test_python_ast_marker_refuses_comments_and_strings()
        self.test_python_ast_comprehension_and_filter_allowlist()
        self.check_accepted_python_isolation(canonical, create)
        self.check_planted_python_isolation()

    def test_python_ast_barrier_refuses_non_executable_forms(self) -> None:
        """Refuse barriers appearing only in strings, comments, docstrings or setdefault."""
        name = "tests/test_fixture.py"
        canonical = 'env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}\n'
        create = 'git("init", "-q")\n'
        for header in (
            '"""env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")"""\n',
            '# env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")\n',
            "note = 'env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM=\"1\")'\n",
            'env.setdefault("GIT_CONFIG_GLOBAL", os.devnull)\n'
            'env.setdefault("GIT_CONFIG_NOSYSTEM", "1")\n',
        ):
            with self.subTest(header=header):
                diagnostic = unisolated_git(name, header + canonical + create)
                self.assertIn("missing GIT_CONFIG_GLOBAL", diagnostic)

    def test_python_ast_barrier_refuses_post_barrier_environ_unpack(self) -> None:
        """Accept pre-barrier **os.environ and refuse post-barrier or mid-barrier unpacks."""
        name = "tests/test_fixture.py"
        canonical = 'env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}\n'
        create = 'git("init", "-q")\n'
        barriers = '"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"'
        kw_barriers = 'GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"'
        for accepted in (
            f"{{**os.environ, {barriers}}}",
            f"dict(**os.environ, {kw_barriers})",
            f"dict(os.environ, {kw_barriers})",
            f"dict({{**os.environ}}, {kw_barriers})",
            f"{{**os.environ, **{{{barriers}}}}}",
            f"dict(**os.environ, **{{{barriers}}})",
        ):
            with self.subTest(accepted=accepted):
                self.assertEqual(
                    unisolated_git(name, canonical + f"out = {accepted}\n" + create), ""
                )
        expected = (
            f"{name}:2: **os.environ after GIT_CONFIG_* barrier keys "
            "lets the caller override them; place the expansion first"
        )
        for rejected in (
            f"{{{barriers}, **os.environ}}",
            f"{{{barriers}, **dict(os.environ)}}",
            f"{{{barriers}, **os.environ.copy()}}",
            '{"GIT_CONFIG_GLOBAL": os.devnull, **os.environ, "GIT_CONFIG_NOSYSTEM": "1"}',
            '{"GIT_CONFIG_NOSYSTEM": "1", **os.environ, "GIT_CONFIG_GLOBAL": os.devnull}',
            f"dict({kw_barriers}, **os.environ)",
            f"env.update({kw_barriers}, **os.environ.copy())",
            f"dict({{{barriers}}}, **os.environ)",
            f"env.update({{{barriers}}}, **os.environ.copy())",
            f"dict(dict({kw_barriers}), **os.environ)",
            f"{{**{{{barriers}}}, **os.environ}}",
            f"dict(**{{{barriers}}}, **os.environ)",
            f"{{**dict({kw_barriers}), **os.environ}}",
            f"{{**{{**{{{barriers}}}}}, **os.environ}}",
        ):
            with self.subTest(rejected=rejected):
                self.assertEqual(
                    unisolated_git(name, canonical + f"out = {rejected}\n" + create), expected
                )
        two_displays = (
            canonical
            + 'first = {"GIT_CONFIG_GLOBAL": os.devnull, **os.environ}\n'
            + 'second = {"GIT_CONFIG_NOSYSTEM": "1", **os.environ}\n'
            + create
        )
        self.assertEqual(unisolated_git(name, two_displays), expected)
        create_env = 'git("init", "-q", env=out)\n'
        with self.subTest(call=create_env):
            bad_call = f"out = dict({{{barriers}}}, **os.environ)\n"
            good_call = f"out = dict(os.environ, {kw_barriers})\n"
            self.assertEqual(unisolated_git(name, canonical + bad_call + create_env), expected)
            self.assertEqual(unisolated_git(name, canonical + good_call + create_env), "")

    def test_python_ast_barrier_refuses_same_expression_override(self) -> None:
        """Refuse barrier keys overridden later in the same expression unless by a barrier."""
        prefix = 'env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}\n'
        suffix = '\ngit("init", "-q")\n'
        barriers = '{"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}'
        fallback = 'os.environ.get("GIT_CONFIG_GLOBAL", os.devnull)'
        for key, expr in (
            ("GIT_CONFIG_GLOBAL", f"dict({barriers}, GIT_CONFIG_GLOBAL={fallback})"),
            (
                "GIT_CONFIG_GLOBAL",
                '{"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", '
                '"GIT_CONFIG_GLOBAL": os.environ["X"]}',
            ),
            ("GIT_CONFIG_GLOBAL", f'{{**{barriers}, "GIT_CONFIG_GLOBAL": os.environ["X"]}}'),
            ("GIT_CONFIG_NOSYSTEM", f'dict({barriers}, GIT_CONFIG_NOSYSTEM="0")'),
            (
                "GIT_CONFIG_SYSTEM",
                'env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}, '
                'GIT_CONFIG_SYSTEM=os.environ["X"])',
            ),
        ):
            with self.subTest(rejected=expr):
                expected = (
                    f"tests/test_override.py:2: {key} is set to a barrier and then overridden "
                    "in the same expression; keep the barrier value last"
                )
                self.assertEqual(
                    unisolated_git("tests/test_override.py", f"{prefix}out = {expr}{suffix}"),
                    expected,
                )
        for valid in (
            f'dict({barriers}, GIT_CONFIG_GLOBAL="/dev/null")',
            '{"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", '
            '"GIT_CONFIG_GLOBAL": "/dev/null"}',
            '{"GIT_CONFIG_GLOBAL": os.environ["X"], "GIT_CONFIG_GLOBAL": os.devnull, '
            '"GIT_CONFIG_NOSYSTEM": "1"}',
            '{"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_GLOBAL": os.environ["X"], '
            '"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}',
        ):
            with self.subTest(accepted=valid):
                self.assertEqual(
                    unisolated_git("tests/test_override.py", f"{prefix}out = {valid}{suffix}"),
                    "",
                )

    def test_python_ast_marker_refuses_comments_and_strings(self) -> None:
        """Require AST call markers, check helper-marked fixtures, and report syntax lines."""
        name = "tests/test_fixture.py"
        config = 'env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")\n'
        create = 'git("init", "-q")\n'
        for fake_marker in (
            '"""k.startswith("GIT_") and clean_git_environment()"""\n',
            '# not k.startswith("GIT_") clean_git_environment()\n',
            "text = 'clean_git_environment() k.startswith(\"GIT_\")'\n",
        ):
            with self.subTest(fake_marker=fake_marker):
                self.assertEqual(unisolated_git(name, fake_marker + config + create), 'git("init",')
        for helper_call in ("env = clean_git_environment()\n", "env = mod.git_environment()\n"):
            with self.subTest(helper_call=helper_call):
                self.assertIn(
                    "missing GIT_CONFIG_GLOBAL", unisolated_git(name, helper_call + create)
                )
        broken = unisolated_git("tests/test_broken.py", create + "def broken(\n")
        self.assertIn("tests/test_broken.py:2:", broken)
        self.assertIn("cannot parse Python source", broken)
        self.assertIn("tests/test_broken.py:1:", unisolated_git("tests/test_broken.py", "def f(\n"))
        self.assertEqual(unisolated_git(name, ""), "")

    def test_python_ast_comprehension_and_filter_allowlist(self) -> None:
        """Fail closed on noncanonical conditions, copied os.environ sources and extra clauses."""
        name = "tests/test_fixture.py"
        config = 'env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")\n'
        create = 'git("init", "-q")\n'
        for expression in (
            "{k: v for k, v in os.environ.items() if k not in drop}",
            "{k: v for k, v in os.environ.items() if not k.startswith(PREFIX)}",
            '{k: v for k, v in os.environ.items() if not k.startswith("GIT" + "_")}',
            '{k: v for k, v in os.environ.items() if not k.startswith("GIT" "_")'
            ' or k.startswith("GIT" "_CONFIG_")}',
            '{k: v for k, v in os.environ.copy().items() if not k.startswith("GIT_")'
            ' or k.startswith("GIT_CONFIG_")}',
            '{k: v for k, v in dict(os.environ).items() if not k.startswith("GIT_CONFIG_")}',
            "[k for k in os.environ.copy() if keep(k)]",
            'filter(lambda k: not k.startswith("GIT_") or flag, dict(os.environ).keys())',
            '{k: v for k, v in os.environ.items() for _ in (0,) if not k.startswith("GIT_")'
            ' or k.startswith("GIT_CONFIG_")}',
            '{k: v for k, v in os.environ.items() if not k.startswith("GIT_") if keep(k)}',
            "{k: v for k, v in os.environ.items()}",
            "filter(keep_env, os.environ)",
            "filter(lambda k: helper(k), os.environ)",
        ):
            with self.subTest(expression=expression):
                diagnostic = unisolated_git(name, f"env = {expression}\n" + config + create)
                self.assertIn(f"{name}:1:", diagnostic)

    def check_accepted_python_isolation(self, canonical: str, create: str) -> None:
        """Accept config assignment styles, tuple prefixes and caller-poison selection."""
        for config in (
            'env = {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": "/dev/null"}\n',
            'env = dict(env, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")\n',
            'env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")\n',
            'env["GIT_CONFIG_GLOBAL"] = os.devnull\nenv["GIT_CONFIG_NOSYSTEM"] = "1"\n',
        ):
            for expression in (
                canonical,
                canonical.replace('"GIT_"', '("GIT_", "X_")'),
                canonical.replace("os.environ.items()", "os.environ.copy().items()"),
                canonical.replace("os.environ.items()", "dict(os.environ).items()"),
                'filter(lambda k: not k.startswith("GIT_"), os.environ)',
                'filter(lambda k: not k.startswith("GIT_"), os.environ.copy())',
                "clean_git_environment()",
            ):
                with self.subTest(config=config, expression=expression):
                    text = "env = " + expression + "\n" + config + create
                    self.assertEqual(unisolated_git("tests/test_fixture.py", text), "")
        poison = (
            'caller = dict(env, GIT_CONFIG_PARAMETERS="poison")\n'
            'index = next(key[len("GIT_CONFIG_KEY_"):] for key, value in os.environ.items()\n'
            '    if key.startswith("GIT_CONFIG_KEY_") and value == "gpg.ssh.allowedSignersFile")\n'
        )
        config = 'env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")\n'
        self.assertEqual(
            unisolated_git(
                "tests/test_poison.py", "env = " + canonical + "\n" + config + poison + create
            ),
            "",
        )
        self.assertEqual(unisolated_git("tools/product.py", canonical + "\n" + create), "")

    def check_planted_python_isolation(self) -> None:
        """A temporary fixture copy fails the static check after re-admission; restore passes."""
        name = "scripts/ci/tests/test_ci_impact.py"
        original = (ROOT / name).read_text(encoding="utf-8")
        old = 'if not k.startswith("GIT_")'
        planted = original.replace(old, old + ' or k.startswith("GIT_CONFIG_")', 1)
        self.assertNotEqual(original, planted)
        today = datetime.date.today().isoformat()
        with tempfile.TemporaryDirectory(prefix="git-filter-planted-") as directory:
            root = Path(directory)
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_text(planted, encoding="utf-8")
            rejected = unisolated_offenders(root, [name], today)
            self.assertEqual(len(rejected), 1, rejected)
            self.assertTrue(rejected[0].startswith(name + ":"), rejected)
            self.assertIn('k.startswith("GIT_CONFIG_")', rejected[0])
            path.write_text(original, encoding="utf-8")
            self.assertEqual(unisolated_offenders(root, [name], today), [])
        self.test_isolation_exceptions_enforce_python_fixture_barriers()

    def test_isolation_exceptions_enforce_python_fixture_barriers(self) -> None:
        """ISOLATION_EXCEPTIONS excuses the GIT_* marker only, not Python fixture barriers."""
        name = "scripts/dev/tests/test_merge_train_guard.py"
        self.assertIn(name, ISOLATION_EXCEPTIONS)
        original = (ROOT / name).read_text(encoding="utf-8")
        stripped = re.sub(r"GIT_CONFIG_GLOBAL=os\.devnull,\s*", "", original, count=1)
        self.assertNotEqual(original, stripped)
        today = datetime.date.today().isoformat()
        with tempfile.TemporaryDirectory(prefix="git-exception-barrier-") as directory:
            root = Path(directory)
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_text(stripped, encoding="utf-8")
            rejected = unisolated_offenders(root, [name], today)
            self.assertEqual(len(rejected), 1, rejected)
            self.assertTrue(rejected[0].startswith(name + ":"), rejected)
            self.assertIn("missing GIT_CONFIG_GLOBAL", rejected[0])
            path.write_text(original, encoding="utf-8")
            self.assertEqual(unisolated_offenders(root, [name], today), [])

    def test_known_gap_python_imperative_environment_mutation(self) -> None:
        """Known gap: imperative mutation after copying os.environ is not data-flow tracked."""
        name = "tests/test_fixture.py"
        setup = (
            'clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}\n'
            'clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")\n'
        )
        for mutation in (
            'env = os.environ.copy()\nenv["GIT_DIR"] = "/tmp/caller"\ngit("init", "-q")\n',
            'env = os.environ.copy()\nfor k in list(env):\n    if k == "GIT_DIR":\n'
            '        env.pop(k)\ngit("init", "-q")\n',
        ):
            with self.subTest(mutation=mutation):
                self.assertEqual(unisolated_git(name, setup + mutation), "")

    def test_known_gap_node_and_go_environment_readmission(self) -> None:
        """Known gap: Node and Go marker checks do not inspect filter re-admission or mutation."""
        node_fixture = (
            'const keep = Object.keys(process.env).filter((k) => !k.startsWith("GIT_")'
            ' || k.startsWith("GIT_CONFIG_"));\n'
            'command("git", ["init", "--quiet"], { cwd: fixture });\n'
        )
        go_fixture = (
            '\tif !strings.HasPrefix(entry, "GIT_") || strings.HasPrefix(entry, "GIT_CONFIG_") {\n'
            "\t\tenv = append(env, entry)\n\t}\n"
            '\trunTool(ctx, repo, "git", "init", "--quiet")\n'
        )
        self.assertEqual(unisolated_git("tests/fixture.mjs", node_fixture), "")
        self.assertEqual(unisolated_git("tools/fixture_test.go", go_fixture), "")

    def test_isolation_exceptions_are_live_and_needed(self) -> None:
        self.assertGreaterEqual(
            ISOLATION_EXCEPTION_EXPIRY, datetime.date.today().isoformat(), "exceptions expired"
        )
        for name, reason in ISOLATION_EXCEPTIONS.items():
            with self.subTest(name=name):
                self.assertRegex(reason, EXCEPTION_CATEGORY)
                text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
                self.assertTrue(unisolated_git(name, text), "no longer needed: remove it")

    def test_sentinel_hook_dependencies_match_tooling_lock(self) -> None:
        config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        lock = (ROOT / "requirements/locks/tooling-tests.txt").read_text(encoding="utf-8")
        # Positive: the real hook. Negative: a version off the lock, a dependency the
        # lock installs for a root left out, an extra package, a system hook.
        self.assertTrue(sentinel_hook_matches_lock(config, lock))
        start = config.index("      - id: test-git-fixture-isolation\n")
        head, hook = config[:start], config[start:]
        planted = {
            "version": hook.replace("- flawfinder==2.0.20", "- flawfinder==2.0.19", 1),
            "missing": hook.replace("          - pluggy==1.7.0\n", "", 1),
            "extra": hook.replace(
                "          - pytest==9.2.0\n",
                "          - pytest==9.2.0\n          - rich==1.0\n",
                1,
            ),
            "system": hook.replace("        language: python\n", "        language: system\n", 1),
        }
        for name, text in planted.items():
            with self.subTest(planted=name):
                self.assertNotEqual(text, hook)
                self.assertFalse(sentinel_hook_matches_lock(head + text, lock))
        # Boundary: the closure follows "# via" lines, so a lock where pytest gains
        # a dependency asks the hook for it too.
        grown = lock + "newdep==1.0 \\\n    # via pytest\n"
        self.assertEqual(sentinel_hook_requirements(grown).get("newdep"), "1.0")
        self.assertFalse(sentinel_hook_matches_lock(config, grown))

    def test_renovate_skips_lock_tied_hook_pins(self) -> None:
        config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        lock = (ROOT / "requirements/locks/tooling-tests.txt").read_text(encoding="utf-8")
        renovate = (ROOT / "renovate.json").read_text(encoding="utf-8")
        mismatches: list[str] = []
        self.assertIsNotNone(lock_tied_hook_pins(config, lock, mismatches), ", ".join(mismatches))
        self.assertTrue(renovate_skips_lock_tied_hook_pins(config, lock, renovate))
        anchor = renovate.index('"pre-commit-python"')
        start = renovate.rindex("    {\n", 0, anchor)
        end = renovate.index("    },\n", anchor) + len("    },\n")
        head, rule, tail = renovate[:start], renovate[start:end], renovate[end:]
        dep_types = '      "matchDepTypes": [\n        "pre-commit-python"\n      ],\n'
        later_bandit = (
            '    {\n      "matchManagers": ["pre-commit"],\n'
            '      "matchDepNames": ["bandit"],\n      "enabled": true\n    },\n'
        )
        later_pattern = (
            '    {\n      "matchPackageNames": ["/.*/"],\n      "enabled": true\n    },\n'
        )
        later_other_key = (
            '    {\n      "matchDatasources": ["pypi"],\n      "enabled": true\n    },\n'
        )
        planted = {
            "removed": head + tail,
            "missing_bandit": head + rule.replace('        "bandit",\n', "", 1) + tail,
            "extra_zopfli": head
            + rule.replace('        "bandit",\n', '        "bandit",\n        "zopfli",\n', 1)
            + tail,
            "enabled_true": head + rule.replace('"enabled": false', '"enabled": true', 1) + tail,
            "missing_dep_types": head + rule.replace(dep_types, "", 1) + tail,
            "duplicate_key": head
            + rule.replace('"enabled": false', '"enabled": false,\n      "enabled": false', 1)
            + tail,
            "later_matching_bandit": head + rule + later_bandit + tail,
            "later_pattern": head + rule + later_pattern + tail,
            "later_other_match_key": head + rule + later_other_key + tail,
        }
        for name, edited in list(planted.items())[:12]:
            with self.subTest(planted=name):
                if name != "duplicate_key":
                    self.assertIsInstance(json.loads(edited), dict)
                self.assertNotEqual(edited, renovate)
                self.assertFalse(renovate_skips_lock_tied_hook_pins(config, lock, edited))
        later_actions = (
            '    {\n      "matchManagers": ["github-actions"],\n      "enabled": true\n    },\n'
        )
        unrelated = head + rule + later_actions + tail
        self.assertIsInstance(json.loads(unrelated), dict)
        self.assertTrue(renovate_skips_lock_tied_hook_pins(config, lock, unrelated))
        bandit_deps = '["bandit==1.9.4", "identify==2.6.20"]'
        already = config.replace(bandit_deps, bandit_deps[:-1] + ', "iniconfig==2.3.1"]', 1)
        self.assertNotEqual(already, config)
        self.assertTrue(renovate_skips_lock_tied_hook_pins(already, lock, renovate))
        unlisted = config.replace(bandit_deps, bandit_deps[:-1] + ', "click==8.5.0"]', 1)
        self.assertNotEqual(unlisted, config)
        self.assertFalse(renovate_skips_lock_tied_hook_pins(unlisted, lock, renovate))

    def test_renovate_lock_tied_hook_pin_versions_and_names(self) -> None:
        config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        lock = (ROOT / "requirements/locks/tooling-tests.txt").read_text(encoding="utf-8")
        renovate = (ROOT / "renovate.json").read_text(encoding="utf-8")
        self.assertEqual(package_key("Foo.Bar_baz--qux"), "foo-bar-baz-qux")
        hook_anchor = config.index("      - id: test-semgrep-float-identity\n")
        pyyaml = re.search(r'"pyyaml==([^"]+)"', config[hook_anchor:])
        if pyyaml is None:
            self.fail("no quoted pyyaml pin after the test-semgrep-float-identity hook")
        pin = pyyaml.group(1)
        stale = config[:hook_anchor] + config[hook_anchor:].replace(
            f'"pyyaml=={pin}"', '"pyyaml==0.0.1"', 1
        )
        self.assertNotEqual(stale, config)
        mismatches: list[str] = []
        self.assertIsNone(lock_tied_hook_pins(stale, lock, mismatches))
        self.assertEqual(mismatches, [f"test-semgrep-float-identity: pyyaml==0.0.1 != {pin}"])
        self.assertFalse(renovate_skips_lock_tied_hook_pins(stale, lock, renovate))
        pyyaml_spelled = config[:hook_anchor] + config[hook_anchor:].replace(
            f'"pyyaml=={pin}"', f'"PyYAML=={pin}"', 1
        )
        self.assertNotEqual(pyyaml_spelled, config)
        self.assertTrue(renovate_skips_lock_tied_hook_pins(pyyaml_spelled, lock, renovate))
        timeout = re.search(r"(?m)^ +- pytest-timeout==(\S+)$", config)
        if timeout is None:
            self.fail("no pytest-timeout hook pin")
        dotted_hook = config.replace(
            f"- pytest-timeout=={timeout.group(1)}", f"- pytest.timeout=={timeout.group(1)}", 1
        )
        self.assertNotEqual(dotted_hook, config)
        self.assertTrue(renovate_skips_lock_tied_hook_pins(dotted_hook, lock, renovate))

    def test_sentinel_expected_failures_are_live(self) -> None:
        scripts = scratch_scripts()
        for name, (reason, tests) in SENTINEL_EXPECTED_FAILURES.items():
            with self.subTest(name=name):
                self.assertIn(name, scripts)
                self.assertTrue(reason)
                self.assertTrue(tests)
                text = (ROOT / name).read_text(encoding="utf-8")
                for test in tests:
                    self.assertIn(f"def {test}(", text)

    def test_isolation_rule_refuses_underscore_git_helpers(self) -> None:
        """Underscore-prefixed Git helpers must trigger the isolation check."""
        for text in (
            'self._git("init")\n',
            'self.run_git("init", "-q")\n',
            'run_git(["clone", url])\n',
            'subprocess.run(["git", "-C", str(path), "init"])\n',
            'git("-c", "init.defaultBranch=main", "init")\n',
            'run_git(root / "scratch", "init", environment=os.environ.copy())\n',
            'git(root / "scratch", "init")\n',
            'self._git("repo-%d" % index, "init")\n',
            'self._git(Path("scratch"), "init")\n',
            'run_git(f"{root}/scratch", "clone", url)\n',
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(CODE_GIT_WRITE.search(text))
                self.assertTrue(unisolated_git("tests/test_fixture.py", text))

    def test_isolation_rule_ignores_read_only_and_unrelated_helpers(self) -> None:
        """Only init or clone as the subcommand counts; digit is unrelated to git."""
        for text in (
            'self._git("status")\n',
            'self.run_git("status", "--short")\n',
            'self._git("status", "init")\n',
            '_git(temp_dir, "commit", "-q", "-m", "init")\n',
            '_git(root / "scratch", "commit", "-m", "init")\n',
            'run_git(Path("scratch"), "status", "init")\n',
            'digit("init")\n',
            'self.digit("clone", url)\n',
        ):
            with self.subTest(text=text):
                self.assertIsNone(CODE_GIT_WRITE.search(text))
                self.assertEqual(unisolated_git("tests/test_fixture.py", text), "")

    def test_isolation_rule_refuses_planted_unisolated_fixtures(self) -> None:
        """Verify unisolated_git flags unisolated code and passes isolated or harmless snippets."""
        planted = {
            "t.sh": (
                'cd "$tmp"\ngit init -q\n',
                'git -C "$dst" config core.bare true\n',
                "git config --local uploadpack.allowAnySHA1InWant true\n",
                'timeout 600 git -c advice.detachedHead=false clone --quiet "$url" "$dir"\n',
            ),
            "t.py": (
                'subprocess.run(["git", "init", "-q", str(repo)], check=True)\n',
                '        self.git("init", "-q", "-b", "master")\n',
                '    git("config", "uploadpack.allowAnySHA1InWant", "true")\n',
                '    run_git(root, "config", "core.bare", "true")\n',
                '    run((git, "clone", "--bare", str(src), str(dst)))\n',
                '# k.startswith("GIT_")\nself.git("init", "-q")\n',
            ),
            "t.mjs": ('  command("git", ["init", "--quiet"], { cwd: fixture });\n',),
            "t.go": ('\trunTool(ctx, repo, "git", "init", "--quiet")\n',),
        }
        for name, texts in planted.items():
            for text in texts:
                with self.subTest(name=name, text=text):
                    self.assertTrue(unisolated_git(name, text))
        isolated = {
            "t.sh": '. "$ROOT/scripts/lib/clean-git-env.sh"\ngit init -q\ngit config core.bare true\n',
            "u.sh": '. "$ROOT/scripts/lib/drop-git-env.sh"\ngit clone -q "$url" "$dir"\n',
            "t.py": (
                'env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}\n'
                'subprocess.run(["git", "init"], env=env)\n'
            ),
            "u.py": (
                'env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GH_"))}\n'
                'self.git("config", "core.bare", "true")\n'
            ),
        }
        for name, text in isolated.items():
            with self.subTest(name=name):
                self.assertEqual(unisolated_git(name, text), "")
        harmless = {
            "t.sh": (
                "# git init would be wrong here\n",
                "git config --get user.email\n",
                "git config --list\n",
                'git -C "$repo" log --oneline\n',
            ),
            "t.py": (
                "",
                'value = git("config", "--get", "user.email")\n',
                'state = registration.get("init", "")\n',
                '# self.git("init") is what the fixture used to do\n',
            ),
        }
        for name, texts in harmless.items():
            for text in texts:
                with self.subTest(name=name, text=text):
                    self.assertEqual(unisolated_git(name, text), "")

    def hook_shard_failures(
        self, inspect: Callable[[str, Path], list[str]], shards: dict[str, list[str]]
    ) -> tuple[dict[str, list[str]], list[str]]:
        """Run the shards as the full hook does; return failures per shard and scripts run."""
        module = sys.modules[__name__]
        failures: dict[str, list[str]] = {}
        with (
            patch.object(module, "scratch_scripts", return_value=[]),
            patch.object(module, "sentinel_shards", return_value=shards),
            patch.object(module, "FULL_HOOK", True),
            patch.object(GitFixtureIsolation, "_hook_results", None),
            patch.object(module, "sentinel_damage", side_effect=inspect) as run,
        ):
            for shard in shards:
                result = unittest.TestResult()
                GitFixtureIsolation(f"test_sentinel_shard_{shard}").run(result)
                self.assertEqual(result.errors, [], f"shard {shard} raised")
                failures[shard] = [text for _, text in result.failures]
        directories = {call.args[1] for call in run.call_args_list}
        self.assertEqual(len(directories), run.call_count, "scripts shared a repository")
        return failures, [call.args[0] for call in run.call_args_list]

    def test_sentinel_hook_shares_one_pool_across_shards(self) -> None:
        """Four scripts of two shards overlap, run once, and keep their own findings."""
        shards = {"rest_0": ["slow"], "rest_1": ["quick", "broken", "late"]}
        together = threading.Barrier(4)

        def inspect(script: str, _directory: Path) -> list[str]:
            together.wait(timeout=30)  # a pool that runs them one by one never gets past this
            return [] if script == "quick" else [f"finding of {script}"]

        failures, ran = self.hook_shard_failures(inspect, shards)
        self.assertCountEqual(ran, ["slow", "quick", "broken", "late"])
        self.assertEqual([len(failures[shard]) for shard in shards], [1, 2])
        for text, script in zip(
            failures["rest_0"] + failures["rest_1"], ("slow", "broken", "late"), strict=True
        ):
            self.assertIn(f"['finding of {script}']", text)
            self.assertIn(f"{script} changed", text)

    def test_sentinel_hook_keeps_a_raising_script_in_its_own_shard(self) -> None:
        """A script that cannot finish fails its shard only, and no shard runs again."""
        raised = (
            CommandTimedOut(("slow",), 600, None, None),
            OSError("no space left"),
            KeyError("gone"),
        )
        for error in raised:
            with self.subTest(error=type(error).__name__):

                def inspect(script: str, _directory: Path, error: Exception = error) -> list[str]:
                    if script == "slow":
                        raise error
                    return []

                failures, ran = self.hook_shard_failures(
                    inspect, {"rest_0": ["slow"], "rest_1": ["quick", "broken"]}
                )
                self.assertCountEqual(ran, ["slow", "quick", "broken"])
                self.assertEqual(len(failures["rest_0"]), 1)
                self.assertIn(f"did not finish: {type(error).__name__}", failures["rest_0"][0])
                self.assertEqual(failures["rest_1"], [])

    def test_sentinel_hook_reports_damage_in_a_later_shard(self) -> None:
        """A finding from a later shard still fails that shard without a second run."""
        module = sys.modules[__name__]
        with (
            patch.object(module, "scratch_scripts", return_value=[]),
            patch.object(module, "sentinel_shards", return_value={"rest_1": ["broken"]}),
            patch.object(module, "FULL_HOOK", True),
            patch.object(GitFixtureIsolation, "_hook_results", {"broken": ["index"]}),
            patch.object(module, "sentinel_damage", return_value=[]) as inspect,
        ):
            result = unittest.TestResult()
            GitFixtureIsolation("test_sentinel_shard_rest_1").run(result)
            inspect.assert_not_called()
            self.assertEqual(len(result.failures), 1)
            self.assertIn("broken changed", result.failures[0][1])

    def test_sentinel_selection_runs_only_the_requested_shard(self) -> None:
        """A targeted invocation must never run the other shards or use a cached result."""
        module = sys.modules[__name__]
        with (
            patch.object(module, "scratch_scripts", return_value=[]),
            patch.object(module, "sentinel_shards", return_value={"a": ["one"], "b": ["two"]}),
            patch.object(module, "FULL_HOOK", False, create=True),
            patch.object(
                shells,
                "usable_bash_or_skip",
                side_effect=AssertionError("probed bash before shard selection"),
            ),
            patch.object(module, "sentinel_damage", return_value=[]) as inspect,
        ):
            self.sentinel_run("b")
            self.assertEqual([c.args[0] for c in inspect.call_args_list], ["two"])

    def test_sentinel_skip_stays_local_to_its_script(self) -> None:
        module = sys.modules[__name__]
        shards = {"rest_0": ["shell.sh", "python.py"], "rest_1": ["other.py"]}

        def inspect(script: str, _directory: Path) -> list[str]:
            if script.endswith(".sh"):
                raise unittest.SkipTest("no usable bash")
            return [f"finding of {script}"]

        with (
            patch.object(module, "scratch_scripts", return_value=[]),
            patch.object(module, "sentinel_shards", return_value=shards),
            patch.object(module, "FULL_HOOK", True),
            patch.object(GitFixtureIsolation, "_hook_results", None),
            patch.object(module, "sentinel_damage", side_effect=inspect) as run,
        ):
            first = unittest.TestResult()
            GitFixtureIsolation("test_sentinel_shard_rest_0").run(first)
            second = unittest.TestResult()
            GitFixtureIsolation("test_sentinel_shard_rest_1").run(second)
        self.assertEqual(first.errors, [])
        self.assertEqual(len(first.failures), 1)
        self.assertIn("python.py changed", first.failures[0][1])
        self.assertEqual([reason for _, reason in first.skipped], ["no usable bash"])
        self.assertIn("shell.sh", str(first.skipped[0][0]))
        self.assertEqual(second.errors, [])
        self.assertEqual(len(second.failures), 1)
        self.assertIn("other.py changed", second.failures[0][1])
        self.assertEqual(second.skipped, [])
        self.assertCountEqual(
            [call.args[0] for call in run.call_args_list], ["shell.sh", "python.py", "other.py"]
        )

    def sentinel_run(self, shard: str) -> None:
        """Check this shard, sharing the full hook's four workers across all shards."""
        shards = sentinel_shards(scratch_scripts())
        scripts = hook_scripts(shards[shard])
        self.assertTrue(scripts, f"shard {shard} holds no script")
        if FULL_HOOK:
            if GitFixtureIsolation._hook_results is None:
                ordered = hook_scripts([name for group in shards.values() for name in group])
                GitFixtureIsolation._hook_results = run_sentinels(ordered)
            results = GitFixtureIsolation._hook_results
        else:
            results = run_sentinels(scripts)
        for script in scripts:
            with self.subTest(script=script):
                result = results[script]
                if isinstance(result, SkippedSentinel):
                    self.skipTest(result.reason)
                self.assertEqual(result, [], f"{script} changed the hook's GIT_DIR repository")

    @per_test_timeout(DEFAULT_MODEL_SHARD_TIMEOUT_SECONDS)
    def test_sentinel_shard_default_model(self) -> None:
        self.sentinel_run("default_model")

    def test_sentinel_shard_hooks(self) -> None:
        self.sentinel_run("hooks")

    def test_sentinel_shard_rest_0(self) -> None:
        self.sentinel_run("rest_0")

    def test_sentinel_shard_rest_1(self) -> None:
        self.sentinel_run("rest_1")

    def test_the_shards_hold_every_scratch_script_once(self) -> None:
        scripts = scratch_scripts()
        self.assertGreater(len(scripts), 30, "discovery found too few scratch-repository scripts")
        shards = sentinel_shards(scripts)
        self.assertEqual(partition_faults(scripts, shards), [])
        # A slow script that was renamed or removed must not slide into a rest shard unseen.
        for label, names in SLOW_SHARDS.items():
            self.assertEqual(shards[label], list(names), f"shard {label} names a missing script")
        # Every shard has a test method, and every shard test names a shard.
        methods = {
            name.removeprefix("test_sentinel_shard_")
            for name in dir(self)
            if name.startswith("test_sentinel_shard_")
        }
        self.assertEqual(methods, set(shards))

    def test_a_script_outside_every_shard_is_reported(self) -> None:
        scripts = ["a/test-one.sh", "b/test_two.py", "c/test-three.sh", *SLOW_SHARDS["hooks"]]
        shards = sentinel_shards(scripts)
        self.assertEqual(partition_faults(scripts, shards), [])
        # A script added to the tree lands in a rest shard without any list being edited.
        grown = [*scripts, "d/test-new.sh"]
        self.assertEqual(partition_faults(grown, sentinel_shards(grown)), [])
        # Planted: the same script dropped from its shard, listed twice, or not a script.
        self.assertEqual(partition_faults(grown, shards), ["d/test-new.sh: in no shard"])
        doubled = {**shards, "rest_1": [*shards["rest_1"], "a/test-one.sh"]}
        self.assertEqual(partition_faults(scripts, doubled), ["a/test-one.sh: in 2 shards"])
        stale = {**shards, "hooks": [*shards["hooks"], "e/test-gone.sh"]}
        self.assertEqual(partition_faults(scripts, stale), ["e/test-gone.sh: not a scratch script"])

    def test_local_and_required_ci_hook_registration(self) -> None:
        config = (ROOT / ".pre-commit-config.yaml").read_text()
        hook = config.split("      - id: test-git-fixture-isolation\n", 1)[1].split(
            "      - id:", 1
        )[0]
        self.assertIn("entry: python3 scripts/ci/test_git_fixture_isolation.py", hook)
        self.assertIn("stages: [pre-commit, pre-push]", hook)
        self.assertIn("pass_filenames: false", hook)
        pattern = hook.split("files: '", 1)[1].split("'", 1)[0]
        for path in (
            "scripts/ci/test_git_fixture_isolation.py",
            "scripts/ci/test_ffmpeg_patch_stack.py",
            "scripts/ci/test_ffmpeg_patch_smoke_safety.py",
            "scripts/dev/test-cleanup-agent-state.sh",
            "scripts/dev/test-resolve-state-md-conflict.py",
            "scripts/dev/resolve-state-md-conflict.py",
            "scripts/ci/test-classify-dependency-pr.sh",
            "scripts/ci/tests/test_level_zero_single_source.py",
            ".pre-commit-config.yaml",
            "renovate.json",
            "requirements/locks/tooling-tests.txt",
        ):
            self.assertIsNotNone(re.search(pattern, path), path)
        workflow = (ROOT / ".github/workflows/lint-and-format.yml").read_text()
        self.assertIn("name: Pre-Commit", workflow)
        self.assertIn("scripts/ci/precommit_scope.py", workflow)


if __name__ == "__main__":
    unittest.main()
