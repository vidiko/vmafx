#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Install and test a Homebrew formula the way a user with ffmpeg does (#2319):
# a throwaway Linux Homebrew container gets homebrew-core's ffmpeg and libvmaf
# first, then builds the formula from source and runs `brew test` and
# `brew linkage --test`. `brew style` and `brew audit` see no missing dependency,
# no file clash with libvmaf and no build without its built-in models; this does.
#
# Usage: scripts/release/prove-homebrew-formula.sh FORMULA.rb
#        scripts/release/prove-homebrew-formula.sh --expect-failure STEP TEXT FORMULA.rb
# --expect-failure replays a formula that must fail at STEP (install, test or
# linkage) and print TEXT: exit 0 when exactly that happens, 1 when it does not.
# TEXT keeps a formula that fails for another reason from passing as the planted
# case; it is one line, matched literally. Wrong arguments or a container that
# cannot judge the formula exit 2; an interrupted proof exits 130 or 143.
# The formula's url and sha256 must name a published release archive.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
expect=""
reason=""
if [[ "${1:-}" == "--expect-failure" ]]; then
  expect="${2:-}"
  case "$expect" in
    install | test | linkage) ;;
    *)
      echo "error: --expect-failure needs install, test or linkage" >&2
      exit 2
      ;;
  esac
  reason="${3:-}"
  if [[ -z "$reason" ]]; then
    echo "error: --expect-failure needs the text the failure prints" >&2
    exit 2
  fi
  # grep takes each line of a pattern as an alternative, and an empty one matches all.
  if [[ "$reason" == *$'\n'* ]]; then
    echo "error: the text the failure prints must be one line" >&2
    exit 2
  fi
  shift 3
fi
if [[ $# -ne 1 || ! -f "$1" ]]; then
  echo "usage: ${0##*/} [--expect-failure install|test|linkage TEXT] FORMULA.rb" >&2
  exit 2
fi
formula="$(realpath "$1")"

# One pinned image for the linter and this proof.
image="$(sed -n 's/^BREW_IMAGE="\(ghcr\.io[^"]*@sha256:[0-9a-f]\{64\}\)"$/\1/p' \
  "$here/lint-distribution-recipes.sh")"
if [[ -z "$image" ]]; then
  echo "error: no pinned BREW_IMAGE in lint-distribution-recipes.sh" >&2
  exit 2
fi
# The exit code names the failed step: 11 install, 12 test, 13 linkage,
# 14 a program of the formula is not linked into Homebrew's bin.
rc=0
tmp_files=()
_cleanup() {
  if ((${#tmp_files[@]})); then rm -f "${tmp_files[@]}"; fi
}
trap _cleanup EXIT
# A signal ends the proof through the EXIT cleanup; it never goes on to judge the formula.
# One that arrives while mktemp runs waits until the cleanup knows the new file.
interrupted=""
trap 'interrupted=130' INT
trap 'interrupted=143' TERM
log="$(mktemp)"
tmp_files+=("$log")
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ -n "$interrupted" ]]; then exit "$interrupted"; fi
docker run --rm -v "$formula:/vmafx.rb:ro" "$image" bash -uc '
    # One stream keeps each message below the heading of its own step.
    exec 2>&1
    export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ANALYTICS=1 HOMEBREW_NO_ENV_HINTS=1
    export HOMEBREW_NO_INSTALL_CLEANUP=1
    brew tap-new --no-git vmafx/proof >/dev/null || exit 20
    cp /vmafx.rb "$(brew --repo vmafx/proof)/Formula/vmafx.rb" || exit 20
    echo "== ffmpeg and libvmaf from homebrew-core"
    brew install --quiet ffmpeg libvmaf || exit 20
    echo "== install"
    brew install --build-from-source vmafx/proof/vmafx || exit 11
    echo "== test"
    brew test --verbose vmafx/proof/vmafx || exit 12
    echo "== linkage"
    brew linkage --test vmafx/proof/vmafx || exit 13
    # libvmaf links a vmaf of its own, so only links into our keg count.
    for program in vmafx vmaf-perShot vmaf_roi; do
      target="$(readlink "$(brew --prefix)/bin/$program")"
      [[ "$target" == */Cellar/vmafx/* ]] || {
        echo "not linked by vmafx: $program"
        exit 14
      }
      echo "$program -> $target"
    done' 2>&1 | tee "$log" || rc=$?

case "$rc" in
  0) failed="" ;;
  11) failed="install" ;;
  12) failed="test" ;;
  13) failed="linkage" ;;
  14)
    echo "error: the formula installs and tests, but does not link all its programs" >&2
    exit 1
    ;;
  *)
    echo "error: the container failed before the formula was judged (exit $rc)" >&2
    exit 2
    ;;
esac
if [[ "$failed" != "$expect" ]]; then
  echo "error: failed step '${failed:-none}', expected '${expect:-none}'" >&2
  exit 1
fi
if [[ -n "$expect" ]]; then
  # Only what the failed step printed counts, not earlier steps or its heading.
  if ! awk -v heading="== $expect" 'seen; $0 == heading { seen = 1 }' "$log" | grep -F -- "$reason" >/dev/null; then
    echo "error: step '$expect' failed without printing '$reason'" >&2
    exit 1
  fi
  echo "homebrew formula: failed at $expect with '$reason', as expected"
else
  echo "homebrew formula: installs, scores a clip and links next to ffmpeg"
fi
