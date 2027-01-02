- **CI:** The Doc-Substance Gate, ADR-Backfill Advisory and ADR Collision Guard
  steps diff a pull request from its merge base with master, so a file master changed after the
  fork no longer counts as the pull request's change, and a missing merge base
  fails the step. A pull request from this repository that changes a vmafx
  wheel input runs the wheels group of Release Dry Run on the light tier; the
  image, GPU and MCP groups stay on the full tier, and the gate fails when the
  selector matched a wheel input but the plan turned the wheels group off. The
  Required Checks Aggregator waits for the impact planners of Release Dry Run and
  Windows MSVC+SYCL before it decides that no result is coming.
  Code:
  [`rule-enforcement.yml`](.github/workflows/rule-enforcement.yml),
  [`release-dry-run.yml`](.github/workflows/release-dry-run.yml); tests:
  [`test_pr_gates_merge_base.py`](scripts/ci/tests/test_pr_gates_merge_base.py),
  [`test_required_release_legs.py`](scripts/ci/tests/test_required_release_legs.py).
