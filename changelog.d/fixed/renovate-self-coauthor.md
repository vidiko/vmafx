- The landed-commit check accepts the one `Co-authored-by:` line that names `renovate[bot]` on
  its own commit. GitHub's merge queue adds that line, so each Renovate landing turned the check
  red on master. A second line, another bot, a coding tool or another author stays refused
  ([ADR-3665](docs/adr/3665-landed-renovate-self-coauthor.md),
  [tests](scripts/ci/tests/test_check_dco_landed.py)).
