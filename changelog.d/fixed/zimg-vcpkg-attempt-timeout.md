- **CI:** A hung or failed `vcpkg install` gets one retry on Windows after
  verified cleanup. An unreadable exit status also triggers cleanup as a
  failed attempt. The script waits up to 15 minutes (900 seconds) per
  attempt and shares one 60-second cleanup budget across process scans and
  waits. Windows rescans after held processes exit and bounds its CIM query
  to the whole seconds left, with a minimum of one and a maximum of five.
  Allow about 16 minutes before retrying a hung attempt or 32 minutes for two
  hangs, plus time for polling and issuing kills. Two attempts can fail
  within seconds when both exit and cleanup finishes promptly. The script
  reports the last attempt's reason and any available exit code. Kill errors,
  late or failed scans, unverified exits, and a failed first identity read of
  the launched root (even after it exits) prevent a retry. In the Linux
  stand-in, a missing stat record is treated as an exit when the launch object
  confirms the root has exited. If the first start-time read fails, cleanup
  still uses the original launch object to stop the root.
  A descendant can escape if it starts and loses an unobserved parent
  between scans. In Linux stand-in tests, a child born after .NET lists its
  parent's children can also escape if it is reparented before the rescan.
  [Details](https://vmafx.dev/development/ci/#when-to-use-a-windows-job-object).
  Code: [`setup-zimg-windows.ps1`](scripts/ci/setup-zimg-windows.ps1); tests:
  [`test_setup_zimg_windows.py`](scripts/ci/tests/test_setup_zimg_windows.py).
