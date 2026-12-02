- **CI:** `ADR Collision Guard` no longer fails a pull request on an ADR file
  that another open pull request carries unchanged (same path, mode and
  content), or on an open pull request whose branch was merged into it. Two ADR
  files in one pull request with the same number still fail. Against an open
  pull request that is neither stacked on the checked one nor merged into it,
  another ADR with the same number, or the same file name with other content or
  another mode, still fails. Only top-level `docs/adr/NNNN-*.md` files count
  as ADR files in both phases
  ([adr-workflow](docs/development/adr-workflow.md#what-the-ci-gate-counts-as-a-collision),
  [ADR-3648](docs/adr/3648-adr-guard-merged-and-carried.md)).
