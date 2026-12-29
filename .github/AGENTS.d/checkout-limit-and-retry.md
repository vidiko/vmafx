---
paths:
  - .github/workflows/*.yml
  - scripts/ci/check_job_timeout_budget.py
invariant: Full-history checkout in jobs up to 10 minutes needs a step timeout and one identical retry.
---
# Checkout limit and retry

Before changing checkout or job timeouts, follow the
[checkout policy](../../scripts/ci/AGENTS.d/checkout-limit-and-retry.md)
for retry conditions, partial clones and exceptions. Check the result with
`python3 scripts/ci/check_job_timeout_budget.py`.
