- **The Homebrew formula now describes the build it makes.** Its description claims GPU backends only when
  the formula builds one, its licence lists every SPDX licence (EUPL-1.2 included) and marks only the
  remainder as not representable, and its test needs the exact version instead of a substring match.
  See the [distribution tests](scripts/release/tests/test_distribution.py).
