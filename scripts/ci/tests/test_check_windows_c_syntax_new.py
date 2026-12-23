#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Planted-defect recall and boundary tests for scripts/ci/check_windows_c_syntax_new.py.

Each repository test builds an isolated git repository with a base commit on
`master`, changes C sources under `core/` on branch `change`, and runs the
Windows C syntax check against `master`:

- positive: unchanged diagnostics in a `_WIN32`-gated file pass (including line
  shifts and file renames); clean files gated via `host_machine.system() == 'windows'`
  in `meson.build` pass using Meson's `include_directories(...)` and the
  `config.h` stand-in; non-gated files are skipped;
- negative: struct table rows one initializer short (`-Wmissing-field-initializers`,
  PR 3725 head e97df62d4e) or one initializer too many (`-Wexcess-initializers`,
  PR 3725 head 966a575281) name the offending line and exit 1 with `--strict`;
- boundary: a fatal `#include` error in head only prints `not checked: <file>: ...`
  and exits 1 with `--strict`. The same fatal `#include` error in both base and head
  prints the pre-existing `not checked:` note and exits 0; a missing compiler
  exits 2 with the reason; an empty diff exits 0 with a note.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from identify import extensions

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from scripts.ci import check_windows_c_syntax_new as check  # noqa: E402
from scripts.ci.tests.scanner_test_support import (  # noqa: E402
    assert_push_contract,
    isolate_pre_commit_environment,
    pre_commit_hooks,
    scanner_hooks,
)
from scripts.lib.new_scanner_findings import Comparison, ToolError  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

SKIP_LIVE_ZIG_REASON = (
    "ziglang is absent from this test environment; alternate coverage: Tooling Tests installs "
    "it from requirements/locks/tooling-tests.txt and runs this class, the "
    "test-windows-c-syntax-new pre-commit hook runs it with the same pin, and the "
    "parser/boundary classes in this file always run"
)

CORE_MESON = """\
project('fixture-vmaf', ['c'])
libvmaf_inc = include_directories(['include'])
if host_machine.system() == 'linux'
    add_project_arguments('-D_GNU_SOURCE', language: ['c'])
elif host_machine.system() == 'windows'
    vmaf_math_constant_args = ['-D_USE_MATH_DEFINES']
    add_project_arguments(vmaf_math_constant_args, language: ['c'])
endif
if not cc.check_header('stdatomic.h', args : [])
    stdatomic_dep = declare_dependency(include_directories : include_directories('src/compat/gcc'))
endif
if not cc.check_header('pthread.h', args : [])
    pthread_dep = declare_dependency(include_directories : include_directories('src/compat/win32'))
endif
if not cc.check_header('getopt.h', args : [])
    getopt_dep = declare_dependency(
        include_directories : include_directories('tools/compat/win32', 'tools'),
    )
endif
subdir('src')
subdir('test')
"""

CORE_SRC_MESON = """\
src_dir = './'
feature_dir = './feature/'
vmaf_base_inc = include_directories(src_dir, feature_dir + 'common')
if is_mcp_enabled and host_machine.system() != 'windows'
    subdir('mcp')
endif
"""

CORE_TEST_MESON = """\
test_inc = include_directories('.', 'extra_inc')
if host_machine.system() == 'windows'
    test_win_only = executable('test_win_only',
        ['test.c', 'test_win_only.c'],
        include_directories : [libvmaf_inc, test_inc, include_directories('../src/')],
    )
endif
if host_machine.system() == 'windows' and (cc.get_id() == 'gcc' or cc.get_id() == 'clang')
    test_win_compound = executable('test_win_compound', ['test.c', 'test_win_compound.c'])
endif
if host_machine.system() == 'linux' or host_machine.system() == 'darwin'
    test_unix_disjunction = executable('test_unix_disjunction', ['test_unix_disjunction.c'])
endif
if host_machine.system() != 'windows'
    test_posix_only = executable('test_posix_only',
        ['test.c', 'test_posix_only.c'],
        include_directories : [include_directories('posix_inc')],
    )
    subdir('fuzz')
endif
if host_machine.system() == 'linux'
    test_linux_only = executable('test_linux_only', ['test.c', 'test_linux_only.c'])
endif
"""

CONFIG_CONSUMER_H = """\
#ifndef FIXTURE_CONFIG_CONSUMER_H
#define FIXTURE_CONFIG_CONSUMER_H
#include "config.h"
#if !ARCH_X86_64 || !VMAF_BUILT_IN_MODELS || ARCH_AARCH64
#error "stand-in config.h did not define expected x86_64 macros"
#endif
#endif
"""

CUSTOM_TABLE_H = """\
#ifndef FIXTURE_CUSTOM_TABLE_H
#define FIXTURE_CUSTOM_TABLE_H
struct lookup_case {
    const char *path;
    int expected_rc;
    int lookups;
    const char *create;
};
#endif
"""

BASE_WARN_C = """\
#ifdef _WIN32
#include <windows.h>
#include "config_consumer.h"

int win_helper(void)
{
    int unused_base_var = 7;
    return 0;
}
#endif
"""

CLEAN_WIN_ONLY_C = """\
#include <math.h>
#include <stddef.h>
#include "config_consumer.h"
#include "custom_table.h"

static const struct lookup_case cases[] = {
    {"C:\\\\", 0, 1, NULL},
    {"C:\\\\leaf", 0, 2, "C:\\\\leaf"},
};

int check_cases(void)
{
    return cases[0].lookups + (int)(sizeof(cases) / sizeof(cases[0])) + (M_PI > 3.0 ? 0 : 1);
}
"""

SHORT_INIT_WIN_ONLY_C = """\
#include <stddef.h>
#include "config_consumer.h"
#include "custom_table.h"

static const struct lookup_case cases[] = {
    {"C:\\\\", 0, 1},
    {"C:\\\\leaf", 0, 2, "C:\\\\leaf"},
};

int check_cases(void)
{
    return cases[0].lookups + (int)(sizeof(cases) / sizeof(cases[0]));
}
"""

EXCESS_INIT_WIN_ONLY_C = """\
#include <stddef.h>
#include "config_consumer.h"
#include "custom_table.h"

static const struct lookup_case cases[] = {
    {"C:\\\\", 0, 1, NULL},
    {"C:\\\\retry", 0, 3, "C:\\\\retry", "C:\\\\extra"},
};

int check_cases(void)
{
    return cases[0].lookups + (int)(sizeof(cases) / sizeof(cases[0]));
}
"""


def _git_env() -> dict[str, str]:
    """Build an isolated Git environment stripping caller `GIT_*` state."""
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }


def _run_git(root: Path, *args: str) -> None:
    """Run one isolated Git command inside `root` and assert exit 0."""
    git = shutil.which("git")
    assert git is not None
    proc = run_command(
        [
            git,
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"core.hooksPath={root / 'no-hooks'}",
            *args,
        ],
        allowed_executables=(git,),
        cwd=root,
        env=_git_env(),
        capture_output=True,
        text=True,
        timeout_seconds=60,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)


NEGATION_AND_LIST_MESON = """\
if not (host_machine.system() == 'linux')
  executable('not_linux', 'not_linux.c')
endif
if not (host_machine.system() in ['linux', 'darwin'])
  executable('not_in_unix', 'not_in_unix.c')
endif
if not (host_machine.system() != 'windows')
  executable('not_off_windows', 'not_off_windows.c')
endif
if not (host_machine.system() == 'windows')
  executable('not_windows', 'not_windows.c')
endif
win_sources = ['win_list.c']
if host_machine.system() == 'windows'
  executable('win_list', win_sources)
endif
if host_machine.system() != 'windows'
  posix_sources = ['posix_list.c']
endif
executable('posix_list', posix_sources)
"""

OFF_WINDOWS_APPEND_MESON = """\
project('fixture', ['c'])
sources = files('win.c')
if host_machine.system() != 'windows'
  sources += files('posix.c')
endif
if host_machine.system() == 'windows'
  executable('win', sources)
endif
"""


