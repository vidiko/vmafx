- **Ubuntu and Fedora setup:** shfmt is downloaded for the machine's architecture
  (`amd64`, `arm64`, `arm` or `386`) and its pinned SHA-256 is checked before
  installation, so the setup no longer assumes x86-64 (issue 3101).
  See [`test_shfmt_setup_pin.py`](scripts/ci/tests/test_shfmt_setup_pin.py).
