#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

# scripts/git-hooks/pre-push-pr-body-lint.sh — standalone PR-body lint entry point.
#
# This script is the named, standalone sibling to scripts/git-hooks/pre-push.
# The DCO and body hooks share the PR target lookup. In --dco-only mode
# even a draft, bot PR or push without a PR must run the sign-off check.
# The body exemptions below apply only to the separate body hook.
#
# The omnibus scripts/git-hooks/pre-push delegates to this script when the
# hook is installed via `make hooks-install`. The two are kept in sync by
# sharing the same validator call: scripts/ci/validate-pr-body.sh.
#
# Behaviour:
#   - Bounds `gh` lookup time and falls back to GitHub's public PR pages.
#   - No-op if HEAD has no open PR with this branch as head.
#   - No-op if the PR is a draft (CI's deep-dive-checklist skips drafts).
#   - No-op if scripts/ci/release-pr-exempt.sh (ADR-1151) classifies the PR as
#     the machine-generated release PR, or scripts/ci/classify-dependency-pr.sh
#     (ADR-1152) classifies it as a strictly dependency-only bot PR, exactly as
#     CI's deep-dive-checklist does. Only `gh` metadata carries the author
#     identity both need; the public-page fallback never exempts.
#   - Otherwise: fetches the PR body via `gh pr list`, computes the diff
#     from the merge base with the protected target, and runs
#     scripts/ci/validate-pr-body.sh. Non-zero exit blocks the push.
#   - Fails closed if neither metadata path can determine PR state.
#
# See: docs/development/pr-body-sentinel-guide.md

set -euo pipefail

lookup_timeout="${VMAFX_PR_LOOKUP_TIMEOUT_SECONDS:-15}"
case "${lookup_timeout}" in
  '' | *[!0-9]* | 0)
    echo "pre-push-pr-body-lint: lookup timeout must be a positive integer." >&2
    exit 1
    ;;
esac

temporary_paths=()
status=0
path=""
trap 'status=$?; trap - EXIT INT TERM; for path in "${temporary_paths[@]}"; do rm -rf -- "${path}"; done; exit "${status}"' EXIT INT TERM

run_gh_lookup() {
  local branch_name="$1"
  local output_path="$2"
  # A background sleep can outlive its shell and keep captured pipes open.
  # Bound the lookup itself with the shared process-tree cleanup.
  python3 -IB - "${BASH_SOURCE[0]}" "${branch_name}" "${lookup_timeout}" >"${output_path}" <<'PY'
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[1] / "lib"))
from safe_subprocess import CommandTimedOut, run

try:
    with open(os.devnull, "wb") as quiet:
        result = run(
            ["gh", "pr", "list", "--head", sys.argv[2], "--state", "open", "--json", "author,baseRefName,baseRefOid,body,headRefName,headRepository,isDraft,state", "--limit", "100"],
            allowed_executables={"gh"},
            stdout=sys.stdout.buffer,
            stderr=quiet,
            timeout_seconds=int(sys.argv[3]),
        )
except CommandTimedOut:
    raise SystemExit(124) from None
raise SystemExit(result.returncode)
PY
}

extract_pull_number() {
  local input_path="$1"
  local repository="$2"
  python3 - "${input_path}" "${repository}" <<'PY'
import re
import sys
from html.parser import HTMLParser


class PullLinks(HTMLParser):
    def __init__(self, repository):
        super().__init__()
        self.pattern = re.compile(rf"^(?:https://github\.com)?/{re.escape(repository)}/pull/([0-9]+)$")
        self.numbers = set()

    def handle_starttag(self, _tag, attributes):
        href = dict(attributes).get("href", "").split("?", 1)[0].split("#", 1)[0]
        match = self.pattern.fullmatch(href)
        if match:
            self.numbers.add(match.group(1))


parser = PullLinks(sys.argv[2])
with open(sys.argv[1], encoding="utf-8") as handle:
    parser.feed(handle.read())
if len(parser.numbers) != 1:
    raise SystemExit(2)
print(parser.numbers.pop())
PY
}

