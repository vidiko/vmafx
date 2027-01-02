---
paths:
  - scripts/ci/tidy_baseline.py
  - scripts/ci/tidy-ratchet.py
  - scripts/ci/tidy-baseline-*.json
  - scripts/ci/check-tidy-coverage.py
  - scripts/ci/tidy_changed_route.py
  - scripts/ci/praetor_tidy_coverage.py
  - scripts/ci/tests/test_tidy_ratchet.py
  - scripts/ci/tests/test_ci_impact.py
  - scripts/ci/tests/test_tidy_scoped_write.py
  - scripts/ci/tests/test_check_tidy_coverage.py
  - scripts/ci/tests/test_tidy_changed_route.py
  - scripts/ci/tests/test_praetor_tidy_coverage.py
invariant: `tus` derives from `measured_sources`; every baseline reader rejects a missing or malformed source list.
area: tidy
---
<!-- markdownlint-disable MD013 MD060 -->
# Tidy ratchet `tus` count invariant

- Baseline `tus` = `len(measured_sources)`, always.
- `Measurement.tus` = derived property. Full + scoped writers serialize
  source-list length, source additions and deleted-source drops included.
- `Measurement.from_json` rejects baseline that omits `measured_sources`,
  has entries other than non-empty source-path strings, or stores `tus` that
  disagrees with list length. Scoped write on such baseline: refused, stale
  count never kept.
- Every baseline reader (coverage, changed-file routing, praetor rendering)
  validates through `tidy_baseline.load_measured_sources`; missing or malformed
  list fails closed, never reads as empty.
- `tidy_baseline.load_document` names file when content is not JSON; non-object
  baseline fails every reader, compare path included.
- New importer of `tidy_baseline.py` -> add it to hook `files:` patterns.
- `test_every_checked_in_baseline_counts_its_measured_sources` checks every
  committed `scripts/ci/tidy-baseline-*.json`. Update counts only by regenerating
  or via guarded scoped write; never hand-edit warnings.
