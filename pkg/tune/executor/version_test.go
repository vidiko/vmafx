// Copyright 2026 Lusoris
// SPDX-License-Identifier: EUPL-1.2

package executor

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/VMAFx/vmafx/internal/execstub"
)

// writeScoreReport writes the JSON report the scoring driver reads, carrying
// whatever top-level version the case needs. A piped run has no banner on
// stderr, which is the condition #3733 is about.
func writeScoreReport(t *testing.T, argv []string, version any) {
	t.Helper()
	for i, a := range argv {
		if a != "--output" || i+1 >= len(argv) {
			continue
		}
		payload := map[string]any{
			"pooled_metrics": map[string]any{
				"vmaf": map[string]any{"mean": 91.5},
			},
		}
		if version != nil {
			payload["version"] = version
		}
		raw, err := json.Marshal(payload)
		if err != nil {
			t.Fatalf("marshal report: %v", err)
		}
		if err := os.WriteFile(argv[i+1], raw, 0o600); err != nil {
			t.Fatalf("write report: %v", err)
		}
	}
}

func scoreRequest(t *testing.T) ScoreRequest {
	t.Helper()
	dir := t.TempDir()
	return ScoreRequest{
		Reference: filepath.Join(dir, "ref.yuv"),
		Distorted: filepath.Join(dir, "dist.yuv"),
		Width:     320,
		Height:    240,
		PixFmt:    "yuv420p",
	}
}

// TestRunScoreReadsVersionFromReport is the regression the issue is named for:
// a piped run has no stderr banner, so the version must come from the JSON
// report the binary writes. The runner fails the test if it is asked to probe.
func TestRunScoreReadsVersionFromReport(t *testing.T) {
	t.Parallel()

	const want = "v1.0.0-rc.3-858-g7a1f53bbca"
	run := func(_ context.Context, argv []string) (CommandResult, error) {
		if len(argv) > 1 && argv[1] == "--version" {
			t.Fatal("the probe must not run when the report carries a version")
		}
		writeScoreReport(t, argv, want)
		return CommandResult{Stderr: "", ExitCode: 0}, nil
	}

	got := RunScore(context.Background(), scoreRequest(t), "vmaf-report-test", t.TempDir(), run)
	if got.BinaryVersion != want {
		t.Errorf("binary version = %q, want %q", got.BinaryVersion, want)
	}
	if got.ExitStatus != 0 {
		t.Errorf("exit status = %d, want 0", got.ExitStatus)
	}
}

// TestRunScoreAcceptsVMAFXBanner pins the VMAFx spelling, which the old
// `VMAF version` pattern never matched even on a terminal.
func TestRunScoreAcceptsVMAFXBanner(t *testing.T) {
	t.Parallel()

	run := func(_ context.Context, argv []string) (CommandResult, error) {
		writeScoreReport(t, argv, nil)
		return CommandResult{Stderr: "VMAFX version 3.2.1 (precision=max)\n", ExitCode: 0}, nil
	}

	got := RunScore(context.Background(), scoreRequest(t), "vmaf-banner-test", t.TempDir(), run)
	if got.BinaryVersion != "3.2.1" {
		t.Errorf("binary version = %q, want 3.2.1", got.BinaryVersion)
	}
}

func TestResolveVMAFVersionRejectsEmbeddedOrMalformedBanner(t *testing.T) {
	t.Parallel()

	run := func(_ context.Context, _ []string) (CommandResult, error) {
		return CommandResult{ExitCode: 1}, nil
	}
	for _, stderr := range []string{
		"diagnostic path VMAFX version 3.2.1\n",
		"VMAFX version x.yuv\n",
	} {
		if got := resolveVMAFVersion(
			context.Background(), "", stderr, "vmaf-banner-invalid", run,
		); got != "unknown" {
			t.Errorf("resolveVMAFVersion(%q) = %q, want unknown", stderr, got)
		}
	}
}

