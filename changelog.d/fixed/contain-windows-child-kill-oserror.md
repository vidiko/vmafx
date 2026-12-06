- **Windows job containment cleanup.** Failed Windows job containment in
  `safe_subprocess.py` and its vendored `rc1-tester` copy now suppresses
  `OSError` rather than only `ProcessLookupError` when killing the suspended
  child, so a kill `OSError` no longer loses the original containment error.
