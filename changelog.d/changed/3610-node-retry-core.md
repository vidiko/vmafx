- **vmafx-node uses `core/retry.Do` for bounded report delivery.**
  `controllerClient.report` (using the fx-injected `core/clock`), the
  controller-HA driver RPC helper (`callWithClock`) and the observability smoke
  test's `pollWithClock` (`tools/obssmoke`) now run on `core/retry.Do` with an
  injected clock; the deliberately context-bounded RegisterNode, PullWork and
  sidecar reconnect loops stay hand-written with the reason documented next to
  them.
  See [`backoff.go`](cmd/vmafx-node/backoff.go).
