// SPDX-License-Identifier: EUPL-1.2
// Copyright 2026 Lusoris
//
// cmd/vmafx-node/readiness_test.go — readiness checks (/readyz) for the opt-in
// online-training sidecar and the gRPC listener (ADR-3558).

//go:build cgo

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-chi/chi/v5"
	"go.uber.org/fx"
	"go.uber.org/fx/fxtest"

	grpcmod "github.com/golusoris/golusoris/grpc"
	"github.com/golusoris/golusoris/observability/statuspage"

	"github.com/VMAFx/vmafx/cmd/vmafx-node/probe"
	"github.com/VMAFx/vmafx/internal/execstub"
	"github.com/VMAFx/vmafx/pkg/libvmaf"
)

type verboseProbePayload struct {
	Status string              `json:"status"`
	Tag    string              `json:"tag"`
	Checks []statuspage.Result `json:"checks"`
}

func fetchRouterProbe(t *testing.T, h http.Handler, target string) (int, string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	req := httptest.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	return rr.Code, rr.Body.String()
}

func fetchLiveHTTP(t *testing.T, url string) (int, string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		t.Fatalf("build request %s: %v", url, err)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET %s: %v", url, err)
	}
	defer func() {
		if closeErr := resp.Body.Close(); closeErr != nil {
			t.Errorf("close response body: %v", closeErr)
		}
	}()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read %s: %v", url, err)
	}
	return resp.StatusCode, string(body)
}

func waitBounded(t *testing.T, desc string, timeout time.Duration, cond func() bool) {
	t.Helper()
	const poll = 20 * time.Millisecond
	steps := max(int(timeout/poll), 1)
	deadline := time.Now().Add(timeout)
	for range steps {
		if cond() {
			return
		}
		if !time.Now().Before(deadline) {
			break
		}
		time.Sleep(poll)
	}
	if !cond() {
		t.Fatalf("timed out after %v waiting for %s", timeout, desc)
	}
}

func buildTestScorer(t *testing.T) *libvmaf.Scorer {
	t.Helper()
	dir := t.TempDir()
	stub := filepath.Join(dir, "vmaf")
	execstub.Write(t, stub, []byte("#!/bin/sh\nexit 0\n"))
	modelDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(modelDir, "vmaf_v0.6.1.json"), []byte("{}"), 0o600); err != nil {
		t.Fatalf("write model fixture: %v", err)
	}
	scorer, err := libvmaf.New(stub, modelDir)
	if err != nil {
		t.Fatalf("libvmaf.New: %v", err)
	}
	t.Cleanup(scorer.Close)
	return scorer
}

func startLocalTCPListener(t *testing.T) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen tcp: %v", err)
	}
	var (
		once     sync.Once
		closeErr error
	)
	stop := func() {
		once.Do(func() {
			closeErr = ln.Close()
		})
	}
	t.Cleanup(func() {
		stop()
		if closeErr != nil {
			t.Errorf("close tcp listener: %v", closeErr)
		}
	})
	return ln.Addr().String(), stop
}

func startUnixSidecarStub(t *testing.T, sockPath string) func() {
	t.Helper()
	return startUnixSidecarStubHooked(t, sockPath, nil)
}

// unixSidecarStub stands in for the online-training sidecar: a Unix-socket
// listener that keeps every accepted connection open until stop runs.
type unixSidecarStub struct {
	lis         net.Listener
	afterAccept func()
	done        chan struct{}
	once        sync.Once
	mu          sync.Mutex
	conns       []net.Conn
	closed      bool
	closeErr    error
}

// closeReporter is the part of testing.T that unixSidecarStub.cleanup uses, so
// a test can check that cleanup reports close errors.
type closeReporter interface {
	Helper()
	Errorf(format string, args ...any)
}

// startUnixSidecarStubHooked runs afterAccept, when non-nil, between Accept and
// the connection bookkeeping, so a test can run stop inside that window. A
// connection accepted after stop has run is closed at once: otherwise the
// client never sees EOF and stays connected. The test cleanup reports every
// close error.
func startUnixSidecarStubHooked(t *testing.T, sockPath string, afterAccept func()) func() {
	t.Helper()
	lis, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatalf("listen unix %s: %v", sockPath, err)
	}
	s := newUnixSidecarStub(lis, afterAccept)
	go s.acceptLoop()
	t.Cleanup(func() { s.cleanup(t) })
	return s.stop
}

