#!/usr/bin/env python3
# Copyright 2026 luoye-cpu
# SPDX-License-Identifier: EUPL-1.2
"""Hold docs/tutorials/ and docs/cookbook/ to their run-check commands (issue 2330).

Structural mode (default, wired into `make docs-fragments-check`):

- every `run-check` marker carries a unique id and a non-empty command;
- every marker uses a supported execution class and is followed immediately by
  a bash/shell/sh fence; each block contains exactly one logical command whose
  documented executable matches its execution class;
- every tutorial page and every cookbook page except the exemptions below
  carries at least one run-check block, so a page cannot drift from the
  check while its commands drift from reality;
- every score-like number (three or more decimals) quoted on those pages is
  a recorded value — one of the pooled aggregates of the CPU golden
  snapshots or one of the RECORDED numbers with their sources. A freshly
  invented number fails, the same way a drifted flag name fails.

Execution mode (--execute): runs each block where its toolchain exists —
`cli` blocks need the binary (`--bin` or `$VMAF_BIN`), `ffmpeg` blocks need
FFmpeg with the encoder or filter the block names — and requires exit 0.
Rows whose toolchain is absent are skipped with a printed reason. Stock FFmpeg
covers conversion and encoder rows; the vmafx/libvmaf filter rows require a
patched FFmpeg and are skipped otherwise. A requested execution with CLI
blocks must resolve and run that CLI, even when FFmpeg is available.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from contextvars import ContextVar
from pathlib import Path
from shutil import which
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import TextCommandResult  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

PAGES_DIRS = [ROOT / "docs" / "tutorials", ROOT / "docs" / "cookbook"]
SNAPSHOTS = sorted((ROOT / "testdata").glob("scores_cpu_*.json"))

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_UNREADABLE = 2

MARKER_RE = re.compile(r"^\s*<!--\s*run-check:([A-Za-z0-9_-]+)\s+exec=(cli|ffmpeg)\s*-->\s*$")
FENCE_OPEN_RE = re.compile(r"^```(?:bash|shell|sh)\s*$")
FENCE_CLOSE_RE = re.compile(r"^```\s*$")
NUMBER_RE = re.compile(r"\b\d+\.\d{3,}\b")
FILTER_FLAGS = ("-lavfi", "-filter_complex", "-vf")
EXECUTION_CWD: ContextVar[Path | None] = ContextVar("execution_cwd", default=None)

# Pages that deliberately carry no executable block (index pages, and
# hardware-gated recipes).
NO_BLOCK_PAGES = {"index.md", "two-gpus.md"}

# Numbers quoted from recorded sources (path -> what it is).
RECORDED = {
    "76.667830": "Research-0730 golden assertion (Netflix pair, v0.6.1)",
    "76.667831": "docs/models/overview.md v0.6.1 pooled mean (Netflix pair)",
    "83.782079": "Research-0730 reversed-pads wrong-direction score",
    "82.816060": "docs/models/overview.md default-model pooled mean",
    "82.816062": "docs/benchmarks.md 2026-09-06 default-model session value",
    "94.284562": "testdata/scores_cpu_576.json pooled harmonic mean",
    "94.32301": "testdata/scores_cpu_576.json pooled mean (the fixture-pair number)",
    "93.129024": "testdata/scores_cpu_576.json pooled min",
    "94.476188": "docs/cookbook/frame-offset.md offset-zero mean",
    "89.597908": "docs/cookbook/frame-offset.md offset-four mean",
    "84.807469": "docs/cookbook/frame-offset.md offset-four min",
}


class Block(NamedTuple):
    block_id: str
    exec_class: str
    command: str
    page: str


def _read(path: Path) -> str:
    with path.open("rb") as handle:
        return handle.read().decode("utf-8")


def _page_rel(path: Path) -> str:
    """Repository-relative page name, or the bare name for test fixtures."""
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.name


def snapshot_numbers() -> set[str]:
    """Pooled aggregates of every CPU golden snapshot, as they are printed."""
    numbers: set[str] = set(RECORDED)
    for path in SNAPSHOTS:
        try:
            data = json.loads(_read(path))
        except (OSError, ValueError, KeyError):
            continue
        pooled = data.get("pooled_metrics", {}).get("vmaf", {})
        for value in pooled.values():
            numbers.add(f"{float(value):.6f}")
            numbers.add(f"{float(value):g}")
    return numbers


def parse_blocks(pages: list[tuple[str, str]]) -> list[Block]:
    """Collect run-check blocks across the tutorial and cookbook pages."""
    blocks: list[Block] = []
    for page_rel, text in pages:
        current: Block | None = None
        in_fence = False
        opening_line = -1
        lines = text.splitlines()
        for line_number, line in enumerate(lines):
            if not in_fence:
                marker = MARKER_RE.fullmatch(line)
                if marker:
                    current = None
                    if line_number + 1 < len(lines) and FENCE_OPEN_RE.fullmatch(
                        lines[line_number + 1]
                    ):
                        current = Block(marker.group(1), marker.group(2), "", page_rel)
                        opening_line = line_number + 1
                        in_fence = True
                    continue
            if current is None:
                continue
            if line_number == opening_line:
                continue
            if FENCE_OPEN_RE.match(line):
                in_fence = True
                continue
            if in_fence:
                if FENCE_CLOSE_RE.match(line):
                    blocks.append(current)
                    current = None
                    in_fence = False
                elif line.strip():
                    current = current._replace(command=current.command + line + "\n")
    return blocks


def _join_command(block: Block) -> list[str]:
    """Split a documented block as a shell would: quotes group one argument,
    backslash-newline continues the line, and an unquoted `#` starts a comment."""
    logical_lines: list[str] = []
    current = ""
    for line in block.command.splitlines():
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
        else:
            logical_lines.append(current + line)
            current = ""
    if current:
        logical_lines.append(current)
    if len(logical_lines) > 1:
        raise ValueError(
            f"run-check block {block.block_id} contains more than one logical line; "
            "put each command in its own block"
        )
    try:
        return shlex.split(" ".join(logical_lines), comments=True, posix=True)
    except ValueError as exc:
        raise ValueError(f"cannot parse run-check block {block.block_id}: {exc}") from exc


def _number_scan_text(text: str) -> str:
    """Remove comments and shell command fences, retaining recorded output."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return re.sub(r"(?ms)^```(?:bash|shell|sh)\s*$.*?^```\s*$", "", text)


