- **Build:** NVTX builds take the include directory from the CUDA toolkit whose
  `nvcc` is on `PATH`, instead of hardcoding `/usr/local/cuda/include` for both
  NVTX consumers. Meson's `dependency('cuda')` must find a toolkit too, so set
  `CUDA_PATH` when it is not in a conventional place; `CUDA_PATH` alone is not
  enough. The Ubuntu CUDA build-matrix leg now installs the pinned `cuda-nvtx`
  package and configures `-Denable_nvtx=true` (issue 3091).
  See [`test_nvtx_include_single_source.py`](scripts/ci/tests/test_nvtx_include_single_source.py).
