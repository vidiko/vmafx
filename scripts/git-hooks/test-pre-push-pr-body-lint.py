#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Exercise the PR-body hook's metadata lookup and its two exemptions.

The lookup must stay bounded and fail closed. Both exemptions must accept
exactly what CI's Deliverables Checklist accepts. The release-PR exemption
(ADR-1151) takes a ``release-please--`` head ref authored by a bot, as judged
by the shared ``scripts/ci/release-pr-exempt.sh`` predicate. The dependency-PR
exemption (ADR-1152) takes a bot PR that changes only dependency manifests,
lockfiles and image pins, as judged by ``scripts/ci/classify-dependency-pr.sh``.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import os
import shutil
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

SCRIPT = Path(__file__).with_name("pre-push-pr-body-lint.sh").resolve()
HOOK_DEADLINE_SECONDS = 20
EXEMPTION = SCRIPT.parents[2] / "scripts/ci/release-pr-exempt.sh"
DEPENDENCY_CLASSIFIER = SCRIPT.parents[2] / "scripts/ci/classify-dependency-pr.sh"
GIT = Path(shutil.which("git") or "/usr/bin/git")

RELEASE_REF = "release-please--branches--master--components--vmafx"
# The stub body release-please writes when the changelog exceeds GitHub's
# body limit (#1213). It carries none of the ADR-0108 deliverables.
RELEASE_BODY = (
    "This release is too large to preview in the pull request body. View the "
    "full release notes here: https://github.com/vidiko/vmafx/blob/"
    f"{RELEASE_REF}--release-notes/release-notes.md"
)
# `gh pr list --json author` marshals every non-User actor as
# {"is_bot": true, "login": "app/<login>"} and a User as
# {"is_bot": false, "login", "id", "name"} (cli/cli api/queries_issue.go).
GITHUB_ACTIONS = {"is_bot": True, "login": "app/github-actions"}
HUMAN = {"is_bot": False, "login": "lusoris", "id": "U_kgDOAAAAAQ", "name": "Lusoris"}
RENOVATE = {"is_bot": True, "login": "app/renovate"}
DEPENDENCY_REF = "renovate/go-deps-(minor-+-patch)"
# Renovate's PR body carries a dependency table and none of the ADR-0108
# deliverables.
DEPENDENCY_BODY = "This PR contains the following updates:\n\n| Package | Change |\n"
VALIDATOR_MARKER = "validator-ran"
ABSENT = object()


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


async def execute(
    command: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    timeout: float = 10,
) -> CommandResult:
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(OSError, TimeoutError):
            await asyncio.wait_for(process.communicate(), 5.0)
        raise
    return CommandResult(process.returncode or 0, stdout.decode(), stderr.decode())


class HookFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.root / "scripts/ci").mkdir(parents=True)
        validator = self.root / "scripts/ci/validate-pr-body.sh"
        validator.write_text("#!/usr/bin/env bash\nexit 0\n")
        validator.chmod(0o700)
        self.environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "GH_", "PRE_COMMIT_"))
        }
        self.environment.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            PATH=str(self.bin) + os.pathsep + self.environment["PATH"],
            VMAFX_PR_LOOKUP_TIMEOUT_SECONDS="1",
            GIT_AUTHOR_NAME="Fixture",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_NAME="Fixture",
            GIT_COMMITTER_EMAIL="fixture@example.invalid",
        )
        self.git("init", "-q", "--initial-branch=master")
        self.git("remote", "add", "origin", "git@github.com:vidiko/vmafx.git")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.git("update-ref", "refs/remotes/origin/master", "HEAD")
        self.git("switch", "-qc", "fix/pr-lookup")

    def git(self, *arguments: str) -> str:
        result = asyncio.run(
            execute(
                [str(GIT), *arguments],
                cwd=self.root,
                environment=self.environment,
            )
        )
        self.assertEqual(
            result.returncode,
            0,
            f"git {' '.join(arguments)} failed:\n{result.stderr}",
        )
        return result.stdout.strip()

    def write_tool(self, name: str, body: str) -> None:
        tool = self.bin / name
        tool.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
        tool.chmod(0o700)

    def write_public_page_stub(
        self, *, draft: bool = True, body: str = "## Body\n\n- [x] ok", base: str | None = "master"
    ) -> None:
        status = '<span data-status="draft"></span>\n' if draft else ""
        pull = {
            "baseBranch": "release-0.1.x",
            "baseSha": base,
            "headBranch": self.git("branch", "--show-current"),
            "headRepositoryOwnerLogin": "vidiko",
            "headRepositoryName": "vmafx",
        }
        if base == "master":
            pull["baseBranch"] = "master"
        if base is None:
            del pull["baseSha"]
        payload = json.dumps({"payload": {"pullRequestsLayoutRoute": {"pullRequest": pull}}})
        if base != "":
            status += f'<script type="application/json" data-target="react-app.embeddedData">{payload}</script>'
        value = html.escape(body, quote=True).replace("\n", "&#10;")
        self.write_tool(
            "curl",
            'case "${*: -1}" in\n'
            "  */pulls) printf '%s\\n' '<a href=\"/vidiko/vmafx/pull/1514\">PR</a>' ;;\n"
            "  */pull/1514) cat <<'EOF'\n"
            '<div class="js-pull-header-details" data-pull-is-open="true"></div>\n'
            f"{status}"
            f'<clipboard-copy role="menuitem" value="{value}"></clipboard-copy>\n'
            "EOF\n"
            "  ;;\n"
            "  *) exit 22 ;;\n"
            "esac\n",
        )

    def run_hook(self, *args: str) -> CommandResult:
        # The fixture's lookup timeout is 1 s and a hung gh stub sleeps 30 s:
        # a bound below 30 s still fails a hook that ignores its own timeout,
        # while 20 s leaves room for a loaded host (4 s timed out at load 40).
        return asyncio.run(
            execute(
                [str(SCRIPT), *args],
                cwd=self.root,
                environment=self.environment,
                timeout=HOOK_DEADLINE_SECONDS,
            )
        )


class PullRequestLookup(HookFixture):
    def test_fast_gh_releases_captured_pipes_before_lookup_deadline(self) -> None:
        # The parent can exit while a watchdog still owns its output pipes.
        # Let the existing hook deadline detect that without tight timing.
        self.environment["VMAFX_PR_LOOKUP_TIMEOUT_SECONDS"] = str(HOOK_DEADLINE_SECONDS + 10)
        draft = [
            {
                "state": "OPEN",
                "headRefName": "fix/pr-lookup",
                "headRepository": {"nameWithOwner": "vidiko/vmafx"},
                "baseRefName": "master",
                "isDraft": True,
                "body": "",
            }
        ]
        self.write_tool("gh", f"echo '{json.dumps(draft)}'\n")
        self.write_tool("curl", "exit 22\n")

        result = self.run_hook()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("is a draft", result.stderr)

    def test_hung_gh_falls_back_to_public_page_for_draft(self) -> None:
        self.write_tool("gh", "exec sleep 30\n")
        self.write_public_page_stub()

        result = self.run_hook()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("is a draft", result.stderr)

    def test_absolute_github_search_link_finds_the_open_pull(self) -> None:
        self.write_tool("gh", "exit 1\n")
        self.write_public_page_stub()
        curl = self.bin / "curl"
        curl.write_text(
            curl.read_text().replace('href="/vidiko/', 'href="https://github.com/vidiko/')
        )

        result = self.run_hook()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("is a draft", result.stderr)

    def test_web_search_needs_one_matching_github_pull(self) -> None:
        self.write_tool("gh", "exit 1\n")
        self.write_public_page_stub()
        curl = self.bin / "curl"
        stub = curl.read_text()
        for href in (
            "https://github.com.example/vidiko/vmafx/pull/1514",
            "https://github.com/other/vmafx/pull/1514",
            'https://github.com/vidiko/vmafx/pull/1514">one</a><a href="/vidiko/vmafx/pull/1515',
        ):
            with self.subTest(href=href):
                curl.write_text(stub.replace("/vidiko/vmafx/pull/1514", href))
                result = self.run_hook()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot determine PR state", result.stderr)

    def test_both_metadata_lookups_failing_blocks_push(self) -> None:
        self.write_tool("gh", "exit 1\n")
        self.write_tool("curl", "exit 22\n")

        result = self.run_hook()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot determine PR state", result.stderr)


