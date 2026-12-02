- **CI:** A hung `vcpkg install` no longer holds a Windows job until its time
  limit. `scripts/ci/setup-zimg-windows.ps1` gives each install attempt up to
  15 minutes (900 seconds), then stops it with every process it started,
  allows those processes a separate 60 seconds to exit, and tries once more.
  A hung download (job 143457007517 on 2026-12-02 waited 120 minutes) now
  holds the job for at most about 16 minutes before the second attempt, and
  two hung attempts fail the step after at most about 32 minutes. An attempt
  that fails on its own is stopped the same way, with any process it left
  running, and tried again at once, so the step can also fail within seconds;
  a process still running 60 seconds after a stop fails it without a second
  attempt. The script reads the processes an attempt started
  every 2 seconds, so a process started and left behind within one such
  interval escapes the stop.