def _write_repo_file(root: Path, relative: str, content: str) -> Path:
    """Write UTF-8 LF text to `root / relative`, creating parent directories."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class _GitRepoTestCase(unittest.TestCase):
    """Base test case managing an isolated disposable Git repository."""

    def init_base_repo(self, files: dict[str, str]) -> None:
        """Create a scratch Git repository with `files` committed on `master`."""
        isolate_pre_commit_environment(self)
        temp = tempfile.TemporaryDirectory(prefix="vmafx-win-c-syntax-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        _run_git(self.root, "init", "-q", "-b", "master")
        for rel, text in files.items():
            _write_repo_file(self.root, rel, text)
        _run_git(self.root, "add", ".")
        _run_git(self.root, "commit", "-q", "-m", "base")
        _run_git(self.root, "switch", "-q", "-c", "change")

    def invoke_main(self, argv: list[str], *, packaged: bool = True) -> tuple[int, str, str]:
        """Run `check.main(argv)` inside `self.root` and return `(rc, stdout, stderr)`.

        `packaged` treats any `zig` on this host as the pinned one, so the output does not
        depend on where it was installed.
        """
        pinned = check.find_zig_or_none() if packaged else None
        out = io.StringIO()
        err = io.StringIO()
        previous = Path.cwd()
        os.chdir(self.root)
        try:
            with (
                mock.patch.object(check, "_packaged_zig_or_none", return_value=pinned),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                status = check.main(argv)
        finally:
            os.chdir(previous)
        return status, out.getvalue(), err.getvalue()

    def run_push_hook(
        self,
        *,
        from_ref: str | None = None,
        to_ref: str | None = None,
        extra: tuple[str, ...] = (),
    ) -> tuple[int, str, str]:
        """Execute the registered pre-push hook entry inside `self.root`."""
        _run_git(self.root, "branch", "-f", "origin/master", "master")
        _, hook = scanner_hooks("windows-c-syntax")
        copied = (
            "scripts/__init__.py",
            "scripts/lib/safe_subprocess.py",
            "scripts/lib/new_scanner_findings.py",
            "scripts/ci/extract_tree_blobs.py",
            "scripts/ci/check_windows_c_syntax_new.py",
        )
        for relative in copied:
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / relative, target)
        env = _git_env()
        if to_ref is not None:
            env["PRE_COMMIT_FROM_REF"] = from_ref or "master"
            env["PRE_COMMIT_TO_REF"] = to_ref
            env["PRE_COMMIT_REMOTE_BRANCH"] = "refs/heads/change"
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", os.defpath)
        argv = [sys.executable, *shlex.split(hook["entry"])[1:], *extra]
        proc = run_command(
            argv,
            allowed_executables=(sys.executable,),
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout_seconds=180,
        )
        return proc.returncode, proc.stdout, proc.stderr


def _tooling_zig_pin() -> str:
    """Read the single exact Zig pin from the Tooling Tests lock input."""
    lock_input = (REPO / "requirements/locks/tooling-tests.in").read_text(encoding="utf-8")
    (pin,) = (line for line in lock_input.splitlines() if line.startswith("ziglang=="))
    return pin


class CheckWindowsCSyntaxContract(unittest.TestCase):
    """Hook registration, file classification, token stripping, and Meson parser checks."""

    def test_push_and_test_hook_contract(self) -> None:
        """Check hook selection, pinned dependencies and visible advisory output."""
        assert_push_contract(self, "windows-c-syntax")
        commit, push = scanner_hooks("windows-c-syntax")
        pin = _tooling_zig_pin()
        for hook in (commit, push):
            self.assertEqual(hook["additional_dependencies"], [pin])
            self.assertIs(hook.get("verbose"), True)
            self.assertNotIn("--strict", shlex.split(hook["entry"]))
        self.assertEqual(commit["types_or"], ["c"])
        hooks = pre_commit_hooks()
        self.assertIn("test-windows-c-syntax-new", hooks)
        test_hook = hooks["test-windows-c-syntax-new"]
        self.assertIn(pin, test_hook["additional_dependencies"])
        self.assertIs(test_hook["pass_filenames"], False)

    def test_hook_type_c_covers_dot_c_and_skips_headers(self) -> None:
        """Confirm `types_or: [c]` selects `.c` files while `.h` files are skipped."""
        self.assertIn("c", extensions.EXTENSIONS["c"])
        meson_tree = check.MesonTree()
        self.assertTrue(
            check.is_windows_compiled_c("core/src/x.c", b"#ifdef _WIN32\n#endif\n", meson_tree)
        )
        self.assertFalse(
            check.is_windows_compiled_c("core/src/x.h", b"#ifdef _WIN32\n#endif\n", meson_tree)
        )
        self.assertFalse(
            check.is_windows_compiled_c("tools/x.c", b"#ifdef _WIN32\n#endif\n", meson_tree)
        )

    def test_win32_token_ignores_comments_and_string_literals(self) -> None:
        """Ignore `_WIN32` inside comments and string literals; detect real preprocessor tokens."""
        self.assertFalse(check.has_win32_token(b"/* _WIN32 only */\nint x = 0;\n"))
        self.assertFalse(check.has_win32_token(b'// _WIN32 comment\nconst char *s = "_WIN32";\n'))
        self.assertFalse(check.has_win32_token(b"int _WIN32_EXTRA = 1;\n"))
        self.assertTrue(check.has_win32_token(b"#ifdef _WIN32\nint x;\n#endif\n"))
        self.assertTrue(check.has_win32_token(b"#if defined(_WIN\\\n32)\nint x;\n#endif\n"))

    def test_meson_block_structure_and_includes(self) -> None:
        """Read Windows-only blocks, off-Windows exclusions, and include directories dynamically."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-parse-") as tmp:
            root = Path(tmp)
            _write_repo_file(root, "core/meson.build", CORE_MESON)
            _write_repo_file(root, "core/src/meson.build", CORE_SRC_MESON)
            _write_repo_file(root, "core/test/meson.build", CORE_TEST_MESON)
            parsed = check.parse_meson_tree(root)
            self.assertTrue(
                check.is_windows_compiled_c("core/test/test_win_only.c", b"int f(void);\n", parsed)
            )
            self.assertTrue(
                check.is_windows_compiled_c(
                    "core/test/test_win_compound.c", b"int f(void);\n", parsed
                )
            )
            self.assertFalse(
                check.is_windows_compiled_c(
                    "core/test/test_unix_disjunction.c", b"#ifdef _WIN32\n#endif\n", parsed
                )
            )
            self.assertFalse(
                check.is_windows_compiled_c(
                    "core/test/test_posix_only.c", b"#ifdef _WIN32\n#endif\n", parsed
                )
            )
            self.assertFalse(
                check.is_windows_compiled_c(
                    "core/test/test_linux_only.c", b"#ifdef _WIN32\n#endif\n", parsed
                )
            )
            self.assertFalse(
                check.is_windows_compiled_c(
                    "core/test/fuzz/fuzz_one.c", b"#ifdef _WIN32\n#endif\n", parsed
                )
            )
            self.assertFalse(
                check.is_windows_compiled_c(
                    "core/src/mcp/server.c", b"#ifdef _WIN32\n#endif\n", parsed
                )
            )
            flags = check.include_flags_for("core/test/test_win_only.c", root, root / "gen", parsed)
            self.assertIn(f"-I{root / 'core/include'}", flags)
            self.assertIn(f"-I{root / 'core/src/feature/common'}", flags)
            self.assertIn(f"-I{root / 'core/test/extra_inc'}", flags)
            self.assertNotIn(f"-I{root / 'core/src/compat/gcc'}", flags)
            self.assertNotIn(f"-I{root / 'core/src/compat/win32'}", flags)
            self.assertNotIn(f"-I{root / 'core/tools/compat/win32'}", flags)
            self.assertNotIn(f"-I{root / 'core/test/posix_inc'}", flags)
            self.assertIn("-D_USE_MATH_DEFINES", parsed.defines)
            self.assertNotIn("-D_GNU_SOURCE", parsed.defines)

    def test_ungated_target_needs_a_win32_token(self) -> None:
        """A target every platform builds is in scope only when its source names `_WIN32`."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-ungated-") as tmp:
            root = Path(tmp)
            _write_repo_file(root, "core/meson.build", "executable('tool', ['tool.c'])\n")
            parsed = check.parse_meson_tree(root)
            self.assertIn("core/tool.c", parsed.any_win_files)
            self.assertNotIn("core/tool.c", parsed.win_only_files)
            self.assertFalse(check.is_windows_compiled_c("core/tool.c", b"int f(void);\n", parsed))
            self.assertTrue(
                check.is_windows_compiled_c(
                    "core/tool.c", b"#ifdef _WIN32\nint f(void);\n#endif\n", parsed
                )
            )

    def test_negated_host_tests_and_list_variable_targets(self) -> None:
        """Read `not ( ... )` host tests and source lists that Windows-gated targets name."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-negation-") as tmp:
            root = Path(tmp)
            _write_repo_file(root, "core/meson.build", NEGATION_AND_LIST_MESON)
            parsed = check.parse_meson_tree(root)
            token = b"#ifdef _WIN32\n#endif\n"
            plain = b"int f(void);\n"
            cases = (
                ("core/not_linux.c", token, True),
                ("core/not_in_unix.c", token, True),
                ("core/not_off_windows.c", plain, True),
                ("core/win_list.c", plain, True),
                ("core/not_windows.c", token, False),
                ("core/posix_list.c", token, False),
            )
            for relative, content, expected in cases:
                with self.subTest(relative=relative):
                    self.assertIs(check.is_windows_compiled_c(relative, content, parsed), expected)

    def test_off_windows_append_skips_only_the_appended_source(self) -> None:
        """A Windows target sees the original list without the POSIX addition."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-append-") as tmp:
            root = Path(tmp)
            _write_repo_file(root, "core/meson.build", OFF_WINDOWS_APPEND_MESON)
            parsed = check.parse_meson_tree(root)
            self.assertEqual(parsed.win_only_files, {"core/win.c"})
            self.assertNotIn("core/posix.c", parsed.any_win_files)

    def test_off_windows_assignment_preserves_windows_sources(self) -> None:
        """Reassigning the list on other hosts leaves its Windows value intact."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-assign-") as tmp:
            root = Path(tmp)
            meson = OFF_WINDOWS_APPEND_MESON.replace("sources +=", "sources =")
            _write_repo_file(root, "core/meson.build", meson)
            parsed = check.parse_meson_tree(root)
            self.assertEqual(parsed.win_only_files, {"core/win.c"})
            self.assertNotIn("core/posix.c", parsed.any_win_files)

    def test_subdir_target_keeps_mixed_append_gating(self) -> None:
        """A child target resolves plain filenames with each parent append's gating."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-mixed-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "sources = ['replaced.c']\n"
                "sources = ['common.c']\n"
                "if host_machine.system() == 'windows'\n"
                "  sources += ['win.c']\n"
                "else\n"
                "  sources += ['posix.c']\n"
                "endif\n"
                "subdir('test')\n",
            )
            _write_repo_file(root, "core/test/meson.build", "executable('tool', sources)\n")
            parsed = check.parse_meson_tree(root)
            self.assertNotIn("core/test/replaced.c", parsed.any_win_files)
            self.assertIn("core/test/common.c", parsed.any_win_files)
            self.assertNotIn("core/test/common.c", parsed.win_only_files)
            self.assertIn("core/test/win.c", parsed.win_only_files)
            self.assertNotIn("core/test/posix.c", parsed.any_win_files)

    def test_foreach_keeps_mixed_item_gating(self) -> None:
        """Loop expansions keep Windows-only stems and skip off-Windows stems."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-foreach-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "names = ['common']\n"
                "if host_machine.system() == 'windows'\n"
                "  names += ['win']\n"
                "else\n"
                "  names += ['posix']\n"
                "endif\n"
                "foreach name : names\n"
                "  executable(name, name + '.c')\n"
                "endforeach\n",
            )
            parsed = check.parse_meson_tree(root)
            self.assertIn("core/common.c", parsed.any_win_files)
            self.assertNotIn("core/common.c", parsed.win_only_files)
            self.assertIn("core/win.c", parsed.win_only_files)
            self.assertNotIn("core/posix.c", parsed.any_win_files)

    def test_foreach_body_follows_visible_items(self) -> None:
        """A literal in the loop body inherits the gating of the iterations that run."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-loop-body-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "names = []\n"
                "if host_machine.system() != 'windows'\n"
                "  names += ['posix']\n"
                "endif\n"
                "foreach name : names\n"
                "  executable('off_' + name, 'off.c')\n"
                "endforeach\n"
                "if host_machine.system() == 'windows'\n"
                "  names += ['win']\n"
                "endif\n"
                "foreach name : names\n"
                "  executable(name, 'visible.c')\n"
                "endforeach\n",
            )
            parsed = check.parse_meson_tree(root)
            self.assertIn("core/off.c", parsed.off_win_files)
            self.assertNotIn("core/off.c", parsed.any_win_files)
            self.assertIn("core/visible.c", parsed.win_only_files)

    def test_grouped_compound_negation_is_not_off_windows(self) -> None:
        """`not (((windows) and x))` runs on Windows when x is false, so it narrows nothing."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-grouped-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "if not (((host_machine.system() == 'windows') and get_option('x')))\n"
                "  executable('grouped', 'grouped.c')\n"
                "endif\n"
                "if not ((host_machine.system() == 'windows'))\n"
                "  executable('grouped_simple', 'grouped_simple.c')\n"
                "endif\n",
            )
            parsed = check.parse_meson_tree(root)
            token = b"#ifdef _WIN32\nint f(void);\n#endif\n"
            self.assertNotIn("core/grouped.c", parsed.off_win_files)
            self.assertTrue(check.is_windows_compiled_c("core/grouped.c", token, parsed))
            self.assertIn("core/grouped_simple.c", parsed.off_win_files)
            self.assertFalse(check.is_windows_compiled_c("core/grouped_simple.c", token, parsed))

    def test_grouping_past_the_limit_gives_no_reading(self) -> None:
        """Groups left after the unwrap limit give no reading, never an off-Windows one."""
        limit = check.MAX_NEGATION_DEPTH
        compound = "(host_machine.system() == 'windows') and get_option('x')"
        simple = "host_machine.system() == 'windows'"
        flipped = "host_machine.system() != 'windows'"

        def wrap(expr: str, pairs: int) -> str:
            return "not (" + "(" * pairs + expr + ")" * pairs + ")"

        for pairs in (limit - 1, limit, limit + 1, limit * 4):
            with self.subTest(expr="compound", pairs=pairs):
                self.assertIsNone(check._resolve_negation(wrap(compound, pairs)))
            with self.subTest(expr="simple", pairs=pairs):
                expected = flipped if pairs <= limit else None
                self.assertEqual(check._resolve_negation(wrap(simple, pairs)), expected)

    def test_nested_host_comparison_is_not_a_host_test(self) -> None:
        """`get_option('x') == (host test)` gives no reading; a bare Linux test still excludes."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-nested-host-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "if get_option('feature_switch') == (host_machine.system() == 'linux')\n"
                "  executable('nested', 'nested.c')\n"
                "endif\n"
                "if get_option('x') in (host_machine.system() in ['linux', 'darwin'])\n"
                "  executable('nested_in', 'nested_in.c')\n"
                "endif\n"
                "if host_machine.system() == 'linux'\n"
                "  executable('linux_only', 'linux_only.c')\n"
                "endif\n",
            )
            parsed = check.parse_meson_tree(root)
            token = b"#ifdef _WIN32\nint f(void);\n#endif\n"
            for relative in ("core/nested.c", "core/nested_in.c"):
                with self.subTest(relative=relative):
                    self.assertNotIn(relative, parsed.off_win_files)
                    self.assertTrue(check.is_windows_compiled_c(relative, token, parsed))
            self.assertIn("core/linux_only.c", parsed.off_win_files)
            self.assertFalse(check.is_windows_compiled_c("core/linux_only.c", token, parsed))

    def test_shared_subdir_is_checked_in_either_branch_order(self) -> None:
        """A Linux visit must not hide a Windows visit to the same subdirectory."""
        for first, second in (("linux", "windows"), ("windows", "linux"), ("linux", None)):
            with self.subTest(first=first, second=second), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                arm = f"elif host_machine.system() == '{second}'" if second else "else"
                _write_repo_file(
                    root,
                    "core/meson.build",
                    f"if host_machine.system() == '{first}'\n"
                    "  subdir('shared')\n"
                    f"{arm}\n"
                    "  subdir('shared')\n"
                    "endif\n",
                )
                _write_repo_file(root, "core/shared/meson.build", "executable('x', 'x.c')\n")
                relative = "core/shared/x.c"
                source = _write_repo_file(root, relative, "#ifdef _WIN32\nint x;\n#endif\n")
                parsed = check.parse_meson_tree(root)
                self.assertTrue(check.is_windows_compiled_c(relative, source.read_bytes(), parsed))

    def test_windows_target_beats_a_linux_only_directory(self) -> None:
        """A Windows target naming a file of a Linux-only subdir keeps that file in scope."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-dir-veto-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "if host_machine.system() == 'linux'\n"
                "  subdir('shared')\n"
                "endif\n"
                "if host_machine.system() == 'windows'\n"
                "  executable('win', 'shared/x.c')\n"
                "endif\n",
            )
            _write_repo_file(root, "core/shared/meson.build", "executable('lin', 'y.c')\n")
            parsed = check.parse_meson_tree(root)
            plain = b"int f(void);\n"
            self.assertTrue(check.is_windows_compiled_c("core/shared/x.c", plain, parsed))
            self.assertFalse(check.is_windows_compiled_c("core/shared/y.c", plain, parsed))

    def test_target_defines_stay_with_their_target(self) -> None:
        """A target's `c_args` define reaches its own sources only; project arguments reach all."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-target-defines-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "add_project_arguments('-DPROJECT_WIDE', language: 'c')\n"
                "if host_machine.system() == 'windows'\n"
                "  executable('a', 'a.c', c_args: ['-DOPTIONAL_PATH'])\n"
                "  executable('b', 'b.c')\n"
                "endif\n",
            )
            parsed = check.parse_meson_tree(root)
            self.assertNotIn("-DOPTIONAL_PATH", parsed.defines)
            self.assertIn("-DOPTIONAL_PATH", parsed.file_defines.get("core/a.c", []))
            self.assertNotIn("-DOPTIONAL_PATH", parsed.file_defines.get("core/b.c", []))
            self.assertIn("-DPROJECT_WIDE", parsed.defines)

    def test_tooling_lock_pins_the_hook_zig(self) -> None:
        """Tooling Tests installs the hook's exact `ziglang`, so CI runs the compiler-backed class."""
        config = (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        hook_pins = set(re.findall(r"ziglang==[0-9][0-9.]*", config))
        pin = _tooling_zig_pin()
        self.assertEqual(hook_pins, {pin})
        lock = (REPO / "requirements/locks/tooling-tests.txt").read_text(encoding="utf-8")
        self.assertIn(f"{pin} \\\n    --hash=sha256:", lock)

    def test_unresolved_target_sources_keep_their_defines_local(self) -> None:
        """A target whose sources are not quoted paths adds its `c_args` to no other source."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-source-set-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "if host_machine.system() == 'windows'\n"
                "  win_sources = subdir_source_set.all_sources()\n"
                "  executable('a', win_sources, c_args: ['-DOPTIONAL_PATH'])\n"
                "  executable('b', 'b.c')\n"
                "endif\n",
            )
            parsed = check.parse_meson_tree(root)
            self.assertNotIn("-DOPTIONAL_PATH", parsed.defines)
            self.assertNotIn("-DOPTIONAL_PATH", parsed.file_defines.get("core/b.c", []))

    def test_unresolved_target_does_not_share_string_defines(self) -> None:
        """A source set with no known paths contributes no string macro to other targets."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-string-set-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "if host_machine.system() == 'windows'\n"
                "  win_sources = ss.all_sources()\n"
                "  executable('a', win_sources, c_args: ['-DOPTIONAL_PATH=\"value\"'])\n"
                "  executable('b', 'b.c')\n"
                "endif\n",
            )
            parsed = check.parse_meson_tree(root)
            self.assertEqual(parsed.defines, [])
            self.assertEqual(parsed.file_defines.get("core/b.c", []), [])

    def test_target_string_define_reaches_only_its_source(self) -> None:
        """Only the source of the declaring target receives the empty string stub."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-string-target-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "executable('a', 'a.c', c_args: ['-DOPTIONAL_PATH=\"value\"'])\n"
                "executable('b', 'b.c')\n",
            )
            parsed = check.parse_meson_tree(root)
            self.assertIn('-DOPTIONAL_PATH=""', parsed.file_defines["core/a.c"])
            self.assertEqual(parsed.defines, [])
            self.assertEqual(parsed.file_defines.get("core/b.c", []), [])

    def test_project_string_define_stays_shared(self) -> None:
        """Project arguments supply the string stub to every source."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-string-project-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "if host_machine.system() == 'windows'\n"
                "  add_project_arguments('-DPROJ=\"x\"', language: 'c')\n"
                "endif\n",
            )
            self.assertIn('-DPROJ=""', check.parse_meson_tree(root).defines)

    def test_c_mode_follows_the_project_list(self) -> None:
        """The C mode is the first `c_std` entry `zig cc` accepts; `none` and no list give c11."""
        cases = {
            "project('x', 'c', default_options: ['c_std=c23,c2x,c17,none'])\n": "c23",
            "project('x', 'c', default_options: [\n  'c_std=none,gnu17',\n])\n": "gnu17",
            "project('x', 'c', default_options: ['c_std=none'])\n": "c11",
            "project('x', 'c')\n": "c11",
        }
        for meson_text, expected in cases.items():
            with self.subTest(meson_text=meson_text):
                with tempfile.TemporaryDirectory(prefix="vmafx-meson-c-std-") as tmp:
                    root = Path(tmp)
                    _write_repo_file(root, "core/meson.build", meson_text)
                    self.assertEqual(check.parse_meson_tree(root).c_std, expected)
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-c-std-") as tmp:
            self.assertEqual(check.parse_meson_tree(Path(tmp)).c_std, "c11")

    def test_non_core_paths_skip_the_tree_and_sources(self) -> None:
        """A delta without `core/**/*.c` reads no tree and no source before reporting zero."""

        class _NoRead:
            root = Path.cwd()
            ref = "HEAD"

            def copy(self, path: Path, directory: Path) -> None:
                raise AssertionError(f"read {path}")

        def _no_tree(*_args: object, **_kwargs: object) -> Path:
            raise AssertionError("tree materialized")

        paths = [Path("docs/notes.md"), Path("tools/generated.c")]
        with mock.patch.object(check, "_materialize_core_tree", _no_tree):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = check.scan_changes("zig", _NoRead(), paths)  # type: ignore[arg-type]
        self.assertEqual(result, 0)
        self.assertIn("0 Windows-gated C files checked", out.getvalue())

    def test_subdir_target_sees_parent_variables(self) -> None:
        """A child target names a parent list: `files()` keeps the parent dir, a plain list does not."""
        with tempfile.TemporaryDirectory(prefix="vmafx-meson-subdir-vars-") as tmp:
            root = Path(tmp)
            _write_repo_file(
                root,
                "core/meson.build",
                "sources = files('x.c')\nnames = ['y.c']\nsubdir('test')\n",
            )
            _write_repo_file(
                root,
                "core/test/meson.build",
                "if host_machine.system() == 'windows'\n"
                "  executable('win', sources)\n"
                "  executable('win_names', names)\n"
                "endif\n",
            )
            parsed = check.parse_meson_tree(root)
            plain = b"int f(void);\n"
            self.assertIn("core/x.c", parsed.win_only_files)
            self.assertIn("core/test/y.c", parsed.win_only_files)
            self.assertNotIn("core/test/x.c", parsed.win_only_files)
            self.assertTrue(check.is_windows_compiled_c("core/x.c", plain, parsed))

    def test_external_header_diagnostic_is_kept(self) -> None:
        """Diagnostics whose primary location is outside `tree_root` map to the include line."""
        with tempfile.TemporaryDirectory(prefix="vmafx-diag-parse-") as tmp:
            base = Path(tmp)
            tree_root = base / "repo"
            ext_dir = base / "sys_inc"
            source = _write_repo_file(
                tree_root,
                "core/test/macro_caller.c",
                "#ifdef _WIN32\n#include <sys_macro.h>\nint f(void) { return 0; }\n#endif\n",
            )
            ext_hdr = _write_repo_file(ext_dir, "sys_macro.h", "#define BAD 1\n")
            stderr_text = (
                f"In file included from {source}:2:\n"
                f"{ext_hdr}:1:9: warning: macro expansion type mismatch [-Wint-conversion]\n"
            )
            findings, fatal_line, fatal_key, saw_error = check._parse_diagnostics(
                stderr_text, source, "core/test/macro_caller.c", tree_root
            )
            self.assertIsNone(fatal_line)
            self.assertIsNone(fatal_key)
            self.assertFalse(saw_error)
            self.assertEqual(
                findings,
                [
                    (
                        2,
                        "warning: sys_macro.h: macro expansion type mismatch [-Wint-conversion]",
                        "#include <sys_macro.h>",
                    )
                ],
            )


