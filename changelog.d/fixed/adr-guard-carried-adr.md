- **CI:** `ADR Collision Guard` no longer fails a pull request on an ADR file
  that another open pull request carries unchanged (same path, same content),
  or on an open pull request whose branch was merged into it. Another ADR with
  the same number, or the same file name with other content, still fails
  ([adr-workflow](docs/development/adr-workflow.md#what-the-ci-gate-counts-as-a-collision)).
