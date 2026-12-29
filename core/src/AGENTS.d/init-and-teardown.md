---
paths:
  - core/src/picture.c
  - core/src/picture_pool.c
  - core/src/picture_pool.cpp
  - core/src/gpu_picture_pool.cpp
invariant: Failed initialization clears handles except for a picture pool retained for close retry.
area: engine
---
<!-- markdownlint-disable MD013 -->
# Out-parameter initialization and teardown ladders

## Clear failed handles and retain ownership during rollback

Initialize the output slot to NULL before calling the initializer.
An initializer of the form `int X_init(X **out, ...)` must leave
`*out == NULL` on failure, including after it has published an allocation
and freed it. Otherwise a later `vmaf_close()` can free the same storage
again. For example, `gpu_pool_destruct` clears the output of
`vmaf_gpu_picture_pool_init` in [`gpu_picture_pool.cpp`](../gpu_picture_pool.cpp).
The regression test is `core/test/test_gpu_picture_pool_uaf.c`.

The only exception is [`vmaf_picture_pool_init`](../picture_pool.h) in
`picture_pool.c` and `picture_pool.cpp`. If a release callback fails during
construction rollback, the output retains a live, close-only pool.
The caller must keep the callback cookie alive and retry
`vmaf_picture_pool_close()` on that handle. Never fetch from it or clear
the handle before close succeeds. The retry resumes at the failed slot.
`test_partial_pool_preserves_failed_release` in
`core/test/test_picture_pool_error_paths.c` checks this contract.

## Teardown owners replace the cleanup ladders (HISS-21)

`picture.c`, `picture_pool.c`, `picture_pool.cpp`, `gpu_picture_pool.cpp`,
`predict.c`, `read_json_model.c`, `mcp/mcp.c` and `interop/` hold no `goto`.
Each former label chain is now one named `static` teardown owner, or guard
clause that unwinds inline:

- `pool_destruct_partial(p, stage)` — `picture_pool.c` and `picture_pool.cpp`.
  `stage` counts completed acquisitions; guards run newest-first, so stage N
  frees what old label N freed, in old order. New resource: append one stage
  at end of enum plus one guard at **top** of helper.
- `gpu_pool_destruct` — `gpu_picture_pool.cpp`.
- `pool_return_index` / `pool_pop_slot` / `pool_attach_priv` — pool fetch.
  Only `pool_return_index` touches free list, so push-back and
  `pthread_cond_signal` of ADR-0960 stay in one place.
- `mcp_uds_listen` / `mcp_uds_publish` — `mcp/mcp.c`. Both leave
  `atomic_store(&server->uds_running, 0)` to caller, so that store stays
  last on every failure.

Rebase rule: conflict must not reintroduce early `return` between
acquisition and its owner, and must not reorder guards. Free order is
contract; `core/test/test_picture_pool_error_paths.c`,
`test_picture_pool_cpp_error_paths.c` and `test_gpu_picture_pool_partial_init.c`
pin it.

`vmaf_gpu_picture_pool_init` returns `-ENOMEM` on `malloc` failure with `*pool == nullptr`.
Never return success (`0`) or leave `*pool` un-cleared on pool struct or picture array
allocation failure. Pinned by `core/test/test_gpu_picture_pool_alloc_failure.c` (#1455).
