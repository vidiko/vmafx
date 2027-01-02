#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for scripts/ci/build-wheel-libvmafx.py tool validation and asm fallback."""

from __future__ import annotations

import importlib.util
import re
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

from packaging.specifiers import SpecifierSet

ROOT = Path(__file__).resolve().parents[3]
BUILD_WHEEL_SCRIPT = ROOT / "scripts/ci/build-wheel-libvmafx.py"
PYPROJECT = ROOT / "bindings/python/pyproject.toml"
# The hash lock omits Requires-Python. Refresh from the pinned release on a bump.
# https://pypi.org/project/meson/1.12.1/
MESON_REQUIRES_PYTHON = {"meson==1.12.1": ">=3.10"}
# vim-common provides xxd; the exact epoch:version-release the release dry run
# (run 50180832252) installed in the pinned manylinux_2_28 image.
XXD_PACKAGE = "vim-common-2:8.0.1763-34.el8_10"


class LinuxBeforeAllTests(unittest.TestCase):
    """Check the container bootstrap separately from the per-wheel interpreters."""

    def setUp(self) -> None:
        """Read the generated release configuration and the native build lock."""
        data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        cibw = data["tool"]["cibuildwheel"]
        self.command = cibw["linux"]["before-all"]
        self.builds = cibw["build"].split()
        self.package = SpecifierSet(data["project"]["requires-python"])
        lock = (ROOT / "requirements/locks/build.txt").read_text(encoding="utf-8")
        pin = next(line.split()[0] for line in lock.splitlines() if line.startswith("meson=="))
        self.meson = SpecifierSet(MESON_REQUIRES_PYTHON[pin])

    def assert_supported_python(self, command: str) -> None:
        """Require one command-local PATH for Python, pip-installed Meson and Ninja."""
        match = re.search(
            r"(?:^|&& )PATH=/opt/python/cp(3)(\d+)-cp\1\2/bin:\$PATH "
            r"python scripts/ci/build-wheel-libvmafx\.py$",
            command,
        )
        if match is None:
            self.fail(f"missing command-local /opt/python PATH in {command!r}")
        version = ".".join(match.groups())
        self.assertIn(version, self.meson)
        self.assertIn(version, self.package)
        self.assertIn(f"cp{''.join(match.groups())}-*", self.builds)

    def test_linux_before_all(self) -> None:
        """The generated command must work even when the image defaults to cp39."""
        self.assert_supported_python(self.command)

    def test_unsupported_bootstraps(self) -> None:
        """Plant the original command, an explicit cp39 and a Meson-only cp311."""
        old = "python scripts/ci/build-wheel-libvmafx.py"
        for prefix in (
            "",
            "PATH=/opt/python/cp39-cp39/bin:$PATH ",
            "PATH=/opt/python/cp311-cp311/bin:$PATH ",
        ):
            with self.subTest(prefix=prefix), self.assertRaises(AssertionError):
                self.assert_supported_python(prefix + old)

    def test_xxd_installed_before_meson(self) -> None:
        """Without xxd Meson silently drops the model the wheel test loads."""
        self.assertTrue(self.command.startswith(f"dnf install -y {XXD_PACKAGE} && "))

    def test_xxd_package_is_pinned(self) -> None:
        """The tag build must install the xxd its dry run ran, not the repository's latest."""
        package = self.command.split(" && ", 1)[0].removeprefix("dnf install -y ")
        self.assertEqual(package, XXD_PACKAGE)
        self.assertRegex(package, r"^vim-common-\d+:[\w.]+-[\w.]+$")


def load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_wheel_libvmafx", BUILD_WHEEL_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BuildWheelLibvmafxTests(unittest.TestCase):
    mod: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_module()

    def test_repo_root_resolves_to_existing_dir(self) -> None:
        root = self.mod.repo_root()
        self.assertTrue(root.is_dir())
        self.assertTrue((root / "core").is_dir())

    def test_ensure_build_tools_returns_resolved_executables(self) -> None:
        meson, ninja = self.mod.ensure_build_tools()
        self.assertTrue(Path(meson).is_file())
        self.assertTrue(Path(ninja).is_file())
        self.assertTrue(Path(meson).is_absolute())
        self.assertTrue(Path(ninja).is_absolute())

    def test_ensure_build_tools_missing_lock_raises_filenotfound(self) -> None:
        """Planted defect: missing requirements/locks/build.txt must fail fast."""
        with patch.object(self.mod, "repo_root", return_value=ROOT / "nonexistent"):
            with patch("shutil.which", return_value=None):
                with self.assertRaises(FileNotFoundError) as ctx:
                    self.mod.ensure_build_tools()
                self.assertIn("Expected repository build lock file not found", str(ctx.exception))

    def test_ensure_build_tools_unresolved_tools_raises_runtime_error(self) -> None:
        """Planted defect: if tools cannot be located after pip install, fail without unqualified fallback."""
        with patch("shutil.which", return_value=None):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0)
                with self.assertRaises(RuntimeError) as ctx:
                    self.mod.ensure_build_tools()
                self.assertIn("Failed to resolve meson or ninja executable", str(ctx.exception))

    def test_setup_meson_disables_asm_when_nasm_missing(self) -> None:
        """When nasm is not available in PATH, -Denable_asm=false must be added to meson flags."""
        captured_cmd: list[str] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> MagicMock:
            captured_cmd.extend(cmd)
            return MagicMock(returncode=0)

        with patch("shutil.which", return_value=None):
            with patch("subprocess.run", side_effect=fake_run):
                self.mod.setup_meson(ROOT, "meson")

        self.assertIn("-Denable_asm=false", captured_cmd)

    def test_setup_meson_retains_asm_when_nasm_present(self) -> None:
        """When nasm is available, -Denable_asm=false is not appended."""
        captured_cmd: list[str] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> MagicMock:
            captured_cmd.extend(cmd)
            return MagicMock(returncode=0)

        def mock_which(cmd: str) -> str | None:
            if cmd == "nasm":
                return "/usr/bin/nasm"
            return None

        with patch("shutil.which", side_effect=mock_which):
            with patch("subprocess.run", side_effect=fake_run):
                self.mod.setup_meson(ROOT, "meson")

        self.assertNotIn("-Denable_asm=false", captured_cmd)

    def test_setup_meson_wipes_an_existing_build_directory(self) -> None:
        """A directory configured without the profile must be recreated, not reconfigured."""
        captured_cmd: list[str] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> MagicMock:
            captured_cmd.extend(cmd)
            return MagicMock(returncode=0)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "core" / "build-wheel").mkdir(parents=True)
            with patch("shutil.which", return_value="/usr/bin/nasm"):
                with patch("subprocess.run", side_effect=fake_run):
                    self.mod.setup_meson(root, "meson")
        self.assertIn("--wipe", captured_cmd)
        self.assertNotIn("--reconfigure", captured_cmd)
        if self.mod.sys.platform == "linux":
            self.assertTrue(
                any(arg.endswith("core/native/release-hardening.ini") for arg in captured_cmd)
            )


if __name__ == "__main__":
    unittest.main()
