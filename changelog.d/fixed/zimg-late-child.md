- **CI** no longer fails a finished zimg installation on Windows because a
  child process of vcpkg was still exiting. The
  [setup script](scripts/ci/setup-zimg-windows.ps1) now waits for such a child
  within its existing stop limit; one that stays still fails the step.
