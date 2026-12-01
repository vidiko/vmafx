- **CI:** The `docs-render-pr` pull request opener now requires a non-empty
  string pull request node ID in merge-queue GraphQL responses, stopping the
  run before any dequeue call when an answer is malformed
  ([open-render-pr.sh](scripts/ci/open-render-pr.sh);
  `test_case_h3_non_string_or_empty_queue_id_stops_render` in
  [test_open_render_pr.py](scripts/ci/tests/test_open_render_pr.py)).
