#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for rewriting relative Markdown links in docs/changelog-archive/."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import run as run_command
from scripts.release.archive_links import (
    ARCHIVE_REWRITTEN_NOTE,
    EXIT_ALREADY_REWRITTEN,
    main,
    rewrite_for_archive,
)


def test_positive_root_and_single_parent_inline_links() -> None:
    """Rewrite root-relative and single-parent inline targets to ../../X."""
    sample = "See [guide](docs/guide.md), [script](../scripts/run.sh), and [root](README.md).\n"
    expected = (
        "See [guide](../../docs/guide.md), "
        "[script](../../scripts/run.sh), and [root](../../README.md).\n"
    )
    assert rewrite_for_archive(sample) == expected


def test_positive_reference_definitions_and_mixed_order() -> None:
    """Rewrite reference definitions and inline links in any document order."""
    sample = (
        "[early]: docs/early.md\n"
        "Body with [inline](scripts/tool.py) and [late][late].\n"
        '[late]: ../docs/late.md "Late title"\n'
    )
    expected = (
        "[early]: ../../docs/early.md\n"
        "Body with [inline](../../scripts/tool.py) and [late][late].\n"
        '[late]: ../../docs/late.md "Late title"\n'
    )
    assert rewrite_for_archive(sample) == expected


def test_positive_angle_brackets_and_fragments() -> None:
    """Rewrite angle-bracketed targets inside brackets and keep #frag suffixes."""
    sample = (
        "Inline [spaced](<docs/a b.md>) and [sec](docs/guide.md#intro) "
        'and [upsec](../docs/guide.md#part-2 "Part 2").\n'
        "[ref-space]: <../docs/c d.md#anchor>\n"
    )
    expected = (
        "Inline [spaced](<../../docs/a b.md>) and [sec](../../docs/guide.md#intro) "
        'and [upsec](../../docs/guide.md#part-2 "Part 2").\n'
        "[ref-space]: <../../docs/c d.md#anchor>\n"
    )
    assert rewrite_for_archive(sample) == expected


def test_negative_schemes_anchors_slash_and_existing_archive_paths() -> None:
    """Leave URL schemes, anchors, leading-slash paths, and ../../X targets unchanged."""
    sample = (
        "- [https](https://example.org/docs/a.md)\n"
        "- [http](http://example.org/x)\n"
        "- [mail](mailto:maintainers@example.org)\n"
        "- [custom](git+ssh://example.org/repo.git)\n"
        "- [anchor](#section-one) and [bare](#)\n"
        "- [slash](/abs/path.md)\n"
        "- [already](../../CHANGELOG.md) and [deeper](../../../other.md)\n"
        "- [docs/guide.md](https://example.org/guide)\n"
        "[ref-url]: mailto:ops@example.org\n"
        "[ref-ok]: ../../docs/already.md\n"
    )
    assert rewrite_for_archive(sample) == sample


def test_negative_fenced_and_inline_code_unchanged() -> None:
    """Never rewrite link-shaped text inside fenced blocks or inline code spans."""
    sample = (
        "Keep `[inline](docs/a.md)` and ``[double](../docs/b.md)`` untouched,\n"
        "rewrite [real](docs/real.md).\n\n"
        "```markdown\n"
        "[fenced](docs/fenced.md)\n"
        "[fref]: ../docs/fref.md\n"
        "```\n\n"
        "~~~text\n"
        "[tilde](docs/tilde.md)\n"
        "~~~\n"
    )
    expected = sample.replace("[real](docs/real.md)", "[real](../../docs/real.md)")
    assert rewrite_for_archive(sample) == expected


def test_boundary_empty_plain_and_edge_lines() -> None:
    """Handle empty input, plain prose, two links on one line, and no trailing newline."""
    assert rewrite_for_archive("") == ""
    plain = "No links here.\nStill none."
    assert rewrite_for_archive(plain) == plain

    edge = "[first](docs/first.md) and [second](../docs/second.md)\nmiddle\n[last](docs/last.md)"
    expected = (
        "[first](../../docs/first.md) and [second](../../docs/second.md)\n"
        "middle\n"
        "[last](../../docs/last.md)"
    )
    assert rewrite_for_archive(edge) == expected


