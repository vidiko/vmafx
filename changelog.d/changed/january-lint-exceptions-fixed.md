- End all but one of the clang-tidy and warnings exceptions that were dated
  4 January 2027 by fixing what they covered. The
  [tidy ratchet](scripts/ci/tidy-ratchet.py) now measures the vendored Pelorus
  library files, the node's eBPF program, the MinGW `getopt` shim and the Go
  test's C client, and the pinned Netflix reference build in the FFmpeg
  integration workflow compiles with warnings as errors. The vendored Pelorus
  test keeps its exception until the fixed file arrives with a Pelorus release.
