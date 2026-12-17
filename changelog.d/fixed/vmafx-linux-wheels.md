- Fixed Linux x86_64 and aarch64 wheel builds for `vmafx`. The
  [native build](bindings/python/pyproject.toml) now uses Python 3.12
  to install Meson and includes the model needed for scoring. The
  [release dry run](.github/workflows/release-dry-run.yml) exercises
  the release wheel matrix on pull requests that change wheel inputs.
