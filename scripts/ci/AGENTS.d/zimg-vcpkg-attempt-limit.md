---
paths:
  - scripts/ci/setup-zimg-windows.ps1
  - scripts/ci/tests/test_setup_zimg_windows.py
  - docs/development/ci.md
invariant: vcpkg attempt time-limited; verify PID + start time; clean up on scan error; one post-kill wait.
area: gates
---
# Windows zimg vcpkg attempt limit

Script: `setup-zimg-windows.ps1`. Hang record: job 143457007517 (2026-12-02),
`Downloading msys2-coreutils-8.32-5` until 120-minute job limit. Full text:
`docs/development/ci.md`, "vcpkg install of zimg on Windows (2026-12-02)".

- `vcpkg install` = child process via `Start-Process -PassThru`; read
  `$process.Handle` once, else `ExitCode` empty after exit.
- Timed wait only: `Wait-Attempt` waits `WaitForExit` at most
  `$PollMilliseconds` (2000) per pass, `Stopwatch` budget, pass count bounded.
  Bare `WaitForExit()` = hang until job limit.
- Poll: wait up to 2 s between reads, plus scan time. Key ancestry by PID +
  start time. Seed with identities still present in the read. Keep handles on
  observed descendants, including orphans. Windows handles block PID reuse.
  Scan cost: 120-135 ms over ~1360 Linux processes. Windows unmeasured.
- Bounds: `-AttemptSeconds` 1..3600 (default 900 = 1.66 x slowest healthy
  install, 541 s); `-Attempts` 1..3 (default 2, first included);
  `-StopSeconds` 1..600 (default 60).
- Stop order: final read, fresh identity check before each `Kill($true)`, one
  `-StopSeconds` wait after the kills. Same path after timeout, nonzero exit
  and failed poll. Failed final read still stops held members. Scan error,
  unverified identity or process still running -> fail without retry. Include
  last attempt's reason and any available exit code.
- `Kill()` without `$true` forbidden: misses processes started since last read.
- Residual: descendant started and orphaned between observations can escape.
  Unix PID can recycle between identity check and kill. Revisit trigger:
  hang log showing escaped process -> Windows job object per attempt.
- Stop errors: `Win32Exception` / `AggregateException` -> warning, wait decides;
  any other error -> step fails.
- Race: vcpkg exit between timed wait and stop possible. Kill on exited process
  returns, no throw. After stop read `ExitCode`: 0 -> install complete, break;
  stopped process reports nonzero (-1 Windows `TerminateProcess`, 137 Linux).
- No step `timeout-minutes`: step limit stops without retry and counts against
  job limit (ADR-3367). Defaults change -> recheck job-limit table in `ci.md`.
- Tests: `scripts/ci/tests/test_setup_zimg_windows.py`, pwsh + bash stand-in
  vcpkg (`hang` / `hang3` / `orphan` / `fail` / `failchild` / `ok` per call;
  wrong arguments exit 8; process of earlier call still running exit 10).
  Mutants pinned: untimed wait, poll dropped, one wait per member, kill of
  vcpkg alone (step fails naming children; retry meets live child), stop
  skipped after failed attempt, stop error leaving child running, exit-code
  check dropped, `pkgconf` without triplet, PID-only ancestry, missing pre-kill
  identity check, read error aborting cleanup, missing terminal reason.
  Bounds checked, including `-AttemptSeconds 1`. Hosted tests require Unix + `pwsh`.