class MasterFastForward(HookFixture):
    """The merge train fast-forwards master from a PR worktree: not a PR push (ADR-2197)."""

    def test_push_to_master_from_a_pr_worktree_is_skipped(self) -> None:
        # A lookup would fail and block the push: the skip must come first.
        self.write_tool("gh", "exit 1\n")
        self.write_tool("curl", "exit 22\n")
        self.environment["PRE_COMMIT_REMOTE_BRANCH"] = "refs/heads/master"

        result = self.run_hook()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not a pull request push", result.stderr)

    def test_push_to_the_pr_branch_is_still_checked(self) -> None:
        self.write_tool("gh", "exit 1\n")
        self.write_tool("curl", "exit 22\n")
        self.environment["PRE_COMMIT_REMOTE_BRANCH"] = "refs/heads/fix/pr-lookup"

        result = self.run_hook()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot determine PR state", result.stderr)


class ExemptionFixture(HookFixture):
    """An open PR served by a `gh` stub, and a validator that always blocks."""

    def setUp(self) -> None:
        super().setUp()
        predicate = self.root / "scripts/ci/release-pr-exempt.sh"
        shutil.copy2(EXEMPTION, predicate)
        # Stand in for the six `ADR-0108 missing deliverable` errors the real
        # validator prints for the release-please stub body.
        validator = self.root / "scripts/ci/validate-pr-body.sh"
        validator.write_text(f"#!/usr/bin/env bash\necho {VALIDATOR_MARKER} >&2\nexit 1\n")
        self.pull = self.root / "pull.json"

    def open_pull(self, branch: str, **metadata: object) -> None:
        """Check out *branch* and serve its open PR from a `gh` stub."""
        self.git("switch", "-qc", branch)
        self.serve_pull(branch, **metadata)

    def serve_pull(self, branch: str, **metadata: object) -> None:
        """Serve *branch*'s open PR, overriding the bot release PR's fields.

        The stub returns only the fields the hook asks for, as `gh pr list
        --json` does, so a hook that stops requesting a field sees it vanish.
        A field set to ``ABSENT`` is left out of the metadata altogether.
        """
        pull = {
            "author": GITHUB_ACTIONS,
            "body": RELEASE_BODY,
            "headRefName": branch,
            "headRepository": {"nameWithOwner": "vidiko/vmafx"},
            "isDraft": False,
            "state": "OPEN",
            "baseRefName": "master",
        }
        pull.update(metadata)
        pull = {key: value for key, value in pull.items() if value is not ABSENT}
        self.pull.write_text(json.dumps(pull))
        self.write_tool(
            "gh",
            f'[ "$1 $2 $3 $4 $5 $6 $7" = "pr list --head {branch} --state open --json" ] || exit 64\n'
            f'exec python3 - "$8" "{self.pull}" <<\'PY\'\n'
            "import json\n"
            "import sys\n"
            "with open(sys.argv[2], encoding='utf-8') as handle:\n"
            "    pull = json.load(handle)\n"
            "fields = sys.argv[1].split(',')\n"
            "json.dump([{key: pull[key] for key in fields if key in pull}], sys.stdout)\n"
            "PY\n",
        )

    def assert_exempt(self, result: CommandResult) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(VALIDATOR_MARKER, result.stderr)
        self.assertIn("exempt=true", result.stderr)

    def assert_validated(self, result: CommandResult, reason: str) -> None:
        """The validator ran and blocked the push, for the stated *reason*."""
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(VALIDATOR_MARKER, result.stderr)
        self.assertIn("BLOCKED", result.stderr)
        self.assertNotIn("exempt=true", result.stderr)
        self.assertIn(reason, result.stderr)