class CheckWindowsCSyntaxBoundariesWithoutZig(_GitRepoTestCase):
    """Boundary tests that run in every environment without requiring `ziglang`."""

    def setUp(self) -> None:
        """Create a minimal baseline Git repository on `master`."""
        self.init_base_repo(
            {
                "core/meson.build": CORE_MESON,
                "core/src/meson.build": CORE_SRC_MESON,
                "core/test/meson.build": CORE_TEST_MESON,
                "core/src/plain.c": "int plain(void) { return 0; }\n",
            }
        )

    def test_missing_compiler_exits_two_with_reason(self) -> None:
        """A missing `zig` compiler returns exit 2 with an error message, never a pass."""
        _write_repo_file(self.root, "core/test/gated.c", "#ifdef _WIN32\nint x;\n#endif\n")
        with (
            mock.patch("importlib.util.find_spec", return_value=None),
            mock.patch("shutil.which", return_value=None),
        ):
            status, out, err = self.invoke_main(["--base-branch", "master", "core/test/gated.c"])
        self.assertEqual(status, 2)
        self.assertEqual(out, "")
        self.assertIn("zig is not on PATH", err)

    @unittest.skipIf(os.name == "nt", "the stub compiler is a POSIX shell script")
    def test_compiler_killed_after_an_old_error_exits_two(self) -> None:
        """A crash behind an error the merge base also has is a check fault, not a pass."""
        gated = "#ifdef _WIN32\nint x;\n#endif\n"
        _write_repo_file(self.root, "core/test/gated.c", gated)
        _run_git(self.root, "add", "core/test/gated.c")
        _run_git(self.root, "commit", "-q", "-m", "gated source")
        _run_git(self.root, "branch", "-f", "master")
        _write_repo_file(self.root, "core/test/gated.c", gated + "int y;\n")
        stub = self.root / "stub-zig"
        report = "for source; do :; done\nprintf '%s:2:1: error: old\\n' \"$source\" >&2\n"
        frontend = "zig: error: clang frontend command failed with exit code 132"
        endings = (
            ("exit 1", 0),
            ("kill -SEGV $$", 2),
            # What `zig cc` 0.17.1 does when its Clang frontend crashes.
            (f"echo '{frontend} (use -v to see invocation)' >&2\nexit 1", 2),
        )
        for ending, expected in endings:
            with (
                self.subTest(ending=ending),
                mock.patch.object(check, "find_zig_or_none", return_value=str(stub)),
            ):
                stub.write_text(f"#!/bin/sh\n{report}{ending}\n", encoding="utf-8")
                stub.chmod(0o755)
                argv = ["--strict", "--base-branch", "master", "core/test/gated.c"]
                status, out, err = self.invoke_main(argv)
                self.assertEqual(status, expected, out + err)
                self.assertEqual("zig cc failed on core/test/gated.c" in err, expected != 0)

    @unittest.skipIf(os.name == "nt", "the stub compiler is a POSIX shell script")
    def test_compiler_timeout_exits_two_in_both_modes(self) -> None:
        """A compiler that never answers is a check fault, not a pass."""
        _write_repo_file(self.root, "core/test/gated.c", "#ifdef _WIN32\nint x;\n#endif\n")
        stub = self.root / "stub-zig"
        stub.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
        stub.chmod(0o755)
        with (
            mock.patch.object(check, "find_zig_or_none", return_value=str(stub)),
            mock.patch.object(check, "COMPILE_TIMEOUT_SECONDS", 0.5),
        ):
            for flags in ([], ["--strict"]):
                with self.subTest(flags=flags):
                    argv = [*flags, "--base-branch", "master", "core/test/gated.c"]
                    status, out, err = self.invoke_main(argv)
                    self.assertEqual(status, 2, out + err)
                    self.assertRegex(err, r"check_windows_c_syntax_new: .*tim(ed out|eout)")
                    self.assertNotIn("advisory", err)

    def test_oversized_meson_exits_two_in_both_modes(self) -> None:
        """A reader limit is a check fault even when diagnostics are advisory."""
        git_bin = shutil.which("git")
        assert git_bin is not None
        with (
            mock.patch.object(check, "find_zig_or_none", return_value=git_bin),
            mock.patch.object(check, "MAX_MESON_BYTES", 1),
        ):
            for flags in ([], ["--strict"]):
                argv = [*flags, "--base-branch", "master", "core/src/plain.c"]
                status, out, err = self.invoke_main(argv)
                self.assertEqual(status, 2, err)
                self.assertEqual(out, "")
                self.assertIn("meson.build exceeds", err)
                self.assertNotIn("advisory", err)

    def test_zig_from_path_is_named_as_unpinned(self) -> None:
        """A `zig` from `PATH` is named in the output; the packaged one is not."""
        git_bin = shutil.which("git")
        assert git_bin is not None
        note = f"ziglang is not installed; using {git_bin} from PATH"
        with mock.patch.object(check, "find_zig_or_none", return_value=git_bin):
            for packaged in (True, False):
                with self.subTest(packaged=packaged):
                    argv = ["--base-branch", "master"]
                    status, _, err = self.invoke_main(argv, packaged=packaged)
                    self.assertEqual(status, 0, err)
                    self.assertEqual(note in err, not packaged)

    def test_empty_diff_exits_zero_with_note(self) -> None:
        """An empty file list or empty outgoing diff exits 0 and prints a note."""
        git_bin = shutil.which("git")
        assert git_bin is not None
        with mock.patch.object(check, "find_zig_or_none", return_value=git_bin):
            for argv in (["--base-branch", "master", "--outgoing"], ["--base-branch", "master"]):
                status, out, err = self.invoke_main(argv)
                self.assertEqual(status, 0, err)
                self.assertIn("no changed files in diff; 0 Windows-gated C files checked", out)

    def test_non_gated_files_are_skipped(self) -> None:
        """Non-gated `core/*.c`, header files, and files outside `core/` are skipped."""
        _write_repo_file(self.root, "core/src/plain.c", "int plain(void) { return 1; }\n")
        _write_repo_file(self.root, "core/include/win.h", "#ifdef _WIN32\n#error bad\n#endif\n")
        _write_repo_file(self.root, "tools/win_outside.c", "#ifdef _WIN32\n#error bad\n#endif\n")
        git_bin = shutil.which("git")
        assert git_bin is not None
        with mock.patch.object(check, "find_zig_or_none", return_value=git_bin):
            status, out, err = self.invoke_main(
                [
                    "--base-branch",
                    "master",
                    "core/src/plain.c",
                    "core/include/win.h",
                    "tools/win_outside.c",
                ]
            )
        self.assertEqual(status, 0, err)
        self.assertIn("no Windows-gated core/*.c files in diff; 0 files checked", out)

    def test_outgoing_rejects_positional_files(self) -> None:
        """Combining `--outgoing` with positional files is refused with exit 2."""
        status, _, err = self.run_push_hook(extra=("core/src/plain.c",))
        self.assertEqual(status, 2, err)
        self.assertIn("--outgoing cannot be combined", err)

    def test_outgoing_without_merge_base_exits_two(self) -> None:
        """Unrelated histories without a merge base fail closed with exit 2."""
        _run_git(self.root, "checkout", "-q", "--orphan", "unrelated")
        _run_git(self.root, "commit", "-q", "-m", "unrelated root")
        git_bin = shutil.which("git")
        assert git_bin is not None
        with (
            mock.patch.object(check, "find_zig_or_none", return_value=git_bin),
            mock.patch.dict(os.environ, {"PRE_COMMIT_TO_REF": "unrelated"}),
        ):
            status, _, err = self.invoke_main(["--base-branch", "master", "--outgoing"])
        self.assertEqual(status, 2, err)
        self.assertIn("no merge base", err)


