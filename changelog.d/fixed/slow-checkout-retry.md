- **CI** no longer fails a short lint or policy job because one checkout of the
  repository was slow. The checkout has a limit of three minutes and one retry,
  and [a check](scripts/ci/check_job_timeout_budget.py) keeps new jobs in this
  form.
