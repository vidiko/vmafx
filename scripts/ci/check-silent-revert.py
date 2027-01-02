#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Detect merges that silently revert work already on the target branch (ADR-1284).

A pull request can remove work from ``master`` without any hunk in its review
diff looking like a removal of somebody else's commit.  The observed shape in
this fork (``.workingdir/evidence/silent-reverts-2026-09-18.md``) is a branch
whose *own* tree carries an older copy of a file — a rebase conflict resolved by
taking the stale side, or a squash built from a stale worktree.  The merge then
rewinds that file and nothing fails: the PR is green, the diff reads as the
branch's own work, and the reverted commit stays in ``git log`` so every later
audit believes the change is still in tree.

The gate answers one question: **what would this merge remove from the target
that the branch never set out to touch?**  It runs four detectors over the real
merge result (``git merge-tree --write-tree``), never over the branch tree
alone, so a file the branch does not touch can never be reported:

``rewind``
    The merged blob for a path is byte-identical to an *older* blob that path
    had on the target's own history, while the target's current blob differs.
    The merge resets the file to a historical state.  This is the detector that
    catches a rebased branch — for those, intent and effect are the same diff,
    so only history can tell that the content is old.

``reverse-hunk``
    The merge undoes a specific target commit: it removes the lines that commit
    added (the ones still live in the target) and restores the lines it
    deleted.  Catches partial rewinds that leave the rest of the file current.

``dropped``
    The merge loses lines the target had — gone from the merged file — that no
    non-merge commit on the branch ever removed.  Fires when a merge commit
    *inside* the branch resolved a conflict against the target.

``resurrected``
    The mirror image: the merge introduces lines the target does not have and
    no non-merge commit on the branch ever added — text the target had deleted,
    coming back.  This is the principle of
    ``~/.cache/vmafx-tools/check-resurrected.py`` (post-restack audit) lifted to
    a base/head pair.

``dropped`` and ``resurrected`` are quiet for a cleanly rebased branch by
construction; ``rewind`` and ``reverse-hunk`` are the detectors that cover that
case.  All four are reported together.

Deliberate reverts are declared, not silenced: a ``revert:`` Conventional-Commit
title, or ``reverts: #N`` / ``intentional revert: <reason>`` in the PR body,
turns findings into notices.

Fails closed.  Anything that makes the analysis unsound — an unresolvable ref,
no merge base, a conflicting merge, a git too old for ``merge-tree
--write-tree`` or NUL-delimited ``cat-file -Z`` — exits non-zero rather than
reporting "clean".

