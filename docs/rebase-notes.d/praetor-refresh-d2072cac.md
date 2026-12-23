## Praetor d2072cac: dual-licensed BPF source, image fixtures, no figure player (2026-12-22)

- `cmd/vmafx-node/bpf/rclone_bypass.bpf.c` keeps the SPDX
  expression `EUPL-1.2 OR GPL-2.0-only`; the audit fails with any
  other expression.
- Test fixtures that need a made-up image use a host under `.invalid` or a
  digest form. A plain `registry/name:tag` fails the audit.
- `tools/figures/player/` stays deleted; `tools/figures/player.lock.json`
  replaces it. Do not bring the directory back when resolving a conflict.
- No score, C API or build change.
