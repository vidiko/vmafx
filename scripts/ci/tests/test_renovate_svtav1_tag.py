#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Require the SVT-AV1 manager of Renovate to look up the v-prefixed tag.

The pin has no "v", the GitLab tag has one. Without extractVersion, Renovate
asks GitLab for the commit of "4.2.0", gets a 404 and never corrects a commit
that differs from the tag (#3667).
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.renovate_regex import to_python

ROOT = Path(__file__).resolve().parents[3]
DEP_NAME = "AOMediaCodec/SVT-AV1"


def svtav1_managers(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The custom managers that own the SVT-AV1 pin."""
    return [m for m in config["customManagers"] if m.get("depNameTemplate") == DEP_NAME]


def digest_pins(manager: dict[str, Any]) -> list[re.Match[str]]:
    """Every version pin with a commit in the files the manager selects."""
    selectors = [re.compile(to_python(p.strip("/"))) for p in manager["managerFilePatterns"]]
    patterns = [re.compile(to_python(p)) for p in manager["matchStrings"]]
    pins: list[re.Match[str]] = []
    for path in sorted([*ROOT.glob("*"), *ROOT.glob("*/*")]):
        name = path.relative_to(ROOT).as_posix()
        if not path.is_file() or not any(selector.search(name) for selector in selectors):
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            if "currentDigest" in pattern.groupindex:
                pins += pattern.finditer(text)
    return pins


class RenovateSvtAv1Tag(unittest.TestCase):
    def test_digest_lookup_uses_the_v_prefixed_tag(self) -> None:
        config = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
        managers = svtav1_managers(config)
        self.assertEqual(len(managers), 1)
        pins = digest_pins(managers[0])
        self.assertEqual(len(pins), 1)
        version = pins[0]["currentValue"]
        extract = re.compile(to_python(managers[0].get("extractVersionTemplate", "(?!)")))
        tag = extract.search(f"v{version}")
        self.assertIsNotNone(tag, "extractVersionTemplate does not match the v-prefixed tag")
        self.assertEqual(tag["version"] if tag else "", version)


if __name__ == "__main__":
    unittest.main()
