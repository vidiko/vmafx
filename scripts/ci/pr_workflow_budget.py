#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Hold the number of pull-request workflows under the Scorecard window.

OpenSSF Scorecard's SAST check (scorecard v5.7.0) reads the check suites of a
commit with the GraphQL field ``checkSuites(first: 30)``. Every workflow a
``pull_request`` event starts is one check suite, and the GitHub Apps that
report on a pull request add more. A workflow over the window can push CodeQL
out of it; the commit then counts as unscanned and the SAST score falls.

This check counts the workflows under ``.github/workflows/`` whose ``on:``
names ``pull_request`` and fails when the count passes ``BUDGET``. The budget
leaves room for the CodeQL suite and the app suites inside the 30. A new
pull-request lane goes into an existing workflow as a job, or into
``pr-label-lanes.yml`` as a reusable-workflow call when a label starts it.

Exit 0 at or below the budget, 1 above it, 2 on a workflow it cannot read.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
BUDGET = 27
MAX_WORKFLOWS = 512
MAX_PATHS = 64

# Narrowly path-filtered pull_request workflows that create no check suite on
# pull requests outside their declared paths. Each entry pins the exact
# `on.pull_request.paths` tuple; dropping or widening `paths:` makes the
# workflow count towards BUDGET again, and a missing file under WORKFLOW_DIR
# fails as a stale exemption.
PATH_FILTERED: dict[str, tuple[str, ...]] = {
    "tester-image-owner-check.yml": (
        "docs/usage/tester-image.md",
        "scripts/ci/check_tester_image_owner_id.ps1",
        ".github/workflows/tester-image-owner-check.yml",
    ),
}


def triggers(doc: Any) -> list[str]:
    """The event names of a parsed workflow's ``on:``, in any of its three forms."""
    if not isinstance(doc, dict):
        return []
    # PyYAML reads the bare key `on` as the boolean True (YAML 1.1).
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return [on]
    if isinstance(on, list):
        return [str(event) for event in on]
    if isinstance(on, dict):
        return [str(event) for event in on]
    return []


def pull_request_paths(doc: Any) -> tuple[str, ...] | None:
    """Exact ``on.pull_request.paths`` strings, or ``None`` when unfiltered."""
    if not isinstance(doc, dict):
        return None
    on = doc.get("on", doc.get(True))
    if not isinstance(on, dict):
        return None
    pr_cfg = on.get("pull_request")
    if not isinstance(pr_cfg, dict):
        return None
    paths = pr_cfg.get("paths")
    if not isinstance(paths, list) or not paths or len(paths) > MAX_PATHS:
        return None
    if not all(isinstance(item, str) for item in paths):
        return None
    return tuple(paths)


def is_declared_path_filtered(name: str, doc: Any) -> bool:
    """Return True only when ``name`` matches its pinned ``PATH_FILTERED`` paths."""
    expected = PATH_FILTERED.get(name)
    if expected is None:
        return False
    return pull_request_paths(doc) == expected


def stale_path_filtered(directory: Path, *, require_present: bool = True) -> list[str]:
    """Return findings for ``PATH_FILTERED`` entries missing or drifted in ``directory``."""
    findings: list[str] = []
    for name, expected in sorted(PATH_FILTERED.items()):
        path = directory / name
        if not path.is_file():
            if require_present:
                findings.append(f"{name}: declared in PATH_FILTERED but missing from {directory}")
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        actual = pull_request_paths(doc)
        if "pull_request" not in triggers(doc) or actual != expected:
            findings.append(
                f"{name}: pull_request.paths {actual!r} does not match pinned {expected!r}"
            )
    return findings


def pr_workflows(directory: Path) -> list[str]:
    """The file names of unfiltered ``pull_request`` workflows in ``directory``."""
    names: list[str] = []
    entries = sorted(directory.iterdir())
    if len(entries) > MAX_WORKFLOWS:
        msg = f"more than {MAX_WORKFLOWS} directory entries in {directory}"
        raise OSError(msg)
    for path in entries[:MAX_WORKFLOWS]:
        if path.suffix not in (".yml", ".yaml") or not path.is_file():
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if "pull_request" in triggers(doc) and not is_declared_path_filtered(path.name, doc):
            names.append(path.name)
    return names


def main(argv: list[str] | None = None) -> int:
    """Check pull-request workflow count and pinned path-filtered declarations."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path, default=WORKFLOW_DIR, help="workflow directory")
    parser.add_argument("--budget", type=int, default=BUDGET, help="largest allowed count")
    args = parser.parse_args(argv)
    try:
        names = pr_workflows(args.dir)
        stale = stale_path_filtered(
            args.dir,
            require_present=args.dir.resolve() == WORKFLOW_DIR.resolve(),
        )
    except (OSError, yaml.YAMLError) as exc:
        print(f"pr_workflow_budget: cannot read {args.dir}: {exc}", file=sys.stderr)
        return 2
    for name in names:
        print(f"  {name}")
    print(f"{len(names)} pull-request workflows, budget {args.budget}")
    if stale:
        for item in stale:
            print(f"pr_workflow_budget: {item}", file=sys.stderr)
        return 1
    if len(names) > args.budget:
        print(
            f"pr_workflow_budget: {len(names) - args.budget} over budget; fold the new lane into an"
            " existing workflow as a job, or call it from pr-label-lanes.yml",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
