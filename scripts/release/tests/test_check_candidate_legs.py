# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Planted-case tests for the candidate leg check (ADR-2198).

Every case feeds ``check_candidate_legs.check()`` the answers a forge would give for a
synthetic candidate. The red cases are the failures this check exists for: a leg that
is skipped because its inputs did not change, a leg that failed, and a dispatch that
built some other source.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.lib import safe_subprocess  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "check_candidate_legs", ROOT / "scripts/release/check-candidate-legs.py"
)
assert _spec is not None and _spec.loader is not None
legs_check = importlib.util.module_from_spec(_spec)
sys.modules["check_candidate_legs"] = legs_check
_spec.loader.exec_module(legs_check)

SHA = "a" * 40
OTHER = "b" * 40
REPO = "vidiko/vmafx"
LEGS = json.loads((ROOT / "scripts/release/candidate-legs.json").read_text("utf-8"))["workflows"]
WINDOWS = next(entry for entry in LEGS if entry["file"] == "windows-tester-bundle.yml")
DRY_RUN = next(entry for entry in LEGS if entry["file"] == "release-dry-run.yml")
MANIFEST = ".release-please-manifest.json"


def run(run_id: int, event: str, head: str, title: str = "t", created: str = "2026-10-07") -> Any:
    return {
        "id": run_id,
        "event": event,
        "status": "completed",
        "head_sha": head,
        "head_branch": "master",
        "display_title": title,
        "created_at": created,
    }


class Forge:
    """A fake of the three endpoints the check reads."""

    def __init__(self, runs: dict[str, list[Any]], jobs: dict[int, dict[str, str]]) -> None:
        self.runs, self.jobs = runs, jobs

    def __call__(self, path: str) -> object:
        if "/runs?" in path:
            filename = re.search(r"workflows/([^/]+)/runs", path).group(1)  # type: ignore[union-attr]
            rows = self.runs.get(filename, [])
            if "head_sha=" in path:
                rows = [r for r in rows if r["head_sha"] == SHA]
            elif "event=workflow_dispatch" in path:
                rows = [r for r in rows if r["event"] == "workflow_dispatch"]
            return {"workflow_runs": rows if "page=1" in path else []}
        run_id = int(re.search(r"runs/(\d+)/jobs", path).group(1))  # type: ignore[union-attr]
        names = self.jobs.get(run_id, {})
        rows = [{"name": n, "conclusion": c} for n, c in names.items()]
        return {"jobs": rows if "page=1" in path else []}


def all_green(entry: dict[str, Any], state: str = "success") -> dict[str, str]:
    return dict.fromkeys(entry["jobs"], state)


def only_windows(forge: Forge) -> list[str]:
    problems: list[str] = legs_check.check(forge, REPO, [WINDOWS], SHA)
    return problems


class Green(unittest.TestCase):
    def test_every_leg_green_in_a_push_run_of_the_candidate_passes(self) -> None:
        forge = Forge({"windows-tester-bundle.yml": [run(1, "push", SHA)]}, {1: all_green(WINDOWS)})
        self.assertEqual(only_windows(forge), [])

    def test_a_dispatch_titled_with_the_candidate_sha_counts(self) -> None:
        title = f"Windows tester zips, source {SHA}"
        forge = Forge(
            {"windows-tester-bundle.yml": [run(2, "workflow_dispatch", OTHER, title)]},
            {2: all_green(WINDOWS)},
        )
        self.assertEqual(only_windows(forge), [])

    def test_legs_may_come_from_two_runs(self) -> None:
        half = len(WINDOWS["jobs"]) // 2
        first = dict.fromkeys(WINDOWS["jobs"][:half], "success")
        second = dict.fromkeys(WINDOWS["jobs"][half:], "success")
        forge = Forge(
            {"windows-tester-bundle.yml": [run(1, "push", SHA, created="1"), run(2, "push", SHA)]},
            {1: first, 2: second},
        )
        self.assertEqual(only_windows(forge), [])


