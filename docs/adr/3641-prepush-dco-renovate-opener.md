# ADR-3641: Apply the Renovate opener exemptions in pre-push mode

- **Status**: Accepted
- **Date**: 2026-11-30
- **Deciders**: Operator
- **Tags**: `ci`

## Context

Renovate pull request #3499 carries a signed `vmafx-release-bot[bot]` commit
that refreshes Python lock outputs. Pull request mode of
`scripts/ci/check-dco.py` accepts that commit through the Python lock refresh
class of [ADR-3560](3560-python-lock-refresh.md); the
[ADR-3555](3555-intel-neo-lock-file.md) `dco-bot-opener` grant covers the same
shape for `dev/scripts/intel-neo-lock.json`. The pre-push `dco-sign-off` hook
runs the same script as `--merge-base origin/master`, without forge metadata,
and `is_exempt_opener_commit` returned `False` for every pre-push call. A merge
update of such a branch therefore failed the hook with "is not the branch
opener", although pull request mode and the landed gate accept the commit.

## Decision

In pre-push mode, when the oldest outgoing non-merge author (the
`branch_opener` stand-in for the opener) normalizes to exactly `renovate[bot]`
with `RENOVATE_BOT_EMAIL`, `opener_exemption_context` runs the ADR-3555 and
ADR-3560 checks as pull request mode does, with opener `renovate[bot]` of type
`Bot`. Every other condition stays: the release-bot identity, the live path
grants and their dates, the exact Python lock subject, the `Signed-off-by:`
trailer and the attribution scan. Pull request mode and `--landed` mode are
unchanged. A range opened by any other author, `dependabot[bot]` and a
look-alike Renovate address included, keeps refusing release-bot commits.

## Alternatives considered

| Alternative | Benefit | Cost |
| --- | --- | --- |
| Map a Renovate-opened pre-push range onto pull request mode (chosen) | The hook agrees with CI on the granted classes; no new grant | A local author field stands in for the forge opener |
| Re-author the release-bot commit before the push | No gate change | The landed exemptions key on the release-bot author, so the squash would carry another identity |
| Leave branch updates to Renovate and the release bot | No gate change | A maintainer cannot merge master into a Renovate branch that is behind |

## Consequences

**Positive:** a maintainer push of a Renovate branch with a granted release-bot
refresh passes the pre-push hook, as pull request mode does.

**Negative:** the pre-push opener comes from local author fields, which a
committer can set; pull request mode re-checks every pull request with forge
metadata, so the hook stays an early check, not the last one.

**Neutral:** landed-mode behaviour and every other pre-push range are unchanged.

## References

- [ADR-2462](2462-dco-sign-off-required.md): sign-off gate and pre-push hook.
- [ADR-3544](3544-dco-refuse-bot-authored-commits.md): bot-author refusal.
- [ADR-3555](3555-intel-neo-lock-file.md): `dco-bot-opener` path grant.
- [ADR-3560](3560-python-lock-refresh.md): Python lock refresh class.
- Operator decision, 2026-11-30, ledger `vmafx-3499-prepush-dco-renovate-lock`
  (paraphrased): mirror the ADR-3555 and ADR-3560 exemptions in pre-push mode
  for ranges opened by `renovate[bot]`, with planted pass and refusal cases.
- `scripts/ci/check-dco.py`: `opener_exemption_context`,
  `NORMALIZED_RENOVATE_BOT`.
