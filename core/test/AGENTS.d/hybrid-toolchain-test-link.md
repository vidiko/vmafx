---
paths:
  - core/test/meson.build
  - core/test/test_win32_pthread_shim_contract.py
  - scripts/ci/tests/test_picture_layout_link.py
  - scripts/ci/tests/test_ci_tier.py
invariant: With SYCL on, tests link as C++ via test_link_kwargs; one VmafPicturePrivate layout per test.
---
<!-- markdownlint-disable MD013 -->
# Test executables link as C++ when SYCL is on (ADR-3357)

- `core/test/meson.build` defines `test_link_kwargs = is_sycl_enabled ?
  {'link_language' : 'cpp'} : {}` at top. Every `executable()` there not
  setting `link_language` itself passes `kwargs : test_link_kwargs`.
- Why: `sycl_dependency` carries `-fsycl` + AOT target flags in link arguments
  (ADR-1099, ADR-1360); only icpx driver accepts them. `CC=gcc CXX=icpx` (dev
  container, `Containerfile.vmafx`, ADR-3357): C-only test linked by GCC fails,
  `unrecognized command-line option '-fsycl'`.
- On rebase: every executable master added since needs kwargs too; test setting
  `link_language` keeps own value.

## One `VmafPicturePrivate` layout per test

- `HAVE_CUDA`, `HAVE_SYCL` add members. libvmafx built with them,
  `test_picture_lib` without.
- Test takes `libvmafx.extract_objects(...)` and links `test_picture_lib` ->
  also extract `picture.c`. Else host picture reads as device memory, GPU
  builds only.
- Gate: `scripts/ci/tests/test_picture_layout_link.py`. `core/test/meson.build`
  in `full_paths` (`.github/ci-tier.json`) -> GPU builds run on own pulls.
