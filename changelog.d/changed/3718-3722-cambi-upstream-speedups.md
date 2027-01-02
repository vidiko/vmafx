- `cambi` skips the top-K selection on scales where few c-values are non-zero,
  and checks the sample range of high-bit-depth pictures once per row. Both are
  ports of Netflix/vmaf commits `99706fcd8b93` and `8cbb4ade1ff6`. The sum runs
  in another order on such scales, so a score can change in its last digits.
  The Rust and Metal twins pool the same way; see [the CAMBI page](docs/metrics/cambi.md).
