<!-- markdownlint-disable MD013 MD041 MD060 -->

# ADR-3640: `vmafx-tune auto` reaches torcul through a one-shot job entry across a process boundary

- **Status**: Accepted
- **Date**: 2026-11-29
- **Deciders**: Lusoris
- **Tags**: vmaf-tune, encode, api, platform

## Context

[ADR-3382](3382-encode-service-leaves-vmafx.md) moved the encode service to
its own repository, vidiko/torcul, and kept the `vmafx-tune auto` command in
VMAFx (decision 2). The name torcul comes from Latin *torcular*, a press, and
is said TOR-kul. ADR-3382 plans for torcul to call VMAFx in process through
`libvmafx.so.1` (decision 3), by way of the Rust crate that issue #2320
tracks; until that crate ships, torcul may call the `vmaf` CLI instead. The
[capability map](../architecture/torcul-capability-map.md)
lists five Go packages that can retire once their torcul counterparts exist;
for `pkg/tune/auto` the counterpart is torcul issue 3, an encode job with
`auto` as its only mode. Issue #3640 asked how VMAFx Go code would call
torcul. The first affected caller is
[`cmd/vmafx-tune/cmd/auto.go`](../../cmd/vmafx-tune/cmd/auto.go).

Today `auto.go` plans in process with `auto.RunAuto` and, with `--execute`,
carries the plan out through `executor.RunPlan`
(`pkg/tune/executor/executor.go`), which starts one `ffmpeg` process per
encode and one `vmaf` process per score. torcul runs libav* in process and
starts no `ffmpeg` (torcul ADR-0002). It has no command or service that a Go
caller could start. torcul issue 3 also rules out a manual encoder-settings
path into the job, so a per-cell "encode at this CRF" call is not on offer.

The cost of one process start against one trial was measured on 2026-11-29
on a 32-thread Linux host with ffmpeg n9.1 and the VMAFx CPU build of the
`vmaf` CLI. The source was the first 5 s of Big Buck Bunny (1080p, 30 fps).

| Step | Runs | Median | Range |
| :--- | :--- | :--- | :--- |
| Process start, `ffmpeg -hide_banner -version` | 30 | 39.2 ms | |
| Process start plus a one-frame null encode | 30 | 38.2 ms | |
| Encode 150 frames of 1080p, libx264 medium, CRF 28, 4 threads | 3 | 2.41 s | 1.81 to 3.82 s |
| Score the same 150 frames: decode to raw YUV, then `vmaf --threads 4` | 3 | 2.02 s | 1.17 to 2.47 s |
| One trial, derived: encode row plus score row | | 4.43 s | 2.98 to 6.29 s |

The trial row is the sum of the encode and score rows; per-run trial totals
were not recorded. The median of paired totals need not equal the sum of
the two medians, so the 0.89 % median share is an estimate that can be off
in either direction. The sum of the two fastest runs is a lower bound on
the fastest trial, so 1.32 % is an upper bound for that trial. One process
start is therefore about 0.89 % of the median trial and at most 1.32 % of
the fastest.
`--sample-clip-seconds` defaults to 0, the whole source
([`docs/usage/vmaf-tune-auto.md`](../usage/vmaf-tune-auto.md)), so default
trials run longer and the share is smaller. The host was busy (load 16 to
24), so the ranges are wide. torcul ADR-0001 measured the in-process side on
a 576x324 clip: 0.053 ms per trial for context set-up and teardown, against
4.19 ms for a one-frame `vmaf` CLI call. torcul ADR-0002 puts the cost of
starting a process and loading FFmpeg at about 0.04 s CPU per file, in line
with the 39.2 ms above.

Measured with:

```sh
for _ in $(seq 1 30); do a=$(date +%s%N); ffmpeg -hide_banner -version >/dev/null 2>&1; b=$(date +%s%N); echo $(( (b-a)/1000 )); done
ffmpeg -t 5 -i SRC -an -pix_fmt yuv420p -f rawvideo ref.yuv
ffmpeg -t 5 -i SRC -an -c:v libx264 -preset medium -crf 28 -threads 4 trial.mp4
ffmpeg -i trial.mp4 -pix_fmt yuv420p -f rawvideo dis.yuv
vmaf --reference ref.yuv --distorted dis.yuv --width 1920 --height 1080 --pixel_format 420 --bitdepth 8 --threads 4 --json --output s.json
```

## Decision

1. `vmafx-tune auto` reaches torcul across a process boundary, in one of two
   forms: a torcul command started once per job, or a local torcul service
   started once per `vmafx-tune` run that takes the same requests over a
   local socket. VMAFx links no Rust code into Go and adds no cgo binding to
   a torcul C ABI.
