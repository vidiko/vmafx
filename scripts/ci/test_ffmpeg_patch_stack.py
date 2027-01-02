"""Exercise real Git replay, release selection and failure preservation."""

# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

import errno
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import ffmpeg_shared_series_fixture as shared_series
from scripts.lib.safe_subprocess import CommandResult, TextCommandResult
from scripts.lib.safe_subprocess import run as run_command
from scripts.lib.scratch_program import remove_file, remove_tree, walk_tree
from scripts.lib.test_scratch_program import windows_rmtree

SPEC = importlib.util.spec_from_file_location(
    "patch_stack", Path(__file__).with_name("ffmpeg_patch_stack.py")
)
assert SPEC and SPEC.loader
STACK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STACK)

MAINTENANCE_SETTINGS = (
    "gc.auto=0",
    "gc.autoDetach=false",
    "maintenance.auto=false",
    "maintenance.autoDetach=false",
)
_MAX_FIXTURE_ENTRIES = 128
REPLAY_TEXT_SETTINGS = ("core.autocrlf=false", "core.eol=lf")


def remove_fixture_objects(objects: Path) -> None:
    for entry in walk_tree(objects, _MAX_FIXTURE_ENTRIES):
        if entry.is_symlink() or entry.is_junction() or entry.is_file(follow_symlinks=False):
            remove_file(Path(entry.path))


class FixtureObjectRemoval(unittest.TestCase):
    def setUp(self) -> None:
        self.objects = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pack = self.objects / "pack"
        self.pack.mkdir()
        for index in range(_MAX_FIXTURE_ENTRIES - 1):
            (self.pack / str(index)).touch()

    def test_removes_files_at_entry_limit(self) -> None:
        remove_fixture_objects(self.objects)
        self.assertIsNone(next(self.pack.iterdir(), None))

    def test_linked_objects_root_preserves_target(self) -> None:
        link = Path(self.enterContext(tempfile.TemporaryDirectory())) / "objects"
        try:
            link.symlink_to(self.objects, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"cannot create a directory symlink: {error}")
        with self.assertRaisesRegex(OSError, "refusing to walk linked root"):
            remove_fixture_objects(link)
        self.assertTrue((self.pack / "0").is_file())

    def test_rejects_one_entry_over_limit(self) -> None:
        (self.objects / "extra").touch()
        with (
            patch(f"{__name__}.remove_file") as remove,
            self.assertRaisesRegex(OSError, rf"exceeds {_MAX_FIXTURE_ENTRIES} entries$"),
        ):
            remove_fixture_objects(self.objects)
        remove.assert_not_called()

    def test_bounds_scandir_consumption(self) -> None:
        pulled = 0

        def entries() -> Iterator[Mock]:
            nonlocal pulled
            for index in range(_MAX_FIXTURE_ENTRIES + 50):
                entry = Mock(spec=os.DirEntry)
                entry.name = str(index)
                entry.path = str(self.objects / entry.name)
                entry.is_symlink.return_value = False
                entry.is_junction.return_value = False
                entry.is_dir.return_value = False
                entry.is_file.return_value = True
                pulled += 1
                yield entry

        with (
            patch.object(os, "scandir", side_effect=lambda path: nullcontext(entries())),
            patch(f"{__name__}.remove_file") as remove,
            self.assertRaisesRegex(OSError, rf"exceeds {_MAX_FIXTURE_ENTRIES} entries$"),
        ):
            remove_fixture_objects(self.objects)
        self.assertLessEqual(pulled, _MAX_FIXTURE_ENTRIES + 1)
        remove.assert_not_called()