Exit codes: 0 clean (or declared), 1 findings, 2 usage / unanalysable.
"""

from __future__ import annotations

import argparse
import collections
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
safe_subprocess = importlib.import_module("scripts.lib.safe_subprocess")

# Resolved once: an absolute path keeps the invocation independent of whatever
# PATH the caller (a CI step, a Makefile recipe, a hook) happens to export.
GIT = shutil.which("git") or "/usr/bin/git"
GIT_TIMEOUT_S = 60
RAW_GIT_MAX_OUTPUT_BYTES = 256 * 1_048_576

# Paths whose content is rendered from elsewhere in the tree.  A "rewind" there
# is a regeneration artefact, not a lost commit; the generator's input is what
# the gate protects.
GENERATED_PREFIXES = (
    "docs/adr/by-tag/",
    "docs/adr/README.md",
    "docs/adr/titles.md",
    "docs/research/titles.md",
    "CHANGELOG.md",
    "docs/development/cross-backend-exact-twins.md",
    "mkdocs.yml",
    ".standards-baseline.json",
    "scripts/ci/tidy-baseline-",
)

# An intended reversal is declared in the tree, not argued in a PR comment.
# Each entry names the superseding ADR, the target commit whose hunks the merge
# undoes, the exact paths, and a regex every matched line must satisfy — so an
# entry covers one migration and nothing else that happens to touch the same
# file. A per-PR `revert:` declaration still exists for one-off reverts; this
# file is for a reversal the tree itself documents.
ALLOWLIST_PATH = Path("scripts/ci/silent-revert-allowlist.json")

# A line only counts as evidence of a revert when it carries enough text to be
# unique.  `}`, `*/`, `#endif` and friends match everywhere and would make the
# set arithmetic fire on unrelated edits.
MIN_EVIDENCE_LEN = 6
MIN_EVIDENCE_LINES = 2
LS_TREE_FIELDS = 3
SUBMODULE_PREFIX = "commit "

# Conflict markers are never content worth protecting: `scripts/ci/
# check-conflict-markers.sh` exists because master has carried them before
# (`0c494cca0` left three in core/src/feature/cuda/integer_vif_cuda.c), and a
# PR that deletes them must not read as a revert.
CONFLICT_MARKER = re.compile(r"^(<{7}|={7}|>{7})(\s|$)")

DECLARED_PATTERNS = (
    re.compile(r"\breverts:\s*#\d+", re.IGNORECASE),
    re.compile(r"\bintentional revert:\s*(?!REASON\b)\S+", re.IGNORECASE),
)

# A caller (a Git hook) can export location overrides that would redirect
# ``git -C <root>`` at another repository.  Every Git call strips these.
_GIT_LOCATION_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_SHALLOW_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_ATTR_SOURCE",
    }
)


def _git_environment() -> dict[str, str]:
    """Return the process environment without ambient Git location overrides."""
    return {key: value for key, value in os.environ.items() if key not in _GIT_LOCATION_VARS}


Lines = collections.Counter[str]
FileLines = dict[str, Lines]


class GitError(RuntimeError):
    """A git invocation the analysis cannot proceed without has failed."""


class DiffHeaderError(RuntimeError):
    """A file header in ``git diff`` output cannot be read unambiguously."""


class Repo:
    """Read-only git accessor rooted at one working tree."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def run(
        self,
        *args: str,
        check: bool = True,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Invoke git with a fixed argv (never a shell) and return the result."""
        try:
            proc = subprocess.run(  # noqa: S603 -- fixed argv list, no shell, no user string splicing
                [GIT, "-C", str(self.root), *args],
                env=_git_environment(),
                input=input_text,
                capture_output=True,
                text=True,
                # git content is bytes: a file auto-detected as text may hold any
                # byte (a flat-grey raw frame is all 0x80). Strict UTF-8 decoding
                # crashed the gate; surrogateescape keeps every byte and compares
                # removed and added lines exactly.
                encoding="utf-8",
                errors="surrogateescape",
                check=False,
                timeout=GIT_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {' '.join(args)} timed out after {GIT_TIMEOUT_S}s") from exc
        if check and proc.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return proc

    def out(self, *args: str) -> str:
        return self.run(*args).stdout

    def run_bytes(
        self,
        *args: str,
        check: bool = True,
        input_text: str | None = None,
    ) -> Any:
        """Invoke Git through the bounded wrapper and keep stdout as raw bytes."""
        data = input_text.encode("utf-8", "surrogateescape") if input_text is not None else None
        try:
            proc = safe_subprocess.run(
                [GIT, "-C", str(self.root), *args],
                allowed_executables=(GIT,),
                cwd=self.root,
                env=_git_environment(),
                input_data=data,
                capture_output=True,
                text=False,
                check=False,
                timeout_seconds=GIT_TIMEOUT_S,
                max_output_bytes=RAW_GIT_MAX_OUTPUT_BYTES,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise GitError(f"git {' '.join(args)} failed: {exc}") from exc
        if check and proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", "replace").strip()
            raise GitError(f"git {' '.join(args)} failed ({proc.returncode}): {stderr}")
        return proc

    def resolve(self, ref: str) -> str:
        proc = self.run("rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
        if proc.returncode != 0:
            raise GitError(f"cannot resolve {ref!r} to a commit in {self.root}")
        return proc.stdout.strip()

    def blob(self, tree_ish: str, path: str) -> str | None:
        """Return the blob SHA for *path* in *tree_ish*, or None when absent."""
        proc = self.run("rev-parse", "--verify", f"{tree_ish}:{path}", check=False)
        return proc.stdout.strip() if proc.returncode == 0 else None

    def blob_lines(self, tree_ish: str, path: str) -> set[str]:
        proc = self.run_bytes("show", f"{tree_ish}:{path}", check=False)
        if proc.returncode != 0:
            return set()
        text = proc.stdout.decode("utf-8", "surrogateescape")
        return {line.rstrip() for line in text.split("\n")}


def is_generated(path: str) -> bool:
    return path.startswith(GENERATED_PREFIXES)


def is_evidence(line: str) -> bool:
    """True when a line is distinctive enough to key set arithmetic on."""
    stripped = line.strip()
    if CONFLICT_MARKER.match(stripped):
        return False
    return len(stripped) >= MIN_EVIDENCE_LEN and any(ch.isalnum() for ch in stripped)


_GIT_OCTAL_DIGITS = 3
_GIT_MAX_BYTE = 0xFF
_GIT_QUOTED_PATH_MIN_LEN = 2

_GIT_ESCAPE_BYTES = {
    "a": b"\a",
    "b": b"\b",
    "t": b"\t",
    "n": b"\n",
    "v": b"\v",
    "f": b"\f",
    "r": b"\r",
    '"': b'"',
    "\\": b"\\",
}


def _decode_git_escape(token: str, index: int) -> tuple[bytes, int]:
    """Decode one backslash escape from a Git C-style quoted path."""
    escape = token[index]
    mapped = _GIT_ESCAPE_BYTES.get(escape)
    if mapped is not None:
        return mapped, index + 1
    digits = token[index : index + 3]
    if (
        escape not in "01234567"
        or len(digits) != _GIT_OCTAL_DIGITS
        or any(ch not in "01234567" for ch in digits)
    ):
        raise DiffHeaderError(f"unreadable escape in quoted diff path: {token!r}")
    value = int(digits, 8)
    if value > _GIT_MAX_BYTE:
        raise DiffHeaderError(f"octal escape out of range in quoted diff path: {token!r}")
    return bytes([value]), index + 3


def _unquote_git_path(token: str) -> str:
    """Decode a Git C-style quoted path (including octal UTF-8 bytes)."""
    if not token.startswith('"') or len(token) < _GIT_QUOTED_PATH_MIN_LEN:
        raise DiffHeaderError(f"unreadable quoted diff path: {token!r}")
    data = bytearray()
    index = 1
    while index < len(token):
        char = token[index]
        if char == '"':
            if token[index + 1 :] not in ("", "\t"):
                raise DiffHeaderError(f"unexpected text after quoted diff path: {token!r}")
            return data.decode("utf-8", "surrogateescape")
        if char != "\\":
            data.extend(char.encode("utf-8", "surrogateescape"))
            index += 1
            continue
        index += 1
        if index >= len(token):
            break
        chunk, index = _decode_git_escape(token, index)
        data.extend(chunk)
    raise DiffHeaderError(f"unterminated quoted diff path: {token!r}")


def _merge_header_paths(
    old_path: str | None,
    new_path: str | None,
    rename_from: str | None,
    rename_to: str | None,
) -> str | None:
    """Return the path named by both sides of a ``---``/``+++`` header pair.

    A rename-and-edit diff carries the old path on ``---`` and the new path on
    ``+++``.  That mismatch is valid only when it matches the preceding
    ``rename from``/``rename to`` pair; any other mismatch still fails closed.
    """
    if old_path is not None and new_path is not None and old_path != new_path:
        if rename_from != old_path or rename_to != new_path:
            raise DiffHeaderError(f"mismatched diff header paths: {old_path!r} != {new_path!r}")
    return new_path if new_path is not None else old_path


def _parse_header_path(line: str, marker: str) -> str | None:
    """Extract the repo path from a ``---`` or ``+++`` diff header."""
    rest = line[len(marker) :]
    if rest == "/dev/null":
        return None
    if not rest:
        raise DiffHeaderError(f"unreadable diff header: {line!r}")
    raw = _unquote_git_path(rest) if rest.startswith('"') else rest.removesuffix("\t")
    prefix = "a/" if marker == "--- " else "b/"
    if not raw.startswith(prefix) or raw == prefix:
        raise DiffHeaderError(f"unreadable diff header: {line!r}")
    return raw[len(prefix) :]


def _parse_rename_path(line: str, marker: str) -> str:
    """Extract the repo path from a ``rename from``/``rename to`` metadata line."""
    rest = line[len(marker) :]
    if not rest:
        raise DiffHeaderError(f"unreadable rename header: {line!r}")
    return _unquote_git_path(rest) if rest.startswith('"') else rest.removesuffix("\t")


def _count_diff_line(added: FileLines, removed: FileLines, path: str, line: str) -> None:
    if line.startswith("+"):
        added[path][line[1:].rstrip()] += 1
    elif line.startswith("-"):
        removed[path][line[1:].rstrip()] += 1


def parse_diff_details(
    diff: str,
) -> tuple[FileLines, FileLines, list[tuple[str, str]]]:
    """Split a ``-U0`` diff into line bags plus its rename pairs.

    Git may quote paths containing non-ASCII bytes, quotes or backslashes and
    appends a tab to unquoted paths containing spaces.  Every ``---``/``+++``
    header must decode cleanly; a header that cannot be read aborts the run so
    the affected file is never silently skipped.
    """
    added: FileLines = collections.defaultdict(Lines)
    removed: FileLines = collections.defaultdict(Lines)
    old_path: str | None = None
    new_path: str | None = None
    path: str | None = None
    rename_from: str | None = None
    rename_to: str | None = None
    renames: list[tuple[str, str]] = []
    in_hunk = False
    old_seen = False
    new_seen = False

    def flush_rename() -> None:
        if rename_from is not None and rename_to is not None:
            renames.append((rename_from, rename_to))

    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            flush_rename()
            old_path = new_path = path = None
            rename_from = rename_to = None
            in_hunk = old_seen = new_seen = False
        elif not in_hunk and line.startswith("rename from "):
            rename_from = _parse_rename_path(line, "rename from ")
        elif not in_hunk and line.startswith("rename to "):
            rename_to = _parse_rename_path(line, "rename to ")
        elif not in_hunk and line.startswith("--- "):
            old_seen = True
            old_path = _parse_header_path(line, "--- ")
            path = _merge_header_paths(old_path, new_path, rename_from, rename_to)
        elif not in_hunk and line.startswith("+++ "):
            new_seen = True
            new_path = _parse_header_path(line, "+++ ")
            path = _merge_header_paths(old_path, new_path, rename_from, rename_to)
        elif line.startswith("@@"):
            if path is None:
                raise DiffHeaderError(f"diff hunk has no readable file header: {line!r}")
            if not (old_seen and new_seen):
                raise DiffHeaderError(f"diff hunk requires both file headers: {line!r}")
            in_hunk = True
        elif not in_hunk and line.startswith(("---", "+++")):
            raise DiffHeaderError(f"unreadable diff header: {line!r}")
        elif in_hunk and path is not None and not is_generated(path):
            _count_diff_line(added, removed, path, line)
    flush_rename()
    return dict(added), dict(removed), renames


def parse_diff(diff: str) -> tuple[FileLines, FileLines]:
    """Split a ``-U0`` unified diff into per-file added and removed line bags."""
    added, removed, _renames = parse_diff_details(diff)
    return added, removed


DIFF_FLAGS = (
    "--no-color",
    "--find-renames",
    "--no-ext-diff",
    "--submodule=short",
    "--ignore-submodules=none",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "-U0",
)


def diff_details(
    repo: Repo,
    before: str,
    after: str,
    *,
    attr_source: str | None = None,
) -> tuple[FileLines, FileLines, list[tuple[str, str]]]:
    args: tuple[str, ...] = ("diff", *DIFF_FLAGS, before, after)
    if attr_source is not None:
        args = (f"--attr-source={attr_source}", *args)
    diff = repo.run_bytes(*args).stdout.decode("utf-8", "surrogateescape")
    return parse_diff_details(diff)


def diff_pair(repo: Repo, before: str, after: str) -> tuple[FileLines, FileLines]:
    added, removed, _renames = diff_details(repo, before, after)
    return added, removed


def _tree_blobs(repo: Repo, treeish: str) -> dict[str, str]:
    """Map every file path in *treeish* to its blob SHA without path quoting."""
    out = repo.run_bytes("ls-tree", "-r", "-z", treeish).stdout.decode("utf-8", "surrogateescape")
    blobs: dict[str, str] = {}
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, tab, path = entry.partition("\t")
        if not tab or not path:
            raise GitError(f"cannot parse ls-tree record: {entry!r}")
        fields = meta.split()
        if len(fields) < LS_TREE_FIELDS:
            raise GitError(f"cannot parse ls-tree record: {entry!r}")
        if fields[1] == "blob":
            blobs[path] = fields[2]
        elif fields[1] == "commit":
            blobs[path] = f"{SUBMODULE_PREFIX}{fields[2]}"
    return blobs


def _path_attributes(repo: Repo, paths: set[str], attr_source: str) -> tuple[set[str], set[str]]:
    """Return (binary paths, forced-text paths) from the target tree's attributes."""
    if not paths:
        return set(), set()
    proc = repo.run_bytes(
        f"--attr-source={attr_source}",
        "check-attr",
        "-z",
        "--stdin",
        "binary",
        "diff",
        input_text="\0".join(sorted(paths)) + "\0",
    )
    tokens = proc.stdout.decode("utf-8", "surrogateescape").split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 3:
        raise GitError(f"git check-attr returned malformed output: {proc.stdout!r}")
    binary: set[str] = set()
    forced_text: set[str] = set()
    for index in range(0, len(tokens), 3):
        path, attribute, value = tokens[index : index + 3]
        if attribute == "binary" and value == "set":
            binary.add(path)
        elif attribute == "diff":
            if value == "unset":
                binary.add(path)
            elif value == "set":
                forced_text.add(path)
    forced_text -= binary
    return binary, forced_text