@unittest.skipIf(
    check.find_zig_or_none() is None and importlib.util.find_spec("ziglang") is None,
    SKIP_LIVE_ZIG_REASON,
)
class CheckWindowsCSyntaxNewLive(_GitRepoTestCase):
    """End-to-end positive, negative, and boundary tests compiling with `zig cc`."""

    def setUp(self) -> None:
        """Verify `zig` is runnable and initialize the synthetic `core/` repository."""
        self.assertIsNotNone(check.find_zig_or_none(), "ziglang is installed without a zig binary")
        self.init_base_repo(
            {
                "core/meson.build": CORE_MESON,
                "core/src/meson.build": CORE_SRC_MESON,
                "core/test/meson.build": CORE_TEST_MESON,
                "core/src/config_consumer.h": CONFIG_CONSUMER_H,
                "core/test/extra_inc/custom_table.h": CUSTOM_TABLE_H,
                "core/test/existing_warn.c": BASE_WARN_C,
            }
        )

    def assert_advisory(self, err: str) -> None:
        """Check that one finding produces one visible, non-blocking summary."""
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertTrue(err.startswith("1 new Windows C diagnostic(s)"), err)
        self.assertIn("advisory", err)
        self.assertIn("does not block", err)
        self.assertIn("issue 3854", err)

    def test_source_set_string_define_is_advisory_by_default(self) -> None:
        """The reader misses a source-set target's string define until issue 3854."""
        meson = """project('fixture', ['c'])
ssmod = import('sourceset')
if host_machine.system() == 'windows'
  ss = ssmod.source_set()
  ss.add(files('x.c'))
  executable('a', ss.all_sources(), c_args: ['-DOPTIONAL_PATH="v"'])
endif
"""
        _run_git(self.root, "switch", "-q", "master")
        _write_repo_file(self.root, "core/meson.build", meson)
        _write_repo_file(self.root, "core/x.c", "int f(void) { return 0; }\n")
        _run_git(self.root, "add", "core/meson.build", "core/x.c")
        _run_git(self.root, "commit", "-q", "-m", "source set")
        _run_git(self.root, "switch", "-q", "-C", "change")
        _write_repo_file(self.root, "core/x.c", "const char *p(void) { return OPTIONAL_PATH; }\n")
        argv = ["--base-branch", "master", "core/x.c"]
        status, out, err = self.invoke_main(argv)
        self.assertEqual(status, 0, err)
        self.assertIn("use of undeclared identifier 'OPTIONAL_PATH'", out)
        self.assert_advisory(err)
        strict_status, strict_out, strict_err = self.invoke_main(["--strict", *argv])
        self.assertEqual(strict_status, 1, strict_err)
        self.assertEqual(strict_out, out)
        self.assertNotIn("advisory", strict_err)

    def test_unused_variable_is_advisory_by_default(self) -> None:
        """A genuine Windows warning stays visible without blocking the change."""
        source = "#ifdef _WIN32\nint f(void) { int unused = 1; return 0; }\n#endif\n"
        _write_repo_file(self.root, "core/test/existing_warn.c", source)
        status, out, err = self.invoke_main(
            ["--base-branch", "master", "core/test/existing_warn.c"]
        )
        self.assertEqual(status, 0, err)
        self.assertIn("-Wunused-variable", out)
        self.assert_advisory(err)

    def test_clean_change_has_no_summary(self) -> None:
        """A clean Windows translation unit produces no output in either mode."""
        _write_repo_file(self.root, "core/test/existing_warn.c", "#ifdef _WIN32\nint x;\n#endif\n")
        for flags in ([], ["--strict"]):
            argv = [*flags, "--base-branch", "master", "core/test/existing_warn.c"]
            self.assertEqual(self.invoke_main(argv), (0, "", ""))

    def test_unchanged_diagnostics_in_gated_file_pass(self) -> None:
        """A pre-existing warning in a `_WIN32` file still passes when lines shift."""
        shifted = "/* header comment */\n\n" + BASE_WARN_C
        _write_repo_file(self.root, "core/test/existing_warn.c", shifted)
        status, out, err = self.invoke_main(
            ["--base-branch", "master", "core/test/existing_warn.c"]
        )
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")

    def test_new_error_behind_many_old_ones_is_reported(self) -> None:
        """Clang's default stop after 20 errors must not hide a new error at the end."""
        old = "".join(f"int f{n}(void) {{ return old_name_{n}; }}\n" for n in range(25))
        source = "core/test/many_errors.c"
        _run_git(self.root, "switch", "-q", "master")
        _write_repo_file(self.root, source, f"#ifdef _WIN32\n{old}#endif\n")
        _run_git(self.root, "add", source)
        _run_git(self.root, "commit", "-q", "-m", "25 old errors")
        _run_git(self.root, "switch", "-q", "-C", "change")
        added = "int g(void) { return brand_new_name; }\n"
        _write_repo_file(self.root, source, f"#ifdef _WIN32\n{old}{added}#endif\n")
        status, out, err = self.invoke_main(["--strict", "--base-branch", "master", source])
        self.assertEqual(status, 1, out + err)
        self.assertIn("brand_new_name", out)
        self.assertNotIn("old_name_", out)

    def test_unnamed_type_diagnostic_survives_a_line_shift(self) -> None:
        """The staging path and line in an unnamed type's name are not part of a finding."""
        body = (
            "#ifdef _WIN32\n"
            "struct { int a; } left;\n"
            "struct { int b; } right;\n"
            "void f(void) { left = right; }\n"
            "#endif\n"
        )
        source = "core/test/unnamed.c"
        _run_git(self.root, "switch", "-q", "master")
        _write_repo_file(self.root, source, body)
        _run_git(self.root, "add", source)
        _run_git(self.root, "commit", "-q", "-m", "unnamed types")
        _run_git(self.root, "switch", "-q", "-C", "change")
        _write_repo_file(self.root, source, "/* moved */\n" + body)
        argv = ["--strict", "--base-branch", "master", source]
        status, out, err = self.invoke_main(argv)
        self.assertEqual(status, 0, out + err)
        _write_repo_file(self.root, source, body.replace("left = right", "right = left"))
        status, out, err = self.invoke_main(argv)
        self.assertEqual(status, 1, out + err)
        self.assertIn("(unnamed", out)
        self.assertNotIn(" at /", out)

    def test_renamed_gated_file_keeps_base_diagnostics(self) -> None:
        """A Git-detected rename compares against the pre-rename merge-base copy."""
        _run_git(self.root, "mv", "core/test/existing_warn.c", "core/test/renamed_warn.c")
        _run_git(self.root, "commit", "-q", "-m", "rename gated file")
        status, out, err = self.run_push_hook(to_ref="change")
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")

    def test_clean_meson_windows_block_file_without_win32_token_passes(self) -> None:
        """A clean file listed inside `if host_machine.system() == 'windows'` passes."""
        _write_repo_file(self.root, "core/test/test_win_only.c", CLEAN_WIN_ONLY_C)
        status, out, err = self.invoke_main(
            ["--base-branch", "master", "core/test/test_win_only.c"]
        )
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")

    def test_non_gated_and_off_windows_c_files_are_skipped(self) -> None:
        """Files without `_WIN32` outside Windows blocks or inside Linux blocks are skipped."""
        _write_repo_file(
            self.root, "core/test/portable.c", "int ok(void) { int u = 1; return 0; }\n"
        )
        _write_repo_file(
            self.root,
            "core/test/test_linux_only.c",
            "#ifdef _WIN32\nint broken = ;\n#endif\n",
        )
        status, out, err = self.invoke_main(
            ["--base-branch", "master", "core/test/portable.c", "core/test/test_linux_only.c"]
        )
        self.assertEqual(status, 0, err)
        self.assertIn("no Windows-gated core/*.c files in diff; 0 files checked", out)

    def test_off_windows_append_skips_posix_header(self) -> None:
        """Compile the Windows source while skipping the POSIX-only header."""
        _write_repo_file(self.root, "core/meson.build", OFF_WINDOWS_APPEND_MESON)
        _write_repo_file(self.root, "core/win.c", "int win_only(void) { return 0; }\n")
        _write_repo_file(
            self.root, "core/posix.c", "#include <sys/mman.h>\nint posix_only(void) { return 0; }\n"
        )
        result = self.invoke_main(["--base-branch", "master", "core/posix.c", "core/win.c"])
        self.assertEqual(result, (0, "", ""))

    def test_struct_row_one_initializer_short_fails_and_names_line(self) -> None:
        """Strict mode reports the missing initializer (PR 3725 e97df62d4e) at its line."""
        _write_repo_file(self.root, "core/test/test_win_only.c", SHORT_INIT_WIN_ONLY_C)
        status, out, err = self.invoke_main(
            ["--strict", "--base-branch", "master", "core/test/test_win_only.c"]
        )
        self.assertEqual(status, 1, err)
        self.assertIn("core/test/test_win_only.c:6:", out)
        self.assertIn("-Wmissing-field-initializers", out)
        self.assertIn('{"C:\\\\", 0, 1},', out)

    def test_struct_row_one_initializer_too_many_fails_and_names_line(self) -> None:
        """Strict mode reports the excess initializer (PR 3725 966a575281) at its line."""
        _write_repo_file(self.root, "core/test/test_win_only.c", EXCESS_INIT_WIN_ONLY_C)
        status, out, err = self.invoke_main(
            ["--strict", "--base-branch", "master", "core/test/test_win_only.c"]
        )
        self.assertEqual(status, 1, err)
        self.assertIn("core/test/test_win_only.c:7:", out)
        self.assertIn("-Wexcess-initializers", out)
        self.assertIn('{"C:\\\\retry", 0, 3, "C:\\\\retry", "C:\\\\extra"},', out)

    def test_existing_file_reports_only_newly_added_diagnostic(self) -> None:
        """Adding a warning to a file with a pre-existing warning reports only the new one."""
        updated = BASE_WARN_C + "\nstatic int extra_unused(void) { int added_var = 2; return 0; }\n"
        _write_repo_file(self.root, "core/test/existing_warn.c", updated)
        status, out, err = self.invoke_main(
            ["--strict", "--base-branch", "master", "core/test/existing_warn.c"]
        )
        self.assertEqual(status, 1, err)
        self.assertIn("added_var", out)
        self.assertNotIn("unused_base_var", out)

    def test_push_hook_catches_absent_worktree_file_on_docs_followup(self) -> None:
        """The `--outgoing` push hook catches a Windows-only C defect when `master` is checked out."""
        _write_repo_file(self.root, "core/test/test_win_only.c", SHORT_INIT_WIN_ONLY_C)
        _run_git(self.root, "add", "core/test/test_win_only.c")
        _run_git(self.root, "commit", "-q", "-m", "add windows test")
        _run_git(self.root, "branch", "previous-tip")
        _write_repo_file(self.root, "README.md", "docs follow-up\n")
        _run_git(self.root, "add", "README.md")
        _run_git(self.root, "commit", "-q", "-m", "docs")
        _run_git(self.root, "switch", "-q", "master")
        self.assertFalse((self.root / "core/test/test_win_only.c").exists())
        status, out, err = self.run_push_hook(
            from_ref="previous-tip", to_ref="change", extra=("--strict",)
        )
        self.assertEqual(status, 1, err)
        self.assertIn("core/test/test_win_only.c:6:", out)
        self.assertIn("-Wmissing-field-initializers", out)

    def test_outgoing_includes_export_ignored_header(self) -> None:
        """Archive attributes must not hide a committed header from the compiler."""
        _write_repo_file(self.root, ".gitattributes", "core/x.h export-ignore\n")
        header = _write_repo_file(self.root, "core/x.h", "#define VALUE 42\n")
        source = '#ifdef _WIN32\n#include "x.h"\nint x = VALUE;\n#endif\n'
        _write_repo_file(self.root, "core/x.c", source)
        _run_git(self.root, "add", ".gitattributes", "core/x.h", "core/x.c")
        _run_git(self.root, "commit", "-q", "-m", "exclude header from archives")
        git = shutil.which("git")
        assert git is not None
        comparison = Comparison(git, self.root, "master", ref="HEAD")
        tree = check._materialize_core_tree(comparison, "HEAD", self.root / "tree")
        self.assertEqual((tree / "core/x.h").read_bytes(), header.read_bytes())
        status, out, err = self.invoke_main(["--strict", "--outgoing", "--base-branch", "master"])
        self.assertEqual(status, 0, out + err)
        self.assertEqual(out, "")

    def test_push_hook_resolves_included_c_and_cuh_support_files(self) -> None:
        """Materialized outgoing and base trees retain included `.c` and `.cuh` files."""
        _run_git(self.root, "switch", "-q", "master")
        _write_repo_file(
            self.root, "core/src/inline_unit.c", "static int unit_val(void) { return 4; }\n"
        )
        _write_repo_file(self.root, "core/src/cuda_stub.cuh", "#define STUB_FOUR 4\n")
        _run_git(self.root, "add", "core/src/inline_unit.c", "core/src/cuda_stub.cuh")
        _run_git(self.root, "commit", "-q", "-m", "add support files")
        _run_git(self.root, "switch", "-q", "-C", "change")
        unity_c = (
            "#ifdef _WIN32\n"
            '#include "cuda_stub.cuh"\n'
            '#include "inline_unit.c"\n'
            "int use_both(void) { return unit_val() - STUB_FOUR; }\n"
            "#endif\n"
        )
        _write_repo_file(self.root, "core/test/test_unity_inc.c", unity_c)
        _run_git(self.root, "add", "core/test/test_unity_inc.c")
        _run_git(self.root, "commit", "-q", "-m", "add unity test")
        _run_git(self.root, "switch", "-q", "master")
        status, out, err = self.run_push_hook(to_ref="change")
        self.assertEqual(status, 0, err)
        self.assertEqual(out, "")

    def test_fatal_include_error_in_head_only_is_a_finding(self) -> None:
        """A new fatal include counts as one advisory finding or exits 1 in strict mode."""
        broken = '#ifdef _WIN32\n#include "missing_head_only.h"\n#endif\n'
        _write_repo_file(self.root, "core/test/existing_warn.c", broken)
        argv = ["--base-branch", "master", "core/test/existing_warn.c"]
        status, out, err = self.invoke_main(argv)
        self.assertEqual(status, 0, err)
        self.assert_advisory(err)
        self.assertIn("not checked: core/test/existing_warn.c:", out)
        self.assertIn("missing_head_only.h", out)
        strict_status, strict_out, strict_err = self.invoke_main(["--strict", *argv])
        self.assertEqual(strict_status, 1, strict_err)
        self.assertEqual(strict_out, out)

    def test_fatal_include_error_in_both_prints_note_and_exits_zero(self) -> None:
        """A pre-existing fatal `#include` error in both base and head prints a note and exits 0."""
        fatal_base = '#ifdef _WIN32\n#include "preexisting_sdk.h"\nint x;\n#endif\n'
        _run_git(self.root, "switch", "-q", "master")
        _write_repo_file(self.root, "core/test/fatal_both.c", fatal_base)
        _run_git(self.root, "add", "core/test/fatal_both.c")
        _run_git(self.root, "commit", "-q", "-m", "base with missing sdk")
        _run_git(self.root, "switch", "-q", "-C", "change")
        _write_repo_file(self.root, "core/test/fatal_both.c", "/* edited */\n" + fatal_base)
        for flags in ([], ["--strict"]):
            with self.subTest(flags=flags):
                argv = [*flags, "--base-branch", "master", "core/test/fatal_both.c"]
                status, out, err = self.invoke_main(argv)
                self.assertEqual(status, 0, err)
                self.assertIn("not checked: core/test/fatal_both.c:", out)
                self.assertIn("preexisting_sdk.h", out)

    def test_same_missing_include_from_another_header_fails(self) -> None:
        """Strict mode exits 1 when another header asks for the same missing file."""
        unit = '#ifdef _WIN32\n#include "{0}"\nint x;\n#endif\n'
        source = "core/test/fatal_site.c"
        _run_git(self.root, "switch", "-q", "master")
        for header in ("old_site.h", "new_site.h"):
            _write_repo_file(self.root, f"core/test/{header}", '#include "missing_sdk.h"\n')
        _write_repo_file(self.root, source, unit.format("old_site.h"))
        _run_git(self.root, "add", "core/test")
        _run_git(self.root, "commit", "-q", "-m", "base fatal in old_site.h")
        _run_git(self.root, "switch", "-q", "-C", "change")
        for header, expected in (("old_site.h", 0), ("new_site.h", 1)):
            with self.subTest(header=header):
                _write_repo_file(self.root, source, "/* edited */\n" + unit.format(header))
                argv = ["--strict", "--base-branch", "master", source]
                status, out, err = self.invoke_main(argv)
                self.assertEqual(status, expected, out + err)
                self.assertIn(f"not checked: {source}:", out)
                self.assertIn("missing_sdk.h", out)

    def test_different_fatal_include_error_in_head_fails(self) -> None:
        """Strict mode exits 1 when the fatal include changes."""
        fatal_base = '#ifdef _WIN32\n#include "preexisting_sdk.h"\n#endif\n'
        _run_git(self.root, "switch", "-q", "master")
        _write_repo_file(self.root, "core/test/fatal_changed.c", fatal_base)
        _run_git(self.root, "add", "core/test/fatal_changed.c")
        _run_git(self.root, "commit", "-q", "-m", "base fatal")
        _run_git(self.root, "switch", "-q", "-C", "change")
        _write_repo_file(
            self.root,
            "core/test/fatal_changed.c",
            '#ifdef _WIN32\n#include "brand_new_missing.h"\n#endif\n',
        )
        status, out, err = self.invoke_main(
            ["--strict", "--base-branch", "master", "core/test/fatal_changed.c"]
        )
        self.assertEqual(status, 1, err)
        self.assertIn("not checked: core/test/fatal_changed.c:", out)
        self.assertIn("brand_new_missing.h", out)

    def test_c23_code_in_a_gated_file_passes(self) -> None:
        """A `_WIN32` source using C23 `nullptr` passes when the project selects C23."""
        c23_meson = "project('fixture-vmaf', ['c'], default_options: ['c_std=c23,c2x,c17,none'])\n"
        meson_path = self.root / "core/meson.build"
        _write_repo_file(
            self.root,
            "core/meson.build",
            meson_path.read_text(encoding="utf-8").replace(
                "project('fixture-vmaf', ['c'])\n", c23_meson
            ),
        )
        _write_repo_file(
            self.root,
            "core/test/c23_null.c",
            "#ifdef _WIN32\nvoid *win_null(void) { return nullptr; }\n#endif\n",
        )
        status, out, err = self.invoke_main(["--base-branch", "master", "core/test/c23_null.c"])
        self.assertEqual(status, 0, out + err)
        self.assertEqual(out, "")

    def test_changed_sibling_source_keeps_its_old_warning(self) -> None:
        """A changed caller including a changed token-free sibling keeps the sibling's old warning."""
        caller = '#ifdef _WIN32\n#include "sibling_support.c"\nint win_caller(void) { return 0; }\n#endif\n'
        support = "static int support_helper(void)\n{\n    int unused_sibling_var = 3;\n    return 0;\n}\n"
        _run_git(self.root, "switch", "-q", "master")
        _write_repo_file(self.root, "core/test/sibling_caller.c", caller)
        _write_repo_file(self.root, "core/test/sibling_support.c", support)
        _run_git(self.root, "add", "core/test")
        _run_git(self.root, "commit", "-q", "-m", "base sibling")
        _run_git(self.root, "switch", "-q", "-C", "change")
        _write_repo_file(self.root, "core/test/sibling_caller.c", "/* caller */\n" + caller)
        _write_repo_file(self.root, "core/test/sibling_support.c", "/* support */\n" + support)
        status, out, err = self.invoke_main(
            [
                "--base-branch",
                "master",
                "core/test/sibling_caller.c",
                "core/test/sibling_support.c",
            ]
        )
        self.assertEqual(status, 0, out + err)
        self.assertEqual(out, "")

    def test_clean_head_does_not_read_the_base_copy(self) -> None:
        """A clean head compile returns before the merge-base bytes are read."""
        _write_repo_file(self.root, "core/test/existing_warn.c", "#ifdef _WIN32\nint ok;\n#endif\n")

        def _no_base(*_args: object, **_kwargs: object) -> bytes:
            raise ToolError("base read")

        with mock.patch.object(Comparison, "old_bytes", _no_base):
            status, out, err = self.invoke_main(
                ["--base-branch", "master", "core/test/existing_warn.c"]
            )
        self.assertEqual(status, 0, out + err)
        self.assertEqual(out, "")

    def test_fixture_ignores_outer_hook_refs(self) -> None:
        """Outer `PRE_COMMIT_*_REF` variables do not leak into isolated test runs."""
        injected = {"PRE_COMMIT_TO_REF": "f" * 40, "PRE_COMMIT_FROM_REF": "e" * 40}
        stream = io.StringIO()
        with mock.patch.dict(os.environ, injected):
            suite = unittest.TestSuite(
                [CheckWindowsCSyntaxNewLive("test_unchanged_diagnostics_in_gated_file_pass")]
            )
            result = unittest.TextTestRunner(stream=stream).run(suite)
            self.assertEqual(result.testsRun, 1)
            self.assertTrue(result.wasSuccessful(), stream.getvalue())


if __name__ == "__main__":
    unittest.main()
