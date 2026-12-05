#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Require a new changelog fragment to link tracked evidence.

Principle 8.29 asks root Markdown to document behavior with reproducible
commands and tracked evidence links.  The Unreleased block is rendered from
the fragments under ``changelog.d/``, so the fragment is the right place to
enforce the rule before the render copies an unlinked claim into CHANGELOG.md.

Only fragments added or renamed by the pull request are checked.  The
accumulated Unreleased block predates this gate, and rewriting it is a
separate change; existing fragments stay as they are.  A base revision that
predates this checker is grandfathered too: landing the gate must not turn
every already-open fragment PR red in one step.

Exit: 0 clean, 1 finding, 2 usage error.
"""

from __future__ import annotations

import argparse
import posixpath
import re
import shutil
import sys
from pathlib import Path
from typing import Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lib.safe_subprocess import CommandTimedOut, TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

FRAGMENT_ROOT = "changelog.d"
FRAGMENT_PARTS = 3
SECTIONS = frozenset({"added", "changed", "deprecated", "removed", "fixed", "security"})
FENCE_OPEN = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
FENCE_CLOSE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*$")
HTML_PRE_BLOCK = re.compile(r"<pre\b[^>]*>.*?</pre\s*>", re.IGNORECASE | re.DOTALL)
HTML_PRE_UNCLOSED = re.compile(r"<pre\b.*\Z", re.IGNORECASE | re.DOTALL)
INLINE_CODE = re.compile(r"(`+)(.*?)\1", re.DOTALL)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
INLINE_LINK_START = re.compile(r"(?<!!)\[([^\]]*)\]\(")
REFERENCE_LINK = re.compile(r"(?<![!\\])\[([^\]]*)\]\[([^\]]*)\]")
SHORTCUT_LINK = re.compile(r"(?<![!\\\]])\[([^\]\n]+)\](?!\s*(?:[\(\[]|:))")
REFERENCE_DEFINITION = re.compile(r"(?m)^[ \t]{0,3}\[([^\]]+)\]:[ \t]*(?:<([^>]+)>|(\S+))")
GIT = shutil.which("git")
GIT_TIMEOUT_SECONDS = 60
CHECKER_PATH = "scripts/ci/check-changelog-fragment-links.py"


def _git(root: Path, *args: str) -> TextCommandResult:
    if GIT is None:
        raise RuntimeError("git is not on PATH")
    try:
        return run_command(
            [GIT, "-C", str(root), *args],
            allowed_executables=(GIT,),
            capture_output=True,
            text=True,
            timeout_seconds=GIT_TIMEOUT_SECONDS,
        )
    except CommandTimedOut as exc:
        raise RuntimeError(f"git {args[0]} timed out after {GIT_TIMEOUT_SECONDS}s") from exc


def _base_has_gate(root: Path, base_ref: str) -> bool:
    """Return False for a base revision that predates this checker.

    The distinction matters for the error path: ``cat-file -e`` returns a
    failure for both a missing path and an unresolvable revision, so the
    revision is verified separately before a missing checker is accepted.
    """
    present = _git(root, "cat-file", "-e", f"{base_ref}:{CHECKER_PATH}")
    if present.returncode == 0:
        return True
    resolved = _git(root, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    if resolved.returncode != 0:
        raise RuntimeError(resolved.stderr.strip() or f"cannot resolve {base_ref}")
    return False


def _tracked_paths(root: Path) -> set[str]:
    result = _git(root, "ls-files", "-z")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git ls-files failed")
    return {path for path in result.stdout.split("\0") if path}


def _new_fragments(root: Path, base_ref: str) -> list[str]:
    """Return added and renamed-to fragment paths.

    ``--name-status -z`` is needed rather than ``--name-only``: a rename has
    two paths, and only the destination is the new fragment.  ``--name-only``
    would also return the deleted source, which would then look like a missing
    fragment.
    """
    result = _git(
        root,
        "diff",
        "--name-status",
        "-z",
        "--diff-filter=AR",
        f"{base_ref}...HEAD",
        "--",
        FRAGMENT_ROOT,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"cannot diff against {base_ref}")

    fields = result.stdout.split("\0")
    fragments: list[str] = []
    index = 0
    while index + 1 < len(fields):
        status = fields[index]
        if not status:
            break
        if status[0] in {"R", "C"}:
            if index + 2 >= len(fields):
                break
            _old_path = fields[index + 1]
            new_path = fields[index + 2]
            index += 3
            if _is_fragment(new_path):
                fragments.append(new_path)
        else:
            path = fields[index + 1]
            index += 2
            if _is_fragment(path):
                fragments.append(path)
    return sorted(set(fragments))


def _is_fragment(relative: str) -> bool:
    parts = relative.split("/")
    if len(parts) != FRAGMENT_PARTS or parts[0] != FRAGMENT_ROOT or parts[1] not in SECTIONS:
        return False
    name = parts[2]
    return name.endswith(".md") and not name.startswith(".") and name != "_pre_fragment_legacy.md"


def _without_code(text: str) -> str:
    """Drop comments, fenced/indented code, raw ``<pre>`` and inline code."""
    text = HTML_COMMENT.sub("", text)
    text = HTML_PRE_BLOCK.sub("", text)
    text = HTML_PRE_UNCLOSED.sub("", text)

    lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    indented = False
    previous_blank = True
    for line in text.splitlines(keepends=True):
        if fence_char is not None:
            close = FENCE_CLOSE.match(line)
            if close and close.group(1)[0] == fence_char and len(close.group(1)) >= fence_len:
                fence_char = None
            previous_blank = False
            continue

        if indented:
            if line.strip() == "" or line.startswith(("    ", "\t")):
                previous_blank = line.strip() == ""
                continue
            indented = False

        open_fence = FENCE_OPEN.match(line)
        if open_fence and not (open_fence.group(1)[0] == "`" and "`" in open_fence.group(2)):
            fence_char = open_fence.group(1)[0]
            fence_len = len(open_fence.group(1))
            previous_blank = False
            continue

        if previous_blank and line.startswith(("    ", "\t")):
            indented = True
            previous_blank = False
            continue

        lines.append(line)
        previous_blank = line.strip() == ""

    return INLINE_CODE.sub("", "".join(lines))


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", " ", label.strip()).casefold()


def _reference_definitions(text: str) -> dict[str, str]:
    """Map reference labels to their destinations (first definition wins)."""
    definitions: dict[str, str] = {}
    for match in REFERENCE_DEFINITION.finditer(text):
        label = _normalize_label(match.group(1))
        target = match.group(2) or match.group(3) or ""
        if label and target and label not in definitions:
            definitions[label] = target
    return definitions


def _escaped(text: str, index: int) -> bool:
    """Return true when the character at ``index`` has an odd run of backslashes."""
    backslashes = 0
    index -= 1
    while index >= 0 and text[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _inline_destination(text: str, start: int) -> str | None:
    """Read a balanced inline-link destination, including parentheses."""
    if start < len(text) and text[start] == "<":
        end = text.find(">", start + 1)
        return text[start + 1 : end] if end != -1 else None

    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return text[start:index]
            depth -= 1
        elif char == "\n":
            return None
        index += 1
    return None


def _link_target(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("<") and ">" in raw:
        raw = raw[1 : raw.index(">")]
    else:
        raw = raw.split(maxsplit=1)[0] if raw else ""
    return re.sub(r"\\([\\()\[\]])", r"\1", raw)


def _markdown_links(text: str) -> list[str]:
    """Return inline, full/collapsed and shortcut reference link destinations."""
    definitions = _reference_definitions(text)
    links: list[str] = []
    for match in INLINE_LINK_START.finditer(text):
        if _escaped(text, match.start()):
            continue
        target = _inline_destination(text, match.end())
        if target is not None:
            links.append(_link_target(target))
    for text_label, reference_label in REFERENCE_LINK.findall(text):
        label = _normalize_label(reference_label or text_label)
        target = definitions.get(label)
        if target is not None:
            links.append(_link_target(target))
    for text_label in SHORTCUT_LINK.findall(text):
        target = definitions.get(_normalize_label(text_label))
        if target is not None:
            links.append(_link_target(target))
    return links


def _candidate_paths(target: str) -> list[str]:
    """Return repository-relative paths for a link as rendered in CHANGELOG.md.

    Fragments are copied into the repository-root changelog, so a fragment-
    relative target such as ``../../docs/evidence.md`` would render as a broken
    link.  Only root-relative paths are evidence.
    """
    target = target.split("#", 1)[0].split("?", 1)[0].replace("\\", "/")
    if not target or target.startswith("#"):
        return []
    if target.lower().startswith(("http://", "https://", "mailto:", "www.")):
        return []
    if target.startswith("/"):
        # A leading slash is a site-root link, not a repository-relative path.
        return []

    normalized = posixpath.normpath(target)
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        return []
    return [normalized]


def _is_tracked(candidate: str, tracked: set[str]) -> bool:
    return candidate in tracked


def _is_evidence(candidate: str, tracked: set[str]) -> bool:
    """A fragment cannot use itself or another fragment as its evidence."""
    if candidate in ("CHANGELOG.md", FRAGMENT_ROOT):
        return False
    if candidate.startswith(FRAGMENT_ROOT + "/"):
        return False
    return _is_tracked(candidate, tracked)


def _finding(path: Path, root: Path, tracked: set[str]) -> str | None:
    text = _without_code(path.read_text(encoding="utf-8"))
    links = _markdown_links(text)
    evidence = [
        target
        for target in links
        if any(_is_evidence(candidate, tracked) for candidate in _candidate_paths(target))
    ]
    if evidence:
        return None
    relative = path.relative_to(root).as_posix()
    if not links:
        return f"{relative}: no Markdown link; link the tracked file, workflow, test or ADR it describes"
    return (
        f"{relative}: none of its links points at a tracked file, workflow, test or ADR "
        f"(checked {len(links)} link(s))"
    )


def check(root: Path, base_ref: str) -> tuple[list[str], bool]:
    """Return findings and whether the base predates the gate."""
    if not _base_has_gate(root, base_ref):
        return [], True
    tracked = _tracked_paths(root)
    findings: list[str] = []
    for relative in _new_fragments(root, base_ref):
        path = root / relative
        if not path.is_file():
            findings.append(f"{relative}: added fragment is missing from the working tree")
            continue
        finding = _finding(path, root, tracked)
        if finding is not None:
            findings.append(finding)
    return findings, False


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="repository root (default: derived from this script)",
    )
    parser.add_argument(
        "--base-ref",
        required=True,
        help="base revision for the pull request diff, e.g. the base branch SHA",
    )
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        print(f"check-changelog-fragment-links: root not found: {args.root}", file=sys.stderr)
        return 2

    try:
        findings, grandfathered = check(args.root, args.base_ref)
    except (OSError, RuntimeError) as exc:
        print(f"check-changelog-fragment-links: {exc}", file=sys.stderr)
        return 2

    if grandfathered:
        print("check-changelog-fragment-links: OK (base predates the gate; skipped)")
        return 0

    if findings:
        print(
            "::error title=changelog fragment evidence::new fragments need a tracked evidence link",
            file=sys.stderr,
        )
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        return 1

    print("check-changelog-fragment-links: OK (no unlinked new fragments)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
