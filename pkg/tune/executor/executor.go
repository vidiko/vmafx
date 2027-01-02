// Copyright 2026 Lusoris
// SPDX-License-Identifier: EUPL-1.2

// Package executor is the Go port of vmaftune.executor.run_plan — Phase F
// execute mode (ADR-0454).
//
// RunPlan walks the selected cell(s) of an auto plan, runs FFmpeg per cell,
// scores each output with the libvmaf CLI, and appends one row per cell to
// out_dir/tune_results.jsonl.
//
// Design notes carried over from the Python:
//   - Zero new dependencies: results are JSONL, matching the corpus path.
//   - The subprocess boundary is the seam. EncodeRunner / ScoreRunner accept
//     stubs so the executor is fully testable without ffmpeg or vmaf.
//   - Only the selected cell runs by default; ExecuteAll runs every cell,
//     which is useful for a post-hoc A/B comparison.
//   - An encode failure is recorded in the row and scoring is skipped; the
//     JSONL is always written, even on partial failure.
package executor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/VMAFx/vmafx/pkg/ffencode"
	vmafmodel "github.com/VMAFx/vmafx/pkg/model"
	"github.com/VMAFx/vmafx/pkg/pyjson"
	"github.com/VMAFx/vmafx/pkg/scorecli"
	"github.com/VMAFx/vmafx/pkg/tune/auto"
	"github.com/VMAFx/vmafx/pkg/y4mdecode"
)

// ResultsFilename is the JSONL log RunPlan appends to inside the output dir.
const ResultsFilename = "tune_results.jsonl"

// Canonical6Features are the libvmaf per-feature pooled aggregates the corpus
// schema carries. Order is load-bearing — downstream readers index the
// derived _mean / _std column tuples positionally.
var Canonical6Features = []string{
	"adm2", "vif_scale0", "vif_scale1", "vif_scale2", "vif_scale3", "motion2",
}

// canonicalToPooledKey resolves each bare feature name to the integer_*
// pooled key modern libvmaf emits.
var canonicalToPooledKey = map[string]string{
	"adm2":       "integer_adm2",
	"vif_scale0": "integer_vif_scale0",
	"vif_scale1": "integer_vif_scale1",
	"vif_scale2": "integer_vif_scale2",
	"vif_scale3": "integer_vif_scale3",
	"motion2":    "integer_motion2",
}

// CommandResult is what a Runner reports back: the captured output streams
// plus the exit status. err is reserved for spawn failures.
//
// Stderr carries the encoder / libvmaf diagnostics every parser here reads.
// Stdout is populated too because `ffmpeg -version` prints its configure
// summary there, and the encoder-version fallback needs it.
type CommandResult struct {
	Stdout   string
	Stderr   string
	ExitCode int
}

// Runner is the subprocess seam. Production callers pass nil (ExecRunner is
// used); tests pass a stub that fabricates stderr and an exit code.
type Runner func(ctx context.Context, argv []string) (CommandResult, error)

// ExecRunner runs argv and captures both output streams. A non-zero exit is
// reported through ExitCode, not err, so callers can tell "the tool said no"
// from "the tool is not installed". Capture is unbounded for encode and score
// runs, whose output can be large; the short `--version` probe is capped so a
// noisy binary cannot make the capture itself unbounded.
func ExecRunner(ctx context.Context, argv []string) (CommandResult, error) {
	limit := 0
	if len(argv) > 1 && argv[1] == "--version" {
		limit = vmafProbeMaxBytes
	}
	return execRunner(ctx, argv, limit)
}

// cappedBuilder keeps at most limit bytes while accepting every write, so a
// noisy child that keeps writing does not block on a short write.
type cappedBuilder struct {
	strings.Builder
	limit int
}

func (b *cappedBuilder) Write(p []byte) (int, error) {
	n := len(p)
	if b.limit <= 0 {
		return b.Builder.Write(p)
	}
	remaining := b.limit - b.Builder.Len()
	if remaining > 0 {
		if len(p) > remaining {
			p = p[:remaining]
		}
		if _, err := b.Builder.Write(p); err != nil {
			return 0, err
		}
	}
	return n, nil
}

// execRunnerBounded is ExecRunner with a per-stream capture limit. It is used
// only for the version probe; the probe parser also caps bytes and lines, but
// the writer must stop the child from making the capture itself unbounded.
func execRunnerBounded(ctx context.Context, argv []string) (CommandResult, error) {
	return execRunner(ctx, argv, vmafProbeMaxBytes)
}

func execRunner(ctx context.Context, argv []string, limit int) (CommandResult, error) {
	if len(argv) == 0 {
		return CommandResult{ExitCode: 1}, fmt.Errorf("executor: empty argv")
	}
	// #nosec G204 -- argv[0] is an operator-configured binary name and the
	// tail is a fixed flag shape plus CLI-supplied paths; vmaf-tune is a
	// dev-time tool, not an RPC surface.
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	// A descendant that inherits stdout/stderr can keep the pipes open after
	// the child exits; WaitDelay bounds Wait so a 5 s probe cannot outlive its
	// context by the descendant's lifetime.
	cmd.WaitDelay = 2 * time.Second
	stdout := &cappedBuilder{limit: limit}
	stderr := &cappedBuilder{limit: limit}
	cmd.Stdout = stdout
	cmd.Stderr = stderr

	err := cmd.Run()
	result := CommandResult{Stdout: stdout.String(), Stderr: stderr.String()}
	// Wait reports ErrWaitDelay only for a child that exited successfully:
	// a descendant still holding the pipes does not turn that run into a
	// failure.
	if err == nil || errors.Is(err, exec.ErrWaitDelay) {
		return result, nil
	}
	if exitErr, ok := errors.AsType[*exec.ExitError](err); ok {
		result.ExitCode = exitCodeOf(exitErr.ProcessState)
		return result, nil
	}
	result.ExitCode = 1
	return result, err
}

