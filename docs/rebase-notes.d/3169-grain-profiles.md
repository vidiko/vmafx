## Grain tuning profiles (#3171, #3176) (2026-12-14)

`r299/grain-profiles`, no ADR: #3171/#3176 mandate ffmpeg's `-tune grain` argv for
libx265/libx264, so no design alternative exists. Keep every encode boundary parsing
`ADAPTER@VARIANT` **once** into a base adapter plus `variant_codec_args`: bisect,
compare CRF sweeps, corpus, ladder, per-shot merges, fast, prefilter, predict, and
codec-string probes. `EncodeRequest.variant_codec_args` stays the last dataclass
field so positional callers keep their order. Runtime forks (e.g.
`libsvtav1@svt-av1-hdr`) carry no argv and must be rejected where only one global
`--ffmpeg-bin` exists; compare continues to bind them per token. Go
`encoder.New` resolves the base encoder directly (no recursion) and `tunedEncoder.Name()`
returns the base codec name, never the registry token.
