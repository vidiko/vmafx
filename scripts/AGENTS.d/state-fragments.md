---
paths:
  - scripts/ci/tests/test_markdownlint_fragment_scope.py
  - scripts/docs/state_fragments.py
  - scripts/docs/tests/test_state_fragments.py
  - docs/state.d/**
  - scripts/ci/tests/test_deliverables_render_only.py
invariant: State fragments are consumed at render; section headings, row id regex and cell counts follow the row gate.
---
<!-- markdownlint-disable MD013 MD038 -->
# State ledger fragments (`scripts/docs/state_fragments.py`, ADR-3668)

## Rebase-sensitive invariants

- `SECTIONS` = exact `## ` headings of `docs/state.md`. Rename heading -> change both; `RealLedger` test fails otherwise.
- `BUG_ID` mirrors id regex of `scripts/ci/check-state-md-rows.sh`; change together.
- `old-row` digest = sha256 of stripped row, 12 hex. Never make it optional: without it a stale `replaces:` overwrites a newer row, no git conflict, no signal.
- Render consumes fragments. Never keep them: rolled-off or hand-removed rows would return.
- `docs/state.md` = hand-edited too -> not in `RENDERED_PATHS`. Render commit = deletes fragment AND changes ledger AND touches rendered outputs only (`check_render_on_master.py::is_state_render`). Deliverables gate proves content (`--verify-render`).
- `--lint` must pass in a `fetch-depth: 1` checkout (`Docs` job): never make it need history. `--write`, `--verify-render` need full history, fail without.
- Listing couples: `make docs-render` / `docs-render-check` / `docs-fragments-check`, `open-render-pr.sh` `rendered=`, `state-md-touch-check.sh`, `rule-enforcement.yml` row-hygiene step, `check-generated-docs` hook `files:`.
- `docs/state.d/_README.md` stays: keeps the directory, so `git add -- docs/state.d` works with nothing pending.
