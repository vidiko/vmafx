- **CI** The automatic Python lock refresh moves only the pins an updated input requires. It used to
  resolve all 30 locks to the newest releases, so one uv update carried 52 unrelated version
  changes, some younger than the three-day minimum release age
  ([ADR-3560](docs/adr/3560-python-lock-refresh.md),
  [tests](scripts/ci/tests/test_python_dependency_locks.py)).
