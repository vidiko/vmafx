- Renew the dated old organisation reference exceptions through 2026-12-22.
  They expired on 2026-12-11, so the reference check failed on every pull
  request while none of their triggers had moved: the vidiko images are not
  published, the next ffmpeg-patches series is not yet signed under the vidiko
  identity, and Praetor still renders the old names
  ([ADR-3642](docs/adr/3642-old-org-exception-renewal.md); checker
  [`check-old-org-refs.py`](scripts/ci/check-old-org-refs.py), tests
  [`test_check_old_org_refs.py`](scripts/ci/tests/test_check_old_org_refs.py)).
