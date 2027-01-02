- **Renovate no longer proposes two updates that cannot pass on their own.** The
  Python image of the release containers stays on the 3.14 series that
  `PYTHON_VERSION` names, and the Praetor engine pin moves only in its adoption
  pull request. Both had blocked every other update in the catch-all pull request. See
  [`docs/development/dependency-bot.md`](docs/development/dependency-bot.md).
