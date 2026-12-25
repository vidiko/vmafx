## Release hardening flags live in one native file (2026-11-28)

Fork-only (upstream Netflix/vmaf has no `core/native/`, no release image
recipes and no bundle script). The documented release hardening flags
(`-D_FORTIFY_SOURCE=3`, `-fstack-protector-strong`, `-Wl,-z,relro,-z,now`)
are defined once in `core/native/release-hardening.ini` and applied only by
release paths, which pass `--native-file core/native/release-hardening.ini`
to `meson setup`; PIE comes from `pie : true` on the `executable('vmaf')`
target in `core/tools/meson.build`, which Meson reads before `b_pie`:

- `scripts/release/build-native-release-artifacts.sh` (bundle),
- `Dockerfile.go-server` (server image),
- `docker/Dockerfile.production`, `.node`, `.controller`, `.production-gpu`
  (two builders), `.tester` (four legs),
- `scripts/ci/build-oneapi-libvmaf.sh` (icx),
- `scripts/ci/build-wheel-libvmafx.py` (Linux only).

- **On sync**: when a release recipe moves its `meson setup`, keep the
  `--native-file` argument — `scripts/release/check_release_hardening.py`
  (the supply-chain step beside the glibc-floor check) fails a bundle whose
  artifacts lack PIE/full-RELRO/stack-protector/fortify, so a lost
  `--native-file` fails the release at verify time, not at runtime. Do not
  move PIE into the native file's link arguments: a `-pie` there lands after
  Meson's own `-shared` on every shared-library link, where GCC links an
  executable; and do not replace the target-level `pie : true` with
  `b_pie`: Meson's nvcc wrapper raises `EnvironmentException` for PIE,
  which breaks the CUDA release legs.
- The image recovery overlays in `.github/workflows/docker-publish-*.yml`
  take the native file with the recipe, because an older tag does not carry
  it (`scripts/release/tests/test-docker-publish-source-binding.sh`).
- The SYCL feature units' `icpx` custom targets (`sycl_common_args`) do not
  get the native file's compile flags.
- The published images stage `build/tools/vmaf` with
  `patchelf --remove-rpath` (the build-tree RUNPATH `$ORIGIN/../src`
  resolves nothing under `/usr/local/bin`; resolution goes through
  `LD_LIBRARY_PATH=/usr/local/lib` or `ldconfig`, as before). The tester
  image keeps its build-tree layout on purpose
  (`/opt/vmafx/build/src` is in its `LD_LIBRARY_PATH`).
- `patchelf` was added to the builder stages' apt lists; do not remove it.
- Development and CI test builds do not pass the native file, so their
  generated code stays byte-identical to before; the PIE setting is the one
  exception, because it sits on the `vmaf` executable target and applies in
  every build type. Keep it that way so golden/twin comparisons measure the
  code, not the flags.
