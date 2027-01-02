#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The dev-container builds restore the Netflix clips and the image receives them.

`COPY python/` carries `python/test/resource/yuv/` into the build, because the
`*.yuv` pattern of `.dockerignore` matches files at the context root only. A
pattern that reached the clip folder would bring the downloads back unnoticed.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
CONTAINERFILE = ROOT / "dev" / "Containerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
WORKFLOWS = ROOT / ".github" / "workflows"
FIXTURE_ACTION = "./.github/actions/netflix-fixtures"
CLIP = "python/test/resource/yuv/src01_hrc00_576x324.yuv"
COPY_LINE = "COPY --chown=vmaf:vmaf python/         /build/vmaf/python/"
FETCH_LINE = "RUN bash /build/vmaf/scripts/test/fetch-test-yuvs.sh"
# workflow file, job, and the text that marks its image build step
BUILDS = (
    ("dev-container-build.yml", "dev-container-build-work", "build-dev-container-stage.sh"),
    ("dev-container-publish.yml", "publish", "docker/build-push-action@"),
)


def _pattern_regex(pattern: str) -> str:
    """Translate one .dockerignore pattern: `*` and `?` stay inside a path part."""
    if re.fullmatch(r"[\w./*?-]+", pattern) is None:
        raise ValueError(f"unsupported .dockerignore pattern: {pattern!r}")
    parts: list[str] = []
    for token in re.findall(r"\*\*/?|\*|\?|[^*?]+", pattern.strip("/")):
        wild = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
        parts.append(wild.get(token, re.escape(token)))
    # A pattern that matches a folder also takes everything below it.
    return "".join(parts) + "(?:/.*)?"


def ignored(text: str, path: str) -> bool:
    """Tell whether Docker drops path from the build context; the last match wins."""
    dropped = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if re.fullmatch(_pattern_regex(line.removeprefix("!")), path):
            dropped = not negated
    return dropped


def restore_problems(text: str, job: str, build_marker: str) -> list[str]:
    """List what keeps the clips from being in the checkout when the image is built."""
    steps: list[dict[str, Any]] = yaml.safe_load(text)["jobs"][job]["steps"]
    phases = [
        (index, step["with"]["phase"], "if" in step)
        for index, step in enumerate(steps)
        if step.get("uses") == FIXTURE_ACTION
    ]
    builds = [
        index
        for index, step in enumerate(steps)
        if build_marker in f"{step.get('run', '')} {step.get('uses', '')}"
    ]
    if not builds:
        return [f"{job}: no image build step"]
    problems: list[str] = []
    if [phase for _, phase, _ in phases] != ["get", "finish"]:
        problems.append(f"{job}: needs one get and one finish step")
    if any(index > builds[0] for index, _, _ in phases):
        problems.append(f"{job}: clips are restored after the image build")
    if any(conditional for _, _, conditional in phases):
        problems.append(f"{job}: the restore is conditional")
    return problems


class ClipReachesTheBuildTest(unittest.TestCase):
    """The clip folder is part of the build context and is copied before the check."""

    def test_live_ignore_file_keeps_the_clip_folder(self) -> None:
        text = DOCKERIGNORE.read_text(encoding="utf-8")
        self.assertFalse(ignored(text, CLIP))
        self.assertTrue(ignored(text, "clip.yuv"), "*.yuv covers the context root")

    def test_planted_ignore_patterns_are_seen(self) -> None:
        text = DOCKERIGNORE.read_text(encoding="utf-8")
        for pattern in ("**/*.yuv", "python/test/resource", "python/*/resource/yuv/", "**/yuv"):
            with self.subTest(pattern=pattern):
                self.assertTrue(ignored(f"{text}\n{pattern}\n", CLIP))
        self.assertFalse(ignored(f"{text}\n**/*.yuv\n!python/test/resource/yuv/\n", CLIP))

    def test_unknown_pattern_syntax_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            ignored("*.[xy]uv\n", CLIP)

    def test_containerfile_copies_the_folder_before_the_md5_check(self) -> None:
        lines = CONTAINERFILE.read_text(encoding="utf-8").splitlines()
        self.assertEqual((lines.count(COPY_LINE), lines.count(FETCH_LINE)), (1, 1))
        self.assertLess(lines.index(COPY_LINE), lines.index(FETCH_LINE))


class WorkflowRestoreTest(unittest.TestCase):
    """Both workflows that build the image restore the shared clip cache first."""

    def test_live_workflows(self) -> None:
        for name, job, marker in BUILDS:
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding="utf-8")
                self.assertEqual(restore_problems(text, job, marker), [])

    def test_planted_defects(self) -> None:
        get = {"uses": FIXTURE_ACTION, "with": {"phase": "get"}}
        finish = {"uses": FIXTURE_ACTION, "with": {"phase": "finish"}}
        build = {"run": "build-image"}
        cases: dict[str, tuple[list[dict[str, Any]], int]] = {
            "right": ([get, finish, build], 0),
            "missing": ([build], 1),
            "no finish": ([get, build], 1),
            "too late": ([build, get, finish], 1),
            "conditional": ([{**get, "if": "false"}, finish, build], 1),
            "no build": ([get, finish], 1),
        }
        for name, (steps, count) in cases.items():
            with self.subTest(case=name):
                text = yaml.safe_dump({"jobs": {"image": {"steps": steps}}})
                self.assertEqual(len(restore_problems(text, "image", "build-image")), count)


if __name__ == "__main__":
    unittest.main()
