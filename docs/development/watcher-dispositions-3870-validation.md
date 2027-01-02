# PR #3870 disposition validation

The four requested ADM executables passed on Windows on 2026-12-18.
**AVX-512 runtime coverage remains unverified:** this host lacks AVX-512,
and those paths returned without running. These results do not establish
that the upstream performance optimizations were taken.

## Revision and toolchain

- Source: `3004f9da67f7327591ef44cad811033a5091eb86`, with only watcher
  regression tests, documentation and a changelog fragment added locally.
- Native Windows x86-64; MSYS2 UCRT64 GCC/G++ 16.2.0; Meson 1.12.1.
- CPU-only static release build; assembly enabled; no numerical source changes.
- Four inherited `-Wtype-limits` warnings in `core/src/model.c` at lines 268,
  373, 619 and 702. The focused build succeeded, but was not warning-clean.

## Reproducer

From PowerShell, with the Python/Meson scripts and UCRT64 compiler in `PATH`:

```powershell
$env:CC='gcc'; $env:CXX='g++'
$env:PKG_CONFIG='C:\msys64\ucrt64\bin\pkg-config.exe'
meson setup .workingdir/build-adm core --backend=ninja --buildtype=release --default-library=static -Db_lto=false -Denable_cuda=false -Denable_sycl=false -Denable_hip=false -Denable_metal=disabled -Denable_zimg=false -Denable_docs=false -Denable_tools=true
ninja -C .workingdir/build-adm -j4 test/test_adm_angle_flag.exe test/test_integer_adm_dwt16_range.exe test/test_adm_dwt2_x86.exe test/test_integer_adm_simd.exe
python scripts/ci/run_meson_test.py -- -C .workingdir/build-adm --no-rebuild --num-processes 1 --print-errorlogs test_adm_angle_flag test_integer_adm_dwt16_range test_adm_dwt2_x86 test_integer_adm_simd
```

`enable_tools=true` is necessary at this revision: configuring tests with tools
disabled fails at `core/test/meson.build:9991` because `vmaf` is undefined.
Zimg and device backends were disabled because this replay targets CPU ADM.

## Command output

```text
1/4 fast - libvmaf:test_adm_angle_flag          OK              0.19s
2/4 fast - libvmaf:test_integer_adm_dwt16_range OK              0.30s
3/4 fast+simd - libvmaf:test_integer_adm_simd   OK              1.40s
4/4 fast+simd - libvmaf:test_adm_dwt2_x86       OK              0.17s

Ok:                4
Fail:              0
```

`test_integer_adm_simd` reports `skipping: CPU lacks AVX-512` for the two
scalar-kernel comparisons, decouple guard band and gain comparison. The
AVX-512 DWT test also returns early on this host. The successful executable
statuses must not be described as full AVX-512 validation.

The watcher regression command is `python -m pytest -q
scripts/upstream-watcher/tests/test_check_netflix_unported.py`:

- 2026-12-18, Windows, the revision above plus the local tests: 19 passed. That
  suite checked two performance caveats.
- 2026-12-31, Linux, after merging `master`: 18 passed. `master` has since taken
  the `0fd3081cb0a7` speed-up, so one caveat (`1cdb171abf13`) is left. This run
  covers the eleven ledger rows as they stand now, malformed-ledger refusals and
  pin/range boundary cases.