def _submodule_line(blob: str) -> str | None:
    if blob.startswith(SUBMODULE_PREFIX):
        return f"Subproject commit {blob[len(SUBMODULE_PREFIX):]}"
    return None


def _blob_content_lines(repo: Repo, blob: str, *, force_text: bool = False) -> Lines | None:
    """Count a text blob's lines; return None for binary content."""
    if (line := _submodule_line(blob)) is not None:
        return Lines({line: 1})
    data = repo.run_bytes("cat-file", "blob", blob).stdout
    if not force_text and b"\x00" in data[:8000]:
        return None
    if not data:
        return Lines()
    text = data.decode("utf-8", "surrogateescape")
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return Lines(line.rstrip() for line in parts)


def _diff_blobs(
    repo: Repo, before_blob: str, after_blob: str, *, force_text: bool = False
) -> tuple[Lines, Lines]:
    """Return line-level added/removed bags for two blobs."""
    before_line = _submodule_line(before_blob)
    after_line = _submodule_line(after_blob)
    if before_line is not None or after_line is not None:
        if before_blob == after_blob:
            return Lines(), Lines()
        after = _blob_content_lines(repo, after_blob, force_text=force_text) or Lines()
        before = _blob_content_lines(repo, before_blob, force_text=force_text) or Lines()
        return after, before
    added: Lines = Lines()
    removed: Lines = Lines()
    args = ["diff", "--no-color", "--no-renames", "--no-ext-diff"]
    if force_text:
        args.append("--text")
    args.extend(["-U0", before_blob, after_blob])
    diff = repo.run_bytes(*args).stdout.decode("utf-8", "surrogateescape")
    in_hunk = False
    for line in diff.split("\n"):
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk:
            if line.startswith("+"):
                added[line[1:].rstrip()] += 1
            elif line.startswith("-"):
                removed[line[1:].rstrip()] += 1
    return added, removed


