---
paths:
  - scripts/ci/tests/test_master_concurrency_contract.py
  - scripts/ci/test_e2e_runtime_contract.py
  - scripts/ci/tests/test_check_dco_landed.py
  - scripts/ci/test_adr_collision_guard_workflow_contract.py
  - .github/workflows/rule-enforcement.yml
  - scripts/ci/check-research-digest-ids.py
invariant: Rules workflow passes PR exact base.sha to check-research-digest-ids; full-history checkout; no bootstrap-from-ref.
---
# Research-digest baseline authority (ADR-1335)

blocking Rules workflow passes pull request's exact `base.sha` to
`check-research-digest-ids.py`. Preserve that binding and full-history
checkout: checker resolves merge base and rejects branch baseline
that grows collision or H1 debt beyond trusted authority. CI and hooks must
never invoke `--bootstrap-from-ref`; that full-commit, pre-ratchet path is
bounded one-time operator action only.
