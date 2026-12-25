- **Renovate no longer mixes coupled updates into the catch-all pull request.**
  Python floors in `pyproject.toml` now move in the same pull request as their
  lock, and patch updates of these floors merge by themselves once their checks
  pass. A new CUDA release gets its own reviewed pull request, the OpenTelemetry
  collector moves in all its files at once, and the empty image tags in the Helm
  chart values are left alone. See
  [`docs/development/dependency-bot.md`](docs/development/dependency-bot.md).
