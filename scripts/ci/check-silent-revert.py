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
--write-tree`` — exits non-zero rather than reporting "clean".

Exit codes: 0 clean (or declared), 1 findings, 2 usage / unanalysable.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

# Resolved once: an absolute path keeps the invocation independent of whatever
# PATH the caller (a CI step, a Makefile recipe, a hook) happens to export.
GIT = shutil.which("git") or "/usr/bin/git"
GIT_TIMEOUT_S = 60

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

# Conflict markers are never content worth protecting: `scripts/ci/
# check-conflict-markers.sh` exists because master has carried them before
# (`0c494cca0` left three in core/src/feature/cuda/integer_vif_cuda.c), and a
# PR that deletes them must not read as a revert.
CONFLICT_MARKER = re.compile(r"^(<{7}|={7}|>{7})(\s|$)")

DECLARED_PATTERNS = (
    re.compile(r"\breverts:\s*#\d+", re.IGNORECASE),
    re.compile(r"\bintentional revert:\s*(?!REASON\b)\S+", re.IGNORECASE),
)

Lines = collections.Counter[str]
FileLines = dict[str, Lines]


class GitError(RuntimeError):
    """A git invocation the analysis cannot proceed without has failed."""


class DiffHeaderError(RuntimeError):
    """A file header in ``git diff`` output cannot be read unambiguously."""


class GitOutput(NamedTuple):
    """Exit status and decoded streams of one finished git call."""

    returncode: int
    stdout: str
    stderr: str


