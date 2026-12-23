- End the clang-tidy and warnings exceptions that were dated 4 January 2027 by
  fixing what they covered. The
  [tidy ratchet](scripts/ci/tidy-ratchet.py) now measures the Pelorus mirror,
  the node's eBPF program, the MinGW `getopt` shim and the Go test's C client,
  and the pinned Netflix reference build in the FFmpeg integration workflow
  compiles with warnings as errors.
