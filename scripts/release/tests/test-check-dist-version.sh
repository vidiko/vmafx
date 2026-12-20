#!/usr/bin/env bash
# Regression tests for scripts/release/check-dist-version.sh, the distribution
# filename version gate run by .github/workflows/vmafx-wheels.yml.
#
# Usage: bash scripts/release/tests/test-check-dist-version.sh
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CHECK="$SCRIPT_DIR/../check-dist-version.sh"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT INT TERM
pass=0
fail=0
ok() {
  pass=$((pass + 1))
  printf 'ok   %s\n' "$1"
}
bad() {
  fail=$((fail + 1))
  printf 'FAIL %s\n' "$1" >&2
}

# run_check EXPECTED_RC DESCRIPTION [ARG...]
run_check() {
  local want="$1" description="$2" rc=0
  shift 2
  bash "$CHECK" "$@" >"$scratch/out" 2>"$scratch/err" || rc=$?
  if [[ "$rc" -eq "$want" ]]; then
    ok "$description"
  else
    bad "$description (exit $rc, wanted $want: $(tr '\n' ' ' <"$scratch/err"))"
  fi
}

# Positive: 0.1.1 wheels + sdist pass.
good="$scratch/good"
mkdir -p "$good"
: >"$good/vmafx-0.1.1-cp312-cp312-manylinux_2_28_x86_64.whl"
: >"$good/vmafx-0.1.1-cp313-cp313-macosx_14_0_arm64.whl"
: >"$good/vmafx-0.1.1-cp314-cp314-win_amd64.whl"
: >"$good/vmafx-0.1.1.tar.gz"
run_check 0 "accepts 0.1.1 wheels and sdist" "$good" 0.1.1

# Positive: wheels-only directory (non-sdist matrix leg) passes.
wheels_only="$scratch/wheels-only"
mkdir -p "$wheels_only"
: >"$wheels_only/vmafx-0.1.1-cp312-cp312-win_amd64.whl"
run_check 0 "accepts a wheels-only matrix leg directory" "$wheels_only" 0.1.1

# Planted negative: vmafx-0.1.14 wheel among 0.1.1 files fails.
planted="$scratch/planted"
mkdir -p "$planted"
cp -- "$good"/* "$planted"/
: >"$planted/vmafx-0.1.14-cp312-cp312-manylinux_2_28_x86_64.whl"
run_check 1 "refuses planted vmafx-0.1.14 wheel among 0.1.1 files" "$planted" 0.1.1
err_lines="$(wc -l <"$scratch/err" | tr -d ' ')"
if [[ "$err_lines" -eq 1 ]] &&
  grep -Fq 'vmafx-0.1.14-cp312-cp312-manylinux_2_28_x86_64.whl' "$scratch/err"; then
  ok "prints one line naming the offending 0.1.14 wheel"
else
  bad "expected 1 line naming 0.1.14 wheel, got $err_lines: $(cat "$scratch/err")"
fi

# Multiple offenders: prints one line per offending file.
multi_bad="$scratch/multi-bad"
mkdir -p "$multi_bad"
: >"$multi_bad/vmafx-0.1.1.tar.gz"
: >"$multi_bad/vmafx-0.1.14-cp312-cp312-manylinux_2_28_x86_64.whl"
: >"$multi_bad/vmafx-0.1.14.tar.gz"
run_check 1 "refuses multiple mismatched vmafx distributions" "$multi_bad" 0.1.1
err_lines="$(wc -l <"$scratch/err" | tr -d ' ')"
if [[ "$err_lines" -eq 2 ]]; then
  ok "prints one error line per offending file (2 offenders)"
else
  bad "expected 2 lines for 2 offenders, got $err_lines: $(cat "$scratch/err")"
fi

# Empty and missing directories fail.
empty_dir="$scratch/empty"
mkdir -p "$empty_dir"
run_check 1 "refuses an empty directory" "$empty_dir" 0.1.1
run_check 1 "refuses a missing directory" "$scratch/no-such-dir" 0.1.1

# Release candidate: 1.0.0-rc.4 passes with PEP 440 1.0.0rc4 files and fails with 1.0.0-rc.4 files.
rc_good="$scratch/rc-good"
mkdir -p "$rc_good"
: >"$rc_good/vmafx-1.0.0rc4-cp312-cp312-manylinux_2_28_x86_64.whl"
: >"$rc_good/vmafx-1.0.0rc4.tar.gz"
run_check 0 "accepts PEP 440 1.0.0rc4 files for SemVer 1.0.0-rc.4" "$rc_good" 1.0.0-rc.4

rc_bad="$scratch/rc-bad"
mkdir -p "$rc_bad"
: >"$rc_bad/vmafx-1.0.0-rc.4-cp312-cp312-manylinux_2_28_x86_64.whl"
: >"$rc_bad/vmafx-1.0.0-rc.4.tar.gz"
run_check 1 "refuses unnormalized SemVer 1.0.0-rc.4 filenames" "$rc_bad" 1.0.0-rc.4

# Other package names (vmaf_mcp-*) are ignored alongside valid vmafx-* files,
# but cannot satisfy the non-empty vmafx-* requirement on their own.
other_pkg="$scratch/other-pkg"
mkdir -p "$other_pkg"
: >"$other_pkg/vmafx-0.1.1-cp312-cp312-manylinux_2_28_x86_64.whl"
: >"$other_pkg/vmaf_mcp-0.9.9-py3-none-any.whl"
: >"$other_pkg/vmaf_mcp-0.9.9.tar.gz"
run_check 0 "ignores other package prefixes such as vmaf_mcp-*" "$other_pkg" 0.1.1

only_other="$scratch/only-other"
mkdir -p "$only_other"
: >"$only_other/vmaf_mcp-0.1.1-py3-none-any.whl"
run_check 1 "refuses a directory holding only non-vmafx distributions" "$only_other" 0.1.1

# Non-wheel / non-sdist vmafx-* files are offenders under the allow-list parse.
unexpected_ext="$scratch/unexpected-ext"
mkdir -p "$unexpected_ext"
: >"$unexpected_ext/vmafx-0.1.1.tar.gz"
: >"$unexpected_ext/vmafx-0.1.1.zip"
: >"$unexpected_ext/vmafx-0.1.1-extra.tar.gz"
run_check 1 "refuses non-allow-listed vmafx-* filenames" "$unexpected_ext" 0.1.1

# Usage errors exit 2.
run_check 2 "exits 2 with no arguments"
run_check 2 "exits 2 with one argument" "$good"
run_check 2 "exits 2 with three arguments" "$good" 0.1.1 extra
run_check 2 "exits 2 when version carries a leading v" "$good" v0.1.1
run_check 2 "exits 2 when version is malformed" "$good" 1.0.0-beta

printf '%d passed, %d failed\n' "$pass" "$fail"
[[ "$fail" -eq 0 ]]
