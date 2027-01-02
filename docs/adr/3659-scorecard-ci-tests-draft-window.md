<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3659: Run one unit-test job on draft pull requests and gate the Scorecard CI-Tests window

- **Status**: Accepted
- **Date**: 2026-12-06 (built 2027-01-02)
- **Deciders**: Operator
- **Tags**: `ci`, `scorecard`, `supply-chain`

## Context

OpenSSF Scorecard `v5.7.0` (pinned as `TOOL_COMMIT`
`d7552fb3cdc05e9f6426177d3328887304fce554` in `scripts/ci/scorecard_gate.py`)
scores `CI-Tests` from the last commit (head) of each merged pull request. At
that commit:

- `clients/githubrepo/graphql.go` sets `checksToAnalyze = 30`, and
  `clients/githubrepo/checkruns.go` reads `checkSuites(first: 30)` of the head.
- `probes/testsRunInCI/impl.go` counts a pull request as tested when at least
  one of those suites has `status == COMPLETED`, `conclusion == SUCCESS`, and an
  app slug for which `isTest()` returns true (`github-actions` is one of its
  patterns). Legacy commit status contexts can also satisfy the probe upstream;
  VMAFx posts none that match.

Under [ADR-0331](0331-skip-ci-on-draft-prs.md) and
[ADR-2169](2169-ci-fewer-runs.md), every pull-request workflow gates its jobs on
`tier`, and `tier` skips draft pull requests. A head first pushed while its pull
request is a draft receives roughly 31 check suites in its initial round (4
third-party apps, then 27 workflows), and every one ends failed, skipped,
neutral, or cancelled. Promoting the pull request via `ready_for_review` runs
the test suite in new check suites after index 30, outside the 30-suite window
Scorecard reads.

Measured on merged pull-request heads: pull request #3778 head
`c75023a1a0b3774ba838808aad4d82f79ac6eb87` (opened as a draft) has 0 test
successes in suites `0..29` and dropped the `master` `CI-Tests` score to
`29/30`, whereas pull request #3769 head
`fad47bc2fb49a0f98aad5dcdfd39bea7f069f161` (opened ready) has its first test
success at suite `0`.

## Decision

Keep opening pull requests as drafts and close the 30-suite window gap with
three changes:

1. **Run one unit-test job on draft heads**: In
   `.github/workflows/tests-and-quality-gates.yml`, keep `needs: tier` on
   `rc1-tester-report` (`RC1 Tester Report`, locked `pytest` over
   `tools/rc1-tester/tests/`, roughly 2 minutes, `timeout-minutes: 5`, no
   secrets) and change its `if:` expression so it runs when
   `!cancelled()` holds and either `needs.tier.outputs.light == 'true'` or
   `github.event_name == 'pull_request' && github.event.pull_request.draft == true`.
   On a draft pull request `tier` is skipped, and `!cancelled()` allows this one
   unit-test job to run and record a completed `github-actions` test success,
   usually inside suites `0..29`. About 31 suites compete for 30 places, so the
   `Tests` suite can still land outside now and then; the third change then
   stops the head, and a new head published while ready clears it. On a ready pull request, `needs.tier.outputs.light`
   decides as before. Declare `tests-and-quality-gates.yml` /
   `rc1-tester-report` in `.github/ci-tier.json` under `untiered_jobs`.
2. **Isolate draft concurrency**: Append
   `${{ github.event.pull_request.draft == true && '-draft' || '' }}` to
   `concurrency.group` in `.github/workflows/tests-and-quality-gates.yml` (with
   `cancel-in-progress` unchanged) so a `ready_for_review` event shortly after
   opening a draft pull request does not cancel the in-flight draft run before
   `rc1-tester-report` finishes, while a newer push in the same draft or ready
   state still cancels its predecessor.
3. **Gate the 30-suite window in the Required Checks Aggregator**: Add
   `scripts/ci/scorecard_ci_tests_window.py` (covered by
   `scripts/ci/tests/test_scorecard_ci_tests_window.py`) and run it as the
   step `Scorecard CI-Tests window (ADR-3659)` of
   `.github/workflows/required-aggregator.yml`, after the required checks were
   judged, on ready pull requests
   (`github.event_name == 'pull_request' && github.event.pull_request.draft == false`).
   The script queries `checkSuites(first: 30)` for the pull-request head SHA,
   mirrors `isTest()` at `TOOL_COMMIT` and looks once, without waiting. It exits
   `0` on a completed test success in `0..29`, `1` when none passed or an
   `isTest()` suite there is still open, and `2` with one `::error::` line on
   input-validation or GraphQL failures. Only the definite failure writes
   `judged=true`; after any other red result the restart of
   [ADR-3669](3669-aggregator-one-pass.md) looks at the head again.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Open pull requests ready for review instead of draft | Refused: the funded-lane guard requires `--draft`, and changing it is an operator grant. |
| Push an empty commit after marking ready, or re-run the draft workflows | Each adds one CI round per pull request. |
| Add a second test workflow dedicated to drafts | Adds another workflow file and check suite where one existing job serves. |

## Consequences

- **Positive**: Draft-opened pull requests record a passing `github-actions`
  test suite inside Scorecard's 30-suite window without changing the draft-first
  workflow, and the Required Checks Aggregator enforces a second barrier that
  blocks any ready pull-request head with zero test successes in suites `0..29`.
- **Negative**: Draft heads now run one roughly 2-minute job (`RC1 Tester
  Report`). A pull request opened as a draft before this change fails the
  aggregator window step until a new head commit is published while the pull
  request is ready for review. Because `scorecard_ci_tests_window.py` inspects
  check suites only, it may fail a head that a matching legacy status context
  would have saved upstream (never the reverse).
- **Neutral / follow-ups**: Merge groups and `master` pushes are not
  pull-request heads and skip the aggregator window step. When `TOOL_COMMIT` in
  `scripts/ci/scorecard_gate.py` is updated, keep `WINDOW` and `TEST_PATTERNS`
  in `scripts/ci/scorecard_ci_tests_window.py` aligned with upstream
  `graphql.go` and `probes/testsRunInCI/impl.go`.

## References

- [ADR-0331](0331-skip-ci-on-draft-prs.md): skip CI on draft pull requests
  (amended by this ADR).
- [ADR-2169](2169-ci-fewer-runs.md): CI tier definition and `untiered_jobs` in
  `.github/ci-tier.json`.
- `scripts/ci/scorecard_gate.py` (`TOOL_COMMIT`
  `d7552fb3cdc05e9f6426177d3328887304fce554`, Scorecard `v5.7.0`): upstream
  `clients/githubrepo/graphql.go`, `clients/githubrepo/checkruns.go`, and
  `probes/testsRunInCI/impl.go`.
- Decision `vmafx-scorecard-draft-window` (2026-12-06, draft pull request
  Scorecard CI-Tests window, `(paraphrased)`): keep opening pull requests as
  drafts, run one real unit-test job on draft heads, and fail ready heads with
  zero test successes in suites `0..29` in the Required Checks Aggregator.
