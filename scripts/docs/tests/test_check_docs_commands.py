#!/usr/bin/env python3
# Copyright 2026 luoye-cpu
# SPDX-License-Identifier: EUPL-1.2
"""Tests for the tutorial/cookbook run-check docs command checker (issue 2330)."""

from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import scripts.docs.check_docs_commands as checker
from scripts.docs.check_docs_commands import (
    EXIT_FAILURE,
    EXIT_SUCCESS,
    EXIT_UNREADABLE,
    main,
    parse_blocks,
    snapshot_numbers,
)

PAGE = checker.ROOT / "docs" / "tutorials" / "score-a-pair.md"


def test_real_pages_pass_structurally() -> None:
    assert main([]) == EXIT_SUCCESS


def test_every_run_check_block_is_unique_and_nonempty() -> None:
    pages = [
        (p.relative_to(checker.ROOT).as_posix(), checker._read(p))
        for d in checker.PAGES_DIRS
        for p in sorted(d.glob("*.md"))
    ]
    blocks = parse_blocks(pages)
    ids = [b.block_id for b in blocks]
    assert len(ids) == len(set(ids)), "duplicate run-check ids"
    assert all(b.command.strip() for b in blocks)


def test_snapshot_numbers_are_pinned() -> None:
    numbers = snapshot_numbers()
    for expected in ("94.32301", "94.284562", "93.129024"):
        assert expected in numbers, expected
    for recorded in ("76.667830", "83.782079"):
        assert recorded in numbers, recorded


