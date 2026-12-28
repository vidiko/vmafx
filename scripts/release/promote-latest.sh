#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
# The caller holds the per-image lock and has verified this index by digest.
set -euo pipefail

if [[ ! "${DIGEST:?}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "Missing or malformed signed index digest" >&2
  exit 1
fi
index_digest() {
  docker buildx imagetools inspect "$IMAGE:$1" --format '{{json .Manifest}}' |
    jq -er '.digest | select(type == "string" and test("^sha256:[0-9a-f]{64}$"))'
}

owner="$(gh api "repos/$GITHUB_REPOSITORY/releases/latest" --jq .tag_name)"
if [[ "$owner" != "${TAG:?}" ]]; then
  echo "Skipping $IMAGE:latest because $TAG no longer owns it ($owner)"
  exit 0
fi

# A recovery can replace the index under the same release tag. A retry of
# the older promotion must not put its obsolete digest back on latest.
versioned="$(index_digest "$TAG")"
if [[ "$versioned" != "$DIGEST" ]]; then
  echo "Skipping $IMAGE:latest because $TAG now resolves to $versioned"
  exit 0
fi

# Copy the existing multi-platform index byte for byte, retaining signatures.
docker buildx imagetools create --prefer-index=false --tag "$IMAGE:latest" "$IMAGE@$DIGEST"
actual="$(index_digest latest)"
if [[ "$actual" != "$DIGEST" ]]; then
  echo "Expected $IMAGE:latest to resolve to $DIGEST, got $actual" >&2
  exit 1
fi