func newUnixSidecarStub(lis net.Listener, afterAccept func()) *unixSidecarStub {
	return &unixSidecarStub{lis: lis, afterAccept: afterAccept, done: make(chan struct{})}
}

// acceptLoop records each accepted connection, up to 64. A connection that
// Accept returns after stop has run is closed at once.
func (s *unixSidecarStub) acceptLoop() {
	defer close(s.done)
	for range 64 {
		conn, err := s.lis.Accept()
		if err != nil {
			return
		}
		if s.afterAccept != nil {
			s.afterAccept()
		}
		s.mu.Lock()
		if s.closed {
			s.mu.Unlock()
			s.recordClose(conn.Close())
			return
		}
		s.conns = append(s.conns, conn)
		s.mu.Unlock()
	}
}

// stop closes the listener and every recorded connection. It does not wait for
// acceptLoop, so a test can call it while afterAccept blocks.
func (s *unixSidecarStub) stop() {
	s.once.Do(func() {
		errs := []error{s.lis.Close()}
		s.mu.Lock()
		s.closed = true
		active := s.conns
		s.conns = nil
		s.mu.Unlock()
		for _, c := range active {
			errs = append(errs, c.Close())
		}
		s.recordClose(errors.Join(errs...))
	})
}

func (s *unixSidecarStub) recordClose(err error) {
	s.mu.Lock()
	s.closeErr = errors.Join(s.closeErr, err)
	s.mu.Unlock()
}

// cleanup stops the stub, waits up to 5s for acceptLoop to end and reports
// every close error through r.
func (s *unixSidecarStub) cleanup(r closeReporter) {
	r.Helper()
	s.stop()
	select {
	case <-s.done:
	case <-time.After(5 * time.Second):
		r.Errorf("sidecar stub: accept loop still running 5s after stop")
	}
	s.mu.Lock()
	err := s.closeErr
	s.mu.Unlock()
	if err != nil {
		r.Errorf("sidecar stub close: %v", err)
	}
}

func mountTestNodeRouter(t *testing.T, grpcAddr string, fc *FeedbackClient) (chi.Router, *statuspage.Registry) {
	t.Helper()
	router := chi.NewRouter()
	checks := statuspage.NewRegistry(nil)
	promReg, err := provideNodeRegistry()
	if err != nil {
		t.Fatalf("provideNodeRegistry: %v", err)
	}
	mountNodeHealth(nodeHealthParams{
		Registry: checks,
		Scorer:   buildTestScorer(t),
		Inv:      probe.EmptyInventory(),
		GRPC:     grpcmod.Config{Listen: grpcAddr},
		Sidecar:  fc,
		Log:      slog.New(slog.DiscardHandler),
	})
	mountNodeHTTP(router, promReg, checks)
	return router, checks
}

// TestSidecarReadiness_PlantedUnreachableNotReady is the planted case: when the
// sidecar is enabled and nothing listens on the socket, GET /readyz is not 200
// and the verbose probe body names sidecar along with the socket path and dial
// error, while /livez and /startupz stay 200.
func TestSidecarReadiness_PlantedUnreachableNotReady(t *testing.T) {
	sockPath := filepath.Join(t.TempDir(), "sidecar.sock")
	t.Setenv(feedbackSocketEnv, sockPath)

	fc := newFeedbackClient(slog.New(slog.DiscardHandler), true)
	fc.retryBase = 25 * time.Millisecond
	fc.retryMax = 100 * time.Millisecond
	fc.Start()
	t.Cleanup(fc.Close)

	grpcAddr, _ := startLocalTCPListener(t)
	router, _ := mountTestNodeRouter(t, grpcAddr, fc)

	waitBounded(t, "initial failed dial recorded", 2*time.Second, func() bool {
		return fc.lastErr.Load() != nil
	})

	code, _ := fetchRouterProbe(t, router, "/readyz")
	if code == http.StatusOK {
		t.Fatalf("GET /readyz = %d with unreachable sidecar, want non-200 (503)", code)
	}
	vCode, vBody := fetchRouterProbe(t, router, "/readyz?verbose=1")
	if vCode != http.StatusServiceUnavailable {
		t.Fatalf("GET /readyz?verbose=1 = %d, want 503: %s", vCode, vBody)
	}
	if !strings.Contains(vBody, `"sidecar"`) || !strings.Contains(vBody, sockPath) {
		t.Fatalf("verbose /readyz body lacks sidecar or socket path %s: %s", sockPath, vBody)
	}
	if liveCode, _ := fetchRouterProbe(t, router, "/livez"); liveCode != http.StatusOK {
		t.Fatalf("GET /livez = %d, want 200 (sidecar must not tag liveness)", liveCode)
	}
	if startCode, _ := fetchRouterProbe(t, router, "/startupz"); startCode != http.StatusOK {
		t.Fatalf("GET /startupz = %d, want 200 (sidecar must not tag startup)", startCode)
	}
}

