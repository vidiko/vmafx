- **The fail-closed CI audit now runs when a tracked `pyproject.toml` changes.**
  The audit now requires every tracked `pyproject.toml` to set pytest
  `filterwarnings = ["error"]` or to have a declared exemption
  ([fail-closed audit](scripts/ci/test_fail_closed_ci.py)).
  The `fail-closed-ci-contract` pre-commit hook includes `pyproject.toml` in its
  file pattern, so the pytest warning-filter audit runs locally as well as in CI.
