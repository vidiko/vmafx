---
paths:
  - core/test/test_cuda_*.c
  - core/test/test_gpu_*.c
  - core/test/test_gpu_*.cpp
  - core/test/test_hip_*.c
  - core/test/test_metal_*.c
  - core/test/test_metal_*.cpp
  - core/test/test_sycl_*.c
  - core/test/test_sycl_*.cpp
invariant: GPU tests must skip gracefully when no device present; GPU-only extractors get smoke gate, not parity gate.
---
<!-- markdownlint-disable MD013 -->
# GPU test skip guards, smoke gates, and dispatch runtime

- **Skip only when runtime or device is missing.** Any test calling
  `vmaf_cuda_state_init`, `vmaf_hip_state_init`,
  `vmaf_metal_state_init`, or equivalent GPU-init helpers must check
  return value and state pointer before using GPU. Reference:
  [`test_cuda_pic_preallocation.c`](../test_cuda_pic_preallocation.c);
  its `cuda_unavailable(err)` accepts `-ENOSYS` and `-ENODEV` only.
  - Skip: unavailable error + null state -> release what was acquired,
    set `mu_skipped`, print reason to stderr, `return NULL`.
  - Fail via `mu_assert`: any other error (`-ENOMEM`, `-EIO`), success
    with null state, error that leaves live state. Holds on CPU-only
    runners too.
  - HIP, SYCL, Metal, Vulkan: use documented "unavailable" result of
    that backend (Metal returns `-ENODEV` on macOS Intel runners).
  - **Rebase-sensitive**: new GPU test without this check will SIGSEGV
    on CPU-only CI runners.
- **GPU-only extractors get smoke gate, not parity gate.** When CUDA
  / HIP / SYCL feature extractor has no CPU twin emitting same
  feature name (e.g. `speed_chroma_cuda`, `speed_temporal_cuda` —
  emit `Speed_*_feature_*_score`, no CPU producer), CPU-vs-GPU parity
  assertion is wrong tool. Gate is smoke test: register extractor,
  run multi-frame fixture, assert finite scores at frame index 1.
  Catches high-impact failure modes (NaN/Inf drift from kernel grid
  changes or covariance-matrix degenerate cases) without inventing
  redundant CPU reference. See `test_cuda_speed_chroma_smoke.c` /
  `test_cuda_speed_temporal_smoke.c` (ADR-0956). Fixture sizing
  matters here: speed kernels need 640x360+ to admit non-singular
  covariance matrix in ADR-0567 host-side eigendecomp path.
  **Rebase-sensitive**: do not "fix" smoke test by adding fake CPU
  twin — ADR-0956 alternatives table documents why.
- **GPU dispatch-runtime test mutates process env.**
  [`test_gpu_dispatch_runtime.c`](../test_gpu_dispatch_runtime.c) calls
  `setenv()` on `VMAFX_TEST_DISPATCH_RUNTIME_*` keys + real
  `VMAF_CUDA_DISPATCH` to exercise once-snapshot semantics. Snapshot
  table is process-wide singleton (ADR-0488) so first
  `vmaf_gpu_dispatch_env_get(key)` call wins permanently — tests must
  pre-set env BEFORE first selector call. Test executable is
  fork-local (no upstream coupling); namespaced `VMAFX_TEST_*` keys
  prevent collisions with production `VMAF_*_DISPATCH` variables. See
  [ADR-0954](../../../docs/adr/0954-gpu-runtime-coverage-test.md).