def _marker_failures(page_rel: str, text: str) -> list[str]:
    failures: list[str] = []
    lines = text.splitlines()
    for line_number, line in enumerate(lines, start=1):
        if "run-check:" not in line:
            continue
        marker = MARKER_RE.fullmatch(line)
        if marker is None:
            failures.append(f"{page_rel}:{line_number}: malformed run-check marker")
        elif line_number == len(lines) or not FENCE_OPEN_RE.fullmatch(lines[line_number]):
            failures.append(
                f"{page_rel}:{line_number}: run-check marker must be followed by a bash, shell, or sh fence"
            )
    return failures


def structural_failures(pages: list[tuple[str, str]], allowed_numbers: set[str]) -> list[str]:
    failures: list[str] = []
    blocks = parse_blocks(pages)
    seen: dict[str, str] = {}
    page_block_counts: dict[str, int] = {}
    for block in blocks:
        page_block_counts[block.page] = page_block_counts.get(block.page, 0) + 1
        if block.block_id in seen:
            failures.append(
                f"duplicate run-check id '{block.block_id}' on {block.page} and {seen[block.block_id]}"
            )
        seen[block.block_id] = block.page
        try:
            argv = _join_command(block)
        except ValueError as exc:
            failures.append(str(exc))
            continue
        if not argv:
            failures.append(
                f"run-check block '{block.block_id}' on {block.page} has an empty command"
            )
        elif argv[0] != ("vmaf" if block.exec_class == "cli" else "ffmpeg"):
            failures.append(
                f"run-check block '{block.block_id}' on {block.page} must start with "
                f"{('vmaf' if block.exec_class == 'cli' else 'ffmpeg')}"
            )
    for page_rel, text in pages:
        failures.extend(_marker_failures(page_rel, text))
        if Path(page_rel).name not in NO_BLOCK_PAGES and page_block_counts.get(page_rel, 0) == 0:
            failures.append(
                f"{page_rel}: no run-check block — every tutorial and cookbook page carries one"
            )
        for match in NUMBER_RE.finditer(_number_scan_text(text)):
            if match.group(0) not in allowed_numbers:
                failures.append(
                    f"{page_rel}: quotes {match.group(0)}, which no recorded source pins — "
                    "cite a snapshot aggregate or add the source to RECORDED"
                )
    return failures


