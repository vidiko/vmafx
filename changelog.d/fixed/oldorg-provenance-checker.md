- **CI:** the issue-reference provenance checker and its tests no longer
  spell the former organisation's repository path: the two contracts for
  the `docs/state.md` cross-reference entry anchor on the entry's title
  without the repository name, and the tests build the former-organisation
  forms from a split constant. The old-organisation check drops the
  checker, its tests and `docs/state.md` from its dated inline-marker
  exception before that window ends on 2026-12-11.
