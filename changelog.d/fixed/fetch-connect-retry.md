- **CI:** network `git clone` calls in CI scripts, workflows and container recipes go through one shared bounded-retry helper, including the `git -c <key>=<value> clone` form the upstream-consumer compat scripts use; the fetch contract test refuses a raw network clone, including the `git -c` and `git -C` shapes.
  See [`test_fetch_connect_retry.py`](scripts/ci/tests/test_fetch_connect_retry.py).