// EncodeRequest is one ffmpeg invocation. It is ffencode.Request — the one Go
// mirror of vmaftune.encode.EncodeRequest (ADR-1137) — under the name this
// package's callers use; the executor never sets its 2-pass fields.
type EncodeRequest = ffencode.Request

// EncodeResult is the outcome of one encode.
type EncodeResult struct {
	Request        EncodeRequest
	SizeBytes      int64
	TimeMS         float64
	EncoderVersion string
	FFmpegVersion  string
	ExitStatus     int
	StderrTail     string
}

// ScoreResult is the outcome of one libvmaf scoring call.
type ScoreResult struct {
	VMAFScore     float64
	TimeMS        float64
	BinaryVersion string
	ExitStatus    int
	StderrTail    string
	FeatureMeans  map[string]float64
	FeatureStds   map[string]float64
}

// ExecuteResult pairs one plan cell with its encode and score outcomes plus
// the flat row written to the JSONL log.
type ExecuteResult struct {
	Cell   map[string]any
	Encode *EncodeResult
	Score  *ScoreResult
	Row    map[string]any
}

// BuildFFmpegCommand composes the ffmpeg argv for a single encode.
//
// It is ffencode.BuildFFmpegCommand — the one Go port of
// vmaftune.encode.build_ffmpeg_command (ADR-1137) — under the executor's
// name. The input-side -ss / -t placement (output-side seeking would still
// decode the full source), the DurationS fallback, the codec-adapter argv
// and the legacy shape for an unregistered encoder all live there. The error
// return is reachable only through the 2-pass fields, which the plan driver
// never sets.
func BuildFFmpegCommand(req EncodeRequest, ffmpegBin string) ([]string, error) {
	return ffencode.BuildFFmpegCommand(req, ffmpegBin)
}

// ---------------------------------------------------------------------------
// Version parsing.
// ---------------------------------------------------------------------------

// vmafVersionRE matches the CLI banner. It is a fallback only: the banner is
// printed just when stderr is a terminal (print_cli_banner returns early
// otherwise) and the tune drivers always capture through a pipe, so a real run
// normally carries no banner at all. VMAFx mode spells it `VMAFX version`,
// hence the optional `X`. See VMAFVersionFromReport and ProbeVMAFVersion for
// the two reads that do work on a piped run (#3733).
var vmafVersionRE = regexp.MustCompile(`(?m)^VMAFX? version[: ]+(\S+)`)

// versionTokenRE accepts a bare version-shaped token: optional `v` prefix,
// digits, and a dot. A lone number or a stray word containing a digit is not
// a version and must not be accepted as one.
var versionTokenRE = regexp.MustCompile(`^[vV]?[0-9]+\.[0-9]+`)

func isVersionToken(text string) bool {
	return versionTokenRE.MatchString(text)
}

// VMAFVersionFromReport returns the version libvmaf writes at the top of its
// JSON report — the authoritative value for a run that produced a report,
// because the binary writes it itself whether or not stderr is a terminal.
// An absent or non-string value returns "".
func VMAFVersionFromReport(payload map[string]any) string {
	if s, ok := payload["version"].(string); ok {
		return strings.TrimSpace(s)
	}
	return ""
}

// ParseVMAFVersionText extracts the version token from `vmaf --version`
// output. A stock build prints the bare version on stderr; VMAFx mode prints
// `VMAFX <version> (auto-backend, precision=max)`; either stream may also
// carry unrelated lines, which are skipped.
func ParseVMAFVersionText(text string) string {
	text = boundVMAFProbeText(text)
	for line := range strings.SplitSeq(text, "\n") {
		fields := strings.Fields(line)
		if len(fields) == 0 {
			continue
		}
		switch {
		case strings.EqualFold(fields[0], "VMAF"), strings.EqualFold(fields[0], "VMAFX"):
			if len(fields) >= 3 && strings.EqualFold(fields[1], "version") &&
				isVersionToken(fields[2]) {
				return fields[2]
			}
			if len(fields) >= 2 && isVersionToken(fields[1]) {
				return fields[1]
			}
		case len(fields) == 1 && isVersionToken(fields[0]):
			return fields[0]
		}
	}
	return ""
}

const (
	vmafProbeTimeout  = 5 * time.Second
	vmafProbeMaxBytes = 64 * 1024
	vmafProbeMaxLines = 200
)

// boundVMAFProbeText keeps a noisy or malformed `--version` process from
// making parsing unbounded. The version line is expected near the start.
func boundVMAFProbeText(text string) string {
	if len(text) > vmafProbeMaxBytes {
		text = text[:vmafProbeMaxBytes]
	}
	lines := strings.Split(text, "\n")
	if len(lines) > vmafProbeMaxLines {
		lines = lines[:vmafProbeMaxLines]
	}
	return strings.Join(lines, "\n")
}

type vmafProbeCacheEntry struct {
	version string
	size    int64
	modTime time.Time
}

type vmafProbeCall struct {
	done    chan struct{}
	version string
}

