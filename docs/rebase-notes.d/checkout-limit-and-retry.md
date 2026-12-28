## Checkout limit and retry in short jobs (2026-12-25)

- Jobs of up to ten minutes that fetch the full history have two checkout steps:
  `Check out the full history` with `id: checkout`, and `Check out again after a
  failed or slow checkout` ([ADR-3671](adr/3671-checkout-has-its-own-limit-and-retry.md)).
- **On sync**: when an action pin or a checkout option changes, change both steps.
  `python3 scripts/ci/check_job_timeout_budget.py` rejects a retry that changes
  the action or its `with` inputs. Each timeout must be one to three minutes.
