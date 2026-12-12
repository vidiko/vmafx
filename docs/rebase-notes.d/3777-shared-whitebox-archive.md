## Shared-only white-box archives (#3777) (2026-12-07)

`r241/3777-shared-archive`, no ADR (build fix). Fork-only: in a
`-Ddefault_library=shared` build `core/src/meson.build` must keep
`libvmafx_test.a` and `libvmaf_test.a` as uninstalled, non-default static
archives and `vmaf_test_link` must point at them. Reverting either line makes
`fuzz_json_model` and the DNN white-box tests link only the shared libraries
again. The `Shared-only white-box link` job in
`.github/workflows/libvmaf-build-matrix.yml` guards the configure-and-link path
on pull requests.
