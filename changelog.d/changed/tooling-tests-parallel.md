- Tooling Tests run Python test files on four pytest-xdist workers with `loadfile`
  distribution, while suites without an explicit worker count stay sequential.
  See [suite_registry.py](scripts/ci/suite_registry.py).
