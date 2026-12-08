- **One Git diagnostic formatter for the ADR gates.** `check-adr-status-drift.py`
  and `check-source-adr-citations.py` now import `git_diagnostic` from
  `scripts/lib/git_diagnostic.py` instead of each keeping its own copy, so the
  2,000-character excerpt limit, invalid-UTF-8 handling and whitespace folding
  have one implementation and one boundary test. A contract test fails when
  either gate defines the formatter or its limit again.