class ReleaseSelection(unittest.TestCase):
    def test_only_stable_tags_and_numeric_order(self) -> None:
        refs = "\n".join(
            f"{'a' * 40}\trefs/tags/{tag}"
            for tag in ("n9.0.1", "n9.9", "n10.0", "n11.0-dev", "n12.0-rc1", "snapshot", "master")
        )
        self.assertEqual(STACK.latest_release(refs), "n10.0")
        for tag in ("master", "n9.1-dev", "n9.1rc1", "n9.1-rc1", "1234567", "n9.1.0^{}"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                STACK.stable_version(tag)


class LiteralReplacements(unittest.TestCase):
    def test_mirror_preserves_windows_remote(self) -> None:
        remote = r"C:\Users\runner\1\ffmpeg.git"
        original = "# build\nARG FFMPEG_TAG=n9.0\nARG FFMPEG_REMOTE=old.git\nFROM build\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for name in STACK.MIRRORS:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(original.encode())
            expected = original.replace("old.git", remote).encode()
            self.assertEqual(
                STACK.mirrors(repo, remote, "n9.0"),
                {repo / name: expected for name in STACK.MIRRORS},
            )

    def test_pinned_config_preserves_tag(self) -> None:
        tag = r"n9.0\Users\1"
        original = '# pins\nFFMPEG_TAG="old-tag"\nFFMPEG_COMMIT="abc"\n# end\n'
        self.assertEqual(
            STACK.pinned_config(original, tag, "abc"), original.replace("old-tag", tag)
        )

    def test_pinned_config_preserves_commit(self) -> None:
        commit = r"abc\1\Users"
        original = '# pins\nFFMPEG_TAG="n9.0"\nFFMPEG_COMMIT="old-commit"\n# end\n'
        self.assertEqual(
            STACK.pinned_config(original, "n9.0", commit), original.replace("old-commit", commit)
        )

    def test_readme_claim_preserves_shared_series(self) -> None:
        series = r"fixes\Users\1"
        receipt = {
            "tag": "n9.0",
            "patch_count": 2,
            "shared_series": series,
            "shared_patch_count": 1,
            "upstream_commit": "a" * 40,
            "patched_tree": "b" * 40,
        }
        original = (
            "# Replay\n\n"
            "> `n9.0` checkout (cumulative `git am --3way`), NOT a per-patch\n"
            "> `git apply --check`. The latter rejects `0002+` because they\n"
            "> reference cumulative-state hunks that don't exist in pristine `n9.0`.\n"
            "> The 1 patches of the shared fix series `old-series` and the 2\n"
            "> patches here replay cumulatively on upstream commit\n"
            f"> `{receipt['upstream_commit']}`; the resulting tree is\n"
            f"> `{receipt['patched_tree']}`\n\nEnd.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            path = repo / "ffmpeg-patches/README.md"
            path.parent.mkdir()
            path.write_bytes(original.encode())
            expected = original.replace("old-series", series).encode()
            self.assertEqual(STACK.readme_claim(repo, receipt), {path: expected})


class BashInputsLineEndings(unittest.TestCase):
    def test_shared_series_inputs_check_out_with_lf(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        paths = [STACK.SHARED_SERIES_SCRIPT.relative_to(repo).as_posix(), "build-config.env"]
        git = shutil.which("git")
        assert git is not None
        result = run_command(
            [git, "-C", str(repo), "check-attr", "eol", "--", *paths],
            allowed_executables={git},
            # The caller's GIT_DIR or GIT_WORK_TREE would point git at another repository.
            env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=30,
        )
        self.assertEqual(result.stdout.splitlines(), [f"{path}: eol: lf" for path in paths])


class BashSelection(unittest.TestCase):
    """WSL's System32/WindowsApps bash stubs cannot run the series script."""

    def test_skips_wsl_stubs_and_picks_posix_bash(self) -> None:
        self.assertEqual(
            STACK.select_bash(
                [r"C:\Windows\System32\bash.exe", r"C:\Program Files\Git\bin\bash.exe"]
            ),
            r"C:\Program Files\Git\bin\bash.exe",
        )

    def test_all_wsl_candidates_are_refused(self) -> None:
        self.assertIsNone(
            STACK.select_bash([r"C:\Windows\System32\bash.exe", r"C:\store\WindowsApps\bash.exe"])
        )

    def test_case_insensitive_stub_detection(self) -> None:
        self.assertIsNone(STACK.select_bash([r"C:\WINDOWS\SYSTEM32\bash.exe"]))


class PosixBashOnWindows(unittest.TestCase):
    """The Windows branch must resolve a real bash.exe without calling shutil.which."""

    def test_uses_first_bash_exe_on_path(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bin_dir = root / "bin"
        bin_dir.mkdir()
        candidate = bin_dir / "bash.exe"
        candidate.write_text("#!/bin/sh\n", encoding="utf-8")
        with (
            patch.object(sys, "platform", "win32"),
            patch.dict(
                os.environ,
                {
                    "PATH": str(bin_dir),
                    "ProgramFiles": "",
                    "ProgramFiles(x86)": "",
                    "LocalAppData": "",
                },
            ),
        ):
            self.assertEqual(STACK.posix_bash(), str(candidate.resolve(strict=True)))

    def test_falls_back_to_program_files_git_bash(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        program_files = root / "ProgramFiles"
        candidate = program_files / "Git" / "usr" / "bin" / "bash.exe"
        candidate.parent.mkdir(parents=True)
        candidate.write_text("#!/bin/sh\n", encoding="utf-8")
        with (
            patch.object(sys, "platform", "win32"),
            patch.dict(
                os.environ,
                {
                    "PATH": "",
                    "ProgramFiles": str(program_files),
                    "ProgramFiles(x86)": "",
                    "LocalAppData": "",
                },
            ),
        ):
            self.assertEqual(STACK.posix_bash(), str(candidate.resolve(strict=True)))

    def test_falls_back_to_local_appdata_programs_git_bash(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        local_app_data = root / "LocalAppData"
        candidate = local_app_data / "Programs" / "Git" / "bin" / "bash.exe"
        candidate.parent.mkdir(parents=True)
        candidate.write_text("#!/bin/sh\n", encoding="utf-8")
        with (
            patch.object(sys, "platform", "win32"),
            patch.dict(
                os.environ,
                {
                    "PATH": "",
                    "ProgramFiles": "",
                    "ProgramFiles(x86)": "",
                    "LocalAppData": str(local_app_data),
                },
            ),
        ):
            self.assertEqual(STACK.posix_bash(), str(candidate.resolve(strict=True)))


class ReceiptPathSeparators(unittest.TestCase):
    """The receipt's changed list is platform-stable POSIX paths."""

    def test_changed_receipt_uses_posix_separators(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = root / "repo"
        path = repo / "ffmpeg-patches" / "README.md"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"old\n")
        receipt: dict[str, object] = {}
        with (
            patch.object(
                Path,
                "relative_to",
                return_value=PureWindowsPath("ffmpeg-patches/README.md"),
            ),
            self.assertRaisesRegex(ValueError, "drift"),
        ):
            STACK.settle_updates(repo, {path: b"new\n"}, False, receipt)
        self.assertEqual(receipt["changed"], ["ffmpeg-patches/README.md"])


class SharedSeriesTimeoutDerivation(unittest.TestCase):
    """Verify shared-series wrapper timeout derivation in ffmpeg_patch_stack.py."""

    def test_shared_series_timeout_derivation(self) -> None:
        """Plant unset, standard S=120, extreme S=999999, and invalid values and assert expected timeout."""
        n = STACK.SHARED_SERIES_MAX_DOWNLOADS
        default_timeout = max(600, n * 2 * STACK.SHARED_SERIES_DEFAULT_DOWNLOAD_SECONDS + 120)
        self.assertEqual(STACK.shared_series_timeout_seconds({}), default_timeout)
        self.assertEqual(
            STACK.shared_series_timeout_seconds({"FFMPEG_FIX_SERIES_DOWNLOAD_SECONDS": ""}),
            default_timeout,
        )
        self.assertEqual(
            STACK.shared_series_timeout_seconds({"FFMPEG_FIX_SERIES_DOWNLOAD_SECONDS": "120"}),
            max(600, n * 2 * 120 + 120),
        )
        self.assertEqual(
            STACK.shared_series_timeout_seconds({"FFMPEG_FIX_SERIES_DOWNLOAD_SECONDS": "999999"}),
            max(600, n * 2 * 999999 + 120),
        )
        for invalid in ("0", "abc", "-1", "1e3", "1000000"):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    STACK.shared_series_timeout_seconds(
                        {"FFMPEG_FIX_SERIES_DOWNLOAD_SECONDS": invalid}
                    ),
                    600,
                )

    def test_shared_series_script_download_seconds_drift_guard(self) -> None:
        """Assert ffmpeg-shared-series.sh DOWNLOAD_SECONDS matches SHARED_SERIES_DEFAULT_DOWNLOAD_SECONDS."""
        match = re.search(
            r"^DOWNLOAD_SECONDS=(\d+)$",
            STACK.SHARED_SERIES_SCRIPT.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(int(match.group(1)), STACK.SHARED_SERIES_DEFAULT_DOWNLOAD_SECONDS)


class FailingCheckoutCleanup(tempfile.TemporaryDirectory[str]):
    """Inject a directory removal error while still freeing the test checkout."""

    def cleanup(self) -> None:
        """Raise the error observed when a background writer races the removal."""
        super().cleanup()
        raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), self.name)


class SourceCacheReset(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.replay = Mock(spec=STACK.Replay)
        self.cache = STACK.SourceCache(self.replay, root, "local-fixture")

    def test_reset_creates_a_missing_cache(self) -> None:
        """Positive: first use creates the parent and initializes source.git."""
        self.replay.run_git.side_effect = lambda *args: self.cache.repo.mkdir()
        self.assertFalse(self.cache.repo.exists())
        self.cache.reset()
        self.replay.run_git.assert_called_once_with(
            ["-C", str(self.cache.repo.parent)], "init", "--quiet", "--bare", "source.git"
        )
        self.assertTrue(self.cache.repo.is_dir())

    def test_reset_propagates_child_refusal_after_failed_retry(self) -> None:
        self.cache.repo.mkdir(parents=True)
        child = self.cache.repo / "object"
        child.touch()
        child.chmod(0o444)
        refused = PermissionError(errno.EACCES, "unlink refused", str(child))
        with (
            windows_rmtree(),
            patch("scripts.lib.scratch_program._RETRY_READ_ONLY", True),
            patch("os.unlink", side_effect=refused),
            patch(
                "scripts.lib.scratch_program._chmod",
                side_effect=FileNotFoundError("missing object"),
            ),
            self.assertRaises(PermissionError) as exc,
        ):
            self.cache.reset()
        self.assertIs(exc.exception, refused)
        self.assertEqual(exc.exception.filename, str(child))
        self.assertIn("missing object", refused.__notes__[0])
        self.replay.run_git.assert_not_called()

    def test_reset_rejects_missing_root_error_for_existing_cache(self) -> None:
        self.cache.repo.mkdir(parents=True)
        missing = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(self.cache.repo))
        with (
            patch.object(STACK, "remove_tree", side_effect=missing),
            self.assertRaises(FileNotFoundError) as exc,
        ):
            self.cache.reset()
        self.assertIs(exc.exception, missing)
        self.replay.run_git.assert_not_called()

    def test_reset_propagates_missing_child_when_root_is_absent(self) -> None:
        self.assertFalse(self.cache.repo.exists())
        child = self.cache.repo / "obj"
        missing = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(child))
        with (
            patch.object(STACK, "remove_tree", side_effect=missing),
            self.assertRaises(FileNotFoundError) as exc,
        ):
            self.cache.reset()
        self.assertIs(exc.exception, missing)
        self.replay.run_git.assert_not_called()

    def test_reset_propagates_removal_errors_before_init(self) -> None:
        """Negative: failed removal of an existing cache stops initialization."""
        self.cache.repo.mkdir(parents=True)
        for error in (
            OSError(errno.EBUSY, os.strerror(errno.EBUSY), str(self.cache.repo)),
            FileNotFoundError(
                errno.ENOENT, os.strerror(errno.ENOENT), str(self.cache.repo / "obj")
            ),
        ):
            with self.subTest(error=error), patch.object(STACK, "remove_tree", side_effect=error):
                with self.assertRaises(OSError) as exc:
                    self.cache.reset()
                self.assertIs(exc.exception, error)
                self.replay.run_git.assert_not_called()


FIXTURE_GIT_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@localhost",
)


def fixture_git(
    path: Path,
    *args: str,
    check: bool = True,
    text: bool = True,
    assert_not_none: str,
) -> CommandResult:
    """Fixture Git in the replay's isolated environment (LC_ALL=C, no user config).

    One runner for the three former copies (issue #3675 review): every fixture
    Git call takes its environment from `isolated_git_environment()`, which
    pins LC_ALL=C so Git's messages stay locale-independent, plus the four
    fixture-owned -c pairs.
    """
    environment = STACK.isolated_git_environment()
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return run_command(
        [assert_not_none, *FIXTURE_GIT_CONFIG, "-C", str(path), *args],
        allowed_executables=(assert_not_none,),
        capture_output=True,
        text=text,
        env=environment,
        check=check,
        timeout_seconds=60,
    )


class UpstreamBlobLineEndings(unittest.TestCase):
    """`git am --3way` matches patch context against the replay blobs (issue #3675).

    mailsplit strips the CR from every CRLF line of a patch before the apply
    machinery sees it. Against blobs that themselves carry CRLF the stripped
    context lines match nothing and the replay fails with "patch does not
    apply"; against LF blobs the same patch applies. The fixture upstream must
    therefore store LF blobs on every platform (RealReplay.write_lf), and no
    core.autocrlf setting can help either side: the replay and the fixture Git
    environments strip every configuration source.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def git(self, path: Path, *args: str, check: bool = True) -> TextCommandResult:
        """Fixture Git with isolated configuration; text capture strips CR."""
        git = shutil.which("git")
        self.assertIsNotNone(git)
        assert git is not None
        result = fixture_git(path, *args, check=check, text=True, assert_not_none=git)
        assert isinstance(result, TextCommandResult)
        return result

    def replay_am(self, blob: bytes) -> tuple[bool, str]:
        """Apply a CR-free patch to an upstream whose sample blob is *blob*."""
        scenario = self.root / ("lf" if b"\r" not in blob else "crlf")
        upstream = scenario / "upstream"
        upstream.mkdir(parents=True)
        self.git(upstream, "init", "-q")
        (upstream / "sample").write_bytes(blob)
        self.git(upstream, "add", "sample")
        self.git(upstream, "commit", "-qm", "base")
        self.git(upstream, "tag", "n9.0.1")
        (upstream / "sample").write_bytes(blob.replace(b"before", b"patched"))
        self.git(upstream, "commit", "-qam", "add integration")
        # mailsplit hands the apply machinery CR-free lines; the patch file on
        # disk mirrors that with LF bytes whatever the platform writes.
        patch = self.git(upstream, "format-patch", "-1", "--stdout").stdout
        patch_file = scenario / "0001-integration.patch"
        patch_file.write_bytes(patch.replace("\r\n", "\n").encode("utf-8"))
        base = self.git(upstream, "rev-parse", "n9.0.1^{commit}").stdout.strip()
        checkout = scenario / "replay"
        checkout.mkdir()
        self.git(checkout, "init", "-q")
        self.git(
            checkout,
            "fetch",
            "--no-tags",
            "--depth=1",
            "--end-of-options",
            str(upstream),
            "refs/tags/n9.0.1",
        )
        rev = self.git(checkout, "rev-parse", "FETCH_HEAD^{commit}").stdout.strip()
        self.assertEqual(rev, base)
        self.git(checkout, "switch", "--quiet", "--detach", rev)
        result = self.git(checkout, "am", "--3way", str(patch_file), check=False)
        self.assertIsNotNone(result.stderr)
        return result.returncode == 0, result.stderr

    def test_crlf_blobs_conflict_and_lf_blobs_apply(self) -> None:
        """The Windows replay failure is the CRLF fixture blob, not the patch file."""
        applied, conflict = self.replay_am(b"before\r\n")
        self.assertFalse(applied)
        self.assertIn("patch does not apply", conflict)
        applied, _ = self.replay_am(b"before\n")
        self.assertTrue(applied)


class RealReplay(unittest.TestCase):
    def git(self, path: Path, *args: str) -> str:
        """Fixture Git in the replay's isolated environment (LC_ALL=C)."""
        git = shutil.which("git")
        self.assertIsNotNone(git)
        assert git is not None
        result = fixture_git(path, *args, check=True, text=True, assert_not_none=git)
        assert isinstance(result.stdout, str)
        return result.stdout

    def write_lf(self, path: Path, content: str) -> None:
        """Write fixture text with LF endings on every platform (issue #3675).

        The fixture upstream stands in for the real FFmpeg remote, whose blobs
        are LF. A Windows text-mode write would store CRLF in the fixture
        blobs, and `git am --3way` then conflicts: mailsplit strips the CR from
        the patch's context lines, which no longer match the CRLF bytes the
        checkout records in its index ("patch does not apply").
        """
        path.write_text(content, newline="\n")

    def git_bytes(self, path: Path, *args: str) -> bytes:
        """Run fixture Git and capture raw bytes (text capture would strip CR)."""
        git = shutil.which("git")
        self.assertIsNotNone(git)
        assert git is not None
        result = fixture_git(path, *args, check=True, text=False, assert_not_none=git)
        assert isinstance(result.stdout, bytes)
        return result.stdout

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.upstream = self.root / "upstream"
        self.upstream.mkdir()
        self.git(self.upstream, "init", "-q")
        self.write_lf(self.upstream / "sample", "before\n")
        self.git(self.upstream, "add", "sample")
        self.git(self.upstream, "commit", "-qm", "base")
        self.git(self.upstream, "tag", "n9.0.1")
        self.write_lf(self.upstream / "sample", "patched\n")
        self.git(self.upstream, "commit", "-qam", "add integration")
        series_patch = self.git(self.upstream, "format-patch", "-1", "--stdout")
        self.repo = self.root / "repo"
        (self.repo / "ffmpeg-patches").mkdir(parents=True)
        # The refresh lock and journal live in the checkout's Git directory.
        self.git(self.repo, "init", "-q")
        self.patch = self.repo / "ffmpeg-patches/0001-integration.patch"
        # The script's canonical patch files are LF bytes (issue #3675).
        self.write_lf(self.patch, series_patch)
        (self.repo / "ffmpeg-patches/series.txt").write_text(
            "# Full stack\n0001-integration.patch\n"
        )
        self.pin = self.git(self.upstream, "rev-parse", "n9.0.1^{commit}").strip()
        self.head = self.git(self.upstream, "rev-parse", "HEAD").strip()
        (self.repo / "build-config.env").write_text(
            f'FFMPEG_REMOTE="{self.upstream}"\nFFMPEG_TAG="n9.0.1"\nFFMPEG_COMMIT="{self.pin}"\n'
        )
        # The source cache lives under the user cache dir: keep every test off the real one.
        self.cache_home = self.root / "cache-home"
        environment = patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)})
        environment.start()
        self.addCleanup(environment.stop)
        for name in STACK.MIRRORS:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"ARG FFMPEG_TAG=n9.0.1\nARG FFMPEG_REMOTE={self.upstream}\n")
        self.readme = self.repo / "ffmpeg-patches/README.md"
        self.readme.write_text(
            "> `n9.0.2` checkout (cumulative `git am --3way`), NOT a per-patch\n"
            "> `git apply --check`. The latter rejects `0002+` because they\n"
            "> reference cumulative-state hunks that don't exist in pristine `n9.0.2`.\n"
            "> The 1 patches here replay cumulatively on upstream commit\n"
            f"> `{self.pin}`; the resulting tree is\n"
            "> `0000000000000000000000000000000000000000`\n"
        )
        self.output = self.root / "report"

    def cache_repos(self) -> list[Path]:
        return sorted(self.cache_home.glob("vmafx/ffmpeg-patch-stack/*/source.git"))

    def test_fixture_upstream_blobs_and_patch_are_lf(self) -> None:
        """The fixture must store LF blobs on Windows too, or `git am` conflicts (issue #3675)."""
        self.assertNotIn(
            b"\r", self.git_bytes(self.upstream, "cat-file", "blob", f"{self.pin}:sample")
        )
        self.assertNotIn(b"\r", self.git_bytes(self.upstream, "cat-file", "blob", "HEAD:sample"))
        self.assertNotIn(b"\r", self.patch.read_bytes())

    def contents(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.repo)): path.read_bytes()
            for path in self.repo.rglob("*")
            if path.is_file()
        }

    def test_refresh_is_replayable_and_idempotent(self) -> None:
        with self.assertRaisesRegex(ValueError, "drift"):
            STACK.maintain(self.repo, self.output, False, False)
        result = STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(result["patch_count"], 1)
        before = self.contents()
        checked = STACK.maintain(self.repo, self.output, False, False)
        self.assertEqual(checked["changed"], [])
        STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(self.contents(), before)

    def test_keep_tree_copies_the_patched_sources_without_git(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        kept = self.root / "kept"
        result = STACK.maintain(self.repo, self.output, False, False, keep_tree=kept)
        self.assertEqual(result["kept_tree"], str(kept))
        self.assertEqual((kept / "sample").read_text(), "patched\n")
        self.assertFalse((kept / ".git").exists())

    def test_keep_tree_refuses_an_existing_destination(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        kept = self.root / "kept"
        kept.mkdir()
        (kept / "stale").write_text("old\n")
        with self.assertRaisesRegex(ValueError, "destination exists"):
            STACK.maintain(self.repo, self.output, False, False, keep_tree=kept)
        self.assertEqual(sorted(path.name for path in kept.iterdir()), ["stale"])

    def test_source_file_is_the_patch_content(self) -> None:
        # RC4 WP9: ffmpeg-patches/src/ holds the source of a file a patch adds.
        sources = {"sample": "sample.c"}
        (self.repo / "ffmpeg-patches/src").mkdir()
        source = self.repo / "ffmpeg-patches/src/sample.c"
        source.write_text("patched\n")
        with patch.object(STACK, "SOURCES", sources):
            STACK.maintain(self.repo, self.output, True, False)
            self.assertEqual(STACK.maintain(self.repo, self.output, False, False)["changed"], [])
            source.write_text("edited in the source file\n")
            with self.assertRaisesRegex(ValueError, "drift"):
                STACK.maintain(self.repo, self.output, False, False)
            refreshed = STACK.maintain(self.repo, self.output, True, False)
            self.assertEqual(
                sorted(refreshed["changed"]),
                ["ffmpeg-patches/0001-integration.patch", "ffmpeg-patches/README.md"],
            )
            self.assertIn("+edited in the source file", self.patch.read_text())
            self.assertEqual(STACK.maintain(self.repo, self.output, False, False)["changed"], [])

    def test_source_file_without_a_patch_fails(self) -> None:
        (self.repo / "ffmpeg-patches/src").mkdir()
        (self.repo / "ffmpeg-patches/src/orphan.c").write_text("x\n")
        with (
            patch.object(STACK, "SOURCES", {"libavfilter/orphan.c": "orphan.c"}),
            self.assertRaisesRegex(ValueError, "no patch in series.txt adds libavfilter/orphan.c"),
        ):
            STACK.maintain(self.repo, self.output, False, False)

    def test_caller_global_config_cannot_change_canonical_patches(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        before = self.contents()
        hostile_home = self.root / "hostile-home"
        hostile_home.mkdir()
        (hostile_home / ".gitconfig").write_text(
            "[format]\nsubjectPrefix = WRONG\nthread = deep\nsignOff = true\n"
            "[core]\nautocrlf = true\n[commit]\ngpgSign = true\n"
        )
        with patch.dict(os.environ, {"HOME": str(hostile_home)}):
            checked = STACK.maintain(self.repo, self.output, False, False)
        self.assertEqual(checked["changed"], [])
        self.assertEqual(self.contents(), before)

    def test_invalid_configuration_retains_failure_receipt(self) -> None:
        (self.repo / "build-config.env").write_text('FFMPEG_TAG="master"\n')
        with self.assertRaises(KeyError):
            STACK.maintain(self.repo, self.output, False, False)
        self.assertEqual(json.loads((self.output / "receipt.json").read_text())["status"], "failed")

    def test_latest_release_rebases_and_updates_all_mirrors(self) -> None:
        self.git(self.upstream, "switch", "--detach", "n9.0.1")
        self.write_lf(self.upstream / "other", "new release\n")
        self.git(self.upstream, "add", "other")
        self.git(self.upstream, "commit", "-qm", "release")
        self.git(self.upstream, "tag", "n9.1")
        self.git(self.upstream, "tag", "n10.0-dev")
        result = STACK.maintain(self.repo, self.output, True, True)
        self.assertEqual(result["tag"], "n9.1")
        for name in STACK.MIRRORS:
            self.assertIn("ARG FFMPEG_TAG=n9.1\n", (self.repo / name).read_text())
        config = (self.repo / "build-config.env").read_text()
        self.assertIn('FFMPEG_TAG="n9.1"', config)
        self.assertIn(f'FFMPEG_COMMIT="{result["upstream_commit"]}"', config)
        self.assertNotIn(self.pin, config)
        self.assertEqual(result["target_source"], "fetched (unpinned)")
        STACK.maintain(self.repo, self.output, False, False)

    def tag_conflicting_release(self) -> None:
        """Create a stable release that changes the same line as the integration patch."""
        self.git(self.upstream, "switch", "--detach", "n9.0.1")
        self.write_lf(self.upstream / "sample", "incompatible upstream\n")
        self.git(self.upstream, "commit", "-qam", "release")
        self.git(self.upstream, "tag", "n9.1")

    def test_conflicting_release_preserves_every_input(self) -> None:
        self.tag_conflicting_release()
        before = self.contents()
        with self.assertRaises(RuntimeError):
            STACK.maintain(self.repo, self.output, True, True)
        self.assertEqual(self.contents(), before)
        self.assertEqual(json.loads((self.output / "receipt.json").read_text())["status"], "failed")
        self.assertIn("CONFLICT", (self.output / "replay.log").read_text())

    def run_refresh_cli(self, *options: str) -> tuple[int, str]:
        """Run the CLI against the fixture repository and capture its diagnostics."""
        stdout = StringIO()
        with (
            patch.object(STACK, "__file__", str(self.repo / "scripts/ci/x.py")),
            patch.object(sys, "argv", ["ffmpeg_patch_stack.py", "--refresh", *options]),
            redirect_stdout(stdout),
        ):
            return STACK.main(), stdout.getvalue()

    def test_rebase_error_survives_checkout_cleanup_failure(self) -> None:
        """Keep the real Git conflict first in the receipt and CLI diagnostics."""
        self.tag_conflicting_release()
        with patch.object(STACK.tempfile, "TemporaryDirectory", FailingCheckoutCleanup):
            code, stdout = self.run_refresh_cli("--latest", "--output-dir", str(self.output))
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual(code, 1)
        self.assertEqual(receipt["status"], "failed")
        self.assertIn("git rebase failed", receipt["error"])
        self.assertIn("CONFLICT", (self.output / "replay.log").read_text())
        self.assertIn(f"[Errno {errno.ENOTEMPTY}]", receipt["cleanup_error"])
        self.assertTrue(stdout.startswith("FFmpeg patch stack FAILED: git rebase failed"))
        self.assertIn(f"\nCheckout cleanup failed: {receipt['cleanup_error']}\n", stdout)

    def test_checkout_cleanup_failure_alone_fails_refresh(self) -> None:
        """Fail when replay succeeds but its temporary checkout cannot be cleaned up."""
        before = self.contents()
        with (
            patch.object(STACK.tempfile, "TemporaryDirectory", FailingCheckoutCleanup),
            self.assertRaises(OSError) as raised,
        ):
            STACK.maintain(self.repo, self.output, True, False)
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual(raised.exception.errno, errno.ENOTEMPTY)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["error"], str(raised.exception))
        self.assertNotIn("cleanup_error", receipt)
        self.assertEqual(self.contents(), before)

    def test_receipt_write_error_preserves_replay_error(self) -> None:
        """Report the original conflict if the failure receipt cannot be written."""
        self.tag_conflicting_release()
        write_text = Path.write_text

        def fail_receipt_write(path: Path, data: str, **kwargs: str | None) -> int:
            if path == self.output / "receipt.json":
                raise PermissionError("injected receipt write failure")
            return write_text(path, data, **kwargs)

        with patch.object(Path, "write_text", autospec=True, side_effect=fail_receipt_write):
            code, stdout = self.run_refresh_cli("--latest", "--output-dir", str(self.output))
        self.assertEqual(code, 1)
        self.assertTrue(stdout.startswith("FFmpeg patch stack FAILED: git rebase failed"))
        self.assertIn("\nCould not write failure receipt: injected receipt write failure\n", stdout)

    def test_default_report_cleanup_failure_fails_refresh(self) -> None:
        """Recover a failure receipt when report deletion already removed the old one."""

        def fail_report_cleanup(path: Path, *, ignore_errors: bool = False) -> None:
            if not path.name.startswith("vmafx-ffmpeg-report-"):
                self.fail(f"unexpected cleanup path: {path}")
            (path / "receipt.json").unlink()
            raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), str(path))

        with (
            patch.object(STACK.tempfile, "tempdir", str(self.root)),
            patch.object(STACK, "shutil", wraps=shutil) as filesystem,
        ):
            filesystem.rmtree.side_effect = fail_report_cleanup
            code, stdout = self.run_refresh_cli()
        (report,) = self.root.glob("vmafx-ffmpeg-report-*")
        receipt = json.loads((report / "receipt.json").read_text())
        self.assertEqual(code, 1)
        self.assertEqual(receipt["status"], "failed")
        self.assertIn(f"[Errno {errno.ENOTEMPTY}]", receipt["error"])
        self.assertIn(f"FFmpeg patch stack FAILED: {receipt['error']}\n", stdout)
        self.assertIn(f"Diagnostics: {report}", stdout)

    def test_replay_prefix_pins_lf_text_and_disables_automatic_maintenance(self) -> None:
        """Keep replay on LF text and prevent automatic Git writers racing cleanup."""
        prefix = STACK.Replay(self.root / "checkout", self.output).prefix
        settings = [prefix[index + 1] for index, flag in enumerate(prefix) if flag == "-c"]
        self.assertCountEqual(
            [
                setting
                for setting in settings
                if setting.startswith(("gc.", "maintenance.", "core.autocrlf", "core.eol"))
            ],
            MAINTENANCE_SETTINGS + REPLAY_TEXT_SETTINGS,
        )

    def test_network_failure_is_failure_and_preserves_files(self) -> None:
        config = self.repo / "build-config.env"
        config.write_text(
            f'FFMPEG_REMOTE="{self.root / "missing"}"\nFFMPEG_TAG="n9.0.1"\nFFMPEG_COMMIT="{self.pin}"\n'
        )
        before = self.contents()
        with self.assertRaises(RuntimeError):
            STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(self.contents(), before)

    def test_second_run_uses_the_cache_without_the_network(self) -> None:
        first = STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(first["source"], "fetched into cache")
        self.assertEqual(len(self.cache_repos()), 1)
        moved = self.root / "upstream-offline"
        self.upstream.rename(moved)  # the configured remote no longer exists
        second = STACK.maintain(self.repo, self.output, False, False)
        self.assertEqual(second["source"], "cache hit")
        self.assertEqual(second["upstream_commit"], self.pin)
        self.assertEqual(second["changed"], [])

    def test_cache_origin_is_named_in_the_command_output(self) -> None:
        argv = ["ffmpeg_patch_stack.py", "--refresh", "--cache-dir", str(self.root / "c")]
        for expected in ("fetched into cache", "cache hit"):
            with (
                patch.object(STACK, "__file__", str(self.repo / "scripts/ci/x.py")),
                patch.object(STACK.sys, "argv", argv),
                patch("builtins.print") as printed,
            ):
                self.assertEqual(STACK.main(), 0)
            self.assertIn(f"source: {expected}", printed.call_args_list[0].args[0])

    def test_planted_wrong_commit_in_the_cache_fails_naming_both(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        (cache,) = self.cache_repos()
        self.git(cache, "fetch", "--depth=1", str(self.upstream), self.head)
        self.git(cache, "update-ref", "refs/vmafx/tags/n9.0.1", self.head)
        with self.assertRaises(ValueError) as caught:
            STACK.maintain(self.repo, self.output, False, False)
        self.assertIn(self.head, str(caught.exception))
        self.assertIn(self.pin, str(caught.exception))
        self.assertEqual(json.loads((self.output / "receipt.json").read_text())["status"], "failed")

    def test_tag_moved_upstream_fails_naming_both(self) -> None:
        self.git(self.upstream, "tag", "-f", "n9.0.1", self.head)
        with self.assertRaises(ValueError) as caught:
            STACK.maintain(self.repo, self.output, False, False)
        self.assertIn(self.head, str(caught.exception))
        self.assertIn(self.pin, str(caught.exception))
        # The wrong commit never became a cache entry.
        for cache in self.cache_repos():
            self.assertEqual(self.git(cache, "for-each-ref", "refs/vmafx/").strip(), "")

    def test_empty_or_corrupt_cache_is_refetched(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        (cache,) = self.cache_repos()
        remove_tree(cache)
        cache.mkdir()  # empty directory
        self.assertEqual(
            STACK.maintain(self.repo, self.output, False, False)["source"], "fetched into cache"
        )
        (cache / "HEAD").write_text("garbage\n")  # corrupt metadata
        remove_tree(cache / "objects")
        self.assertEqual(
            STACK.maintain(self.repo, self.output, False, False)["source"], "fetched into cache"
        )
        remove_fixture_objects(cache / "objects")  # ref kept, objects gone
        result = STACK.maintain(self.repo, self.output, False, False)
        self.assertIn("fetched into cache", result["source"])
        self.assertEqual(
            STACK.maintain(self.repo, self.output, False, False)["source"], "cache hit"
        )

    def test_missing_or_malformed_pin_is_rejected(self) -> None:
        config = self.repo / "build-config.env"
        text = config.read_text()
        config.write_text(text.replace(f'FFMPEG_COMMIT="{self.pin}"\n', ""))
        with self.assertRaises(KeyError):
            STACK.maintain(self.repo, self.output, False, False)
        config.write_text(text.replace(self.pin, "n9.0.1"))
        with self.assertRaisesRegex(ValueError, "FFMPEG_COMMIT"):
            STACK.maintain(self.repo, self.output, False, False)

    def test_concurrent_runs_share_one_cache(self) -> None:
        STACK.maintain(self.repo, self.root / "prime", True, False, self.root / "other-cache")

        def run(index: int) -> str:
            result = STACK.maintain(self.repo, self.root / f"report-{index}", False, False)
            return str(result["source"])

        with ThreadPoolExecutor(max_workers=4) as pool:
            sources = list(pool.map(run, range(4)))
        self.assertEqual(sources.count("fetched into cache"), 1)
        self.assertEqual(sources.count("cache hit"), 3)

    def test_hook_git_environment_cannot_redirect_replay(self) -> None:
        before = self.git(self.upstream, "rev-parse", "HEAD")
        index = (self.upstream / ".git/index").read_bytes()
        poisoned = {
            "GIT_DIR": str(self.upstream / ".git"),
            "GIT_WORK_TREE": str(self.upstream),
            "GIT_INDEX_FILE": str(self.upstream / ".git/index"),
            "GIT_COMMON_DIR": str(self.upstream / ".git"),
        }
        with patch.dict(os.environ, poisoned):
            STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(self.git(self.upstream, "rev-parse", "HEAD"), before)
        self.assertEqual((self.upstream / ".git/index").read_bytes(), index)
        self.assertEqual((self.upstream / "sample").read_text(), "patched\n")

    def test_replace_failure_restores_all_original_bytes(self) -> None:
        config = self.repo / "build-config.env"
        before = self.contents()
        actual_replace = os.replace
        calls = 0
        fail_on_call = 2

        def fail_second(source: Path, target: Path) -> None:
            if Path(target).name == STACK.JOURNAL_NAME:
                return actual_replace(source, target)
            nonlocal calls
            calls += 1
            if calls == fail_on_call:
                raise OSError("injected replace failure")
            return actual_replace(source, target)

        with patch.object(STACK.os, "replace", side_effect=fail_second):
            with self.assertRaises(OSError):
                STACK.replace_files({self.patch: b"replacement", config: b"new config"}, self.repo)
        self.assertEqual(self.contents(), before)
        self.assertEqual(list(self.repo.rglob(".ffmpeg-refresh-*")), [])

    def test_interrupt_restores_originals(self) -> None:
        config = self.repo / "build-config.env"
        before = self.contents()
        actual_replace = os.replace
        calls = 0
        fail_on_call = 2

        def interrupt_second(source: Path, target: Path) -> None:
            if Path(target).name == STACK.JOURNAL_NAME:
                return actual_replace(source, target)
            nonlocal calls
            calls += 1
            if calls == fail_on_call:
                raise KeyboardInterrupt
            return actual_replace(source, target)

        with (
            patch.object(STACK.os, "replace", side_effect=interrupt_second),
            self.assertRaises(KeyboardInterrupt),
        ):
            STACK.replace_files({self.patch: b"replacement", config: b"new config"}, self.repo)
        self.assertEqual(self.contents(), before)

    def test_second_interrupt_keeps_recovery_backups(self) -> None:
        config = self.repo / "build-config.env"
        original_patch = self.patch.read_bytes()
        actual_replace = os.replace
        calls = 0
        fail_from_call = 2

        def interrupt_recovery(source: Path, target: Path) -> None:
            if Path(target).name == STACK.JOURNAL_NAME:
                return actual_replace(source, target)
            nonlocal calls
            calls += 1
            if calls >= fail_from_call:
                raise KeyboardInterrupt
            return actual_replace(source, target)

        with (
            patch.object(STACK.os, "replace", side_effect=interrupt_recovery),
            self.assertRaises(KeyboardInterrupt),
        ):
            STACK.replace_files({self.patch: b"replacement", config: b"new config"}, self.repo)
        backups = list(self.patch.parent.glob(f".ffmpeg-refresh-{self.patch.name}-original-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original_patch)

    def test_rollback_failure_keeps_original_backups(self) -> None:
        config = self.repo / "build-config.env"
        original_patch = self.patch.read_bytes()
        actual_replace = os.replace
        calls = 0
        fail_from_call = 2

        def fail_persistently(source: Path, target: Path) -> None:
            if Path(target).name == STACK.JOURNAL_NAME:
                return actual_replace(source, target)
            nonlocal calls
            calls += 1
            if calls >= fail_from_call:
                raise OSError("filesystem unavailable")
            return actual_replace(source, target)

        with (
            patch.object(STACK.os, "replace", side_effect=fail_persistently),
            self.assertRaisesRegex(RuntimeError, "original backups retained"),
        ):
            STACK.replace_files({self.patch: b"replacement", config: b"new config"}, self.repo)
        backups = list(self.patch.parent.glob(f".ffmpeg-refresh-{self.patch.name}-original-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original_patch)

    def test_invalid_or_incomplete_series(self) -> None:
        path = self.repo / "ffmpeg-patches/series.txt"
        for content in (
            "",
            "../outside.patch\n",
            "0001-integration.patch\n0001-integration.patch\n",
            "0002-missing.patch\n",
        ):
            with self.subTest(content=content), self.assertRaises(ValueError):
                path.write_text(content)
                STACK.series(self.repo)

    def test_unlisted_patch_is_not_silently_omitted(self) -> None:
        (self.repo / "ffmpeg-patches/0018-omitted.patch").write_text(self.patch.read_text())
        with self.assertRaisesRegex(ValueError, "outside series"):
            STACK.series(self.repo)

    def test_late_patch_failure_does_not_rewrite_earlier_patch(self) -> None:
        (self.repo / "ffmpeg-patches/0002-broken.patch").write_text("invalid patch\n")
        (self.repo / "ffmpeg-patches/series.txt").write_text(
            "0001-integration.patch\n0002-broken.patch\n"
        )
        before = self.contents()
        with self.assertRaises(RuntimeError):
            STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(self.contents(), before)

    def test_readme_claim_refreshes_and_passes_check(self) -> None:
        result = STACK.maintain(self.repo, self.output, True, False)
        readme = (self.repo / "ffmpeg-patches/README.md").read_text()
        claim_match = STACK.README_CLAIM_PATTERN.search(readme)
        self.assertIsNotNone(claim_match)
        assert claim_match is not None
        claim_text = claim_match.group(0)
        self.assertIn(result["upstream_commit"], claim_text)
        self.assertIn(result["patched_tree"], claim_text)
        self.assertIn(f"`{result['tag']}` checkout", claim_text)
        self.assertIn(f"pristine `{result['tag']}`", claim_text)
        if result.get("shared_series", "none") != "none":
            self.assertIn(f"shared fix series `{result['shared_series']}`", claim_text)
            self.assertIn(f"and the {result['patch_count']}\n> patches here", claim_text)
        else:
            self.assertIn(f"The {result['patch_count']} patches here", claim_text)
        checked = STACK.maintain(self.repo, self.output, False, False)
        self.assertEqual(checked["changed"], [])

    def test_refresh_fails_when_lock_held(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        lock = STACK.repo_git_dir(self.repo) / "ffmpeg-patch-stack.lock"
        lock.write_text("54321\n")
        guidance = (
            "if that process is no longer running, delete the lock file and retry the refresh"
        )
        try:
            with self.assertRaisesRegex(
                RuntimeError, rf"{re.escape(str(lock))}.*54321.*{re.escape(guidance)}"
            ):
                STACK.maintain(self.repo, self.output, True, False)
            checked = STACK.maintain(self.repo, self.output, False, False)
            self.assertEqual(checked["changed"], [])
            argv = ["ffmpeg_patch_stack.py", "--refresh"]
            with (
                patch.object(STACK, "__file__", str(self.repo / "scripts/ci/x.py")),
                patch.object(STACK.sys, "argv", argv),
                patch("builtins.print") as printed,
            ):
                self.assertEqual(STACK.main(), 1)
                output = " ".join(call.args[0] for call in printed.call_args_list if call.args)
                self.assertIn(str(lock), output)
                self.assertIn("54321", output)
                self.assertIn(guidance, output)
        finally:
            lock.unlink(missing_ok=True)

    def test_check_mode_outside_a_git_checkout_succeeds(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        plain = self.root / "plain"
        shutil.copytree(self.repo, plain, ignore=shutil.ignore_patterns(".git"))
        STACK.recover_journal(plain, False)
        with STACK.maintain_lock(plain, enabled=False):
            pass
        checked = STACK.maintain(plain, self.root / "plain-report", False, False)
        self.assertEqual(checked["changed"], [])
        with self.assertRaisesRegex(RuntimeError, "not a Git checkout"):
            STACK.recover_journal(plain, True)
        with self.assertRaisesRegex(RuntimeError, "not a Git checkout"):
            with STACK.maintain_lock(plain, enabled=True):
                pass
        with self.assertRaisesRegex(RuntimeError, "not a Git checkout"):
            STACK.maintain(plain, self.root / "plain-report", True, False)

    def test_refresh_outside_a_git_checkout_fails(self) -> None:
        remove_tree(self.repo / ".git")
        with self.assertRaisesRegex(RuntimeError, "not a Git checkout"):
            STACK.maintain(self.repo, self.output, True, False)

    def test_interrupted_replace_recovers_from_journal(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        config = self.repo / "build-config.env"
        original_config = config.read_bytes()
        new_config = original_config + b"# journal recovery test\n"
        temp_config = self.repo / ".ffmpeg-refresh-build-config.env-candidate-recovery"
        temp_config.write_bytes(new_config)
        backup_config = self.repo / ".ffmpeg-refresh-build-config.env-original-recovery"
        backup_config.write_bytes(original_config)

        original_patch = self.patch.read_bytes()
        new_patch = original_patch + b"\n# patch candidate\n"
        temp_patch = self.repo / f".ffmpeg-refresh-{self.patch.name}-candidate-recovery"
        temp_patch.write_bytes(new_patch)
        backup_patch = self.repo / f".ffmpeg-refresh-{self.patch.name}-original-recovery"
        backup_patch.write_bytes(original_patch)

        # Simulate interrupted mid-rename: self.patch was already renamed to candidate,
        # while config is untouched (still original_config).
        self.patch.write_bytes(new_patch)

        git_dir = STACK.repo_git_dir(self.repo)
        journal = git_dir / STACK.JOURNAL_NAME
        journal_entries = [
            {
                "target": str(self.patch),
                "temp": str(temp_patch),
                "backup": str(backup_patch),
                "original_sha256": hashlib.sha256(original_patch).hexdigest(),
                "candidate_sha256": hashlib.sha256(new_patch).hexdigest(),
            },
            {
                "target": str(config),
                "temp": str(temp_config),
                "backup": str(backup_config),
                "original_sha256": hashlib.sha256(original_config).hexdigest(),
                "candidate_sha256": hashlib.sha256(new_config).hexdigest(),
            },
        ]
        STACK.write_journal_atomically(journal, journal_entries)

        # --check never mutates the tree; it names the journal and the recovery command.
        with self.assertRaisesRegex(ValueError, "interrupted refresh journal"):
            STACK.maintain(self.repo, self.output, False, False)
        self.assertTrue(journal.exists())
        STACK.recover_journal(self.repo, True)
        self.assertFalse(journal.exists())
        self.assertFalse(temp_config.exists())
        self.assertFalse(backup_config.exists())
        self.assertFalse(temp_patch.exists())
        self.assertFalse(backup_patch.exists())
        self.assertEqual(self.patch.read_bytes(), original_patch)
        self.assertEqual(config.read_bytes(), original_config)

    def test_target_hand_edited_after_stop_raises(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        config = self.repo / "build-config.env"
        original_config = config.read_bytes()
        new_config = original_config + b"# candidate\n"
        temp_config = self.repo / ".ffmpeg-refresh-build-config.env-candidate-recovery"
        temp_config.write_bytes(new_config)
        backup_config = self.repo / ".ffmpeg-refresh-build-config.env-original-recovery"
        backup_config.write_bytes(original_config)

        git_dir = STACK.repo_git_dir(self.repo)
        journal = git_dir / STACK.JOURNAL_NAME
        journal_entries = [
            {
                "target": str(config),
                "temp": str(temp_config),
                "backup": str(backup_config),
                "original_sha256": hashlib.sha256(original_config).hexdigest(),
                "candidate_sha256": hashlib.sha256(new_config).hexdigest(),
            }
        ]
        STACK.write_journal_atomically(journal, journal_entries)

        # Target hand-edited after stop
        hand_edited = original_config + b"# manual edit\n"
        config.write_bytes(hand_edited)

        expected_msg = (
            f"{config} changed since the interrupted refresh; "
            f"resolve by hand, then delete {journal}"
        )
        with self.assertRaises(ValueError) as ctx:
            STACK.recover_journal(self.repo, True)
        self.assertEqual(str(ctx.exception), expected_msg)

        # No file changed, journal kept
        self.assertTrue(journal.exists())
        self.assertEqual(config.read_bytes(), hand_edited)
        self.assertTrue(temp_config.exists())
        self.assertTrue(backup_config.exists())

    def test_rollback_interrupted_recovers_all_originals(self) -> None:
        file1 = self.patch
        file2 = self.repo / "build-config.env"
        file3 = self.repo / "ffmpeg-patches/series.txt"
        before = {f: f.read_bytes() for f in (file1, file2, file3)}
        before_contents = self.contents()

        actual_replace = os.replace
        calls = 0
        fail_forward_call = 3
        fail_rollback_call = 5

        def fail_second_rollback(source: Path, target: Path) -> None:
            if Path(target).name == STACK.JOURNAL_NAME:
                return actual_replace(source, target)
            nonlocal calls
            calls += 1
            if calls == fail_forward_call:
                raise OSError("forward rename failed")
            if calls == fail_rollback_call:
                raise OSError("second rollback replace failed")
            return actual_replace(source, target)

        journal = STACK.repo_git_dir(self.repo) / STACK.JOURNAL_NAME
        with (
            patch.object(STACK.os, "replace", side_effect=fail_second_rollback),
            self.assertRaisesRegex(RuntimeError, "original backups retained"),
        ):
            STACK.replace_files(
                {file1: b"new1\n", file2: b"new2\n", file3: b"new3\n"},
                self.repo,
            )

        # Rollback interrupted: journal kept, file1 still candidate, file2 rolled back
        self.assertTrue(journal.exists())
        self.assertEqual(file1.read_bytes(), b"new1\n")
        self.assertEqual(file2.read_bytes(), before[file2])
        self.assertEqual(file3.read_bytes(), before[file3])

        # A later recovery restores all originals
        STACK.recover_journal(self.repo, True)
        self.assertFalse(journal.exists())
        self.assertEqual(file1.read_bytes(), before[file1])
        self.assertEqual(file2.read_bytes(), before[file2])
        self.assertEqual(file3.read_bytes(), before[file3])
        self.assertEqual(self.contents(), before_contents)

    def test_recovery_empty_journal_removes_journal(self) -> None:
        before = self.contents()
        git_dir = STACK.repo_git_dir(self.repo)
        journal = git_dir / STACK.JOURNAL_NAME
        journal.write_text("[]", encoding="utf-8")
        STACK.recover_journal(self.repo, True)
        self.assertFalse(journal.exists())
        self.assertEqual(self.contents(), before)

    def test_tree_hash_extra_hex_digit_reports_drift(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        readme = self.repo / "ffmpeg-patches/README.md"
        stale = re.sub(
            r"(the resulting tree is\r?\n> `[0-9a-f]{40})`",
            r"\g<1>a`",
            readme.read_text(),
        )
        readme.write_text(stale)
        with self.assertRaisesRegex(ValueError, "drift"):
            STACK.maintain(self.repo, self.output, False, False)
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual(receipt["changed"], ["ffmpeg-patches/README.md"])

    def test_stale_claim_with_correct_hash_elsewhere_fails_check(self) -> None:
        result = STACK.maintain(self.repo, self.output, True, False)
        readme = self.repo / "ffmpeg-patches/README.md"
        text = readme.read_text()
        tree = result["patched_tree"]
        stale = text.replace(f"`{tree}`", f"`{'0' * 40}`")
        stale += f"\n<!-- correct tree was {tree} -->\n"
        readme.write_text(stale)
        with self.assertRaisesRegex(ValueError, "drift"):
            STACK.maintain(self.repo, self.output, False, False)
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual(receipt["changed"], ["ffmpeg-patches/README.md"])

    def test_crlf_readme_with_current_claim_passes_check_and_refresh_writes_nothing(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        readme = self.repo / "ffmpeg-patches/README.md"
        crlf_text = readme.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        readme.write_bytes(crlf_text)
        checked = STACK.maintain(self.repo, self.output, False, False)
        self.assertEqual(checked["changed"], [])
        refreshed = STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(refreshed["changed"], [])
        self.assertIn(b"\r\n", readme.read_bytes())

    def test_tag_change_reports_drift(self) -> None:
        result = STACK.maintain(self.repo, self.output, True, False)
        readme = self.repo / "ffmpeg-patches/README.md"
        text = readme.read_text()
        current_tag = result["tag"]
        stale = text.replace(f"`{current_tag}`", "`n9.9.9`")
        readme.write_text(stale)
        with self.assertRaisesRegex(ValueError, "drift"):
            STACK.maintain(self.repo, self.output, False, False)
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual(receipt["changed"], ["ffmpeg-patches/README.md"])

    def test_stale_readme_claim_fails_check_with_drift(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        readme = self.repo / "ffmpeg-patches/README.md"
        stale = re.sub(r"The \d+ patches", "The 999 patches", readme.read_text())
        readme.write_text(stale)
        with self.assertRaisesRegex(ValueError, "drift"):
            STACK.maintain(self.repo, self.output, False, False)
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual(receipt["changed"], ["ffmpeg-patches/README.md"])

    def test_readme_claim_missing_or_duplicate_raises_value_error(self) -> None:
        STACK.maintain(self.repo, self.output, True, False)
        readme = self.repo / "ffmpeg-patches/README.md"
        valid = readme.read_text()

        readme.write_text("No claim here.\n")
        with self.assertRaisesRegex(ValueError, r"ffmpeg-patches/README\.md"):
            STACK.maintain(self.repo, self.output, False, False)

        readme.write_text(valid + "\n" + valid)
        with self.assertRaisesRegex(ValueError, r"ffmpeg-patches/README\.md"):
            STACK.maintain(self.repo, self.output, False, False)


class SharedSeriesReplay(RealReplay):
    """The shared FFmpeg fix series is verified and applied before ours (ADR-3143)."""

    def setUp(self) -> None:
        super().setUp()
        self.git(self.upstream, "switch", "-q", "--detach", "n9.0.1")
        self.write_lf(self.upstream / "shared-fix", "fixed upstream of the series\n")
        self.git(self.upstream, "add", "shared-fix")
        self.git(self.upstream, "commit", "-qm", "shared fix")
        self.shared_patch = self.git(self.upstream, "format-patch", "-1", "--stdout")
        self.git(self.upstream, "switch", "-q", "--detach", self.head)
        self.base_config = (self.repo / "build-config.env").read_text()
        self.pin_series("n9.0.1", self.pin)

    def pin_series(self, tag: str, commit: str, **members: bytes) -> None:
        archive, digest = shared_series.tarball(
            self.root / "shared-series",
            tag,
            commit,
            {shared_series.PATCH_NAME: self.shared_patch},
            extra_members=members,
        )
        # ffmpeg-shared-series.sh sources this file, so a Windows text-mode
        # write would put a CR inside every value and the pin checks would
        # refuse it (issue #3675).
        self.write_lf(
            self.repo / "build-config.env", self.base_config + shared_series.pins(archive, digest)
        )

    def assert_refused(self, error: type[Exception], needle: str) -> None:
        before = self.contents()
        with self.assertRaisesRegex(error, needle):
            STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(self.contents(), before)
        self.assertEqual(json.loads((self.output / "receipt.json").read_text())["status"], "failed")

    def test_shared_series_git_inherits_maintenance_settings(self) -> None:
        """Check repository-local settings visible to Git launched by the shell helper."""
        run = STACK.run_command

        def observe_shared_series(command: list[str], **kwargs: object) -> object:
            if command[1:2] == [str(STACK.SHARED_SERIES_SCRIPT)]:
                checkout = Path(command[-1])
                for setting in MAINTENANCE_SETTINGS + REPLAY_TEXT_SETTINGS:
                    key, value = setting.split("=", 1)
                    configured = self.git(checkout, "config", "--local", "--get", key)
                    self.assertEqual(configured.strip(), value)
            return run(command, **kwargs)

        with patch.object(STACK, "run_command", side_effect=observe_shared_series):
            receipt = STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(receipt["shared_patch_count"], 1)

    def test_series_is_applied_first_and_ours_are_rendered_alone(self) -> None:
        result = STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(result["shared_series"], shared_series.TAG)
        self.assertEqual(result["shared_patch_count"], 1)
        self.assertEqual(result["patch_count"], 1)
        log = (self.output / "replay.log").read_text()
        self.assertLess(log.index(shared_series.PATCH_NAME), log.index("0001-integration.patch"))
        rendered = self.patch.read_text()
        self.assertIn("add integration", rendered)
        self.assertNotIn("shared fix", rendered)
        self.assertEqual(STACK.maintain(self.repo, self.output, False, False)["changed"], [])

    @unittest.skipIf(os.name == "nt", "a backslash separates path parts on Windows")
    def test_cache_path_with_a_backslash_still_matches_the_pin(self) -> None:
        """Negative: GNU sha256sum escapes such a name; the digest must still compare equal.

        A cache directory whose name contains a backslash (legal on POSIX)
        makes `sha256sum` print the escaped `\\<digest>` form; `sha256_of`'s
        strip keeps the comparison equal (issue #3675 review, HISS-15).
        """
        cache_home = self.root / ("cache" + chr(92) + "home")
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_home)}):
            result = STACK.maintain(self.repo, self.output, True, False)
        self.assertEqual(result["shared_patch_count"], 1)

    def test_another_sha256_is_refused(self) -> None:
        config = self.repo / "build-config.env"
        text = config.read_text()
        digest = text.split('FFMPEG_FIX_SERIES_SHA256="', 1)[1][:64]
        config.write_text(text.replace(digest, "0" * 64))
        self.assert_refused(RuntimeError, "build-config.env pins")

    def test_tarball_not_listed_in_sha256sums_is_refused(self) -> None:
        # Planted defect: the pin matches the tarball but the release's SHA256SUMS lists another.
        sums = self.root / "shared-series" / "SHA256SUMS"
        sums.write_text(f"{'0' * 64}  ffmpeg-patches-{shared_series.TAG}.tar.gz\n")
        self.assert_refused(RuntimeError, "SHA256SUMS of .* lists 0{64}")
        sums.write_text("")
        self.assert_refused(RuntimeError, "lists nothing")

    def test_series_for_another_ffmpeg_is_refused(self) -> None:
        self.pin_series("n9.9.9", self.pin)
        self.assert_refused(RuntimeError, "targets n9.9.9")
        self.pin_series("n9.0.1", "0" * 40)
        self.assert_refused(RuntimeError, "targets n9.0.1")

    def test_member_outside_the_archive_is_refused(self) -> None:
        self.pin_series("n9.0.1", self.pin, **{"../escaped": b"x"})
        self.assert_refused(RuntimeError, "leaves the archive root")
        self.assertFalse((self.root / "escaped").exists())

    def test_partial_pin_is_refused(self) -> None:
        config = self.repo / "build-config.env"
        lines = [
            line
            for line in config.read_text().splitlines()
            if not line.startswith("FFMPEG_FIX_SERIES_SHA256")
        ]
        config.write_text("\n".join(lines) + "\n")
        self.assert_refused(ValueError, "without")

    def test_required_signature_cannot_be_skipped(self) -> None:
        with patch.dict(os.environ, {"FFMPEG_FIX_SERIES_VERIFY": "cosign"}):
            self.assert_refused(RuntimeError, "cosign|signature cannot be checked")

    # With a series pinned, the inherited release move is refused instead.
    test_latest_release_rebases_and_updates_all_mirrors = None  # type: ignore[assignment]

    def test_new_ffmpeg_release_waits_for_a_series_release(self) -> None:
        self.git(self.upstream, "switch", "-q", "--detach", "n9.0.1")
        self.write_lf(self.upstream / "other", "new release\n")
        self.git(self.upstream, "add", "other")
        self.git(self.upstream, "commit", "-qm", "release")
        self.git(self.upstream, "tag", "n9.1")
        before = self.contents()
        with self.assertRaisesRegex(
            ValueError, "n9.1 is released, but the pinned shared fix series"
        ):
            STACK.maintain(self.repo, self.output, True, True)
        self.assertEqual(self.contents(), before)
        self.assertIn(
            "add integration", (self.output / "patches/0001-integration.patch").read_text()
        )

    def test_readme_claim_renders_shared_series_and_passes_check(self) -> None:
        result = STACK.maintain(self.repo, self.output, True, False)
        readme = (self.repo / "ffmpeg-patches/README.md").read_text()
        claim_match = STACK.README_CLAIM_PATTERN.search(readme)
        self.assertIsNotNone(claim_match)
        assert claim_match is not None
        claim_text = claim_match.group(0)
        self.assertIn(
            f"The {result['shared_patch_count']} patches of the shared fix series `{result['shared_series']}`",
            claim_text,
        )
        self.assertIn(f"and the {result['patch_count']}\n> patches here", claim_text)
        self.assertIn(result["upstream_commit"], claim_text)
        self.assertIn(result["patched_tree"], claim_text)
        self.assertIn(f"`{result['tag']}` checkout", claim_text)
        self.assertIn(f"pristine `{result['tag']}`", claim_text)
        checked = STACK.maintain(self.repo, self.output, False, False)
        self.assertEqual(checked["changed"], [])


def ffmpeg_guard(path: str) -> str:
    """The inclusion guard FFmpeg's tests/fate/source-check.sh requires of `path`."""
    macro = re.sub(r"[^A-Za-z0-9]+", "_", re.sub(r"^lib", "", path))
    for infix in ("_af_", "_vf_", "_avf_", "_vaf_"):
        macro = macro.replace(infix, "_", 1)
    return macro.upper()


def added_headers(patch_text: str) -> dict[str, list[str]]:
    """FFmpeg path -> added lines of every header a patch creates."""
    headers: dict[str, list[str]] = {}
    for chunk in patch_text.split("\ndiff --git a/")[1:]:
        path = chunk.split(" ", 1)[0]
        if path.endswith(".h") and "\nnew file mode" in chunk.split("\n@@", 1)[0]:
            headers[path] = [line[1:] for line in chunk.splitlines() if line.startswith("+")]
    return headers


def missing_guards(headers: dict[str, list[str]]) -> list[str]:
    return [path for path, lines in headers.items() if f"#define {ffmpeg_guard(path)}" not in lines]


class HeaderGuards(unittest.TestCase):
    """fate-source fails on a header the series adds without FFmpeg's guard name."""

    PATCHES = Path(__file__).resolve().parents[2] / "ffmpeg-patches"

    def test_guard_names_follow_fate_source(self) -> None:
        self.assertEqual(ffmpeg_guard("libavfilter/vf_vmafx_options.h"), "AVFILTER_VMAFX_OPTIONS_H")
        self.assertEqual(ffmpeg_guard("fftools/ffmpeg_qpfile.h"), "FFTOOLS_FFMPEG_QPFILE_H")

    def test_another_guard_is_refused(self) -> None:
        patch_text = (
            "x\ndiff --git a/libavfilter/vf_x.h b/libavfilter/vf_x.h\nnew file mode 100644\n"
            "@@ -0,0 +1,2 @@\n+#ifndef VMAFX_VF_X_H\n+#define VMAFX_VF_X_H\n"
        )
        self.assertEqual(missing_guards(added_headers(patch_text)), ["libavfilter/vf_x.h"])

    def test_every_added_header_has_the_ffmpeg_guard(self) -> None:
        series = (self.PATCHES / "series.txt").read_text(encoding="utf-8").splitlines()
        names = [line.strip() for line in series if line.strip() and not line.startswith("#")]
        headers: dict[str, list[str]] = {}
        for name in names:
            headers.update(added_headers((self.PATCHES / name).read_text(encoding="utf-8")))
        for path, source in STACK.SOURCES.items():
            if path.endswith(".h"):
                headers[path] = (self.PATCHES / "src" / source).read_text().splitlines()
        self.assertIn("libavfilter/vf_vmafx_options.h", headers)
        self.assertEqual(missing_guards(headers), [])


class AtomicJournalWrite(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.temp_dir = Path(self.temporary.name)
        self.journal = self.temp_dir / STACK.JOURNAL_NAME

    def test_write_journal_atomically_positive(self) -> None:
        data = [{"temp": "/path/to/temp1", "target": "/path/to/target1"}]
        STACK.write_journal_atomically(self.journal, data)
        self.assertTrue(self.journal.exists())
        loaded = json.loads(self.journal.read_text(encoding="utf-8"))
        self.assertEqual(loaded, data)
        leftovers = list(self.temp_dir.glob(f".{STACK.JOURNAL_NAME}-*"))
        self.assertEqual(leftovers, [])

    def test_write_journal_atomically_negative(self) -> None:
        initial_content = '[{"temp": "preserved", "target": "preserved"}]'
        self.journal.write_text(initial_content, encoding="utf-8")
        data = [{"temp": "/path/to/new_temp", "target": "/path/to/new_target"}]
        with (
            patch.object(STACK.json, "dump", side_effect=ValueError("simulated dump error")),
            self.assertRaises(ValueError),
        ):
            STACK.write_journal_atomically(self.journal, data)
        self.assertEqual(self.journal.read_text(encoding="utf-8"), initial_content)
        leftovers = list(self.temp_dir.glob(f".{STACK.JOURNAL_NAME}-*"))
        self.assertEqual(leftovers, [])

    def test_write_journal_atomically_boundary(self) -> None:
        STACK.write_journal_atomically(self.journal, [])
        self.assertTrue(self.journal.exists())
        self.assertEqual(self.journal.read_text(encoding="utf-8"), "[]")
        leftovers = list(self.temp_dir.glob(f".{STACK.JOURNAL_NAME}-*"))
        self.assertEqual(leftovers, [])


class WorkingTreeTextLineEndings(unittest.TestCase):
    """Ensure Windows CRLF working tree checkouts do not cause spurious drift or leak CR."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repo = Path(self.temporary.name)

    def test_read_repo_text_bytes_normalises_crlf(self) -> None:
        target = self.repo / "sample.txt"
        target.write_bytes(b"first\r\nsecond\r\nthird\n")
        self.assertEqual(STACK.read_repo_text_bytes(target), b"first\nsecond\nthird\n")

    def test_read_repo_text_bytes_preserves_lone_cr(self) -> None:
        target = self.repo / "lone_cr.txt"
        target.write_bytes(b"first\rsecond\r\n")
        self.assertEqual(STACK.read_repo_text_bytes(target), b"first\rsecond\n")

    def test_settle_updates_crlf_target_passes_check_without_drift(self) -> None:
        target = self.repo / "mirrored.txt"
        data = b"ARG FFMPEG_TAG=n9.0.2\nARG FFMPEG_REMOTE=https://example.com/ffmpeg\n"
        target.write_bytes(data.replace(b"\n", b"\r\n"))
        receipt: dict[str, object] = {}
        STACK.settle_updates(self.repo, {target: data}, refresh=False, receipt=receipt)
        self.assertEqual(receipt["changed"], [])
        self.assertEqual(receipt["status"], "checked")

    def test_settle_updates_real_content_difference_with_crlf_raises_drift(self) -> None:
        target = self.repo / "mirrored.txt"
        data = b"ARG FFMPEG_TAG=n9.0.2\n"
        target.write_bytes(b"ARG FFMPEG_TAG=n9.0.1\r\n")
        receipt: dict[str, object] = {}
        with self.assertRaisesRegex(ValueError, "drift"):
            STACK.settle_updates(self.repo, {target: data}, refresh=False, receipt=receipt)
        self.assertEqual(receipt["changed"], ["mirrored.txt"])

    def test_settle_updates_lone_cr_is_not_normalised_and_raises_drift(self) -> None:
        target = self.repo / "mirrored.txt"
        data = b"line 1\nline 2\n"
        target.write_bytes(b"line 1\rline 2\n")
        receipt: dict[str, object] = {}
        with self.assertRaisesRegex(ValueError, "drift"):
            STACK.settle_updates(self.repo, {target: data}, refresh=False, receipt=receipt)
        self.assertEqual(receipt["changed"], ["mirrored.txt"])

    def test_sync_sources_crlf_fragment_writes_lf_target(self) -> None:
        src_dir = self.repo / "ffmpeg-patches/src"
        src_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg_path = "libavfilter/vf_vmafx.c"
        src_file = src_dir / "vf_vmafx.c"
        src_file.write_bytes(b"/* header */\r\nstatic int fn(void) {\r\n    return 0;\r\n}\r\n")

        checkout = self.repo / "checkout"
        target = checkout / ffmpeg_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"/* initial */\n")

        class FakeReplay:
            def __init__(self, chk: Path) -> None:
                self.checkout = chk
                self.calls: list[tuple[str, ...]] = []

            def git(self, *args: str) -> str:
                self.calls.append(args)
                if args and args[0] == "diff-tree":
                    return f"{ffmpeg_path}\n"
                return ""

        fake_replay = FakeReplay(checkout)
        owners: dict[str, str] = {}
        STACK.sync_sources(self.repo, fake_replay, "0001-test.patch", owners)

        self.assertEqual(owners[ffmpeg_path], "0001-test.patch")
        expected_lf = b"/* header */\nstatic int fn(void) {\n    return 0;\n}\n"
        self.assertEqual(target.read_bytes(), expected_lf)
        self.assertNotIn(b"\r", target.read_bytes())
        self.assertIn(("add", "--", ffmpeg_path), fake_replay.calls)
        self.assertIn(("commit", "--quiet", "--amend", "--no-edit"), fake_replay.calls)


CONFIG_H_INCLUDE = re.compile(r'^\s*#\s*include\s*["<]config\.h[">]')
CONDITIONAL_CONFIG = re.compile(r"^\s*#\s*(?:if|elif|ifdef|ifndef)\b.*\b(?:HAVE_|CONFIG_)\w+")


def unconfigured_conditionals(source: str | Path) -> list[str]:
    """Return premature HAVE_/CONFIG_ conditionals appearing before #include "config.h"."""
    text = source.read_text(encoding="utf-8") if isinstance(source, Path) else source
    violations: list[str] = []
    for line in text.splitlines():
        if CONFIG_H_INCLUDE.match(line):
            break
        if CONDITIONAL_CONFIG.match(line):
            violations.append(line.strip())
    return violations


class ConfigHeaderPrecedence(unittest.TestCase):
    """Premature HAVE_/CONFIG_ conditionals before config.h leave macros undefined."""

    PATCHES_SRC = Path(__file__).resolve().parents[2] / "ffmpeg-patches" / "src"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.temp_dir = Path(self.temporary.name)

    def test_planted_negative_missing_config_h_reported(self) -> None:
        sample = self.temp_dir / "bad.c"
        sample.write_text(
            '#include "config_components.h"\n\n#if HAVE_UNISTD_H\n#include <unistd.h>\n#endif\n',
            encoding="utf-8",
        )
        self.assertEqual(unconfigured_conditionals(sample), ["#if HAVE_UNISTD_H"])

    def test_positive_config_h_preceding_conditionals(self) -> None:
        sample = self.temp_dir / "good.c"
        sample.write_text(
            '#include "config.h"\n#include "config_components.h"\n\n'
            "#if HAVE_UNISTD_H\n#include <unistd.h>\n#endif\n",
            encoding="utf-8",
        )
        self.assertEqual(unconfigured_conditionals(sample), [])

    def test_positive_file_without_conditionals(self) -> None:
        sample = self.temp_dir / "plain.c"
        sample.write_text("#include <stdio.h>\nint main(void) { return 0; }\n", encoding="utf-8")
        self.assertEqual(unconfigured_conditionals(sample), [])

    def test_every_src_file_includes_config_h_before_conditionals(self) -> None:
        src_files = sorted(self.PATCHES_SRC.glob("*.[ch]"))
        self.assertTrue(src_files, "no source files found in ffmpeg-patches/src")
        for src_path in src_files:
            with self.subTest(file=src_path.name):
                self.assertEqual(
                    unconfigured_conditionals(src_path),
                    [],
                    f'{src_path.name} uses HAVE_/CONFIG_ conditional before #include "config.h"',
                )


if __name__ == "__main__":
    unittest.main()