// probeVMAFCache memoises the `vmaf --version` probe, keyed by the resolved
// binary path. The stat identity invalidates the entry when the executable is
// replaced or repointed during a long-lived process. Empty results are not
// cached: a transient probe miss must be retried by a later row.
var (
	probeVMAFCacheMu  sync.Mutex
	probeVMAFCache    = map[string]vmafProbeCacheEntry{}
	probeVMAFInflight = map[string]*vmafProbeCall{}
)

type vmafStatFunc func(string) (os.FileInfo, error)

// vmafProbeIdentity resolves the executable path and the stat fields that make
// a cached version stale when the binary changes. A missing path still gets a
// key, but a failed stat is a cache miss: a deleted binary must not keep
// reporting the version it had before deletion. A replacement with the same
// size and mtime is indistinguishable here; the identity is deliberately
// cheap, and this caveat is documented rather than papered over.
func vmafProbeIdentity(vmafBin string, stat vmafStatFunc) (string, int64, time.Time, bool) {
	path := vmafBin
	if !strings.ContainsAny(vmafBin, `/\`) {
		if resolved, err := exec.LookPath(vmafBin); err == nil {
			path = resolved
		}
	}
	info, err := stat(path)
	if err != nil {
		return path, 0, time.Time{}, false
	}
	return path, info.Size(), info.ModTime(), true
}

// ProbeVMAFVersion returns the binary's own version string, or "" when the
// probe cannot be run or parsed. It exists for rows whose scoring failed
// before a JSON report was written — the case where knowing a stale system
// `vmaf` produced the failure is the whole point (#3733).
//
// The probe is bounded and single-flight: concurrent rows for the same binary
// share one subprocess, and a replaced binary gets a fresh probe. A probe that
// returns nothing is not cached, so a later row can retry it.
func ProbeVMAFVersion(ctx context.Context, vmafBin string, run Runner) string {
	if vmafBin == "" {
		vmafBin = "vmaf"
	}
	if run == nil {
		run = execRunnerBounded
	}
	return probeVMAFVersion(ctx, vmafBin, run, os.Stat)
}

// probeVMAFVersion is ProbeVMAFVersion with the stat function injected so the
// cache-miss test does not depend on a deleted file disappearing immediately:
// Windows can keep the name visible while the delete is pending.
func probeVMAFVersion(ctx context.Context, vmafBin string, run Runner, stat vmafStatFunc) string {
	key, size, modTime, statOK := vmafProbeIdentity(vmafBin, stat)

	// The in-flight map keys on the full binary identity: a caller that sees
	// the replacement binary must not join the running probe of the old one.
	flightKey := key
	if statOK {
		flightKey = fmt.Sprintf("%s\x00%d\x00%d", key, size, modTime.UnixNano())
	}

	probeVMAFCacheMu.Lock()
	if entry, hit := probeVMAFCache[key]; hit &&
		statOK && entry.size == size && entry.modTime.Equal(modTime) {
		version := entry.version
		probeVMAFCacheMu.Unlock()
		return version
	}
	if call, running := probeVMAFInflight[flightKey]; running {
		probeVMAFCacheMu.Unlock()
		select {
		case <-call.done:
			return call.version
		case <-ctx.Done():
			return ""
		}
	}
	call := &vmafProbeCall{done: make(chan struct{})}
	probeVMAFInflight[flightKey] = call
	probeVMAFCacheMu.Unlock()

	probeCtx, cancel := context.WithTimeout(ctx, vmafProbeTimeout)
	defer cancel()
	version := ""
	if res, err := run(probeCtx, []string{vmafBin, "--version"}); err == nil && res.ExitCode == 0 {
		version = ParseVMAFVersionText(res.Stdout)
		if version == "" {
			version = ParseVMAFVersionText(res.Stderr)
		}
	}

	probeVMAFCacheMu.Lock()
	if version != "" && statOK {
		probeVMAFCache[key] = vmafProbeCacheEntry{version: version, size: size, modTime: modTime}
	} else {
		delete(probeVMAFCache, key)
	}
	call.version = version
	close(call.done)
	delete(probeVMAFInflight, flightKey)
	probeVMAFCacheMu.Unlock()
	return version
}

// resolveVMAFVersion applies the read precedence: report first, banner second,
// `--version` probe third, and "unknown" only when all three miss.
func resolveVMAFVersion(ctx context.Context, reportVersion, stderr, vmafBin string, run Runner) string {
	if reportVersion != "" {
		return reportVersion
	}
	if m := vmafVersionRE.FindStringSubmatch(stderr); m != nil && isVersionToken(m[1]) {
		return m[1]
	}
	if probed := ProbeVMAFVersion(ctx, vmafBin, run); probed != "" {
		return probed
	}
	return "unknown"
}

// ParseVersions extracts (ffmpegVersion, encoderVersion) from an ffmpeg
// stderr capture. It is ffencode.ParseVersions — the one port of
// vmaftune.encode.parse_versions — under the executor's name: missing matches
// return "unknown" rather than an error, hardware encoders return their token
// verbatim, and libaom / libvvenc fall back to their adapter name on quiet
// builds.
func ParseVersions(stderr, encoder string) (string, string) {
	return ffencode.ParseVersions(stderr, encoder)
}

// probeCache memoises the `ffmpeg -version` probe. The answer cannot change
// within a process, and one auto run can execute many cells against the same
// binary. Keyed by (binary, encoder) so a test that swaps the binary path
// still gets a fresh probe.
var (
	probeCacheMu sync.Mutex
	probeCache   = map[string]string{}
)

// ProbeEncoderVersion returns a best-effort "<encoder>-enabled" label, or ""
// when nothing is parseable — which leaves the caller's "unknown" in place.
//
// Modern ffmpeg suppresses the per-encoder banner under -hide_banner, which
// the encode argv sets, so a perfectly good encode would otherwise record
// "unknown" for its encoder. This probe recovers a stable identifier from the
// configure summary instead.
func ProbeEncoderVersion(ctx context.Context, ffmpegBin, encoder string, run Runner) string {
	pattern, ok := ffencode.ProbePattern(encoder)
	if !ok {
		return ""
	}
	if ffmpegBin == "" {
		ffmpegBin = "ffmpeg"
	}
	if run == nil {
		run = ExecRunner
	}
	key := ffmpegBin + "\x00" + encoder

	probeCacheMu.Lock()
	cached, hit := probeCache[key]
	probeCacheMu.Unlock()
	if hit {
		return cached
	}

	label := ""
	// `ffmpeg -version` prints the configure line on stdout, but older builds
	// use stderr; match against both, as the Python probe does.
	if res, err := run(ctx, []string{ffmpegBin, "-version"}); err == nil {
		if strings.Contains(res.Stdout, pattern) || strings.Contains(res.Stderr, pattern) {
			label = encoder + "-enabled"
		}
	}

	probeCacheMu.Lock()
	probeCache[key] = label
	probeCacheMu.Unlock()
	return label
}

// ---------------------------------------------------------------------------
// Encode + score drivers.
// ---------------------------------------------------------------------------

// RunEncode drives ffmpeg to produce req.Output.
func RunEncode(ctx context.Context, req EncodeRequest, ffmpegBin string, run Runner) EncodeResult {
	if run == nil {
		run = ExecRunner
	}
	argv, err := BuildFFmpegCommand(req, ffmpegBin)
	if err != nil {
		// Unreachable from the plan driver (it never sets the 2-pass fields),
		// but a malformed request is recorded the way a spawn failure is —
		// in the row, not as a crash.
		return EncodeResult{
			Request: req, EncoderVersion: "unknown", FFmpegVersion: "unknown",
			ExitStatus: 1, StderrTail: err.Error(),
		}
	}
	started := time.Now()
	res, err := run(ctx, argv)
	elapsed := float64(time.Since(started).Nanoseconds()) / 1e6
	if err != nil {
		res.ExitCode = 1
		if res.Stderr == "" {
			res.Stderr = err.Error()
		}
	}

	var size int64
	if res.ExitCode == 0 {
		if info, statErr := os.Stat(req.Output); statErr == nil {
			size = info.Size()
		}
	}
	ffmpegVersion, encoderVersion := ParseVersions(res.Stderr, req.Encoder)
	// A successful encode whose stderr carried no per-encoder banner still
	// deserves a stable identifier in the results row; recover one from the
	// configure summary. Cached, so this costs one subprocess per run at most.
	if res.ExitCode == 0 && encoderVersion == "unknown" {
		if probed := ProbeEncoderVersion(ctx, ffmpegBin, req.Encoder, run); probed != "" {
			encoderVersion = probed
		}
	}
	return EncodeResult{
		Request:        req,
		SizeBytes:      size,
		TimeMS:         elapsed,
		EncoderVersion: encoderVersion,
		FFmpegVersion:  ffmpegVersion,
		ExitStatus:     res.ExitCode,
		StderrTail:     tail(res.Stderr, 2048),
	}
}

// ScoreRequest is one libvmaf CLI invocation.
type ScoreRequest struct {
	Reference    string
	Distorted    string
	Width        int
	Height       int
	PixFmt       string
	Model        string
	FrameSkipRef int
	FrameCnt     int
	Backend      string
}

// BuildVMAFCommand composes the libvmaf CLI argv. Pure, for test pinning.
func BuildVMAFCommand(req ScoreRequest, jsonOutput, vmafBin string) []string {
	if vmafBin == "" {
		vmafBin = "vmaf"
	}
	model := vmafmodel.CLIArgumentOrDefault(req.Model)
	cmd := []string{
		vmafBin,
		"--reference", req.Reference,
		"--distorted", req.Distorted,
	}
	// A Y4M header states its own geometry. Any geometry flag makes the vmaf
	// CLI read both inputs as headerless raw YUV.
	if !isY4M(req.Reference) || !isY4M(req.Distorted) {
		cmd = append(cmd,
			"--width", strconv.Itoa(req.Width),
			"--height", strconv.Itoa(req.Height),
			"--pixel_format", pixFmtToVMAF(req.PixFmt),
			"--bitdepth", strconv.Itoa(bitdepthFor(req.PixFmt)))
	}
	cmd = append(cmd,
		"--model", model,
		"--json",
		"--output", jsonOutput)
	// The v1 default omits VIF; request it so the canonical-6 vif_scale0..3
	// aggregates are populated (T-VMAFTUNE-VIF-NAN-UNDER-V1-2026-09-04).
	if !vmafmodel.RequestsVIF(model) {
		cmd = append(cmd, "--feature", "vif")
	}
	if req.Backend != "" {
		cmd = append(cmd, "--backend", req.Backend)
	}
	// Sample-clip mode (ADR-0301): align the reference window with the
	// encoded slice so VMAF compares matching frames. The distorted file is
	// already a clip-length encode, so no --frame_skip_dist is needed.
	if req.FrameSkipRef > 0 {
		cmd = append(cmd, "--frame_skip_ref", strconv.Itoa(req.FrameSkipRef))
	}
	if req.FrameCnt > 0 {
		cmd = append(cmd, "--frame_cnt", strconv.Itoa(req.FrameCnt))
	}
	return cmd
}

func isY4M(path string) bool {
	return strings.EqualFold(filepath.Ext(path), ".y4m")
}

// pixFmtToVMAF maps an ffmpeg pix_fmt onto libvmaf's --pixel_format
// vocabulary, defaulting to 4:2:0.
func pixFmtToVMAF(pixFmt string) string {
	switch {
	case strings.HasPrefix(pixFmt, "yuv422"):
		return "422"
	case strings.HasPrefix(pixFmt, "yuv444"):
		return "444"
	default:
		return "420"
	}
}

func bitdepthFor(pixFmt string) int {
	switch {
	case strings.Contains(pixFmt, "10le"), strings.Contains(pixFmt, "p10"):
		return 10
	case strings.Contains(pixFmt, "12le"), strings.Contains(pixFmt, "p12"):
		return 12
	default:
		return 8
	}
}

// RunScore drives the libvmaf CLI for a single (ref, distorted) pair.
//
// The vmaf CLI only accepts raw .yuv / .y4m inputs; a caller passing a
// container path must decode it first. A zero exit with corrupt JSON is
// treated as a scoring error (exit 65) so the row records NaN rather than
// crashing the run.
func RunScore(ctx context.Context, req ScoreRequest, vmafBin, workDir string, run Runner) ScoreResult {
	if run == nil {
		run = ExecRunner
	}
	jsonPath := filepath.Join(workDir, "vmaf.json")
	argv := BuildVMAFCommand(req, jsonPath, vmafBin)

	started := time.Now()
	res, err := run(ctx, argv)
	elapsed := float64(time.Since(started).Nanoseconds()) / 1e6
	if err != nil {
		res.ExitCode = 1
		if res.Stderr == "" {
			res.Stderr = err.Error()
		}
	}

	out := ScoreResult{
		VMAFScore:    math.NaN(),
		TimeMS:       elapsed,
		ExitStatus:   res.ExitCode,
		StderrTail:   tail(res.Stderr, 2048),
		FeatureMeans: map[string]float64{},
		FeatureStds:  map[string]float64{},
	}
	// The version comes from the JSON report whenever the run produced one:
	// libvmaf writes it there itself, so a piped run records the real binary
	// instead of "unknown" (#3733). The report is read even when the process
	// exits non-zero: a usable report still names the binary that produced it.
	// Score and feature aggregates are only consumed from a successful run.
	reportVersion := ""
	data, readErr := os.ReadFile(jsonPath) // #nosec G304 -- workDir is created by RunPlan
	if readErr == nil {
		var payload map[string]any
		if err := json.Unmarshal(data, &payload); err != nil {
			if res.ExitCode == 0 {
				out.ExitStatus = 65
			}
		} else {
			reportVersion = VMAFVersionFromReport(payload)
			if res.ExitCode == 0 {
				score, ok := ParseVMAFScore(payload)
				if !ok {
					out.ExitStatus = 65
				} else {
					out.VMAFScore = score
				}
				out.FeatureMeans, out.FeatureStds = ParseFeatureAggregates(payload, Canonical6Features)
			}
		}
	}
	out.BinaryVersion = resolveVMAFVersion(ctx, reportVersion, res.Stderr, vmafBin, run)
	return out
}

// ParseVMAFScore pulls the pooled VMAF score out of libvmaf's JSON, trying
// the modern pooled_metrics.vmaf.mean shape first and falling back to the
// legacy top-level "VMAF score".
func ParseVMAFScore(payload map[string]any) (float64, bool) {
	if pooled, ok := payload["pooled_metrics"].(map[string]any); ok {
		if vmaf, ok := pooled["vmaf"].(map[string]any); ok {
			if mean, ok := vmaf["mean"].(float64); ok {
				return mean, true
			}
		}
	}
	if legacy, ok := payload["VMAF score"].(float64); ok {
		return legacy, true
	}
	return math.NaN(), false
}

// ParseFeatureAggregates pulls the per-feature mean / stddev aggregates.
//
// Modern libvmaf emits pooled_metrics.<integer_key>; the bare name is tried
// as a fallback so features without a prefix mapping (cambi) and synthetic
// test fixtures still resolve. Features absent from the payload are simply
// absent from the returned maps — the row writer turns absence into NaN
// rather than inventing a zero (ADR-0366).
func ParseFeatureAggregates(
	payload map[string]any,
	featureNames []string,
) (map[string]float64, map[string]float64) {
	means := map[string]float64{}
	stds := map[string]float64{}
	pooled, ok := payload["pooled_metrics"].(map[string]any)
	if !ok {
		return means, stds
	}
	for _, name := range featureNames {
		pooledKey := canonicalToPooledKey[name]
		block, ok := pooled[pooledKey].(map[string]any)
		if !ok {
			block, ok = pooled[name].(map[string]any)
		}
		if !ok {
			// Options-suffixed keys (integer_adm2_csf_2_..., integer_motion2_mmxv_18)
			// are what the v1 default emits; match on the "<key>_" prefix.
			block, ok = pooledByPrefix(pooled, pooledKey+"_", name+"_")
		}
		if !ok {
			continue
		}
		if mean, ok := block["mean"].(float64); ok {
			means[name] = mean
		}
		if std, ok := block["stddev"].(float64); ok {
			stds[name] = std
		}
	}
	return means, stds
}

// pooledByPrefix returns the first pooled block whose key starts with one
// of the prefixes. Keys are visited in sorted order so the choice is
// deterministic when several option variants of one feature are present.
func pooledByPrefix(pooled map[string]any, prefixes ...string) (map[string]any, bool) {
	keys := make([]string, 0, len(pooled))
	for k := range pooled {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		for _, pref := range prefixes {
			if !strings.HasPrefix(k, pref) {
				continue
			}
			if block, isMap := pooled[k].(map[string]any); isMap {
				return block, true
			}
		}
	}
	return nil, false
}

// ---------------------------------------------------------------------------
// The plan driver.
// ---------------------------------------------------------------------------

// Params configures RunPlan.
type Params struct {
	// OutDir receives the encoded files and tune_results.jsonl.
	OutDir string
	// PixFmt defaults to yuv420p for encoding and scoring.
	PixFmt string
	// Width / Height describe a raw source; left at the Python defaults
	// (1920x1080) they are replaced by the plan's source_meta. A container
	// source is scored at the geometry of its decoded frames instead.
	Width     int
	Height    int
	Framerate float64
	// SourceIsContainer omits the raw-YUV input flags so ffmpeg detects the
	// format from the container.
	SourceIsContainer bool
	// ExecuteAll runs every cell instead of only the selected one.
	ExecuteAll bool
	// VMAFModel is forwarded to the score request.
	VMAFModel string
	// VMAFBin / FFmpegBin are the binary names or paths.
	VMAFBin   string
	FFmpegBin string
	// EncodeRunner / ScoreRunner / DecodeRunner are the subprocess seams.
	EncodeRunner Runner
	ScoreRunner  Runner
	DecodeRunner Runner
	// Log receives per-cell diagnostics.
	Log *slog.Logger
}

// DefaultParams mirrors the Python run_plan keyword defaults.
func DefaultParams(outDir string) Params {
	return Params{
		OutDir:            outDir,
		PixFmt:            "yuv420p",
		Width:             1920,
		Height:            1080,
		Framerate:         25.0,
		SourceIsContainer: true,
		VMAFModel:         vmafmodel.DefaultVersion,
		VMAFBin:           "vmaf",
		FFmpegBin:         "ffmpeg",
	}
}

// RunPlan realises an auto plan by running real encodes and scores.
//
// Returns one entry per executed cell, in plan order. The JSONL log is always
// written, even on partial failure.
func RunPlan(ctx context.Context, plan auto.Plan, src string, params Params) ([]ExecuteResult, error) {
	if params.PixFmt == "" {
		params.PixFmt = DefaultParams(params.OutDir).PixFmt
	}
	log := params.Log
	if log == nil {
		log = slog.Default()
	}
	// G301: 0o750 keeps the run directory owner-and-group readable only.
	if err := os.MkdirAll(params.OutDir, 0o750); err != nil {
		return nil, fmt.Errorf("create runs dir: %w", err)
	}
	resultsPath := filepath.Join(params.OutDir, ResultsFilename)
	// G302/G304: 0o600 — the results log carries source path strings.
	fh, err := os.OpenFile(resultsPath, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600) // #nosec G304
	if err != nil {
		return nil, fmt.Errorf("open results log: %w", err)
	}
	defer func() {
		if closeErr := fh.Close(); closeErr != nil {
			log.Warn("executor: close results log", "error", closeErr, "path", resultsPath)
		}
	}()

	width, height := effectiveGeometry(plan, params)
	cells := selectedPlanCells(plan, params.ExecuteAll)
	results := make([]ExecuteResult, 0, len(cells))
	if len(cells) == 0 {
		return results, nil
	}

	// libvmaf only reads Y4M and raw planar YUV. Decode a container reference once
	// for the whole run; each encode is decoded per cell inside scorePlanCell.
	reference, referenceCleanup, referenceErr := decodeReferenceForScore(ctx, src, params, log)
	if referenceCleanup != nil {
		defer referenceCleanup()
	}
	for _, cell := range cells {
		result := executePlanCell(ctx, cell, src, reference, referenceErr, params, width, height, log)
		if err := appendPlanResult(fh, result); err != nil {
			return results, err
		}
		results = append(results, result)
	}
	return results, nil
}

// selectedPlanCells returns the cells RunPlan will execute.
func selectedPlanCells(plan auto.Plan, executeAll bool) []map[string]any {
	cells := make([]map[string]any, 0, len(plan.Cells))
	for _, cell := range plan.Cells {
		if executeAll || boolField(cell, "selected") {
			cells = append(cells, cell)
		}
	}
	return cells
}

// decodeReferenceForScore decodes a container reference once per run. A raw
// reference (params.SourceIsContainer false) is returned unchanged; the
// explicit source format wins over the filename suffix, so a raw reference
// with another suffix is not sent through container decoding. On failure the
// original path is returned with the error so every cell records a score
// failure rather than invoking libvmaf on an undecodable file. The returned
// cleanup removes the decoded reference and is nil when no decode was needed.
func decodeReferenceForScore(
	ctx context.Context, src string, params Params, log *slog.Logger,
) (string, func(), error) {
	if !params.SourceIsContainer {
		return src, nil, nil
	}
	dir, err := os.MkdirTemp("", "vmafx-tune-ref-")
	if err != nil {
		return src, nil, fmt.Errorf("create reference decode dir: %w", err)
	}
	cleanup := func() {
		if removeErr := os.RemoveAll(dir); removeErr != nil {
			log.Warn("executor: remove reference decode dir", "error", removeErr, "path", dir)
		}
	}

	decoded := filepath.Join(dir, "reference.decoded.y4m")
	if err := decodeScoreInput(ctx, src, decoded, params); err != nil {
		cleanup()
		log.Warn("executor: decode reference failed", "error", err, "source", src)
		return src, nil, err
	}
	return decoded, cleanup, nil
}

// decodeScoreInput decodes one score input through the executor's subprocess
// seam. Callers decide whether the input needs it; this helper does not
// inspect the filename suffix.
func decodeScoreInput(ctx context.Context, src, dst string, params Params) error {
	run := params.DecodeRunner
	if run == nil {
		run = ExecRunner
	}
	res, err := run(ctx, scoreDecodeArgv(src, dst, params))
	if err != nil {
		return fmt.Errorf("decode %q: %w", src, err)
	}
	if res.ExitCode != 0 {
		return fmt.Errorf("decode %q: ffmpeg exit %d: %s", src, res.ExitCode, tail(res.Stderr, 2048))
	}
	if _, statErr := os.Stat(dst); statErr != nil {
		return fmt.Errorf("decode %q produced no output: %w", src, statErr)
	}
	return nil
}

// scoreDecodeArgv decodes to Y4M when the source is a container, so vmaf reads
// the geometry of the frames ffmpeg actually wrote (a rotated source decodes
// with width and height swapped). A raw source has no header, so its encodes are decoded to raw YUV.
func scoreDecodeArgv(src, dst string, params Params) []string {
	ffmpegBin := params.FFmpegBin
	if ffmpegBin == "" {
		ffmpegBin = "ffmpeg"
	}
	if !params.SourceIsContainer {
		return scorecli.DecodeCommand(src, dst, params.PixFmt, ffmpegBin, 0)
	}
	shared := y4mdecode.Argv(src, dst, 0, 0, y4mdecode.Window{})
	argv := append([]string{ffmpegBin}, shared[:len(shared)-1]...)
	return append(argv, "-pix_fmt", params.PixFmt, dst)
}

// checkDecodedGeometry fails unless both Y4M files state the same frame size.
// Some models rescale a mismatched pair, so vmaf alone would score it.
func checkDecodedGeometry(reference, distorted string) error {
	refW, refH, err := y4mdecode.Geometry(reference)
	if err != nil {
		return fmt.Errorf("reference geometry: %w", err)
	}
	disW, disH, err := y4mdecode.Geometry(distorted)
	if err != nil {
		return fmt.Errorf("encode geometry: %w", err)
	}
	if refW != disW || refH != disH {
		return fmt.Errorf("decoded frame size mismatch: reference %dx%d, encode %dx%d",
			refW, refH, disW, disH)
	}
	return nil
}

func executePlanCell(
	ctx context.Context, cell map[string]any, src, reference string, referenceErr error,
	params Params, width, height int, log *slog.Logger,
) ExecuteResult {
	req := cellToEncodeRequest(cell, src, params, width, height)
	encoded := RunEncode(ctx, req, params.FFmpegBin, params.EncodeRunner)
	var score *ScoreResult
	if encoded.ExitStatus != 0 {
		log.Warn("executor: encode failed",
			"cell_index", cell["cell_index"], "exit_status", encoded.ExitStatus)
	} else {
		score = scorePlanCell(ctx, reference, referenceErr, req, params, width, height, log)
	}
	return ExecuteResult{
		Cell: cell, Encode: &encoded, Score: score,
		Row: makeRow(cell, &encoded, score),
	}
}

// scorePlanCell records setup and decode failures just like an unsuccessful score.
func scorePlanCell(
	ctx context.Context, reference string, referenceErr error, req EncodeRequest, params Params,
	width, height int, log *slog.Logger,
) *ScoreResult {
	if referenceErr != nil {
		return scoreFailure(referenceErr)
	}
	workDir, err := os.MkdirTemp("", "vmafx-tune-score-")
	if err != nil {
		log.Warn("executor: score temp dir", "error", err)
		return scoreFailure(fmt.Errorf("create score temp directory: %w", err))
	}
	defer func() {
		if removeErr := os.RemoveAll(workDir); removeErr != nil {
			log.Warn("executor: remove score temp dir", "error", removeErr, "path", workDir)
		}
	}()

	distorted, decodeErr := decodeEncodeForScore(ctx, reference, req.Output, workDir, params)
	if decodeErr != nil {
		log.Warn("executor: decode distorted failed",
			"error", decodeErr, "path", req.Output)
		return scoreFailure(decodeErr)
	}

	scored := RunScore(ctx, ScoreRequest{
		Reference: reference,
		Distorted: distorted,
		Width:     width,
		Height:    height,
		PixFmt:    params.PixFmt,
		Model:     params.VMAFModel,
	}, params.VMAFBin, workDir, params.ScoreRunner)
	return &scored
}

// decodeEncodeForScore decodes one encode into workDir. The output is always a
// container (cellToEncodeRequest names it .mkv), so it is decoded
// unconditionally. A Y4M result is checked against the reference's frame size.
func decodeEncodeForScore(
	ctx context.Context, reference, encoded, workDir string, params Params,
) (string, error) {
	suffix := ".decoded.yuv"
	if params.SourceIsContainer {
		suffix = ".decoded.y4m"
	}
	decoded := filepath.Join(workDir,
		strings.TrimSuffix(filepath.Base(encoded), filepath.Ext(encoded))+suffix)
	if err := decodeScoreInput(ctx, encoded, decoded, params); err != nil {
		return "", err
	}
	if params.SourceIsContainer {
		if err := checkDecodedGeometry(reference, decoded); err != nil {
			return "", err
		}
	}
	return decoded, nil
}

// scoreFailure records a pre-score failure (decode or setup) in the same shape
// as RunScore's non-zero path, so the row still carries a status and no score.
func scoreFailure(err error) *ScoreResult {
	return &ScoreResult{
		VMAFScore:     math.NaN(),
		BinaryVersion: "unknown",
		ExitStatus:    1,
		StderrTail:    tail(err.Error(), 2048),
		FeatureMeans:  map[string]float64{},
		FeatureStds:   map[string]float64{},
	}
}

func appendPlanResult(fh *os.File, result ExecuteResult) error {
	line, err := pyjson.MarshalStrict(result.Row, 0)
	if err != nil {
		return fmt.Errorf("render results row: %w", err)
	}
	if _, err := fh.WriteString(line + "\n"); err != nil {
		return fmt.Errorf("append results row: %w", err)
	}
	return nil
}

// effectiveGeometry pulls the frame geometry from the plan's source_meta
// unless the caller overrode the Python defaults.
func effectiveGeometry(plan auto.Plan, params Params) (int, int) {
	width, height := params.Width, params.Height
	meta, ok := plan.Metadata["source_meta"].(map[string]any)
	if !ok {
		return width, height
	}
	if width == 1920 {
		if v, ok := meta["width"].(int); ok {
			width = v
		}
	}
	if height == 1080 {
		if v, ok := meta["height"].(int); ok {
			height = v
		}
	}
	return width, height
}

// cellToEncodeRequest builds an EncodeRequest from a plan cell.
//
// Plan cells carry no cell_index or preset key (the planner does not emit
// them), so the defaults below — index 0 and preset "medium" — are what the
// Python executor also uses. The output filename keeps the Python
// encode_%03d_<codec>_<preset>_crf<n>.mkv shape so a mixed Go/Python run
// directory stays navigable.
func cellToEncodeRequest(
	cell map[string]any,
	src string,
	params Params,
	width, height int,
) EncodeRequest {
	codecName := stringField(cell, "codec", "libx264")
	preset := stringField(cell, "preset", "medium")
	crf := intField(cell, "crf", 23)
	cellIndex := intField(cell, "cell_index", 0)
	output := filepath.Join(params.OutDir,
		fmt.Sprintf("encode_%03d_%s_%s_crf%d.mkv", cellIndex, codecName, preset, crf))
	return EncodeRequest{
		Source:            src,
		Width:             width,
		Height:            height,
		PixFmt:            params.PixFmt,
		Framerate:         params.Framerate,
		Encoder:           codecName,
		Preset:            preset,
		CRF:               crf,
		Output:            output,
		SourceIsContainer: params.SourceIsContainer,
	}
}

// makeRow flattens cell + encode + score into the JSONL results row.
func makeRow(cell map[string]any, enc *EncodeResult, score *ScoreResult) map[string]any {
	row := map[string]any{
		"cell_index":             cell["cell_index"],
		"codec":                  cell["codec"],
		"preset":                 cell["preset"],
		"crf":                    cell["crf"],
		"selected":               boolField(cell, "selected"),
		"estimated_vmaf":         cell["estimated_vmaf"],
		"estimated_bitrate_kbps": cell["estimated_bitrate_kbps"],
		"prediction_source":      cell["prediction_source"],
		"encode_size_bytes":      nil,
		"encode_time_ms":         nil,
		"encode_exit_status":     nil,
		"ffmpeg_version":         nil,
		"encoder_version":        nil,
		"encode_path":            nil,
		"vmaf_score":             nil,
		"score_time_ms":          nil,
		"score_exit_status":      nil,
		"vmaf_binary_version":    nil,
	}
	if enc != nil {
		row["encode_size_bytes"] = int(enc.SizeBytes)
		row["encode_time_ms"] = enc.TimeMS
		row["encode_exit_status"] = enc.ExitStatus
		row["ffmpeg_version"] = enc.FFmpegVersion
		row["encoder_version"] = enc.EncoderVersion
		row["encode_path"] = enc.Request.Output
	}
	if score != nil {
		row["vmaf_score"] = score.VMAFScore
		row["score_time_ms"] = score.TimeMS
		row["score_exit_status"] = score.ExitStatus
		row["vmaf_binary_version"] = score.BinaryVersion
		for feature, value := range score.FeatureMeans {
			row["feature_"+feature+"_mean"] = value
		}
		for feature, value := range score.FeatureStds {
			row["feature_"+feature+"_std"] = value
		}
	}
	return row
}

func stringField(cell map[string]any, key, fallback string) string {
	if v, ok := cell[key].(string); ok && v != "" {
		return v
	}
	return fallback
}

func intField(cell map[string]any, key string, fallback int) int {
	switch v := cell[key].(type) {
	case int:
		return v
	case float64:
		return int(v)
	default:
		return fallback
	}
}

func boolField(cell map[string]any, key string) bool {
	v, ok := cell[key].(bool)
	return ok && v
}

func tail(text string, n int) string {
	if len(text) <= n {
		return text
	}
	return text[len(text)-n:]
}
