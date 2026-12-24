- Bot pull requests no longer show a failed "Bot auto-merge sign-off" run. The workflow could not
  start since GitHub blocked its trigger, and bot landings carry their sign-off without it. A test
  now refuses the `pull_request_target` trigger in every workflow, and a release pull request that
  changes a workflow runs the full checks, which include that test
  ([ADR-3666](docs/adr/3666-remove-bot-automerge-signoff.md),
  [test](scripts/ci/tests/test_no_pull_request_target.py)).
