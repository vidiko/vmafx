---
paths:
  - scripts/ci/test_e2e_runtime_contract.py
  - scripts/ci/test_ffmpeg_patch_workflow_contract.py
  - .github/workflows/ffmpeg-integration.yml
  - .github/workflows/ffmpeg-patch-stack.yml
  - ffmpeg-patches/series.txt
  - Dockerfile
  - Dockerfile.ffmpeg
  - dev/Containerfile
  - docker/Dockerfile.node
  - scripts/ci/tests/test_ci_impact.py
invariant: FFmpeg builds configure with --fatal-warnings; every warning gate fails closed on a broken scan; exact git apply.
---
# FFmpeg diagnostics are fail-closed

Every build-log warning gate calls
`scripts/ci/check-ffmpeg-build-warnings.sh`, which returns 0 for a clean log,
1 for warnings and 2 for a scan error; a missing log, a missing or empty
patched-file list and a failed filter all return 2, never 0 (issue 3361). The
two `ffmpeg-integration.yml` gates, `Dockerfile.ffmpeg`, the
`ffmpeg-patch-stack.yml` filter gate and the non-MSVC leg of
`ffmpeg-patches/test/build-and-run.sh` call it without a filter. The three
patched-file builders (root `Dockerfile`, `dev/Containerfile`,
`docker/Dockerfile.node`) pass the derived `/tmp/ffmpeg-patched-files.txt`.
`scripts/ci/tests/test_check_ffmpeg_build_warnings.py` replays the scanner on
clean, warning, missing-log, empty-log, filtered and broken-filter logs;
`test_ffmpeg_patch_workflow_contract.py` pins every call site.
Every FFmpeg build in `workflows/ffmpeg-integration.yml` configures with
`--fatal-warnings`, captures complete compiler log, and fails on GCC,
Clang, or NVCC warning diagnostics. build compiles all test programs and
runs every generated, sample-independent FATE target under same log gate,
so test translation units share warning-clean contract with production
objects. Capture `make -s fate-list` first and select only `fate-*` lines:
pristine tree sometimes emits generated-makefile status line. Release checkouts
use `scripts/ci/checkout-annotated-tag.sh`; direct shallow clones warn on
annotated FFmpeg tag. ordinary GCC/macOS matrix deliberately
avoids fork series to test stock FFmpeg surfaces against libvmaf, but
applies shared FFmpeg fix series alone (`scripts/ci/ffmpeg-shared-series.sh`,
ADR-3143) to harden pinned upstream source. SYCL lane applies shared series,
then replays complete fork series. Both paths require exact `git apply`; never
restore fuzz-capable `patch -p1` fallback or quiet compiler output.

`workflows/ffmpeg-patch-stack.yml` job `filter` = only gcc build of fork
series' own C code (vmafx filters, CLI glue). Same gate: configure
`--fatal-warnings`, tee make output to build log, then call the shared scanner
(issue 2477).
`--fatal-warnings`, tee make output to build log, fail on shared warning
pattern (issue 2477). Only grep exit 1 passes (`|| [[ $? -eq 1 ]]`, same form
as `ffmpeg-patches/test/build-and-run.sh`); exit 2 or unreadable log fails
step. `scripts/ci/test_ffmpeg_patch_workflow_contract.py` checks all parts and
runs gate on sample build logs.