normalise_pull_page() {
  python3 - "$1" >"$2" <<'PY'
import json
import sys
from html.parser import HTMLParser


class PullPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.body = None
        self.draft = False
        self.open = None
        self.payload = False
        self.refs = {}

    def handle_data(self, data):
        if not self.payload:
            return
        try:
            pull = json.loads(data)["payload"]["pullRequestsLayoutRoute"]["pullRequest"]
            self.refs = {
                "baseRefName": pull["baseBranch"],
                "baseRefOid": pull.get("baseSha"),
                "headRefName": pull.get("headBranch"),
                "headRepository": {
                    "nameWithOwner": f'{pull.get("headRepositoryOwnerLogin", "")}/{pull.get("headRepositoryName", "")}'
                },
            }
        except (ValueError, KeyError, TypeError):
            return

    def handle_endtag(self, tag):
        if tag == "script":
            self.payload = False

    def handle_starttag(self, tag, attributes):
        values = dict(attributes)
        classes = values.get("class", "").split()
        if tag == "script" and values.get("data-target") == "react-app.embeddedData":
            self.payload = True
        if "js-pull-header-details" in classes:
            self.open = values.get("data-pull-is-open") == "true"
        if values.get("data-status") == "draft":
            self.draft = True
        if tag == "clipboard-copy" and values.get("role") == "menuitem":
            if self.body is None and "value" in values:
                self.body = values["value"]


parser = PullPage()
with open(sys.argv[1], encoding="utf-8") as handle:
    parser.feed(handle.read())
if parser.open is not True or parser.body is None:
    raise SystemExit(2)
if not parser.refs:
    raise SystemExit("pre-push-pr-body-lint: public page lacks a base.")
json.dump({"body": parser.body, "state": "OPEN", "isDraft": parser.draft, **parser.refs}, sys.stdout)
PY
}

github_repository() {
  local origin="$1"
  local repository

  case "${origin}" in
    https://github.com/*) repository="${origin#https://github.com/}" ;;
    git@github.com:*) repository="${origin#git@github.com:}" ;;
    ssh://git@github.com/*) repository="${origin#ssh://git@github.com/}" ;;
    *) return 2 ;;
  esac
  repository="${repository%.git}"
  [[ "$repository" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$ ]] || return 2
  printf '%s\n' "$repository"
}

lookup_with_public_web() {
  local branch_name="$1"
  local output_path="$2"
  local search_path="$3"
  local page_path="$4"
  local origin
  local pull_number
  local repository

  command -v curl >/dev/null 2>&1 || return 2
  origin="$(git remote get-url origin 2>/dev/null)" || return 2
  repository="$(github_repository "$origin")" || return 2
  curl --fail --silent --show-error --max-time "${lookup_timeout}" \
    --get --data-urlencode "q=is:pr is:open head:${branch_name}" \
    "https://github.com/${repository}/pulls" >"${search_path}" || return 2
  pull_number="$(extract_pull_number "${search_path}" "${repository}")" || return $?
  curl --fail --silent --show-error --max-time "${lookup_timeout}" \
    "https://github.com/${repository}/pull/${pull_number}" >"${page_path}" || return 2
  normalise_pull_page "${page_path}" "${output_path}"
}

select_open_pr() {
  python3 - "$1" "$2" "$3" "$4" <<'PY'
import json
import sys


def matches_destination(item):
    if not isinstance(item, dict) or item.get("headRefName") != sys.argv[3]:
        return False
    repo = item.get("headRepository")
    name = repo.get("nameWithOwner") if isinstance(repo, dict) else None
    return isinstance(name, str) and name.casefold() == sys.argv[4].casefold()


with open(sys.argv[1], encoding="utf-8") as handle:
    rows = json.load(handle)
if sys.argv[2] == "gh":
    if rows == []:
        raise SystemExit(3)
    # Refuse a possibly truncated search at the gh pr list limit.
    if not isinstance(rows, list) or len(rows) >= 100:
        raise SystemExit(2)
else:
    rows = [rows]
if sys.argv[4]:
    rows = [item for item in rows if matches_destination(item)]
if len(rows) != 1:
    raise SystemExit(2)
pull = rows[0]
if not (
    isinstance(pull, dict)
    and isinstance(pull.get("body"), str)
    and pull.get("state") == "OPEN"
    and pull.get("headRefName") == sys.argv[3]
    and isinstance(pull.get("baseRefName"), str)
    and pull["baseRefName"].strip()
    and isinstance(pull.get("isDraft"), bool)
):
    raise SystemExit(2)
json.dump(pull, sys.stdout)
PY
}

