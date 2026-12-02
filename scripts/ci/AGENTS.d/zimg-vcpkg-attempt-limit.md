---
paths:
  - scripts/ci/setup-zimg-windows.ps1
  - scripts/ci/tests/test_setup_zimg_windows.py
  - docs/development/ci.md
invariant: Each vcpkg attempt time-limited; stop kills whole tree + bounded wait; exit 0 after stop = done.
area: gates
---
# Windows zimg vcpkg attempt limit

Script: `setup-zimg-windows.ps1`. Hang record: job 143457007517 (2026-12-02),
`Downloading msys2-coreutils-8.32-5` until 120-minute job limit. Full text:
`docs/development/ci.md`, "vcpkg install of zimg on Windows (2026-12-02)".

- `vcpkg install` = child process via `Start-Process -PassThru`; read
  `$process.Handle` once, else `ExitCode` empty after exit.
- Timed wait only: `WaitForExit($AttemptSeconds * 1000)`. Bare `WaitForExit()`
  = hang until job limit.
- Bounds: `-AttemptSeconds` 1..3600 (default 900 = 1.66 x slowest healthy
  install, 541 s); `-Attempts` 1..3 (default 2, first included);
  `-StopSeconds` 1..600 (default 60).
- Stop order: process-table snapshot of descendants first (orphan names no
  parent), then `Kill($true)`, then one shared `-StopSeconds` deadline over
  vcpkg + snapshot. Member still running -> throw naming process ID; no
  next attempt beside live download.
- `Kill()` alone forbidden: leaves downloader child running.
- Stop errors: `Win32Exception` / `AggregateException` -> warning, wait decides;
  any other error -> step fails.
- Race: vcpkg exit between timed wait and stop possible. Kill on exited process
  returns, no throw. After stop read `ExitCode`: 0 -> install complete, break;
  stopped process reports nonzero (-1 Windows `TerminateProcess`, 137 Linux).
- No step `timeout-minutes`: step limit stops without retry and counts against
  job limit (ADR-3367). Defaults change -> recheck job-limit table in `ci.md`.
- Tests: `scripts/ci/tests/test_setup_zimg_windows.py`, pwsh + bash stand-in
  vcpkg (`hang` / `fail` / `ok` per call; wrong arguments exit 8). Mutants
  pinned: untimed wait, `Kill()` alone, exit-code check dropped, `pkgconf`
  without triplet. Skips on Windows; missing `pwsh` fails on hosted runner.
