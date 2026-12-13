- **`vmafx-tune-go sidecar` keeps the ONNX model for the whole command.**
  The model session used to keep a 30 s load context that ended when setup
  finished, so every later prediction fell back to the analytical curve. It
  now lives on the command context, and the 30 s load timeout is gone.
  A fit saved by `sidecar --model` before this fix learned its correction
  against the analytical curve, and the default `predictor_v1` namespace
  still loads it. Pass a new `--predictor-version` (for example
  `predictor_v2`) on the first run after upgrading so the load discards that
  fit and starts cold. Runs without `--model` need no reset.
