# ADR-3666: Remove the bot auto-merge sign-off workflow

- **Status**: Accepted
- **Date**: 2026-12-24
- **Deciders**: Operator
- **Tags**: `ci`

## Context

`.github/workflows/bot-automerge-signoff.yml` (PR #3332) armed a bot pull
request's auto-merge a second time with a body that held the sign-off. It
started on `pull_request_target`. GitHub blocks that trigger on public
repositories by default since 2026-12-02
([ADR-3376](3376-pr-type-label-pull-request.md)), so its runs end in
`startup_failure`; the last successful run is of 2026-11-28.

Bot landings kept their sign-off without it. Renovate armed `85d1ef3f5a`
(PR #3923) and `096cc3f9b9` (PR #3922) with the `commitBody` of
`renovate.json`, and `scripts/ci/open-render-pr.sh` passes its own body file.

## Decision

Remove the workflow, `scripts/ci/fix-bot-automerge-body.py` and its tests.

`scripts/ci/tests/test_no_pull_request_target.py` refuses the
`pull_request_target` trigger in every workflow. A file may use it only when
`ALLOWED` in that test names the recorded operator answer for the file.

That test runs in Tooling Tests, which the `release-light` tier does not owe.
So a release pull request that changes a file under `.github/workflows/` runs
the `full` tier (`scripts/ci/ci_tier.py`).

Two checks still guard the squash message:

- `scripts/ci/check-bot-squash-body.py` refuses, before the merge, a bot pull
  request with a default body and a commit by someone else.
- `.github/workflows/landed-commit-messages.yml` judges every commit that lands.

## Alternatives considered

| Alternative | Benefit | Cost |
| --- | --- | --- |
| Remove the workflow (chosen) | No dead job and no privileged trigger | A bot that arms auto-merge without a body is refused or reported, not repaired |
| Move it to `pull_request` | Repairs such a body | A second writer of a message the bots already set correctly |
| Allow the trigger in the repository settings | No code change | A setting outside the tree, and a write token for runs a fork can start |

## Consequences

**Positive:** Bot pull requests no longer show a failed run that means nothing.

**Negative:** A new bot must set its own squash body. The checks above name the
problem; nothing corrects it.

**Neutral:** [ADR-3389](3389-landed-commit-message-gate.md) stays in force for
the landed commit check, `commitBody` and the render body file.

## References

- [ADR-3389](3389-landed-commit-message-gate.md): landed commit message gate.
- [ADR-3376](3376-pr-type-label-pull-request.md): the same trigger removed from
  the type labeller.
- [ADR-3665](3665-landed-renovate-self-coauthor.md): Renovate's co-author line.
