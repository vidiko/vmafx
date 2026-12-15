- **Advisory Windows C syntax check.** The `windows-c-syntax-new` and
  `windows-c-syntax-new-push` hooks run the
  [checker](scripts/ci/check_windows_c_syntax_new.py) on changed `core/**/*.c`
  sources with `_WIN32` tokens or Windows-only targets in `meson.build`.
  It runs `zig cc` (`ziglang==0.17.1`) for `x86_64-windows-gnu` with
  `-Wall -Wextra` in the C mode selected by `core/meson.build` and reports
  diagnostics absent from the merge-base copy. `--strict` exits 1 on new
  findings. Windows CI remains blocking. Issue 3854 will make the local
  check blocking when Meson introspection replaces the current reader.
