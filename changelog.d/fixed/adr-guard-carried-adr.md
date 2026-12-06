- **CI:** `ADR Collision Guard` no longer fails a pull request on an ADR file
  that another open pull request carries unchanged (same path, mode and
  content), or on the ADR files of an open pull request whose branch was merged
  into it, as long as it still holds them as files. A directory put in place of
  such a file counts as a removal. An ADR file of a merged-in pull request
  that the checked one removed still fails when the checked one adds
  another ADR file with that number, because a squash landing of the merged-in
  pull request would keep it next to the replacement. Two ADR files in one pull
  request with the same number now fail. Against an open pull request that is
  neither stacked on the checked one nor merged into it, another ADR with the
  same number, or the same file name with other content or another mode, still
  fails; a pull request from a fork never counts as stacked through its branch
  name. Only top-level `docs/adr/NNNN-*.md` files count as ADR files in both
  phases, also when the name holds a space
  ([adr-workflow](docs/development/adr-workflow.md#what-the-ci-gate-counts-as-a-collision),
  [ADR-3648](docs/adr/3648-adr-guard-merged-and-carried.md)).
