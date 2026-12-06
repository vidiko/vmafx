- **`filelock` moves from 4.2.7 to 4.3.3 in the nine Python hash locks that pin it.** OSV lists 30
  advisories against 4.2.7. `filelock` is a transitive, lock-only pin, so Renovate never opened an
  update for it: the locks in
  [`requirements/locks/manifest.json`](https://github.com/vidiko/vmafx/blob/master/requirements/locks/manifest.json)
  sit in Renovate's `ignorePaths`, and its OSV alerts cover direct dependencies only. `osv-scanner`
  2.7.1 over all 30 manifest locks reports 9 vulnerable package rows before the bump and none after
  it; `make python-locks-check` passes on the new hashes.
- **New `OSV Lockfiles` check scans every Python hash lock for known advisories.**
  [`scripts/ci/osv-lockfile-gate.py`](https://github.com/vidiko/vmafx/blob/master/scripts/ci/osv-lockfile-gate.py)
  (`make osv-lockfile-gate`, tested in
  [`scripts/ci/tests/test_osv_lockfile_gate.py`](https://github.com/vidiko/vmafx/blob/master/scripts/ci/tests/test_osv_lockfile_gate.py))
  runs `osv-scanner` over each lock in
  [`requirements/locks/manifest.json`](https://github.com/vidiko/vmafx/blob/master/requirements/locks/manifest.json)
  and fails a pull request that adds or keeps an unignored vulnerable pin; a
  scan that does not complete fails too, and a local run with another version
  is named in the output. The `OSV Lockfiles` job in
  [`.github/workflows/security-scans.yml`](https://github.com/vidiko/vmafx/blob/master/.github/workflows/security-scans.yml)
  installs the pinned, checksum-verified release and first proves itself on a
  planted `filelock==4.2.7` lock with an empty scanner config, which must fail.
  It is required through the aggregator.
- **`check_python_dependency_locks.py write --upgrade-package NAME` upgrades a pinned package.**
  [`scripts/ci/check_python_dependency_locks.py`](https://github.com/vidiko/vmafx/blob/master/scripts/ci/check_python_dependency_locks.py)
  regenerates only the locks that pin `NAME`: the named packages move, plus any pins their new
  releases require, while other compatible pins stay, so a fix for a lock-only advisory is one
  command (tested in
  [`scripts/ci/tests/test_python_dependency_locks.py`](https://github.com/vidiko/vmafx/blob/master/scripts/ci/tests/test_python_dependency_locks.py);
  see
  [`docs/development/dependency-advisories.md`](https://github.com/vidiko/vmafx/blob/master/docs/development/dependency-advisories.md)).
