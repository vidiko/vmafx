## FFmpeg n9.1 and shared fix series v0.8.0-rc.2 (2026-12-17)

- Keep the five pins in `build-config.env` together. FFmpeg `n9.1` names
  `74e4393595cf2b5857f0da925c4e0dd74ea306e5`. The matching release of
  `vidiko/ffmpeg-patches` is `v0.8.0-rc.2`. Its 44 patches apply before
  the four local patches. The matching base restores the nightly refresh.
- Keep `Containerfile.vmafx` in `MIRRORS` so its default follows the pin.
  After resolving conflicts, run
  `python3 scripts/ci/ffmpeg_patch_stack.py --refresh`, then repeat with
  `--check`. The shared series now carries
  `-qpfile` as `0042` and loopback hardware decoding as `0043`.
- Keep the release certificate in
  `scripts/ci/testdata/ffmpeg-fix-series-release-cert.pem` with the series
  pin. `scripts/ci/test_ffmpeg_series_pin.py` checks the cosign identity against its
  subject alternative name ([ADR-3143](adr/3143-ffmpeg-shared-fix-series.md)).
