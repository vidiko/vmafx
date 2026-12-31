## Dev image Intel oneAPI lock (2026-12-17)

On `fix/dev-container-oneapi-lock`, keep the signer check in
`scripts/ci/install-intel-oneapi.sh --mode=repo`
and the cached install in `dev/Containerfile`. Apply exact preferences
before the wildcard refusals and verify every installed toolkit package.
Refresh `dev/scripts/intel-oneapi.lock` and the dependency fixture in
`scripts/ci/tests/intel-oneapi-depends.txt` together. The release image
and the Intel GPU drivers have separate pins. The regression test is
`scripts/ci/tests/test_intel_oneapi_lock.py`.