// TestSidecarReadiness_ReadyWhenListenerAccepts verifies that /readyz recovers
// to 200 within a bounded deadline once a Unix socket listener starts accepting.
func TestSidecarReadiness_ReadyWhenListenerAccepts(t *testing.T) {
	sockPath := filepath.Join(t.TempDir(), "sidecar.sock")
	t.Setenv(feedbackSocketEnv, sockPath)

	fc := newFeedbackClient(slog.New(slog.DiscardHandler), true)
	fc.retryBase = 30 * time.Millisecond
	fc.retryMax = 100 * time.Millisecond
	fc.Start()
	t.Cleanup(fc.Close)

	grpcAddr, _ := startLocalTCPListener(t)
	router, _ := mountTestNodeRouter(t, grpcAddr, fc)

	if code, _ := fetchRouterProbe(t, router, "/readyz"); code == http.StatusOK {
		t.Fatalf("GET /readyz before listener start = %d, want non-200", code)
	}

	stopSidecar := startUnixSidecarStub(t, sockPath)
	defer stopSidecar()

	waitBounded(t, "/readyz 200 after sidecar listener starts", 3*time.Second, func() bool {
		code, _ := fetchRouterProbe(t, router, "/readyz")
		return code == http.StatusOK
	})
}

// TestSidecarReadiness_NotReadyAfterListenerCloses verifies that closing the
// sidecar listener after connection drops /readyz back to non-200 within a
// bounded deadline even while no feedback messages are queued.
func TestSidecarReadiness_NotReadyAfterListenerCloses(t *testing.T) {
	sockPath := filepath.Join(t.TempDir(), "sidecar.sock")
	t.Setenv(feedbackSocketEnv, sockPath)

	stopSidecar := startUnixSidecarStub(t, sockPath)
	fc := newFeedbackClient(slog.New(slog.DiscardHandler), true)
	fc.retryBase = 30 * time.Millisecond
	fc.retryMax = 100 * time.Millisecond
	fc.Start()
	t.Cleanup(fc.Close)

	grpcAddr, _ := startLocalTCPListener(t)
	router, _ := mountTestNodeRouter(t, grpcAddr, fc)

	waitBounded(t, "/readyz 200 while listener open", 3*time.Second, func() bool {
		code, _ := fetchRouterProbe(t, router, "/readyz")
		return code == http.StatusOK
	})

	stopSidecar()

	waitBounded(t, "/readyz non-200 after listener closes", 3*time.Second, func() bool {
		code, _ := fetchRouterProbe(t, router, "/readyz")
		return code != http.StatusOK
	})
	_, vBody := fetchRouterProbe(t, router, "/readyz?verbose=1")
	if !strings.Contains(vBody, `"sidecar"`) {
		t.Fatalf("verbose /readyz after close lacks sidecar check: %s", vBody)
	}
}

// TestUnixSidecarStubClosesConnAcceptedDuringStop pins the stub race behind
// the TestSidecarReadiness_NotReadyAfterListenerCloses flake: a connection
// that Accept returns while stop runs must be closed, so the client reads EOF.
func TestUnixSidecarStubClosesConnAcceptedDuringStop(t *testing.T) {
	sockPath := filepath.Join(t.TempDir(), "sidecar.sock")
	accepted := make(chan struct{})
	release := make(chan struct{})
	stop := startUnixSidecarStubHooked(t, sockPath, func() {
		close(accepted)
		<-release
	})

	conn, err := net.DialTimeout("unix", sockPath, time.Second)
	if err != nil {
		t.Fatalf("dial stub: %v", err)
	}
	t.Cleanup(func() {
		if err := conn.Close(); err != nil {
			t.Errorf("close client conn: %v", err)
		}
	})
	select {
	case <-accepted:
	case <-time.After(3 * time.Second):
		t.Fatal("stub did not accept the connection within 3s")
	}

	stop()
	close(release)

	if err := conn.SetReadDeadline(time.Now().Add(3 * time.Second)); err != nil {
		t.Fatalf("set read deadline: %v", err)
	}
	if _, err := conn.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
		t.Fatalf("read after stop = %v, want io.EOF: the stub left the accepted connection open", err)
	}
}