// TestRunScoreProbesVersionWhenNoReportExists covers the crash row: scoring
// failed before a report was written, so the `--version` probe supplies the
// value and the row records which binary actually ran.
func TestRunScoreProbesVersionWhenNoReportExists(t *testing.T) {
	t.Parallel()

	const want = "v1.0.0-rc.3-858-g7a1f53bbca"
	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("one"))
	probes := 0
	run := func(_ context.Context, argv []string) (CommandResult, error) {
		if len(argv) > 1 && argv[1] == "--version" {
			probes++
			return CommandResult{Stderr: "VMAFX " + want + " (auto-backend, precision=max)\n"}, nil
		}
		return CommandResult{Stderr: "", ExitCode: 1}, nil
	}

	got := RunScore(context.Background(), scoreRequest(t), bin, t.TempDir(), run)
	if got.BinaryVersion != want {
		t.Errorf("binary version = %q, want %q", got.BinaryVersion, want)
	}
	if probes != 1 {
		t.Errorf("probe ran %d times, want 1", probes)
	}

	// A second failed row must reuse the cached probe.
	_ = RunScore(context.Background(), scoreRequest(t), bin, t.TempDir(), run)
	if probes != 1 {
		t.Errorf("probe ran %d times after a second row; it must be cached", probes)
	}
}

// TestRunScoreKeepsUnknownWhenNothingReportsAVersion pins the terminal case:
// no report, no banner, failing probe -> "unknown", not a fabricated value.
func TestRunScoreKeepsUnknownWhenNothingReportsAVersion(t *testing.T) {
	t.Parallel()

	run := func(_ context.Context, argv []string) (CommandResult, error) {
		if len(argv) > 1 && argv[1] == "--version" {
			return CommandResult{ExitCode: 1}, nil
		}
		return CommandResult{Stderr: "", ExitCode: 1}, nil
	}

	got := RunScore(context.Background(), scoreRequest(t), "vmaf-silent-test", t.TempDir(), run)
	if got.BinaryVersion != "unknown" {
		t.Errorf("binary version = %q, want unknown", got.BinaryVersion)
	}
}

// TestRunScoreReadsVersionFromFailedReport keeps provenance even when the
// scoring process fails after writing its report. The row must still name the
// binary that produced the failed attempt.
func TestRunScoreReadsVersionFromFailedReport(t *testing.T) {
	t.Parallel()

	const want = "v1.0.0-rc.3-858-g7a1f53bbca"
	run := func(_ context.Context, argv []string) (CommandResult, error) {
		writeScoreReport(t, argv, want)
		return CommandResult{Stderr: "", ExitCode: 1}, nil
	}

	got := RunScore(context.Background(), scoreRequest(t), "vmaf-report-fail-test", t.TempDir(), run)
	if got.BinaryVersion != want {
		t.Errorf("binary version = %q, want %q", got.BinaryVersion, want)
	}
	if got.ExitStatus != 1 {
		t.Errorf("exit status = %d, want 1", got.ExitStatus)
	}
}

// TestProbeVMAFVersionHonorsContextTimeout bounds the fallback probe: a
// hung binary must not stall every remaining row.
func TestProbeVMAFVersionHonorsContextTimeout(t *testing.T) {
	t.Parallel()

	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	run := func(ctx context.Context, _ []string) (CommandResult, error) {
		<-ctx.Done()
		return CommandResult{}, ctx.Err()
	}
	start := time.Now()
	if got := ProbeVMAFVersion(ctx, "vmaf-timeout-test", run); got != "" {
		t.Errorf("version = %q, want empty", got)
	}
	if elapsed := time.Since(start); elapsed > time.Second {
		t.Errorf("probe took %v; context deadline was not honored", elapsed)
	}
}

// TestProbeVMAFVersionDoesNotCacheEmpty allows a later row to retry a
// transient probe miss instead of preserving "unknown" for the whole run.
func TestProbeVMAFVersionDoesNotCacheEmpty(t *testing.T) {
	t.Parallel()

	// A real file, so the binary identity resolves and only the empty-version
	// guard keeps the failed probe out of the cache.
	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("one"))
	var calls atomic.Int32
	run := func(_ context.Context, _ []string) (CommandResult, error) {
		if calls.Add(1) == 1 {
			return CommandResult{ExitCode: 1}, nil
		}
		return CommandResult{Stdout: "3.2.1\n"}, nil
	}
	if got := ProbeVMAFVersion(context.Background(), bin, run); got != "" {
		t.Errorf("first version = %q, want empty", got)
	}
	if got := ProbeVMAFVersion(context.Background(), bin, run); got != "3.2.1" {
		t.Errorf("second version = %q, want 3.2.1", got)
	}
	if calls.Load() != 2 {
		t.Errorf("probe ran %d times, want 2", calls.Load())
	}
}