def _resolve_cli_binary(args: argparse.Namespace) -> str | None:
    candidates: list[str] = []
    if args.bin:
        candidates.append(args.bin)
    if os.environ.get("VMAF_BIN"):
        candidates.append(os.environ["VMAF_BIN"])
    for candidate in candidates:
        if re.search(r"[\\/]", candidate):
            # safe_subprocess accepts a bare name or an absolute path, and CI
            # passes a workspace-relative build-docs-cli/tools/vmaf.
            path = Path(candidate).resolve()
            if path.is_file():
                return str(path)
            continue
        found = which(candidate)
        if found:
            return str(Path(found).resolve())
    return None


def _safe_run(cmd: list[str], allowed: list[str]) -> TextCommandResult:
    """Run one argv and return the completed process (stdout/stderr intact)."""
    return run_command(
        cmd,
        allowed_executables=allowed,
        cwd=str(EXECUTION_CWD.get() or ROOT),
        capture_output=True,
        text=True,
        timeout_seconds=900,
    )


def _option_value(argv: list[str], options: tuple[str, ...]) -> str | None:
    for index, argument in enumerate(argv):
        for option in options:
            if argument == option and index + 1 < len(argv):
                return argv[index + 1]
            if argument.startswith(option + "="):
                return argument.split("=", 1)[1]
    return None


def _filter_name(filter_spec: str) -> str:
    match = re.search(r"(?<![A-Za-z0-9_])(libvmaf|vmafx)(?=\s*=|[,;\s]|$)", filter_spec)
    if match:
        return match.group(1)
    fallback = re.search(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]*)\s*=", filter_spec)
    return fallback.group(1) if fallback else "unknown"


def _ffmpeg_probe(argv: list[str]) -> tuple[bool, str]:
    """Return (toolchain_available, probe_output)."""
    encoder_name = _option_value(argv, ("-c:v",))
    filter_spec = _option_value(argv, FILTER_FLAGS)
    filter_name = _filter_name(filter_spec) if filter_spec else ""
    if encoder_name:
        probe = ["ffmpeg", "-hide_banner", "-h", "encoder=" + encoder_name]
    elif filter_spec:
        probe = ["ffmpeg", "-hide_banner", "-h", "filter=" + filter_name]
    else:
        # A pure conversion block (no vmafx filter and no libx264) only needs
        # any ffmpeg, not the patched filter build.
        probe = ["ffmpeg", "-version"]
    try:
        result = _safe_run(probe, ["ffmpeg"])
    except Exception as exc:
        return False, str(exc)
    text = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        return False, text
    if filter_spec and "Unknown filter" in text:
        return False, text
    return True, text