// TestUnixSidecarStubCleanupReportsCloseError checks that the stub cleanup
// reports a failed close instead of dropping it, and reports nothing after a
// clean stop.
func TestUnixSidecarStubCleanupReportsCloseError(t *testing.T) {
	for _, tc := range []struct {
		name       string
		closeFirst bool
		wantMsgs   int
	}{
		{name: "clean stop reports nothing"},
		{name: "second listener close is reported", closeFirst: true, wantMsgs: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			lis, err := net.Listen("unix", filepath.Join(t.TempDir(), "sidecar.sock"))
			if err != nil {
				t.Fatalf("listen unix: %v", err)
			}
			s := newUnixSidecarStub(lis, nil)
			go s.acceptLoop()
			if tc.closeFirst {
				if err := lis.Close(); err != nil {
					t.Fatalf("first close: %v", err)
				}
			}
			var rep recordingReporter
			s.cleanup(&rep)
			if len(rep.msgs) != tc.wantMsgs {
				t.Fatalf("cleanup reported %q, want %d message(s)", rep.msgs, tc.wantMsgs)
			}
			if tc.wantMsgs > 0 && !strings.Contains(rep.msgs[0], net.ErrClosed.Error()) {
				t.Fatalf("cleanup reported %q, want a %q error", rep.msgs[0], net.ErrClosed)
			}
		})
	}
}

// recordingReporter keeps the messages that unixSidecarStub.cleanup reports.
type recordingReporter struct{ msgs []string }

func (*recordingReporter) Helper() {}

func (r *recordingReporter) Errorf(format string, args ...any) {
	r.msgs = append(r.msgs, fmt.Sprintf(format, args...))
}

// TestSidecarReadiness_DisabledRegistersNoCheckAndZeroDials verifies that with
// sidecar.enabled unset/false no sidecar check is registered, /readyz returns
// 200, Send counts drops, startup logs "sidecar disabled", and zero dials run.
func TestSidecarReadiness_DisabledRegistersNoCheckAndZeroDials(t *testing.T) {
	var logBuf bytes.Buffer
	logger := slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelInfo}))
	cfg := newTestConfig(t, map[string]string{
		"VMAFX_SIDECAR_SOCKET": filepath.Join(t.TempDir(), "unused.sock"),
	})

	var fc *FeedbackClient
	var dialCount atomic.Int64
	app := fxtest.New(t,
		fx.NopLogger,
		fx.Supply(cfg, logger),
		fx.Provide(provideFeedbackClient),
		fx.Decorate(func(c *FeedbackClient) *FeedbackClient {
			c.dialFn = func(context.Context, string) (net.Conn, error) {
				dialCount.Add(1)
				return nil, net.ErrClosed
			}
			return c
		}),
		fx.Populate(&fc),
	)
	app.RequireStart()
	t.Cleanup(app.RequireStop)

	grpcAddr, _ := startLocalTCPListener(t)
	router, checks := mountTestNodeRouter(t, grpcAddr, fc)

	if code, _ := fetchRouterProbe(t, router, "/readyz"); code != http.StatusOK {
		t.Fatalf("GET /readyz with sidecar disabled = %d, want 200", code)
	}
	for _, res := range checks.Run(context.Background()) {
		if res.Name == "sidecar" {
			t.Fatalf("disabled sidecar registered check %+v", res)
		}
	}
	if fc.Send(&FeedbackMessage{JobID: "dropped-when-disabled"}) || fc.Dropped() != 1 {
		t.Fatalf("Send on disabled client: dropped=%d, want 1", fc.Dropped())
	}
	if got := dialCount.Load(); got != 0 {
		t.Fatalf("dial count with sidecar disabled = %d, want 0", got)
	}
	if !strings.Contains(logBuf.String(), "sidecar disabled") {
		t.Fatalf("startup log %q does not contain 'sidecar disabled'", logBuf.String())
	}
}

