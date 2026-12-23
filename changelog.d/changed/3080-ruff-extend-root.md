- **The four Python packages that do not extend the root ruff configuration say
  why.** `dev-llm`, `tools/rc1-tester`, `tools/vmaf-roi-score` and
  `tools/vmaf-tune` keep ruff's default rule set, and a comment next to each
  configuration gives the reason and the number of findings the root rules
  raise, for example in
  [`tools/vmaf-tune/pyproject.toml`](tools/vmaf-tune/pyproject.toml).
