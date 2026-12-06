# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Every top-level header in core/include/libvmaf/ is installed or exempted.

Prevents adding a new public header that installed builds cannot include
because core/include/libvmaf/meson.build omits it from install_headers() and
platform_specific_headers. Subdirectories (such as pelorus/) and templates
such as version.h.in are out of scope; every NOT_INSTALLED entry carries its
reason and must exist on disk.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INCLUDE_DIR = ROOT / "core" / "include" / "libvmaf"

NOT_INSTALLED: dict[str, str] = {
    "vmaf_assert.h": (
        "Exposes VMAF_ASSERT_DEBUG gated on the internal VMAF_DEBUG build flag; "
        "internal TUs include it from the source tree and external pkg-config "
        "consumers have no need for it."
    ),
}


def installed_header_names(meson_text: str) -> set[str]:
    """Return single-quoted '<name>.h' literals in meson_text outside '#' comments."""
    lines = [line.split("#", 1)[0] for line in meson_text.splitlines()]
    return set(re.findall(r"'([A-Za-z0-9_.-]+\.h)'", "\n".join(lines)))


def uninstalled_headers(include_dir: Path) -> list[str]:
    """Return sorted top-level *.h names neither installed nor in NOT_INSTALLED."""
    meson_text = (include_dir / "meson.build").read_text(encoding="utf-8")
    allowed = installed_header_names(meson_text) | NOT_INSTALLED.keys()
    headers = sorted(p.name for p in include_dir.glob("*.h") if p.is_file())
    return [name for name in headers if name not in allowed]


def _copy_include_surface(dest: Path) -> Path:
    """Copy meson.build and create empty files for real top-level headers in dest."""
    meson_src = (INCLUDE_DIR / "meson.build").read_text(encoding="utf-8")
    (dest / "meson.build").write_text(meson_src, encoding="utf-8")
    for header in sorted(INCLUDE_DIR.glob("*.h")):
        if header.is_file():
            (dest / header.name).write_text("", encoding="utf-8")
    return dest


class PublicHeaderInstallContract(unittest.TestCase):
    """Contract tests for top-level public headers in core/include/libvmaf/."""

    def test_all_top_level_headers_are_installed_or_exempt(self) -> None:
        """Every real top-level header in core/include/libvmaf/ is installed or exempted."""
        self.assertEqual(uninstalled_headers(ROOT / "core" / "include" / "libvmaf"), [])

    def test_planted_unlisted_header_is_reported(self) -> None:
        """A new top-level header missing from meson.build is reported by name."""
        with tempfile.TemporaryDirectory() as tmp:
            inc = _copy_include_surface(Path(tmp))
            (inc / "planted_new.h").write_text("", encoding="utf-8")
            self.assertEqual(uninstalled_headers(inc), ["planted_new.h"])

    def test_header_named_only_in_comment_is_reported(self) -> None:
        """A header mentioned only inside a '#' comment does not count as installed."""
        with tempfile.TemporaryDirectory() as tmp:
            inc = _copy_include_surface(Path(tmp))
            meson_file = inc / "meson.build"
            meson_text = meson_file.read_text(encoding="utf-8")
            comment_line = "\n# 'commented.h'\n"
            meson_file.write_text(meson_text + comment_line, encoding="utf-8")
            (inc / "commented.h").write_text("", encoding="utf-8")
            self.assertEqual(uninstalled_headers(inc), ["commented.h"])

    def test_platform_specific_header_and_out_of_scope_paths(self) -> None:
        """Headers added via platform_specific_headers pass; subdirs and .h.in stay ignored."""
        with tempfile.TemporaryDirectory() as tmp:
            inc = _copy_include_surface(Path(tmp))
            meson_file = inc / "meson.build"
            meson_text = meson_file.read_text(encoding="utf-8")
            extra_line = "\nplatform_specific_headers += 'extra.h'\n"
            meson_file.write_text(meson_text + extra_line, encoding="utf-8")
            (inc / "extra.h").write_text("", encoding="utf-8")
            (inc / "version.h.in").write_text("", encoding="utf-8")
            subdir = inc / "pelorus"
            subdir.mkdir()
            (subdir / "nested_unlisted.h").write_text("", encoding="utf-8")
            self.assertEqual(uninstalled_headers(inc), [])

    def test_not_installed_entries_exist_with_reasons(self) -> None:
        """Every NOT_INSTALLED key still exists on disk and carries a non-empty reason."""
        self.assertTrue(NOT_INSTALLED)
        for name, reason in sorted(NOT_INSTALLED.items()):
            msg = f"stale NOT_INSTALLED exemption for missing header: {name}"
            self.assertTrue((INCLUDE_DIR / name).is_file(), msg)
            self.assertTrue(reason.strip(), f"empty exemption reason for {name}")


if __name__ == "__main__":
    unittest.main()
