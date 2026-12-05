- Renew the dated old organisation reference exceptions through 2026-12-21, so
  the reference check keeps passing after 2026-12-11 while the image tags, the
  permanent-record markers and the references owned by other repositories move
  ([ADR-3650](docs/adr/3650-old-org-exception-renewal-1221.md); checker
  [`check-old-org-refs.py`](scripts/ci/check-old-org-refs.py), tests
  [`test_check_old_org_refs.py`](scripts/ci/tests/test_check_old_org_refs.py)).