class Red(unittest.TestCase):
    def test_receipt_rejects_non_ascii_date_before_replay(self) -> None:
        date = "\uff12\uff10\uff12\uff16-12-28"  # Fullwidth year digits.
        receipt = json.dumps({"source_commit": "a" * 40, "date": date}).encode()
        with (
            mock.patch.object(
                legs_check, "git_bytes", side_effect=[receipt, AssertionError("date accepted")]
            ),
            self.assertRaisesRegex(legs_check.LegsError, "invalid release receipt date"),
        ):
            legs_check.replay_rollover(ROOT, "base", "head", ROOT, "0.1.3")

    def test_dispatch_title_must_match_its_workflow(self) -> None:
        labels = {
            "windows-tester-bundle.yml": "Windows tester zips",
            "macos-tester-bundle.yml": "macOS tester bundle",
            "docker-publish-tester.yml": "Tester image",
        }
        for filename, expected in labels.items():
            for label in (*labels.values(), "Unrelated build", expected.lower()):
                with self.subTest(workflow=filename, label=label):
                    entry = run(2, "workflow_dispatch", OTHER, f"{label}, source {SHA}")
                    forge = Forge({filename: [entry]}, {})
                    selected = legs_check.workflow_runs(forge, REPO, filename, SHA)
                    self.assertEqual(len(selected), int(label == expected))

    def test_tester_dispatch_needs_the_protected_workflow_branch(self) -> None:
        title = f"Windows tester zips, source {SHA}"
        for branch in (None, "", "feature/example", "release-0.1.x", "refs/heads/master"):
            with self.subTest(branch=branch):
                entry = run(2, "workflow_dispatch", OTHER, title)
                if branch is None:
                    del entry["head_branch"]
                else:
                    entry["head_branch"] = branch
                forge = Forge({"windows-tester-bundle.yml": [entry]}, {2: all_green(WINDOWS)})
                self.assertEqual(len(only_windows(forge)), 1)

    def test_synthetic_merge_cannot_supply_a_failed_candidate_leg(self) -> None:
        jobs = all_green(WINDOWS)
        name = WINDOWS["jobs"][0]
        jobs[name] = "failure"
        runs = [run(1, "push", SHA), run(2, "pull_request", SHA)]
        forge = Forge({"windows-tester-bundle.yml": runs}, {1: jobs, 2: all_green(WINDOWS)})
        problems = only_windows(forge)
        self.assertEqual(len(problems), 1)
        self.assertIn(name, problems[0])

    def test_a_failed_sycl_leg_is_named(self) -> None:
        jobs = all_green(WINDOWS)
        sycl = "Build and test the zip (Windows x64-sycl)"
        jobs[sycl] = "failure"
        forge = Forge({"windows-tester-bundle.yml": [run(1, "push", SHA)]}, {1: jobs})
        problems = only_windows(forge)
        self.assertEqual(len(problems), 1)
        self.assertIn(sycl, problems[0])
        self.assertIn("failure", problems[0])

    def test_a_skipped_leg_is_not_green(self) -> None:
        """A master push skips the legs when no input changed: that proves nothing."""
        forge = Forge(
            {"windows-tester-bundle.yml": [run(1, "push", SHA)]},
            {1: all_green(WINDOWS, "skipped")},
        )
        self.assertEqual(len(only_windows(forge)), len(WINDOWS["jobs"]))

    def test_a_leg_absent_from_the_run_is_not_green(self) -> None:
        jobs = all_green(WINDOWS)
        del jobs["Verify the zip and write its SBOM (Windows x64-sycl)"]
        forge = Forge({"windows-tester-bundle.yml": [run(1, "push", SHA)]}, {1: jobs})
        self.assertEqual(len(only_windows(forge)), 1)

    def test_a_dispatch_for_another_source_proves_nothing(self) -> None:
        for title in (
            "Publish Windows Tester Bundle",
            f"Windows tester zips, source {OTHER}",
            SHA,
            f"Windows tester zips, source {SHA}~11",
            f"Windows tester zips, source refs/heads/{SHA}",
            f"Windows tester zips, source {SHA}, source {SHA}",
        ):
            with self.subTest(title=title):
                forge = Forge(
                    {"windows-tester-bundle.yml": [run(2, "workflow_dispatch", SHA, title)]},
                    {2: all_green(WINDOWS)},
                )
                self.assertEqual(len(only_windows(forge)), 1)
                self.assertIn("no completed run", only_windows(forge)[0])

    def test_a_run_of_another_commit_proves_nothing(self) -> None:
        forge = Forge(
            {"windows-tester-bundle.yml": [run(1, "push", OTHER)]}, {1: all_green(WINDOWS)}
        )
        self.assertEqual(len(only_windows(forge)), 1)

    def test_an_unfinished_run_does_not_count(self) -> None:
        pending = run(1, "push", SHA)
        pending["status"] = "in_progress"
        forge = Forge({"windows-tester-bundle.yml": [pending]}, {1: all_green(WINDOWS)})
        self.assertEqual(len(only_windows(forge)), 1)

    def test_the_whole_list_fails_without_any_run(self) -> None:
        problems = legs_check.check(Forge({}, {}), REPO, LEGS, SHA)
        self.assertEqual(len(problems), len(LEGS))

    def test_a_short_sha_is_refused(self) -> None:
        with self.assertRaises(legs_check.LegsError):
            legs_check.check(Forge({}, {}), REPO, LEGS, "abc123")

    def test_a_malformed_answer_is_refused(self) -> None:
        with self.assertRaises(legs_check.LegsError):
            legs_check.check(lambda _path: [], REPO, LEGS, SHA)

    def test_the_command_needs_a_token(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(legs_check.main(["--sha", SHA]), 2)


class DryRun(unittest.TestCase):
    """A dry run builds the commit it runs on; a pull request's run may be a partial plan."""

    def problems(self, event: str, head: str, title: str = "Release Dry Run") -> list[str]:
        forge = Forge({DRY_RUN["file"]: [run(1, event, head, title)]}, {1: all_green(DRY_RUN)})
        found: list[str] = legs_check.check(forge, REPO, [DRY_RUN], SHA)
        return found

    def test_matching_run_requires_a_valid_id(self) -> None:
        """A malformed response cannot count as candidate evidence."""
        filename = DRY_RUN["file"]
        for invalid in (None, False, True, 0, -1, "1"):
            entry = run(1, "workflow_dispatch", SHA)
            if invalid is None:
                del entry["id"]
            else:
                entry["id"] = invalid
            forge = Forge({filename: [entry]}, {})
            with self.assertRaisesRegex(legs_check.LegsError, "invalid run id"):
                legs_check.workflow_runs(forge, REPO, filename, SHA, ["workflow_dispatch"])

    def test_matching_dispatch_counts_once(self) -> None:
        """A run can be present in both the head and dispatch listings."""
        for entry in (DRY_RUN, WINDOWS):
            filename = entry["file"]
            title = "Release Dry Run" if entry == DRY_RUN else f"Windows tester zips, source {SHA}"
            forge = Forge({filename: [run(1, "workflow_dispatch", SHA, title)]}, {})
            selected = legs_check.workflow_runs(forge, REPO, filename, SHA, entry.get("events", ()))
            self.assertEqual([row["id"] for row in selected], [1])

    def test_a_full_run_on_the_candidate_counts(self) -> None:
        for event in ("workflow_dispatch", "schedule"):
            with self.subTest(event=event):
                self.assertEqual(self.problems(event, SHA), [])

    def test_a_pull_request_run_does_not_count(self) -> None:
        self.assertEqual(len(self.problems("pull_request", SHA)), 1)

    def test_a_run_of_another_commit_does_not_count_even_when_titled_for_this_one(self) -> None:
        self.assertEqual(len(self.problems("workflow_dispatch", OTHER, f"dry run {SHA}")), 1)


class QueueCut(unittest.TestCase):
    """In the merge queue the check is about the queue's base, and only for a cut (ADR-3672)."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.git("init", "-q")
        self.make_cut(archive=False)

    def release_script(self, name: str, *args: str) -> None:
        safe_subprocess.run(
            ["bash", str(self.root / "scripts/release" / name), *args],
            allowed_executables={"bash"},
            env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"},
            check=True,
            timeout_seconds=60,
        )

    def make_cut(self, archive: bool, threshold: int | None = None) -> None:
        scripts = self.root / "scripts/release"
        scripts.mkdir(parents=True, exist_ok=True)
        (self.root / "scripts/docs").mkdir(exist_ok=True)
        shutil.copy(ROOT / "scripts/docs/check_doc_links.py", self.root / "scripts/docs")
        for name in (
            "concat-changelog-fragments.sh",
            "rollover-changelog-fragments.sh",
            "archive_links.py",
        ):
            shutil.copy(ROOT / "scripts/release" / name, scripts)
        package: dict[str, Any] = {
            "extra-files": ["version.py"],
            "draft": True,
            "force-tag-creation": True,
        }
        config: dict[str, Any] = {"packages": {".": package}}
        fragment = self.root / "changelog.d/fixed/issue.md"
        fragment.parent.mkdir(parents=True, exist_ok=True)
        fragment.write_text("- Preserve the score.\n" * (402 if archive else 2 if threshold else 1))
        if archive:
            config.update({"_comment_bootstrap_sha": "one-shot", "bootstrap-sha": SHA})
            config["packages"]["."].update(
                {"release-as": "0.1.3", "_comment_release_as": "one-shot"}
            )
            exceptions = (
                self.root / ".config/lint-exceptions.d/changelog-fragment-evidence-link.toml"
            )
            exceptions.parent.mkdir(parents=True)
            exceptions.write_text(
                '# Old exceptions\n\n[[exception]]\npath = "changelog.d/fixed/issue.md"\n'
            )
        (self.root / "release-please-config.json").write_text(json.dumps(config))
        (self.root / "version.py").write_text("version = '0.1.2'  # x-release-please-version\n")
        (self.root / "CHANGELOG.md").write_text("# Log\n\n## [Unreleased]\n")
        self.git("add", ".")
        self.base = self.commit(MANIFEST, '{".": "0.1.2"}')
        self.other = self.commit("README.md", "text")
        (self.root / "version.py").write_text("version = '0.1.3'  # x-release-please-version\n")
        # Release preparation renders fragments, even when the parent view is stale.
        self.release_script("concat-changelog-fragments.sh", "--write")
        self.git("add", "version.py", "CHANGELOG.md")
        self.commit(MANIFEST, '{".": "0.1.3"}')
        options = [] if threshold is None else ["--archive-over", str(threshold)]
        self.release_script(
            "rollover-changelog-fragments.sh",
            "--version",
            "0.1.3",
            "--date",
            "2026-12-28",
            *options,
        )
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "roll over the changelog")
        # A queue merge has the tested candidate first and the release branch second.
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.cut = self.git("commit-tree", tree, "-p", self.other, "-p", "HEAD", "-m", "queue")
        self.git("reset", "--hard", self.cut)

    def test_receipt_source_must_survive_a_fresh_fetch(self) -> None:
        tree = self.git("rev-parse", f"{self.cut}^{{tree}}")
        orphan = self.git("commit-tree", tree, "-p", self.other, "-m", "cut without source")
        for branch, head, valid in (("cut", self.cut, True), ("missing-source", orphan, False)):
            self.git("branch", branch, head)
            with self.subTest(branch=branch), tempfile.TemporaryDirectory() as directory:
                self.git("clone", "--no-local", "--single-branch", "-b", branch, ".", directory)
                with mock.patch.object(self, "root", Path(directory)):
                    code, check = self.main(self.other, head, [])
                if valid:
                    self.assertEqual(code, 0)
                    check.assert_called_once()
                else:
                    self.assertNotEqual(code, 0)
                    check.assert_not_called()

    def test_large_inline_rollover(self) -> None:
        self.git("reset", "--hard", self.base)
        self.make_cut(archive=True, threshold=0)
        self.assertFalse((self.root / "docs/changelog-archive/0.1.3.md").exists())
        self.assertEqual(self.main(self.other, self.cut, [])[0], 0)

    def test_short_archived_rollover(self) -> None:
        self.git("reset", "--hard", self.base)
        self.make_cut(archive=False, threshold=1)
        self.assertTrue((self.root / "docs/changelog-archive/0.1.3.md").is_file())
        self.assertEqual(self.main(self.other, self.cut, [])[0], 0)

    def test_archived_rollover_and_cleanup_must_match_parent(self) -> None:
        self.git("reset", "--hard", self.base)
        self.make_cut(archive=True)
        self.assertEqual(self.main(self.other, self.cut, [])[0], 0)
        for path in (
            "docs/changelog-archive/0.1.3.md",
            ".config/lint-exceptions.d/changelog-fragment-evidence-link.toml",
        ):
            with self.subTest(path=path):
                self.git("reset", "--hard", self.cut)
                (self.root / path).write_text("unrelated change")
                self.git("add", path)
                self.git("commit", "-q", "--amend", "--no-edit")
                code, check = self.main(self.other, self.git("rev-parse", "HEAD"), [])
                self.assertEqual(code, 2)
                check.assert_not_called()

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        done = safe_subprocess.run(
            ["git", "-C", str(self.root), *identity, *args],
            allowed_executables={"git"},
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout_seconds=60,
        )
        return str(done.stdout).strip()

    def commit(self, name: str, text: str) -> str:
        (self.root / name).write_text(text, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", f"change {name}")
        return self.git("rev-parse", "HEAD")

    def main(self, base: str, head: str, problems: list[str]) -> tuple[int, mock.MagicMock]:
        with (
            mock.patch.object(legs_check, "ROOT", self.root),
            mock.patch.object(legs_check, "check", return_value=problems) as check,
            mock.patch.dict(os.environ, {"GH_TOKEN": SHA}),
        ):
            return (
                legs_check.main(
                    ["--sha", base, "--cut-head", head, "--cut-target", "refs/heads/release-0.1.x"]
                ),
                check,
            )

    def test_a_queue_entry_without_a_cut_reads_no_leg(self) -> None:
        code, check = self.main(self.base, self.other, ["red"])
        self.assertEqual(code, 0)
        check.assert_not_called()

    def test_a_cut_is_checked_on_the_base_of_the_queue(self) -> None:
        code, check = self.main(self.other, self.cut, ["red"])
        self.assertEqual(code, 1)
        self.assertEqual(check.call_args.args[-1], self.other)
        self.assertEqual(self.main(self.other, self.cut, [])[0], 0)

    def test_publication_settings_are_explicit_booleans(self) -> None:
        for name in ("draft", "force-tag-creation"):
            for value in (None, False, 1, "true"):
                with self.subTest(name=name, value=value):
                    package: dict[str, Any] = {
                        "extra-files": ["version.py"],
                        "draft": True,
                        "force-tag-creation": True,
                    }
                    if value is None:
                        del package[name]
                    else:
                        package[name] = value
                    config = json.dumps({"packages": {".": package}}).encode()
                    with self.assertRaises(legs_check.LegsError):
                        legs_check.release_markers(config)

    def test_master_cannot_claim_a_maintenance_tag(self) -> None:
        legs_check.check_release_target("release-0.1.x", "0.1.2", "0.1.3")
        for branch in ("master", "refs/heads/master"):
            for version in ("0.1.3", "0.1.4", "0.1.3-rc.1"):
                with self.subTest(branch=branch, version=version):
                    with self.assertRaisesRegex(legs_check.LegsError, "reserved"):
                        legs_check.check_release_target(branch, "0.1.2", version)

    def test_protected_target_limits_versions(self) -> None:
        for target in ("release-0.1.x", "refs/heads/release-0.1.x"):
            legs_check.check_release_target(target, "0.1.2", "0.1.3")
            for version in ("0.1.1", "0.1.2", "0.1.4", "0.2.0", "0.1.3-rc.1", "0.1.03"):
                with self.subTest(target=target, version=version):
                    with self.assertRaises(legs_check.LegsError):
                        legs_check.check_release_target(target, "0.1.2", version)
        legs_check.check_release_target("master", "0.1.2", "0.2.0")
        for version in ("0.2.0-rc.1", "1.0.0-rc.0", "1.0.0-rc.1", "1.0.0-rc.2", "1.0.0-rc.3"):
            with self.subTest(version=version), self.assertRaises(legs_check.LegsError):
                legs_check.check_release_target("master", "0.1.2", version)
        legs_check.check_release_target("master", "0.1.2", "1.0.0-rc.4")
        legs_check.check_release_target("master", "1.0.0-rc.4", "1.0.0-rc.5")
        legs_check.check_release_target("refs/heads/master", "1.0.0-rc.4", "1.0.0")
        for target in ("", "refs/tags/master", "release-0.2.x", "MASTER"):
            with self.assertRaises(legs_check.LegsError):
                legs_check.check_release_target(target, "0.1.2", "0.1.3")
        with self.assertRaises(legs_check.LegsError):
            legs_check.check_release_target("master", "0.2.0", "0.2.0-rc.1")

    def test_wrong_release_line_is_rejected_before_tester_evidence(self) -> None:
        with mock.patch.object(
            legs_check,
            "check_release_target",
            side_effect=legs_check.LegsError("wrong release line"),
        ) as target:
            code, check = self.main(self.other, self.cut, [])
        self.assertEqual(code, 2)
        target.assert_called_once_with("refs/heads/release-0.1.x", "0.1.2", "0.1.3")
        check.assert_not_called()

    def test_rejects_source_or_incomplete_rollover_in_a_single_cut(self) -> None:
        receipt = "changelog.d/releases/0.1.3.json"
        source = json.loads((self.root / receipt).read_text())
        wrong_digest = source.copy()
        wrong_digest["rendered_sha256"] = "0" * 64
        for path, replacement in (
            (receipt, '{"version":"0.1.3"}'),
            (receipt, json.dumps(wrong_digest)),
            (receipt, json.dumps(dict(source, source_commit="0" * 40))),
            (receipt, json.dumps(dict(source, source_commit=self.base))),
            (receipt, json.dumps(dict(source, source_commit=self.other))),
            ("CHANGELOG.md", "## [Unreleased]\n\n## [0.1.3] - 2026-12-28\n"),
            ("application.py", "unverified = True"),
            ("version.py", "version = '0.1.3'  # x-release-please-version\nextra = True\n"),
            ("changelog.d/releases/0.1.3.json", None),
            ("changelog.d/releases/0.1.3.json", '{"version":"0.1.2"}'),
            ("CHANGELOG.md", "## [Unreleased]\n"),
            ("release-please-config.json", '{"packages":{".":{"extra-files":[]}}}'),
        ):
            with self.subTest(path=path, replacement=replacement):
                self.git("reset", "--hard", self.cut)
                if replacement is None:
                    (self.root / path).unlink()
                else:
                    (self.root / path).write_text(replacement)
                self.git("add", "--", path)
                self.git("commit", "-q", "--amend", "--no-edit")
                code, check = self.main(self.other, self.git("rev-parse", "HEAD"), [])
                self.assertEqual(code, 2)
                check.assert_not_called()

    def test_receipt_must_keep_the_changelog_mode(self) -> None:
        receipt = "changelog.d/releases/0.1.3.json"
        source = json.loads((self.root / receipt).read_text())
        self.git("reset", "--hard", source["source_commit"])
        self.git("update-index", "--chmod=+x", "CHANGELOG.md")
        self.git("commit", "-q", "--amend", "--no-edit")
        source["source_commit"] = self.git("rev-parse", "HEAD")
        self.git("reset", "--hard", self.cut)
        (self.root / receipt).write_text(json.dumps(source))
        self.git("add", "--", receipt)
        self.git("commit", "-q", "--amend", "--no-edit")
        code, check = self.main(self.other, self.git("rev-parse", "HEAD"), [])
        self.assertEqual(code, 2)
        check.assert_not_called()

    def test_a_new_candidate_requires_a_fresh_rollover(self) -> None:
        self.git("reset", "--hard", self.other)
        fresh = self.commit("README.md", "later change")
        self.git("merge", "--squash", self.cut)
        self.git("commit", "-q", "-m", "stale rollover")
        code, check = self.main(fresh, self.git("rev-parse", "HEAD"), [])
        self.assertEqual(code, 2)
        check.assert_not_called()

    def test_a_cut_batched_with_other_changes_refuses_stale_evidence(self) -> None:
        code, check = self.main(self.base, self.cut, [])
        self.assertEqual(code, 2)
        check.assert_not_called()
        after = self.commit("README.md", "later change")
        code, check = self.main(self.other, after, [])
        self.assertEqual(code, 2)
        check.assert_not_called()

    def test_the_repository_of_a_calling_git_hook_is_not_read(self) -> None:
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.root / "elsewhere")}):
            self.assertEqual(self.main(self.other, self.cut, ["red"])[0], 1)

    def test_a_commit_that_cannot_be_read_is_an_error(self) -> None:
        for head in (OTHER, "", "HEAD"):
            with self.subTest(head=head):
                self.assertEqual(self.main(self.base, head, [])[0], 2)

    def test_the_job_every_queue_run_owes_asks_for_the_cut(self) -> None:
        name = "Standards & Invariant Verification Gate"
        text = (ROOT / ".github/workflows/standards-gate.yml").read_text("utf-8")
        jobs = yaml.safe_load(text)["jobs"].values()
        job = next(j for j in jobs if j.get("name") == name)
        step = next(s for s in job["steps"] if "check-candidate-legs.py" in s.get("run", ""))
        self.assertEqual(step["if"], "github.event_name == 'merge_group'")
        self.assertNotIn("continue-on-error", step)
        self.assertIn('--sha "$BASE_SHA" --cut-head "$HEAD_SHA"', step["run"])
        self.assertEqual(step["env"]["CUT_TARGET"], "${{ github.event.merge_group.base_ref }}")
        self.assertIn('--cut-target "$CUT_TARGET"', step["run"])
        self.assertEqual(step["env"]["BASE_SHA"], "${{ github.event.merge_group.base_sha }}")
        self.assertEqual(step["env"]["HEAD_SHA"], "${{ github.event.merge_group.head_sha }}")
        self.assertEqual(job["permissions"], {"contents": "read", "actions": "read"})
        aggregator = (ROOT / ".github/workflows/required-aggregator.yml").read_text("utf-8")
        owed = re.search(r"const pullRequestOnly = [^;]*;", aggregator)
        assert owed is not None
        self.assertNotIn(name, owed.group(0))


class Declaration(unittest.TestCase):
    """The list names jobs that exist: a renamed leg must not silently fall out of the cut check."""

    def test_every_listed_job_is_defined_by_its_workflow(self) -> None:
        for entry in LEGS:
            workflow = yaml.safe_load((ROOT / ".github/workflows" / entry["file"]).read_text())
            templates = [str(job.get("name", "")) for job in workflow["jobs"].values()]
            patterns = [
                re.compile(
                    "^" + ".+".join(re.escape(p) for p in re.split(r"\$\{\{[^}]*\}\}", t)) + "$"
                )
                for t in templates
            ]
            for job in entry["jobs"]:
                with self.subTest(workflow=entry["file"], job=job):
                    self.assertTrue(any(p.match(job) for p in patterns), job)

    def test_every_windows_leg_is_listed(self) -> None:
        text = (ROOT / ".github/workflows/windows-tester-bundle.yml").read_text()
        legs = re.search(r"verify_matrix='\{\"name\":\[([^\]]*)\]\}'", text)
        assert legs is not None
        names = re.findall(r'"([^"]+)"', legs.group(1))
        self.assertEqual(sorted(names), ["arm64", "x64", "x64-cuda", "x64-sycl"])
        for name in names:
            self.assertIn(f"Build and test the zip (Windows {name})", WINDOWS["jobs"])
            self.assertIn(f"Verify the zip and write its SBOM (Windows {name})", WINDOWS["jobs"])

    def test_dispatches_name_their_source_in_the_run_title(self) -> None:
        for entry in LEGS:
            if "events" in entry:  # it builds the commit it runs on and takes no ref
                continue
            text = (ROOT / ".github/workflows" / entry["file"]).read_text()
            with self.subTest(workflow=entry["file"]):
                label = legs_check.TESTER_LABELS[entry["file"]]
                self.assertIn(f"format('{label}, source {{0}}', github.event.inputs.ref", text)
                self.assertRegex(
                    text, r"(?m)^run-name: .*, source \{0\}.*github\.event\.inputs\.ref"
                )


if __name__ == "__main__":
    unittest.main()