def test_invented_number_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    monkeypatch.setattr(checker, "SNAPSHOTS", [])
    page = tmp_path / "fake.md"
    page.write_text(
        "# Fake\n\n<!-- run-check:x exec=cli -->\n"
        "```bash\nvmaf -r a -d b\n```\n\n"
        "The pooled mean is 91.74213 on this pair.\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_recorded_number_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    monkeypatch.setattr(checker, "SNAPSHOTS", [])
    page = tmp_path / "fake.md"
    page.write_text(
        "# Fake\n\n<!-- run-check:x exec=cli -->\n"
        "```bash\nvmaf -r a -d b\n```\n\n"
        "The snapshot mean is 94.32301 — recorded.\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_SUCCESS


def test_duplicate_id_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    marker = "<!-- run-check:same exec=cli -->\n```bash\nvmaf -r a -d b\n```\n"
    (tmp_path / "one.md").write_text("# One\n\n" + marker, encoding="utf-8")
    (tmp_path / "two.md").write_text("# Two\n\n" + marker, encoding="utf-8")
    assert main([]) == EXIT_FAILURE


def test_page_without_block_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    (tmp_path / "empty.md").write_text("# Empty\n\nnothing here\n", encoding="utf-8")
    assert main([]) == EXIT_FAILURE


def test_marker_must_be_followed_by_shell_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- run-check:bad exec=cli -->\n" "```text\noutput\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_unknown_marker_exec_is_not_silently_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- run-check:bad exec=python -->\n```bash\nvmaf\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_marker_coverage_counts_parsed_blocks_not_marker_substrings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- run-check:bad exec=cli -->\n" "```text\nnot executable\n```\n",
        encoding="utf-8",
    )
    assert parse_blocks([("bad.md", checker._read(page))]) == []
    assert main([]) == EXIT_FAILURE


def test_executable_name_is_checked_before_substitution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- run-check:bad exec=cli -->\n```bash\nvmfa\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_ffmpeg_executable_name_is_checked_before_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- run-check:bad exec=ffmpeg -->\n```bash\nffmepg -version\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_one_block_contains_one_logical_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- run-check:bad exec=cli -->\n```bash\n"
        "vmaf -r a -d b\n jq . report.json\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_unclosed_marked_block_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- run-check:first exec=cli -->\n```bash\nvmaf -r a -d b\n```\n\n"
        "<!-- run-check:second exec=cli -->\n```bash\nvmaf -r a -d b\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


@pytest.mark.parametrize(
    "command",
    [
        "vmaf --version && false",
        "vmaf -r a -d b | cat",
        "vmaf -r a -d b > out.json",
        "vmaf -r a -d b; true",
    ],
)
def test_shell_operators_fail_structural_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        f"# Bad\n\n<!-- run-check:op exec=cli -->\n```bash\n{command}\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_quoted_operator_character_is_a_literal_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "quoted.md"
    page.write_text(
        '# Quoted\n\n<!-- run-check:op exec=cli -->\n```bash\nvmaf -r a -d b -o "&"\n```\n',
        encoding="utf-8",
    )
    assert main([]) == EXIT_SUCCESS


def test_ffmpeg_probe_separates_conversion_from_the_filter_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain ffmpeg conversion does not need the vmafx filter build."""

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], allowed: list[str]) -> types.SimpleNamespace:
        calls.append(cmd)
        if cmd[-1] == "-version":
            return types.SimpleNamespace(returncode=0, stdout="ffmpeg version", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="Unknown filter 'vmafx'.")

    monkeypatch.setattr(checker, "_safe_run", fake_run)
    conversion = ["ffmpeg", "-i", "a.yuv", "-pix_fmt", "yuv420p10le", "-f", "rawvideo", "b.yuv"]
    assert checker._ffmpeg_probe(conversion)[0] is True
    assert calls == [["ffmpeg", "-version"]]

    filtered = [
        "ffmpeg",
        "-i",
        "a.yuv",
        "-lavfi",
        "vmafx=model=version=vmaf_v0.6.1",
        "-f",
        "null",
        "-",
    ]
    assert checker._ffmpeg_probe(filtered)[0] is False
    assert calls[-1][-1] == "filter=vmafx"


@pytest.mark.parametrize("flag", ["-filter_complex", "-vf"])
def test_ffmpeg_probe_reads_filter_argument_after_flag(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], allowed: list[str]) -> types.SimpleNamespace:
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(checker, "_safe_run", fake_run)
    argv = ["ffmpeg", flag, "libvmaf=model=version=vmaf_v0.6.1"]
    assert checker._ffmpeg_probe(argv)[0] is True
    assert calls == [["ffmpeg", "-hide_banner", "-h", "filter=libvmaf"]]


def test_ffmpeg_probe_uses_documented_encoder_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], allowed: list[str]) -> types.SimpleNamespace:
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(checker, "_safe_run", fake_run)
    assert checker._ffmpeg_probe(["ffmpeg", "-c:v", "libx265"])[0] is True
    assert calls == [["ffmpeg", "-hide_banner", "-h", "encoder=libx265"]]


def test_ffmpeg_probe_rejects_unrecognized_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], allowed: list[str]) -> types.SimpleNamespace:
        calls.append(cmd)
        return types.SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="Codec 'libx264' is not recognized by FFmpeg.\n",
        )

    monkeypatch.setattr(checker, "_safe_run", fake_run)
    available, text = checker._ffmpeg_probe(["ffmpeg", "-c:v", "libx264"])
    assert available is False
    assert "not recognized" in text
    assert calls == [["ffmpeg", "-hide_banner", "-h", "encoder=libx264"]]


def test_execute_runs_cli_and_skips_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--execute with a stubbed runner: cli blocks run, ffmpeg blocks skip."""

    def fake_run(
        cmd: list[str],
        allowed_executables: list[str],
        capture_output: bool,
        text: bool,
        timeout_seconds: float,
        cwd: str | None = None,
    ) -> types.SimpleNamespace:
        if cmd[0] == "ffmpeg":
            return types.SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="Unknown filter 'vmafx'.",
            )
        assert cmd[0].endswith("stub-vmafx")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(checker, "run_command", fake_run)
    monkeypatch.setattr(
        checker, "PAGES_DIRS", [checker.PAGES_DIRS[0]]
    )  # tutorials only, fewer blocks
    stub = tmp_path / "stub-vmafx"
    stub.touch()
    argv = ["--execute", "--bin", str(stub)]
    code = main(argv)
    out = capsys.readouterr().out
    assert "OK t1-score" in out
    assert code == EXIT_SUCCESS


def test_execute_without_any_toolchain_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "run_command", None)
    # The cli binary is absent, and ffmpeg probes raise: no block can run.
    argv = ["--execute", "--bin", str(tmp_path / "absent")]
    # _safe_run is patched away via run_command being None only if referenced;
    # instead patch _safe_run to raise for probes.
    monkeypatch.setattr(
        checker, "_safe_run", lambda cmd, allowed: (_ for _ in ()).throw(RuntimeError("no"))
    )
    assert main(argv) == EXIT_FAILURE


def test_execute_fails_when_cli_blocks_have_no_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocks = [
        checker.Block("cli", "cli", "vmaf -r a -d b\n", "fake.md"),
        checker.Block("encode", "ffmpeg", "ffmpeg -version\n", "fake.md"),
    ]
    monkeypatch.setattr(
        checker, "_run_block", lambda block, binary: (block.exec_class == "ffmpeg", None)
    )
    failures = checker._execute_blocks(argparse.Namespace(), blocks, None)
    assert any("no vmaf binary resolved" in failure for failure in failures)


