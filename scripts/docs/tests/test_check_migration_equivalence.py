#!/usr/bin/env python3
# Copyright 2026 luoye-cpu
# SPDX-License-Identifier: EUPL-1.2
"""Tests for the migration-equivalence checker (issue 2331)."""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import scripts.docs.check_migration_equivalence as checker
from scripts.docs.check_migration_equivalence import (
    EXIT_FAILURE,
    EXIT_SUCCESS,
    EXIT_UNREADABLE,
    check_page,
    main,
    parse_blocks,
    parse_rows,
    snapshot_pooled_mean,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PAGE = REPO_ROOT / "docs" / "usage" / "migration.md"
SNAPSHOT = REPO_ROOT / "testdata" / "scores_cpu_576.json"

PAGE_TEXT = PAGE.read_text(encoding="utf-8")
POOLED = snapshot_pooled_mean(SNAPSHOT)

EXPECTED_IDS = {
    "cli-vmafx-default",
    "cli-netflix-compat",
    "python-run-vmaf",
    "ffmpeg-upstream",
    "ffmpeg-libvmaf",
    "fqm-vmaf",
    "easyvmaf-aligned",
    "easyvmaf-auto-prep",
}


def _fake_run(
    score: float, *, probe_error: type[Exception] = OSError
) -> Callable[..., types.SimpleNamespace]:
    """A run_command stand-in: probes fail, real invocations print a score."""

    def fake_run(
        cmd: list[str],
        allowed_executables: list[str],
        capture_output: bool,
        text: bool,
        timeout_seconds: float,
        check: bool = False,
        cwd: str | None = None,
    ) -> types.SimpleNamespace:
        if cmd[1:2] == ["-c"] or cmd[1:2] == ["-h"]:
            raise probe_error("probe refused")
        return types.SimpleNamespace(
            stdout=json.dumps({"pooled_metrics": {"vmaf": {"mean": score}}}),
            stderr="",
            returncode=0,
        )

    return fake_run


def test_real_page_passes_structurally() -> None:
    """The checked-in page holds against the checked-in snapshot."""
    assert check_page(PAGE_TEXT, POOLED) == []


def test_real_page_ids_and_blocks_pair_up() -> None:
    rows = parse_rows(PAGE_TEXT)
    blocks = parse_blocks(PAGE_TEXT)
    assert set(rows) == EXPECTED_IDS
    assert set(blocks) == EXPECTED_IDS - {"easyvmaf-auto-prep", "easyvmaf-aligned"}


def test_every_equivalent_row_quotes_the_snapshot_mean() -> None:
    for row in parse_rows(PAGE_TEXT).values():
        if not row.not_equivalent:
            assert row.expected == pytest.approx(POOLED, abs=1e-6)


def test_drifted_number_fails(tmp_path: Path) -> None:
    page = tmp_path / "migration.md"
    page.write_text(PAGE_TEXT.replace("`94.32301`", "`94.9`"), encoding="utf-8")
    assert main(["--page", str(page), "--snapshot", str(SNAPSHOT)]) == EXIT_FAILURE


def test_missing_adr_link_fails(tmp_path: Path) -> None:
    stripped = PAGE_TEXT.replace(
        "([Pairing the two inputs](ffmpeg.md#pairing-the-two-inputs), ADR-2165)",
        "([Pairing the two inputs](ffmpeg.md#pairing-the-two-inputs))",
    )
    page = tmp_path / "migration.md"
    page.write_text(stripped, encoding="utf-8")
    assert main(["--page", str(page), "--snapshot", str(SNAPSHOT)]) == EXIT_FAILURE


def test_nonexistent_adr_number_fails(tmp_path: Path) -> None:
    fake_adr = "ADR-" + "9999"  # keep the synthetic number out of the source-citation gate
    page = tmp_path / "migration.md"
    page.write_text(PAGE_TEXT.replace("ADR-2165", fake_adr), encoding="utf-8")
    assert main(["--page", str(page), "--snapshot", str(SNAPSHOT)]) == EXIT_FAILURE


def test_equivalent_row_without_block_fails(tmp_path: Path) -> None:
    marker = "<!-- migration-check:cli-netflix-compat exec=cli -->\n"
    assert marker in PAGE_TEXT
    page = tmp_path / "migration.md"
    page.write_text(PAGE_TEXT.replace(marker, ""), encoding="utf-8")
    assert main(["--page", str(page), "--snapshot", str(SNAPSHOT)]) == EXIT_FAILURE


def test_not_equivalent_row_with_block_fails(tmp_path: Path) -> None:
    block = parse_blocks(PAGE_TEXT)["fqm-vmaf"].command
    marker = "<!-- migration-check:easyvmaf-auto-prep exec=wrapper -->\n"
    page = tmp_path / "migration.md"
    page.write_text(PAGE_TEXT + f"\n{marker}```bash\n{block}```\n", encoding="utf-8")
    assert main(["--page", str(page), "--snapshot", str(SNAPSHOT)]) == EXIT_FAILURE


def test_not_equivalent_row_with_only_an_adr_is_rejected() -> None:
    page_text = (
        "| Check id | Expected pooled mean | Status | Notes |\n"
        "|---|---|---|---|\n"
        "| `only-row` | n/a | not equivalent | ADR-2165 |\n"
        "\n"
        "<!-- migration-check:other exec=cli -->\n"
        "```bash\n"
        "vmaf --version\n"
        "```\n"
    )
    failures = check_page(page_text, POOLED)
    assert any("must explain why it is not equivalent" in failure for failure in failures)


def test_row_notes_uses_only_the_notes_cell() -> None:
    page_text = (
        "| Check id | Expected pooled mean | Status | Notes |\n"
        "|---|---|---|---|\n"
        "| `only-row` | n/a | not equivalent | n/a not equivalent ADR-2165 |\n"
    )
    assert checker._row_notes(page_text, "only-row") == "n/a not equivalent ADR-2165"


def test_command_block_comments_are_not_arguments() -> None:
    """A trailing `# stock upstream` note stays a note, not an ffmpeg argument."""
    block = checker.TaggedBlock(
        "synthetic",
        "ffmpeg",
        'ffmpeg -i a.yuv -lavfi "libvmaf=x" -  # stock upstream\n',
    )
    argv = checker._join_command(block)
    assert "libvmaf=x" in argv
    assert "#" not in argv
    assert "stock" not in argv
    continued = checker.TaggedBlock("continued", "cli", "vmaf --a 1 \\   \n    --b 2\n")
    assert checker._join_command(continued) == ["vmaf", "--a", "1", "--b", "2"]


def test_duplicate_check_row_is_unreadable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = PAGE_TEXT.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("| `cli-vmafx-default` |"))
    duplicate = lines[index]
    page = tmp_path / "migration.md"
    page.write_text(
        "\n".join([*lines[: index + 1], duplicate, *lines[index + 1 :]]) + "\n",
        encoding="utf-8",
    )
    assert main(["--page", str(page), "--snapshot", str(SNAPSHOT)]) == EXIT_UNREADABLE
    out = capsys.readouterr().out
    assert "UNREADABLE: line" in out
    assert "duplicate check id" in out