2. One call is one job, the shape of [ADR-3378](3378-encode-job-api.md): one
   input file plus the quality goal (target score, bitrate budget or size
   cap, allowed codecs, and the optional pinned codec and sample-clip
   length). No per-cell encoder settings cross the boundary. The entry has
   two modes:
   - `plan` encodes nothing and returns the plan as JSON, with the cell
     fields that `cmd/vmafx-tune/cmd/auto_test.go` asserts today;
   - `run` writes one video-only output and a provenance JSON, or returns the
     keep-original verdict and writes no file.
3. torcul owns the entry's flags, schema, exit codes and release. VMAFx asks
   for the entry in torcul issue 61 and does not define it here. Flag
   validation and usage errors stay in `auto.go`; probing the source moves
   into the job.
4. Until the entry ships in a torcul release, `pkg/tune/auto` and
   `pkg/tune/executor` stay as they are. `auto.go` then switches in one pull
   request, behind a seam that lets `auto_test.go` run against a fake entry
   instead of a torcul binary. The seam pins how `auto.go` handles the
   entry, and the fake entry covers each case; torcul still picks the
   values (decision 3):
   - version: before it reads any other field, `auto.go` checks a schema
     version, carried in the JSON or answered by a version query, whichever
     torcul picks, and refuses a version it does not know;
   - start failure: an entry that is missing or does not start is an error
     that names the torcul binary;
   - keep-original: the keep-original exit code, whichever code torcul
     assigns, is a verdict, not an error. It must differ from the success
     exit code, so a caller can tell a keep-original run from a successful
     run without parsing stderr (torcul issue 61 asks for distinct exit
     codes for a usage error, a failed job and keep-original);
   - failed job: a non-zero exit other than the keep-original code, or an
     error reply from the local service, is an error that carries the torcul
     code and the end of its error output;
   - cancellation or timeout: when the command context ends, `auto.go`
     stops the job and returns the context error. For the per-job process,
     `auto.go` kills the process. For the local service, `auto.go` closes
     its connection, and torcul must stop the associated job when the client
     connection closes (torcul issue 61 states this requirement).
5. `pkg/tune/auto` retires under the rules of the
   [capability map](../architecture/torcul-capability-map.md) once torcul
   issues 3 and 61 are closed, the entry is in a torcul release, `auto.go` no
   longer imports `pkg/tune/auto`, and `auto_test.go` passes against the fake
   entry. `auto.go` is the only importer of `pkg/tune/executor` outside its
   own tests, so the switch pull request also states whether the executor
   stays.
6. Revisit this decision if torcul declines the entry, or if the measured
   cost of one call is above 1 % of the trial time. The check takes the
   median start cost of the torcul entry, once it exists, against the median
   of paired per-run trial totals for a default trial
   (`--sample-clip-seconds` 0, the whole source). The 1.32 % in the context
   is an upper bound for the fastest 5 s trial, with `ffmpeg` as the proxy,
   and is not this check. The local-service form is the first answer to a
   cost problem; a cgo binding is the fallback.

### Current CLI behaviour the switch keeps or defers

The switch pull request under decision 4 handles each row below in one of
two ways: through a field of the torcul entry, asked for on torcul issue 61,
or by keeping that path in Go. It drops none of them, and `pkg/tune/auto`
does not retire under decision 5 while any row still runs in Go. Source
lines are as of 2026-12-01.

| Behaviour | Today | After the switch | Owner |
| :--- | :--- | :--- | :--- |
| Plan JSON with a bare `NaN` | `EmitPlanJSON` (`pkg/tune/auto/auto.go:1249`) writes `NaN` for an uncalibrated `interval_width`, which a strict JSON parser refuses; `TestAutoNonSmokePlanCarriesNaNIntervalWidth` (`cmd/vmafx-tune/cmd/auto_test.go:236`) pins it | The `plan` reply is strict JSON, with `null` or no field for an uncalibrated width; `auto.go` decodes it strictly, and the switch pull request states what `--output` then writes for that field | torcul issue 61 |
| `--model` | An optional `predictor_<codec>.onnx` path; without it the planner uses the analytical fallback (`cmd/vmafx-tune/cmd/auto.go:123`) | The request carries the model path, or runs with `--model` stay on the Go planner | torcul issue 61 |
| `--smoke` without `--src` | Plans with mocked sub-phases and probes nothing, so `--src` may be left out (`cmd/vmafx-tune/cmd/auto.go:85`, `:108`, `:196`) | A source-free `plan` request, or smoke runs stay on the Go planner | torcul issue 61 |
| Raw YUV source | The `--src` help names raw YUV (`cmd/vmafx-tune/cmd/auto.go:93`), but `--execute` cannot encode one: `DefaultParams` sets `SourceIsContainer` (`pkg/tune/executor/executor.go:532`), `auto.go` keeps it (`cmd/vmafx-tune/cmd/auto.go:232`), there are no geometry flags, and the probe falls back to 1920x1080 (`pkg/tune/auto/auto.go:340` to `:345`) | The request carries width, height, pixel format and frame rate, or `auto.go` refuses a raw source with a usage error | Issue #3732 in VMAFx, then torcul issue 61 |
| Video-stream selection | The first video stream, `-select_streams v:0` (`pkg/tune/auto/auto.go:362`) | The entry takes the first video stream too; a stream selector can come later as a new field | torcul issue 61 |
| `--execute-all` | With `--execute`, encodes and scores every plan cell, not only the winner (`cmd/vmafx-tune/cmd/auto.go:120`), through `executor.RunPlan` (`pkg/tune/executor/executor.go:543`) | An entry mode that encodes every cell, or `--execute-all` runs stay on `pkg/tune/executor` | torcul issue 61 |
| Output verification | The executor reads the encoded size with `os.Stat` (`pkg/tune/executor/executor.go:256`) and scores the output (`RunScore` at `:361`, `scorePlanCell` at `:599`) | `auto.go` checks that the `run` output exists, is not empty and is named in the provenance JSON with its score; anything else is a failed job | The switch pull request (decision 4) |
| Output locator | `--runs-dir` (default `runs/`, `cmd/vmafx-tune/cmd/auto.go:117`) holds `tune_results.jsonl` (`pkg/tune/executor/executor.go:44`) and outputs named `encode_<cell>_<codec>_<preset>_crf<n>.mkv` (`:671`); `--output` is the plan JSON path (`cmd/vmafx-tune/cmd/auto.go:111`) | The request carries the destination directory, and the reply names the output and provenance paths | torcul issue 61 |