def test_relative_cli_binary_is_made_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "build" / "tools" / "vmaf"
    binary.parent.mkdir(parents=True)
    binary.touch()
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(bin="build/tools/vmaf")
    resolved = checker._resolve_cli_binary(args)
    assert resolved is not None
    assert Path(resolved).is_absolute()
    assert Path(resolved) == (tmp_path / "build" / "tools" / "vmaf").resolve()


def test_missing_cli_binary_does_not_resolve(tmp_path: Path) -> None:
    args = argparse.Namespace(bin=str(tmp_path / "missing" / "vmaf"))
    assert checker._resolve_cli_binary(args) is None


def test_explicit_missing_bin_does_not_fall_back_to_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_binary = tmp_path / "env-vmaf"
    env_binary.touch()
    monkeypatch.setenv("VMAF_BIN", str(env_binary))
    missing = tmp_path / "missing" / "vmaf"
    args = argparse.Namespace(bin=str(missing))
    assert checker._resolve_cli_binary(args) is None
    blocks = [checker.Block("cli", "cli", "vmaf -r a -d b\n", "fake.md")]
    failures = checker._execute_blocks(args, blocks, checker._resolve_cli_binary(args))
    assert any("--bin" in failure and "$VMAF_BIN" in failure for failure in failures)


def test_recorded_source_allows_same_filename_in_other_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(checker.RECORDED, "93.129024", "docs/reference/index.md pooled min")
    pages = [
        ("docs/tutorials/index.md", ""),
        ("docs/cookbook/index.md", ""),
    ]
    assert checker._recorded_source_failures(pages) == []


def test_recorded_source_matches_repository_relative_page_path() -> None:
    failures = checker._recorded_source_failures(
        [("docs/tutorials/fake.md", ""), ("docs/cookbook/other.md", "")]
    )
    assert failures == []


