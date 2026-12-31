- **CI** no longer fails a finished zimg installation on Windows because a
  child process of vcpkg was still exiting. The
  [setup script](scripts/ci/setup-zimg-windows.ps1) now waits for such a child
  and for processes it leaves behind, within its existing stop limit; one
  that stays still fails the step.
  It also skips a process that is older than its supposed parent, because
  Windows can give a vcpkg child the ID of a system process's dead parent.
