- **Windows job containment cleanup.** Failed Windows job containment in
  [`safe_subprocess.py`](scripts/lib/safe_subprocess.py) and its vendored `rc1-tester`
  [copy](tools/rc1-tester/src/vmaf_rc1_tester/_safe_subprocess.py) now suppresses `OSError` rather
  than only `ProcessLookupError` when killing the suspended child, so a kill `OSError` no longer
  loses the original containment error. Two tests in
  [`test_safe_subprocess.py`](scripts/lib/test_safe_subprocess.py),
  `test_contain_windows_child_keeps_failure_when_kill_raises` and
  `test_contain_windows_child_keeps_any_failure_when_kill_raises`, cover it.
