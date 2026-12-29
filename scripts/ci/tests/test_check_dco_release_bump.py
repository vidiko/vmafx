#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Pre-push skip of an already-pushed release-please version bump (ADR-3661).

The release flow finalizes a release pull request with a maintainer's changelog
rollover on top of the release bot's version bump. The pre-push ``dco-sign-off``
hook refused that push on release pull request #3877 because the bump commit,
already on the remote branch, is bot-authored. Only that exact bump, already
reachable from the remote ref, is skipped; every outgoing commit is still judged.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.ci.tests import check_dco_fixture as fx  # noqa: E402
from scripts.lib.safe_subprocess import TextCommandResult, run  # noqa: E402

MARKERS = ("core/meson.build", "README.md")
MANIFEST = ".release-please-manifest.json"
SUBJECT = "chore(master): release 0.1.1"
REVIEW_BOT = ("coderabbitai[bot]", "136622811+coderabbitai[bot]@users.noreply.github.com")


def push_to(
    repo: fx.Repo,
    from_ref: str | None,
    *,
    branch: str = "release",
    tracking: str | None = "",
    push_url: str | None = None,
    base: str = "main",
) -> TextCommandResult:
    """Run the gate as pre-commit runs it for a push of ``release`` to ``origin/<branch>``.

    ``origin`` is a bare repository beside the fixture. ``tracking`` puts ``<branch>``
    there: empty means ``from_ref`` (an existing destination whose tip pre-commit
    exported), None leaves the remote without it (a new destination, where pre-commit
    derives ``from_ref`` from every remote-tracking ref).
    """
    remote = repo.bare_origin()
    tip = from_ref if tracking == "" else tracking
    if tip:
        repo.git(["push", "-q", "--force", str(remote), f"{tip}:refs/heads/{branch}"])
    env = fx.clean_env()
    env.update(
        PRE_COMMIT_REMOTE_NAME="origin",
        PRE_COMMIT_REMOTE_URL=str(remote) if push_url is None else push_url,
        PRE_COMMIT_REMOTE_BRANCH=f"refs/heads/{branch}",
    )
    if from_ref is not None:
        env["PRE_COMMIT_FROM_REF"] = from_ref
    return run(
        [sys.executable, "-I", str(fx.GATE), "--merge-base", base],
        allowed_executables=(sys.executable,),
        cwd=repo.path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout_seconds=fx.SCRIPT_TIMEOUT_S,
    )


def write_paths(repo: fx.Repo, paths: tuple[str, ...], text: str) -> None:
    """Write ``text`` into each repository-relative path."""
    for rel in paths:
        target = repo.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def commit_paths(
    repo: fx.Repo,
    paths: tuple[str, ...],
    message: str,
    ident: tuple[str, str],
    *,
    signoff: bool = False,
) -> str:
    """Commit changes to exactly ``paths`` as ``ident`` and return the revision."""
    parent = repo.git(["rev-parse", "HEAD"], ident).strip()
    write_paths(repo, paths, f"{message}\n{parent}\n")
    repo.git(["add", "--", *paths], ident)
    flags = ["-s"] if signoff else []
    repo.git(["commit", "-q", *flags, "-F", "-"], ident, stdin=message)
    return repo.git(["rev-parse", "HEAD"], ident).strip()


