- **`vmafx-tune-go sidecar` keeps the ONNX model for the whole command.**
  The model session used to keep a 30 s load context that ended when setup
  finished, so every later prediction fell back to the analytical curve. It
  now lives on the command context, and the 30 s load timeout is gone.
