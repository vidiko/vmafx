# ADR-3648: ADR guard passes merged-in and carried ADRs and fails own duplicates

- **Status**: Accepted
- **Date**: 2026-12-02
- **Deciders**: lusoris
- **Tags**: `ci`, `adr`

## Context

`ADR Collision Guard` (job `adr-collision-check` in
`.github/workflows/rule-enforcement.yml`) keeps two pull requests from landing
ADR files with one number. Phase 1 compares the ADR files a pull request adds
with its base; phase 2 ([ADR-0628](0628-adr-allocator-remote-aware.md))
compares them with the heads of the other open pull requests.

Phase 2 compared ADR numbers only, and passed over an open pull request only
when that pull request's head descended from the checked head. A pull request
that merged another open pull request's branch to pick up its ADR file then
collided with that pull request and with every other open pull request that
merged the same branch. Pull request 3725 merged pull request 3728 for
`docs/adr/3642-old-org-exception-renewal.md`, which six open pull requests
carried with the same blob, and its required check stayed red until the
carrier landed.

Two ADR files with one number in the same pull request passed both phases:
phase 1 read only the base, and phase 2 compared only with other pull requests.

## Decision

When the checked head contains an open pull request's head, phase 2 passes
each ADR file of that pull request that the checked head still holds as a file
(a blob entry at that path), because that file is part of the checked pull
request. A directory at that path counts as a removal.
An ADR file of that pull request
that the checked head removed still counts: the merge queue squashes, so if
that pull request lands first, its file stays on master next to the checked
pull request's ADR with the same number. Phase 2 also passes an ADR file that
the open pull request holds with an equal tree entry: same path, same mode,
same type and same blob. Phase 1 fails when two ADR files the pull request adds
share a number, which also covers the ADR files that phase 2 passes because
the checked head holds them. Any other ADR file of an open pull request that
is not stacked on the checked one fails on the same number, or on the same
path with other content or another mode. A pull request base is a branch of
this repository, so only a head branch of this repository links a stacked
chain: a fork head named like the base branch or like a branch in the chain
marks no pull request as stacked.
`scripts/ci/test_adr_collision_guard_workflow_contract.py` runs both steps
against planted pull requests and plants a mutation of each skip (stacked
chain, descendant head, contained head, held file, equal tree entry,
same-repository head) and of the phase 1 comparison.

## Alternatives considered

| Option | Carried and merged-in ADR files | Duplicates inside one pull request | Verdict |
| --- | --- | --- | --- |
| Pass the ADR files of a contained head that the checked head still holds; pass an equal tree entry; compare the pull request's own ADR numbers in phase 1 | pass, also after the merged-in ADR file changes | fail | chosen |
| Skip a contained head with all its ADR files | pass, also for an ADR file the checked head removed | fail | rejected: the merge queue squashes, so a contained pull request that lands first keeps the removed file on master next to the checked pull request's ADR with the same number |
| Compare a contained head's ADR files by tree entry instead of passing the files the checked head holds, with no phase 1 comparison of the pull request's own ADR files | pass only while the merged-in file stays unchanged; an edit after the merge fails both pull requests | not covered: they fail only when another open pull request holds an ADR file with that number | rejected: an edit to a merged-in ADR file is a modification that merges cleanly, and two new ADR files with one number pass while no other open pull request holds that number |
| Compare blobs only, without the mode | pass | not covered | rejected: the same path and blob with another mode is an add/add conflict at merge |
| Keep the number-only comparison and renumber one of the ADRs | fail until the carrier lands | not covered | rejected: a renumber of a shared ADR breaks every pull request that carries it |

## Consequences

- **Positive**: a pull request can merge another open pull request's branch to
  pick up its ADR file without a red guard, and an ADR file carried unchanged
  by several pull requests no longer blocks them.
- **Negative**: phase 1 now also compares the head's added ADR files with each
  other, so its failure text covers two causes. A pull request that merged
  another open pull request and then replaced that pull request's ADR file
  with another one of the same number stays red until the other pull request
  drops the file or closes.
- **Neutral / follow-ups**: the planted contract tests guard each skip and the
  phase 1 comparison; the
  [ADR workflow page](../development/adr-workflow.md#what-the-ci-gate-counts-as-a-collision)
  lists what the guard counts as a collision.

## References

- req: fix the guard so a pull request that merged another open pull
  request's branch for its ADR file lands without a renumber, with planted
  cases for the carried file, the different file and a mutation of each skip
  (paraphrased; maintainer order on the ADR Collision Guard, 2026-12-02).
- [ADR-0386](0386-adr-numbering-collision-prevention.md): ADR numbering
  collision prevention.
- [ADR-0628](0628-adr-allocator-remote-aware.md): the phase 2 scan of open
  pull requests.
- `.github/workflows/rule-enforcement.yml`: job `adr-collision-check`.
- `scripts/ci/test_adr_collision_guard_workflow_contract.py`: class
  `AdrCollisionGuardPhaseTwo`.
