- **CI:** A pull request of this repository that adds or changes a
  [C test target](core/test/meson.build) now also builds it with CUDA and SYCL
  before it enters the merge queue. A
  [source check](scripts/ci/tests/test_picture_layout_link.py) refuses a test
  that mixes two layouts of the same picture structure.