func TestProbeVMAFVersionIgnoresFailedProbeOutput(t *testing.T) {
	t.Parallel()

	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("one"))
	var calls atomic.Int32
	run := func(_ context.Context, _ []string) (CommandResult, error) {
		calls.Add(1)
		// A well-formed version, so only the exit status can reject it.
		return CommandResult{ExitCode: 2, Stdout: "3.2.1\n"}, nil
	}
	if got := ProbeVMAFVersion(context.Background(), bin, run); got != "" {
		t.Errorf("version = %q, want empty", got)
	}
	if got := ProbeVMAFVersion(context.Background(), bin, run); got != "" {
		t.Errorf("second version = %q, want empty", got)
	}
	if calls.Load() != 2 {
		t.Errorf("probe ran %d times, want 2 (failed output must not be cached)", calls.Load())
	}
}

// TestProbeVMAFVersionReprobesReplacedBinary invalidates the cache when the
// executable behind the same path changes.
func TestProbeVMAFVersionReprobesReplacedBinary(t *testing.T) {
	t.Parallel()

	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("one"))
	var calls atomic.Int32
	run := func(_ context.Context, _ []string) (CommandResult, error) {
		return CommandResult{Stdout: fmt.Sprintf("3.0.%d\n", calls.Add(1))}, nil
	}
	if got := ProbeVMAFVersion(context.Background(), bin, run); got != "3.0.1" {
		t.Errorf("first version = %q, want 3.0.1", got)
	}
	execstub.Write(t, bin, []byte("two-two"))
	if got := ProbeVMAFVersion(context.Background(), bin, run); got != "3.0.2" {
		t.Errorf("second version = %q, want 3.0.2", got)
	}
	if calls.Load() != 2 {
		t.Errorf("probe ran %d times, want 2", calls.Load())
	}
}

// TestProbeVMAFVersionSingleFlight keeps concurrent rows from spawning one
// probe per row.
func TestProbeVMAFVersionSingleFlight(t *testing.T) {
	t.Parallel()

	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("one"))
	entered := make(chan struct{}, 1)
	release := make(chan struct{})
	var calls atomic.Int32
	run := func(_ context.Context, _ []string) (CommandResult, error) {
		calls.Add(1)
		select {
		case entered <- struct{}{}:
		default:
		}
		<-release
		return CommandResult{Stdout: "3.2.1\n"}, nil
	}

	const workers = 8
	var wg sync.WaitGroup
	results := make([]string, workers)
	for i := range workers {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			results[i] = ProbeVMAFVersion(context.Background(), bin, run)
		}(i)
	}
	<-entered
	time.Sleep(20 * time.Millisecond)
	close(release)
	wg.Wait()
	if calls.Load() != 1 {
		t.Errorf("probe ran %d times, want 1", calls.Load())
	}
	for i, got := range results {
		if got != "3.2.1" {
			t.Errorf("worker %d version = %q, want 3.2.1", i, got)
		}
	}
}

type fakeVmafFileInfo struct {
	name string
	size int64
	mod  time.Time
}

func (f *fakeVmafFileInfo) Name() string       { return f.name }
func (f *fakeVmafFileInfo) Size() int64        { return f.size }
func (f *fakeVmafFileInfo) Mode() os.FileMode  { return 0o755 }
func (f *fakeVmafFileInfo) ModTime() time.Time { return f.mod }
func (f *fakeVmafFileInfo) IsDir() bool        { return false }
func (f *fakeVmafFileInfo) Sys() any           { return nil }

