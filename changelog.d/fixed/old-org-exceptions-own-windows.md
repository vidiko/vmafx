- Give each dated old organisation reference exception its own category, expiry
  and trigger. The shared window ended on 2026-12-22, after which the reference
  check would have failed on every pull request
  ([ADR-3642](docs/adr/3642-old-org-exception-renewal.md), updated in 5dbeada2f8,
  checker
  [`check-old-org-refs.py`](scripts/ci/check-old-org-refs.py), tests
  [`test_check_old_org_refs.py`](scripts/ci/tests/test_check_old_org_refs.py)).
