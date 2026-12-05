- **CI:** the agent instruction files (`AGENTS.md` and the seven files
  `praetorctl compile-context` renders from it) no longer name the former
  organisation's repository, so the old-organisation check drops them from
  its dated inline-marker exception: an old-organisation reference in any
  of them is a finding even with the marker on its line, before the
  exception window ends on 2026-12-11 (checker
  [`check-old-org-refs.py`](scripts/ci/check-old-org-refs.py), tests
  [`test_check_old_org_refs.py`](scripts/ci/tests/test_check_old_org_refs.py)).
