# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Regression coverage for the source ADR-citation provenance gate."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any, Literal
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import (
    CommandOutputLimitExceeded,
    CommandTimedOut,
    TextCommandResult,
)
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "scripts/ci/check-source-adr-citations.py"
GIT = shutil.which("git") or "/usr/bin/git"
PYTHON = sys.executable
GIT_TIMEOUT_S = 60
SCRIPT_TIMEOUT_S = 60
GIT_OUTPUT_TEST_BYTES = 5 * 1_048_576
RETIREMENT_LABEL = "retired ADR" + "-0042"


def fixture_git_env() -> dict[str, str]:
    """Return a hermetic environment for disposable fixture repositories."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Citation Fixture",
        GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Citation Fixture",
        GIT_COMMITTER_EMAIL="fixture@example.invalid",
    )
    return environment


def load_checker() -> ModuleType:
    """Load the checker for tests that intercept its Git subprocess or file writes."""
    spec = importlib.util.spec_from_file_location("check_source_adr_citations", CHECKER)
    assert spec is not None and spec.loader is not None
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    return checker


def run_git_with_trace2_defaults(
    argv: list[str], *, env: dict[str, str], text: Literal[True], **kwargs: Any
) -> TextCommandResult:
    """Model configured Trace2 targets while keeping Git config isolated."""
    trace_env = {"GIT_TRACE2": "2", "GIT_TRACE2_EVENT": "2", "GIT_TRACE2_PERF": "2", **env}
    result = run_command(argv, env=trace_env, text=text, **kwargs)
    assert isinstance(result, TextCommandResult)
    return result


class Latin1FilesystemEncoder:
    """Simulate Latin-1 encoding for the checker while forwarding other OS calls."""

    @staticmethod
    def fsencode(name: str) -> bytes:
        """Encode a checker path using Latin-1 instead of the host filesystem encoding."""
        return name.encode("latin-1", "surrogateescape")

    def __getattr__(self, name: str) -> Any:
        """Forward other attributes to the host OS module."""
        return getattr(os, name)


class ZeroFileIdOs:
    """Simulate a filesystem that reports file ID zero."""

    @staticmethod
    def fstat(fd: int) -> os.stat_result:
        """Return the host file metadata with its inode field set to zero."""
        fields = list(os.fstat(fd))
        fields[1] = 0
        return os.stat_result(fields)

    def __getattr__(self, name: str) -> Any:
        """Forward other attributes to the host OS module."""
        return getattr(os, name)


class FailingFstatOs:
    """Simulate a descriptor metadata failure."""

    @staticmethod
    def fstat(fd: int) -> os.stat_result:
        """Raise a file metadata error without a filename."""
        raise OSError(errno.EIO, "planted fstat failure")

    def __getattr__(self, name: str) -> Any:
        """Forward other attributes to the host OS module."""
        return getattr(os, name)


class TrackedPathTests(unittest.TestCase):
    def test_windows_ambiguous_tracked_paths_are_refused(self) -> None:
        """Check Git index spellings without creating host-dependent filenames."""
        checker = load_checker()
        for raw_path, expected in (
            (b"core/src/a\\b.c", None),
            (b"c:core/a.c", None),
            (b"c:", None),
            (b"core/a.c:s", None),
            (b"core/a.c.", None),
            (b"core/a.c ", None),
            (b"core/nul.c", None),
            (b"core/src/a.c", "core/src/a.c"),
        ):
            result = subprocess.CompletedProcess(
                ["git", "ls-files", "-z"], 0, stdout=raw_path + b"\0", stderr=b""
            )
            with (
                self.subTest(raw_path=raw_path),
                patch.object(checker, "git_result", return_value=result),
            ):
                if expected is not None:
                    self.assertEqual(checker.tracked_paths(ROOT), [expected])
                    continue
                with self.assertRaises(checker.GateError) as raised:
                    checker.tracked_paths(ROOT)
                self.assertEqual(
                    str(raised.exception),
                    "git ls-files -z returned a tracked path that Windows would read as "
                    f"a different path: {raw_path!r}",
                )

    def test_ascii_case_aliases_are_refused(self) -> None:
        """Check ASCII folding independently of the host filesystem encoding."""
        checker = load_checker()
        message = (
            "git ls-files -z returned tracked paths that differ only in ASCII letter "
            "case, which a case-insensitive checkout stores as one file: "
        )
        for first, second, refused in (
            ("core/src/A.c", "core/src/a.c", True),
            ("Core/a.c", "core/a.c", True),
            ("core/É/A.c", "core/É/a.c", True),
            ("core/É.c", "core/é.c", False),
            ("core/a\u03a3-.c", "core/a\u03c3-.c", False),
            ("core/a.c", "core/b.c", False),
            ("core/a.c", "core/a.c", False),
        ):
            with self.subTest(first=first, second=second):
                if not refused:
                    self.assertIsNone(checker.refuse_ascii_case_aliases([first, second]))
                    continue
                with self.assertRaises(checker.GateError) as raised:
                    checker.refuse_ascii_case_aliases([first, second])
                self.assertEqual(
                    str(raised.exception),
                    message + f"{first.encode('utf-8')!r} and {second.encode('utf-8')!r}",
                )

        listing = b"core/src/A.c\0core/src/a.c\0"
        result = subprocess.CompletedProcess(
            ["git", "ls-files", "-z"], 0, stdout=listing, stderr=b""
        )
        with (
            self.subTest(listing=listing),
            patch.object(checker, "git_result", return_value=result),
        ):
            with self.assertRaises(checker.GateError) as raised:
                checker.tracked_paths(ROOT)
            self.assertEqual(
                str(raised.exception),
                message + "b'core/src/A.c' and b'core/src/a.c'",
            )

    def test_one_file_under_two_tracked_names_is_refused(self) -> None:
        """Refuse a hard-link alias and allow repeat reads under the same name."""
        checker = load_checker()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "core").mkdir()
            for name in ("core/a.c", "core/c.c"):
                (root / name).write_text("/* see ADR-0042 */\n", encoding="utf-8")
            try:
                os.link(root / "core/a.c", root / "core/b.c")
            except OSError as exc:
                self.skipTest(f"cannot create hard link: {exc}")

            for paths, expected in (
                (["core/a.c", "core/b.c"], None),
                (["core/a.c", "core/a.c"], ({"0042": {"core/a.c": 1}}, 2)),
                (["core/a.c", "core/c.c"], ({"0042": {"core/a.c": 1, "core/c.c": 1}}, 2)),
            ):
                with self.subTest(paths=paths):
                    if expected is not None:
                        self.assertEqual(checker.discover_sites(root, paths), expected)
                        continue
                    with self.assertRaises(checker.GateError) as raised:
                        checker.discover_sites(root, paths)
                    self.assertEqual(
                        str(raised.exception),
                        "tracked paths 'core/a.c' and 'core/b.c' are one file in this checkout "
                        "(same device and file ID), so their citations would be counted twice",
                    )

    def test_a_failed_file_read_names_the_tracked_path(self) -> None:
        """Keep the tracked name and original cause for descriptor and open failures."""
        checker = load_checker()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "core").mkdir()
            (root / "core/a.c").write_text("/* fixture */\n", encoding="utf-8")

            with self.subTest(operation="fstat"), patch.object(checker, "os", FailingFstatOs()):
                with self.assertRaises(checker.GateError) as raised:
                    checker.discover_sites(root, ["core/a.c"])
                self.assertEqual(
                    str(raised.exception),
                    "cannot open, stat or read tracked path 'core/a.c': [Errno 5] "
                    "planted fstat failure",
                )
                cause = raised.exception.__cause__
                assert isinstance(cause, OSError)
                self.assertEqual(cause.errno, errno.EIO)

            with self.subTest(operation="open"):
                with self.assertRaises(checker.GateError) as raised:
                    checker.discover_sites(root, ["core/missing.c"])
                self.assertTrue(
                    str(raised.exception).startswith(
                        "cannot open, stat or read tracked path 'core/missing.c': "
                    )
                )
                self.assertIsInstance(raised.exception.__cause__, FileNotFoundError)

    def test_file_id_zero_is_refused(self) -> None:
        """Reject a scanned file whose file ID cannot distinguish it from others."""
        checker = load_checker()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "core").mkdir()
            (root / "core/a.c").write_text("/* fixture */\n", encoding="utf-8")
            with (
                patch.object(checker, "os", ZeroFileIdOs()),
                self.assertRaises(checker.GateError) as raised,
            ):
                checker.discover_sites(root, ["core/a.c"])
            self.assertEqual(
                str(raised.exception),
                "cannot tell tracked path 'core/a.c' apart from other files: "
                "the filesystem reports file ID 0",
            )


class SourceAdrCitationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.run_git("init", "-q")
        (self.repo / "docs/adr").mkdir(parents=True)
        self.write("evidence.txt", "fixture evidence\n")

    def run_git(self, *args: str) -> str:
        """Run fixture Git operations for scripts/ci/check-source-adr-citations.py.

        Executes Git in disposable fixture repositories through the bounded runner, so a
        stalled or runaway operation ends at the timeout or the output ceiling.
        """
        result = run_command(
            [GIT, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
            allowed_executables=(GIT,),
            cwd=self.repo,
            env=fixture_git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout_seconds=GIT_TIMEOUT_S,
        )
        return result.stdout.strip()

    def write(self, relative: str, body: str) -> None:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    def write_adr(self, name: str) -> None:
        self.write(f"docs/adr/{name}", f"# ADR-{name[:4]}: fixture\n")

    def commit(self) -> str:
        self.run_git("add", ".")
        self.run_git("commit", "-qm", "test: fixture checkpoint")
        return self.run_git("rev-parse", "HEAD")

    def registry(
        self,
        *,
        retired: dict[str, Any] | None = None,
        fixtures: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        body = {
            "schema_version": 2,
            "retired": retired or {},
            "fixtures": fixtures or {},
            **(extra or {}),
        }
        self.write("source-adr-citations.json", json.dumps(body, indent=2, sort_keys=True) + "\n")
        self.run_git("add", ".")

    def run_checker(self, *extra: str, root: Path | None = None) -> TextCommandResult:
        """Run scripts/ci/check-source-adr-citations.py against the fixture repository.

        ADR-2200: validates source citations against the registry file.
        """
        return run_command(
            [
                PYTHON,
                str(CHECKER),
                "--root",
                str(root or self.repo),
                "--registry",
                "source-adr-citations.json",
                *extra,
            ],
            allowed_executables=(PYTHON,),
            env=fixture_git_env(),
            text=True,
            capture_output=True,
            stderr_to_stdout=True,
            check=False,
            timeout_seconds=SCRIPT_TIMEOUT_S,
        )

    def test_a_live_citation_needs_no_registry_entry(self) -> None:
        """ADR-2200: the binding is derived from the tree, so adding one edits no shared file."""
        self.write_adr("0042-original-decision.md")
        self.write("core/example.c", "/* Kept for ADR-0042. */\n")
        self.registry()
        before = (self.repo / "source-adr-citations.json").read_bytes()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("1 live derived", result.stdout)
        self.write("core/second.c", "/* Also ADR-0042 and ADR-0042. */\n")
        self.run_git("add", ".")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.repo / "source-adr-citations.json").read_bytes(), before)

    def test_missing_number_fails_closed(self) -> None:
        self.write("core/example.c", "/* The invariant came from ADR-0099. */\n")
        self.registry()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("ADR-0099", result.stdout)

    def assert_invalid_utf8_tracked_path_is_refused(self, *, decoy: bool) -> None:
        """Track an invalid UTF-8 name and require a diagnostic naming its bytes."""
        if sys.getfilesystemencodeerrors() != "surrogateescape":
            self.skipTest("filesystem encoding cannot address a filename containing byte 0xff")
        relative = b"core/src/x\xff.c"
        try:
            self.write(os.fsdecode(relative), f"/* see ADR-{1:04d} */\n")
        except OSError as exc:
            if exc.errno not in {errno.EILSEQ, errno.EINVAL}:
                raise
            self.skipTest(f"filesystem refused filename {relative!r}: {exc.strerror}")
        self.write_adr("0002-decoy.md")
        self.registry()
        if decoy:
            self.write(os.fsdecode(b"core/src/x\xef\xbf\xbd.c"), f"/* see ADR-{2:04d} */\n")

        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(
            result.stdout,
            "check-source-adr-citations: ERROR: git ls-files -z returned a tracked path "
            f"that is not valid UTF-8: {relative!r}\n",
        )

    def test_invalid_utf8_tracked_path_is_refused(self) -> None:
        """An invalid name produces the gate's error even without a similarly named file."""
        self.assert_invalid_utf8_tracked_path_is_refused(decoy=False)

    def test_invalid_utf8_tracked_path_is_refused_with_untracked_decoy(self) -> None:
        """An untracked replacement-character name cannot supply a valid citation."""
        self.assert_invalid_utf8_tracked_path_is_refused(decoy=True)

    def assert_tracked_path_is_refused_under_latin1(self, raw_path: bytes) -> None:
        """Track the UTF-8 bytes and simulate a Latin-1 filesystem encoder."""
        self.write(os.fsdecode(raw_path), "/* fixture */\n")
        self.run_git("add", ".")
        checker = load_checker()
        original_fsencode = os.fsencode
        with (
            patch.dict(os.environ, fixture_git_env(), clear=True),
            patch.object(checker, "os", Latin1FilesystemEncoder()),
            self.assertRaises(checker.GateError) as raised,
        ):
            self.assertIs(os.fsencode, original_fsencode)
            checker.tracked_paths(self.repo)

        self.assertEqual(
            str(raised.exception),
            "git ls-files -z returned a tracked path that does not round-trip through "
            f"the filesystem encoding ({sys.getfilesystemencoding()}): {raw_path!r}",
        )

    def test_tracked_path_that_encodes_to_different_bytes_is_refused(self) -> None:
        """Latin-1 can encode this filename, but would open a different byte spelling."""
        self.assert_tracked_path_is_refused_under_latin1(b"core/src/x\xc3\xa9.c")

    def test_tracked_path_that_cannot_be_encoded_is_refused(self) -> None:
        """Latin-1 cannot encode the euro sign in this filename."""
        self.assert_tracked_path_is_refused_under_latin1(b"core/src/x\xe2\x82\xac.c")

    @unittest.skipUnless(
        sys.getfilesystemencoding() == "utf-8", "requires a UTF-8 filesystem encoding"
    )
    def test_utf8_tracked_path_round_trips_and_its_citation_is_counted(self) -> None:
        """A UTF-8 filename that keeps its bytes is scanned for citations."""
        relative = "core/src/x\u00e9.c"
        self.write(relative, "/* see ADR-0042 */\n")
        self.run_git("add", ".")
        checker = load_checker()
        with patch.dict(os.environ, fixture_git_env(), clear=True):
            paths = checker.tracked_paths(self.repo)
        self.assertIn(relative, paths)
        self.assertEqual(checker.discover_sites(self.repo, paths), ({"0042": {relative: 1}}, 1))

    def test_governed_superseded_identity_passes(self) -> None:
        self.write_adr("0043-successor.md")
        self.write("core/example.c", "/* Supersedes ADR-0042. */\n")
        history = self.commit()
        self.registry(
            retired={
                "0042": {
                    "status": "superseded",
                    "reason": "The historical decision is named to explain its replacement.",
                    "evidence": ["evidence.txt"],
                    "git_commits": [history],
                    "successor": "0043-successor.md",
                    "related": [],
                    "sites": {"core/example.c": 1},
                }
            }
        )
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)

    def retired_at(self, commit: str) -> dict[str, Any]:
        """Return a retirement record for ADR 0042 that cites one commit."""
        return {
            "0042": {
                "status": "superseded",
                "reason": "The historical decision is named to explain its replacement.",
                "evidence": ["evidence.txt"],
                "git_commits": [commit],
                "successor": "0043-successor.md",
                "related": [],
                "sites": {"core/example.c": 1},
            }
        }

    def test_a_retirement_commit_absent_from_full_history_is_named(self) -> None:
        self.write_adr("0043-successor.md")
        self.write("core/example.c", "/* Supersedes ADR-0042. */\n")
        self.commit()
        absent = "1" * 40
        self.registry(retired=self.retired_at(absent))
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(
            f"{RETIREMENT_LABEL} cites commit {absent}, which the full history does not hold",
            result.stdout,
        )
        self.assertNotIn("fatal:", result.stdout)
        self.assertNotIn("--unshallow", result.stdout)

    def test_retirement_commit_passes_with_a_ref_named_after_its_hash(self) -> None:
        """A ref named like the retirement commit cannot invalidate its citation."""
        self.write_adr("0043-successor.md")
        self.write("core/example.c", "/* Supersedes ADR-0042. */\n")
        history = self.commit()
        self.run_git("update-ref", f"refs/heads/{history}", history)
        self.registry(retired=self.retired_at(history))
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("check-source-adr-citations: OK", result.stdout)
        self.assertIn("1 retired", result.stdout)
        self.assertNotIn("ambiguous", result.stdout)
        self.assertNotIn("lookup failed", result.stdout)

    @unittest.skipUnless(
        sys.getfilesystemencodeerrors() == "surrogateescape",
        "requires surrogateescape to pass an invalid UTF-8 byte in argv",
    )
    def test_git_failure_keeps_exit_status_with_invalid_utf8(self) -> None:
        """A real Git failure preserves its status and replaces invalid UTF-8."""
        checker = load_checker()
        self.commit()
        args = ["show", "\udcff"]
        with patch.dict(os.environ, fixture_git_env(), clear=True):
            result = checker.git_result(self.repo, args)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("\ufffd", result.stderr)
        failure = checker.git_failure(args, result)
        self.assertIsInstance(failure, checker.GateError)
        prefix = f"git show {args[1]} failed (exit {result.returncode}): "
        self.assertTrue(str(failure).startswith(prefix), repr(str(failure)))
        self.assertIn("\ufffd", str(failure))

    def test_retirement_lookup_finds_commit_with_git_tracing_enabled(self) -> None:
        """Caller tracing does not interfere with a successful Git lookup."""
        checker = load_checker()
        commit = self.commit()
        env = {**fixture_git_env(), "GIT_TRACE": "1", "GIT_TRACE2_EVENT": "1"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                checker.validate_retirement_commits(self.repo, [commit], RETIREMENT_LABEL),
                [commit],
            )

    def test_retirement_lookup_reports_absent_commit_with_git_tracing_enabled(self) -> None:
        """Caller tracing does not mask an absent commit in full history."""
        checker = load_checker()
        self.commit()
        env = {**fixture_git_env(), "GIT_TRACE": "1", "GIT_TRACE2_EVENT": "1"}
        with (
            patch.dict(os.environ, env, clear=True),
            self.assertRaisesRegex(checker.GateError, "which the full history does not hold"),
        ):
            checker.validate_retirement_commits(self.repo, ["1" * 40], RETIREMENT_LABEL)

    def test_retirement_lookup_finds_commit_with_git_trace2_targets(self) -> None:
        """Trace2 defaults cannot turn a successful lookup into a failure."""
        checker = load_checker()
        commit = self.commit()
        with (
            patch.dict(os.environ, fixture_git_env(), clear=True),
            patch.object(checker, "run_command", side_effect=run_git_with_trace2_defaults),
        ):
            self.assertEqual(
                checker.validate_retirement_commits(self.repo, [commit], RETIREMENT_LABEL),
                [commit],
            )

    def test_retirement_lookup_reports_absent_commit_with_git_trace2_targets(self) -> None:
        """Trace2 defaults cannot mask an absent commit in full history."""
        checker = load_checker()
        self.commit()
        with (
            patch.dict(os.environ, fixture_git_env(), clear=True),
            patch.object(checker, "run_command", side_effect=run_git_with_trace2_defaults),
            self.assertRaisesRegex(checker.GateError, "which the full history does not hold"),
        ):
            checker.validate_retirement_commits(self.repo, ["1" * 40], RETIREMENT_LABEL)

    def trace2_config_env(self) -> dict[str, str]:
        """Return the fixture environment with a test-owned global config naming Trace2 targets.

        Git reads trace2.*Target settings from system and global config only, so this file
        stands in for a user's global config. Inherited GIT_* stay dropped and system config
        stays off. The control call proves this Git writes Trace2 output under the config.
        """
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        config = Path(config_dir.name) / "trace2.gitconfig"
        config.write_text(
            "[trace2]\n\tnormalTarget = 2\n\teventTarget = 2\n\tperfTarget = 2\n",
            encoding="utf-8",
        )
        env = {**fixture_git_env(), "GIT_CONFIG_GLOBAL": str(config)}
        control = run_command(
            [GIT, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            allowed_executables=(GIT,),
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout_seconds=GIT_TIMEOUT_S,
        )
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertNotEqual(control.stderr, "", "the global config set no Trace2 target")
        return env

    def test_retirement_lookup_finds_commit_with_configured_trace2_targets(self) -> None:
        """Trace2 targets from a real global config cannot fail a present commit."""
        checker = load_checker()
        commit = self.commit()
        with patch.dict(os.environ, self.trace2_config_env(), clear=True):
            self.assertEqual(
                checker.validate_retirement_commits(self.repo, [commit], RETIREMENT_LABEL),
                [commit],
            )

    def test_retirement_lookup_reports_absent_commit_with_configured_trace2_targets(self) -> None:
        """Trace2 targets from a real global config cannot mask an absent commit."""
        checker = load_checker()
        self.commit()
        with (
            patch.dict(os.environ, self.trace2_config_env(), clear=True),
            self.assertRaisesRegex(checker.GateError, "which the full history does not hold"),
        ):
            checker.validate_retirement_commits(self.repo, ["1" * 40], RETIREMENT_LABEL)

    def write_git_output_blob(self) -> str:
        """Store a blob larger than the library's default capture limit in the fixture."""
        (self.repo / "payload.txt").write_bytes(b"x" * GIT_OUTPUT_TEST_BYTES)
        return self.run_git("hash-object", "-w", "payload.txt")

    def test_git_output_above_the_library_default_is_read(self) -> None:
        """Read a Git result larger than the subprocess library's default bound."""
        checker = load_checker()
        oid = self.write_git_output_blob()
        with patch.dict(os.environ, fixture_git_env(), clear=True):
            result = checker.git_result(self.repo, ["cat-file", "blob", oid])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.stdout), GIT_OUTPUT_TEST_BYTES)

    def test_git_output_above_the_named_limit_names_it(self) -> None:
        """Report the gate's configured bound when Git output exceeds it."""
        checker = load_checker()
        oid = self.write_git_output_blob()
        with (
            patch.dict(os.environ, fixture_git_env(), clear=True),
            patch.object(checker, "GIT_MAX_OUTPUT_BYTES", 1_048_576),
            self.assertRaisesRegex(checker.GateError, "exceeded 1048576 captured bytes"),
        ):
            checker.run_git(self.repo, ["cat-file", "blob", oid])

    def test_a_commit_fetched_during_the_shallow_read_is_accepted(self) -> None:
        """Retry a clean miss after reading shallow status and preserve retry failures."""
        checker = load_checker()
        commit = "1" * 40
        argv = (GIT,)
        lookup = [
            "-c",
            "core.warnAmbiguousRefs=false",
            "rev-parse",
            "--verify",
            "--quiet",
            f"{commit}^{{commit}}",
        ]
        shallow_args = ["rev-parse", "--is-shallow-repository"]
        absent = TextCommandResult(argv, 1, "", "")
        found = TextCommandResult(argv, 0, f"{commit}\n", "")
        failed = TextCommandResult(argv, 128, "", "fatal: planted")
        for row, is_shallow, retry, error in (
            ("full-found", "false", found, None),
            ("shallow-found", "true", found, None),
            ("full-absent", "false", absent, "which the full history does not hold"),
            ("second-fails", "false", failed, r"but the lookup failed: .*fatal: planted"),
        ):
            shallow = TextCommandResult(argv, 0, f"{is_shallow}\n", "")
            with (
                self.subTest(row=row),
                patch.object(checker, "git_result", side_effect=[absent, shallow, retry]) as git,
            ):
                if error is not None:
                    with self.assertRaisesRegex(checker.GateError, error):
                        checker.require_retirement_commit(self.repo, commit, RETIREMENT_LABEL)
                else:
                    self.assertIsNone(
                        checker.require_retirement_commit(self.repo, commit, RETIREMENT_LABEL)
                    )
                    self.assertEqual(
                        git.call_args_list,
                        [
                            call(self.repo, lookup),
                            call(self.repo, shallow_args),
                            call(self.repo, lookup),
                        ],
                    )

    def test_retirement_lookup_failure_keeps_git_diagnostic(self) -> None:
        """A Git failure reports the operation and its bounded, one-line diagnostic."""
        checker = load_checker()
        commit = "1" * 40
        argv = (GIT,)
        shallow = TextCommandResult(argv, 0, "true\n", "")
        for failure, status, diagnostic in (
            (
                TextCommandResult(argv, 128, "", "fatal: broken object store"),
                "failed (exit 128)",
                "fatal: broken object store",
            ),
            (
                TextCommandResult(argv, 1, "", "error: broken object store"),
                "failed (exit 1)",
                "error: broken object store",
            ),
            (
                TextCommandResult(argv, 0, commit, "error: broken object store"),
                "failed (exit 0)",
                "error: broken object store",
            ),
            (
                CommandTimedOut(argv, 3, None, "fatal: stalled\n  reading objects"),
                "timed out after 3s",
                "fatal: stalled reading objects",
            ),
            (
                CommandOutputLimitExceeded(argv, 4096, None, b"fatal: \xff\n too much output"),
                "exceeded 4096 captured bytes",
                "fatal: \ufffd too much output",
            ),
            (
                CommandOutputLimitExceeded(argv, 4096, None, b"x" * 2001),
                "exceeded 4096 captured bytes",
                "x" * 2000,
            ),
            (
                CommandTimedOut(argv, GIT_TIMEOUT_S, None, None),
                f"timed out after {GIT_TIMEOUT_S}s",
                "no diagnostic",
            ),
        ):
            with self.subTest(status=status, diagnostic=diagnostic[:50]):
                with (
                    patch.object(checker, "run_command", side_effect=[failure, shallow]) as run,
                    self.assertRaises(checker.GateError) as caught,
                ):
                    checker.validate_retirement_commits(self.repo, [commit], RETIREMENT_LABEL)
                message = str(caught.exception)
                prefix = (
                    f"{RETIREMENT_LABEL} cites commit {commit}, but the lookup failed: "
                    "git -c core.warnAmbiguousRefs=false rev-parse --verify --quiet "
                    f"{commit}^{{commit}} {status}: "
                )
                self.assertEqual(message, prefix + diagnostic)
                self.assertNotIn("does not hold", message)
                self.assertNotIn("--unshallow", message)
                run.assert_called_once()

    def test_a_shallow_clone_is_refused_by_name(self) -> None:
        """A commit below the cut of a depth-1 clone is not reported as missing."""
        self.write_adr("0043-successor.md")
        self.write("core/example.c", "/* Supersedes ADR-0042. */\n")
        history = self.commit()
        self.registry(retired=self.retired_at(history))
        self.commit()
        self.assertEqual(self.run_checker().returncode, 0)
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        shallow = Path(holder.name) / "shallow"
        self.run_git("clone", "-q", "--depth", "1", self.repo.as_uri(), str(shallow))
        result = self.run_checker(root=shallow)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(
            f"cites commit {history}, which this shallow clone does not hold", result.stdout
        )
        self.assertIn("git fetch --unshallow", result.stdout)

    def test_retired_number_must_not_be_reallocated(self) -> None:
        self.write_adr("0042-reused-number.md")
        self.write_adr("0043-successor.md")
        self.write("core/example.c", "/* Supersedes ADR-0042. */\n")
        history = self.commit()
        self.registry(
            retired={
                "0042": {
                    "status": "superseded",
                    "reason": "The historical decision is named to explain its replacement.",
                    "evidence": ["evidence.txt"],
                    "git_commits": [history],
                    "successor": "0043-successor.md",
                    "related": [],
                    "sites": {"core/example.c": 1},
                }
            }
        )
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("retired number", result.stdout)

    def test_fixture_number_is_exact_path_scoped(self) -> None:
        self.write("scripts/fixture.py", 'TOKEN = "ADR-9999"\n')
        self.registry(
            fixtures={
                "9999": {
                    "reason": "Synthetic impossible-number fixture.",
                    "sites": {"scripts/fixture.py": 1},
                }
            }
        )
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)

        self.write("core/escape.c", "/* ADR-9999 escaped its fixture. */\n")
        self.run_git("add", ".")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("ADR-9999", result.stdout)

    def test_markdown_prose_is_out_of_scope(self) -> None:
        self.write("notes.md", "An ordinary prose example names ADR-9999.\n")
        self.write("mkdocs.yml", "nav:\n  - Example: ADR-9999\n")
        self.registry()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_legacy_live_section_is_refused_not_ignored(self) -> None:
        """Planted: a registry that still lists live bindings must not pass silently."""
        self.write_adr("0042-original-decision.md")
        self.write("core/example.c", "/* ADR-0042. */\n")
        self.registry(extra={"live": {}})
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("derived from the tree", result.stdout)

    def test_the_old_schema_is_refused(self) -> None:
        self.write("core/example.c", "/* nothing */\n")
        self.registry()
        path = self.repo / "source-adr-citations.json"
        body = json.loads(path.read_text(encoding="utf-8"))
        body["schema_version"] = 1
        path.write_text(json.dumps(body), encoding="utf-8")
        self.run_git("add", ".")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("schema_version", result.stdout)

    def test_a_missing_number_names_what_to_do(self) -> None:
        self.write("core/example.c", "/* ADR-0099. */\n")
        self.registry()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no ADR file and no retirement record", result.stdout)

    def test_two_pull_requests_citing_different_numbers_do_not_share_a_line(self) -> None:
        """The registry bytes are the same whichever citations a change adds."""
        self.write_adr("0042-original-decision.md")
        self.write_adr("0041-other-decision.md")
        self.write("core/a.c", "/* ADR-0042. */\n")
        self.write("core/b.c", "/* ADR-0041. */\n")
        self.registry()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout)
        registry = json.loads((self.repo / "source-adr-citations.json").read_text(encoding="utf-8"))
        self.assertEqual(set(registry), {"schema_version", "retired", "fixtures"})

    def test_fixture_git_discards_inherited_repository_environment(self) -> None:
        """Prove GIT_DIR and Git environment leaks do not corrupt the check.

        Guards scripts/ci/check-source-adr-citations.py from inherited Git environment.
        """
        self.write_adr("0042-original-decision.md")
        self.write("core/example.c", "/* Kept for ADR-0042. */\n")
        self.registry()
        with tempfile.TemporaryDirectory() as caller_tmp:
            caller = Path(caller_tmp)
            clean_env = {
                key: value for key, value in os.environ.items() if not key.startswith("GIT_")
            }
            clean_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
            subprocess.run(  # noqa: S603 -- fixed Git binary and disposable caller fixture
                [GIT, "-c", "core.hooksPath=/dev/null", "init", "-q", str(caller)],
                check=True,
                env=clean_env,
                timeout=GIT_TIMEOUT_S,
            )
            (caller / "caller.txt").write_text("caller state\n", encoding="utf-8")
            subprocess.run(  # noqa: S603 -- fixed Git binary and disposable caller fixture
                [GIT, "-c", "core.hooksPath=/dev/null", "add", "caller.txt"],
                check=True,
                cwd=caller,
                env=clean_env,
                timeout=GIT_TIMEOUT_S,
            )
            caller_index = caller / ".git/index"
            caller_config = caller / ".git/config"
            index_before = caller_index.read_bytes()
            config_before = caller_config.read_bytes()

            self.write("isolated.txt", "fixture state\n")
            poison = {
                "GIT_DIR": str(caller / ".git"),
                "GIT_INDEX_FILE": str(caller_index),
                "GIT_PREFIX": "foreign-prefix/",
                "GIT_WORK_TREE": str(caller),
            }
            with patch.dict(os.environ, poison, clear=False):
                self.run_git("config", "fixture.poison-probe", "owned")
                self.run_git("add", "isolated.txt")
                result = self.run_checker()

            self.assertEqual(caller_index.read_bytes(), index_before)
            self.assertEqual(caller_config.read_bytes(), config_before)
            self.assertEqual(
                self.run_git("ls-files", "--error-unmatch", "isolated.txt"), "isolated.txt"
            )
            self.assertEqual(self.run_git("config", "--get", "fixture.poison-probe"), "owned")
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_write_registry_has_no_crlf(self) -> None:
        self.write_adr("0042-original-decision.md")
        self.write("core/example.c", "/* Kept for ADR-0042. */\n")
        self.registry()
        registry_file = self.repo / "source-adr-citations.json"

        # Pre-seed registry with CRLF and non-canonical content
        crlf_content = (
            b'{\r\n  "schema_version": 2,\r\n  "retired": {},\r\n  "fixtures": {}\r\n}\r\n'
        )
        registry_file.write_bytes(crlf_content)
        self.assertIn(b"\r\n", registry_file.read_bytes(), "precondition: file must contain CRLF")

        expected_canonical = (
            b"{\n" b'  "fixtures": {},\n' b'  "retired": {},\n' b'  "schema_version": 2\n' b"}\n"
        )

        checker_mod = load_checker()

        real_named_temp = tempfile.NamedTemporaryFile

        def windows_named_temp(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("mode", "w").startswith("w") and "b" not in kwargs.get("mode", "w"):
                if "newline" not in kwargs or kwargs["newline"] is None:
                    kwargs["newline"] = "\r\n"
            return real_named_temp(*args, **kwargs)

        with (
            patch.dict(os.environ, fixture_git_env(), clear=True),
            patch("tempfile.NamedTemporaryFile", side_effect=windows_named_temp),
        ):
            rc = checker_mod.main(
                [
                    "--root",
                    str(self.repo),
                    "--registry",
                    str(registry_file),
                    "--write",
                ]
            )
        self.assertEqual(rc, 0)
        data = registry_file.read_bytes()
        self.assertEqual(data, expected_canonical, "written registry must match canonical bytes")
        self.assertNotIn(b"\r\n", data, "written registry must not contain CRLF")
        self.assertIn(b"\n", data, "written registry must contain LF")

        # Verify subprocess invocation with --write rewrites CRLF
        registry_file.write_bytes(crlf_content)
        self.assertIn(b"\r\n", registry_file.read_bytes())
        result = self.run_checker("--write")
        self.assertEqual(result.returncode, 0, result.stdout)
        data_sub = registry_file.read_bytes()
        self.assertEqual(data_sub, expected_canonical)
        self.assertNotIn(b"\r\n", data_sub)

    def test_failed_write_cleans_up_temporary_file(self) -> None:
        self.write_adr("0042-original-decision.md")
        self.write("core/example.c", "/* Kept for ADR-0042. */\n")
        self.registry()
        registry_file = self.repo / "source-adr-citations.json"

        checker_mod = load_checker()

        def failing_replace(*args: Any, **kwargs: Any) -> Any:
            raise OSError("simulated disk error during atomic replace")

        with patch.object(Path, "replace", side_effect=failing_replace):
            with self.assertRaises(OSError):
                checker_mod.atomic_write_json(registry_file, {"schema_version": 2})

        temp_files = list(self.repo.glob(f".{registry_file.name}.*"))
        self.assertEqual(temp_files, [], "failed write must not leave temporary files")

    def test_write_refuses_concurrent_modification(self) -> None:
        self.write_adr("0042-original-decision.md")
        self.write("core/example.c", "/* Kept for ADR-0042. */\n")
        self.registry()
        registry_file = self.repo / "source-adr-citations.json"

        checker_mod = load_checker()

        original_atomic_write = checker_mod.atomic_write_json

        def concurrent_atomic_write(path: Path, value: dict[str, Any], **kwargs: Any) -> None:
            concurrent_data = (
                b"{\n"
                b'  "fixtures": {},\n'
                b'  "retired": {},\n'
                b'  "schema_version": 2,\n'
                b'  "concurrent_edit": true\n'
                b"}\n"
            )
            path.write_bytes(concurrent_data)
            original_atomic_write(path, value, **kwargs)

        with (
            patch.dict(os.environ, fixture_git_env(), clear=True),
            patch.object(checker_mod, "atomic_write_json", side_effect=concurrent_atomic_write),
        ):
            with self.assertRaises(checker_mod.GateError) as ctx:
                checker_mod.check(self.repo, registry_file, write=True)

        self.assertIn("concurrently", str(ctx.exception))
        content = registry_file.read_text(encoding="utf-8")
        self.assertIn("concurrent_edit", content)

    def test_repository_registry_is_current(self) -> None:
        """Prove real repository tree matches source-adr-citations.json.

        ADR-2200: validates that the real repository tree matches without drift.
        """
        result = run_command(
            [PYTHON, str(CHECKER), "--root", str(ROOT)],
            allowed_executables=(PYTHON,),
            env=fixture_git_env(),
            text=True,
            capture_output=True,
            stderr_to_stdout=True,
            check=False,
            timeout_seconds=SCRIPT_TIMEOUT_S,
        )
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
