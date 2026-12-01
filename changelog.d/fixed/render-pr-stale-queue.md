- **CI:** When master has moved and the fresh render differs from the queued
  one, the `docs-render-pr` workflow now dequeues the queued render pull
  request, confirms removal and pushes the fresh render. A failed queue query
  stops the push. When master's render is already current, it closes the stale
  render pull request instead of pushing an empty commit, dequeuing first on
  not-due closes too ([open-render-pr.sh](scripts/ci/open-render-pr.sh);
  `test_case_j_dequeues_before_pushing_new_tag`,
  `test_case_h_merge_queue_query_error_stops_render`,
  `test_case_j2_fresh_render_already_in_master` and
  `test_case_o2_own_pr_not_due_queued_dequeues_before_close` in
  [test_open_render_pr.py](scripts/ci/tests/test_open_render_pr.py)).
