<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3662: License the kernel-loaded BPF source as EUPL-1.2 OR GPL-2.0-only

- **Status**: Accepted
- **Date**: 2026-12-22
- **Deciders**: lusoris
- **Tags**: license, build, governance

## Context

`cmd/vmafx-node/bpf/rclone_bypass.bpf.c` is compiled to an eBPF object that the
Linux kernel loads. It calls `bpf_probe_read_user_str` and
`bpf_probe_read_kernel`, which the kernel offers only to programs whose licence
string it counts as GPL-compatible, so the object declares `"GPL"`.

[ADR-1559](1559-ebpf-kernel-licence-string.md) (2026-10-04) kept the source
EUPL-1.2 and rested the string on EUPL-1.2's compatibility clause. It names the
weak point itself: the clause covers a work combined with a work under a
compatible licence, and the reading that a loaded program and the kernel form
such a work is an interpretation.

On 2026-10-11 the maintainer settled the question for every repository of the
fleet: a source file the kernel loads carries `EUPL-1.2 OR GPL-2.0-only`
(paraphrased). Praetor enforces it from the pin of
[ADR-3663](3663-praetor-pin-d2072cac.md) on: `praetorctl audit` fails when a
`.bpf.c` file carries another expression, and when any other file of the
project carries GPL-2.0-only.

## Decision

- `rclone_bypass.bpf.c` carries the SPDX expression
  `EUPL-1.2 OR GPL-2.0-only`. The `"GPL"` string is
  then a licence the project grants for this file, with no reading of the
  compatibility clause needed.
- `LICENSES/GPL-2.0-only.txt` holds the SPDX text of the licence.
- The exception covers code the kernel loads and nothing else. The Go side,
  the build script and the rest of the node stay EUPL-1.2
  ([ADR-1250](1250-eupl-fork-relicense.md)).
- This replaces the decision of ADR-1559 on the source licence. Its other
  results stand: the string is `"GPL"`, never `"Dual BSD/GPL"` or
  `"EUPL-1.2"`, and `TestEmbeddedObjectLicence` holds it.

## Alternatives considered

| Option | Why not |
|---|---|
| Keep EUPL-1.2 alone (ADR-1559) | The string rests on an interpretation of the compatibility clause, and the audit fails. |
| `GPL-2.0-only` alone | Takes the file out of the project's own licence; nobody could reuse it with the rest of the node under EUPL-1.2. |
| `GPL-2.0-or-later` as the second arm | Grants versions the kernel does not need; the maintainer chose the kernel's own licence. |

## Consequences

- **Positive**: the header, the licence string and the kernel's rule agree.
- **Positive**: whoever uses the file picks either licence; EUPL-1.2 users
  lose nothing.
- **Negative**: one file of the project's own code has a second licence, which
  a reader of `LICENSES/` has to look up here.
- **Neutral**: only comments change in the source, and the line count stays,
  so the recorded object digest (`BPF_OBJECT_SHA256`) stays valid.

## References

- `req` (2026-10-11): the maintainer chose the dual licence for kernel-loaded
  BPF sources in every repository (paraphrased).
- [ADR-1559](1559-ebpf-kernel-licence-string.md),
  [ADR-1250](1250-eupl-fork-relicense.md).
- [eBPF FUSE bypass guide](../development/ebpf-fuse-bypass.md).
