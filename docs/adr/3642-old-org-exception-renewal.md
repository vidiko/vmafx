# ADR-3642: Renew the old organisation reference exceptions through 2026-12-11

- **Status**: Accepted
- **Date**: 2026-12-01
- **Deciders**: lusoris
- **Tags**: `ci`

## Context

`scripts/ci/check-old-org-refs.py` rejects references to the obsolete GitHub
organisation in tracked text. Four of its exception rules are dated MEL
category C exceptions (ten days), first entered on 2026-11-20 with `EXPIRY`
2026-11-30. They cover references that cannot move yet, because the vidiko
image tags and the re-vendored files do not exist. From 2026-12-01 the expired
rules made the Rules step fail on `master` and on every pull request.

## Decision

Renew the category C exceptions for one more interval: `ENTRY` is 2026-12-01
and `EXPIRY` is 2026-12-11. The pre-move tester identity rule (MEL category D,
expiring 2027-03-20) keeps its own 2026-11-20 entry date. Revisit when the
vidiko image tags publish: rewrite the remaining references then and drop
these exceptions. `scripts/ci/tests/test_check_old_org_refs.py` pins the window
and plants a 2026-12-12 run that must fail.

## Alternatives considered

| Option | Rules step | Risk | Verdict |
| --- | --- | --- | --- |
| Renew the category C exceptions for one interval to 2026-12-11 | green | the references stay ten more days; the planted 2026-12-12 test proves they expire again | chosen |
| Rewrite the remaining references to vidiko now | green | the vidiko image tags and the re-vendored files do not exist yet, so the new names would not resolve | rejected until the tags publish |
| Leave the exceptions expired | red on every pull request | blocks all landings | rejected |

## Consequences

- **Positive**: the Rules step passes again on `master` and on pull requests
  through 2026-12-11.
- **Negative**: the old organisation references stay in the tree for ten more
  days.
- **Neutral / follow-ups**: when the vidiko image tags publish, rewrite the
  remaining references and remove these exceptions. If the tags have not
  published by 2026-12-11, the check fails again and the exceptions need a new
  decision.

## References

- req: renew the expired category C exceptions in one pull request for one
  interval, entered 2026-12-01 and expiring 2026-12-11, with a planted
  2026-12-12 run that must fail; revisit when the vidiko image tags publish
  (paraphrased; maintainer decision on the expired exceptions, 2026-12-01).
- `scripts/ci/check-old-org-refs.py`: `ENTRY`, `EXPIRY`, `ExceptionRule`.
- `scripts/ci/tests/test_check_old_org_refs.py`:
  `test_renewed_category_c_window`, `test_planted_day_after_renewal_fails`.
- [Pre-commit hooks](../development/pre-commit-hooks.md#old-organisation-references):
  the old organisation reference check.
