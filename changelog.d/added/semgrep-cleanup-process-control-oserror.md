- **Semgrep rule vmaf-py-cleanup-process-control-oserror.** Adds a Semgrep rule
  that refuses unguarded process-control calls (`terminate`, `kill`,
  `send_signal`, `os.kill`, `os.killpg`) inside `except` handlers and `finally`
  blocks in `safe_subprocess.py` and its vendored `rc1-tester` copy. Requiring
  cleanup paths to catch or suppress `OSError` prevents a cleanup failure from
  replacing the exception being handled.
