- Pull requests opened as drafts no longer lower the OpenSSF Scorecard
  CI-Tests score; a unit-test job runs on draft heads and the Required Checks
  Aggregator fails a head Scorecard would count as untested (ADR-3659), checked by
  [`test_scorecard_ci_tests_window.py`](scripts/ci/tests/test_scorecard_ci_tests_window.py).
