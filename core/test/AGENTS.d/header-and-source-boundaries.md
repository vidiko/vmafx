---
paths:
  - core/test/test_dict.cpp
  - core/test/test_feature.cpp
  - core/test/test_flush_context_ordering.c
  - core/test/test_luminance_tools.cpp
  - core/test/test_bootstrap_name_contract.py
  - core/test/test_public_header_install_contract.py
  - core/test/test_cli_dispatch_contract.py
invariant: test_dict.cpp/test_feature.cpp are authoritative; bootstrap, header-install and CLI-dispatch are source-level contracts.
---
<!-- markdownlint-disable MD013 -->
# Header boundary smoke, test twins, and bootstrap names

- **Authoritative test twins (ADR-1153)**: `test_dict.cpp` and
  `test_feature.cpp` are sole authoritative test files for `dict`
  and `feature_name`; uncompiled legacy C twins `test_dict.c` and
  `test_feature.c` were deleted as obsolete.
- **Internal C/C++ header boundary smoke**: `test_flush_context_ordering.c` (C)
  and `test_luminance_tools.cpp` (C++) consume `cambi_internal.h`,
  `luminance_tools.h`, `model.h`, and `libvmaf_priv.h` directly and assert enum
  widths and ABI layout across language boundary without expanding
  authoritative CPU tidy translation unit inventory. Keep these dual-use header
  inclusions and static assertions when changing CodeQL link seams; unity
  includes formerly hid this boundary.

## Bootstrap score-name source contract (ADR-0480)

`test_bootstrap_name_contract.py` is intentionally source-level test. Public
score tests cannot detect whether `libvmaf.c` and `predict.c` have copied
same suffix literals away from `bootstrap_names.h`; both implementations can
remain behaviorally identical until later edit changes only one. Keep
test in `fast` suite and require both consumers to include header, use
all four shared symbols, and contain none of four literal definitions.

## Public-header install and CLI-dispatch contracts (#3779/#3786)

`test_public_header_install_contract.py` and
`test_cli_dispatch_contract.py` parse Meson and `cli_parse.cpp` at the source
level. Keep their parsers narrow: `installed_header_names()` reads only the
string literals inside `install_headers()` plus a
`platform_specific_headers` variable that is actually passed to that call; a
header in a sources/tests list, a comment, or a string that merely looks like a
call is not installed. `routed_labels()` ignores comments and accepts both split
and inline `case ARG_X: handle_x(o); break;` arms, and raises on a switch line it
cannot classify rather than silently dropping the helper. Planted tests in both
files pin those behaviors.
