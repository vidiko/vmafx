---
paths:
  - core/src/picture.c
  - core/src/picture_pool.c
  - core/src/picture_pool.cpp
  - core/src/gpu_picture_pool.cpp
  - core/src/conversion_context.c
invariant: Failed initialization clears handles except for a picture pool retained for close retry.
area: engine
---
<!-- markdownlint-disable MD013 -->
# Out-parameter initialization and teardown ladders

## Clear failed handles and retain ownership during rollback

Initialize output slot to NULL before calling initializer.
Initializer of form `int X_init(X **out, ...)` must leave
`*out == NULL` on failure, including after it has published allocation
and freed it. Otherwise later `vmaf_close()` can free same storage
again. For example, `gpu_pool_destruct` clears output of
`vmaf_gpu_picture_pool_init` in [`gpu_picture_pool.cpp`](../gpu_picture_pool.cpp).
Regression test is `core/test/test_gpu_picture_pool_uaf.c`.

Only exception is [`vmaf_picture_pool_init`](../picture_pool.h) in
`picture_pool.c` and `picture_pool.cpp`. If release callback fails during
construction rollback, output retains live, close-only pool.
Caller must keep callback cookie alive and retry
`vmaf_picture_pool_close()` on that handle. Never fetch from it or clear
handle before close succeeds. Retry resumes at failed slot.
`test_partial_pool_preserves_failed_release` in
`core/test/test_picture_pool_error_paths.c` checks this contract.

`vmaf_picture_pool_close` has two steps. `pool_drain` sets `closing` before
it waits, wakes blocked fetchers (they return `-EIO`), and waits until every
slot is back and `waiters` is 0. `pool_release_slots` runs release callbacks
without lock. Keep order: fetcher inside `pthread_cond_wait` still
needs lock that close destroys. Every wake is `pthread_cond_broadcast`,
because fetchers and closer share one condition.
`test_close_wakes_blocked_fetcher` in same file checks it.

`vmaf_conversion_state_restore` and `vmaf_conversion_state_close` in
[`conversion_context.c`](../conversion_context.c) clear converter handle
only after its close succeeds. Kept handle is marked rejected and is never
used to convert. `core/test/test_conversion_context_close.c` checks it.

## Teardown owners replace cleanup ladders (HISS-21)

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
  `pthread_cond_broadcast` of ADR-0960 stay in one place.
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
