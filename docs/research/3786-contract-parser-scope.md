# Research-3786: Contract parser scope

Date: 2026-12-07

Issue [#3786](https://github.com/vidiko/vmafx/issues/3786) is the follow-up to
the #3779 review. The two new contract tests caught the intended regressions,
but their parsers were deliberately broad: the header test collected every
single-quoted `.h` literal in `core/include/libvmaf/meson.build`, and the CLI
test recognized only a case label on its own line followed by a `handle_*` call
at the start of a line. Those shapes are enough for today's files and too weak
for the contracts they claim to enforce.

## Finding

- **Header scope.** Collecting every `.h` literal makes a header in a sources
  or tests list satisfy `install_headers()`. It also treats text inside a Meson
  string (for example a note containing `install_headers('ghost.h')`) as a real
  call, and it misses multiline or double-quoted
  `platform_specific_headers` entries.
- **CLI scope.** A parser that only recognizes split arms misses the valid
  inline `case ARG_X: handle_x(o); break;` form. Conversely, scanning raw lines
  treats dispatch-like text in a block comment or double-quoted string as a live
  arm, a `case`/`default` substring in an identifier trips the fail-closed
  guard, and an arm the parser cannot classify is silently dropped instead of
  failing the contract.

The tests must fail on the old parser for each case. The planted cases are the
non-install header, the string-only call, the multiline/double-quoted platform
list, the orphaned platform variable, the inline dispatch arm, block-comment
text, `case`/`default` substrings in identifiers, and dispatch text inside a
double-quoted string.

## Decision

- Tokenize the small Meson surface instead of regexing the whole file. String
  tokens are opaque; only string literals inside an `install_headers(...)` call
  are installed. `platform_specific_headers` counts only when its identifier is
  an argument of that call, and its `=`/`+=` right-hand side is read to the end
  of the statement, including multiline lists.
- Blank C/C++ comments and double-quoted string contents before dispatch
  parsing, while preserving single-quoted character labels such as `case 'x':`.
  Use a word-boundary guard for `case`/`default`, then tokenize `case`,
  `default`, `handle_*`, `break` and `return` in source order, so split and
  inline arms share one path. If a line contains a real `case` or `default`
  token but produces no recognized dispatch token, raise `ValueError` naming
  the line.
- Keep the parser in the test files. A full Meson or C++ parser would add a
  dependency and a second source of truth for files whose relevant grammar is
  intentionally tiny.

## Alternatives considered

| Alternative | Why not |
| --- | --- |
| Keep regexes and add more special cases | Each new Meson/C++ form adds another pattern; the block-comment and string cases show the approach cannot fail closed. |
| Import a Meson/C++ parser | Heavy dependency for two contract tests; would parse far more grammar than the contracts need. |
| Only assert the current file contents | Would not catch a future refactor that moves a header out of `install_headers()` or inlines a dispatch arm. |

## Verification

```bash
python -B -m unittest -v \
  core/test/test_public_header_install_contract.py \
  core/test/test_cli_dispatch_contract.py
python -I -m black --check core/test/test_public_header_install_contract.py core/test/test_cli_dispatch_contract.py
python -I -m ruff check core/test/test_public_header_install_contract.py core/test/test_cli_dispatch_contract.py
```

The suite reports `Ran 19 tests ... OK`; `black --check` and `ruff check` pass
on both files. No state delta: this hardens test-only contracts and changes no
runtime behavior.
