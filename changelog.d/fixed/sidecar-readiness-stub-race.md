- **Tests:** the node readiness test stub closes a sidecar connection that
  `Accept` returns while the stub is stopping, so
  `TestSidecarReadiness_NotReadyAfterListenerCloses` no longer times out when
  the client stays connected; `TestUnixSidecarStubClosesConnAcceptedDuringStop`
  pins the race.