def test_probe_status_and_unknown_filter_skip_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(
        cmd: list[str],
        allowed_executables: list[str],
        capture_output: bool,
        text: bool,
        timeout_seconds: float,
        check: bool = False,
        cwd: str | None = None,
    ) -> types.SimpleNamespace:
        if cmd[1:2] == ["-c"]:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="no vmaf")
        if cmd[1:2] == ["-h"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="Unknown filter 'vmafx'.")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(checker, "run_command", fake_run)
    skip, output = checker._run_python_row(["python", "-m", "vmaf"], None)
    assert skip is not None and "not importable" in skip
    assert output == ""
    skip, output = checker._run_ffmpeg_row(["ffmpeg", "-lavfi", "[0:v][1:v]vmafx=x"], None)
    assert skip is not None and "no ffmpeg carrying the vmafx filter" in skip
    assert output == ""


def test_ordinary_tables_are_not_check_rows(tmp_path: Path) -> None:
    page = tmp_path / "migration.md"
    page.write_text(
        "| Check id | Expected pooled mean | Status | Notes |\n"
        "|---|---|---|---|\n"
        "| `only-row` | `94.32301` | equivalent | — |\n"
        "\n"
        "| Tool | Scores | Notes |\n"
        "|---|---|---|\n"
        "| `ffmpeg-quality-metrics` | libvmaf scores | drives FFmpeg |\n",
        encoding="utf-8",
    )
    rows = parse_rows(page.read_text(encoding="utf-8"))
    assert list(rows) == ["only-row"]


