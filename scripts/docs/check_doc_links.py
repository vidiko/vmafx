#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check documentation links and heading anchors in Markdown files.

Parses inline links and reference definitions, validates that relative file
and directory targets exist inside the repository root, and verifies that
target anchors match heading slugs, explicit attribute IDs, or HTML IDs.
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

EXIT_SUCCESS = 0
EXIT_FINDINGS = 1
EXIT_UNREADABLE = 2


def slugify(text: str) -> str:
    """Compute MkDocs default TOC slug for heading text."""
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^\w\s-]", "", normalized).strip().lower()
    return re.sub(r"[-\s]+", "-", cleaned)


def mask_fenced_code_blocks(text: str) -> str:
    """Replace content inside fenced code blocks with spaces, preserving newlines."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_re = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")

    for line in lines:
        if not in_fence:
            match = fence_re.match(line)
            if match:
                in_fence = True
                fence_char = match.group(1)[0]
                fence_len = len(match.group(1))
                out.append(re.sub(r"[^\n]", " ", line))
            else:
                out.append(line)
        else:
            stripped = line.strip()
            out.append(re.sub(r"[^\n]", " ", line))
            if len(stripped) >= fence_len and set(stripped) == {fence_char}:
                in_fence = False
    return "".join(out)


def mask_inline_code_spans(text: str) -> str:
    """Replace content inside inline code spans with spaces, preserving newlines."""
    pattern = re.compile(r"(?<!`)(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)")
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


_CONTAINER_OPEN_RE = re.compile(
    r"^(?:\s*(?:[-*+]|\d+[.)]|!!!|\?\?\?\+?|===)\s|[ ]{0,3}\[\^[^\]]+\]:)"
)
_ATX_HEADING_RE = re.compile(r"^#{1,6}(?:\s|$)")
_NESTED_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
_NON_NEWLINE_RE = re.compile(r"[^\r\n]")
_TAB_STOP = 4
_TOP_CODE_COLUMNS = 4


def _leading_columns(content: str) -> tuple[int, str]:
    """Return leading visual column width (4-column tab stops) and remainder."""
    col = 0
    idx = 0
    # HISS-02: bounded by len(content).
    for ch in content:
        if ch == " ":
            col += 1
            idx += 1
        elif ch == "\t":
            col = (col // _TAB_STOP + 1) * _TAB_STOP
            idx += 1
        else:
            break
    return col, content[idx:]


@dataclass
class _IndentedMaskState:
    """Line-by-line container-depth, nested-fence, and code-run state for masking."""

    after_blank: bool = True
    container_depth: int = 0
    in_masked_run: bool = False
    fence_char: str = ""
    fence_len: int = 0

    def step(self, line: str) -> str:
        """Mask one line (preserving line endings) when inside code or nested fence."""
        content = line.rstrip("\r\n")
        if self.fence_char:
            stripped = content.strip()
            if len(stripped) >= self.fence_len and set(stripped) == {self.fence_char}:
                self.fence_char = ""
                self.fence_len = 0
                self.after_blank = False
                self.in_masked_run = False
            return _NON_NEWLINE_RE.sub(" ", line)

        col, rest = _leading_columns(content)
        if not rest:
            self.after_blank = True
            return line

        self._update_container(content, col)
        if self._try_open_nested_fence(col, rest):
            return _NON_NEWLINE_RE.sub(" ", line)

        threshold = _TOP_CODE_COLUMNS * (self.container_depth + 1)
        masked = col >= threshold and (self.in_masked_run or self.after_blank)
        self.in_masked_run = masked
        self.after_blank = False
        return _NON_NEWLINE_RE.sub(" ", line) if masked else line

    def _update_container(self, content: str, col: int) -> None:
        """Update container depth for a non-blank, non-code line."""
        threshold = _TOP_CODE_COLUMNS * (self.container_depth + 1)
        if col >= threshold and (self.in_masked_run or self.after_blank):
            return
        if _ATX_HEADING_RE.match(content) is not None:
            self.container_depth = 0
        elif _CONTAINER_OPEN_RE.match(content) is not None:
            self.container_depth = col // _TOP_CODE_COLUMNS + 1
        elif self.after_blank and col < _TOP_CODE_COLUMNS * self.container_depth:
            self.container_depth = col // _TOP_CODE_COLUMNS

    def _try_open_nested_fence(self, col: int, rest: str) -> bool:
        """Open a nested fence when inside a container at >= 4 columns."""
        if self.container_depth < 1 or col < _TOP_CODE_COLUMNS:
            return False
        match = _NESTED_FENCE_RE.match(rest)
        if match is None:
            return False
        self.fence_char = match.group(1)[0]
        self.fence_len = len(match.group(1))
        return True


def mask_indented_code_blocks(text: str) -> str:
    r"""Replace indented code blocks and nested container fences with spaces.

    Preserves string length and all \r and \n characters. Tracks integer
    container depth in four-column steps for Python-Markdown and MkDocs
    container extensions:
    - A container-opening line at column c — list item (^\s*(?:[-*+]|\d+[.)])\s),
      admonition/details/tab marker (^\s*(?:!!!|\?\?\?\+?|===)\s), or footnote
      definition (^[ ]{0,3}\[\^[^\]]+\]:) — sets depth to c // 4 + 1.
    - After a blank line, a non-opening line at column c < 4 * depth sets depth
      to c // 4 (column 0 closes all containers); an unindented ATX heading
      (^#{1,6}(?:\s|$)) also sets depth to 0; lazy continuations without a
      preceding blank line leave depth unchanged.
    - Indented code starts at column >= 4 * (depth + 1) (tabs advance to
      multiples of 4) at text start or after a blank line, continues across
      blank lines while indented at least that far, and leaves depth unchanged.
    - At depth >= 1, a line at column >= 4 starting with three or more backticks
      or tildes masks a nested fence through its matching close or EOF.
    """
    state = _IndentedMaskState()
    out: list[str] = []
    # HISS-02: bounded by line count of text.
    for line in text.splitlines(keepends=True):
        out.append(state.step(line))
    return "".join(out)


def extract_anchors(path: Path) -> set[str]:
    """Extract heading slugs, explicit IDs, and HTML IDs from a Markdown file."""
    text = path.read_text(encoding="utf-8")
    masked = mask_fenced_code_blocks(text)
    anchors: set[str] = set()

    for match in re.finditer(r"\{#([A-Za-z0-9_\-]+)\}", masked):
        anchors.add(match.group(1))
    for match in re.finditer(
        r"""<[a-zA-Z0-9_\-]+(?:\s+[^>]*)?\b(?:id|name)=["']([A-Za-z0-9_\-]+)["']""",
        masked,
    ):
        anchors.add(match.group(1))

    slug_counts: dict[str, int] = {}
    for line in masked.splitlines():
        heading_match = re.match(r"^[ ]{0,3}#{1,6}\s+(.*?)(?:\s+#+)?$", line)
        if not heading_match:
            continue
        heading = re.sub(r"\{#[^}]+\}", "", heading_match.group(1)).strip()
        slug = slugify(heading)
        if not slug:
            continue
        count = slug_counts.get(slug, 0)
        slug_counts[slug] = count + 1
        # python-markdown's toc extension numbers a repeated id with "_N".
        unique_slug = slug if count == 0 else f"{slug}_{count}"
        anchors.add(unique_slug)
    return anchors


_REF_TITLE_PAT = r"""(?:"[^\r\n]*"|'[^\r\n]*'|\([^\r\n]*\))"""
_REF_RE = re.compile(
    r"^[ ]{0,3}\[(?!\^[^\[\]\r\n]+\])"
    r"([^\[\]\r\n]*(?:\r?\n(?![ \t]*\r?(?:\n|$))[^\[\]\r\n]*)*)\]:"
    r"[ \t]*(?:\r?\n[ \t]*)?(?:<([^>\r\n]+)>|([^\s>]+))"
    rf"(?:[ \t]+{_REF_TITLE_PAT}[ \t]*|[ \t]*(?:\r?\n[ \t]*{_REF_TITLE_PAT}[ \t]*)?)\r?$",
    re.MULTILINE,
)
_LABEL_ATOM_PAT = r"(?:[^\n\[\]\\]|\\[\[\]\\]|\\(?![\[\]\\]))"
_LINK_RE = re.compile(
    rf"(?<!\\)(?:\\\\)*\[((?:{_LABEL_ATOM_PAT}|\[{_LABEL_ATOM_PAT}*\]|\n(?!\s*\n))*)\]\("
    r"""\s*(?:<([^>]+)>|([^\s>)]+))(?:\s+["'][^"']*["'])?\s*\)"""
)


def _match_target_span(match: re.Match[str], offset: int = 0) -> tuple[int, int]:
    """Return (start, end) offsets for the matched angle- or bare-target group."""
    group = 2 if match.group(2) is not None else 3
    return offset + match.start(group), offset + match.end(group)


def _iter_links(text: str) -> Iterator[tuple[int, int, int]]:
    """Yield (lineno, start, end) for reference definitions and inline link targets."""
    # Reference labels may wrap across lines, so lineno uses match.start().
    # HISS-02: bounded by regex match count in text.
    for match in _REF_RE.finditer(text):
        lineno = text.count("\n", 0, match.start()) + 1
        start, end = _match_target_span(match)
        yield (lineno, start, end)

    # Inline links may wrap inside [...], so lineno uses match.start(), not target start.
    # HISS-02: bounded by regex match count in text.
    for match in _LINK_RE.finditer(text):
        lineno = text.count("\n", 0, match.start()) + 1
        start, end = _match_target_span(match)
        yield (lineno, start, end)
        # HISS-02: bounded by regex match count inside the outer link label.
        for inner in _LINK_RE.finditer(text, match.start(1), match.end(1)):
            inner_lineno = text.count("\n", 0, inner.start()) + 1
            inner_start, inner_end = _match_target_span(inner)
            yield (inner_lineno, inner_start, inner_end)


def iter_link_target_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield (start, end) character spans of link targets in masked Markdown text."""
    # HISS-02: bounded by _iter_links match count.
    for _, start, end in _iter_links(text):
        yield (start, end)


def parse_links(text: str) -> list[tuple[int, str]]:
    """Parse reference definitions and inline links from masked Markdown text."""
    return [(lineno, text[start:end]) for lineno, start, end in _iter_links(text)]


def check_target(
    path: Path,
    root: Path,
    lineno: int,
    target: str,
    anchor_cache: dict[Path, set[str]],
) -> str | None:
    """Validate a link target and return a finding string or None if valid."""
    if not target or target.startswith(("http:", "https:", "mailto:")):
        return None
    try:
        display_path = path.relative_to(root)
    except ValueError:
        display_path = path

    if target.startswith("#"):
        frag = urllib.parse.unquote(target[1:])
        anchors = anchor_cache.setdefault(path, extract_anchors(path))
        if frag not in anchors:
            return f"{display_path}:{lineno}: missing anchor {target}"
        return None

    file_part, sep, frag = target.partition("#")
    frag = urllib.parse.unquote(frag)
    target_path = (path.parent / file_part).resolve()
    if not target_path.is_relative_to(root) or not (target_path.is_file() or target_path.is_dir()):
        return f"{display_path}:{lineno}: missing target {target}"

    docs_dir = root / "docs"
    is_docs_md = target_path.suffix.lower() == ".md" and (
        target_path.is_relative_to(docs_dir)
        if docs_dir.exists()
        else target_path.is_relative_to(root)
    )
    if sep and is_docs_md:
        anchors = anchor_cache.setdefault(target_path, extract_anchors(target_path))
        if frag not in anchors:
            return f"{display_path}:{lineno}: missing anchor {target}"
    return None


def collect_markdown_files(paths: list[str], root: Path) -> list[Path]:
    """Collect Markdown files from explicit path arguments or directories."""
    files: list[Path] = []
    for raw in paths:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = (root / candidate) if (root / candidate).exists() else candidate.resolve()
        if not candidate.exists():
            raise FileNotFoundError(f"path does not exist: {raw}")
        if candidate.is_file() and candidate.suffix.lower() == ".md":
            files.append(candidate)
        elif candidate.is_dir():
            files.extend(sorted(candidate.rglob("*.md")))
    return files


_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _fragment_target_reason(root: Path, target: str) -> str | None:
    """Return the reason a relative changelog link cannot be used from the root."""
    if not target or target.startswith(("#", "/")) or _URI_SCHEME_RE.match(target):
        return None

    if target.startswith("../"):
        return "must be relative to the repository root without ../"

    file_part = urllib.parse.unquote(target.partition("#")[0])
    try:
        if not (root / file_part).resolve(strict=True).is_relative_to(root):
            return "path resolves outside the repository root"
    except OSError:
        return "path does not exist from the repository root"
    except ValueError:
        return "invalid target path"
    return None


def _check_changelog_fragments(paths: list[str], root: Path) -> int:
    """Check selected Markdown files rendered into the root changelog."""
    status = EXIT_SUCCESS
    # HISS-02: bounded by the number of CLI file arguments.
    for raw_path in paths:
        path = root / raw_path
        if not path.is_relative_to(root):
            continue
        relative = path.relative_to(root)
        if relative.parent.parent != Path("changelog.d") or relative.suffix != ".md":
            continue
        try:
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as err:
            print(f"check_doc_links: cannot read {relative}: {err}", file=sys.stderr)
            return EXIT_UNREADABLE
        masked = mask_inline_code_spans(
            mask_indented_code_blocks(mask_fenced_code_blocks(raw_text))
        )
        # HISS-02: bounded by the number of parsed link targets.
        for start, end in iter_link_target_spans(masked):
            target = raw_text[start:end]
            reason = _fragment_target_reason(root, target)
            if reason:
                lineno = raw_text.count("\n", 0, start) + 1
                print(f"{relative}:{lineno}: {target}: {reason}")
                status = EXIT_FINDINGS
    return status


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for checking doc links."""
    default_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "paths",
        nargs="*",
        help="markdown files or directories to check (default: docs/api)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=default_root,
        help="repository root directory (default: parent of scripts/)",
    )
    parser.add_argument(
        "--changelog-fragments",
        action="store_true",
        help="check the given changelog fragment files for repository-root link targets",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.changelog_fragments:
        return _check_changelog_fragments(args.paths, root)

    try:
        files = collect_markdown_files(args.paths or ["docs/api"], root)
    except OSError as err:
        print(f"check_doc_links: {err}", file=sys.stderr)
        return EXIT_UNREADABLE

    findings: list[str] = []
    total_links = 0
    anchor_cache: dict[Path, set[str]] = {}

    for file_path in files:
        try:
            raw_text = file_path.read_text(encoding="utf-8")
        except OSError as err:
            print(f"check_doc_links: cannot read {file_path}: {err}", file=sys.stderr)
            return EXIT_UNREADABLE

        masked = mask_inline_code_spans(mask_fenced_code_blocks(raw_text))
        links = parse_links(masked)
        total_links += len(links)
        for lineno, target in links:
            finding = check_target(file_path, root, lineno, target, anchor_cache)
            if finding:
                findings.append(finding)

    if findings:
        for item in findings:
            print(item)
        return EXIT_FINDINGS

    print(f"{total_links} links checked in {len(files)} files")
    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
