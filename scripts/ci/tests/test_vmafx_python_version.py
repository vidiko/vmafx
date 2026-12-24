#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Regression tests for the release-managed vmafx Python distribution version."""

from __future__ import annotations

import importlib
import json
import sys
import tomllib
import unittest
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[3]
BINDINGS_DIR = ROOT / "bindings" / "python"
MANIFEST_PATH = ROOT / ".release-please-manifest.json"
RELEASE_CONFIG_PATH = ROOT / "release-please-config.json"
PYPROJECT_PATH = BINDINGS_DIR / "pyproject.toml"
VERSION_MODULE_PATH = BINDINGS_DIR / "vmafx" / "_version.py"
ABI_VERSION_PARTS = 3


def load_checkout_vmafx() -> ModuleType:
    """Import the ``vmafx`` package directly from ``bindings/python`` in this checkout."""
    for name in [key for key in sys.modules if key == "vmafx" or key.startswith("vmafx.")]:
        del sys.modules[name]
    bindings_str = str(BINDINGS_DIR)
    added = bindings_str not in sys.path
    if added:
        sys.path.insert(0, bindings_str)
    try:
        module = importlib.import_module("vmafx")
    finally:
        if added and sys.path and sys.path[0] == bindings_str:
            sys.path.pop(0)
    return module


def check_binding_version_contract(
    manifest_version: str,
    dist_version: object,
    abi_version: object,
) -> list[str]:
    """Validate ``vmafx.__version__`` against the manifest and ``vmafx.ABI_VERSION`` shape."""
    findings: list[str] = []
    if not isinstance(dist_version, str) or dist_version != manifest_version:
        findings.append(
            f"vmafx.__version__={dist_version!r} does not match manifest {manifest_version!r}"
        )
    if (
        not isinstance(abi_version, tuple)
        or len(abi_version) != ABI_VERSION_PARTS
        or not all(type(part) is int for part in abi_version)
    ):
        findings.append(f"vmafx.ABI_VERSION={abi_version!r} must be a 3-tuple of ints")
    return findings


class VmafxPythonVersionTests(unittest.TestCase):
    """Ensure ``vmafx`` exports the release version while preserving ``ABI_VERSION``."""

    def test_vmafx_version_matches_release_manifest_and_abi_is_int_triple(self) -> None:
        """``vmafx.__version__`` equals the root manifest version and ``ABI_VERSION`` is 3 ints."""
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        manifest_version = str(manifest["."])
        vmafx = load_checkout_vmafx()
        self.assertEqual(
            Path(vmafx.__file__ or "").resolve(),
            (BINDINGS_DIR / "vmafx" / "__init__.py").resolve(),
        )
        self.assertEqual(
            check_binding_version_contract(manifest_version, vmafx.__version__, vmafx.ABI_VERSION),
            [],
        )
        self.assertEqual(vmafx.__version__, manifest_version)
        version_mod = importlib.import_module("vmafx._version")
        api_mod = importlib.import_module("vmafx._api")
        self.assertEqual(version_mod.__version__, manifest_version)
        self.assertEqual(api_mod.ABI_VERSION, vmafx.ABI_VERSION)

    def test_pyproject_and_release_please_reference_version_module(self) -> None:
        """Both build metadata tables and release-please extra-files point at ``_version.py``."""
        pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
        self.assertEqual(pyproject["tool"]["hatch"]["version"]["path"], "vmafx/_version.py")
        self.assertEqual(
            pyproject["tool"]["setuptools"]["dynamic"]["version"],
            {"attr": "vmafx._version.__version__"},
        )
        release_cfg = json.loads(RELEASE_CONFIG_PATH.read_text(encoding="utf-8"))
        extra_files = release_cfg["packages"]["."]["extra-files"]
        self.assertIn(
            {"type": "generic", "path": "bindings/python/vmafx/_version.py"},
            extra_files,
        )
        marker_text = VERSION_MODULE_PATH.read_text(encoding="utf-8")
        self.assertIn("# x-release-please-version", marker_text)

    def test_planted_abi_version_leak_and_invalid_abi_shapes_fail(self) -> None:
        """Planted v0.1.1 defect (``0.1.14`` ABI version) and malformed ABI tuples are rejected."""
        leak = check_binding_version_contract("0.1.1", "0.1.14", (0, 1, 14))
        self.assertEqual(len(leak), 1)
        self.assertIn("0.1.14", leak[0])

        for bad_abi in ((0, 1), (0, 1, 14, 0), ("0", "1", "14"), (False, 1, 14), [0, 1, 14]):
            with self.subTest(bad_abi=bad_abi):
                problems = check_binding_version_contract("0.1.1", "0.1.1", bad_abi)
                self.assertEqual(len(problems), 1)
                self.assertIn("3-tuple of ints", problems[0])


if __name__ == "__main__":
    unittest.main()