class Repo:
    """Read-only git accessor rooted at one working tree."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def run(self, *args: str, check: bool = True) -> GitOutput:
        """Invoke git with a fixed argv (never a shell) and return the result."""
        try:
            proc = subprocess.run(  # noqa: S603 -- fixed argv list, no shell, no user string splicing
                [GIT, "-C", str(self.root), *args],
                # Bytes, not text: decoded below so a lone carriage return survives.
                capture_output=True,
                check=False,
                timeout=GIT_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {' '.join(args)} timed out after {GIT_TIMEOUT_S}s") from exc
        # git content is bytes: a file auto-detected as text may hold any byte (a
        # flat-grey raw frame is all 0x80). Strict UTF-8 decoding crashed the gate;
        # surrogateescape keeps every byte and compares removed and added lines
        # exactly. subprocess's text mode would also turn a carriage return inside a
        # line into a line break and split that line in two.
        result = GitOutput(
            proc.returncode,
            proc.stdout.decode("utf-8", "surrogateescape"),
            proc.stderr.decode("utf-8", "surrogateescape"),
        )
        if check and result.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}"
            )
        return result

    def out(self, *args: str) -> str:
        return self.run(*args).stdout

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
        proc = self.run("show", f"{tree_ish}:{path}", check=False)
        if proc.returncode != 0:
            return set()
        return {line.rstrip() for line in proc.stdout.split("\n")}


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


def _merge_header_paths(old_path: str | None, new_path: str | None) -> str | None:
    """Return the path named by both sides of a ``---``/``+++`` header pair."""
    if old_path is not None and new_path is not None and old_path != new_path:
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


def require_git_version(repo: Repo) -> None:
    """Fail clearly unless Git supports ``merge-tree --write-tree`` and ``cat-file -Z``."""
    proc = repo.run("--version", check=False)
    if proc.returncode != 0:
        raise GitError(f"cannot determine git version: {proc.stderr.strip()}")
    match = re.match(r"git version (\d+)\.(\d+)", proc.stdout)
    if match is None:
        raise GitError(f"cannot parse git version: {proc.stdout.strip()!r}")
    if (int(match.group(1)), int(match.group(2))) < (2, 42):
        raise GitError(
            f"git >= 2.42 is required (found {match.group(1)}.{match.group(2)}); "
            "the gate uses merge-tree --write-tree and NUL-delimited cat-file -Z"
        )


def _count_diff_line(added: FileLines, removed: FileLines, path: str, line: str) -> None:
    if line.startswith("+"):
        added[path][line[1:].rstrip()] += 1
    elif line.startswith("-"):
        removed[path][line[1:].rstrip()] += 1


class _DiffHeader:
    """Header state for one file section of a unified diff."""

    __slots__ = ("in_hunk", "new_path", "old_path", "path", "renamed")

    def __init__(self) -> None:
        self.old_path: str | None = None
        self.new_path: str | None = None
        self.path: str | None = None
        self.renamed = False
        self.in_hunk = False

    def consume(self, line: str) -> bool:
        """Advance header state for *line*; return False when it is hunk body."""
        if line.startswith("diff --git "):
            self.old_path = self.new_path = self.path = None
            self.in_hunk = self.renamed = False
            return True
        if self.in_hunk:
            return False
        return self._consume_header(line)

    def _consume_header(self, line: str) -> bool:
        if line.startswith("rename from "):
            self.renamed = True
            return True
        if line.startswith("--- "):
            self.old_path = _parse_header_path(line, "--- ")
            self.path = _merge_header_paths(self.old_path, self.new_path)
            return True
        if line.startswith("+++ "):
            self.new_path = _parse_header_path(line, "+++ ")
            self.path = (
                self.new_path
                if self.renamed and self.new_path
                else _merge_header_paths(self.old_path, self.new_path)
            )
            return True
        if line.startswith("@@"):
            if self.path is None:
                raise DiffHeaderError(f"diff hunk has no readable file header: {line!r}")
            self.in_hunk = True
            return True
        if line.startswith(("---", "+++")):
            raise DiffHeaderError(f"unreadable diff header: {line!r}")
        return False


def parse_diff(diff: str) -> tuple[FileLines, FileLines]:
    """Split a ``-U0`` unified diff into per-file added and removed line bags.

    Git may quote paths containing non-ASCII bytes, quotes or newlines and
    appends a tab to unquoted paths containing spaces.  Every ``---``/``+++``
    header must decode cleanly; a header that cannot be read aborts the run so
    the affected file is never silently skipped.  A renamed file is keyed by its
    new name; two different names without a ``rename from`` line are an error.
    """
    added: FileLines = collections.defaultdict(Lines)
    removed: FileLines = collections.defaultdict(Lines)
    header = _DiffHeader()
    for line in diff.split("\n"):
        if header.consume(line):
            continue
        if header.in_hunk and header.path is not None and not is_generated(header.path):
            _count_diff_line(added, removed, header.path, line)
    return dict(added), dict(removed)


# The prefixes are fixed because ``diff.noprefix`` and ``diff.mnemonicPrefix`` would
# otherwise change the headers and stop the gate.
# Renames are followed on purpose: a rename that counts as "every old line removed"
# would hide a line that a later merge commit loses from the renamed file.
DIFF_FLAGS = (
    "--no-color",
    "--find-renames",
    "--no-ext-diff",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "-U0",
)


def diff_pair(repo: Repo, before: str, after: str) -> tuple[FileLines, FileLines]:
    return parse_diff(repo.out("diff", *DIFF_FLAGS, before, after))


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
        "`git merge-tree --write-tree` failed: "
        + (proc.stderr.strip() or f"exit {proc.returncode}")
    )


def branch_intent(repo: Repo, merge_base: str, head: str) -> tuple[FileLines, FileLines]:
    """Union the per-commit diffs of the branch's non-merge commits.

    Merge commits are excluded on purpose: a conflict resolution is not work the
    branch set out to do, and resolutions taken against the target are exactly
    what the ``dropped`` / ``resurrected`` detectors look for.
    """
    added: FileLines = collections.defaultdict(Lines)
    removed: FileLines = collections.defaultdict(Lines)
    revs = repo.out("rev-list", "--no-merges", f"{merge_base}..{head}").split()
    for rev in revs:
        commit_added, commit_removed = diff_pair(repo, f"{rev}^", rev)
        for path, lines in commit_added.items():
            added[path] += lines
        for path, lines in commit_removed.items():
            removed[path] += lines
    return dict(added), dict(removed)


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
        proc = subprocess.run(  # noqa: S603 -- fixed argv list, no shell; refs come from git itself
            [GIT, "-C", str(repo.root), "cat-file", "--batch-check=%(objectname)", "-Z"],
            input=query,
            capture_output=True,
            text=False,
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git cat-file timed out after {GIT_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise GitError(
            f"git cat-file --batch-check -Z failed ({proc.returncode}): "
            + proc.stderr.decode("utf-8", "replace").strip()
        )
    return _history_rows(requests, revs, proc.stdout)


def commit_diffs(repo: Repo, ref: str, path: str, window: int) -> list[tuple[str, Lines, Lines]]:
    """Per-commit (sha, added, removed) bags for *path* over the last *window* commits."""
    text = repo.out(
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
    out: list[tuple[str, Lines, Lines]] = []
    sha = ""
    added: Lines = Lines()
    removed: Lines = Lines()
    for line in text.split("\n"):
        if line.startswith("__commit__ "):
            if sha:
                out.append((sha, added, removed))
            sha, added, removed = line.split(" ", 1)[1].strip(), Lines(), Lines()
        elif line.startswith("+") and not line.startswith("+++"):
            added[line[1:].rstrip()] += 1
        elif line.startswith("-") and not line.startswith("---"):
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
    for _sha, _added, removed in commit_diffs(repo, ref, path, window):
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
    repo: Repo, base: str, merged: str, effect: FileLines, paths: list[str], window: int
) -> list[Finding]:
    """Paths the merge resets to a blob they held earlier on the target's history."""
    findings = []
    for path in paths:
        base_blob = repo.blob(base, path)
        merged_blob = repo.blob(merged, path)
        if base_blob is None or merged_blob is None or base_blob == merged_blob:
            continue
        # A rewind that costs the target no substantive line is not a loss:
        # dropping stray conflict markers resets a file to an older blob too.
        if not any(is_evidence(line) for line in effect.get(path, ())):
            continue
        history = history_blobs(repo, base, path, window)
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
) -> list[Finding]:
    """Target commits whose hunks the merge undoes without saying so."""
    eff_added, eff_removed = effect
    findings = []
    for path in paths:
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
        base_lines = repo.blob_lines(base, path)
        for sha, commit_added, commit_removed in commit_diffs(repo, base, path, window):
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
        surviving = repo.blob_lines(survivor, path)
        evidence = [line for line in candidates if line not in surviving]
        if evidence and once_on is not None:
            ref, window = once_on
            lost = ever_deleted(repo, ref, path, window)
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
    eff_added, eff_removed = diff_pair(repo, base, merged)
    int_added, int_removed = branch_intent(repo, merge_base.stdout.strip(), head)
    paths = sorted(set(eff_added) | set(eff_removed))
    return [
        *detect_rewind(repo, base, merged, eff_removed, paths, window),
        *detect_reverse_hunk(repo, base, merged, (eff_added, eff_removed), paths, window),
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
        # %0A is the line break of a workflow annotation; the rest stays escaped.
        message = "%0A".join(printable(line) for line in str(err).split("\n"))
        print(f"::error title=Silent-revert gate could not run::{message}")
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