def _map_tree_paths(
    base_blobs: dict[str, str],
    merged_blobs: dict[str, str],
    path_renames: dict[str, str],
) -> tuple[dict[str, str], set[str]]:
    """Map each base path to its merged path through composed renames."""
    mapping: dict[str, str] = {}
    claimed: set[str] = set()
    for path in base_blobs:
        mapped = path_renames.get(path, path)
        if mapped not in merged_blobs:
            mapped = "" if path in path_renames else (path if path in merged_blobs else "")
        mapping[path] = mapped
        if mapped:
            claimed.add(mapped)
    return mapping, claimed


def _mapped_pairs(
    repo: Repo,
    base: str,
    path: str,
    mapped: str,
    merged_blobs: dict[str, str],
    claimed: set[str],
    window: int,
) -> list[tuple[str, str]]:
    """Return (destination, merged blob) pairs that base *path* maps to."""
    pairs = [(mapped, merged_blobs[mapped])]
    if mapped == path or path not in merged_blobs or path in claimed:
        return pairs
    if merged_blobs[path] in history_blobs(repo, base, path, window):
        pairs.append((path, merged_blobs[path]))
        claimed.add(path)
    return pairs


def _apply_blob_diff(
    repo: Repo,
    added: FileLines,
    removed: FileLines,
    destination: str,
    before_blob: str,
    after_blob: str,
    *,
    force_text: bool,
) -> None:
    if before_blob == after_blob:
        return
    pair_added, pair_removed = _diff_blobs(repo, before_blob, after_blob, force_text=force_text)
    added[destination] += pair_added
    removed[destination] += pair_removed


def _add_unclaimed_merged(
    repo: Repo,
    added: FileLines,
    merged_blobs: dict[str, str],
    claimed: set[str],
    binary: set[str],
    forced_text: set[str],
) -> None:
    for path in sorted(set(merged_blobs) - claimed):
        if is_generated(path) or path in binary:
            continue
        lines = _blob_content_lines(repo, merged_blobs[path], force_text=path in forced_text)
        if lines is not None:
            added[path] += lines


def _add_unmapped_removed(
    repo: Repo,
    removed: FileLines,
    base_blobs: dict[str, str],
    merged_blobs: dict[str, str],
    mapping: dict[str, str],
    active_renames: dict[str, str],
    binary: set[str],
    forced_text: set[str],
) -> None:
    for path in sorted(base_blobs):
        destination = active_renames.get(path, path)
        if (
            mapping[path]
            or is_generated(path)
            or is_generated(destination)
            or destination in binary
        ):
            continue
        lines = _blob_content_lines(repo, base_blobs[path], force_text=destination in forced_text)
        if lines is not None and path in merged_blobs:
            surviving = _blob_content_lines(
                repo, merged_blobs[path], force_text=path in forced_text
            )
            if surviving is not None:
                lines -= surviving
        if lines:
            removed[destination] += lines


def diff_mapped_trees(
    repo: Repo,
    base: str,
    merged: str,
    path_renames: dict[str, str],
    window: int,
) -> tuple[FileLines, FileLines, dict[str, str]]:
    """Diff base..merged while following renames, including filename swaps.

    Git's diffcore does not pair a two-file name swap (each old path still has
    a same-name new path), so a swapped-and-edited file looks like two edits.
    The branch's own rename history supplies the missing correspondence.
    Returns the added/removed bags and a merged-path -> base-path map so the
    history detectors can look up target blobs under the pre-rename path.
    """
    added: FileLines = collections.defaultdict(Lines)
    removed: FileLines = collections.defaultdict(Lines)
    sources: dict[str, str] = {}
    base_blobs = _tree_blobs(repo, base)
    merged_blobs = _tree_blobs(repo, merged)
    binary, forced_text = _path_attributes(repo, set(base_blobs) | set(merged_blobs), base)
    active_renames = {
        old: new
        for old, new in path_renames.items()
        if not (old in base_blobs and old in merged_blobs and base_blobs[old] == merged_blobs[old])
    }
    mapping, claimed = _map_tree_paths(base_blobs, merged_blobs, active_renames)
    for path in sorted(base_blobs):
        mapped = mapping[path]
        if not mapped or is_generated(mapped) or is_generated(path):
            continue
        if mapped in binary:
            continue
        pairs = _mapped_pairs(repo, base, path, mapped, merged_blobs, claimed, window)
        for destination, merged_blob in pairs:
            if destination in binary:
                continue
            if destination != path:
                sources.setdefault(destination, path)
            _apply_blob_diff(
                repo,
                added,
                removed,
                destination,
                base_blobs[path],
                merged_blob,
                force_text=destination in forced_text,
            )
    _add_unclaimed_merged(repo, added, merged_blobs, claimed, binary, forced_text)
    _add_unmapped_removed(
        repo, removed, base_blobs, merged_blobs, mapping, active_renames, binary, forced_text
    )
    return dict(added), dict(removed), sources


def merge_result_tree(repo: Repo, base: str, head: str) -> str:
    """Return the tree git would produce for a merge of *head* into *base*.

    This is the tree GitHub's squash-merge commits, so the gate measures the
    content that would actually land rather than the branch tree in isolation.
    """
    proc = repo.run("merge-tree", "--write-tree", base, head, check=False)
    if proc.returncode == 0:
        return proc.stdout.split("\n", 1)[0].strip()
    if proc.returncode == 1:
        conflicts = proc.stdout.strip().split("\n")
        raise GitError(
            "the merge does not resolve cleanly, so its result cannot be analysed.\n"
            "  Rebase the branch onto the target and re-run the gate.\n"
            "  git reported:\n    " + "\n    ".join(conflicts[:12])
        )
    raise GitError(
        "`git merge-tree --write-tree` failed (the gate requires git >= 2.42; "
        "merge-tree itself needs >= 2.38): " + (proc.stderr.strip() or f"exit {proc.returncode}")
    )


def _origin_paths(
    repo: Repo,
    parent: str,
    target_ref: str,
    cache: dict[str, set[str]],
) -> set[str]:
    """Paths on the target side reachable from *parent* before a rename."""
    anc = repo.run("merge-base", parent, target_ref, check=False)
    if anc.returncode == 1 and not anc.stdout.strip():
        return set()
    if anc.returncode != 0 or not anc.stdout.strip():
        raise GitError(
            f"git merge-base {parent} {target_ref} failed ({anc.returncode}): {anc.stderr.strip()}"
        )
    commit = anc.stdout.strip()
    if commit not in cache:
        cache[commit] = set(_tree_blobs(repo, commit))
    return cache[commit]


def _record_renames(
    pairs: list[tuple[str, str]],
    path_renames: dict[str, str],
    origin_paths: set[str] | None,
) -> None:
    """Apply a commit's rename pairs together so swaps keep their direction."""
    renames = {old: new for old, new in pairs if old != new}
    if not renames:
        return
    for key, current in list(path_renames.items()):
        if current in renames:
            path_renames[key] = renames[current]
    for old, new in renames.items():
        if origin_paths is None or old in origin_paths:
            path_renames.setdefault(old, new)


