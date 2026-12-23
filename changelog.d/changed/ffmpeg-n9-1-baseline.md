- FFmpeg builds now use `n9.1` with shared fix series `v0.8.0-rc.1`.
  The nightly refresh passes again.
  [`Containerfile.vmafx`](Containerfile.vmafx) now follows the
  [FFmpeg pin](build-config.env) on every refresh.
  With `udu_sei=1`, `h264_nvenc` and `hevc_nvenc` no longer drop user data
  SEI of mostly zero bytes, which NVENC can write truncated.
