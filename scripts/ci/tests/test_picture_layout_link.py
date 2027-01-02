#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A C test links pictures and picture readers that agree on the layout.

`VmafPicturePrivate` has more members with HAVE_CUDA or HAVE_SYCL. libvmafx is
compiled with those flags, `test_picture_lib` without them. A test that links
libvmafx's own objects beside `test_picture_lib` has to take libvmafx's
picture.c too. Otherwise its pictures have the small layout, libvmafx's objects
read `buf_type` behind it, and a host picture looks like device memory. Builds
without a GPU backend have one layout and cannot show the fault.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

MESON = Path(__file__).resolve().parents[3] / "core" / "test" / "meson.build"
EXECUTABLE = re.compile(r"^(\w+) = executable\((.*?)^\)", re.DOTALL | re.MULTILINE)
EXTRACTED = re.compile(r"\blibvmafx\.extract_objects\((.*?)\)", re.DOTALL)


def mixed_layout_tests(text: str) -> list[str]:
    """Names of the tests that mix test_picture_lib with libvmafx's objects."""
    mixed = []
    for name, body in EXECUTABLE.findall(text):
        code = re.sub(r"#[^\n]*", "", body)
        extracted = " ".join(EXTRACTED.findall(code))
        if extracted and "test_picture_lib" in code and "'picture.c'" not in extracted:
            mixed.append(name)
    return mixed


def executable(objects: str, link: str = "test_picture_lib") -> str:
    """One executable that extracts `objects` and links `link`."""
    return f"t = executable('t',\n    objects : [{objects}],\n    link_with : {link},\n)\n"


class PictureLayoutLinkTests(unittest.TestCase):
    """The rule on meson.build, and on planted targets."""

    def test_meson_build_has_no_mixed_layout(self) -> None:
        """Both conversion tests are seen, and neither mixes the layouts."""
        text = MESON.read_text(encoding="utf-8")
        users = [n for n, b in EXECUTABLE.findall(text) if EXTRACTED.search(b)]
        self.assertIn("test_conversion_context_close", users)
        self.assertIn("test_picture_convert_log", users)
        self.assertEqual(mixed_layout_tests(text), [])

    def test_missing_picture_object_is_reported(self) -> None:
        """A sibling name or a comment does not stand in for picture.c."""
        for objects in (
            "libvmafx.extract_objects(src_dir + 'conversion_context.c')",
            "libvmafx.extract_objects(src_dir + 'picture_sample_range.c')",
            "libvmafx.extract_objects(src_dir + 'log.c' # 'picture.c'\n  )",
        ):
            with self.subTest(objects=objects):
                self.assertEqual(mixed_layout_tests(executable(objects)), ["t"])

    def test_one_layout_is_accepted(self) -> None:
        """picture.c from libvmafx, or no test_picture_lib at all."""
        both = "libvmafx.extract_objects(src_dir + 'a.c',\n  src_dir + 'picture.c')"
        alone = "libvmafx.extract_objects(src_dir + 'a.c')"
        self.assertEqual(mixed_layout_tests(executable(both)), [])
        self.assertEqual(mixed_layout_tests(executable(alone, "other_lib")), [])
        self.assertEqual(mixed_layout_tests(executable("log_objects")), [])


if __name__ == "__main__":
    unittest.main()
