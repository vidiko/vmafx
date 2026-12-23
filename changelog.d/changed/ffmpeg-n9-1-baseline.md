- FFmpeg builds now use `n9.1` with shared fix series `v0.8.0-rc.1`.
  The nightly refresh passes again.
  [`Containerfile.vmafx`](Containerfile.vmafx) now follows the
  [FFmpeg pin](build-config.env) on every refresh.
  Known regression: with `udu_sei=1`, `h264_nvenc` and `hevc_nvenc` can again
  write user data SEI of mostly zero bytes that a decoder cannot read. The
  shared series no longer carries the patch that dropped such SEI.