def test_recorded_source_naming_checked_page_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    monkeypatch.setattr(checker, "SNAPSHOTS", [])
    page = tmp_path / "fake.md"
    page.write_text(
        "# Fake\n\n<!-- run-check:x exec=cli -->\n"
        "```bash\nvmaf -r a -d b\n```\n\n"
        "The mean is 91.74213 on this pair.\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(checker.RECORDED, "91.74213", "fake.md pooled mean")
    assert main([]) == EXIT_FAILURE


def test_misspelt_run_check_marker_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        "# Bad\n\n<!-- runcheck:bad exec=cli -->\n```bash\nvmaf -r a -d b\n```\n\n"
        "<!-- run-check:good exec=cli -->\n```bash\nvmaf -r a -d b\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE
    assert "malformed run-check marker" in capsys.readouterr().out


@pytest.mark.parametrize("typo", ["run-chek", "runchek"])
def test_typoed_marker_with_exec_class_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typo: str,
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    page = tmp_path / "bad.md"
    page.write_text(
        f"# Bad\n\n<!-- {typo}:bad exec=cli -->\n"
        "```bash\nvmaf -r a -d b\n```\n\n"
        "<!-- run-check:good exec=cli -->\n```bash\nvmaf -r a -d b\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE
    assert "malformed run-check marker" in capsys.readouterr().out


def test_number_scan_ignores_html_comments_and_fences() -> None:
    text = (
        "# Page\n\n"
        "<!-- a stale 91.74213 in a comment -->\n\n"
        "```text\n91.74213 inside a fence\n```\n\n"
        "The recorded value is 94.32301.\n"
    )
    assert checker.NUMBER_RE.findall(checker._number_scan_text(text)) == [
        "91.74213",
        "94.32301",
    ]


def test_wrong_number_in_output_fence_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    monkeypatch.setattr(checker, "SNAPSHOTS", [])
    page = tmp_path / "fake.md"
    page.write_text(
        "# Fake\n\n<!-- run-check:x exec=cli -->\n"
        "```bash\nvmaf -r a -d b\n```\n\n"
        "```text\n{'mean': 94.92301}\n```\n",
        encoding="utf-8",
    )
    assert main([]) == EXIT_FAILURE


def test_execute_uses_isolated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    (tmp_path / "fake.md").write_text(
        "# Fake\n\n<!-- run-check:x exec=cli -->\n```bash\nvmaf -r a -d b\n```\n",
        encoding="utf-8",
    )
    seen_cwds: list[str] = []

    def fake_run(
        cmd: list[str],
        allowed_executables: list[str],
        capture_output: bool,
        text: bool,
        timeout_seconds: float,
        cwd: str | None = None,
    ) -> types.SimpleNamespace:
        assert cwd is not None
        seen_cwds.append(cwd)
        assert (Path(cwd) / "testdata").exists()
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(checker, "run_command", fake_run)
    stub = tmp_path / "stub-vmafx"
    stub.touch()
    assert main(["--execute", "--bin", str(stub)]) == EXIT_SUCCESS
    assert seen_cwds
    assert all(Path(cwd) != checker.ROOT for cwd in seen_cwds)


def test_execute_compares_recorded_offset_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = tmp_path / "testdata" / "scores_cpu_offset0.json"
    recorded.parent.mkdir(parents=True)
    recorded.write_text(
        json.dumps({"pooled_metrics": {"vmaf": {"min": 93.129024, "mean": 94.476188}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    block = checker.Block(
        "offset-zero",
        "cli",
        "vmaf -r a -d b --json -o offset0.json\n",
        "docs/cookbook/frame-offset.md",
    )

    def fake_run(cmd: list[str], allowed: list[str]) -> types.SimpleNamespace:
        cwd = checker.EXECUTION_CWD.get()
        assert cwd is not None
        (cwd / "offset0.json").write_text(
            json.dumps(
                {"pooled_metrics": {"vmaf": {"min": 93.129024, "mean": 94.476188, "max": 100.0}}}
            ),
            encoding="utf-8",
        )
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(checker, "_safe_run", fake_run)
    captured = tmp_path / "workspace"
    captured.mkdir()
    token = checker.EXECUTION_CWD.set(captured)
    try:
        ran, failure = checker._run_block(block, "vmaf")
        assert ran is True
        assert failure is None

        def fake_changed_run(cmd: list[str], allowed: list[str]) -> types.SimpleNamespace:
            cwd = checker.EXECUTION_CWD.get()
            assert cwd is not None
            (cwd / "offset0.json").write_text(
                json.dumps({"pooled_metrics": {"vmaf": {"min": 93.129024, "mean": 95.0}}}),
                encoding="utf-8",
            )
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(checker, "_safe_run", fake_changed_run)
        ran, failure = checker._run_block(block, "vmaf")
        assert ran is True
        assert failure is not None
        assert "does not match" in failure or "is 95.0" in failure
    finally:
        checker.EXECUTION_CWD.reset(token)


def test_invalid_utf8_page_is_reported_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    (tmp_path / "invalid.md").write_bytes(b"# invalid\n\xff\n")
    assert main([]) == EXIT_UNREADABLE


def test_number_scan_boundaries() -> None:
    text = "two decimals 91.74, three 91.742, four 91.74213."
    assert checker.NUMBER_RE.findall(checker._number_scan_text(text)) == [
        "91.742",
        "91.74213",
    ]


def test_no_block_index_still_scans_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checker, "PAGES_DIRS", [tmp_path])
    monkeypatch.setattr(checker, "SNAPSHOTS", [])
    (tmp_path / "index.md").write_text(
        "# Index\n\nNo block here, but the mean is 91.74213.\n", encoding="utf-8"
    )
    assert main([]) == EXIT_FAILURE


def test_block_nonzero_exit_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    block = checker.Block("cli", "cli", "vmaf -r a -d b\n", "fake.md")
    monkeypatch.setattr(
        checker,
        "_safe_run",
        lambda cmd, allowed: types.SimpleNamespace(returncode=3, stdout="", stderr=""),
    )
    ran, failure = checker._run_block(block, "vmaf")
    assert ran is True
    assert failure is not None
    assert "exited 3" in failure


def test_ffmpeg_score_block_needs_a_score_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block = checker.Block(
        "score",
        "ffmpeg",
        "ffmpeg -i a -lavfi vmafx=model=version=vmaf_v0.6.1 -f null -\n",
        "fake.md",
    )
    monkeypatch.setattr(checker, "_ffmpeg_probe", lambda argv: (True, ""))
    monkeypatch.setattr(
        checker,
        "_safe_run",
        lambda cmd, allowed: types.SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    ran, failure = checker._run_block(block, None)
    assert ran is True
    assert failure is not None
    assert "printed no score line" in failure

    monkeypatch.setattr(
        checker,
        "_safe_run",
        lambda cmd, allowed: types.SimpleNamespace(
            returncode=0, stdout="VMAF score: 94.32301\n", stderr=""
        ),
    )
    ran, failure = checker._run_block(block, None)
    assert ran is True
    assert failure is None
