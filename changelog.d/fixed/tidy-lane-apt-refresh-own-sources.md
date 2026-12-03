- **Tidy lanes:** A third-party mirror failure could stop container setup. The
  lane now refreshes only the APT lists its packages need, names the repository
  and list file if a list is missing or empty or a refresh fails, and writes the
  LLVM list for the clang lane even when clang-tidy is preinstalled.
