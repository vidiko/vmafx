- **Two CI test modules now clean up the temporary directories they create.**
  [`scripts/ci/tests/test_ci_impact.py`](scripts/ci/tests/test_ci_impact.py) and
  [`scripts/ci/tests/test_heavy_link_targets.py`](scripts/ci/tests/test_heavy_link_targets.py)
  register `TemporaryDirectory` cleanup, so a run with an empty `TMPDIR` leaves it empty (#4046).
