#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for scripts/ci/check-changelog-fragment-links.py."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "scripts" / "ci" / "check-changelog-fragment-links.py"
GIT = shutil.which("git")
GIT_TIMEOUT_SECONDS = 60
CHECK_TIMEOUT_SECONDS = 120

sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import TextCommandResult  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402


class ChangelogFragmentLinksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # The git-fixture isolation gate copies this file into a scratch
        # directory outside the repository; only there may the checker be
        # absent.  Inside a checkout a missing checker is a real failure.
        if not (ROOT / ".git").exists():
            raise unittest.SkipTest("checker is not present in this scratch copy")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="changelog-links-")
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Tests",
            GIT_AUTHOR_EMAIL="tests@example.invalid",
            GIT_COMMITTER_NAME="Tests",
            GIT_COMMITTER_EMAIL="tests@example.invalid",
        )
        self.git("init", "-q")
        self.git("config", "maintenance.auto", "false")
        self.git("config", "gc.auto", "0")
        self.write("README.md", "base\n")
        self.write("docs/evidence.md", "# Evidence\n")
        self.commit("base")
        # Every fixture starts after the gate landed.  A test that needs the
        # pre-gate behaviour builds its own repository instead.
        self.write(
            "scripts/ci/check-changelog-fragment-links.py",
            "# fixture marker: the gate exists in this base\n",
        )
        self.commit("gate")

    def git_result(self, *args: str) -> TextCommandResult:
        if GIT is None:
            self.skipTest("git is required to build the fixture repository")
        return run_command(
            [GIT, "-C", str(self.repo), *args],
            allowed_executables=(GIT,),
            capture_output=True,
            env=self.env,
            text=True,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
        )

    def git(self, *args: str) -> TextCommandResult:
        result = self.git_result(*args)
        if result.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
        return result

    def write(self, relative: str, text: str) -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, message: str = "change") -> None:
        # Plumbing commits avoid Git's background maintenance, which cannot
        # start in the local Windows sandbox and leaves ref locks behind.
        self.git("add", "-A")
        tree = self.git("write-tree").stdout.strip()
        parent = self.git_result("rev-parse", "--verify", "HEAD")
        args = ["commit-tree", tree]
        if parent.returncode == 0:
            args.extend(["-p", parent.stdout.strip()])
        args.extend(["-m", message])
        commit = self.git(*args).stdout.strip()
        branch = self.git("symbolic-ref", "--short", "HEAD").stdout.strip()
        ref = self.repo / ".git" / "refs" / "heads" / branch
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(commit + "\n", encoding="utf-8")

    def run_check(self, base_ref: str = "HEAD^") -> TextCommandResult:
        return run_command(
            [
                sys.executable,
                str(CHECKER),
                "--root",
                str(self.repo),
                "--base-ref",
                base_ref,
            ],
            allowed_executables=(sys.executable,),
            capture_output=True,
            env=self.env,
            text=True,
            timeout_seconds=CHECK_TIMEOUT_SECONDS,
        )

    def assert_fails(self, result: TextCommandResult, fragment: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)

    def test_new_fragment_with_a_tracked_link_passes(self) -> None:
        self.write("changelog.d/added/new.md", "- See [evidence](docs/evidence.md).\n")
        self.commit()
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_fragment_with_anchor_and_title_passes(self) -> None:
        self.write(
            "changelog.d/fixed/new.md",
            '- See [evidence](docs/evidence.md#proof "proof").\n',
        )
        self.commit()
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reference_style_link_passes(self) -> None:
        self.write(
            "changelog.d/fixed/reference.md",
            "- See [evidence][ev].\n\n[ev]: docs/evidence.md\n",
        )
        self.commit()
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_shortcut_reference_link_passes(self) -> None:
        self.write(
            "changelog.d/fixed/shortcut.md",
            "- See [ev].\n\n[ev]: docs/evidence.md\n",
        )
        self.commit()
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reference_definition_without_a_use_fails(self) -> None:
        fragment = "changelog.d/fixed/unused-reference.md"
        self.write(fragment, "- No link here.\n\n[ev]: docs/evidence.md\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_new_fragment_with_a_tracked_directory_link_fails(self) -> None:
        fragment = "changelog.d/changed/new.md"
        self.write("scripts/tool.py", "VALUE = 1\n")
        self.write(fragment, "- See [the tool](scripts/).\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_root_absolute_link_is_not_evidence(self) -> None:
        fragment = "changelog.d/fixed/absolute.md"
        self.write(fragment, "- See [evidence](/docs/evidence.md).\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_new_fragment_without_a_link_fails(self) -> None:
        fragment = "changelog.d/added/unlinked.md"
        self.write(fragment, "- See `docs/evidence.md` without a link.\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_new_fragment_with_only_an_external_link_fails(self) -> None:
        fragment = "changelog.d/fixed/external.md"
        self.write(fragment, "- See [the web](https://example.invalid/evidence).\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_new_fragment_with_only_an_untracked_link_fails(self) -> None:
        fragment = "changelog.d/fixed/untracked.md"
        self.write(fragment, "- See [missing](docs/missing.md).\n")
        self.commit()
        self.write("docs/missing.md", "not committed\n")
        self.assert_fails(self.run_check(), fragment)

    def test_new_fragment_that_links_another_fragment_fails(self) -> None:
        fragment = "changelog.d/fixed/circular.md"
        self.write(fragment, "- See [the fragment guide](changelog.d/README.md).\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_link_inside_code_is_not_evidence(self) -> None:
        fragment = "changelog.d/fixed/code.md"
        self.write(fragment, "- See `[evidence](docs/evidence.md)`.\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_link_inside_a_fence_is_not_evidence(self) -> None:
        fragment = "changelog.d/fixed/fenced.md"
        self.write(fragment, "- See:\n\n  ```markdown\n  [evidence](docs/evidence.md)\n  ```\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_link_inside_indented_code_is_not_evidence(self) -> None:
        fragment = "changelog.d/fixed/indented.md"
        self.write(fragment, "- See:\n\n      [evidence](docs/evidence.md)\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_link_inside_raw_pre_is_not_evidence(self) -> None:
        fragment = "changelog.d/fixed/pre.md"
        self.write(fragment, "- See:\n\n<pre>\n[evidence](docs/evidence.md)\n</pre>\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_longer_closing_fence_is_honoured(self) -> None:
        fragment = "changelog.d/fixed/long-fence.md"
        self.write(fragment, "- See:\n\n```markdown\n[evidence](docs/evidence.md)\n````\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_escaped_link_is_not_evidence(self) -> None:
        fragment = "changelog.d/fixed/escaped.md"
        self.write(fragment, r"- See \[evidence](docs/evidence.md)." + "\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_parenthesized_evidence_path_passes(self) -> None:
        self.write("docs/evidence(1).md", "# Evidence\n")
        self.write(
            "changelog.d/fixed/parenthesized.md",
            "- See [evidence](docs/evidence(1).md).\n",
        )
        self.commit()
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_fragment_relative_evidence_path_fails(self) -> None:
        fragment = "changelog.d/fixed/relative.md"
        self.write(fragment, "- See [evidence](../../docs/evidence.md).\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_renamed_fragment_is_checked(self) -> None:
        old = "changelog.d/fixed/old.md"
        self.write(old, "- An old entry without a link.\n")
        self.commit("old")
        self.git("mv", old, "changelog.d/fixed/new.md")
        self.commit("rename")
        self.assert_fails(self.run_check("HEAD^"), "changelog.d/fixed/new.md")

    def test_image_is_not_evidence(self) -> None:
        fragment = "changelog.d/added/image.md"
        self.write("docs/evidence.png", "not a real image\n")
        self.write(fragment, "- ![evidence](docs/evidence.png)\n")
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_reference_image_is_not_evidence(self) -> None:
        fragment = "changelog.d/added/reference-image.md"
        self.write("docs/evidence.png", "not a real image\n")
        self.write(
            fragment,
            "- ![evidence][img]\n\n[img]: docs/evidence.png\n",
        )
        self.commit()
        self.assert_fails(self.run_check(), fragment)

    def test_existing_unlinked_fragment_is_exempt(self) -> None:
        self.write("changelog.d/added/old.md", "- An old unlinked entry.\n")
        self.commit("old fragment")
        self.write("README.md", "base and a later edit\n")
        self.commit("unrelated")
        result = self.run_check("HEAD^")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_modified_existing_fragment_is_exempt(self) -> None:
        self.write("changelog.d/added/old.md", "- An old unlinked entry.\n")
        self.commit("old fragment")
        self.write("changelog.d/added/old.md", "- An old entry, edited without a link.\n")
        self.commit("edit")
        result = self.run_check("HEAD^")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bad_base_is_a_usage_error(self) -> None:
        result = self.run_check("no-such-revision")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("check-changelog-fragment-links:", result.stderr)

    def test_base_without_the_gate_is_exempt(self) -> None:
        if GIT is None:
            self.skipTest("git is required to build the fixture repository")
        git_path = GIT
        with tempfile.TemporaryDirectory(prefix="changelog-pregate-") as tmp:
            repo = Path(tmp)

            def git(*args: str) -> None:
                result = run_command(
                    [git_path, "-C", str(repo), *args],
                    allowed_executables=(git_path,),
                    capture_output=True,
                    env=self.env,
                    text=True,
                    timeout_seconds=GIT_TIMEOUT_SECONDS,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

            git("init", "-q")
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            git("add", "-A")
            git("commit", "-m", "base")
            fragment = repo / "changelog.d" / "added" / "new.md"
            fragment.parent.mkdir(parents=True)
            fragment.write_text("- no link here\n", encoding="utf-8")
            git("add", "-A")
            git("commit", "-m", "fragment")
            result = run_command(
                [
                    sys.executable,
                    str(CHECKER),
                    "--root",
                    str(repo),
                    "--base-ref",
                    "HEAD^",
                ],
                allowed_executables=(sys.executable,),
                capture_output=True,
                env=self.env,
                text=True,
                timeout_seconds=CHECK_TIMEOUT_SECONDS,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("base predates the gate", result.stdout)


if __name__ == "__main__":
    unittest.main()
