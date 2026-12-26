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

- `scripts/ci/check-old-org-refs.py`: `ENTRY`, `EXPIRY`, `ExceptionRule`.
- `scripts/ci/tests/test_check_old_org_refs.py`:
  `test_renewed_category_c_window`, `test_planted_day_after_renewal_fails`.
- [Pre-commit hooks](../development/pre-commit-hooks.md#old-organisation-references):
  the old organisation reference check.

### Status update 2026-12-12

The exceptions expired on 2026-12-11 with none of the three triggers met: the
vidiko image tags are not published, the next ffmpeg-patches series is not yet
signed under the vidiko identity, and Praetor still renders the old names. From
2026-12-12 the reference check failed on every pull request. The exceptions are
renewed for one more MEL category C interval, 2026-12-12 to 2026-12-22:
[`check-old-org-refs.py`](../../scripts/ci/check-old-org-refs.py) sets `ENTRY` to
2026-12-12 and `EXPIRY` to 2026-12-22, and
[`test_check_old_org_refs.py`](../../scripts/ci/tests/test_check_old_org_refs.py)
plants a 2026-12-23 run that must fail. Before 2026-12-22 each exception is
re-filed with its own category and trigger; renewing the shared window again
needs a new decision (maintainer decision, paraphrased;
vmafx-old-org-exceptions-expired-20261212, 2026-12-12, old organisation
exception renewal).

### Status update 2026-12-22

The shared window ends. Each exception now has its own MEL category, entry date
and trigger, as the 2026-12-12 decision required:

| Exception | Category, expiry | Trigger |
| --- | --- | --- |
| Vendored Pelorus files, the interoperability guide and its inline markers | D, 2027-04-21 | Pelorus is re-vendored from vidiko/pelorus |
| Files rendered by Praetor | D, 2027-04-21 | Praetor renders the new names |
| `FFMPEG_FIX_SERIES_REPO` in `build-config.env` | C, 2027-01-01 | the pin moves to a series signed under vidiko ([issue 3917](https://github.com/vidiko/vmafx/issues/3917)) |
| Kubernetes and chart image references | C, 2027-01-01 | the vidiko image packages are public ([issue 3916](https://github.com/vidiko/vmafx/issues/3916)) |

The first two depend on releases of other repositories, so a ten-day window only
repeated the renewal. The last two are changes this repository makes itself and
keep the short window. `ENTRY` and `EXPIRY` are gone from
[`check-old-org-refs.py`](../../scripts/ci/check-old-org-refs.py), and `expiry`
is a required field of `ExceptionRule`.
[`test_check_old_org_refs.py`](../../scripts/ci/tests/test_check_old_org_refs.py)
checks that each window matches its category and plants the day after expiry for
both categories (maintainer decision, paraphrased;
vmafx-old-org-exceptions-expired-20261212, 2026-12-12, old organisation
exception renewal).

### Status update 2026-12-23

The `FFMPEG_FIX_SERIES_REPO` exception is gone: `build-config.env` pins
ffmpeg-patches v0.8.0-rc.2, a series signed under vidiko
([issue 3917](https://github.com/vidiko/vmafx/issues/3917)). The update of
2026-12-22 called that move a change this repository makes itself. It also
needed the new series release in vidiko/ffmpeg-patches.

Every dated exception now names its trigger in its reason, including the inline
markers and the tester guide's pre-move signing identity.
[`test_check_old_org_refs.py`](../../scripts/ci/tests/test_check_old_org_refs.py)
fails when a dated reason names none.