## Alternatives considered

| Option | For | Against | Verdict |
| :--- | :--- | :--- | :--- |
| cgo binding to a torcul C ABI | Mirrors how torcul calls VMAFx (about 0.05 ms per call, torcul ADR-0001); `pkg/libvmaf` already uses cgo | Reverses the dependency direction ADR-3382 set; every `vmafx-tune` build ships the Rust runtime; both repositories must version one C ABI together; adds a native dependency on macOS and Windows | Rejected; fallback under decision 6 |
| Process boundary: a torcul command per job or a local service per run | Keeps the ADR-3382 direction, the way `pkg/ffencode` drives `ffmpeg` today; one process start is about 0.89 % of a median trial; the two repositories upgrade on their own; no native dependency | Needs a torcul entry that does not exist yet (torcul issue 61); torcul's encoder settings crate emits settings, not command lines, so the entry has to be a job rather than an encode call | Chosen |
| Keep the Go packages | No work now | The Go and Rust copies drift (torcul issue 8 adds HDR10+ and Dolby Vision handling that `pkg/hdr` lacks); none of the five packages in the capability map can retire | Rejected |

## Consequences

- **Positive**: VMAFx and torcul keep separate release cadences and the
  dependency direction of ADR-3382. `vmafx-tune` builds with no native torcul
  dependency. The command's tests run against a fake entry, so CI needs no
  torcul binary.
- **Negative**: retiring `pkg/tune/auto` waits on torcul issue 61, and until
  then the Go planner and torcul issue 3 overlap. The plan crosses the
  boundary as JSON, so its schema becomes a contract between two
  repositories; the version check in decision 4 makes a schema change fail
  with an error instead of a misread plan.
- **Neutral**: one call covers at least one trial, so with the `ffmpeg` start
  as the proxy the per-call share is about 0.89 % of a median trial, a figure
  derived from the stage medians; the start cost of the torcul entry itself
  is measured against paired per-run trial totals once the entry exists.
  Issue #3711 (the executor hands the `vmaf` CLI container files it cannot
  read) is open and is to be fixed in VMAFx separately, because `--execute`
  runs through the executor until the switch. The same holds for issue
  #3732 (`--execute` cannot encode a raw YUV source).

## References

- Source: `req` (the maintainer's decision of 2026-11-29, ledger
  `vmafx-3640-tune-encode-route`, paraphrased): `vmafx-tune auto` reaches
  torcul across a subprocess or local-service boundary to a one-shot torcul
  encode entry and keeps the ADR-3382 direction; VMAFx drafts this ADR with
  an evidence table and files the entry point as a torcul issue; revisit if
  torcul declines the entry or the per-call cost is above 1 % of trial time.
- [Research-3640](../research/3640-torcul-encode-boundary.md), a short
  pointer digest to the measurements in the context.
- The option matrix by luoye-cpu on issue #3640 (2026-11-27), which the
  alternatives table follows.
- Issues #2320, #3640, #3711 and #3732; torcul issues 3, 8 and 61 in vidiko/torcul.
- [ADR-3382](3382-encode-service-leaves-vmafx.md);
  [ADR-3378](3378-encode-job-api.md), superseded by ADR-3382.
- [Encode packages and torcul](../architecture/torcul-capability-map.md).
- torcul ADR-0001, `docs/adr/0001-vmafx-integration.md`, and ADR-0002,
  `docs/adr/0002-pipeline-architecture.md`, in vidiko/torcul.
