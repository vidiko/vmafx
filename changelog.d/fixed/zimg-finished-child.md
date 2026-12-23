- **CI** now
  [scans for child processes of vcpkg](scripts/ci/setup-zimg-windows.ps1)
  after every successful zimg installation on Windows and stops those it can
  identify. A process whose parent started and ended between two scans can
  still escape. A child that disappeared after a failed handle read no longer
  makes the installation fail.
