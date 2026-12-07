- **Release changelog archives:** rewrite relative Markdown link targets when
  archiving oversized release notes (#3772).
  `rollover-changelog-fragments.sh` now calls
  [archive_links.py](scripts/release/archive_links.py) after computing
  `rendered_sha256` so root-relative and `../` links resolve from
  `docs/changelog-archive/` while inline cuts and receipts stay unchanged, and
  the existing [1.0.0-rc.1](docs/changelog-archive/1.0.0-rc.1.md) and
  [1.0.0-rc.3](docs/changelog-archive/1.0.0-rc.3.md) archives are rewritten to
  match ([release guide](docs/development/release.md)).
  Running `archive_links.py` from the command line refuses a file that already
  carries the archive header so archive-relative targets are not rewritten a
  second time.