def test_pipes_inside_backticks_do_not_split_cells() -> None:
    page_text = (
        "| Check id | Expected pooled mean | Status | Notes |\n"
        "|---|---|---|---|\n"
        "| `only-row` | n/a | not equivalent | a `x|y` note with enough words ADR-2165 |\n"
    )
    rows = parse_rows(page_text)
    assert rows["only-row"].not_equivalent
    assert "x|y" in checker._row_notes(page_text, "only-row")


def test_malformed_table_rows_are_rejected() -> None:
    with pytest.raises(ValueError, match="status must be"):
        parse_rows(
            "| Check id | Expected pooled mean | Status | Notes |\n"
            "|---|---|---|---|\n"
            "| `cli-y` | `94.3` | maybe | a note with enough words here |\n"
        )
    with pytest.raises(ValueError, match="must quote the pooled mean"):
        parse_rows(
            "| Check id | Expected pooled mean | Status | Notes |\n"
            "|---|---|---|---|\n"
            "| `cli-x` | bogus | equivalent | a note with enough words here |\n"
        )
    with pytest.raises(ValueError, match="check id must be one backticked id"):
        parse_rows(
            "| Check id | Expected pooled mean | Status | Notes |\n"
            "|---|---|---|---|\n"
            "| bad_id | 1.0 | equivalent | a note with enough words here |\n"
        )
    with pytest.raises(ValueError, match="must quote n/a"):
        parse_rows(
            "| Check id | Expected pooled mean | Status | Notes |\n"
            "|---|---|---|---|\n"
            "| `cli-x` | bogus | not equivalent | a note with enough words ADR-2165 |\n"
        )


def test_marker_must_be_followed_by_its_own_fence() -> None:
    with pytest.raises(ValueError, match="must be followed by a fenced bash block"):
        parse_blocks("<!-- migration-check:x exec=cli -->\ntext\n```bash\nvmaf\n```\n")
    with pytest.raises(ValueError, match="must be followed by a fenced bash block"):
        parse_blocks(
            "<!-- migration-check:x exec=cli -->\n"
            "<!-- migration-check:y exec=cli -->\n"
            "```bash\nvmaf\n```\n"
        )


def test_command_block_rejects_an_unescaped_newline() -> None:
    block = checker.TaggedBlock("two", "cli", "vmaf a\necho b\n")
    with pytest.raises(ValueError, match="more than one command"):
        checker._join_command(block)


def test_json_edge_cases_are_schema_errors() -> None:
    with pytest.raises(TypeError, match="pooled_metrics must be an object"):
        checker._json_pooled_mean('{"pooled_metrics": null}')
    with pytest.raises(TypeError, match="not a number"):
        checker._json_pooled_mean('{"pooled_metrics": {"vmaf": {"mean": true}}}')
    with pytest.raises(TypeError, match="frame 1 vmaf is not a number"):
        checker._score_parsers()["wrapper"]('{"vmaf": [{"vmaf": 94.3}, {"vmaf": null}]}')
    with pytest.raises(TypeError, match="not finite"):
        checker._json_pooled_mean('{"pooled_metrics": {"vmaf": {"mean": NaN}}}')
    with pytest.raises(TypeError, match="not finite"):
        checker._json_pooled_mean('{"pooled_metrics": {"vmaf": {"mean": Infinity}}}')
    with pytest.raises(TypeError, match="wrapper frame 0 vmaf is not finite"):
        checker._score_parsers()["wrapper"]('{"vmaf": [{"vmaf": NaN}]}')
    with pytest.raises(ValueError, match="unrecognized wrapper JSON"):
        checker._score_parsers()["wrapper"]('{"meta": {"vmaf": 94.3}}')


