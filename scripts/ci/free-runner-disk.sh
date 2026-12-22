#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

# scripts/ci/free-runner-disk.sh -- remove the preinstalled SDKs a hosted Ubuntu runner carries
# and no job of this repository uses, so a large image build has room on the root disk. On
# ubuntu-26.04 the dev container build ended with `No space left on device` without it
# (docs/state.md row T-CI-DEV-CONTAINER-DISK-UBUNTU-2604-2026-10-11).
#
# Usage:
#   free-runner-disk.sh           On GitHub-hosted Linux, remove SDKs with sudo and report free
#                                 space on / before and after. On Gitea Actions or any other
#                                 runner, skip cleanup with a notice on stderr.
#   free-runner-disk.sh --list    Print the base paths plus any eligible hosted SDK paths,
#                                 one per line, without sudo.
#
# Exit 0 for cleanup, skip or listing. Invalid arguments exit 2. Cleanup errors propagate.

set -euo pipefail

DIRS=(
  /usr/share/dotnet
  /usr/local/lib/android
  /opt/ghc
  /opt/hostedtoolcache/CodeQL
)

if [[ ${RUNNER_ENVIRONMENT:-} == github-hosted && ${RUNNER_OS:-} == Linux &&
  ${GITHUB_ACTIONS:-} == true && ${GITEA_ACTIONS:-} != true ]]; then
  DIRS+=(/usr/local/.ghcup /usr/share/swift)
elif [[ $# -eq 0 ]]; then
  echo "Skipping disk cleanup (requires GitHub-hosted Linux and excludes Gitea Actions)" >&2
  exit 0
fi

if [[ $# -ne 0 ]]; then
  if [[ $# -ne 1 || $1 != --list ]]; then
    echo "usage: $0 [--list]" >&2
    exit 2
  fi
  printf '%s\n' "${DIRS[@]}"
  exit 0
fi

df -h / | tail -n 1
sudo rm -rf -- "${DIRS[@]}"
df -h / | tail -n 1
