#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
# Promote the archive loaded by the read-only test job, without rebuilding.
set -euo pipefail
cd "$RUNNER_TEMP/verified"
actual="$(sha256sum tester.tar)"
expected="$(cat tester.sha256)"
test "$actual" = "$expected"
source=oci-archive:tester.tar
hash="$(skopeo inspect --raw "$source" | sha256sum)"
digest="sha256:${hash%% *}"
skopeo copy --preserve-digests --digestfile pushed.digest \
  "$source" "docker://${REGISTRY}/${IMAGE_NAME}@${digest}"
test "$(cat pushed.digest)" = "$digest"
echo "digest=$digest" >>"$GITHUB_OUTPUT"