def test_snapshot_mean_is_the_pinned_value() -> None:
    assert SNAPSHOT.is_file()
    data = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert data["backend_used"] == "cpu"
    assert pytest.approx(94.32301, abs=1e-6) == POOLED


def test_ffmpeg_parser_reads_the_json_stdout() -> None:
    """Every FFmpeg row sets log_fmt=json and log_path=/dev/stdout."""
    payload = json.dumps({"pooled_metrics": {"vmaf": {"mean": POOLED}}})
    assert checker._score_parsers()["ffmpeg"](payload) == pytest.approx(POOLED)


def test_wrapper_parser_reads_fqm_frames() -> None:
    payload = json.dumps({"vmaf": [{"vmaf": POOLED}, {"vmaf": 94.0}]})
    assert checker._score_parsers()["wrapper"](payload) == pytest.approx((POOLED + 94.0) / 2)


def test_wrapper_parser_reads_easyvmaf_summary() -> None:
    payload = json.dumps({"vmaf": {"vmaf_hd": POOLED}})
    assert checker._score_parsers()["wrapper"](payload) == pytest.approx(POOLED)


def test_json_aggregate_shape_is_accepted() -> None:
    assert checker._json_pooled_mean('{"aggregate": {"VMAF_score": 94.32301}}') == pytest.approx(
        POOLED
    )


def test_cli_row_executes_and_compares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--execute with a stubbed runner: a matching score passes, a drifted one fails."""
    stub = tmp_path / "vmafx-stub"
    stub.write_text("stub", encoding="utf-8")
    argv = [
        "--page",
        str(PAGE),
        "--snapshot",
        str(SNAPSHOT),
        "--execute",
        "--bin",
        str(stub),
    ]
    monkeypatch.setattr(checker, "run_command", _fake_run(POOLED))
    monkeypatch.setattr(checker, "which", lambda _name: None)
    assert main(argv) == EXIT_SUCCESS
    out = capsys.readouterr().out
    assert "OK cli-vmafx-default" in out
    assert "OK cli-netflix-compat" in out
    assert "SKIP python-run-vmaf" in out
    assert "SKIP ffmpeg-libvmaf" in out
    assert "SKIP fqm-vmaf" in out

    monkeypatch.setattr(checker, "run_command", _fake_run(94.99))
    assert main(argv) == EXIT_FAILURE
    assert "scored 94.99" in capsys.readouterr().out


def test_execute_reports_an_unparseable_pooled_metrics_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row that prints a non-object pooled_metrics ends as a finding, not a traceback."""
    stub = tmp_path / "vmafx-stub"
    stub.write_text("stub", encoding="utf-8")

    def fake_run(
        cmd: list[str],
        allowed_executables: list[str],
        capture_output: bool,
        text: bool,
        timeout_seconds: float,
        check: bool = False,
        cwd: str | None = None,
    ) -> types.SimpleNamespace:
        if cmd[1:2] == ["-c"] or cmd[1:2] == ["-h"]:
            raise OSError("probe refused")
        return types.SimpleNamespace(stdout='{"pooled_metrics": null}', stderr="", returncode=0)

    monkeypatch.setattr(checker, "run_command", fake_run)
    monkeypatch.setattr(checker, "which", lambda _name: None)
    argv = [
        "--page",
        str(PAGE),
        "--snapshot",
        str(SNAPSHOT),
        "--execute",
        "--bin",
        str(stub),
    ]
    assert main(argv) == EXIT_FAILURE
    assert "output unparseable" in capsys.readouterr().out


