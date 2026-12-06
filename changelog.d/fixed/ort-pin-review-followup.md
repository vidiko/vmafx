- The CI pin check now validates each ONNX Runtime install on a shared shell
  line, flags ambiguous version assignments, and accepts unrelated NuGet
  downloads in steps that also define an ONNX Runtime package variable. Dynamic
  workflow version and NuGet package variables must now come only from the
  step's own `env:` key, and helper flags are checked against the installer's
  allow-list. Container helper calls with an inline `ORT_VERSION=` prefix are
  also refused, and an escaped space before `#` no longer starts a comment.
  Workflow checks now also require a simple prefix before any `#` comment
  preceding an ONNX Runtime marker and join backslash continuations before
  scanning markers; binding sites behind an unprovable comment boundary now
  count, and a comment on a continued line no longer hides the next line.
  Workflow files are now parsed as YAML, and a step that installs ONNX Runtime
  must use a literal `run: |` block or a one-line `run:` under bash, keep every
  shell line closed, and spell each marker as one shell word. Quoted numeric
  `--version` literals, per-address NuGet package checks, deeper `run: |`
  continuation indentation, and single-pass container address counts now work
  as expected, and the CI gate runs in the hash-locked Python environment.
  The check also refuses ONNX Runtime addresses hidden by percent-encoding,
  dot segments, or mixed NuGet download lines, as well as YAML anchors,
  aliases, merge keys, and flow-style steps in ONNX Runtime workflows.
  Workflow YAML nested deeper than 64 levels is now refused with a finding
  instead of a traceback, NuGet path rules apply only to `nuget.org` hosts,
  quotes or backslashes inside a download address no longer hide it, a YAML
  comment after a one-line `run:` value is no longer read as shell or counted
  as an `ORT_VERSION` binding, and a job's default shell now overrides the
  workflow default for ONNX Runtime steps.
