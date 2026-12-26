- **The four Python packages that do not extend the root ruff configuration say
  why.** `dev-llm`, `tools/rc1-tester`, `tools/vmaf-roi-score` and
  `tools/vmaf-tune` start from ruff's default rule set, and a comment in each
  file gives the reason and the number of findings the root configuration
  reports, for example in
  [`tools/vmaf-tune/pyproject.toml`](tools/vmaf-tune/pyproject.toml).
