<!-- markdownlint-disable MD013 MD046 MD060 -->
# Metric and model chooser

One row per question: which metric and model answer it, and which pitfall to
watch. The [feature index](../metrics/features.md) is the full per-extractor
reference; the [concept guide](concepts.md) explains why each pitfall bends
the number; the [glossary](glossary.md) defines every term.

Per-backend cost numbers are deliberately not listed here yet — the RC8
measurements are still landing; when they do, this table gains a cost column
per backend rather than guesses.

| Question | Metric | Model | Watch out for |
|---|---|---|---|
| How does my encode look to a living-room viewer? | `vmaf` | `vmaf_v1.0.16_3d0h` (the fork default) | Upstream compares with `vmaf_v0.6.1` — pin the model or scores are not comparable ([default model](glossary.md#default-model)) |
| Does my number match a Netflix/AOM published run? | `vmaf` | `vmaf_v0.6.1` or `--aom_ctc` / `--nflx_ctc` | The CTC presets pin the whole feature set, not just the model ([CTC](glossary.md#ctc)) |
| Did my encoder add sharpening or other fake gains? | `vmaf` | `vmaf_v0.6.1neg` | NEG exists on the v0.6.1 family only; compare NEG against NEG ([NEG](glossary.md#neg)) |
| Phone screen quality | `vmaf` | `vmaf_v1.0.16_5d0h`, or `version=vmaf_v0.6.1:enable_transform=true` | The transform changes the output curve, not the features ([phone model](glossary.md#phone-model)) |
| 4K content | `vmaf` | `vmaf_v1.0.16_1d5h_2160` or `vmaf_4k_v0.6.1` | The 4K v1 3H variant reports on a [0, 110] range — not comparable with [0, 100] models |
| High-frame-rate content | `vmaf` | the `_hfr` variants | Same SVR weights as the regular models; only `feature_opts_dicts` differs, using a 5-frame moving-average motion window |
| HDR content | `pu21_psnr`, `pu21_ssim`, `vmaf` | `hdr_vmaf_v1.1.8*` for `vmaf` (the CLI picks it when both inputs are flagged PQ); none for the adapters | `pu21` assumes full range while `delta_e_itp` defaults to limited — pass `delta_e_itp=range=full` when pairing them; convert HLG to PQ first ([HDR](glossary.md#hdr)) |
| HDR colour errors | `delta_e_itp` | (feature) | Requires PQ input — convert HLG to PQ first; defaults to PQ, BT.2020 NCL, limited range, and takes `transfer`, `matrix` and `range` options (no `hdr` option) ([range](glossary.md#range)); `ciede` is fixed BT.709 and not an HDR metric |
| SDR/BT.709 colour errors | `ciede` | (feature) | Fixed BT.709 conversion — do not use it for PQ/HLG HDR |
| Banding / contouring | `cambi` | (feature) | CAMBI measures at 10-bit internally; 8-bit input is converted first |
| Chroma damage | `ciede` (reports `ciede2000`), `delta_e_itp` | (features) | Luma-only metrics (`psnr_y`, `ssim`, `vmaf_v0.6.1*`) do not see chroma subsampling damage; the fork default `vmaf_v1.0.16*` reads `speed_chroma`; `psnr` also reports `psnr_cb`/`psnr_cr` ([chroma subsampling](glossary.md#chroma-subsampling)) |
| Structural similarity, tuned for humans | `float_ssim`, `float_ms_ssim` | (features) | `float_ssim` applies the empirical downsampling step; the fixed-point `ssim` runs at full resolution and FFmpeg's filter does not use the step — numbers differ by design |
| Detail retention | `adm` (or `float_adm`) | (feature) | `adm` is the fixed-point feature the shipped models read |
| Fidelity / information preserved | `vif` (or `float_vif`) | (feature) | Scores per pyramid scale; models read the four scale outputs |
| No reference available | `brisque`, `niqe` | (features) | Opinion-aware (BRISQUE) vs opinion-unaware (NIQE); both SDR-luma-trained ([SDR](glossary.md#sdr)) |
| Still image / single frame | `vmaf` | `vmaf_v0.6.1still` | Motion is forced to 0 — use it only for genuinely still content ([motion](glossary.md#motion)) |
| How sure is the number? | `vmaf` + interval | `vmaf_b_v0.6.3` | Bootstrap model carries a 95% interval ([confidence interval](glossary.md#confidence-interval)) |
| Which encode hurts the worst moments? | `vmaf` pooled by `min` or `perc5` | any | Percentile pooling is a C API / Python `run_vmaf.py --pool` / FFmpeg `pool` option; the `vmaf` CLI has no `--pool` report flag ([pooling](glossary.md#pooling)) |
| Did temporal activity change? | `motion` | (feature) | `motion` reads the **reference** stream only, so it measures temporal activity in the source, not the distorted stream |
| Temporal artifacts (flicker, pumping) | per-frame `vmaf` or `float_ssim` scores | `vmaf` needs a pinned model; `float_ssim` needs none | No bundled feature isolates distorted-stream flicker: `tad` is a same-frame absolute difference, `float_moment` keeps no state between frames, and `y_funque_plus`'s temporal part reads only the reference |
| Learned / AI-assisted quality signals | ONNX tiny-AI extractors (`lpips`, `dists_sq`, `fastdvdnet_pre`, `mobilesal`, `transnet_v2`) | (features) | ONNX Runtime based; some are smoke-status, check each page first. `ssimulacra2` is a built-in C/SIMD/GPU extractor with no ONNX dependency |

## Reading the answer

- **One question, one metric.** Stacking metrics answers nothing extra; pick
  the row that matches the decision you are making.
- **Pin the model.** Two runs are comparable only when the model, its
  generation and the viewing condition match — this is the most common
  wrong-number source ([concepts](concepts.md)).
- **Report the pooling method.** `mean` and `harmonic_mean` on the same pair
  differ; the report carries both, say which one you quoted.
