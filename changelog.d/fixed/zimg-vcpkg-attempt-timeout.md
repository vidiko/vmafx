- **CI:** A hung `vcpkg install` no longer holds a Windows job until its time
  limit. `scripts/ci/setup-zimg-windows.ps1` stops an install attempt, with
  every process it started, after 900 seconds, waits for those processes to
  exit, and tries once more. A hung download (job 143457007517 on 2026-12-02
  waited 120 minutes) now holds the job for about 15 minutes before the second
  attempt, and when that one fails too, the step fails with its reason after
  about 30 minutes.
