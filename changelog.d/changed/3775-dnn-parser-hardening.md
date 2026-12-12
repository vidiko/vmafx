- **DNN sidecar and verifier hardening:** add the registry-at-cap acceptance
  test, bound the string and number array-element parsers at the document end,
  loop the verifier test writer over partial writes, and document the
  pass-through `errno` values from the verifier's OS calls (#3775).
