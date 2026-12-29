#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
# The normal ancestry check returned 1 for a non-ancestor. An error is fatal.
set -euo pipefail
if [[ "$1" != 1 || "$2" != "$3" || ! "$3" =~ ^[0-9a-f]{40}$ ||
  ("$4" != false && -n "$4") || "$GITHUB_EVENT_NAME" != workflow_dispatch ||
  "$GITHUB_REF" != refs/heads/master ]]; then
  echo "ERROR: only a full maintenance head SHA may be verified from master without publication" >&2
  exit 1
fi
tip="$(git rev-parse --verify 'refs/remotes/origin/release-0.1.x^{commit}')"
if [[ "$3" != "$tip" ]]; then
  echo "ERROR: candidate is not the current release-0.1.x head" >&2
  exit 1
fi
