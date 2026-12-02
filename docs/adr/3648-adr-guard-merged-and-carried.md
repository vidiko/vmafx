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

Phase 2 passes over an open pull request whose head the checked head contains,
because that pull request's ADR files are part of the checked one. It passes an
ADR file that the open pull request holds with an equal tree entry: same path,
same mode, same type and same blob. Phase 1 fails when two ADR files the pull
request adds share a number, which also covers the ADR files of a pull request
that phase 2 passes over because this head contains it. Against an open pull
request that phase 2 does not pass over, another file with the same number, or
the same path with other content or another mode, still fails.
`scripts/ci/test_adr_collision_guard_workflow_contract.py` runs both steps
against planted pull requests and plants a mutation of each skip and of the
phase 1 comparison.

## Alternatives considered

| Option | Carried and merged-in ADR files | Duplicates inside one pull request | Verdict |
| --- | --- | --- | --- |
| Skip a contained head; pass an equal tree entry; compare the pull request's own ADR numbers in phase 1 | pass, also after the merged-in ADR file changes | fail | chosen |
| Compare a contained head's ADR files by tree entry instead of skipping that pull request | pass only while the merged-in file stays unchanged; an edit after the merge fails both pull requests | fail only through phase 2 | rejected: an edit to a merged-in ADR file is a modification that merges cleanly |
| Compare blobs only, without the mode | pass | not covered | rejected: the same path and blob with another mode is an add/add conflict at merge |
| Keep the number-only comparison and renumber one of the ADRs | fail until the carrier lands | not covered | rejected: a renumber of a shared ADR breaks every pull request that carries it |

## Consequences

- **Positive**: a pull request can merge another open pull request's branch to
  pick up its ADR file without a red guard, and an ADR file carried unchanged
  by several pull requests no longer blocks them.
- **Negative**: phase 1 now reads the head as well as the base, so its failure
  text covers two causes.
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
