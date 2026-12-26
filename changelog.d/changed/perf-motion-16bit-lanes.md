- **Motion score pipelines run a 16-bit-lane fast path on AVX2 and AVX-512.** For `bpc <= 14` and
  `w >= 64` the vertical pass computes y with `vpmaddwd` on int16 lanes and the horizontal pass
  reduces the padded row the same way, falling back to the 64-bit code per row when a y leaves
  int16; outputs stay bit-exact against the scalar reference
  ([`test_motion_v2_simd.c`](core/test/test_motion_v2_simd.c),
  [`test_motion_avx512_parity.c`](core/test/test_motion_avx512_parity.c)). Ported from upstream
  Netflix/vmaf commit 300d98af79af (upstream-watcher issue #3850).
