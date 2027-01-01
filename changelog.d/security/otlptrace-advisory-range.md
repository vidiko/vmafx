- **Dependencies:** OpenTelemetry advisory GHSA-fjhj-hvgg-j937 (OTLP retry budget) is recorded
  as not affecting VMAFx. The exporters were already at the fixed release; scanners still named
  the `otlptrace` base module, because the published record has no upper bound for it. See
  [`dependency-advisories.md`](docs/development/dependency-advisories.md).
