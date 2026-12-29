- **The open Scorecard finding `CI-Tests` has a dated exception.** The ruleset
  requires the aggregated checks, but Scorecard reads only the first 30 check
  suites of a head, and a head pushed as a draft fills them with skipped runs.
  The entry in [`exceptions.yaml`](exceptions.yaml) ends on 2027-04-24;
  `scripts/ci/lint_exceptions.py check` now reads that file and fails once an
  entry has expired.
