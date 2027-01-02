- **Merge check before a push.** The new `merge-check` job in `lefthook.yml` runs
  the pinned praetor engine over the pushed range and refuses a merge that
  dropped changes of its first parent. The first push of a new branch has no
  remote tip and is not checked. See
  [Installed checks](docs/development/pre-commit-hooks.md#installed-checks).
