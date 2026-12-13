- Tests: under load, the PR-body input test reported a slow ffmpeg surface
  check as hung. Each gate now has 120 seconds to finish before the test
  reports a hang (`hang_bound_s` in
  [`test-pr-body-input-selection.sh`](https://github.com/vidiko/vmafx/blob/master/scripts/ci/tests/test-pr-body-input-selection.sh)).
