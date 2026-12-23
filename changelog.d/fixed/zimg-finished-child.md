- **CI** now [rechecks unresolved process IDs](scripts/ci/setup-zimg-windows.ps1)
  when vcpkg exits successfully. A child that disappeared after a failed
  handle read no longer makes a successful zimg installation fail.
