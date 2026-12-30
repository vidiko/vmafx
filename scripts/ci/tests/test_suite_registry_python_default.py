#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Suite installs inherit PYTHON_CI_VERSION unless they override it (issue 3103).

Every suite's install block repeated `"python": "3.14"` -- nine copies of a
value build-config.env already owned as PYTHON_CI_VERSION, and the registry
required each of them (audit C1-017). An install that omits `python` now
inherits the config's series; an explicit value stays a per-suite override,
and `check-workflow-versions.py` refuses an install that repeats the default.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.ci import suite_registry  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

CHECKER_PATH = ROOT / "scripts/ci/check-workflow-versions.py"
spec = importlib.util.spec_from_file_location("check_workflow_versions", CHECKER_PATH)
assert spec is not None and spec.loader is not None
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

GIT = shutil.which("git") or "/usr/bin/git"


class RegistryDefault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="suite-python-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".github").mkdir()
        (self.root / "build-config.env").write_text(
            'PYTHON_CI_VERSION="3.14.10"\n', encoding="utf-8"
        )

    def manifest(self, install: dict[str, object], name: str = "pkg") -> None:
        data = {
            "schema_version": 1,
            "name_patterns": ["test_*.py"],
            "suites": [
                {
                    "name": name,
                    "paths": ["pkg/"],
                    "checks": ["Unit"],
                    "install": install,
                }
            ],
        }
        (self.root / ".github" / "test-suites.json").write_text(json.dumps(data), encoding="utf-8")

    def test_install_without_python_inherits_the_config(self) -> None:
        self.manifest({"locks": ["lock.txt"]})
        registry = suite_registry.load_registry(self.root)
        install = registry.suites[0].install
        assert install is not None
        self.assertEqual(install.python, "3.14")

    def test_explicit_python_wins(self) -> None:
        self.manifest({"python": "3.13", "locks": ["lock.txt"]})
        registry = suite_registry.load_registry(self.root)
        install = registry.suites[0].install
        assert install is not None
        self.assertEqual(install.python, "3.13")

    def test_the_config_is_read_once_for_every_install(self) -> None:
        self.manifest({"locks": ["lock.txt"]})
        with mock.patch.object(
            suite_registry, "default_python", wraps=suite_registry.default_python
        ) as default:
            suite_registry.load_registry(self.root)
        self.assertEqual(default.call_count, 1)

    def test_config_without_the_pin_is_refused(self) -> None:
        (self.root / "build-config.env").write_text('NODE_VERSION="24"\n', encoding="utf-8")
        with self.assertRaisesRegex(suite_registry.RegistryError, "defines no PYTHON_CI_VERSION"):
            suite_registry.default_python(self.root)

    def test_missing_config_is_refused(self) -> None:
        (self.root / "build-config.env").unlink()
        with self.assertRaisesRegex(suite_registry.RegistryError, "cannot read build-config.env"):
            suite_registry.default_python(self.root)


class CheckerDefault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="suite-python-check-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".github").mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    def write(self, suites: list[dict[str, object]]) -> None:
        (self.root / ".github" / "test-suites.json").write_text(
            json.dumps({"suites": suites}), encoding="utf-8"
        )

    def prepare_repo(self) -> None:
        """Make the scratch repo a git checkout with the pinned files the other checks need."""
        run_command(
            [GIT, "init", "-q", str(self.root)],
            allowed_executables=(GIT,),
            check=True,
            env=self.env,
        )
        for name in (
            "build-config.env",
            ".node-version",
            "rust-toolchain.toml",
            "Cargo.toml",
            "core/src/rust/Cargo.toml",
        ):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text((ROOT / name).read_text(), encoding="utf-8")

    def test_inherited_default_is_clean(self) -> None:
        self.write([{"name": "pkg", "install": {"locks": ["lock.txt"]}}])
        self.assertEqual(checker.check_suite_registry_python(self.root, "3.14.10"), [])

    def test_repeating_the_default_is_refused(self) -> None:
        for repeated in ("3.14", "3.14.10"):
            with self.subTest(repeated=repeated):
                self.write([{"name": "pkg", "install": {"python": repeated, "locks": ["x"]}}])
                problems = checker.check_suite_registry_python(self.root, "3.14.10")
                self.assertIn("repeats install.python", problems[0])

    def test_an_explicit_override_is_allowed(self) -> None:
        self.write(
            [
                {"name": "pkg", "install": {"locks": ["x"]}},
                {"name": "legacy", "install": {"python": "3.13", "locks": ["y"]}},
            ]
        )
        self.assertEqual(checker.check_suite_registry_python(self.root, "3.14.10"), [])

    def test_no_inheriting_suite_is_refused(self) -> None:
        self.write([{"name": "pkg", "install": {"python": "3.13", "locks": ["x"]}}])
        problems = checker.check_suite_registry_python(self.root, "3.14.10")
        self.assertIn("no suite install inherits", problems[0])

    def test_workflow_checker_entrypoint_retains_suite_registry_validation(self) -> None:
        self.prepare_repo()
        good: list[dict[str, object]] = [{"name": "pkg", "install": {"locks": ["lock.txt"]}}]
        drifted: list[dict[str, object]] = [
            {"name": "pkg", "install": {"python": "3.14.10", "locks": ["x"]}}
        ]
        for suites, status in ((good, 0), (drifted, 1)):
            with self.subTest(status=status):
                self.write(suites)
                result = run_command(
                    [sys.executable, str(ROOT / "scripts/ci/check-workflow-versions.py")],
                    allowed_executables=(sys.executable,),
                    cwd=self.root,
                    env=self.env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
