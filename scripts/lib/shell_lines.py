# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Shell command text helpers for workflow checks."""


def join_continuation_lines(text: str) -> list[str]:
    """Join shell lines ending with backslash into continuous command strings."""
    lines: list[str] = []
    current = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not current and stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            current += (" " if current else "") + stripped[:-1].strip()
        else:
            current += (" " if current else "") + stripped
            if current:
                lines.append(current)
            current = ""
    if current:
        lines.append(current)
    return lines
