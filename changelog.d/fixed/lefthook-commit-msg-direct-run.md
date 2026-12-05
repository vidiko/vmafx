- **Hooks:** a direct `lefthook run commit-msg --no-tty FILE` (no Git hook
  shim, as a landing tool's commit message judge runs it in a fresh clone) no
  longer stops with `commit-msg needs the message file`. On Linux,
  `scripts/git-hooks/framework-hooks.sh` reads FILE from the lefthook process
  that started it (`/proc/<pid>/cmdline`, NUL-separated data, never shell
  source), accepts only the known `lefthook run` flags and exactly one file,
  resolves a relative file against lefthook's working directory and refuses a
  symlink. The same path keeps a shim installed before `rc:` working on Linux;
  on macOS and Windows a direct run still stops with the error. CI installs the
  lefthook release named by `LEFTHOOK_VERSION` in `build-config.env` (tracked
  by Renovate) in the Windows lefthook job and in Tooling Tests, whose new
  regression tests run the real lefthook.
