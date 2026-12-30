#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

# One FFmpeg build-log warning scanner for every build gate.
#
# Usage: check-ffmpeg-build-warnings.sh <build-log> [patched-files]
#
#   <build-log>      The file written by `make ... 2>&1 | tee`.
#   [patched-files]  Optional newline-separated list of paths this fork patches.
#                    When present, only warning lines containing one of those
#                    paths are reported; an empty or unreadable list is an error.
#
# Exit: 0 no warning; 1 warnings (printed to stdout); 2 scan error.
# A missing/unreadable log, an empty or unreadable filter, a failed warning
# extraction or a failed filtered match all exit 2, never 0. This is the
# distinction `if grep ...; then` cannot make: grep exit 2 is not "no match".
set -e
set -u
set -o pipefail
export LC_ALL=C

usage() {
  echo "usage: $0 <build-log> [patched-files]" >&2
  exit 2
}

[ "$#" -ge 1 ] && [ "$#" -le 2 ] || usage
log=$1
filter=${2:-}
pattern='(^|[[:space:]])warning([[:space:]#:])'

if [ ! -f "$log" ] || [ ! -r "$log" ]; then
  echo "check-ffmpeg-build-warnings: cannot read build log: $log" >&2
  exit 2
fi

if [ -n "$filter" ]; then
  if [ ! -f "$filter" ] || [ ! -r "$filter" ]; then
    echo "check-ffmpeg-build-warnings: cannot read patched-file list: $filter" >&2
    exit 2
  fi
  if [ ! -s "$filter" ]; then
    echo "check-ffmpeg-build-warnings: patched-file list is empty: $filter" >&2
    exit 2
  fi
  if ! grep -q '[^[:space:]]' -- "$filter"; then
    echo "check-ffmpeg-build-warnings: patched-file list is empty: $filter" >&2
    exit 2
  fi
fi

warnings=$(mktemp "${TMPDIR:-/tmp}/vmafx-ffmpeg-warnings.XXXXXX") || {
  echo "check-ffmpeg-build-warnings: cannot create a warnings scratch file" >&2
  exit 2
}
trap 'rm -f "$warnings"' EXIT

# -a: a NUL byte in the log must not turn the matched lines into a
# "binary file matches" notice, which the patched-file filter cannot match.
status=0
grep -aEi "$pattern" -- "$log" >"$warnings" || status=$?
case $status in
  0) ;;
  1) exit 0 ;;
  *)
    echo "check-ffmpeg-build-warnings: warning scan failed with status $status: $log" >&2
    exit 2
    ;;
esac

if [ -n "$filter" ]; then
  status=0
  grep -aFf "$filter" -- "$warnings" || status=$?
  case $status in
    0) exit 1 ;;
    1) exit 0 ;;
    *)
      echo "check-ffmpeg-build-warnings: patched-file filter failed with status $status" >&2
      exit 2
      ;;
  esac
fi

cat "$warnings" || exit 2
exit 1
