- Fixed Linux x86_64 and aarch64 wheel builds for `vmafx`. The
  [native build](bindings/python/pyproject.toml) now uses Python 3.12
  to install Meson and includes the model needed for scoring. The
  [release dry run](.github/workflows/release-dry-run.yml) exercises
  the release wheel matrix on pull requests that change wheel inputs.
- The Linux wheel build installs `xxd` from one pinned package version,
  the one the release dry run used, so the release builds its embedded
  models with the same tool as its rehearsal.
