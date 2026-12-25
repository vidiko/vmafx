- **CI** Renovate finds ONNX Runtime updates again. It reads versions from the NuGet package the
  build installs; before, the lookup failed on every run
  ([ADR-3561](docs/adr/3561-ort-nuget.md),
  [test](scripts/ci/tests/test_renovate_ort_manager.py)).
