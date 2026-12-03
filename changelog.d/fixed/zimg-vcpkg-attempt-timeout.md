- **CI:** A hung or failed `vcpkg install` gets one retry on Windows after
  verified cleanup. The script waits up to 15 minutes (900 seconds) per
  attempt and shares 60 seconds across rescans, additional kills, and waits
  after issuing the initial kills. Allow about 16 minutes before
  retrying a hung attempt or 32 minutes for two hangs, plus time to read the
  process table and issue the kills. Two attempts can fail within seconds when
  both exit and cleanup finishes promptly. The script reports the last
  attempt's reason and any available exit code. Scan errors and unverified
  exits prevent a retry. The process walk holds Windows handles and reads
  Linux parent IDs and start ticks together. A descendant that starts and
  loses an unobserved parent between scans can escape.
  [Details](https://vmafx.dev/development/ci/#when-to-use-a-windows-job-object).
