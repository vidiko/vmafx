#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# dedupe-scan.sh [ENGINE...]: run `dedupe scan .` for the hooks and for make.
#
# The engine hands every non-Go source file to jscpd and fails when it cannot
# find the release it expects. This provides that release: PRAETOR_JSCPD_BIN if
# set, else a jscpd on PATH with the version tools/jscpd/package-lock.json pins,
# else the locked package, installed under tools/jscpd. ENGINE is the command
# that runs the engine; without it the launcher runs the pinned one.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"

# HISS-21: the engine passes all files, about 224,000 characters, in one command
# line, and Windows ends one at 32,767.
case "${VMAFX_DEDUPE_OS:-$(uname -s)}" in
  MINGW* | MSYS* | CYGWIN*)
    echo "dedupe scan: skipped on Windows, whose command line is too short for the" \
      "engine's file list; the required Standards gate runs the scan on Linux" >&2
    exit 0
    ;;
esac

if [[ -z "${PRAETOR_JSCPD_BIN:-}" ]]; then
  tool="$root/tools/jscpd"
  want="jscpd $(sed -n 's/^    "jscpd": "\([0-9.]*\)"$/\1/p' "$tool/package.json")"
  if [[ "$want" == "jscpd " ]]; then
    echo "error: tools/jscpd/package.json pins no jscpd version" >&2
    exit 2
  fi
  PRAETOR_JSCPD_BIN="$tool/node_modules/.bin/jscpd"
  if on_path="$(command -v jscpd)" && [[ "$("$on_path" --version 2>/dev/null)" == "$want" ]]; then
    PRAETOR_JSCPD_BIN="$on_path"
  elif [[ ! -x "$PRAETOR_JSCPD_BIN" || "$("$PRAETOR_JSCPD_BIN" --version 2>/dev/null)" != "$want" ]]; then
    if ! command -v npm >/dev/null; then
      echo "error: the duplicate scan needs $want; install Node.js with npm and run it again" >&2
      exit 2
    fi
    npm ci --prefix "$tool" --ignore-scripts --no-audit --no-fund >&2
  fi
  export PRAETOR_JSCPD_BIN
fi

if [[ $# -eq 0 ]]; then
  set -- sh .config/lefthook/engine.sh
fi
exec "$@" dedupe scan .
