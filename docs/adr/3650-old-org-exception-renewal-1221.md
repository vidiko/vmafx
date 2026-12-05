# ADR-3650: Renew the old organisation reference exceptions through 2026-12-21

- **Status**: Proposed
- **Date**: 2026-12-05
- **Deciders**: lusoris
- **Tags**: `ci`

## Context

[ADR-3642](3642-old-org-exception-renewal.md) renewed the four MEL category C
exceptions of `scripts/ci/check-old-org-refs.py` for one interval, from
2026-12-01 to 2026-12-11, and asked for a new decision if the references could
not move by then.

On 2026-12-05 a scan of `master` (`e8f15a9269`) with the checker's own `scan()`
over every tracked file found 0 findings on 2026-12-11 and 92 findings in 34
files on 2026-12-12. They fall into three groups:

- 64 container image references wait for the image tags under vidiko, which
  publish with the next release.
- 16 lines (the rename notice in the agent instruction files and the
  issue-reference provenance records) wait for the permanent-record marker
  change.
- 12 lines sit in files that other repositories own: the FFmpeg patch series
  pin in `build-config.env` (the latest signed series still carries the old
  workflow identity), the banners of the vendored Pelorus files and the markers
  in `docs/api/pelorus-interop.md` (Pelorus still names the old organisation),
  and the Praetor-rendered `lua/standards.lua` and markdownlint package files.

Without a decision, the Rules step fails on `master` and on every pull request
from 2026-12-12, the same queue stop as on 2026-12-01.

## Decision

Renew the category C exceptions for one more interval: `ENTRY` is 2026-12-11
and `EXPIRY` is 2026-12-21. The renewed interval starts where the current one
ends, so landing it early does not shorten the ten days. The pre-move tester
identity rule (MEL category D, expiring 2027-03-20) keeps its own dates.
`scripts/ci/tests/test_check_old_org_refs.py` pins the window and plants a
2026-12-22 run that must fail.

Each group above drops out of the exceptions when its source fix lands. When
all three have landed, remove the category C exceptions.

## Alternatives considered

| Option | Rules step from 2026-12-12 | Risk | Verdict |
| --- | --- | --- | --- |
| Renew the category C exceptions for one interval to 2026-12-21 | green | the references stay ten more days; the planted 2026-12-22 test proves they expire again | chosen |
| Clear every reference at its source by 2026-12-11 | green only if all land | five changes in other repositories and the release must all land within six days; one slip stops every landing | rejected |
| Leave the exceptions to expire | red on every pull request | blocks all landings | rejected |

## Consequences

- **Positive**: the Rules step stays green on `master` and on pull requests
  through 2026-12-21.
- **Negative**: the old organisation references stay in the tree for ten more
  days; this is the second renewal of the same exceptions.
- **Neutral / follow-ups**: the image tag release, the permanent-record marker
  change, a Pelorus re-vendor, the Praetor package rename and the next FFmpeg
  patch series each remove part of the set. If any group is left on
  2026-12-21, the check fails again and that group needs a new decision.

## References

- [ADR-3642](3642-old-org-exception-renewal.md): the renewal this one
  supersedes.
- `scripts/ci/check-old-org-refs.py`: `ENTRY`, `EXPIRY`, `ExceptionRule`.
- `scripts/ci/tests/test_check_old_org_refs.py`:
  `test_renewed_category_c_window`, `test_planted_day_after_renewal_fails`.
- [Pre-commit hooks](../development/pre-commit-hooks.md#old-organisation-references):
  the old organisation reference check.