// TestProbeVMAFVersionInflightKeysByBinaryIdentity keeps a caller that sees a
// replaced binary from joining the still-running probe of the old binary.
func TestProbeVMAFVersionInflightKeysByBinaryIdentity(t *testing.T) {
	t.Parallel()

	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("one"))
	base := time.Now()
	var statCalls atomic.Int32
	stat := func(string) (os.FileInfo, error) {
		if statCalls.Add(1) == 1 {
			return &fakeVmafFileInfo{name: "vmaf", size: 3, mod: base}, nil
		}
		return &fakeVmafFileInfo{name: "vmaf", size: 7, mod: base.Add(time.Second)}, nil
	}
	entered := make(chan struct{})
	release := make(chan struct{})
	var calls atomic.Int32
	run := func(_ context.Context, _ []string) (CommandResult, error) {
		if calls.Add(1) == 1 {
			close(entered)
			<-release
			return CommandResult{Stdout: "3.0.1\n"}, nil
		}
		return CommandResult{Stdout: "3.0.2\n"}, nil
	}

	a := make(chan string, 1)
	go func() { a <- probeVMAFVersion(context.Background(), bin, run, stat) }()
	<-entered
	if got := probeVMAFVersion(context.Background(), bin, run, stat); got != "3.0.2" {
		t.Errorf("identity B version = %q, want 3.0.2 from its own probe", got)
	}
	close(release)
	if got := <-a; got != "3.0.1" {
		t.Errorf("identity A version = %q, want 3.0.1", got)
	}
}

// TestParseVMAFVersionTextBoundsNoise keeps a pathological probe from making
// parsing walk an unbounded blob before finding (or not finding) a version.
func TestParseVMAFVersionTextBoundsNoise(t *testing.T) {
	t.Parallel()

	noise := make([]byte, vmafProbeMaxBytes+1024)
	for i := range noise {
		noise[i] = 'x'
	}
	if got := ParseVMAFVersionText(string(noise)); got != "" {
		t.Errorf("version = %q, want empty", got)
	}
}

// TestExecRunnerWaitDelayBoundsDescendantPipes pins the timeout bound: a
// descendant that inherits stdout/stderr must not keep Wait alive past
// WaitDelay after the context kills the direct child.
func TestExecRunnerWaitDelayBoundsDescendantPipes(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell and background process semantics are required")
	}
	sh, err := exec.LookPath("sh")
	if err != nil {
		t.Skipf("no POSIX shell: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	start := time.Now()
	_, _ = ExecRunner(ctx, []string{sh, "-c", "sleep 8 & sleep 30"})
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("ExecRunner took %v with a descendant holding the pipes, want under 5s", elapsed)
	}
}

func TestParseVMAFVersionTextDropsVersionPastLineCap(t *testing.T) {
	t.Parallel()

	text := strings.Repeat("noise\n", vmafProbeMaxLines) + "3.2.1\n"
	if got := ParseVMAFVersionText(text); got != "" {
		t.Errorf("version past the line cap = %q, want empty", got)
	}
}

func TestParseVMAFVersionTextDropsVersionPastByteCap(t *testing.T) {
	t.Parallel()

	text := strings.Repeat("x", vmafProbeMaxBytes) + "\n3.2.1\n"
	if got := ParseVMAFVersionText(text); got != "" {
		t.Errorf("version past the byte cap = %q, want empty", got)
	}
}

func TestCappedBuilderDropsBytesPastLimit(t *testing.T) {
	t.Parallel()

	var b cappedBuilder
	b.limit = 4
	if n, err := b.Write([]byte("abcdef")); n != 6 || err != nil {
		t.Fatalf("Write = (%d, %v), want (6, nil)", n, err)
	}
	if got := b.String(); got != "abcd" {
		t.Errorf("captured = %q, want abcd", got)
	}
}

func TestParseVMAFVersionTextRejectsStrayDigitTokens(t *testing.T) {
	t.Parallel()

	for _, text := range []string{"3\n", "abc3\n", "version3\n"} {
		if got := ParseVMAFVersionText(text); got != "" {
			t.Errorf("ParseVMAFVersionText(%q) = %q, want empty", text, got)
		}
	}
}

func TestProbeVMAFVersionStatFailureIsMiss(t *testing.T) {
	t.Parallel()

	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("one"))
	calls := 0
	statCalls := 0
	stat := func(path string) (os.FileInfo, error) {
		statCalls++
		if statCalls == 1 {
			return os.Stat(path)
		}
		return nil, os.ErrNotExist
	}
	run := func(_ context.Context, _ []string) (CommandResult, error) {
		calls++
		return CommandResult{Stdout: fmt.Sprintf("3.0.%d\n", calls)}, nil
	}
	if got := probeVMAFVersion(context.Background(), bin, run, stat); got != "3.0.1" {
		t.Fatalf("first version = %q, want 3.0.1", got)
	}
	if got := probeVMAFVersion(context.Background(), bin, run, stat); got != "3.0.2" {
		t.Errorf("version after stat miss = %q, want 3.0.2", got)
	}
}