def test_execute_without_toolchain_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("VMAF_BIN", raising=False)
    monkeypatch.setattr(checker, "which", lambda _name: None)
    monkeypatch.setattr(checker, "run_command", _fake_run(POOLED))
    argv = [
        "--page",
        str(PAGE),
        "--snapshot",
        str(SNAPSHOT),
        "--execute",
    ]
    assert main(argv) == EXIT_FAILURE
    assert "--execute ran no rows" in capsys.readouterr().out


def test_required_row_that_skips_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("VMAF_BIN", raising=False)
    monkeypatch.setattr(checker, "which", lambda _name: None)
    monkeypatch.setattr(checker, "run_command", _fake_run(POOLED))
    argv = [
        "--page",
        str(PAGE),
        "--snapshot",
        str(SNAPSHOT),
        "--execute",
        "--require",
        "cli-vmafx-default",
    ]
    assert main(argv) == EXIT_FAILURE
    assert "required row cli-vmafx-default did not execute" in capsys.readouterr().out


def test_relative_binary_must_exist() -> None:
    with pytest.raises(ValueError, match="vmaf binary not found"):
        checker._resolve_cli_binary("build/tools/absent-vmaf")


def test_resolve_cli_binary_uses_which(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "which", lambda name: f"/opt/{name}")
    assert checker._resolve_cli_binary("vmafx-stub") == "/opt/vmafx-stub"


def test_run_cli_row_without_a_binary() -> None:
    assert checker._run_cli_row(["vmafx"], None) == (
        "no vmaf binary (--bin or $VMAF_BIN)",
        "",
    )


def test_run_python_row_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "_probe", lambda _cmd, _allowed: (0, ""))
    monkeypatch.setattr(
        checker,
        "_safe_run",
        lambda _cmd, _allowed: json.dumps({"pooled_metrics": {"vmaf": {"mean": POOLED}}}),
    )
    skip, output = checker._run_python_row(["python", "-m", "vmaf"], None)
    assert skip is None
    assert checker._score_parsers()["python"](output) == pytest.approx(POOLED)


def test_run_ffmpeg_row_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "_probe", lambda _cmd, _allowed: (0, " libvmafx filter "))
    monkeypatch.setattr(
        checker,
        "_safe_run",
        lambda _cmd, _allowed: json.dumps({"pooled_metrics": {"vmaf": {"mean": POOLED}}}),
    )
    skip, output = checker._run_ffmpeg_row(["ffmpeg", "-lavfi", "[0:v][1:v]vmafx=x"], None)
    assert skip is None
    assert checker._score_parsers()["ffmpeg"](output) == pytest.approx(POOLED)


def test_safe_run_uses_the_repository_root(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str | None] = {}

    def fake_run(
        cmd: list[str],
        allowed_executables: list[str],
        capture_output: bool,
        text: bool,
        timeout_seconds: float,
        check: bool = False,
        cwd: str | None = None,
    ) -> types.SimpleNamespace:
        captured["cwd"] = cwd
        return types.SimpleNamespace(stdout="score", stderr="", returncode=0)

    monkeypatch.setattr(checker, "run_command", fake_run)
    assert checker._safe_run(["tool"], ["tool"]) == "score"
    assert captured["cwd"] == str(checker.REPO_ROOT)


def test_run_wrapper_row_requires_the_fixture_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "which", lambda _name: "/bin/tool")
    monkeypatch.setattr(checker, "FIXTURE_DIR", tmp_path / "missing")
    with pytest.raises(ValueError, match="wrapped fixture pair missing"):
        checker._run_wrapper_row(["tool"], None)
    fixture = tmp_path / "fixtures"
    fixture.mkdir()
    (fixture / "dis.mkv").write_text("dis", encoding="utf-8")
    (fixture / "ref.mkv").write_text("ref", encoding="utf-8")
    monkeypatch.setattr(checker, "FIXTURE_DIR", fixture)
    monkeypatch.setattr(checker, "_safe_run", lambda _cmd, _allowed: '{"vmaf": [{"vmaf": 94.3}]}')
    skip, output = checker._run_wrapper_row(["tool"], None)
    assert skip is None
    assert checker._score_parsers()["wrapper"](output) == pytest.approx(94.3)
