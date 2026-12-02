- **CI:** A hung `vcpkg install` no longer holds a Windows job until its time
  limit. `scripts/ci/setup-zimg-windows.ps1` stops an install attempt, with
  every process it started, after 900 seconds and tries once more, so a hung
  download (job 143457007517 on 2026-12-02 waited 120 minutes) now costs at
  most 15 minutes, and a second failure fails the step with its reason.
