## ONNX Runtime tarballs verified by sha256 (2026-10-16)

- Every site installing ONNX Runtime (`dev/Containerfile`,
  `.github/workflows/go-ci.yml`, `build.yml`, `libvmaf-build-matrix.yml`, and
  `tests-and-quality-gates.yml`) declares `ORT_VERSION` and calls
  `scripts/ci/ort_nuget_install.py --package cpu|gpu`. The installer verifies
  size and SHA-256 from `scripts/ci/ort-nuget-pins.json`; no site carries an
  `ORT_SHA256` of its own (ADR-3561).
- `scripts/ci/check_ort_tarball_pins.py` refuses an unpinned version and ties
  the `tracked` Renovate anchors to the sites listed under `consumers` in the
  pin file: followers equal the anchor, held sites declare their own version.
  **On sync**: a new ORT install site uses the installer, declares a pinned
  `ORT_VERSION` and gets a `consumers` entry.
