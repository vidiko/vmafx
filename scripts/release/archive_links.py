#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Rewrite relative Markdown link targets for docs/changelog-archive/.

Fragments in changelog.d/ write link targets relative to the repository root
(or occasionally with a single ../ prefix). When an oversized release
section is written under docs/changelog-archive/<version>.md, relative
targets need ../../ to resolve back to the repository root.

The CLI refuses any file that already carries the generated archive header
(ARCHIVE_REWRITTEN_NOTE) and exits with status 2 without modifying files.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs"))

from check_doc_links import (
    iter_link_target_spans,
    mask_fenced_code_blocks,
    mask_indented_code_blocks,
    mask_inline_code_spans,
)

ARCHIVE_REWRITTEN_NOTE = "Relative links are rewritten to resolve from this directory"
EXIT_ALREADY_REWRITTEN = 2
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _rewrite_target(target: str) -> str:
    """Rewrite a single link target so it resolves from docs/changelog-archive/."""
    if (
        not target
        or target.startswith(("#", "/", "../../"))
        or _SCHEME_RE.match(target) is not None
    ):
        return target
    if target.startswith("../"):
        return f"../{target}"
    return f"../../{target}"


def _non_overlapping_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return spans ordered left-to-right with any nested overlap removed."""
    ordered = sorted(spans, key=lambda item: (item[0], -item[1]))
    kept: list[tuple[int, int]] = []
    prev_end = -1
    # HISS-02: bounded by number of parsed link spans in the document.
    for start, end in ordered:
        if start >= prev_end:
            kept.append((start, end))
            prev_end = end
    return kept


def _rewrite_with_count(text: str) -> tuple[str, int]:
    """Return text with archive-adjusted link targets and the rewritten target count."""
    masked: str = mask_inline_code_spans(mask_indented_code_blocks(mask_fenced_code_blocks(text)))
    raw_spans: list[tuple[int, int]] = list(iter_link_target_spans(masked))
    spans = _non_overlapping_spans(raw_spans)
    if not spans:
        return text, 0

    rewritten_count = 0
    cursor = len(text)
    chunks: list[str] = []
    # Replace right to left so earlier character offsets in text stay valid.
    # HISS-02: bounded by len(spans).
    for start, end in reversed(spans):
        original_target = text[start:end]
        updated_target = _rewrite_target(original_target)
        if updated_target != original_target:
            rewritten_count += 1
        chunks.append(text[end:cursor])
        chunks.append(updated_target)
        cursor = start
    chunks.append(text[:cursor])
    chunks.reverse()
    return "".join(chunks), rewritten_count


def rewrite_for_archive(text: str) -> str:
    """Rewrite relative Markdown link targets in text for docs/changelog-archive/."""
    rewritten, _ = _rewrite_with_count(text)
    return rewritten


def main(argv: list[str] | None = None) -> int:
    """Rewrite Markdown archive files in place and print per-file rewrite counts."""
    parser = argparse.ArgumentParser(
        description=(
            "Rewrite relative Markdown link targets for docs/changelog-archive/. "
            "Refuses files that already carry the archive header (exit status 2)."
        )
    )
    parser.add_argument(
        "files",
        nargs="+",
        type=Path,
        help=(
            "pre-archive Markdown files to rewrite in place "
            "(files already carrying the archive header are refused)"
        ),
    )
    args = parser.parse_args(argv)

    originals: list[tuple[Path, str]] = []
    # HISS-02: bounded by number of CLI file arguments.
    for file_path in args.files:
        try:
            with file_path.open("r", encoding="utf-8", newline="") as handle:
                originals.append((file_path, handle.read()))
        except OSError as err:
            print(f"archive_links: {file_path}: {err}", file=sys.stderr)
            return 1

    # HISS-02: bounded by len(originals).
    for file_path, original in originals:
        if ARCHIVE_REWRITTEN_NOTE in original:
            print(
                f"archive_links: {file_path}: already rewritten "
                "(archive header present); rewrite the pre-archive body instead",
                file=sys.stderr,
            )
            return EXIT_ALREADY_REWRITTEN

    # HISS-02: bounded by len(originals).
    for file_path, original in originals:
        rewritten, count = _rewrite_with_count(original)
        if rewritten != original:
            try:
                file_path.write_text(rewritten, encoding="utf-8", newline="")
            except OSError as err:
                print(f"archive_links: {file_path}: {err}", file=sys.stderr)
                return 1
        print(f"{file_path}: {count} targets rewritten")
    return 0


if __name__ == "__main__":
    sys.exit(main())
