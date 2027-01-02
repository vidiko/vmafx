## Retrying rejected frame pairs (2026-12-28)

When updating the frame reader in `core/src/libvmaf.c`, keep the point where
it accepts an index in sync with `vmafx_submit()` in `core/src/vmafx/submit.c`.
A validation failure must leave the index and geometry available for a retry.
An extractor error after acceptance still consumes the index.

Keep the conversion state for earlier frames. A rejected pair must release
only the converters it created. Run `test_vmafx_frame_input`,
`test_validate_pic_params_bpc` and `test_read_pictures_convert` after merging
changes to either path.

Three more rules hold since 2027-01-01. Closing a picture pool waits until
every blocked `fetch` has returned `-EIO` (`core/src/picture_pool.c` and its
C++ twin). A converter whose close fails keeps its handle. The next
conversion, a colour change or teardown closes it; a pair that needs no
conversion does not. A backend fallback replaces all pending extractors or
none. `test_picture_pool_error_paths`, `test_conversion_context_close` and
`test_feature_backend_twin` cover them.
