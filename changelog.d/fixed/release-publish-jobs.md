- The [Homebrew release job](.github/workflows/supply-chain.yml) installs
  PyYAML before generating the tap formula.
- The [SYCL compiler wrapper](core/src/sycl/run_captured.py) allows up to
  20 minutes for the node image build to compile the scratch check for
  all 19 device targets on a busy runner.
