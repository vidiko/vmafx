- **The Python lock refresh keeps the release-bot token out of the job that runs
  the freshly compiled uv (#3702).**
  [python-lock-refresh.yml](../../.github/workflows/python-lock-refresh.yml) regenerates
  the manifest locks in a secret-free `regenerate` job and stages them as an artifact;
  a `publish-locks` job runs
  [lock_refresh_publish.py](../../scripts/ci/lock_refresh_publish.py) `restore` and then,
  alone, mints the installation token and pushes. Both the scripts and the
  `requirements/locks/manifest.json` allow-list come from a default-branch snapshot
  fetched into `$RUNNER_TEMP/python-lock-trusted`, so branch code cannot reach the token
  and a branch-edited manifest cannot widen the allow-list; the carrier also refuses a
  linked artifact `repo/` and oversized staged files or lists, which
  [StageRestoreTest](../../scripts/ci/tests/test_lock_refresh_publish.py) covers.
  [intel-neo-lock-refresh.yml](../../.github/workflows/intel-neo-lock-refresh.yml) shares
  the `lock-refresh-${{ github.ref }}` concurrency group, so the two refreshes that push
  to the same Renovate branch serialise instead of leaving one set of locks stale.
