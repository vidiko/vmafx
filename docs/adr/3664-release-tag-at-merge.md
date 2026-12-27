<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3664: Create the release tag when the release PR merges

- **Status**: Accepted
- **Date**: 2026-12-23
- **Deciders**: lusoris
- **Tags**: release, ci, governance

## Context

[ADR-1127](1127-single-semver-release-stream.md) lets release-please create a
draft release and leaves the tag to the person who publishes that draft. Until
then the merged release has no tag, although the manifest on `master` already
names its version.

Praetor `d2072cacfdef` ([ADR-3663](https://github.com/vidiko/vmafx/blob/e58685fa34345b8fa16b0555cad4c8cfbe6e289a/docs/adr/3663-praetor-pin-d2072cac.md)) adds the audit
rule `release-own-publisher`. It fails a repository whose release-please
configuration creates drafts without creating the tag, because the tag then
depends on a later manual step.

release-please 17.6.0 has the setting `force-tag-creation` for this case. Its
configuration schema describes it as creating the Git tag for a draft release
immediately.

## Decision

- Set `force-tag-creation: true` next to `draft: true` in
  `release-please-config.json`.
- Merging the release PR now makes the tag public. Publishing the draft makes
  the packages public. Both need a release go from the maintainer, and
  [the release page](../development/release.md#acts-that-need-a-release-go)
  lists both.
- A public tag is neither moved nor reused. A draft that turns out wrong is
  deleted, and the fix ships as the next patch version.
- The publication workflows keep their trigger, the `release.published` event.

This replaces the statement in ADR-1127 that publishing the draft creates the
tag. The rest of that record stands.

## Alternatives considered

| Option | Why not |
|---|---|
| Create the draft in our own release step | It keeps the tag back until publication, but adds release code that this repository would have to maintain. |
| Ask for an exception in the engine | Lint on `master` stays red until the engine has one, and the tag stays tied to a manual step. |
| Publish without a draft | The maintainer's check before the packages go out would be lost. |

## Consequences

- **Positive**: the tag always matches the version on `master`, and the engine
  audit passes.
- **Negative**: a cut that turns out wrong after the merge uses up its version
  number. Go's module proxy may already have served it.
- **Neutral**: the setting first takes effect at the next release PR. No
  workflow in this repository starts on a tag push.

## References

- `req` (paraphrased, controller decision of 2026-12-23): create the tag at
  merge with release-please's own setting, and name both release steps as acts
  that need a release go.
- [ADR-1127](1127-single-semver-release-stream.md),
  [ADR-3292](3292-release-line-restart-0x.md),
  [ADR-3663](https://github.com/vidiko/vmafx/blob/e58685fa34345b8fa16b0555cad4c8cfbe6e289a/docs/adr/3663-praetor-pin-d2072cac.md).
- release-please 17.6.0, `schemas/config.json`, property `force-tag-creation`.
