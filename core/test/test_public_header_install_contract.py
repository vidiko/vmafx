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


def _read_meson_string(text: str, index: int) -> tuple[str, int]:
    quote = text[index]
    index += 1
    value: list[str] = []
    while index < len(text):
        if text[index] == "\\" and index + 1 < len(text):
            value.append(text[index + 1])
            index += 2
        elif text[index] == quote:
            index += 1
            break
        else:
            value.append(text[index])
            index += 1
    return "".join(value), index


def _read_meson_ident(text: str, index: int) -> tuple[str, int]:
    start = index
    index += 1
    while index < len(text) and (text[index].isalnum() or text[index] == "_"):
        index += 1
    return text[start:index], index


def _meson_tokens(text: str) -> list[tuple[str, str]]:
    """Tokenize enough Meson to separate identifiers, strings, punctuation and newlines.

    Strings are single tokens, so text such as ``install_headers('ghost.h')``
    inside a string never becomes a call. Comments disappear; newlines survive
    so a statement can end without a semicolon.
    """
    tokens: list[tuple[str, str]] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char in " \t\r":
            index += 1
        elif char == "\n":
            tokens.append(("newline", "\n"))
            index += 1
        elif char == "#":
            while index < len(text) and text[index] != "\n":
                index += 1
        elif char in "'\"":
            value, index = _read_meson_string(text, index)
            tokens.append(("string", value))
        elif char.isalpha() or char == "_":
            value, index = _read_meson_ident(text, index)
            tokens.append(("ident", value))
        elif char in "()[]{}=+,:":
            tokens.append(("punct", char))
            index += 1
        else:
            tokens.append(("other", char))
            index += 1
    return tokens


def _matching_close(tokens: list[tuple[str, str]], open_index: int) -> int:
    """Return the index of the ')' matching the '(' at open_index."""
    depth = 0
    for index in range(open_index, len(tokens)):
        kind, value = tokens[index]
        if kind == "punct" and value == "(":
            depth += 1
        elif kind == "punct" and value == ")":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError("unbalanced install_headers parenthesis")


def _statement_end(tokens: list[tuple[str, str]], start: int) -> int:
    """Return the index where the statement starting at start ends."""
    depth = 0
    for index in range(start, len(tokens)):
        kind, value = tokens[index]
        if kind == "punct" and value in "([{":
            depth += 1
        elif kind == "punct" and value in ")]}":
            depth = max(0, depth - 1)
        elif (kind == "newline" and depth == 0) or (kind == "punct" and value == ";"):
            return index
    return len(tokens)


def _header_names(tokens: list[tuple[str, str]]) -> set[str]:
    return {
        value
        for kind, value in tokens
        if kind == "string" and re.fullmatch(r"[A-Za-z0-9_.-]+\.h", value)
    }


def installed_header_names(meson_text: str) -> set[str]:
    """Return only headers named by install_headers() and platform_specific_headers.

    A header listed in some other Meson list (sources, tests) is not installed
    and must not satisfy the contract. ``platform_specific_headers`` counts only
    when it is actually passed to an ``install_headers()`` call.
    """
    tokens = _meson_tokens(meson_text)
    names: set[str] = set()
    platform_installed = False
    for index, (kind, value) in enumerate(tokens):
        if kind != "ident" or value != "install_headers":
            continue
        open_index = index + 1
        while open_index < len(tokens) and tokens[open_index][0] == "newline":
            open_index += 1
        if open_index >= len(tokens) or tokens[open_index] != ("punct", "("):
            continue
        close_index = _matching_close(tokens, open_index)
        args = tokens[open_index + 1 : close_index]
        names.update(_header_names(args))
        if ("ident", "platform_specific_headers") in args:
            platform_installed = True

    platform_names: set[str] = set()
    for index, (kind, value) in enumerate(tokens):
        if kind != "ident" or value != "platform_specific_headers":
            continue
        operator = index + 1
        if operator < len(tokens) and tokens[operator] == ("punct", "+"):
            operator += 1
        if operator >= len(tokens) or tokens[operator] != ("punct", "="):
            continue
        end = _statement_end(tokens, operator + 1)
        platform_names.update(_header_names(tokens[operator + 1 : end]))
    if platform_installed:
        names.update(platform_names)
    return names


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

    def test_header_in_non_install_list_is_reported(self) -> None:
        """A header in a source/test list does not count as installed."""
        with tempfile.TemporaryDirectory() as tmp:
            inc = _copy_include_surface(Path(tmp))
            meson_file = inc / "meson.build"
            meson_text = meson_file.read_text(encoding="utf-8")
            meson_file.write_text(
                meson_text + "\ninternal_headers = ['not_installed.h']\n",
                encoding="utf-8",
            )
            (inc / "not_installed.h").write_text("", encoding="utf-8")
            self.assertEqual(uninstalled_headers(inc), ["not_installed.h"])

    def test_platform_headers_absent_from_install_headers_are_reported(self) -> None:
        """A populated platform_specific_headers must still be passed to install_headers."""
        with tempfile.TemporaryDirectory() as tmp:
            inc = _copy_include_surface(Path(tmp))
            meson_file = inc / "meson.build"
            meson_text = meson_file.read_text(encoding="utf-8")
            needle = "\n                platform_specific_headers,"
            self.assertIn(needle, meson_text)
            meson_file.write_text(meson_text.replace(needle, "", 1), encoding="utf-8")
            (inc / "orphan_platform.h").write_text("", encoding="utf-8")
            self.assertIn("orphan_platform.h", uninstalled_headers(inc))

    def test_install_headers_text_inside_string_is_not_a_call(self) -> None:
        """A Meson string that looks like install_headers('ghost.h') installs nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            inc = _copy_include_surface(Path(tmp))
            meson_file = inc / "meson.build"
            meson_text = meson_file.read_text(encoding="utf-8")
            meson_file.write_text(
                meson_text + "\nnote = \"install_headers('ghost.h')\"\n",
                encoding="utf-8",
            )
            (inc / "ghost.h").write_text("", encoding="utf-8")
            self.assertEqual(uninstalled_headers(inc), ["ghost.h"])

    def test_platform_specific_headers_multiline_and_double_quotes(self) -> None:
        """Multiline/double-quoted platform lists are installed, not missed."""
        with tempfile.TemporaryDirectory() as tmp:
            inc = _copy_include_surface(Path(tmp))
            meson_file = inc / "meson.build"
            meson_text = meson_file.read_text(encoding="utf-8")
            extra = "\nplatform_specific_headers += [\n" '  "multi_a.h",\n' '  "multi_b.h",\n' "]\n"
            meson_file.write_text(meson_text + extra, encoding="utf-8")
            (inc / "multi_a.h").write_text("", encoding="utf-8")
            (inc / "multi_b.h").write_text("", encoding="utf-8")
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
