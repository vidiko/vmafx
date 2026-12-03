- **CI:** A hung `vcpkg install` gets one retry on Windows. The script waits
  up to 15 minutes (900 seconds) per attempt and gives the processes a shared
  60 seconds to exit after issuing the kills. Allow about 16 minutes before
  retrying a hung attempt or 32 minutes for two hangs, plus time to read the
  process table and issue the kills. Two attempts can fail within seconds when
  both exit and cleanup finishes promptly. The script reports the last
  attempt's reason and any available exit code. A read or verification
  failure stops the retry after cleanup. The script waits up to 2 seconds
  between process-table reads, plus the time to read and walk the table.
  A descendant started and orphaned between observations can escape the stop.
  See [when to use a Windows job object](https://vmafx.dev/development/ci/#when-to-use-a-windows-job-object).