def _prepare_block(
    block: Block, cli_binary: str | None
) -> tuple[list[str] | None, list[str], bool, str | None]:
    """Resolve the argv, allowed executables, score expectation and early failure."""
    try:
        argv = _join_command(block)
    except ValueError as exc:
        parse_failure = str(exc)
        argv = []
    else:
        parse_failure = None
    if parse_failure or not argv:
        failure = parse_failure or f"run-check block '{block.block_id}' has an empty command"
        return None, [], False, failure
    if block.exec_class == "cli":
        if argv[0] != "vmaf":
            return None, [], False, f"run-check block '{block.block_id}' must start with vmaf"
        if cli_binary is None:
            print(f"SKIP {block.block_id} (no vmaf binary (--bin or $VMAF_BIN))")
        else:
            argv[0] = cli_binary
        return (None, [], False, None) if cli_binary is None else (argv, [cli_binary], False, None)
    if argv[0] != "ffmpeg":
        return None, [], False, f"run-check block '{block.block_id}' must start with ffmpeg"
    available, probe_text = _ffmpeg_probe(argv)
    if not available:
        encoder_name = _option_value(argv, ("-c:v",))
        filter_spec = _option_value(argv, FILTER_FLAGS)
        what = (
            f"encoder {encoder_name}"
            if encoder_name
            else f"filter {_filter_name(filter_spec)}" if filter_spec else "ffmpeg"
        )
        print(f"SKIP {block.block_id} (no ffmpeg carrying the {what})")
        if probe_text:
            print(f"  probe: {probe_text}")
        return None, [], False, None
    filter_spec = _option_value(argv, FILTER_FLAGS)
    expect_score = (
        filter_spec is not None
        and _filter_name(filter_spec) in {"vmafx", "libvmaf"}
        and not _option_value(argv, ("-c:v",))
    )
    return argv, ["ffmpeg"], expect_score, None


def _run_block(block: Block, cli_binary: str | None) -> tuple[bool, str | None]:
    """Run one block. Returns (executed, failure). Skipped blocks are not executed."""
    argv, allowed, expect_score, failure = _prepare_block(block, cli_binary)
    if failure:
        return False, failure
    if argv is None:
        return False, None
    try:
        result = _safe_run(argv, allowed)
    except Exception as exc:
        return True, f"block {block.block_id} failed to run: {exc}"
    if result.returncode != 0:
        return True, f"block {block.block_id} exited {result.returncode}"
    if expect_score:
        output = (result.stdout or "") + (result.stderr or "")
        if not re.search(r"VMAF score: |vmafx \S+ mean: ", output):
            return True, f"block {block.block_id} printed no score line"
    print(f"OK {block.block_id}")
    return True, None


def _execute_blocks(
    args: argparse.Namespace, blocks: list[Block], cli_binary: str | None
) -> list[str]:
    failures: list[str] = []
    executed = 0
    cli_blocks = [block for block in blocks if block.exec_class == "cli"]
    if cli_blocks and cli_binary is None:
        failures.append(
            "--execute found cli blocks but no vmaf binary resolved; a requested "
            "execution must execute at least the cli blocks"
        )
    execution_token = None
    try:
        with tempfile.TemporaryDirectory(prefix="check-docs-commands-") as directory:
            workspace = Path(directory)
            try:
                (workspace / "testdata").symlink_to(ROOT / "testdata", target_is_directory=True)
            except OSError:
                shutil.copytree(ROOT / "testdata", workspace / "testdata")
            execution_token = EXECUTION_CWD.set(workspace)
            for block in blocks:
                ran, failure = _run_block(block, cli_binary)
                executed += int(ran)
                if failure:
                    failures.append(failure)
    except OSError as exc:
        failures.append(f"--execute could not create an isolated workspace: {exc}")
    finally:
        if execution_token is not None:
            EXECUTION_CWD.reset(execution_token)
    if executed == 0:
        failures.append(
            "--execute ran no blocks (no toolchain present); a requested "
            "execution must execute at least the cli blocks"
        )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bin", default=None, help="binary overriding $VMAF_BIN")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="run the blocks where their toolchain exists (default: structural only)",
    )
    args = parser.parse_args(argv)

    pages: list[tuple[str, str]] = []
    try:
        for directory in PAGES_DIRS:
            for page in sorted(directory.glob("*.md")):
                pages.append((_page_rel(page), _read(page)))
        allowed_numbers = snapshot_numbers()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"UNREADABLE: {exc}")
        return EXIT_UNREADABLE

    failures = structural_failures(pages, allowed_numbers)
    if args.execute:
        blocks = parse_blocks(pages)
        failures.extend(_execute_blocks(args, blocks, _resolve_cli_binary(args)))
    if failures:
        for failure in failures:
            print(f"FAIL {failure}")
        return EXIT_FAILURE
    print(
        f"OK — {len(parse_blocks(pages))} run-check blocks across "
        f"{len(pages)} pages, every quoted number recorded"
    )
    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
