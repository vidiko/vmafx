- **Runs that share a finished affected-suite test environment no longer wait for each other.**
  [`scripts/ci/run_affected_suites.py`](scripts/ci/run_affected_suites.py) records the checkout and editable package
  metadata in `.vmafx-editable` and skips re-pointing when it matches; matching finished venvs run under a shared
  lock, while building or re-pointing takes the exclusive lock behind a writer gate that holds back new readers.
  Building a missing environment still waits for its own installs, re-pointing another checkout still waits for active
  tests in that environment to finish, and the marker is cleared before installs so a failed re-point is retried
  rather than trusted. Failed stability checks and rounds are bounded, tests
  start only after a recheck under the shared lock, and lock waits share one cumulative budget that successful installation time does not consume.
  The venv format key is bumped so older runners use a separate directory,
  and the lock files carry that key too. A changed hatch version file or
  force-included file asks for a new install (#4044).
