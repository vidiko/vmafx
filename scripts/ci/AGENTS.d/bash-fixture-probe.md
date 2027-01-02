---
paths:
  - scripts/ci/tests/bash_test_support.py
  - scripts/ci/tests/test_bash_test_support.py
  - scripts/ci/test_git_fixture_isolation.py
  - scripts/ci/test_fail_closed_ci.py
  - scripts/ci/tests/test_level_zero_single_source.py
invariant: Windows fixtures probe Bash before shell scripts, skip with a reason, and omit the Windows-only cleanup fixture.
area: tests
---
<!-- markdownlint-disable MD013 MD060 -->
# Bash probe and Windows fixture contracts

## Shell probe

`scripts/ci/tests/bash_test_support.py` probes `shutil.which("bash")` with a
small script before a CI test hands a shell fixture to Bash. On POSIX an
unusable shell fails the test; on Windows it raises `SkipTest` with the probe
reason, because the WSL launcher can appear on PATH without a usable
distribution. Relative PATH matches are converted to absolute paths before
probing. Timeouts, `OSError`, and `CommandOutputLimitExceeded` from the probe
become diagnostic failure reasons instead of escaping as test errors. The
probe prints `PROBE_MARKER` and requires exit zero plus that marker, so a
non-Bash executable with exit zero is rejected.

## Fixture invocation

- `exercise()` runs `.py` helpers with `sys.executable` and shell helpers
  (`bash_test_support` probe) only for non-Python helpers; Python-only helpers
  must keep running when Bash is unavailable on Windows.
- `sentinel_damage()` probes Bash only for scripts that are not `.py`.
  `run_sentinels()` propagates `SkipTest`, so an unavailable Windows shell
  marks the shard skipped instead of recording a fake sentinel failure.
- `sentinel_run()` selects the requested shard before any fixture runs; mocked
  shard-selection tests must not require a usable Bash.
- On Windows `hook_scripts()` removes only `CLEANUP_FIXTURE` from hook sentinel
  runs. Other shell and Python hook fixtures keep their coverage; the cleanup
  fixture stays covered by its direct fixture test.

## Contract tests

`scripts/ci/tests/test_bash_test_support.py` covers missing and unusable
shells, relative PATH entries, missing markers, non-text output, timeouts,
output limits, and the POSIX failure contract.
`scripts/ci/test_git_fixture_isolation.py` covers Python-helper execution
without a Bash probe, Windows cleanup-fixture omission, shard selection
without a Bash probe, and `SkipTest` propagation.
