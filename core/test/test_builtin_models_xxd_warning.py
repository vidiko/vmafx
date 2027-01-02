#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Configure the shipped xxd lookup in a tiny Meson project and read its output."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from test_windows_cuda_compiler_discovery import MESON_COMMAND

from scripts.lib.safe_subprocess import run

SOURCE = Path(__file__).resolve().parents[1] / "src" / "meson.build"
NINJA = shutil.which("ninja")
WARNING = "WARNING: built_in_models=true but xxd was not found"


def lookup_block() -> str:
    """Return the lookup as shipped, closed before the part that embeds the models."""
    source = SOURCE.read_text(encoding="utf-8")
    start = source.index("if built_in_models_enabled\n    xxd = find_program(")
    return source[start : source.index("    if xxd.found()\n", start)] + "endif\n"


def configure(enabled: bool, with_xxd: bool) -> str:
    """Configure the lookup with or without an xxd on PATH and return what Meson prints."""
    with tempfile.TemporaryDirectory() as name:
        root = Path(name)
        tools = root / "bin"
        tools.mkdir()
        (tools / "ninja").symlink_to(str(NINJA))
        if with_xxd:
            (tools / "xxd").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (tools / "xxd").chmod(0o755)
        (root / "meson.build").write_text(
            f"project('lookup')\nbuilt_in_models_enabled = {str(enabled).lower()}\n"
            + lookup_block()
            + "message('configured')\n",
            encoding="utf-8",
        )
        result = run(
            [*MESON_COMMAND, "setup", str(root / "build"), str(root)],
            allowed_executables=(MESON_COMMAND[0],),
            env={**os.environ, "PATH": str(tools)},
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=60,
        )
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


@unittest.skipUnless(MESON_COMMAND and NINJA, "no Meson or Ninja for the fixture project")
class XxdWarningTests(unittest.TestCase):
    """The warning appears exactly when models were asked for and cannot be embedded."""

    def test_missing_xxd_is_named(self) -> None:
        """Models on, no xxd: configure goes on and says what the build lacks."""
        output = configure(enabled=True, with_xxd=False)
        self.assertIn(WARNING, " ".join(output.split()))
        self.assertIn("configured", output)

    def test_present_xxd_is_quiet(self) -> None:
        """Models on, xxd found: no warning."""
        self.assertNotIn("built_in_models", configure(enabled=True, with_xxd=True))

    def test_disabled_models_are_quiet(self) -> None:
        """Models off: a missing xxd is not worth a warning."""
        self.assertNotIn("built_in_models", configure(enabled=False, with_xxd=False))


if __name__ == "__main__":
    unittest.main()
