- **The merge queue builds two groups at once instead of five.** Each group
  runs about 169 jobs on a pool of 60 concurrent jobs, and with five groups
  building, the jobs of one group waited a median of 60 minutes for a runner.
  [`repository-security-policy.json`](.github/repository-security-policy.json)
  now sets `max_entries_to_build` to 2 and keeps up to five entries per group
  ([ADR-3660](docs/adr/3660-apt-retry-window-and-queue-bound.md)).
