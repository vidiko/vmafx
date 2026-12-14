<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3658: Pre-push lets an already-pushed release-bot lock refresh through

- **Status**: Accepted
- **Date**: 2026-12-06
- **Deciders**: Operator
- **Tags**: `ci`, `dco`, `supply-chain`

## Context

`scripts/ci/check-dco.py --merge-base origin/master` (`dco-sign-off` pre-push
hook) evaluates every commit in `origin/master..<pushed commit>`, including
commits already on the remote branch. Checking already-pushed commits is
load-bearing: on pull request #3426, a review bot's commit applied on the pull
request branch was pulled locally and reached CI unsigned, and
[ADR-3544](3544-dco-refuse-bot-authored-commits.md) later refused bot-authored
commits outside the branch opener's identity.

Renovate pull request #3484 (`renovate/python-(patch)`) carries Renovate's
update, then `c8f73e9e8e chore(deps): refresh Python dependency locks` authored
and signed off by `vmafx-release-bot[bot]`
(`<340976456+vmafx-release-bot[bot]@users.noreply.github.com>`), followed by an
unpushed signed human commit. Pushing that human commit fails in
`dco-sign-off` because `vmafx-release-bot[bot]` is not the inferred branch
opener. Pull request mode accepts the same refresh commit under
[ADR-3555](3555-intel-neo-lock-file.md) (`dco-bot-opener`) and
[ADR-3560](3560-python-lock-refresh.md) (`dco-python-lock-refresh`), which kept
pre-push mode unchanged because only the forge reports the pull request opener.

## Decision

Split the refresh-shape predicate out of `is_exempt_opener_commit()` into
`is_release_bot_refresh(sha, name, email, *, root, subject)`, holding the
normalized `vmafx-release-bot[bot]` identity check, `commit_changed_paths()`,
the empty-path refusal, and the two live exception rules (`dco-bot-opener`, or
exact `PYTHON_LOCK_SUBJECT` with `dco-python-lock-refresh`). Both pull request
and pre-push modes call that single implementation.

Add `--pushed-ref REV` (default empty). In `--merge-base` mode,
`resolve_push_range()` reads `--pushed-ref` or else `PRE_COMMIT_FROM_REF`. An
empty or all-zero value (a new remote branch) treats nothing as pushed. Any
other value is verified with `git rev-parse --verify --end-of-options
<value>^{commit}`; if resolution fails, the gate prints `dco: pushed ref
<value> does not resolve; every outgoing commit is judged as new.` and treats
nothing as pushed. Outside `--merge-base`, a non-empty `--pushed-ref` exits `2`
naming `--merge-base`, and `PRE_COMMIT_FROM_REF` is ignored.

Compute `pushed_commits(base, pushed_ref)` once in `check_pr()` as the bounded
`git rev-list` set for `base..pushed_ref` (up to `MAX_COMMITS`). In
`pr_attribution_reason()`, lift only the bot-opener refusal in `--merge-base`
mode when `commit.sha in pushed` and `is_release_bot_refresh()` holds. Shared
commit attribution, PR-body attribution, `Signed-off-by:` verification,
outgoing release-bot commits not yet on the remote, unexcepted paths, and
pulled review-bot commits stay refused; pull request mode still enforces the
forge opener check as a second barrier.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Skip every already-pushed commit | Drops the #3426 catch for pulled review-bot commits. |
| Forge lookup of the opener inside the hook | Network call in a local hook; offline pushes fail. |
| Re-author the bot commit on the branch | Rewrites bot-branch history; Renovate stops rebasing. |
| Leave the PR waiting for Renovate | The signed human fix cannot be pushed; a Renovate rebase drops it, so the PR stays red. |
| Infer the opener from the oldest outgoing commit author (draft PR #3716, ADR-3641) | The commit author is attacker-controlled (`scripts/ci/AGENTS.d/dco-sign-off.md` invariant 2), and it also passes an outgoing, never-pushed release-bot commit. |

## Consequences

- **Positive**: Maintainers can push signed follow-up commits onto Renovate
  branches that already carry a valid `vmafx-release-bot[bot]` lock refresh
  without bypassing `dco-sign-off`, while pulled review-bot commits and
  unsigned commits remain blocked locally.
- **Negative**: Pre-push mode adds one `git rev-parse` and one bounded
  `git rev-list` call when a remote branch ref is supplied; a branch whose
  remote tracking commit is missing locally falls back to judging every commit
  as new and prints a diagnostic line.
- **Neutral / follow-ups**: Pull request mode and landed mode keep their
  existing rules, and the Category D exception expiries in
  `dco-bot-opener.toml` and `dco-python-lock-refresh.toml` continue to bound
  every exempted path.

## References

- [ADR-2462](2462-dco-sign-off-required.md): DCO sign-off requirement and
  pre-push hook.
- [ADR-3544](3544-dco-refuse-bot-authored-commits.md): bot-author refusal
  outside the branch opener's branch.
- [ADR-3555](3555-intel-neo-lock-file.md): `dco-bot-opener` release-bot lock
  refresh exemption.
- [ADR-3560](3560-python-lock-refresh.md): `dco-python-lock-refresh` path-exact
  Python lock refresh exemption.
- Decision `vmafx-3484-dco-prepush-scope` (2026-12-06, pre-push release-bot
  refresh scope, `(paraphrased)`): in pre-push mode, skip the bot-opener
  refusal for an already-pushed commit only when it matches the release-bot
  lock refresh shape; keep pulled review-bot commits and unsigned outgoing
  commits refused, and retain the pull-request-mode opener check.
