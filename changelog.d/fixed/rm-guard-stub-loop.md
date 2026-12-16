- The [LLVM installer tests](scripts/ci/test_fail_closed_ci.py) now bypass
  local `rm` wrappers that caused timeouts and refuse to remove files outside
  each test's temporary directory.