def _move_path_bags_batch(
    added: FileLines, removed: FileLines, pairs: list[tuple[str, str]]
) -> None:
    """Move bags for all rename pairs at once, snapshotting before cycles."""
    renames = {old: new for old, new in pairs if old != new}
    if not renames:
        return
    moved_added = {old: added.pop(old, None) for old in renames}
    moved_removed = {old: removed.pop(old, None) for old in renames}
    for old, new in renames.items():
        if moved_added[old] is not None:
            added.setdefault(new, Lines()).update(moved_added[old])
        if moved_removed[old] is not None:
            removed.setdefault(new, Lines()).update(moved_removed[old])


def _is_ancestor(repo: Repo, ancestor: str, descendant: str) -> bool:
    """True when *ancestor* is reachable from *descendant*; fail closed on errors."""
    proc = repo.run("merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if proc.returncode not in (0, 1):
        raise GitError(
            f"git merge-base --is-ancestor failed ({proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.returncode == 0


def _arrived_from_target_parent(old: str, new: str, target_trees: list[set[str]]) -> bool:
    """True when a skipped target merge parent already held *new* and not *old*."""
    return any(old not in tree and new in tree for tree in target_trees)


def _merge_renames(
    repo: Repo,
    rev: str,
    parents: list[str],
    merge_base: str,
    target_ref: str,
    attr_source: str | None,
    origin_cache: dict[str, set[str]],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], set[str]]:
    """Split merge-parent renames into bag moves and target-owned recordings."""
    moves: list[tuple[str, str]] = []
    recordable: list[tuple[str, str]] = []
    origin_paths: set[str] = set()
    target_trees: list[set[str]] = []
    other_parents: list[str] = []
    for parent in parents:
        if _is_ancestor(repo, parent, merge_base):
            target_trees.append(set(_tree_blobs(repo, parent)))
        else:
            other_parents.append(parent)
    for parent in other_parents:
        kept: list[tuple[str, str]] = []
        for old, new in diff_details(repo, parent, rev, attr_source=attr_source)[2]:
            if (old, new) not in moves:
                moves.append((old, new))
            if not _arrived_from_target_parent(old, new, target_trees):
                kept.append((old, new))
                if (old, new) not in recordable:
                    recordable.append((old, new))
        if kept:
            origin_paths |= _origin_paths(repo, parent, target_ref, origin_cache)
    return moves, recordable, origin_paths


def branch_changes(
    repo: Repo,
    merge_base: str,
    head: str,
    *,
    attr_source: str | None = None,
    target_ref: str | None = None,
) -> tuple[FileLines, FileLines, dict[str, str]]:
    """Union the non-merge commits' lines plus renames from every commit.

    Merge commits contribute only their rename pairs from parents that are not
    ancestors of the target merge base: a rename that reaches the branch
    through a merge still moves earlier intent and is recorded when its old path
    belonged to the target side, while a target-side parent diff describes
    target work and a conflict resolution is not work the branch set out to do
    (its lines are excluded so ``dropped`` / ``resurrected`` can see it).  A new
    rename pair is recorded only from a commit whose old path belonged to the
    target history reachable from its parent; otherwise a branch-local
    add-and-rename would capture the target's own later file at the old path.
    """
    added: FileLines = collections.defaultdict(Lines)
    removed: FileLines = collections.defaultdict(Lines)
    path_renames: dict[str, str] = {}
    origin_cache: dict[str, set[str]] = {}
    target = target_ref or merge_base
    revs = repo.out("rev-list", "--reverse", "--topo-order", f"{merge_base}..{head}").split()
    for rev in revs:
        parents = repo.out("show", "-s", "--format=%P", rev).split()
        if len(parents) > 1:
            commit_added: FileLines = {}
            commit_removed: FileLines = {}
            renames, recordable, origin_paths = _merge_renames(
                repo, rev, parents, merge_base, target, attr_source, origin_cache
            )
        else:
            commit_added, commit_removed, renames = diff_details(
                repo, f"{rev}^", rev, attr_source=attr_source
            )
            recordable = renames
            origin_paths = (
                _origin_paths(repo, f"{rev}^", target, origin_cache) if renames else set()
            )
        _move_path_bags_batch(added, removed, renames)
        _record_renames(recordable, path_renames, origin_paths)
        for path, lines in commit_added.items():
            added[path] += lines
        for path, lines in commit_removed.items():
            removed[path] += lines
    return dict(added), dict(removed), path_renames


def branch_intent(repo: Repo, merge_base: str, head: str) -> tuple[FileLines, FileLines]:
    """Return the branch intent bags for direct callers."""
    added, removed, _renames = branch_changes(repo, merge_base, head)
    return added, removed


def _history_rows(requests: list[bytes], revs: list[str], stdout: bytes) -> dict[str, str]:
    """Parse a NUL-delimited cat-file batch, rejecting unexpected responses."""
    if not stdout:
        rows: list[bytes] = []
    elif not stdout.endswith(b"\0"):
        raise GitError("git cat-file returned an unterminated history response")
    else:
        rows = stdout[:-1].split(b"\0")
    if len(rows) != len(requests):
        raise GitError(
            f"git cat-file returned {len(rows)} rows for {len(requests)} history queries"
        )
    seen: dict[str, str] = {}
    for request, rev, row in zip(requests, revs, rows, strict=True):
        if row == request + b" missing":
            continue
        blob = row.removesuffix(b" submodule")
        if not re.fullmatch(rb"[0-9a-f]{40,64}", blob):
            raise GitError(f"git cat-file returned an unexpected response: {row!r}")
        seen.setdefault(blob.decode("ascii"), rev)
    return seen


def history_blobs(repo: Repo, ref: str, path: str, window: int) -> dict[str, str]:
    """Map every blob *path* held over the last *window* commits to its commit."""
    revs = repo.out(
        "--literal-pathspecs", "log", f"--max-count={window}", "--format=%H", ref, "--", path
    ).split()
    if not revs:
        return {}
    encoded_path = path.encode("utf-8", "surrogateescape")
    requests = [rev.encode("ascii") + b":" + encoded_path for rev in revs]
    query = b"".join(request + b"\0" for request in requests)
    try:
        proc = safe_subprocess.run(
            [GIT, "-C", str(repo.root), "cat-file", "--batch-check=%(objectname)", "-Z"],
            allowed_executables=(GIT,),
            cwd=repo.root,
            env=_git_environment(),
            input_data=query,
            capture_output=True,
            text=False,
            check=False,
            timeout_seconds=GIT_TIMEOUT_S,
            max_output_bytes=RAW_GIT_MAX_OUTPUT_BYTES,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise GitError(f"git cat-file failed: {exc}") from exc
    if proc.returncode != 0:
        raise GitError(
            f"git cat-file --batch-check -Z failed ({proc.returncode}): "
            + proc.stderr.decode("utf-8", "replace").strip()
        )
    return _history_rows(requests, revs, proc.stdout)


def commit_diffs(
    repo: Repo, ref: str, path: str, window: int, *, attr_source: str | None = None
) -> list[tuple[str, Lines, Lines]]:
    """Per-commit (sha, added, removed) bags for *path* over the last *window* commits."""
    args = (
        f"--attr-source={attr_source}" if attr_source is not None else None,
        "--literal-pathspecs",
        "log",
        f"--max-count={window}",
        "--format=__commit__ %H",
        "-p",
        *DIFF_FLAGS,
        ref,
        "--",
        path,
    )
    text = repo.run_bytes(*[arg for arg in args if arg is not None]).stdout.decode(
        "utf-8", "surrogateescape"
    )
    out: list[tuple[str, Lines, Lines]] = []
    sha = ""
    added: Lines = Lines()
    removed: Lines = Lines()
    in_hunk = False
    for line in text.split("\n"):
        if line.startswith("__commit__ "):
            if sha:
                out.append((sha, added, removed))
            sha, added, removed = line.split(" ", 1)[1].strip(), Lines(), Lines()
            in_hunk = False
        elif line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            added[line[1:].rstrip()] += 1
        elif in_hunk and line.startswith("-"):
            removed[line[1:].rstrip()] += 1
    if sha:
        out.append((sha, added, removed))
    return out


def ever_deleted(repo: Repo, ref: str, path: str, window: int) -> set[str]:
    """Lines *path* has lost at some point over the last *window* target commits.

    A resurrection is text the **target deleted** coming back.  Text that never
    stood on the target is new authorship, and a merge commit that writes its
    own conflict resolution produces exactly that: lines in the merge result,
    absent from the target, and absent from every non-merge branch commit
    because no single commit's diff contains them.  Without this set the
    ``resurrected`` arm could not tell the two apart and reported every such
    line — 55 of them in one HIP reconciliation — as recovered deleted text.
    """
    lost: set[str] = set()
    for _sha, _added, removed in commit_diffs(repo, ref, path, window, attr_source=ref):
        lost.update(line for line in removed if is_evidence(line))
    return lost


def subject(repo: Repo, sha: str) -> str:
    return repo.out("log", "-1", "--format=%s", sha).strip()


class Finding(dict[str, Any]):
    """One reported problem, JSON-serialisable for the ``--json`` report.

    ``lines`` is the excerpt a reader sees; ``evidence`` is every line the
    detector matched on.  The allowlist decides on the whole set, because a
    six-line excerpt would let an undeclared reversal ride into the merge
    behind a declared one that happens to sort first.
    """

    def __init__(
        self,
        kind: str,
        path: str,
        detail: str,
        lines: list[str],
        *,
        evidence: list[str] | None = None,
        undoes: str = "",
    ) -> None:
        super().__init__(
            kind=kind,
            path=path,
            detail=detail,
            lines=lines[:6],
            evidence=sorted(set(evidence if evidence is not None else lines)),
            undoes=undoes,
        )


def detect_rewind(
    repo: Repo,
    base: str,
    merged: str,
    effect: FileLines,
    paths: list[str],
    window: int,
    *,
    sources: dict[str, str] | None = None,
) -> list[Finding]:
    """Paths the merge resets to a blob they held earlier on the target's history."""
    findings = []
    for path in paths:
        source = (sources or {}).get(path, path)
        base_blob = repo.blob(base, source)
        merged_blob = repo.blob(merged, path)
        if base_blob is None or merged_blob is None or base_blob == merged_blob:
            continue
        # A rewind that costs the target no substantive line is not a loss:
        # dropping stray conflict markers resets a file to an older blob too.
        if not any(is_evidence(line) for line in effect.get(path, ())):
            continue
        history = history_blobs(repo, base, source, window)
        origin = history.get(merged_blob)
        if origin is None or origin == base:
            continue
        findings.append(
            Finding(
                "rewind",
                path,
                f"the merged file is byte-identical to its blob at {origin[:9]} "
                f"({subject(repo, origin)[:70]}), not to the target's current content",
                [f"merged blob {merged_blob[:9]} == blob at {origin[:9]}"],
            )
        )
    return findings


def _undone(
    live: set[str], removed_by: set[str], eff_removed: set[str], eff_added: set[str]
) -> bool:
    """True when the merge both deletes a commit's additions and restores its deletions.

    Both sides need ``MIN_EVIDENCE_LINES`` of their own.  A single restored line
    is what a *rewrite* of freshly added code looks like — ``04c6610ae``
    rewrote the file-header comment ``b14a718ed`` had written and happened to
    restore one line of the text before it — and calling that a revert costs
    more in noise than the one-line reversals it would buy.
    """
    if len(live) < MIN_EVIDENCE_LINES or not live <= eff_removed:
        return False
    if removed_by:
        return len(removed_by) >= MIN_EVIDENCE_LINES and removed_by <= eff_added
    # A pure-addition commit counts as undone only when the merge puts nothing
    # in its place; otherwise the same rewrite ambiguity applies.
    return not eff_added


def detect_reverse_hunk(
    repo: Repo,
    base: str,
    merged: str,
    effect: tuple[FileLines, FileLines],
    paths: list[str],
    window: int,
    *,
    sources: dict[str, str] | None = None,
) -> list[Finding]:
    """Target commits whose hunks the merge undoes without saying so."""
    eff_added, eff_removed = effect
    findings = []
    for path in paths:
        source = (sources or {}).get(path, path)
        # A path the merge deletes outright is not a *partial* rewind, and a
        # whole-file deletion is the loudest hunk a review diff has.  What
        # would make such a deletion silent is the branch not having asked for
        # it, and that is exactly what ``dropped`` measures: for a deletion the
        # branch declared, every line is in the branch's own removals, and for
        # one it did not, none of them are.  Reporting it here as well turned
        # every deliberate file removal into a reverse-hunk against whichever
        # commit last wrote the file.
        if repo.blob(merged, path) is None:
            continue
        removed = {line for line in eff_removed.get(path, ()) if is_evidence(line)}
        if not removed:
            continue
        added = {line for line in eff_added.get(path, ()) if is_evidence(line)}
        base_lines = repo.blob_lines(base, source)
        for sha, commit_added, commit_removed in commit_diffs(
            repo, base, source, window, attr_source=base
        ):
            live = {line for line in commit_added if is_evidence(line)} & base_lines
            deleted = {line for line in commit_removed if is_evidence(line)}
            if not _undone(live, deleted, removed, added):
                continue
            findings.append(
                Finding(
                    "reverse-hunk",
                    path,
                    f"the merge undoes {sha[:9]} ({subject(repo, sha)[:70]}): "
                    f"{len(live)} line(s) that commit added are removed"
                    + (f" and {len(deleted)} it deleted come back" if deleted else ""),
                    sorted(live),
                    evidence=sorted(live | deleted),
                    undoes=sha,
                )
            )
    return findings


def detect_unintended(
    repo: Repo,
    survivor: str,
    effect: FileLines,
    intent: FileLines,
    kind: str,
    detail: str,
    *,
    once_on: tuple[str, int] | None = None,
    sources: dict[str, str] | None = None,
) -> list[Finding]:
    """Lines the merge moves that no non-merge branch commit moved.

    A line is only reported when it is genuinely absent from *survivor* — the
    merged tree for ``dropped``, the target for ``resurrected``.  Without that
    check the detectors fire on a diff-alignment artefact: inserting text above
    a line makes the cumulative ``base..head`` diff re-pair that line as a
    delete plus an add, while no individual commit's diff shows the pair, so a
    line still present in both trees looks unintentionally moved.  Measured on
    a 48-commit stack, that artefact was the only thing these two detectors
    reported (``python/test/executor_test.py``, one class statement present in
    both trees).

    *once_on* — ``(ref, window)`` — adds the second half of the ``resurrected``
    definition: the line must also be text that *ref* once held and lost.  The
    docstring for that detector always said "text the target had deleted,
    coming back", but the code only ever asked whether the line was absent from
    the target now, which every line a merge commit authors also satisfies.
    ``dropped`` passes no *once_on*: a target line vanishing from the merge is
    a loss whatever its history.
    """
    findings = []
    for path, lines in sorted(effect.items()):
        extra = lines - intent.get(path, Lines())
        candidates = sorted(line for line in extra if is_evidence(line))
        if not candidates:
            continue
        source = (sources or {}).get(path, path)
        survivor_path = source if once_on is not None else path
        surviving = repo.blob_lines(survivor, survivor_path)
        evidence = [line for line in candidates if line not in surviving]
        if evidence and once_on is not None:
            ref, window = once_on
            lost = ever_deleted(repo, ref, source, window)
            evidence = [line for line in evidence if line in lost]
        if not evidence:
            continue
        findings.append(Finding(kind, path, f"{len(evidence)} line(s) {detail}", evidence))
    return findings


class AllowlistError(RuntimeError):
    """The in-tree allowlist is unusable, so no honest verdict can be reached."""


REQUIRED_ENTRY_KEYS = ("adr", "kind", "paths", "reason")


def load_allowlist(root: Path) -> list[dict[str, Any]]:
    """Read the declared-reversal entries the tree carries; absent means none.

    Fails closed on a malformed file. A gate that cannot read its own allowlist
    must not assume every finding is undeclared (it would block declared work)
    and must not assume every finding is declared (it would be the blanket
    disable this file exists to avoid).
    """
    path = root / ALLOWLIST_PATH
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise AllowlistError(f"{ALLOWLIST_PATH} cannot be read: {err}") from err
    if not isinstance(data, dict) or not isinstance(data.get("reversals", []), list):
        raise AllowlistError(f"{ALLOWLIST_PATH} must hold a `reversals` list")

    entries: list[dict[str, Any]] = []
    for index, entry in enumerate(data.get("reversals", [])):
        where = f"{ALLOWLIST_PATH} entry {index}"
        if not isinstance(entry, dict):
            raise AllowlistError(f"{where} is not an object")
        missing = [key for key in REQUIRED_ENTRY_KEYS if not entry.get(key)]
        if missing:
            raise AllowlistError(f"{where} is missing {', '.join(missing)}")
        if entry["kind"] not in ("rewind", "reverse-hunk", "dropped", "resurrected"):
            raise AllowlistError(f"{where} names no detector: {entry['kind']!r}")
        # Without a target commit a reverse-hunk entry would cover every past
        # commit that ever wrote those paths, which is a path exclusion wearing
        # an ADR number.
        if entry["kind"] == "reverse-hunk" and not entry.get("undoes"):
            raise AllowlistError(f"{where} is a reverse-hunk entry with no `undoes` commit")
        if not isinstance(entry["paths"], list) or not all(
            isinstance(item, str) for item in entry["paths"]
        ):
            raise AllowlistError(f"{where} must list `paths` as strings")
        try:
            entry["_evidence"] = re.compile(entry["evidence"]) if entry.get("evidence") else None
        except re.error as err:
            raise AllowlistError(f"{where} has an invalid `evidence` regex: {err}") from err
        entries.append(entry)
    return entries


def allowed_by(finding: Finding, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The entry that declares *finding*, or None when nothing in tree does.

    Every axis has to agree: the detector, the exact path, the commit being
    undone, and — when the entry constrains it — every single evidence line.
    An entry therefore covers one migration on one set of files; a later,
    different reversal of the same file still fails the gate.
    """
    for entry in entries:
        if finding["kind"] != entry["kind"] or finding["path"] not in entry["paths"]:
            continue
        undoes = entry.get("undoes", "")
        if undoes and not (finding["undoes"] or "").startswith(undoes):
            continue
        pattern = entry.get("_evidence")
        if pattern is not None and not all(pattern.search(line) for line in finding["evidence"]):
            continue
        return entry
    return None


def declared(title: str, body: str) -> str:
    """Return the declaration that exempts this change, or "" when undeclared."""
    if re.match(r"^revert[:(]", title.strip(), re.IGNORECASE):
        return "Conventional-Commit `revert:` title"
    stripped = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    for pattern in DECLARED_PATTERNS:
        match = pattern.search(stripped)
        if match:
            return match.group(0).strip()
    return ""


def require_git_version(repo: Repo) -> None:
    """Fail clearly unless Git supports ``--attr-source`` and ``cat-file -Z``."""
    proc = repo.run("--version", check=False)
    if proc.returncode != 0:
        raise GitError(f"cannot determine git version: {proc.stderr.strip()}")
    match = re.match(r"git version (\d+)\.(\d+)", proc.stdout)
    if match is None:
        raise GitError(f"cannot parse git version: {proc.stdout.strip()!r}")
    if (int(match.group(1)), int(match.group(2))) < (2, 42):
        raise GitError(
            f"git >= 2.42 is required (found {match.group(1)}.{match.group(2)}); "
            "the gate uses --attr-source and NUL-delimited cat-file -Z"
        )


def analyse(repo: Repo, base: str, head: str, window: int) -> list[Finding]:
    """Run every detector against the merge of *head* into *base*."""
    require_git_version(repo)
    merge_base = repo.run("merge-base", base, head, check=False)
    if merge_base.returncode != 0 or not merge_base.stdout.strip():
        raise GitError(
            f"no merge base between {base[:9]} and {head[:9]} — the histories are unrelated, "
            "so what the merge would remove cannot be established"
        )
    merged = merge_result_tree(repo, base, head)
    merge_base_commit = merge_base.stdout.strip()
    int_added, int_removed, branch_renames = branch_changes(
        repo, merge_base_commit, head, attr_source=base, target_ref=base
    )
    _, _, target_renames = diff_details(repo, head, merged, attr_source=base)
    _move_path_bags_batch(int_added, int_removed, target_renames)
    _record_renames(target_renames, branch_renames, None)
    _, _, base_renames = diff_details(repo, base, merged, attr_source=base)
    _record_renames(base_renames, branch_renames, None)
    eff_added, eff_removed, effect_sources = diff_mapped_trees(
        repo, base, merged, branch_renames, window
    )
    paths = sorted(set(eff_added) | set(eff_removed))
    return [
        *detect_rewind(repo, base, merged, eff_removed, paths, window, sources=effect_sources),
        *detect_reverse_hunk(
            repo,
            base,
            merged,
            (eff_added, eff_removed),
            paths,
            window,
            sources=effect_sources,
        ),
        *detect_unintended(
            repo,
            merged,
            eff_removed,
            int_removed,
            "dropped",
            "gone from the merge that the branch never removed",
        ),
        *detect_unintended(
            repo,
            base,
            eff_added,
            int_added,
            "resurrected",
            "the target once held and lost that the branch never added back",
            once_on=(base, window),
            sources=effect_sources,
        ),
    ]


def printable(text: str) -> str:
    """Escape surrogate bytes and line breaks so annotations cannot be injected."""
    escaped = text.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    return escaped.replace("\r", "\\r").replace("\n", "\\n")


def report(findings: list[Finding], note: str) -> None:
    """Print findings in GitHub-Actions annotation form."""
    by_kind: dict[str, list[Finding]] = collections.defaultdict(list)
    for finding in findings:
        by_kind[finding["kind"]].append(finding)
    for kind in ("rewind", "reverse-hunk", "dropped", "resurrected"):
        for finding in by_kind.get(kind, []):
            path = printable(finding["path"])
            detail = printable(finding["detail"])
            print(f"{note}title=Silent revert ({kind})::{path}: {detail}")
            for line in finding["lines"]:
                print(f"    {printable(line[:160])}")


EXPLAIN = """
A silent revert is not visible in the PR diff: the reverted commit stays in
`git log`, so every later audit believes the change is still in tree. See
ADR-1284 and docs/development/silent-revert-gate.md.

Fix the branch, do not annotate it:

  1. `git fetch origin && git rebase origin/master` — then re-inspect every
     hunk the rebase resolved. A file that came back whole is the tell.
  2. Re-run this gate: `make silent-revert-check`.

If the revert is intended, say so where a reviewer sees it: a `revert:`
Conventional-Commit title, or `reverts: #N` / `intentional revert: <reason>`
in the PR description.

If an accepted ADR is what supersedes the reverted work, declare it in the
tree instead: add an entry to scripts/ci/silent-revert-allowlist.json naming
the ADR, the detector, the commit being undone, the exact paths, and a regex
every line of the finding must match. See ADR-1291.
""".strip()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="check-silent-revert.py",
        description="Report work a merge would remove from its target without saying so.",
    )
    parser.add_argument("--base", default=os.environ.get("BASE_SHA", ""), help="target ref")
    parser.add_argument("--head", default=os.environ.get("HEAD_SHA", ""), help="branch ref")
    parser.add_argument("--repo", default=".", help="repository root (default: cwd)")
    parser.add_argument(
        "--history-window",
        type=int,
        default=40,
        help="commits of target history to inspect per path (default: 40)",
    )
    parser.add_argument("--body-file", help="file holding the PR description")
    parser.add_argument("--title", default=os.environ.get("PR_TITLE", ""), help="PR title")
    parser.add_argument("--json", dest="json_out", help="write the findings to this path as JSON")
    return parser.parse_args(argv)


def resolve_endpoints(repo: Repo, args: argparse.Namespace) -> tuple[str, str]:
    """Resolve the base/head pair, defaulting to origin/master..HEAD."""
    base = args.base or "origin/master"
    head = args.head or "HEAD"
    return repo.resolve(base), repo.resolve(head)


def report_declared(findings: list[Finding], allowlist: list[dict[str, Any]]) -> list[Finding]:
    """Print the findings the tree declares as notices; return the ones it does not."""
    blocking = []
    for finding in findings:
        entry = allowed_by(finding, allowlist)
        if entry is None:
            blocking.append(finding)
            continue
        print(
            f"::notice title=Declared reversal ({finding['kind']})::{printable(finding['path'])}: "
            f"{printable(finding['detail'])} — declared by {entry['adr']} in {ALLOWLIST_PATH}"
        )
    return blocking


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo = Repo(Path(args.repo).resolve())
    body = (
        Path(args.body_file).read_text(encoding="utf-8")
        if args.body_file
        else os.environ.get("PR_BODY", "")
    )

    try:
        allowlist = load_allowlist(repo.root)
        base, head = resolve_endpoints(repo, args)
        findings = analyse(repo, base, head, max(1, args.history_window))
    except (GitError, AllowlistError, DiffHeaderError) as err:
        print(f"::error title=Silent-revert gate could not run::{printable(str(err))}")
        return 2

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")

    if not findings:
        print(
            f"check-silent-revert: clean — merging {head[:9]} into {base[:9]} removes no target work."
        )
        return 0

    exemption = declared(args.title, body)
    if exemption:
        report(findings, "::notice ")
        print(f"check-silent-revert: {len(findings)} finding(s), declared by {exemption} — PASS.")
        return 0

    blocking = report_declared(findings, allowlist)
    if not blocking:
        print(
            f"check-silent-revert: {len(findings)} finding(s) merging {head[:9]} into "
            f"{base[:9]}, every one declared in {ALLOWLIST_PATH} — PASS."
        )
        return 0

    report(blocking, "::error ")
    print(
        f"\ncheck-silent-revert: {len(blocking)} undeclared finding(s) merging "
        f"{head[:9]} into {base[:9]}"
        + (
            f" ({len(findings) - len(blocking)} declared)."
            if len(blocking) != len(findings)
            else "."
        )
    )
    print(EXPLAIN)
    return 1


if __name__ == "__main__":
    sys.exit(main())