func TestParseVMAFVersionText(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name string
		text string
		want string
	}{
		{name: "stock bare version", text: "v1.0.0-rc.3-858-g7a1f53bbca\n", want: "v1.0.0-rc.3-858-g7a1f53bbca"},
		{name: "stock semver", text: "3.2.0\n", want: "3.2.0"},
		{name: "vmafx mode", text: "VMAFX v1.0.0-rc.3-858-g7a1f53bbca (auto-backend, precision=max)\n",
			want: "v1.0.0-rc.3-858-g7a1f53bbca"},
		{name: "banner form", text: "VMAFX version 3.2.1\n", want: "3.2.1"},
		{name: "leading noise", text: "warning: something\n3.1.0\n", want: "3.1.0"},
		{name: "vmaf diagnostic", text: "VMAF error: cannot open model\n", want: ""},
		{name: "vmafx diagnostic", text: "VMAFX error: could not initialize\n", want: ""},
		{name: "banner without a version", text: "VMAF version notaversion\n", want: ""},
		{name: "empty", text: "", want: ""},
		{name: "no version", text: "usage: vmaf [options]\n", want: ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			if got := ParseVMAFVersionText(tc.text); got != tc.want {
				t.Errorf("ParseVMAFVersionText(%q) = %q, want %q", tc.text, got, tc.want)
			}
		})
	}
}

// TestVMAFVersionFromReportRejectsNonStrings keeps a malformed report from
// leaking a non-string type into the JSONL row.
func TestVMAFVersionFromReportRejectsNonStrings(t *testing.T) {
	t.Parallel()

	if got := VMAFVersionFromReport(map[string]any{"version": 3}); got != "" {
		t.Errorf("numeric version = %q, want empty", got)
	}
	if got := VMAFVersionFromReport(map[string]any{"version": "  3.2.1  "}); got != "3.2.1" {
		t.Errorf("padded version = %q, want 3.2.1", got)
	}
	if got := VMAFVersionFromReport(map[string]any{}); got != "" {
		t.Errorf("missing version = %q, want empty", got)
	}
}

// probeStub writes an executable shell script standing in for a tool.
func probeStub(t *testing.T, body string) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell script stubs are required")
	}
	bin := filepath.Join(t.TempDir(), "vmaf")
	execstub.Write(t, bin, []byte("#!/bin/sh\n"+body+"\n"))
	return bin
}

// TestExecRunnerCapsOnlyTheVersionProbe keeps a noisy `--version` from growing
// the capture without bound while other runs keep their full output.
func TestExecRunnerCapsOnlyTheVersionProbe(t *testing.T) {
	t.Parallel()

	const written = vmafProbeMaxBytes + 4096
	bin := probeStub(t, fmt.Sprintf("head -c %d /dev/zero\nhead -c %d /dev/zero >&2", written, written))
	for arg, want := range map[string]int{"--version": vmafProbeMaxBytes, "--json": written} {
		res, err := ExecRunner(context.Background(), []string{bin, arg})
		if err != nil || res.ExitCode != 0 {
			t.Fatalf("ExecRunner %s = (exit %d, %v)", arg, res.ExitCode, err)
		}
		if len(res.Stdout) != want || len(res.Stderr) != want {
			t.Errorf("%s captured %d/%d bytes, want %d", arg, len(res.Stdout), len(res.Stderr), want)
		}
	}
}

// TestExitZeroWithHeldPipesIsSuccess: a child that exits 0 while a descendant
// still holds the pipes succeeded, for encode, score and probe runs alike.
func TestExitZeroWithHeldPipesIsSuccess(t *testing.T) {
	t.Parallel()

	bin := probeStub(t, "sleep 5 &\necho 3.2.1")
	res, err := ExecRunner(context.Background(), []string{bin, "--json"})
	if err != nil || res.ExitCode != 0 || res.Stdout != "3.2.1\n" {
		t.Errorf("ExecRunner = (%q, exit %d, %v), want (3.2.1, 0, nil)", res.Stdout, res.ExitCode, err)
	}
	if got := ProbeVMAFVersion(context.Background(), bin, nil); got != "3.2.1" {
		t.Errorf("probed version = %q, want 3.2.1", got)
	}
}
