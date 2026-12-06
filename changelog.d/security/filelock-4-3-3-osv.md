- **`filelock` moves from 4.2.7 to 4.3.3 in the nine Python hash locks that pin it.** OSV lists 30
  advisories against 4.2.7. `filelock` is a transitive, lock-only pin, so Renovate never opened an
  update for it: the locks sit in Renovate's `ignorePaths`, and its OSV alerts cover direct
  dependencies only. `osv-scanner` 2.7.1 over all 30 manifest locks reports 9 vulnerable package
  rows before the bump and none after it; `make python-locks-check` passes on the new hashes.
