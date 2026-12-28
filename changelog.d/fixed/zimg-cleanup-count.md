- **Windows CI:** The [zimg cleanup test](scripts/ci/tests/test_setup_zimg_windows.py)
  now counts processes that disappear during its final scan. This prevents
  a false failure when it checks the limit of 64 missing processes.