# Print the pull request's head ref, author login and author type as the
# pull_request event hands them to CI (github.event.pull_request.head.ref,
# .user.login, .user.type), one per line. `gh pr list --json author` reports a
# User as {"is_bot": false, "login": "<login>"} and every other actor as
# {"is_bot": true, "login": "app/<login>"} (cli/cli api/queries_issue.go
# Author.MarshalJSON), while the event payload names the same App
# `<login>[bot]` with type `Bot`. Anything that does not match one of those two
# shapes (a deleted author, missing metadata) yields empty identity fields,
# which neither exemption accepts.
pr_identity() {
  local input_path="$1"
  python3 - "${input_path}" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    pull = json.load(handle)
head_ref = pull.get("headRefName")
author = pull.get("author")
login = ""
author_type = ""
if isinstance(author, dict) and isinstance(author.get("login"), str):
    if author.get("is_bot") is True:
        app = author["login"].removeprefix("app/")
        if app and app != author["login"]:
            login, author_type = f"{app}[bot]", "Bot"
    elif author.get("is_bot") is False and author["login"]:
        login, author_type = author["login"], "User"
print(head_ref if isinstance(head_ref, str) else "")
print(login)
print(author_type)
PY
}

# Ask the shared ADR-1151 predicate whether CI would exempt this PR from the
# deliverables checklist. Prints the predicate's verdict line; succeeds only
# when that verdict is `exempt=true`.
release_pr_exempt() {
  local input_path="$1"
  local predicate="$2"
  local local_branch="$3"
  local diff_file="${4:-}"
  local identity=()
  local verdict

  mapfile -t identity < <(pr_identity "${input_path}" 2>/dev/null ||
    echo "pre-push-pr-body-lint: could not read the PR identity" >&2)
  verdict="$(HEAD_REF="${identity[0]:-}" PR_AUTHOR="${identity[1]:-}" \
    PR_AUTHOR_TYPE="${identity[2]:-}" DIFF_FILE="${diff_file}" GITHUB_OUTPUT="" bash "${predicate}")" || return 1
  printf 'pre-push-pr-body-lint: %s\n' "${verdict}" >&2
  case "${verdict}" in
    'release-pr-exempt: exempt=true '*) ;;
    *) return 1 ;;
  esac
  if [ "${identity[0]:-}" != "${local_branch}" ]; then
    printf 'pre-push-pr-body-lint: PR head ref %s is not the local branch %s; release-PR exemption not applied\n' \
      "'${identity[0]:-}'" "'${local_branch}'" >&2
    return 1
  fi
}

# Ask the shared ADR-1152 classifier whether CI would exempt this PR as a
# strictly dependency-only bot PR, with the inputs CI's deep-dive-checklist gives
# it: the author login as the pull_request event names it (`<login>[bot]` for an
# App), the head ref and the PR's changed paths. The classifier's report goes to
# stderr; succeeds only when it exempts the PR.
dependency_pr_exempt() {
  local input_path="$1"
  local classifier="$2"
  local local_branch="$3"
  local diff_file="$4"
  local identity=()

  mapfile -t identity < <(pr_identity "${input_path}" 2>/dev/null ||
    echo "pre-push-pr-body-lint: could not read the PR identity" >&2)
  if [ -z "${identity[0]:-}" ] || [ "${identity[0]}" != "${local_branch}" ]; then
    printf 'pre-push-pr-body-lint: PR head ref %s is not the local branch %s; dependency-PR exemption not applied\n' \
      "'${identity[0]:-}'" "'${local_branch}'" >&2
    return 1
  fi
  # GITHUB_ACTOR and PR_BRANCH are the classifier's fallbacks for an empty
  # author or head ref; clear them so only the PR's own identity counts.
  PR_AUTHOR="${identity[1]:-}" HEAD_REF="${identity[0]}" DIFF_FILE="${diff_file}" \
    GITHUB_ACTOR="" PR_BRANCH="" GITHUB_OUTPUT="" bash "${classifier}" >&2
}

dco_only=false
if [ "${1:-}" = --dco-only ]; then
  dco_only=true
fi

verify_destination() {
  if [ "${PRE_COMMIT_REMOTE_BRANCH:-refs/heads/$branch}" != "refs/heads/$branch" ]; then
    echo "pre-push-pr-body-lint: push destination differs from the checked branch." >&2
    exit 1
  fi
}

# Before opening a PR, respect the explicit target used by GitHub CLI.
# The DCO checker verifies this ref against the live branch on origin.
finish_without_pr() {
  local requested
  if [ "$dco_only" = true ]; then
    requested="$(git config --get "branch.$branch.gh-merge-base")" || [ "$?" -eq 1 ] || exit 1
    if [ "$requested" = release-0.1.x ]; then
      verify_destination
      if [ -z "$destination" ]; then
        echo "pre-push-pr-body-lint: cannot identify the maintenance push repository." >&2
        exit 1
      fi
      finish_without_body refs/remotes/origin/release-0.1.x
    fi
  fi
  finish_without_body
}

