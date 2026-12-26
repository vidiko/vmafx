- **The release tag now exists as soon as the release PR merges.**
  Publishing the draft release still starts the package builds, but no longer
  creates the tag. A release that turns out wrong before publication is replaced
  by the next patch version
  ([ADR-3664](docs/adr/3664-release-tag-at-merge.md)).
