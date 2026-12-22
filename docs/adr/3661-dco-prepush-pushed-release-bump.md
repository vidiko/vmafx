<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3661: Pre-push skips the release bot's version bump already on the remote branch

- **Status**: Accepted
- **Date**: 2026-12-18
- **Deciders**: Operator
- **Tags**: `ci`, `dco`, `release`

## Context

The release flow finalizes a release pull request with one maintainer commit on
top of the release bot's version bump: `make docs-render`, then
`scripts/release/rollover-changelog-fragments.sh --version X.Y.Z --date
YYYY-MM-DD` ([release guide](../development/release.md), "Automation flow" step
2). `scripts/release/verify-release-version.sh` refuses the tag without that
rollover's dated heading and receipt.

On release pull request #3877 the `dco-sign-off` pre-push hook
(`scripts/ci/check-dco.py --merge-base origin/master`) refused that push. The
branch's first commit, `chore(master): release 0.1.1`, is authored by
`vmafx-release-bot[bot]`, carries no `Signed-off-by:` trailer, and is already on
the remote branch. [ADR-3544](3544-dco-refuse-bot-authored-commits.md) refuses
bot-authored commits outside the branch opener's identity, and the
pre-push exemption of [ADR-3658](3658-dco-prepush-pushed-release-bot.md) covers
only release-bot lock refreshes. The documented release step therefore could not
be pushed without bypassing the hook.

## Decision

In `--merge-base` mode only, `check_pr()` first infers the branch opener from
the whole range, then drops a commit from the judged list when
`is_pushed_release_bump()` holds. Because the opener is inferred first, a
skipped bump that is the oldest commit stays the opener candidate: the release
bot is not an eligible opener, so no later commit of another allow-listed bot
can stand in as the branch owner. The dropped commit must meet all of these:

- the commit is reachable from the remote ref (`--pushed-ref`, else
  `PRE_COMMIT_FROM_REF`) and not from `REF`, the same `pushed_commits()` set
  ADR-3658 uses, and that remote ref is the destination's live tip: it equals
  the commit `git ls-remote --heads --end-of-options <PRE_COMMIT_REMOTE_URL>
  <PRE_COMMIT_REMOTE_BRANCH>` reports. The URL is the push endpoint Git hands
  the hook, which can differ from the fetch URL of the remote's name. The local
  tracking ref is not used, since it can outlive a branch deleted on the
  server. For a new destination or an
  unknown remote tip, pre-commit derives `PRE_COMMIT_FROM_REF` from every
  remote-tracking ref, so it can reach a commit of another branch; when the
  destination is absent, the query fails, or the tips differ, the skip is
  withheld and the gate prints `dco: release-bump skip withheld`;
- its normalized author identity is `vmafx-release-bot[bot]`
  (`NORMALIZED_RELEASE_BOT`);
- its whole message is one subject line that fully matches
  `RELEASE_BUMP_SUBJECT_RE` (`chore(master): release X.Y.Z`, optionally
  `-rc.N`);
- its changed paths are non-empty and every one is `.release-please-manifest.json`
  or an `extra-files` path of `release-please-config.json` as read from that
  commit's own tree. A missing config, or any container of the wrong JSON type
  (`packages` and each package an object, `extra-files` a list of strings or
  `{"path": ...}` objects), exempts nothing. A commit that touches
  `release-please-config.json` is always judged, even when the config lists
  itself among its `extra-files`.

The gate prints `dco: skip <sha> <subject>: release-please version bump already
on the remote branch (ADR-3661)` for each dropped commit. Every other outgoing
commit, human or bot, is judged as before; the one exception is the creation
race named under Consequences. Pull request mode and landed mode are
unchanged: in CI the release bot opens the release pull request, and
`DCO_RELEASE_PR` keeps its sign-off exemption.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Skip every already-pushed commit | Drops the #3426 catch for a pulled review-bot commit (ADR-3658). |
| Have the release workflow run the rollover itself | A workflow change before the cut; the maintainer step stays documented and tested. |
| Re-author the bump as a maintainer | Rewrites the release bot's branch; release-please force-pushes it back on the next master push. |
| Push with the hook disabled | Bypasses the gate (`--no-verify` is refused in this repository). |

## Consequences

- **Positive**: The documented release finalization pushes through the normal
  hook; pulled review-bot commits, outgoing bot commits and unsigned human
  commits stay refused locally.
- **Negative**: Pre-push mode reads `release-please-config.json` from the bump
  commit with one bounded `git show`, only for release-bot commits already on
  the remote branch, and queries the push endpoint once with `git ls-remote` on
  every pre-push (issue 3886 tracks resolving it only when a candidate exists).
  The query is a separate read, not the push's own advertised old ref, which
  pre-commit 4.7.0 consumes and does not export: a destination branch deleted
  on the server between the query and the push's ref update could still let a
  bump at pre-commit's fallback base be skipped. That window needs the branch
  removed within seconds of the push, so the pre-push gate does not promise
  that every outgoing commit is judged. Before merge, the pull request DCO job
  (light tier and above) judges the branch's commits; the landed check after a
  push to `master` judges the squash commit and is an alarm, not a pre-merge
  barrier. Until issue 3886 feeds the push's advertised old sha into the gate,
  that post-merge landed check (`.github/workflows/landed-commit-messages.yml`)
  is the compensating check for the race.
- **Neutral / follow-ups**: The ADR-3658 lock-refresh exemption reads the same
  `pushed_commits()` set without the destination-tip binding; issue 3886
  tracks applying the binding there. A release-please config shape change (new package,
  new marker) widens the accepted paths only through that tracked config.

## References

- [ADR-2462](2462-dco-sign-off-required.md): DCO sign-off requirement and
  pre-push hook.
- [ADR-3544](3544-dco-refuse-bot-authored-commits.md): bot-author refusal
  outside the branch opener's branch.
- [ADR-3658](3658-dco-prepush-pushed-release-bot.md): pre-push exemption for an
  already-pushed release-bot lock refresh.
- Decision `vmafx-011-release-dco-gate-20261218` (2026-12-18, pre-push gate for
  the 0.1.1 release finalization, `(paraphrased)`): skip in pre-push mode only
  commits already reachable from the remote ref, keep every outgoing commit
  checked, leave the CI DCO check unchanged, plant failing cases in both
  directions, and record the scope in an ADR before pushing the finalization.
