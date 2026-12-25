# State fragments

A pull request that opens, closes or rules out a bug adds **one new file** in
this directory, `docs/state.d/<slug>.md`, instead of editing
[`docs/state.md`](../state.md). Two pull requests that each add a file cannot
conflict with each other ([ADR-3668](../adr/3668-state-ledger-fragments.md)).

## Format

A header block, an optional `_Updated:` line and exactly one table row:

```markdown
---
section: closed
replaces: T-EXAMPLE-LEAK-2026-12-24
---

_Updated: 2026-12-24 (the example leak is fixed)._

| **T-EXAMPLE-LEAK-2026-12-24** — the example leaked a handle | Fixed; `test_example.py` | [ADR-3668](adr/3668-state-ledger-fragments.md) | `fix/example-leak` | 2026-12-24 | closed |
```

| Key | Value |
| --- | --- |
| `section` | `open`, `closed`, `not-affected`, `deferred-dataset` or `deferred-trigger` |
| `replaces` | The id of a row already in `docs/state.md`. The render removes that row and puts yours in `section`. Required when your row's own id already has a row. |

- The row opens with a bug id (`T-...`, `T<n>-<n>` or `Netflix#<n>`) and has as
  many cells as the header of its section in `docs/state.md`. Write a literal
  pipe as `\|`.
- Relative links are written as seen from `docs/`, because the row ends up in
  `docs/state.md`.
- Name the file after the change, for example `example-leak-closed.md`, with
  ASCII letters, digits, `.`, `_` and `-`. Do not reuse the name of an earlier
  fragment: the order of application follows the first commit that added a name.
  Files that start with `_` are not fragments.
- A fragment that leaves the ledger as it is fails the check. Delete it.
- One change that touches two rows adds two files.
- To change a fragment that has not rendered yet, edit that file.
- The first-release disposition table has no `section` value; edit
  `docs/state.md` for it.

## Check

```bash
python3 scripts/docs/state_fragments.py --lint
```

This applies every pending fragment to a copy of the ledger and runs
`scripts/ci/check-state-md-rows.sh` on the result. Pre-commit and the pull
request checks run the same command.

## Render

`make docs-render`, run by the render job after pull requests land, applies the
fragments oldest first and deletes them. A pull request never renders. Until
then the row is readable here and not yet on the ledger page.
