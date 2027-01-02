- **`vmaf-tune` and `vmafx-tune auto --execute` recorded `"vmaf_binary_version": "unknown"` on real scoring rows.**
  The Go executor (`pkg/tune/executor/executor.go`) and the Python scorer
  (`tools/vmaf-tune/src/vmaftune/score.py`) both took the version from a stderr
  banner that `print_cli_banner()` prints only when stderr is a terminal — the
  tune drivers always capture through a pipe — and the VMAFx spelling of that
  banner (`VMAFX version`) did not match the pattern either. Both drivers now
  read the JSON report's top-level `version`, fall back to the banner, then to a
  memoised `vmaf --version` probe for rows whose scoring failed before a report
  existed, so a crash row names the binary that produced it. Rows of the Go
  `vmafx-tune corpus` and `vmafx-tune recommend` subcommands are not covered and
  still record `unknown` on a piped run
  ([#3733](https://github.com/vidiko/vmafx/issues/3733))
  ([`test_score_version.py`](tools/vmaf-tune/tests/test_score_version.py)).
