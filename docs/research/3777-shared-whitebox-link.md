# Research-3777: Shared-only white-box link

Date: 2026-12-07

Issue [#3777](https://github.com/vidiko/vmafx/issues/3777) reports that
`fuzz_json_model` fails to link in a `-Ddefault_library=shared` build:
`vmaf_test_link` points at `libvmaf.so` and `libvmafx.so`, which hide the
engine-internal symbols the white-box harness calls. The maintainer approved
option 1 in the issue: keep a private static archive for test and fuzz targets
in shared-only builds and add a configure-and-link CI leg.

## Finding

`libvmafx` is a `library()` target. In a shared-only configuration Meson still
records its objects, so a second, uninstalled `static_library` can reuse them
without recompiling the engine. The public compat layer already has
`libvmaf_compat_sources`; a second static archive can reuse that source list and
carry `libvmafx_test.a` as a link dependency.

The archive must not be installed and must stay `build_by_default : false`.
Only targets that link `vmaf_test_link` build it: a shared build with tests
compiles one extra compat archive, while a build without tests does not build
it at all. The engine objects are reused, so the engine is not compiled twice.

## Decision

- `libvmafx_test_static` = `static_library('vmafx_test',
  objects : libvmafx.extract_all_objects(recursive : true), ...)`.
- `libvmaf_test_static` = `static_library('vmaf_test',
  libvmaf_compat_sources, link_with : libvmafx_test_static, ...)`.
- `vmaf_test_link` uses `[libvmaf_test_static]` when
  `default_library=shared`; static and both configurations keep the existing
  `[libvmaf_static_lib]`.
- A `Shared-only white-box link` job in
  `.github/workflows/libvmaf-build-matrix.yml` configures with
  `-Ddefault_library=shared` on pull requests and links `fuzz_json_model`,
  `fuzz_dnn_sidecar`, `test_dnn_session_api`, `test_ep_fp16` and
  `test_ort_internals`.

No ADR: this restores the existing test-link contract for a configuration the
project already supports; it adds no new public surface.

## Verification

```bash
CC=clang CXX=clang++ meson setup build-shared core --buildtype=debug \
  -Ddefault_library=shared -Dfuzz=true -Denable_float=true \
  -Denable_cuda=false -Denable_sycl=false -Denable_metal=disabled \
  -Denable_hip=false -Denable_dnn=disabled
ninja -C build-shared test/test_model_collection_score_repeat
python3 scripts/ci/run_meson_test.py -- -C build-shared test_model_collection_score_repeat
```

On Windows/MinGW the shared-only build produced `src/libvmafx_test.a`,
`src/libvmaf_test.a` and linked `test_model_collection_score_repeat.exe`; the
test passes (2/2). `test_model`, `test_model_collection_api`, `test_vmafx_score`
and `test_cli_parse` also pass in the same build. `test_public_api_score` fails
its pre-existing Windows temp-path setup, not a link or model lookup.
