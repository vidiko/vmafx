<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3663: Move the praetor pin to d2072cac and fix what its new gates find

- **Status**: Accepted
- **Date**: 2026-12-22
- **Deciders**: lusoris
- **Tags**: ci, governance, standards, security

## Context

The markdownlint tool that praetor renders into `tools/markdownlint/` locked
parse5 8.0.1, which has CVE-2026-133245 (denial of service through malformed
Unicode, fixed in 8.1.1). The Trivy job of the Lint workflow fails on master for
it. The lock file is one of praetor's own texts, so a local edit would fail the
audit; the fix has to come with the engine.

Praetor `d2072cacfdef` renders parse5 8.1.1. The pin moves from `4ae64cb27e56`,
so the gates added in between apply as well:

- BPF sources the kernel loads need a dual licence
  ([ADR-3662](3662-bpf-source-dual-licence.md)).
- Every container image reference needs a digest, in test fixtures too.
- A repository with a release workflow needs a `unit` and an `integration` test
  level, each with a test file and a CI job that runs it.
- A release-please configuration that creates drafts must create the tag too
  ([ADR-3664](3664-release-tag-at-merge.md)).
- The figure player leaves the tree. `tools/figures/player.lock.json` names a
  praetor release archive instead.

## Decision

- Move `PRAETOR_REF` to `d2072cacfdef079cf4d5168ddb07eeac7d4d5cec` under
  [ADR-1351](1351-praetor-engine-pin-move.md)'s conditions and take the output
  of `praetorctl adopt -force`. The plain form refuses the lock file the old
  engine wrote.
- Fix the findings at their source instead of recording them:
  - test fixtures use hosts under `.invalid` or a digest form;
  - `release.test_levels` binds `integration` to the Netflix CPU Golden job,
    which runs the built library and CLI through the Python harness.
- Record four image references in `.standards-baseline.json`: two compose
  services and one Kubernetes manifest name images this repository builds
  itself, and one compose service reuses such an image. Nothing pulls them, so
  no digest exists. The engine gap is reported in tekmora/praetor#2223.
- Pin `jscpd` 5.4.2 in `tools/jscpd/`, the two files taken from praetor.
  `dedupe scan` now fails when it cannot run that release, and praetor ships it
  to no adopter. The Standards gate installs it, and
  `scripts/git-hooks/dedupe-scan.sh` provides it to the hooks and to make. On
  Windows that script skips the scan and says so: the engine passes every file
  in one command line, which is longer than Windows allows.
- Accept static figures on the documentation site until the pin reaches a
  released engine. The pinned commit is in no release, so the lock file names no
  archive.

## Alternatives considered

| Option | Why not |
|---|---|
| Edit `tools/markdownlint/package-lock.json` here | The audit hashes the file, and the next adoption would undo the edit. |
| Ignore the CVE in Trivy | A fixed version exists. |
| Wait for a praetor release | Master stays red on Lint until then; the lost part is the animation of the site's figures, whose static form carries the same content. |
| Record all 16 findings in the baseline | Twelve have a fix in this repository. |

## Consequences

- **Positive**: the Trivy finding is gone at its source, and the release gate
  knows which job proves the integration level.
- **Negative**: the figures on the documentation site do not animate until the
  pin moves to a released engine.
- **Neutral**: no score, C API or build change.
- **Follow-ups**: remove the four baseline rows when tekmora/praetor#2223 lands;
  move the pin to a released engine to get the player back.

## References

- Controller decision of 2026-12-22 (paraphrased): take the parse5 fix by moving
  the engine pin, after the `AGENTS.md` chain-cap change has landed.
- [ADR-1351](1351-praetor-engine-pin-move.md),
  [ADR-3337](3337-praetor-pin-320b058d-test-timeout.md).
- tekmora/praetor#2223.
