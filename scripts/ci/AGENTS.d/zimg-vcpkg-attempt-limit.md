---
paths:
  - scripts/ci/setup-zimg-windows.ps1
  - scripts/ci/tests/test_setup_zimg_windows.py
  - docs/development/ci.md
invariant: vcpkg attempt bounded; verify identity; shared stop scan and wait.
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
- Poll: wait up to 2 s between reads, plus scan time. Seed from live matching
  identities. Reject children older than claimed parent. Retain observations,
  including orphans.
- Windows: shortlist from `Win32_Process`. Hold candidate handle first.
  `NtQueryInformationProcess` through handle -> parent ID. Creation time from
  held process. Handle blocks PID reuse.
- Linux: one `/proc/<pid>/stat` record -> PPID (4), start tick (22).
  Parse after last `)`. Use start tick at seed, walk and stop.
- Bounds: `-AttemptSeconds` 1..3600 (default 900 = 1.66 x slowest healthy
  install, 541 s); `-Attempts` 1..3 (default 2, first included);
  `-StopSeconds` 1..600 (default 60).
- Stop order: final read, fresh identity check before each `Kill($true)`.
  Same path after timeout, nonzero exit and failed poll.
- Post-kill: up to 64 scans. Windows children retain PPID after parent exits.
  Held handles anchor scans. Kill and retain late children. One monotonic
  `-StopSeconds` allowance for rescans, additional kills and all waits.
- Failed final read -> stop known members. Scan error, unidentified process
  or surviving PID -> fail without retry. Include last reason and exit code
  if available.
- `Kill()` without `$true` forbidden: misses processes started since last read.
- Residual: descendant can escape if it starts and loses an unobserved
  parent between scans. Escaped process in log -> Windows job object.
- Linux tree kill: best-effort `SIGSTOP`, list children, `SIGKILL`, recurse
  through listed children. No exit wait. Rescan can find late children of
  live members. Reparented orphans lose the link to the held parent.
- Linux signal by PID after recheck -> reuse window. `pidfd_open` and
  `pidfd_send_signal` need native interop compiled by `Add-Type`. Windows
  production path already blocks PID reuse with held handles.
- Stop errors: `Win32Exception` fatal unless target exit verified.
  `AggregateException` can include unseen targets -> fatal even if root
  exits. Other errors -> fatal.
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
  identity check, split candidate read, lost parent lookup error, skipped
  post-kill scan, aggregate error demoted to warning, version status ignored,
  read error aborting cleanup, missing terminal reason.
  Bounds checked, including `-AttemptSeconds 1`. Hosted tests require Unix + `pwsh`.
