## vmaf-tune binary version: report first, banner and `--version` probe after (2026-12-03)

- No upstream file is touched: the change lives in `pkg/tune/executor`,
  `tools/vmaf-tune` and `docs/usage`, which are fork-local tooling. Nothing in
  `core/` changes, so no upstream hunk has to be reconciled on the next sync.
- The one invariant worth keeping on a sync is the read order. `vmaf_version()`
  is written into the JSON report by `core/src/output.cpp`; if upstream (or a
  future fork change) renames that key or stops writing it, the banner read and
  the `--version` probe still answer, and
  `pkg/tune/executor/version_test.go` /
  `tools/vmaf-tune/tests/test_score_version.py` fail on the report case.
- `print_cli_banner()` staying TTY-only is assumed, not required: the pipeline
  works with or without a banner.
