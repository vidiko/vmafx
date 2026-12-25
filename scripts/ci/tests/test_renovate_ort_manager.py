#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Require the Renovate manager for ONNX Runtime to read the installed package.

The build installs ONNX Runtime from NuGet (ADR-3561). A manager that asked for
a GitHub release and a tarball digest failed its lookup on every run. The pinned
files come from the manager's own patterns, so a new one is checked as well.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path
from typing import Any, ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.renovate_regex import to_python
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
GIT = shutil.which("git") or "/usr/bin/git"


class RenovateOrtManager(unittest.TestCase):
    config: ClassVar[dict[str, Any]]
    manager: ClassVar[dict[str, Any]]
    cpu: ClassVar[dict[str, Any]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
        managers = [
            manager
            for manager in cls.config["customManagers"]
            if any("ORT_VERSION" in match for match in manager["matchStrings"])
        ]
        if len(managers) != 1:
            raise AssertionError(f"expected one ORT_VERSION manager, found {len(managers)}")
        cls.manager = managers[0]
        pins = json.loads((ROOT / "scripts/ci/ort-nuget-pins.json").read_text(encoding="utf-8"))
        cls.cpu = pins["packages"]["cpu"]

    def test_version_source_is_the_installed_package(self) -> None:
        self.assertEqual(self.manager["datasourceTemplate"], "nuget")
        self.assertIn(f"/{self.manager['depNameTemplate'].lower()}/", self.cpu["source"])

    def test_package_rule_names_the_same_package(self) -> None:
        self.assertTrue(
            any(
                self.manager["depNameTemplate"] in rule.get("matchPackageNames", [])
                and rule.get("automerge") is False
                for rule in self.config["packageRules"]
            )
        )

    def test_every_selected_file_holds_one_known_version(self) -> None:
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("GIT_")
        }
        listed = run_command(
            [GIT, "-C", str(ROOT), "ls-files"],
            allowed_executables=(GIT,),
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = listed.stdout.splitlines()
        matches = [re.compile(to_python(match)) for match in self.manager["matchStrings"]]
        for pattern in self.manager["managerFilePatterns"]:
            selected = [path for path in tracked if re.search(pattern[1:-1], path)]
            self.assertTrue(selected, pattern)
            for path in selected:
                with self.subTest(path=path):
                    text = (ROOT / path).read_text(encoding="utf-8")
                    found = [m["currentValue"] for p in matches for m in p.finditer(text)]
                    self.assertEqual(len(found), 1)
                    self.assertIn(found[0], self.cpu["versions"])


if __name__ == "__main__":
    unittest.main()
