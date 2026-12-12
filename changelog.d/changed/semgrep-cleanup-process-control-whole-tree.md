- **Cleanup process-control Semgrep rule widened to the whole Python tree.**
  The rule now scans every Python file instead of the two `safe_subprocess`
  copies, and the remaining cleanup `kill` / `terminate` sites suppress
  `OSError`, including `testdata/_command.py`. The receiver set now also covers
  process-like names ending in `worker`, `daemon`, `server`, or `runner`, so a
  cleanup failure can no longer replace the exception being handled. See
  [`.semgrep.yml`](.semgrep.yml) and the rule tests in
  [`scripts/ci/tests/test_semgrep_cleanup_process_control.py`](scripts/ci/tests/test_semgrep_cleanup_process_control.py).
