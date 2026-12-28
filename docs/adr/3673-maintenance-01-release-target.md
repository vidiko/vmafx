<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3673: Keep 0.1 fixes independent of the next minor

- **Status**: Proposed
- **Date**: 2026-12-27
- **Deciders**: VMAFx maintainers
- **Tags**: release, ci, security

## Context

The 0.1.2 release predates fixes to container scoring, device frame colour and input provenance. The default branch also contains a new timeline schema. Its generated release pull request proposes 0.2.0. Overriding that version would ship a feature in a patch.

## Decision

Use one maintenance branch, `release-0.1.x`, from the last verified patch. Extend the existing protection policy, pull request workflows and queue checks to that branch. Keep the release workflow on `master`. A manual dispatch can target the maintenance branch for both phases of release-please. Keep the single package, tag namespace, draft gate and publication process.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Wait for 0.2.0 | One branch | Fixes wait on unrelated work | Prevents a maintenance release |
| Override the version on master | No backports | Includes the new schema | Violates the 0.x version contract |

## Consequences

- **Positive**: Maintainers can release a tested fix before the next minor.
- **Negative**: Each backport needs its own review, queue checks and release evidence.
- **Neutral / follow-ups**: Verify the live rules on both branches. Revisit maintenance when 0.2.0 ships.

## References

- [Release process](../development/release.md)
- [ADR-3292](3292-release-line-restart-0x.md)
- Source: req (paraphrased), 2026-12-27, ship verified fixes independently of unfinished feature work.
