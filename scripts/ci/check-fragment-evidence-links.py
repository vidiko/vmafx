#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Refuse changelog fragments whose claims link no tracked evidence.

A fragment under ``changelog.d/<type>/`` states what a change does, and the rendered
``CHANGELOG.md`` carries that claim to readers, so the fragment links the tracked file or
test that shows it. A fragment is linked when its text holds a Markdown link
``[text](target)`` whose target is a path in the repository (no URL scheme, not a bare
``#anchor``) that exists; the render places fragments in the root ``CHANGELOG.md``, so
targets are relative to the repository root.

Fragments written before this check are listed in
``.config/lint-exceptions.d/changelog-fragment-evidence-link.toml`` (format and expiry:
``scripts/ci/lint_exceptions.py``) until the next release cut archives them. A listed
fragment passes while it is unchanged. Once it changes (it is staged, or pre-commit runs on
a pull request's changed files and sets ``PRE_COMMIT_FROM_REF``), it must gain its link and
leave the list in the same commit.

Exit 0 when every fragment passes, 1 on a finding, 2 when Git cannot be read.
"""

from __future__ import annotations

import itertools
import os
import re
import sys
from collections.abc import Collection, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lint_exceptions  # noqa: E402  # the shared exception list reader, beside this file

from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

RULE = "changelog-fragment-evidence-link"
LIST_FILE = lint_exceptions.LIST_DIR / f"{RULE}.toml"
LINK = re.compile(r"\[[^\]\n]*\]\(\s*<?([^)\s>]+)")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
MAX_LINKS = 256


def link_targets(text: str) -> list[str]:
    """The targets of the Markdown links in ``text``, at most ``MAX_LINKS``."""
    return [match.group(1) for match in itertools.islice(LINK.finditer(text), MAX_LINKS)]


def names_tracked_path(target: str, root: Path) -> bool:
    """True when ``target`` is a repository path (no scheme, no bare anchor) that exists."""
    if SCHEME.match(target) or target.startswith("#"):
        return False
    path = target.split("#", 1)[0].split("?", 1)[0].removeprefix("./")
    if not path or path.startswith("/"):
        return False
    candidate = (root / path).resolve()
    return candidate.is_relative_to(root.resolve()) and candidate.exists()


def is_linked(text: str, root: Path) -> bool:
    """True when ``text`` links at least one existing repository path."""
    return any(names_tracked_path(target, root) for target in link_targets(text))


def staged_paths(root: Path) -> frozenset[str] | None:
    """Repository-relative paths staged for the next commit, or ``None`` when Git fails."""
    result = run_command(
        ["git", "diff", "--cached", "--name-only", "-z"],
        allowed_executables=("git",),
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout_seconds=30,
    )
    if result.returncode != 0:
        return None
    return frozenset(name for name in result.stdout.split("\0") if name)


def fragment_finding(path: str, root: Path) -> str:
    """The finding for an unlisted fragment, or an empty string when it is linked."""
    try:
        text = (root / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"{path}: unreadable: {exc}"
    if is_linked(text, root):
        return ""
    return (
        f"{path}: no link to tracked evidence; link the file or test that shows the claim, "
        "for example [`name`](scripts/ci/name.py)"
    )


def findings(
    paths: Sequence[str], root: Path, changed: Collection[str], from_ref: bool
) -> list[str]:
    """Findings for ``paths``: unlinked fragments and changed fragments still on the list."""
    relative = [lint_exceptions.relative(path, root) for path in paths]
    unlisted = set(lint_exceptions.still_read(RULE, relative, root))
    found: list[str] = []
    for path in relative:
        if path not in unlisted:
            if from_ref or path in changed:
                found.append(
                    f"{path}: changed while listed in {LIST_FILE}; add its evidence link and "
                    "remove its entry in the same commit"
                )
            continue
        finding = fragment_finding(path, root)
        if finding:
            found.append(finding)
    return found


def main(argv: Sequence[str] | None = None) -> int:
    """Check the fragment paths pre-commit passes."""
    paths = list(sys.argv[1:] if argv is None else argv)
    if not paths:
        return 0
    changed = staged_paths(ROOT)
    if changed is None:
        print("check-fragment-evidence-links: git diff --cached failed", file=sys.stderr)
        return 2
    found = findings(paths, ROOT, changed, bool(os.environ.get("PRE_COMMIT_FROM_REF")))
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
