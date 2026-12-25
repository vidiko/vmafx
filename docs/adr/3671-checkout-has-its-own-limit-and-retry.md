<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3671: A full-history checkout in a short job has its own limit and one retry

- **Status**: Accepted
- **Date**: 2026-12-25
- **Deciders**: Lusoris (order vmafx-lint-checkout-time-limit-20261225)
- **Tags**: ci, github-actions, timeouts

## Context

On 2026-12-25 a pull request left the merge queue although no check had found a
fault. Its `Python Lint` job (job 160128883515, run 51788232826) was cancelled
after five minutes, still inside `actions/checkout`. The job had
`timeout-minutes: 5` and fetched the full history with `fetch-depth: 0`. The
aggregator then reported the cancelled job as a failure.

On the same day the plan job of `Tidy Metal` (job 160217760116, run 51823255933)
was cancelled after ten minutes, also inside its checkout.

Thirty-one jobs had this shape: a full-history checkout with no limit of its own
in a job that may run at most ten minutes. Eighteen of them had five minutes,
thirteen had ten.

Measured on 2026-12-25 over 336 finished jobs that check out the repository, one
to six runs of each job changed here:

| Part | Longest run |
| --- | --- |
| Checkout, without the outlier | 37 s |
| Checkout, one outlier (job 160166378144) | 1336 s |
| Work after the checkout, `ADR Collision Guard` | 78 s |
| Work after the checkout, `Pre-Commit` | 574 s |
| Work after the checkout, `DCO Sign-off` | 59 s |
| Work after the checkout, `Gitleaks` | 45 s |
| Work after the checkout, `CodeQL (Actions)` | 39 s |
| Work after the checkout, every other measured job | 22 s |

Five jobs had no run in the sample: the landed-commit check, three jobs that
validate a source, and the release dry-run plan.

The slow checkout is rare and does not depend on the change under test.

## Decision

- Such a job checks out in at most three minutes. If this step fails or runs
  into its limit, one more checkout follows, again with three minutes. The first
  step uses `continue-on-error`, so only the second one can fail the job.
- The job limit covers both checkouts and the measured work: seven minutes, or
  eight for `Python Lint` and `ADR Collision Guard`. The jobs with ten minutes
  keep them, and `Pre-Commit` gets twenty.
- The checkout fetches all commits and trees but no old file contents
  (`filter: blob:none`). Git loads a missing file when a check reads it. The
  secret scan, the silent-revert guard and `Pre-Commit` keep the full fetch,
  because they read many files or old versions of them. The landed-commit check
  keeps it too: `check-dco.py --landed` reads an old lock manifest and forbids
  Git to fetch it later, so a missing file would refuse a correct commit.
- `scripts/ci/check_job_timeout_budget.py` refuses a full-history checkout in a
  job of up to ten minutes without this limit and retry.
- `praetor-docs.yml` is the one job of the thirty-one that keeps its checkout.
  The Praetor engine locks the file byte for byte. It is a dated exception in
  `.config/lint-exceptions.d/checkout-limit.toml`, and its job is not required.
- `scripts/ci/check_python_dependency_locks.py`, which refuses a job that reads a
  repository file before its checkout, accepts the two steps together as one
  checkout. It still refuses each of them alone.

## Alternatives considered

| Option | Pros | Cons | Verdict |
| --- | --- | --- | --- |
| Step limit, one retry, no old file contents (chosen) | A stuck connection is dropped and replaced; less data to fetch | Two more steps per job; a check may fetch a file later | Chosen |
| Raise the job limits only | One line per job | A stuck checkout still ends the job, only later | Rejected |
| Fetch a fixed number of commits | Smallest fetch | The merge base can be older than the limit, and the check then fails or reads the wrong range | Rejected |
| A shared composite action for the checkout | One copy of the two steps | A local action needs a checkout before it can run | Rejected |

## Consequences

- One slow or failed checkout no longer removes a pull request from the merge
  queue. Two in a row still do.
- A real finding still fails its job: no check and no condition of a check
  changed.
- A check that reads an old version of a file downloads it at that moment. The
  repository is public, so this works without credentials.
- Jobs with a longer limit keep their checkout as it is. The outlier above would
  have ended those with fifteen or twenty minutes too.

## References

- [ADR-3367](3367-job-timeout-covers-step-caps.md) for the rule that a job limit covers its step limits.
- Source: order `vmafx-lint-checkout-time-limit-20261225` (paraphrased): a slow full-history checkout must not remove a pull request from the merge queue; give the checkout its own limit and one retry, fetch only what the job reads, and drop no check.
