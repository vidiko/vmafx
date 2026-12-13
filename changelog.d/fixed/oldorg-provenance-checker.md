- **CI:** the issue-reference provenance checker
  ([`check-issue-reference-provenance.py`](scripts/ci/check-issue-reference-provenance.py))
  and its tests
  ([`test_issue_reference_provenance.py`](scripts/ci/tests/test_issue_reference_provenance.py))
  no longer spell the former organisation's repository path: the two
  contracts for the `docs/state.md` cross-reference entry anchor on the
  entry's title without the repository name, and the tests build the
  former-organisation forms from a split constant. The old-organisation
  check drops the checker, its tests and `docs/state.md` from its dated
  inline-marker exception (`MARKER_RULE` in
  [`check-old-org-refs.py`](scripts/ci/check-old-org-refs.py)) before
  that window ends on 2026-12-11.