class ReleasePullRequestExemption(ExemptionFixture):
    """The hook skips validation only where CI's deliverables gate does."""

    def test_bot_release_pr_is_exempt(self) -> None:
        self.open_pull(RELEASE_REF)

        result = self.run_hook()

        self.assert_exempt(result)

    def test_release_bot_app_release_pr_is_exempt(self) -> None:
        self.open_pull(RELEASE_REF, author={"is_bot": True, "login": "app/vmafx-release-bot"})

        self.assert_exempt(self.run_hook())

    def test_human_pr_with_release_head_ref_is_validated(self) -> None:
        self.open_pull(RELEASE_REF, author=HUMAN)

        self.assert_validated(
            self.run_hook(),
            f"exempt=false (head ref '{RELEASE_REF}' looks like a release branch"
            " but author 'lusoris' is not a bot",
        )

    def test_pat_release_pr_with_release_diff_is_exempt(self) -> None:
        self.open_pull(RELEASE_REF, author=HUMAN)
        (self.root / ".release-please-manifest.json").write_text(
            '{"packages": {".": "1.0.0-rc.2"}}\n'
        )
        self.git("add", ".release-please-manifest.json")
        self.git("commit", "-m", "chore(master): release 1.0.0-rc.2")

        result = self.run_hook()

        self.assert_exempt(result)

    def test_pat_release_pr_with_dirty_diff_is_validated(self) -> None:
        self.open_pull(RELEASE_REF, author=HUMAN)
        (self.root / "core").mkdir(exist_ok=True)
        (self.root / "core/libvmaf.c").write_text("int x = 1;\n")
        self.git("add", "core/libvmaf.c")
        self.git("commit", "-m", "feat: sneak in code")

        result = self.run_hook()

        self.assert_validated(
            result,
            "PAT release diff not satisfied: touches non-release file 'core/libvmaf.c'",
        )

    def test_release_looking_pr_from_non_bot_author_is_validated(self) -> None:
        # Same head ref, same stub body; only the author identity differs.
        # None of these may be read as a bot.
        authors = {
            "human login named like the bot": {
                "is_bot": False,
                "login": "github-actions",
                "id": "U_kgDOAAAAAg",
                "name": "Imitator",
            },
            "app/ login without the bot flag": {
                "is_bot": False,
                "login": "app/github-actions",
                "id": "U_kgDOAAAAAw",
                "name": "Imitator",
            },
            "bot flag that is not a JSON boolean": {
                "is_bot": "true",
                "login": "app/github-actions",
            },
            "bot flag without the app/ login shape": {
                "is_bot": True,
                "login": "github-actions",
            },
            # gh marshals a null GraphQL author (deleted account) this way.
            "deleted account": {"is_bot": True, "login": "app/"},
            "null author": None,
            "author missing": ABSENT,
        }
        self.git("switch", "-qc", RELEASE_REF)
        for label, author in authors.items():
            with self.subTest(label):
                self.serve_pull(RELEASE_REF, author=author)

                self.assert_validated(
                    self.run_hook(),
                    f"exempt=false (head ref '{RELEASE_REF}' looks like a release branch",
                )

    def test_numeric_branch_resolving_to_the_release_pr_is_rejected(self) -> None:
        self.git("switch", "-qc", "1213")
        self.serve_pull("1213", headRefName=RELEASE_REF)

        result = self.run_hook()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn(VALIDATOR_MARKER, result.stderr)
        self.assertIn("mismatched response", result.stderr)

    def test_bot_pr_missing_head_ref_is_rejected(self) -> None:
        self.open_pull(RELEASE_REF, headRefName=ABSENT)

        result = self.run_hook()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("mismatched response", result.stderr)

    def test_bot_pr_from_ordinary_branch_is_validated(self) -> None:
        self.open_pull("renovate/anyio-4.x", author={"is_bot": True, "login": "app/renovate"})

        self.assert_validated(self.run_hook(), "exempt=false (ordinary pull request")

    def test_missing_predicate_fails_closed(self) -> None:
        # Branches that predate ADR-1151 have no predicate to consult.
        (self.root / "scripts/ci/release-pr-exempt.sh").unlink()
        self.open_pull(RELEASE_REF)

        self.assert_validated(self.run_hook(), "release-pr-exempt.sh not found")

    def test_public_page_fallback_is_never_exempt(self) -> None:
        # GitHub's public PR page carries no author identity, so the
        # fallback can never prove the bot half of the predicate.
        self.git("switch", "-qc", RELEASE_REF)
        self.write_tool("gh", "exit 1\n")
        self.write_public_page_stub(draft=False, body=RELEASE_BODY)

        self.assert_validated(self.run_hook(), "public PR pages carry no author identity")


