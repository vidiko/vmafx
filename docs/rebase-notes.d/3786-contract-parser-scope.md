## Contract parser scope (#3786) (2026-12-07)

`r242/3786-contract-parsers`, no ADR (test-only hardening). The header contract
must keep reading only `install_headers()` string literals plus a
`platform_specific_headers` variable actually passed to that call; a header in
a sources/tests list or a Meson string that looks like a call is not installed.
The CLI contract must keep ignoring comments and splicing both split and inline
`case ARG_X: handle_x(o); break;` arms, and must raise on a switch line it cannot
classify. Reverting either parser to a whole-file regex makes the planted tests
in `core/test/test_public_header_install_contract.py` and
`core/test/test_cli_dispatch_contract.py` fail.
