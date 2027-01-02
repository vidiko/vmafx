#!/usr/bin/env python3
# Copyright 2026 luoye-cpu
# SPDX-License-Identifier: EUPL-1.2
"""Keep the Vulkan public header installable in both build configurations."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
MESON = CORE / "include" / "libvmaf" / "meson.build"
STUBS = [
    CORE / "src" / "vulkan" / "stubs.c",
    CORE / "src" / "compat" / "libvmaf" / "backend_absent_vulkan.c",
]
ENTRY_POINTS = (
    "vmaf_vulkan_available",
    "vmaf_vulkan_state_init",
    "vmaf_vulkan_import_state",
    "vmaf_vulkan_state_free",
)


class VulkanPublicHeaderInstallTest(unittest.TestCase):
    def test_header_is_installed_in_both_configurations(self) -> None:
        text = MESON.read_text(encoding="utf-8")
        self.assertIn("platform_specific_headers += 'libvmaf_vulkan.h'", text)
        guarded = re.search(
            r"if get_option\('enable_vulkan'\)\s*\n"
            r"\s*platform_specific_headers \+= 'libvmaf_vulkan\.h'\s*\n"
            r"endif",
            text,
        )
        self.assertIsNone(guarded, "Vulkan header install must not depend on enable_vulkan")

    def test_disabled_stubs_cover_public_entry_points(self) -> None:
        for stub in STUBS:
            text = stub.read_text(encoding="utf-8")
            for symbol in ENTRY_POINTS:
                with self.subTest(stub=stub.name, symbol=symbol):
                    self.assertRegex(text, rf"\b{re.escape(symbol)}\s*\(")


if __name__ == "__main__":
    unittest.main()
