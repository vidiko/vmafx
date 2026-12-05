- **LLVM tests pin refresh aborts and fallback only on archive package errors.**
  Fallback covers a missing package or failed archive install.
  `test_refresh_check_rejects_a_fallback_on_refresh_failure` and
  `test_fallback_check_rejects_unguarded_archive_steps` reject planted mutants.
  The hosted runner note now points to `scripts/ci/install-llvm.sh`.
