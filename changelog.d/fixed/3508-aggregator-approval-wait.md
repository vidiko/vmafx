- **The required-checks aggregator now names edited-event Rules runs that await fork approval.**
  For an unstamped `rule-enforcement.yml` run on the head SHA created at or after the edit, the aggregator
  reports the run ID and suggests approval or a rerun if the run shows `action_required` or `waiting`.
  The check still fails. Older runs do not count as evidence that the workflow started for this edit.
  See the [edited-event regression tests](scripts/ci/tests/test_aggregator_edited_window.py).