def test_boundary_crlf_line_endings_preserved() -> None:
    """Preserve CRLF line endings across prose, fences, and reference definitions."""
    sample = (
        "[one](docs/one.md)\r\n"
        "```markdown\r\n"
        "[skip](docs/skip.md)\r\n"
        "```\r\n"
        "[ref]: ../docs/two.md\r\n"
    )
    expected = (
        "[one](../../docs/one.md)\r\n"
        "```markdown\r\n"
        "[skip](docs/skip.md)\r\n"
        "```\r\n"
        "[ref]: ../../docs/two.md\r\n"
    )
    result = rewrite_for_archive(sample)
    assert result == expected
    assert "\n" not in result.replace("\r\n", "")


def test_cli_rewrites_in_place_and_prints_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify the CLI rewrites files in place, prints target counts, and rejects missing files."""
    archive = tmp_path / "0.1.0.md"
    archive.write_text(
        "[a](docs/a.md) [b](../docs/b.md) [ok](https://example.org) [self](#h)\n"
        "[ref]: scripts/c.py\n",
        encoding="utf-8",
        newline="\n",
    )
    script = Path(__file__).resolve().parents[1] / "archive_links.py"
    proc = run_command(
        [sys.executable, "-B", str(script), str(archive)],
        allowed_executables=(sys.executable,),
        capture_output=True,
        text=True,
        check=True,
        timeout_seconds=30,
    )
    assert isinstance(proc.stdout, str)
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1
    assert str(archive) in lines[0]
    assert "3 targets rewritten" in lines[0]
    assert archive.read_text(encoding="utf-8") == (
        "[a](../../docs/a.md) [b](../../docs/b.md) [ok](https://example.org) [self](#h)\n"
        "[ref]: ../../scripts/c.py\n"
    )

    rc = main([str(tmp_path / "missing.md")])
    _, err = capsys.readouterr()
    assert rc == 1
    assert "archive_links:" in err


def test_positive_footnotes_lists_and_containers() -> None:
    """Rewrite inline links in footnotes, list continuations, and MkDocs containers."""
    assert (
        rewrite_for_archive("[^n]: See [guide](docs/guide.md).\n")
        == "[^n]: See [guide](../../docs/guide.md).\n"
    )
    assert (
        rewrite_for_archive("- item\n\n    see [x](docs/x.md)\n")
        == "- item\n\n    see [x](../../docs/x.md)\n"
    )
    assert (
        rewrite_for_archive("!!! note\n\n    see [x](docs/x.md)\n")
        == "!!! note\n\n    see [x](../../docs/x.md)\n"
    )
    containers = (
        "???+ warning\n\n    first\n\n    see [y](docs/y.md)\n\n"
        '=== "Tab"\n\n    see [z](docs/z.md)\n'
    )
    expected = (
        "???+ warning\n\n    first\n\n    see [y](../../docs/y.md)\n\n"
        '=== "Tab"\n\n    see [z](../../docs/z.md)\n'
    )
    assert rewrite_for_archive(containers) == expected


def test_negative_indented_code_blocks_unchanged() -> None:
    """Keep space-indented, tab-indented, multi-chunk, and leading code blocks verbatim."""
    after_prose = "[a](docs/a.md)\n\n    [example](docs/a.md)\n"
    assert rewrite_for_archive(after_prose) == "[a](../../docs/a.md)\n\n    [example](docs/a.md)\n"

    tab_code = "[a](docs/a.md)\n\n\t[example](docs/a.md)\n"
    assert rewrite_for_archive(tab_code) == "[a](../../docs/a.md)\n\n\t[example](docs/a.md)\n"

    split_code = "    [one](docs/one.md)\n\n    [two](docs/two.md)\n"
    assert rewrite_for_archive(split_code) == split_code

    leading_code = "    [start](docs/start.md)\n\n[after](docs/after.md)\n"
    assert (
        rewrite_for_archive(leading_code)
        == "    [start](docs/start.md)\n\n[after](../../docs/after.md)\n"
    )


def test_boundary_three_space_indent_and_caret_labels() -> None:
    """Rewrite 3-space-indented lines and non-footnote caret reference labels."""
    three_space = "Lead.\n\n   [three](docs/three.md)\n"
    assert rewrite_for_archive(three_space) == "Lead.\n\n   [three](../../docs/three.md)\n"

    assert (
        rewrite_for_archive("[^]: x\n[a^b]: docs/a.md\n")
        == "[^]: ../../x\n[a^b]: ../../docs/a.md\n"
    )


def test_r1_reference_prose_and_titled_definitions() -> None:
    """Skip [label]: prose lines while rewriting titled reference definitions."""
    assert (
        rewrite_for_archive("[NOTE]: See [guide](docs/guide.md) for details.\n")
        == "[NOTE]: See [guide](../../docs/guide.md) for details.\n"
    )
    assert rewrite_for_archive('[foo]: docs/foo.md "T"\n') == '[foo]: ../../docs/foo.md "T"\n'
    assert rewrite_for_archive("[foo]: docs/foo.md 'T'\n") == "[foo]: ../../docs/foo.md 'T'\n"
    assert rewrite_for_archive("[foo]: docs/foo.md (T)\n") == "[foo]: ../../docs/foo.md (T)\n"
    assert rewrite_for_archive("[foo]: [bar](docs/bar.md)\n") == "[foo]: ../../[bar](docs/bar.md)\n"


def test_r2_container_continuations_and_closing() -> None:
    """Keep container context across continuations and close on unindented blocks."""
    bold_list = "- **Title.** line 1\n  line 2\n\n    continuation [x](docs/x.md)\n"
    assert (
        rewrite_for_archive(bold_list)
        == "- **Title.** line 1\n  line 2\n\n    continuation [x](../../docs/x.md)\n"
    )
    plain_list = "- item\n  more text\n\n    see [x](docs/x.md)\n"
    assert (
        rewrite_for_archive(plain_list) == "- item\n  more text\n\n    see [x](../../docs/x.md)\n"
    )
    footnote = "[^n]: para 1\n\n    para 2 [x](docs/x.md)\n"
    assert rewrite_for_archive(footnote) == "[^n]: para 1\n\n    para 2 [x](../../docs/x.md)\n"
    lazy_list = "- item\nlazy line\n\n    see [x](docs/x.md)\n"
    assert rewrite_for_archive(lazy_list) == "- item\nlazy line\n\n    see [x](../../docs/x.md)\n"
    closed_by_prose = "- item\n\nProse.\n\n    [code](docs/c.md)\n"
    assert rewrite_for_archive(closed_by_prose) == closed_by_prose
    closed_by_heading = "- item\n\n### Section\n\n    [code](docs/c.md)\n"
    assert rewrite_for_archive(closed_by_heading) == closed_by_heading


def test_r3_nested_fences_and_eight_space_code_in_containers() -> None:
    """Mask nested fences and 8-column code in containers while rewriting 7-space prose."""
    tilde_fence = "- item\n\n    ~~~md\n    [ex](docs/ex.md)\n    ~~~\n"
    assert rewrite_for_archive(tilde_fence) == tilde_fence
    backtick_fence = "- item\n\n    ```md\n    [ex](docs/ex.md)\n    ```\n"
    assert rewrite_for_archive(backtick_fence) == backtick_fence
    unclosed_fence = "- item\n\n    ~~~md\n    [ex](docs/ex.md)\n"
    assert rewrite_for_archive(unclosed_fence) == unclosed_fence
    eight_space = "- item\n\n        [code](docs/c.md)\n"
    assert rewrite_for_archive(eight_space) == eight_space
    seven_space = "- item\n\n       [seven](docs/s.md)\n"
    assert rewrite_for_archive(seven_space) == "- item\n\n       [seven](../../docs/s.md)\n"


def test_r4_linked_images_and_plain_images() -> None:
    """Rewrite both outer link and inner image targets in linked and standalone images."""
    assert (
        rewrite_for_archive("[![icon](docs/icon.png)](docs/page.md)\n")
        == "[![icon](../../docs/icon.png)](../../docs/page.md)\n"
    )
    assert rewrite_for_archive("![alt](docs/img.png)\n") == "![alt](../../docs/img.png)\n"


def test_r5_cli_refuses_already_rewritten_and_handles_multi_or_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refuse already-rewritten archives atomically; support multiple and zero-change files."""
    rewritable = tmp_path / "fresh.md"
    rewritable_bytes = b"[a](docs/a.md)\n"
    rewritable.write_bytes(rewritable_bytes)
    already = tmp_path / "1.0.0-rc.1.md"
    already_bytes = (
        f"# Archive\n\n{ARCHIVE_REWRITTEN_NOTE}.\n\n---\n\n"
        "[r](../development/release.md) [s](1.0.0-rc.1.md)\n"
    ).encode("utf-8")
    already.write_bytes(already_bytes)
    rc = main([str(rewritable), str(already)])
    out, err = capsys.readouterr()
    assert rc == EXIT_ALREADY_REWRITTEN
    assert out == ""
    assert str(already) in err
    assert "already rewritten (archive header present); rewrite the pre-archive body instead" in err
    assert rewritable.read_bytes() == rewritable_bytes
    assert already.read_bytes() == already_bytes

    second = tmp_path / "second.md"
    second.write_bytes(b"[b](docs/b.md) [c](../docs/c.md)\n")
    rc_multi = main([str(rewritable), str(second)])
    out_multi, err_multi = capsys.readouterr()
    assert rc_multi == 0
    assert err_multi == ""
    assert out_multi.splitlines() == [
        f"{rewritable}: 1 targets rewritten",
        f"{second}: 2 targets rewritten",
    ]
    assert rewritable.read_text(encoding="utf-8") == "[a](../../docs/a.md)\n"
    assert second.read_text(encoding="utf-8") == "[b](../../docs/b.md) [c](../../docs/c.md)\n"

    unchanged = tmp_path / "unchanged.md"
    unchanged_bytes = b"Plain text and [ext](https://example.org).\r\n"
    unchanged.write_bytes(unchanged_bytes)
    rc_zero = main([str(unchanged)])
    out_zero, err_zero = capsys.readouterr()
    assert rc_zero == 0
    assert err_zero == ""
    assert out_zero.splitlines() == [f"{unchanged}: 0 targets rewritten"]
    assert unchanged.read_bytes() == unchanged_bytes


def test_r6_f1_nested_list_paragraph_rewritten() -> None:
    """Rewrite relative link targets in paragraphs inside nested list items."""
    nested_list = "- outer\n\n    - inner\n\n        [x](docs/x.md)\n"
    assert (
        rewrite_for_archive(nested_list)
        == "- outer\n\n    - inner\n\n        [x](../../docs/x.md)\n"
    )


def test_r6_f2_escaped_title_definition_rewritten() -> None:
    """Rewrite reference definitions whose single-line title contains inner quotes."""
    escaped_title = '[x]: docs/x.md "A \\"quoted\\" title"\n\nSee [x].\n'
    assert (
        rewrite_for_archive(escaped_title)
        == '[x]: ../../docs/x.md "A \\"quoted\\" title"\n\nSee [x].\n'
    )


def test_r6_f3_escaped_bracket_stays_verbatim() -> None:
    """Leave backslash-escaped opening brackets untouched during archive rewrite."""
    escaped_bracket = "\\[example](docs/a.md)\n"
    assert rewrite_for_archive(escaped_bracket) == escaped_bracket