// TestSidecarEnabled_InvalidValueFailsConstruction verifies an invalid
// VMAFX_SIDECAR_ENABLED value fails graph construction naming sidecar.enabled.
func TestSidecarEnabled_InvalidValueFailsConstruction(t *testing.T) {
	writeNodeEnv(t)
	t.Setenv("VMAFX_SIDECAR_ENABLED", "notabool")

	err := fx.New(productionGraph(), fx.NopLogger).Err()
	if err == nil || !strings.Contains(err.Error(), "sidecar.enabled") {
		t.Fatalf("graph error = %v, want startup failure naming sidecar.enabled", err)
	}
}

// TestSidecarProductionGraph_EndToEndReadiness exercises VMAFX_SIDECAR_ENABLED
// through the real production fx graph and HTTP listener.
func TestSidecarProductionGraph_EndToEndReadiness(t *testing.T) {
	sockPath := filepath.Join(t.TempDir(), "sidecar.sock")
	app := startNodeAppWithRetry(t, func() {
		writeDialableNodeEnv(t)
		t.Setenv("VMAFX_SIDECAR_ENABLED", "true")
		t.Setenv("VMAFX_SIDECAR_SOCKET", sockPath)
	}, productionGraph())
	defer app.RequireStop()

	base := "http://" + os.Getenv("VMAFX_HTTP_ADDR")
	code, body := fetchLiveHTTP(t, base+"/readyz?verbose=1")
	if code != http.StatusServiceUnavailable || !strings.Contains(body, `"sidecar"`) {
		t.Fatalf("GET /readyz?verbose=1 = %d (%s), want 503 naming sidecar", code, body)
	}

	stopSidecar := startUnixSidecarStub(t, sockPath)
	defer stopSidecar()

	waitBounded(t, "production /readyz 200 after sidecar starts", 6*time.Second, func() bool {
		c, _ := fetchLiveHTTP(t, base+"/readyz")
		return c == http.StatusOK
	})
}

// TestGRPCReadinessCheck_AcceptingAndClosed verifies the statuspage grpc check
// passes while the gRPC port accepts connections and fails when closed.
func TestGRPCReadinessCheck_AcceptingAndClosed(t *testing.T) {
	grpcAddr, stopListener := startLocalTCPListener(t)
	fc := newFeedbackClient(slog.New(slog.DiscardHandler), false)
	router, _ := mountTestNodeRouter(t, grpcAddr, fc)

	if code, _ := fetchRouterProbe(t, router, "/readyz"); code != http.StatusOK {
		t.Fatalf("GET /readyz with open gRPC listener = %d, want 200", code)
	}

	stopListener()

	code, body := fetchRouterProbe(t, router, "/readyz?verbose=1")
	if code != http.StatusServiceUnavailable {
		t.Fatalf("GET /readyz?verbose=1 with closed gRPC listener = %d, want 503", code)
	}
	var payload verboseProbePayload
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		t.Fatalf("decode verbose /readyz: %v", err)
	}
	foundDown := false
	for _, chk := range payload.Checks {
		if chk.Name == "grpc" && chk.Status == statuspage.StatusDown {
			foundDown = true
		}
	}
	if !foundDown {
		t.Fatalf("expected grpc check down in %+v", payload.Checks)
	}
}

func TestGRPCLoopbackAddr(t *testing.T) {
	t.Parallel()
	cases := map[string]string{
		":50052":          "127.0.0.1:50052",
		"0.0.0.0:50052":   "127.0.0.1:50052",
		"[::]:50052":      "[::1]:50052",
		"127.0.0.1:50052": "127.0.0.1:50052",
	}
	for input, want := range cases {
		got, err := grpcLoopbackAddr(input)
		if err != nil || got != want {
			t.Errorf("grpcLoopbackAddr(%q) = %q, %v; want %q, nil", input, got, err, want)
		}
	}
	for _, invalid := range []string{"bad-addr", "127.0.0.1:0", ":0"} {
		if got, err := grpcLoopbackAddr(invalid); err == nil {
			t.Errorf("grpcLoopbackAddr(%q) = %q, nil; want error", invalid, got)
		}
	}
}
