<!-- markdownlint-disable MD013 MD060 -->
# Research-3640: How `vmafx-tune auto` reaches torcul and what one call costs

- **Status**: Completed
- **Workstream**: [ADR-3640](../adr/3640-torcul-encode-boundary.md), [ADR-3382](../adr/3382-encode-service-leaves-vmafx.md)
- **Last updated**: 2026-12-01

## Question

How should the Go command `vmafx-tune auto` call torcul, the Rust encode service that ADR-3382 moved out of VMAFx, and what does one call across a process boundary cost against one encode-and-score trial?

## Sources

- The measurement table and the commands in the [context of ADR-3640](../adr/3640-torcul-encode-boundary.md#context), measured on 2026-11-29 on a 32-thread Linux host with ffmpeg n9.1 and the VMAFx CPU build of the `vmaf` CLI. This digest points to them and does not repeat them.
- torcul ADR-0001 (`docs/adr/0001-vmafx-integration.md`) and ADR-0002 (`docs/adr/0002-pipeline-architecture.md`) in vidiko/torcul: the in-process cost of a libvmaf context, and the cost of starting a process and loading FFmpeg.
- torcul issues 3 (the encode job with `auto` as its only mode) and 61 (the one-shot job entry that VMAFx asks for) in vidiko/torcul.
- [ADR-3382](../adr/3382-encode-service-leaves-vmafx.md) and [ADR-3378](../adr/3378-encode-job-api.md).
- The option matrix by luoye-cpu on issue #3640 (2026-11-27).
- `cmd/vmafx-tune/cmd/auto.go`, `pkg/tune/auto/auto.go` and `pkg/tune/executor/executor.go`, read on 2026-12-01 for the current CLI behaviour that the ADR lists.

## Findings

1. One `ffmpeg` process start took a median 39.2 ms over 30 runs. A derived trial, the median encode plus the median score of 150 frames of 1080p, took 4.43 s, so one process start is about 0.89 % of the median trial and at most 1.32 % of the fastest one. The trial figure is a sum of stage medians, not a median of paired totals, because per-run trial totals were not recorded. The host was busy (load 16 to 24).
2. torcul ADR-0002 puts the cost of starting a process and loading FFmpeg at about 0.04 s CPU per file, in line with finding 1. torcul ADR-0001 measured 0.053 ms per trial for an in-process libvmaf context. With the `ffmpeg` start as the proxy, a cgo binding would save about 39 ms per call, and it would reverse the dependency direction that ADR-3382 set.
3. Today `vmafx-tune auto` has eight behaviours that a one-output job entry does not carry yet: the bare `NaN` interval width in the plan JSON, `--model`, `--smoke` without `--src`, raw YUV sources, video-stream selection, `--execute-all`, output verification and the output locator. The ADR table "Current CLI behaviour the switch keeps or defers" gives the source line and the owner of each. Raw YUV sources already fail with `--execute` today (issue #3732).

## Alternatives explored

| Option | Verdict | Reason |
| :--- | :--- | :--- |
| cgo binding to a torcul C ABI | Rejected; fallback | Reverses the ADR-3382 dependency direction and ships the Rust runtime in every `vmafx-tune` build |
| Process boundary: a torcul command per job or a local service per run | Chosen | About 0.89 % of a median trial; the two repositories keep separate release cadences |
| Keep the Go packages | Rejected | The Go and Rust copies drift (torcul issue 8) |

The [alternatives table in ADR-3640](../adr/3640-torcul-encode-boundary.md#alternatives-considered) has the full rows.

## Open questions

- The start cost of the torcul entry itself is not measured, because the entry does not exist yet. ADR-3640 decision 6 sets how it is measured once torcul issue 61 ships.
- Each of the eight behaviours in finding 3 waits on a field in torcul issue 61 or on a choice to keep that path in Go.
- Issue #3732: `vmafx-tune auto --execute` cannot encode a raw YUV source.

## Related

- [ADR-3640](../adr/3640-torcul-encode-boundary.md)
- [ADR-3382](../adr/3382-encode-service-leaves-vmafx.md)
- [Encode packages and torcul](../architecture/torcul-capability-map.md)
