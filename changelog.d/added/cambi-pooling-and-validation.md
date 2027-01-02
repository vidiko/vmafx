- **CAMBI skips top-k selection on mostly-zero frames (Netflix/vmaf 8cbb4ade1ff6).**
  When every c-value of a scale is non-negative and at most `topk` of them are
  non-zero (little or no banding), the pooled score is the plain sum of the
  array divided by `topk * n`; `cambi_score()` now computes it in one
  vectorizable pass with eight independent accumulators and falls back to the
  quick-select path otherwise. The summation order differs from quick-select's
  partition order, which can change the last bits of the score. The Rust
  `cambi_rust` twin mirrors the fast path statement by statement (ADR-1713);
  on the fixed-array test shared by
  [test_cambi_pooling.c](core/test/test_cambi_pooling.c) and the Rust test
  both sides return exactly 1.6875.
- **CAMBI validates 10-bit input with one max per row (Netflix/vmaf
  99706fcd8b93).** `validate_image_hbd()` replaced the per-pixel rejection
  branch with a per-row maximum checked once per row; error behaviour is
  unchanged (`-EINVAL`, same log message), the failure is detected at the end
  of the offending row instead of at the pixel.
