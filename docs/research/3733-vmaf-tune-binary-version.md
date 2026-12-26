# Research-3733: where `vmafx-tune` should read the vmaf binary version

<!-- markdownlint-disable MD013 -->

**Date**: 2026-12-03
**Issue**: [#3733](https://github.com/vidiko/vmafx/issues/3733)

## Summary

`vmafx-tune auto --execute` and `vmaf-tune` wrote
`"vmaf_binary_version": "unknown"` on every real row. Both
drivers — the Go executor (`pkg/tune/executor/executor.go`) and the Python
scorer (`tools/vmaf-tune/src/vmaftune/score.py`) — parsed `VMAF version[: ]+(\S+)`
out of the scoring subprocess's stderr. Two independent facts make that read
impossible on a real run:

1. `print_cli_banner()` in `core/tools/vmaf.cpp` returns early when stderr is
   not a terminal, and every tune driver captures stderr through a pipe. The
   banner is therefore absent, not merely mis-parsed.
2. Even on a terminal, VMAFx mode prints `VMAFX version <v>` / `VMAFX version <v> (precision=max)`,
   which the `VMAF version` pattern does not match.

The existing tests faked the banner into stderr, so they passed while the
product never captured a version. This note records the three candidate reads
and why the shipped order is report → banner → probe.

The Go `vmafx-tune corpus` and `recommend` subcommands have their own drivers
(`pkg/corpus`, `pkg/scorecli`) and are not covered: see
`T-TUNE-GO-CORPUS-BINARY-VERSION-UNKNOWN-2026-12-24` in
[`docs/state.md`](../state.md).

## Candidates

### A. The JSON report's top-level `version` (chosen, primary)

`core/src/output.cpp` writes `"version": "<vmaf_version()>"` as the first key of
every JSON report. The executor and the scorer already open that report for the
pooled score, so the value costs nothing extra, is emitted by the binary that
actually ran, and is present on a piped run, under `--quiet`, and in VMAFx mode
alike.

**Cost**: none beyond a map lookup. **Limit**: a run that dies before the report
is written (crash, input refused, signal) leaves no value — which is exactly the
row class the issue was found on (`score_exit_status: -11`).

### B. The stderr banner (kept, second)

Still the only signal for a terminal run and for a report written by an older
binary that predates the `version` key. The pattern now accepts both spellings
(`VMAFX? version[: ]+(\S+)`), which also fixes the VMAFx-mode miss. No
subprocess cost.

**Cost**: none. **Limit**: never present when stderr is piped, so it cannot be
the only read.

### C. A `vmaf --version` probe (kept, last)

`vmaf --version` exits after printing the version: a stock build prints the bare
token on stderr, VMAFx mode prints `VMAFX <v> (auto-backend, precision=max)`.
One spawn answers the question for every later row, so it is memoised per binary
path, the same shape as the existing `ProbeEncoderVersion` cache.

**Cost**: one extra process per binary per run — only paid when A and B both
fail. **Limit**: it reports the binary at the path that is now being invoked,
which is the right question for "which binary does this run use", but it cannot
describe a *different* binary that produced an earlier crash. That is still
strictly better than `unknown`.

### Rejected: probe-only

A probe on every row, or on every failed row, without the report read would cost
a subprocess per row and would still mislabel a row whose binary changed on
`PATH` between runs. The report is written by the process that scored, so it is
the stronger evidence whenever it exists.

### Rejected: banner-only with a wider pattern

Fixing the `VMAFX` spelling alone keeps the TTY dependency: the issue's
reproducer shows `grep -c "version" err.txt` returning 0 on a piped run, so the
row would still say `unknown`.

## Decision

Resolve in the order **report → banner → probe**, and keep `"unknown"` only when
all three miss. Both implementations use the same order and the same parse, so
the Go executor and the Python scorer cannot drift: `version_from_report` /
`parse_version_text` / `probe_vmaf_version` mirror `VMAFVersionFromReport` /
`ParseVMAFVersionText` / `ProbeVMAFVersion`.

## Consequences

- A crash row now records the binary that the run would have used, which is what
  makes a stale system `vmaf` visible instead of invisible.
- The cache key of the tune cache does not include this field, so cache hits are
  unaffected by the change (and existing sidecars keep their stored value).
- `pkg/corpus/score.go` and `pkg/scorecli/scorecli.go` still parse the stderr
  banner only. They are outside #3733's stated scope and are left for a
  follow-up; the same report-first read applies to them.
