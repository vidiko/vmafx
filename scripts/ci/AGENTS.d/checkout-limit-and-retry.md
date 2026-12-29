---
paths:
  - .github/workflows/*.yml
  - .config/lint-exceptions.d/checkout-limit.toml
  - scripts/ci/check_job_timeout_budget.py
  - scripts/ci/tests/test_check_job_timeout_budget.py
invariant: Full-history checkout in a job of up to 10 minutes has a step limit and one identical retry.
area: gates
---
# Checkout limit and retry

ADR-3671. Cause: job 160128883515 cancelled in checkout, PR left merge queue.

- First checkout: `id`, `continue-on-error: true`, `timeout-minutes: 3`.
- Next step: same action, same `with`, `timeout-minutes: 3`,
  `if: steps.<id>.outcome != 'success'`.
- `filter: blob:none` except `secret-scan`, `silent-revert-check`, `pre-commit`
  (read many blobs), `landed` (`check-dco.py` reads with `--no-lazy-fetch`).
- Job limit >= both step limits + work after checkout.
- Engine-locked `praetor-docs.yml`: dated entry in `checkout-limit.toml`.
  Never edit the workflow file.
