- **CI** now [scans for leftover processes](scripts/ci/setup-zimg-windows.ps1)
  after every successful zimg installation on Windows and stops them. A child
  that vcpkg left behind, and that disappeared after a failed handle read, no
  longer makes the installation fail.
