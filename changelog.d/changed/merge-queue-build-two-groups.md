- **The merge queue builds up to two queued pull requests at once.** A third
  waits for a build slot. With five simultaneous builds, the jobs for one
  queued pull request waited a median of 60 minutes for a runner. Up to five
  pull requests can still merge together after checks pass. See the
  [repository security policy](.github/repository-security-policy.json) and
  [ADR-3660](docs/adr/3660-apt-retry-window-and-queue-bound.md).
