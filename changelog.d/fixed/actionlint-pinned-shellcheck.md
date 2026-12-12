- Pin ShellCheck for workflow and composite action linting so local runs and CI
  report the same findings; `scripts/ci/run_actionlint.py` refuses caller
  `-shellcheck` and `--shellcheck` flags (use `SHELLCHECK_BIN` instead).
