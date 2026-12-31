- **The withdrawn 1.0.0 candidates and tester releases are deleted ([ADR-3398](docs/adr/3398-delete-withdrawn-rc-releases.md)).**
  This covers the releases and tags `v1.0.0-rc.1`, `rc.2` and `rc.3`, six
  `tester-*` prereleases, and the container images tagged `v1.0.0-rc.*` under
  `ghcr.io/vidiko` and `ghcr.io/vmafx`. Use `v0.1.0` or later instead. The
  `go.mod` retractions stay, and candidates for 1.0.0 will start at
  `v1.0.0-rc.4`. This replaces decision 3 of
  [ADR-3292](docs/adr/3292-release-line-restart-0x.md).
