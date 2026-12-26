- End all but one of the clang-tidy and warnings exceptions that were dated
  4 January 2027 by fixing what they covered. The
  [tidy ratchet](scripts/ci/tidy-ratchet.py) now measures the vendored Pelorus
  library files, the node's eBPF program, the MinGW `getopt` shim and the Go
  test's C client, and the pinned Netflix reference build in the
  [FFmpeg integration workflow](.github/workflows/ffmpeg-integration.yml)
  compiles with warnings as errors, except for the gcc
  classes `maybe-uninitialized` and `discarded-qualifiers`, which stay warnings.
  The vendored Pelorus test keeps its exception: the
  [Praetor entry](.standards.yaml) expires on 4 January 2027 and the
  [source entry](.config/lint-exceptions.d/clang-tidy-coverage.toml)
  on 31 March 2027. The fixed file has to
  arrive with a Pelorus release before the first date, because the audit fails
  from then on.