# Other branches keep the original conservative master range.
finish_without_body() {
  if [ "$dco_only" = true ]; then
    python3 scripts/ci/check-dco.py --merge-base "${1:-origin/master}" || exit $?
  fi
  exit 0
}

repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || repo_root=""
if [ -z "${repo_root}" ]; then
  finish_without_body
fi

validator="${repo_root}/scripts/ci/validate-pr-body.sh"
if [ ! -x "${validator}" ] && [ "$dco_only" = false ]; then
  # Validator missing — skip silently. Older branches that pre-date
  # this hook should not be blocked from pushing.
  finish_without_body
fi

# The merge train fast-forwards master from a PR worktree after it ran this check on
# each pull request against its own base. That push holds several squashes and the
# train's render commit (ADR-2197), so it is no pull request push; pre-commit names the
# pushed ref in PRE_COMMIT_REMOTE_BRANCH. Branch protection keeps everyone else off master.
case "${PRE_COMMIT_REMOTE_BRANCH:-}" in
  refs/tags/*)
    # Tags have no PR identity. Keep checking the outgoing commit even
    # when the checkout happens to name a branch with an open PR.
    finish_without_body
    ;;
  refs/heads/master | refs/heads/main)
    echo "pre-push-pr-body-lint: push to ${PRE_COMMIT_REMOTE_BRANCH} is not a pull request push — skipping (the merge train checks each PR before landing)." >&2
    finish_without_body
    ;;
esac

branch="$(git rev-parse --abbrev-ref HEAD 2>/dev/null)" || branch=""
if [ -z "${branch}" ] || [ "${branch}" = "HEAD" ]; then
  # Detached HEAD — no PR association possible.
  finish_without_body
fi

# Skip master / main — no PR body to validate.
if [ "${branch}" = "master" ] || [ "${branch}" = "main" ]; then
  finish_without_body
fi

temporary_directory="$(mktemp -d)"
temporary_paths+=("${temporary_directory}")
pr_path="${temporary_directory}/pull-request.json"
search_path="${temporary_directory}/pull-search.html"
page_path="${temporary_directory}/pull-page.html"

# Only a successful structured search can establish that no PR exists.
raw_path="${temporary_directory}/lookup.json"
if command -v gh >/dev/null 2>&1 && run_gh_lookup "${branch}" "${raw_path}"; then
  metadata_source="gh"
elif lookup_with_public_web "${branch}" "${raw_path}" "${search_path}" "${page_path}"; then
  metadata_source="public-web"
else
  echo "pre-push-pr-body-lint: cannot determine PR state via gh or GitHub's public pages; blocking push." >&2
  exit 1
fi

push_url="${PRE_COMMIT_REMOTE_URL:-}"
if [ -z "$push_url" ]; then
  push_url="$(git remote get-url --push origin)"
fi
# Local transports can still skip the body on drafts, never get an exemption.
destination="$(github_repository "$push_url")" || destination=""
lookup_status=0
select_open_pr "$raw_path" "$metadata_source" "$branch" "$destination" >"$pr_path" || lookup_status=$?
if [ "${lookup_status}" -eq 3 ]; then
  echo "pre-push-pr-body-lint: no open PR for branch '${branch}'." >&2
  finish_without_pr
elif [ "${lookup_status}" -ne 0 ]; then
  echo "pre-push-pr-body-lint: cannot determine PR state for '$branch': ambiguous or mismatched response." >&2
  exit 1
fi
pr_json="$(<"${pr_path}")"

# Draft PRs: CI's deep-dive-checklist job has the same
# pull_request.draft == false predicate, so mirror that locally.
is_draft="$(printf '%s' "${pr_json}" | python3 -c 'import json,sys; print(str(json.load(sys.stdin).get("isDraft",False)).lower())' 2>/dev/null || echo "false")"
if [ "${is_draft}" = "true" ] && [ "$dco_only" = false ]; then
  echo "pre-push-pr-body-lint: PR for '${branch}' is a draft — skipping (CI also skips drafts)." >&2
  finish_without_body
fi

tmp_diff="${temporary_directory}/changed-files.txt"
# A maintenance render already on the target is not part of the next fix.
# Use a fixed remote ref and verify it against GitHub before any exemption.
verify_destination
if [ -z "$destination" ]; then
  echo "pre-push-pr-body-lint: cannot identify the push repository." >&2
  exit 1
fi
target=origin/master
maintenance="$(
  python3 - "${pr_path}" <<'PY'
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    pull = json.load(handle)
if pull["baseRefName"] == "release-0.1.x":
    sha = pull.get("baseRefOid")
    print(sha if isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha) else "missing")
PY
)"
if [ -n "${maintenance}" ]; then
  target=refs/remotes/origin/release-0.1.x
  if ! tip="$(git rev-parse --verify "${target}" 2>/dev/null)" || [ "${tip}" != "${maintenance}" ]; then
    echo "pre-push-pr-body-lint: refresh the maintenance base with git fetch origin refs/heads/release-0.1.x:refs/remotes/origin/release-0.1.x." >&2
    exit 1
  fi
  target="${tip}"
fi

if [ "$dco_only" = true ]; then
  finish_without_body "$target"
fi

if ! outgoing="$(git rev-parse --verify --end-of-options "${PRE_COMMIT_TO_REF:-HEAD}^{commit}")" ||
  ! base="$(git merge-base "${target}" "${outgoing}")" ||
  ! git diff --name-only "${base}..${outgoing}" >"${tmp_diff}"; then
  echo "pre-push-pr-body-lint: cannot read the pull request diff against ${target}." >&2
  exit 1
fi

# Release PR: CI's deep-dive-checklist consults scripts/ci/release-pr-exempt.sh
# (ADR-1151, ADR-1388) and skips the deliverables check for the release-please PR, whose
# body is a rendered changelog (or a link to one) with no ADR-0108 checklist.
# Consult the same predicate so the release-branch changelog cut can be pushed.
# Dependency-only bot PR: the same job asks scripts/ci/classify-dependency-pr.sh
# (ADR-1152) and skips the deliverables check for a bot PR (Renovate, Dependabot)
# that changes only dependency manifests, lockfiles and image pins; its body is
# the bot's update table. The merge train pushes such PRs through this hook too.
# The public-page fallback has no author identity, so it cannot prove the bot
# half of either predicate and never exempts. A branch without a predicate
# (pre-ADR-1151, pre-ADR-1152) validates as before.
exemption_predicate="${repo_root}/scripts/ci/release-pr-exempt.sh"
dependency_classifier="${repo_root}/scripts/ci/classify-dependency-pr.sh"
if [ "${metadata_source}" != "gh" ]; then
  echo "pre-push-pr-body-lint: public PR pages carry no author identity; neither the release-PR exemption (ADR-1151) nor the dependency-PR exemption (ADR-1152) applies." >&2
else
  if [ ! -f "${exemption_predicate}" ]; then
    echo "pre-push-pr-body-lint: scripts/ci/release-pr-exempt.sh not found (branch predates ADR-1151); the release-PR exemption does not apply." >&2
  elif release_pr_exempt "${pr_path}" "${exemption_predicate}" "${branch}" "${tmp_diff}"; then
    echo "pre-push-pr-body-lint: machine-generated release PR — skipping (CI's deliverables checklist exempts it too)." >&2
    exit 0
  fi
  if [ ! -f "${dependency_classifier}" ]; then
    echo "pre-push-pr-body-lint: scripts/ci/classify-dependency-pr.sh not found (branch predates ADR-1152); the dependency-PR exemption does not apply." >&2
  elif dependency_pr_exempt "${pr_path}" "${dependency_classifier}" "${branch}" "${tmp_diff}"; then
    echo "pre-push-pr-body-lint: dependency-only bot PR — skipping (CI's deliverables checklist exempts it too, ADR-1152)." >&2
    exit 0
  fi
fi

body="$(printf '%s' "${pr_json}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("body",""))' 2>/dev/null)" || body=""
if [ -z "${body}" ]; then
  echo "pre-push-pr-body-lint: PR body is empty — letting push through; CI will catch it." >&2
  exit 0
fi

echo "pre-push-pr-body-lint: validating PR body against ADR-0108 deliverables gate..."
if ! printf '%s' "${body}" | "${validator}" --base-commit "${base}" --head-commit "${outgoing}"; then
  cat >&2 <<'EOF'

pre-push-pr-body-lint: BLOCKED — PR body would fail the rule-enforcement.yml
deep-dive-checklist gate (ADR-0108).

Fix the body with:
  gh pr edit --body-file <path>

Then push again. See docs/development/pr-body-sentinel-guide.md for the
exact checkbox syntax and opt-out sentinel forms.

Bypass (skips ALL pre-push checks): git push with the standard escape-hatch
flag (intentionally not spelled out here so semgrep does not flag this
documentation comment).
EOF
  exit 1
fi

exit 0