class ReleaseBumpPrePushTest(unittest.TestCase):
    """A pushed bump passes only in its exact shape; anything else stays refused."""

    def setUp(self) -> None:
        """Create ``main`` with a release config and a ``release`` branch from it."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = fx.Repo(Path(tmp.name))
        config = {"packages": {".": {"extra-files": [MARKERS[0], {"path": MARKERS[1]}]}}}
        (self.repo.path / "release-please-config.json").write_text(
            json.dumps(config), encoding="utf-8", newline="\n"
        )
        write_paths(self.repo, (*MARKERS, MANIFEST), "0.1.0\n")
        self.repo.git(["add", "-A"])
        self.repo.git(["commit", "-q", "-s", "-m", "chore: add release config"])
        self.repo.git(["checkout", "-q", "-b", "release"])

    def bump(
        self,
        paths: tuple[str, ...] = (*MARKERS, MANIFEST),
        message: str = SUBJECT,
        ident: tuple[str, str] = fx.RELEASE_BOT_IDENT,
    ) -> str:
        """Commit a version bump as release-please writes it: unsigned, subject only."""
        return commit_paths(self.repo, paths, message, ident)

    def rollover(self) -> str:
        """Commit the maintainer's signed rollover on top."""
        return commit_paths(
            self.repo, ("CHANGELOG.md",), "chore(release): roll over", fx.HUMAN, signoff=True
        )

    def assert_refused(self, bump: str, from_ref: str | None) -> None:
        """The bump is judged and refused as a bot author outside its branch."""
        done = push_to(self.repo, from_ref)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(bump[:10], done.stdout)
        self.assertNotIn(f"dco: skip {bump[:12]}", done.stdout)

    def test_positive_pushed_bump_under_signed_rollover_passes(self) -> None:
        """The #3877 shape: pushed bump, signed rollover on top."""
        bump = self.bump()
        self.rollover()
        done = push_to(self.repo, bump)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"dco: skip {bump[:12]} {SUBJECT}", done.stdout)
        self.assertIn("PASS - 1 commit(s)", done.stdout)

    def maintenance_squash(self) -> str:
        """Mirror the bot author and human landing trailers of v0.1.2."""
        self.repo.git(["update-ref", "refs/remotes/origin/master", "HEAD"])
        return self.bump(
            paths=(MANIFEST, "CHANGELOG.md", "changelog.d/releases/0.1.3.json"),
            message=(
                "chore(release-0.1.x): release 0.1.3 (#1)\n\n"
                "Signed-off-by: lusoris <lusoris@proton.me>\n"
                "Co-authored-by: lusoris <lusoris@proton.me>"
            ),
        )

    def test_human_fix_after_landed_maintenance_release(self) -> None:
        """A release on the protected maintenance ref is inherited history."""
        squash = self.maintenance_squash()
        self.repo.git(["update-ref", "refs/remotes/origin/release-0.1.x", squash])
        self.rollover()
        done = push_to(self.repo, None, base="origin/release-0.1.x")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS - 1 commit(s)", done.stdout)

    def test_master_checks_imported_maintenance_squash(self) -> None:
        """A commit unique to the maintenance line is new to master."""
        squash = self.maintenance_squash()
        self.repo.git(["update-ref", "refs/remotes/origin/release-0.1.x", squash])
        self.rollover()
        done = push_to(self.repo, None, base="origin/master")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(squash[:10], done.stdout)

    def test_pre_pr_maintenance_target_must_match_live_tip(self) -> None:
        squash = self.maintenance_squash()
        self.repo.git(["update-ref", "refs/remotes/origin/release-0.1.x", squash])
        self.rollover()
        target = "refs/remotes/origin/release-0.1.x"
        stale = push_to(self.repo, None, base=target)
        self.assertEqual(stale.returncode, 2, stale.stderr)
        self.assertIn(
            "refs/heads/release-0.1.x:refs/remotes/origin/release-0.1.x",
            stale.stderr + stale.stdout,
        )
        self.repo.git(["push", "-q", "origin", f"{squash}:refs/heads/release-0.1.x"])
        done = push_to(self.repo, None, base=target)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS - 1 commit(s)", done.stdout)
        commit_paths(self.repo, ("CHANGELOG.md",), "chore: unsigned", fx.HUMAN)
        refused = push_to(self.repo, None, base=target)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn(
            f'base=$(git merge-base {squash} HEAD) && git rebase --signoff --gpg-sign "$base"',
            refused.stdout,
        )
        self.assertNotIn("origin/master", refused.stdout)

    def test_unlanded_squash_stays_refused(self) -> None:
        """Matching a squash subject or a lookalike branch is insufficient."""
        squash = self.maintenance_squash()
        self.repo.git(["update-ref", "refs/remotes/origin/release-0.1.xx", squash])
        self.rollover()
        done = push_to(self.repo, None, base="origin/master")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(squash[:10], done.stdout)

    def test_maintenance_release_subject(self) -> None:
        """Allow the release bot to refresh the patch line."""
        bump = self.bump(message="chore(release-0.1.x): release 0.1.3")
        self.rollover()
        done = push_to(self.repo, bump)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_lookalike_release_subject_is_refused(self) -> None:
        """Require literal dots in the maintenance branch name."""
        bump = self.bump(message="chore(release-0x1xx): release 0.1.3")
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_bump_not_on_remote_is_refused(self) -> None:
        """Planted: the same bump as outgoing work (no remote ref) is still refused."""
        bump = self.bump()
        self.rollover()
        self.assert_refused(bump, None)

    def test_planted_bump_above_remote_ref_is_refused(self) -> None:
        """Planted: a bump made after the remote ref is outgoing and refused."""
        pushed = self.rollover()
        bump = self.bump()
        self.assert_refused(bump, pushed)

    def test_planted_unlisted_path_is_refused(self) -> None:
        """Planted: a pushed bot commit touching a path outside the markers is refused."""
        bump = self.bump(paths=(MARKERS[0], "scripts/run.sh"))
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_config_change_is_refused(self) -> None:
        """Planted: a bot commit that edits the release config itself is refused."""
        bump = self.bump(paths=(MANIFEST, "release-please-config.json"))
        self.rollover()
        self.assert_refused(bump, bump)

    def set_config(self, config: object) -> None:
        """Replace the release config on ``release`` with a signed human commit."""
        (self.repo.path / "release-please-config.json").write_text(
            json.dumps(config), encoding="utf-8", newline="\n"
        )
        self.repo.git(["add", "release-please-config.json"])
        self.repo.git(["commit", "-q", "-s", "-m", "chore: change release config"])

    def test_planted_self_listing_config_edit_is_refused(self) -> None:
        """Planted: a valid config that lists itself cannot be edited by a skipped bump."""
        own = [MARKERS[0], "release-please-config.json"]
        self.set_config({"packages": {".": {"extra-files": own}}})
        bump = commit_paths(
            self.repo, (MANIFEST,), SUBJECT, fx.RELEASE_BOT_IDENT
        )  # marker-only bump under the self-listing config still passes
        self.rollover()
        done = push_to(self.repo, bump)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        wider = {"packages": {".": {"extra-files": [*own, "scripts/run.sh"]}}}
        (self.repo.path / "release-please-config.json").write_text(
            json.dumps(wider), encoding="utf-8", newline="\n"
        )
        write_paths(self.repo, ("scripts/run.sh",), "widened\n")
        self.repo.git(["add", "-A"], fx.RELEASE_BOT_IDENT)
        self.repo.git(["commit", "-q", "-F", "-"], fx.RELEASE_BOT_IDENT, stdin=SUBJECT)
        edit = self.repo.git(["rev-parse", "HEAD"]).strip()
        self.rollover()
        self.assert_refused(edit, edit)

    def test_planted_object_valued_extra_files_is_refused(self) -> None:
        """Planted: ``extra-files`` as an object is malformed, not a list of its keys."""
        self.set_config({"packages": {".": {"extra-files": {MARKERS[1]: True}}}})
        bump = self.bump(paths=(MANIFEST, MARKERS[1]))
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_non_object_package_is_refused(self) -> None:
        """Planted: a package that is not an object exempts nothing."""
        self.set_config({"packages": {".": [MARKERS[0]]}})
        bump = self.bump(paths=(MANIFEST,))
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_other_subject_is_refused(self) -> None:
        """Planted: a pushed release-bot commit with another subject is refused."""
        bump = self.bump(message="chore: bump versions")
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_extra_body_is_refused(self) -> None:
        """Planted: the release subject plus a body line is refused."""
        bump = self.bump(message=f"{SUBJECT}\n\nCo-authored-by: someone <a@example.org>")
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_other_bot_is_refused(self) -> None:
        """Planted: another bot with the exact release shape is refused (#3426)."""
        bump = self.bump(ident=REVIEW_BOT)
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_missing_config_is_refused(self) -> None:
        """Planted: without a release config in the bump's tree nothing is exempt."""
        self.repo.git(["rm", "-q", "release-please-config.json"])
        self.repo.git(["commit", "-q", "-s", "-m", "chore: drop config"])
        bump = self.bump()
        self.rollover()
        self.assert_refused(bump, bump)

    def test_planted_deeply_nested_config_exempts_nothing(self) -> None:
        """Planted: a config too deep for the JSON decoder is malformed, not a crash."""
        nested = "[" * 200_000 + "]" * 200_000
        (self.repo.path / "release-please-config.json").write_text(
            nested, encoding="utf-8", newline="\n"
        )
        self.repo.git(["add", "release-please-config.json"])
        self.repo.git(["commit", "-q", "-s", "-m", "chore: nest config"])
        bump = self.bump()
        self.rollover()
        self.assert_refused(bump, bump)
        self.assertNotIn("RecursionError", push_to(self.repo, bump).stderr)

    def test_planted_oversized_config_read_judges_the_bump(self) -> None:
        """Planted: a config past the read bound denies only the skip; the judge still runs."""
        config = {
            "packages": {".": {"extra-files": [MARKERS[0], {"path": MARKERS[1]}]}},
            "padding": "x" * 800_000,
        }
        (self.repo.path / "release-please-config.json").write_text(
            json.dumps(config), encoding="utf-8", newline="\n"
        )
        self.repo.git(["add", "release-please-config.json"])
        self.repo.git(["commit", "-q", "-s", "-m", "chore: pad config"])
        bump = self.bump()
        self.rollover()
        done = push_to(self.repo, bump)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("release-bump shape could not be read", done.stdout)
        self.assertIn(bump[:10], done.stdout)
        self.assertNotIn("MAX_COMMIT_LOG_BYTES", done.stdout + done.stderr)

    def test_planted_outgoing_bot_does_not_become_the_opener(self) -> None:
        """Planted: an outgoing allow-listed bot commit above the skipped bump stays refused."""
        bump = self.bump()
        bot = commit_paths(
            self.repo, ("renovate.json",), "chore(deps): update", fx.BOT_IDENT, signoff=True
        )
        done = push_to(self.repo, bump)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(f"dco: skip {bump[:12]}", done.stdout)
        self.assertIn(bot[:10], done.stdout)
        self.assertIn("not the branch opener", done.stdout)

    def test_planted_new_destination_fallback_base_is_refused(self) -> None:
        """Planted: a new destination whose fallback base reaches a bump on another branch."""
        bump = self.bump()
        self.repo.git(["update-ref", "refs/remotes/origin/other", bump])
        top = self.rollover()
        done = push_to(self.repo, bump, branch="fresh", tracking=None)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)
        self.assertIn(bump[:10], done.stdout)
        self.assertNotIn(top[:10] + " chore(release)", done.stdout)

    def test_planted_pushed_ref_not_the_destination_tip_is_refused(self) -> None:
        """Planted: a pushed ref that differs from the destination's tracking tip."""
        bump = self.bump()
        self.rollover()
        done = push_to(self.repo, bump, tracking=self.repo.base)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)

    def test_planted_stale_tracking_ref_of_deleted_destination_is_refused(self) -> None:
        """Planted: the server deleted the destination; the local tracking ref still names the bump."""
        bump = self.bump()
        self.repo.git(["update-ref", "refs/remotes/origin/release", bump])
        self.rollover()
        done = push_to(self.repo, bump, tracking=None)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)
        self.assertNotIn(f"dco: skip {bump[:12]}", done.stdout)

    def test_planted_fetch_endpoint_bump_absent_at_push_endpoint_is_refused(self) -> None:
        """Planted: the fetch URL holds the bump, the push URL has no destination branch."""
        bump = self.bump()
        self.rollover()
        push_endpoint = self.repo.bare_repo(".push.git")
        done = push_to(self.repo, bump, push_url=str(push_endpoint))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)
        self.assertNotIn(f"dco: skip {bump[:12]}", done.stdout)

    def test_planted_missing_push_url_is_refused(self) -> None:
        """Planted: without a push URL nothing is skipped."""
        bump = self.bump()
        self.rollover()
        done = push_to(self.repo, bump, push_url="")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)

    def test_planted_option_push_url_is_refused(self) -> None:
        """Planted: a push URL that reads as an option is never passed to Git."""
        bump = self.bump()
        self.rollover()
        marker = self.repo.path / "upload-pack-ran"
        done = push_to(self.repo, bump, push_url=f"--upload-pack=touch {marker}")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)
        self.assertFalse(marker.exists())

    def test_planted_oversized_destination_read_withholds_without_failing(self) -> None:
        """Planted: an ls-remote read past MAX_LS_REMOTE_BYTES withholds the skip only."""
        bump = self.bump()
        self.rollover()
        remote = self.repo.bare_origin()
        # ls-remote matches by trailing path components: each ref below matches the pattern.
        refs = "".join(
            f"create refs/heads/n{i:04d}/refs/heads/release {bump}\n" for i in range(1200)
        )
        self.repo.git(["push", "-q", str(remote), f"{bump}:refs/heads/release"])
        self.repo.git([f"--git-dir={remote}", "update-ref", "--stdin"], stdin=refs)
        done = push_to(self.repo, bump, tracking=None)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("could not be read", done.stdout)
        self.assertIn("skip withheld", done.stdout)
        self.assertNotIn("MAX_LS_REMOTE_BYTES", done.stderr)

    def test_planted_non_utf8_destination_read_withholds_without_failing(self) -> None:
        """Planted: a matching ref name that is not UTF-8 withholds the skip only."""
        bump = self.bump()
        self.rollover()
        remote = self.repo.bare_origin()
        self.repo.git(["push", "-q", str(remote), f"{bump}:refs/heads/release"])
        # A loose ref whose name ends in the destination pattern but holds byte 0xff
        # (os.fsdecode keeps it as a surrogate, which the file system writes back as 0xff).
        ref_dir = remote / "refs" / "heads" / os.fsdecode(b"\xff") / "refs" / "heads"
        ref_dir.mkdir(parents=True, exist_ok=True)
        (ref_dir / "release").write_text(bump + "\n", encoding="ascii")
        done = push_to(self.repo, bump, tracking=None)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("could not be read", done.stdout)
        self.assertIn("skip withheld", done.stdout)
        self.assertNotIn("Traceback", done.stderr)

    def test_planted_separator_ref_does_not_pose_as_destination(self) -> None:
        """Planted: a ref name holding U+2028 never yields a fragment equal to the destination."""
        bump = self.bump()
        self.rollover()
        remote = self.repo.bare_origin()
        name = "refs/heads/release\u2028/refs/heads/release"
        ref_dir = remote / "refs" / "heads" / "release\u2028" / "refs" / "heads"
        ref_dir.mkdir(parents=True, exist_ok=True)
        (ref_dir / "release").write_text(bump + "\n", encoding="ascii")
        listed = self.repo.git(["ls-remote", str(remote)])
        self.assertIn(name, listed)
        done = push_to(self.repo, bump, tracking=None)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)
        self.assertNotIn(f"dco: skip {bump[:12]}", done.stdout)

    def test_planted_no_destination_is_refused(self) -> None:
        """Planted: without pre-commit's destination variables nothing is skipped."""
        bump = self.bump()
        self.rollover()
        env = fx.clean_env()
        env["PRE_COMMIT_FROM_REF"] = bump
        done = run(
            [sys.executable, "-I", str(fx.GATE), "--merge-base", "main"],
            allowed_executables=(sys.executable,),
            cwd=self.repo.path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=fx.SCRIPT_TIMEOUT_S,
        )
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("skip withheld", done.stdout)

    def test_negative_unsigned_outgoing_commit_still_refused(self) -> None:
        """Skipping the pushed bump does not relax the commits pushed on top."""
        bump = self.bump()
        top = commit_paths(self.repo, ("CHANGELOG.md",), "chore: unsigned", fx.HUMAN)
        done = push_to(self.repo, bump)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(f"dco: skip {bump[:12]}", done.stdout)
        self.assertIn(top[:10], done.stdout)
        self.assertIn("Signed-off-by", done.stdout)

    def test_planted_non_ascii_digits_are_refused(self) -> None:
        """Planted: a subject spelled with non-ASCII digits is not the release shape."""
        bump = self.bump(message="chore(master): release \u0660.\u0661.\u0661")
        self.rollover()
        self.assert_refused(bump, bump)

    def test_boundary_rc_version_bump_passes(self) -> None:
        """A release-candidate bump subject is the same release-please shape."""
        bump = self.bump(message="chore(master): release 1.0.0-rc.1")
        self.rollover()
        done = push_to(self.repo, bump)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
