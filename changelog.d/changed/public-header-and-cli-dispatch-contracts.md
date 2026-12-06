- **Contract tests guard public header installation and CLI option routing.**
  `core/test/test_public_header_install_contract.py` refuses any top-level
  header in `core/include/libvmaf/` that `install_headers()` misses without a
  documented exemption, and `core/test/test_cli_dispatch_contract.py` refuses
  any `handle_*` `case` label in `core/tools/cli_parse.cpp` that
  `process_single_cli_opt()` never routes; each rejects a planted mutant.
