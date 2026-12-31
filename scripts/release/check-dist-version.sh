#!/usr/bin/env bash
# Verify that every vmafx distribution in a directory carries the release's
# PEP 440 version.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Usage: check-dist-version.sh <dist-dir> <semver-version>
#
# Derives the PEP 440 normalized version via scripts/release/pep440-version.sh
# and checks every `vmafx-*` entry in <dist-dir> against the allow-list pattern
# `^vmafx-<version>(-.+\.whl|\.tar\.gz)$`. At least one matching `vmafx-*`
# distribution must exist; other package prefixes (such as `vmaf_mcp-*`) are
# ignored. Prints one error line per offending file and exits 1 on mismatch or
# empty set, or exits 2 on usage errors.

set -euo pipefail
export LC_ALL=C
shopt -s nullglob

if [[ $# -ne 2 || -z "$1" || -z "$2" ]]; then
  echo "usage: $0 <dist-dir> <semver-version>" >&2
  exit 2
fi
dist_dir="$1" semver_version="$2"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if ! version="$("$SCRIPT_DIR/pep440-version.sh" "$semver_version")"; then
  exit 2
fi

if [[ ! -d "$dist_dir" ]]; then
  echo "ERROR: distribution directory not found: $dist_dir" >&2
  exit 1
fi

escaped_version="${version//./\\.}"
pattern="^vmafx-${escaped_version}(-.+\\.whl|\\.tar\\.gz)\$"

candidates=("$dist_dir"/vmafx-*)
if [[ ${#candidates[@]} -eq 0 ]]; then
  echo "ERROR: expected at least one vmafx-$version distribution in $dist_dir" >&2
  exit 1
fi

offenders=0
for entry in "${candidates[@]}"; do
  filename="${entry##*/}"
  if [[ ! -f "$entry" || ! "$filename" =~ $pattern ]]; then
    echo "ERROR: unexpected vmafx distribution for version $version: $filename" >&2
    offenders=$((offenders + 1))
  fi
done

if [[ "$offenders" -ne 0 ]]; then
  exit 1
fi
