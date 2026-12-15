- **Merge-base Windows C syntax gate (`windows-c-syntax-new` and `windows-c-syntax-new-push`).**
  [`scripts/ci/check_windows_c_syntax_new.py`](scripts/ci/check_windows_c_syntax_new.py) compiles changed Windows-gated `core/**/*.c`
  sources (`_WIN32` tokens or `host_machine.system() == 'windows'` blocks in `meson.build`)
  against `x86_64-windows-gnu` with pinned `zig cc` (`ziglang==0.17.1`, `-Wall -Wextra`, in the C mode `core/meson.build` selects)
  and refuses diagnostics absent from the merge-base copy.
