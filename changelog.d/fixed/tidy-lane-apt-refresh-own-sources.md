- **Tidy lanes:** A third-party mirror failure could stop container setup. The
  lane now refreshes only the APT lists its packages need, names the repository
  and list file if a list is missing or empty or a refresh fails, and writes the
  LLVM list for the clang lane even when clang-tidy is preinstalled.
  A container that needs LLVM packages downloads the key and refreshes the
  LLVM and distribution lists at most once. APT uses 30 s connect and read
  timeouts with three retries. The Rust toolchain install receives TERM at
  900 s and KILL 5 s later if it is still running.
