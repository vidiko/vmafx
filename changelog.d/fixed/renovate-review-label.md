- Mark dependency updates that need a review with the label `manual-review`
  instead of `hold`. `hold` stops every landing tool, so each reviewed Renovate
  pull request stayed parked until a person removed the label. A test now fails
  when any part of [`renovate.json`](renovate.json) sets `hold`
  ([`test_renovate_review_hold.py`](scripts/ci/tests/test_renovate_review_hold.py)).
