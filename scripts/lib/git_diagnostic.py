#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Bounded, single-line excerpts of Git output for gate error messages.

`scripts/ci/check-adr-status-drift.py` and `scripts/ci/check-source-adr-citations.py`
quote Git's stderr when a Git step fails. Both keep their own Git runner, because
their output contracts differ, and share this one formatter (HISS-19).
"""

from __future__ import annotations

# Limit the Git excerpt before a gate adds its own label, SHA, operation, and status.
GIT_DIAGNOSTIC_LIMIT = 2_000


def git_diagnostic(output: str | bytes | None) -> str:
    """Return a bounded, single-line Git excerpt.

    Keeps the first ``GIT_DIAGNOSTIC_LIMIT`` characters (or bytes, cut before decoding),
    decodes bytes as UTF-8 with replacement characters, collapses whitespace runs to
    one space, and returns ``"no diagnostic"`` when nothing is left.
    """
    detail = (output or "")[:GIT_DIAGNOSTIC_LIMIT]
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", errors="replace")
    return " ".join(detail.split()) or "no diagnostic"