class DependencyPullRequestExemption(ExemptionFixture):
    """A strictly dependency-only bot PR is exempt only where CI exempts it (ADR-1152)."""

    def setUp(self) -> None:
        super().setUp()
        shutil.copy2(DEPENDENCY_CLASSIFIER, self.root / "scripts/ci/classify-dependency-pr.sh")

    def commit_paths(self, *paths: str) -> None:
        for path in paths:
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{path}\n")
            self.git("add", path)
        self.git("commit", "-qm", "chore(deps): update")

    def assert_dependency_exempt(self, result: CommandResult) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(VALIDATOR_MARKER, result.stderr)
        self.assertIn("EXEMPT — PR is strictly dependency-only", result.stderr)
        self.assertIn("dependency-only bot PR — skipping", result.stderr)

    def test_maintenance_render_is_not_part_of_the_next_fix(self) -> None:
        self.commit_paths("CHANGELOG.md")
        self.git("update-ref", "refs/remotes/origin/release-0.1.x", "HEAD")
        tip = self.git("rev-parse", "HEAD")
        self.open_pull("fix/next", author=HUMAN, baseRefName="release-0.1.x", baseRefOid=tip)
        self.commit_paths("example.py")
        validator = self.root / "scripts/ci/validate-pr-body.sh"
        for name in ("validate-pr-body.sh", "pr-body-input.sh"):
            shutil.copy2(EXEMPTION.with_name(name), validator.with_name(name))
        gate = validator.with_name("deliverables-check.sh")
        gate.write_text(
            "#!/usr/bin/env bash\nset -eu\n"
            'git diff --name-only "$BASE_SHA" "$HEAD_SHA" >&2\n'
            'git diff --numstat "$BASE_SHA" "$HEAD_SHA" >&2\nexit 1\n'
        )
        gate.chmod(0o700)

        result = self.run_hook()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("example.py", result.stderr)
        self.assertIn("1\t0\texample.py", result.stderr)
        self.assertNotIn("CHANGELOG.md", result.stderr)
        self.write_tool("gh", "exit 1\n")
        self.write_public_page_stub(draft=False, base=tip)
        self.environment["PRE_COMMIT_TO_REF"] = self.git("rev-parse", "HEAD")
        self.commit_paths("local-only.py")
        outgoing = self.run_hook()
        self.assertIn("example.py", outgoing.stderr)
        self.assertNotIn("local-only.py", outgoing.stderr)
        del self.environment["PRE_COMMIT_TO_REF"]
        result = self.run_hook()
        self.assertIn("example.py", result.stderr)
        self.assertNotIn("CHANGELOG.md", result.stderr)
        for invalid in (None, "not-a-sha", tip + "\n"):
            self.write_public_page_stub(draft=False, base=invalid)
            result = self.run_hook()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(
                "git fetch origin refs/heads/release-0.1.x:refs/remotes/origin/release-0.1.x",
                result.stderr,
            )
            self.assertNotIn("example.py", result.stderr)
        self.serve_pull("fix/next", author=HUMAN, baseRefName="release-0.1.x", baseRefOid=tip)
        self.git("update-ref", "refs/remotes/origin/release-0.1.x", "HEAD")
        result = self.run_hook()
        self.assertIn(
            "git fetch origin refs/heads/release-0.1.x:refs/remotes/origin/release-0.1.x",
            result.stderr,
        )
        self.assertNotEqual(result.returncode, 0)
        self.serve_pull("fix/next", author=HUMAN, baseRefName="master")
        result = self.run_hook()
        self.assertIn("CHANGELOG.md", result.stderr)

    def test_tag_push_checks_the_tagged_commit_without_borrowing_a_draft(self) -> None:
        self.open_pull("fix/next", author=HUMAN, isDraft=True)
        checker = self.root / "scripts/ci/check-dco.py"
        checker.symlink_to(EXEMPTION.with_name("check-dco.py"))
        self.git("commit", "--allow-empty", "-qsm", "fix: signed")
        self.git("tag", "-a", "archive/topic", "-m", "signed tip")
        self.git("commit", "--allow-empty", "-qm", "fix: unsigned")
        self.environment["PRE_COMMIT_REMOTE_BRANCH"] = "refs/tags/archive/topic"
        self.environment["PRE_COMMIT_TO_REF"] = self.git("rev-parse", "archive/topic")
        accepted = self.run_hook("--dco-only")
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertIn("PASS - 1 commit(s)", accepted.stdout)
        self.write_tool("gh", "exit 1\n")
        self.write_tool("curl", "exit 1\n")
        self.assertEqual(self.run_hook().returncode, 0)
        self.environment["PRE_COMMIT_TO_REF"] = self.git("rev-parse", "HEAD")
        refused = self.run_hook("--dco-only")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("Signed-off-by", refused.stdout)

    def test_selects_one_destination_from_same_named_fork_branches(self) -> None:
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/release-0.1.x", tip)
        self.open_pull("fix/next", baseRefName="release-0.1.x", baseRefOid=tip, isDraft=True)
        local = json.loads(self.pull.read_text())
        fork = dict(local, headRepository={"nameWithOwner": "someone/vmafx"}, baseRefName="master")
        checker = self.root / "scripts/ci/check-dco.py"
        checker.write_text("import sys\nprint(*sys.argv[1:])\n")
        self.write_tool("gh", f"cat '{self.pull}'\n")
        self.pull.write_text(json.dumps([fork, local]))
        result = self.run_hook("--dco-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"--merge-base {tip}")
        self.environment["PRE_COMMIT_REMOTE_URL"] = "git@github.com:someone/vmafx.git"
        self.assertEqual(self.run_hook("--dco-only").stdout.strip(), "--merge-base origin/master")
        self.pull.write_text(json.dumps([local, fork, fork]))
        self.assertNotEqual(self.run_hook("--dco-only").returncode, 0)

    def test_same_name_fork_cannot_select_maintenance_or_exempt(self) -> None:
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/release-0.1.x", tip)
        self.open_pull(
            "fix/next",
            baseRefName="release-0.1.x",
            baseRefOid=tip,
            headRepository={"nameWithOwner": "someone/vmafx"},
        )
        checker = self.root / "scripts/ci/check-dco.py"
        checker.write_text("raise SystemExit(0)\n")
        self.assertNotEqual(self.run_hook("--dco-only").returncode, 0)
        self.write_tool("gh", "exit 1\n")
        self.write_public_page_stub(draft=False, base=tip)
        self.environment["PRE_COMMIT_REMOTE_URL"] = "git@github.com:someone/vmafx.git"
        self.assertNotEqual(self.run_hook("--dco-only").returncode, 0)
        self.assertNotIn(VALIDATOR_MARKER, self.run_hook().stderr)
        self.environment["PRE_COMMIT_REMOTE_URL"] = "https://github.com/vidiko/vmafx.git"
        self.assertEqual(self.run_hook("--dco-only").returncode, 0)

    def test_inconclusive_search_never_uses_local_target(self) -> None:
        self.git("config", "branch.fix/pr-lookup.gh-merge-base", "release-0.1.x")
        checker = self.root / "scripts/ci/check-dco.py"
        checker.write_text("raise SystemExit(0)\n")
        self.write_tool("gh", "exit 1\n")
        for page in ("", "<html>service unavailable</html>"):
            self.write_tool("curl", f"echo '{page}'\n")
            self.assertNotEqual(self.run_hook("--dco-only").returncode, 0)
        self.write_tool("gh", "echo '[{}, {}]'\n")
        self.assertNotEqual(self.run_hook("--dco-only").returncode, 0)
        self.serve_pull("fix/pr-lookup", headRefName="another", isDraft=True)
        self.assertNotEqual(self.run_hook("--dco-only").returncode, 0)

    def test_pre_pr_maintenance_target_needs_explicit_intent(self) -> None:
        self.write_tool("gh", "echo '[]'\n")
        self.write_tool("curl", "exit 22\n")
        checker = self.root / "scripts/ci/check-dco.py"
        checker.write_text("import sys\nprint(*sys.argv[1:])\n")
        self.assertEqual(self.run_hook("--dco-only").stdout.strip(), "--merge-base origin/master")
        self.git("config", "branch.fix/pr-lookup.gh-merge-base", "release-0.1.x")
        result = self.run_hook("--dco-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "--merge-base refs/remotes/origin/release-0.1.x")
        self.environment["PRE_COMMIT_REMOTE_BRANCH"] = "refs/heads/another"
        self.assertNotEqual(self.run_hook("--dco-only").returncode, 0)

    def test_stacked_pull_keeps_conservative_signoff_check(self) -> None:
        self.open_pull("fix/next", author=HUMAN, baseRefName="feature/parent", isDraft=True)
        self.git("config", "branch.fix/next.gh-merge-base", "release-0.1.x")
        checker = self.root / "scripts/ci/check-dco.py"
        checker.write_text("import sys\nprint(*sys.argv[1:])\nraise SystemExit(7)\n")
        result = self.run_hook("--dco-only")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout.strip(), "--merge-base origin/master")

    def test_missing_target_refuses_public_page(self) -> None:
        self.open_pull("fix/next", author=HUMAN)
        self.write_tool("gh", "exit 1\n")
        self.write_public_page_stub(draft=False, base="")
        result = self.run_hook()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("public page lacks a base", result.stderr)
        self.assertNotIn(VALIDATOR_MARKER, result.stderr)

    def test_dco_uses_only_the_pull_target_even_for_drafts(self) -> None:
        self.commit_paths("CHANGELOG.md")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/release-0.1.x", tip)
        self.open_pull(
            "fix/next", author=HUMAN, isDraft=True, baseRefName="release-0.1.x", baseRefOid=tip
        )
        checker = self.root / "scripts/ci/check-dco.py"
        checker.write_text("import sys\nprint(*sys.argv[1:])\nraise SystemExit(7)\n")
        result = self.run_hook("--dco-only")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout.strip(), f"--merge-base {tip}")
        self.environment["PRE_COMMIT_REMOTE_BRANCH"] = "refs/heads/another"
        self.assertIn("push destination differs", self.run_hook("--dco-only").stderr)
        del self.environment["PRE_COMMIT_REMOTE_BRANCH"]
        self.serve_pull("fix/next", author=HUMAN, baseRefName="master")
        result = self.run_hook("--dco-only")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout.strip(), "--merge-base origin/master")

    def test_missing_maintenance_base_refuses_the_push(self) -> None:
        self.open_pull("fix/next", author=HUMAN, baseRefName="release-0.1.x")
        result = self.run_hook()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "git fetch origin refs/heads/release-0.1.x:refs/remotes/origin/release-0.1.x",
            result.stderr,
        )
        self.assertNotIn(VALIDATOR_MARKER, result.stderr)

    def test_bot_dependency_only_pr_is_exempt(self) -> None:
        # The Renovate PR the merge train could not push (#2697): go.mod and
        # go.sum only, authored by the Renovate app.
        self.open_pull(DEPENDENCY_REF, author=RENOVATE, body=DEPENDENCY_BODY)
        self.commit_paths("go.mod", "go.sum")

        self.assert_dependency_exempt(self.run_hook())

    def test_human_pr_with_dependency_paths_is_validated(self) -> None:
        self.open_pull("deps/go-modules", author=HUMAN, body=DEPENDENCY_BODY)
        self.commit_paths("go.mod", "go.sum")

        self.assert_validated(self.run_hook(), "do not match bot patterns")

    def test_bot_pr_touching_source_is_validated(self) -> None:
        self.open_pull(DEPENDENCY_REF, author=RENOVATE, body=DEPENDENCY_BODY)
        self.commit_paths("go.mod", "go.sum", "pkg/libvmaf/run.go")

        self.assert_validated(self.run_hook(), "pkg/libvmaf/run.go")

    def test_bot_pr_without_changed_paths_is_validated(self) -> None:
        self.open_pull(DEPENDENCY_REF, author=RENOVATE, body=DEPENDENCY_BODY)

        self.assert_validated(self.run_hook(), "no changed paths detected")

    def test_numeric_branch_resolving_to_a_dependency_pr_is_rejected(self) -> None:
        self.git("switch", "-qc", "2697")
        self.serve_pull("2697", headRefName=DEPENDENCY_REF, author=RENOVATE, body=DEPENDENCY_BODY)
        self.commit_paths("go.mod", "go.sum")

        result = self.run_hook()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("mismatched response", result.stderr)

    def test_missing_classifier_fails_closed(self) -> None:
        (self.root / "scripts/ci/classify-dependency-pr.sh").unlink()
        self.open_pull(DEPENDENCY_REF, author=RENOVATE, body=DEPENDENCY_BODY)
        self.commit_paths("go.mod", "go.sum")

        self.assert_validated(self.run_hook(), "classify-dependency-pr.sh not found")

    def test_public_page_fallback_is_never_dependency_exempt(self) -> None:
        self.git("switch", "-qc", DEPENDENCY_REF)
        self.commit_paths("go.mod", "go.sum")
        self.write_tool("gh", "exit 1\n")
        self.write_public_page_stub(draft=False, body=DEPENDENCY_BODY)

        self.assert_validated(self.run_hook(), "public PR pages carry no author identity")


if __name__ == "__main__":
    unittest.main()
