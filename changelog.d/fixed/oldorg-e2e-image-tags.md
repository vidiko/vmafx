- **CI:** the Kubernetes end-to-end harness builds, loads and installs its
  `e2e-test` images under the `ghcr.io/vidiko/` names instead of the former
  organisation's. Both kuttl cases set the chart's image repositories to
  those local tags, and the runtime contract test checks that every
  repository they set is one the workflow builds and loads. The
  old-organisation check drops the six harness files from its image
  exception; the chart defaults stay in it until the release images are
  published under `vidiko`.
