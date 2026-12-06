#!/usr/bin/env python3
# Copyright 2026 luoye-cpu
# SPDX-License-Identifier: EUPL-1.2
"""Hold docs/usage/migration.md to its golden-pair equivalence rows (issue 2331).

Structural mode (default, wired into `make docs-fragments-check`): every
equivalent row must carry a `migration-check` command block and quote the
snapshot's pooled mean; every not-equivalent row must carry a reason with an
ADR link and no command block. A wrong or drifted number fails with no
binary needed.

Execution mode (--execute): runs each row's command where its toolchain
exists. `cli` rows run whenever the binary is found (`--bin` or `$VMAF_BIN`);
`python` rows need the compatibility package importable; `ffmpeg` rows need
an FFmpeg carrying the filter the row names; `wrapper` rows need the tool on
PATH and the wrapped fixture pair under testdata/migration-fixture/. Rows
whose toolchain is absent are skipped with a printed reason; an executed row
whose score misses the snapshot fails, a requested execution that runs no row
at all fails, and every `--require` row that did not execute is reported.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from shutil import which
from typing import Callable, NamedTuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.lib import safe_subprocess  # noqa: E402

run_command = safe_subprocess.run
CommandFailed = safe_subprocess.CommandFailed
CommandOutputLimitExceeded = safe_subprocess.CommandOutputLimitExceeded

REPO_ROOT = ROOT
DEFAULT_PAGE = REPO_ROOT / "docs" / "usage" / "migration.md"
DEFAULT_SNAPSHOT = REPO_ROOT / "testdata" / "scores_cpu_576.json"
FIXTURE_DIR = REPO_ROOT / "testdata" / "migration-fixture"

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_UNREADABLE = 2

# Score agreement: the page quotes the snapshot's six-decimal pooled mean and
# executed rows must land inside the rounding of that quote.
SCORE_TOLERANCE = 1e-6

MARKER_RE = re.compile(
    r"<!--\s*migration-check:([A-Za-z0-9_-]+)\s+exec=(cli|python|ffmpeg|wrapper)\s*-->"
)
FENCE_OPEN_RE = re.compile(r"^```(?:bash|shell|sh)\s*$")
FENCE_CLOSE_RE = re.compile(r"^```\s*$")
ROW_ID_RE = re.compile(r"^`([a-z0-9][a-z0-9-]*)`$")
FLOAT_RE = re.compile(r"^\d+\.\d+$")
ADR_RE = re.compile(r"ADR-\d{4}")
ADR_DIR = REPO_ROOT / "docs" / "adr"
FILTER_RE = re.compile(r"\b(libvmaf|vmafx)=")
MIN_CHECK_ROW_CELLS = 4
MIN_EXPLANATION_WORDS = 8
STATUS_EQUIVALENT = "equivalent"
STATUS_NOT_EQUIVALENT = "not equivalent"


class Row(NamedTuple):
    row_id: str
    expected: float | None
    not_equivalent: bool


class TaggedBlock(NamedTuple):
    block_id: str
    exec_class: str
    command: str


def _read(path: Path) -> str:
    with path.open("rb") as handle:
        return handle.read().decode("utf-8")


def _finite_number(value: object, label: str) -> float:
    """Return a finite float, rejecting booleans and non-numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} is not a number: {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise TypeError(f"{label} is not finite: {value!r}")
    return number


def snapshot_pooled_mean(snapshot_path: Path) -> float:
    """Read the pooled vmaf mean the page must quote."""
    data = json.loads(_read(snapshot_path))
    pooled = data["pooled_metrics"]["vmaf"]["mean"]
    return _finite_number(pooled, "snapshot pooled mean")


def _split_row(line: str) -> list[str]:
    """Split a table row on pipes that sit outside backtick code spans."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    buffer: list[str] = []
    in_code = False
    escaped = False
    for char in stripped:
        if escaped:
            buffer.append(char)
            escaped = False
            continue
        if char == "\\" and not in_code:
            buffer.append(char)
            escaped = True
            continue
        if char == "`":
            in_code = not in_code
        if char == "|" and not in_code:
            cells.append("".join(buffer).strip())
            buffer = []
            continue
        buffer.append(char)
    cells.append("".join(buffer).strip())
    return cells


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(not cell or set(cell) <= {"-", ":"} for cell in cells)


def _iter_check_rows(text: str) -> Iterator[tuple[int, list[str]]]:
    """Yield (line number, cells) for data rows of every `| Check id |` table."""
    in_check_table = False
    for lineno, line in enumerate(text.split("\n"), 1):
        if not line.startswith("|"):
            in_check_table = False
            continue
        cells = _split_row(line)
        if not in_check_table:
            in_check_table = bool(cells) and cells[0] == "Check id"
            continue
        if _is_separator(cells):
            continue
        yield lineno, cells


def parse_rows(text: str) -> dict[str, Row]:
    """Collect (id -> row) from the page's check tables.

    A table counts as a check table only when its header starts with
    ``| Check id |`` — ordinary tables in the same page are skipped. Inside a
    check table every data row must carry one backticked id, an exact status
    and the matching score cell; anything else is reported with its line.
    """
    rows: dict[str, Row] = {}
    for lineno, cells in _iter_check_rows(text):
        if len(cells) != MIN_CHECK_ROW_CELLS:
            raise ValueError(
                f"line {lineno}: check row must have {MIN_CHECK_ROW_CELLS} cells, "
                f"got {len(cells)}"
            )
        id_cell, expected_cell, status_cell = cells[0], cells[1], cells[2]
        match = ROW_ID_RE.match(id_cell)
        if not match:
            raise ValueError(f"line {lineno}: check id must be one backticked id, got {id_cell!r}")
        row_id = match.group(1)
        if row_id in rows:
            raise ValueError(f"line {lineno}: duplicate check id in page tables: {row_id}")
        if status_cell not in {STATUS_EQUIVALENT, STATUS_NOT_EQUIVALENT}:
            raise ValueError(
                f"line {lineno}: status must be {STATUS_EQUIVALENT!r} or "
                f"{STATUS_NOT_EQUIVALENT!r}, got {status_cell!r}"
            )
        score = expected_cell.strip("`").strip()
        if status_cell == STATUS_NOT_EQUIVALENT:
            if score != "n/a":
                raise ValueError(
                    f"line {lineno}: not-equivalent row {row_id} must quote n/a, "
                    f"got {expected_cell!r}"
                )
            rows[row_id] = Row(row_id, None, True)
            continue
        if not FLOAT_RE.match(score):
            raise ValueError(
                f"line {lineno}: equivalent row {row_id} must quote the pooled mean, "
                f"got {expected_cell!r}"
            )
        rows[row_id] = Row(row_id, float(score), False)
    return rows


def _consume_block_line(
    line: str,
    current: TaggedBlock | None,
    in_fence: bool,
    blocks: dict[str, TaggedBlock],
) -> tuple[TaggedBlock | None, bool]:
    """Advance the block parser by one page line."""
    if in_fence:
        if current is None:
            raise ValueError("closing fence without a migration-check marker")
        if FENCE_CLOSE_RE.match(line):
            blocks[current.block_id] = current
            return None, False
        if line.strip():
            current = current._replace(command=current.command + line + "\n")
        return current, True
    if current is None:
        marker = MARKER_RE.search(line)
        if not marker:
            return None, False
        if marker.group(1) in blocks:
            raise ValueError(f"duplicate migration-check marker: {marker.group(1)}")
        return TaggedBlock(marker.group(1), marker.group(2), ""), False
    if FENCE_OPEN_RE.match(line):
        return current, True
    if line.strip():
        raise ValueError(
            f"migration-check marker {current.block_id} must be followed by a "
            f"fenced bash block, got: {line.strip()[:60]}"
        )
    return current, False


def parse_blocks(text: str) -> dict[str, TaggedBlock]:
    """Collect (id -> block) from the page's migration-check markers."""
    blocks: dict[str, TaggedBlock] = {}
    current: TaggedBlock | None = None
    in_fence = False
    for line in text.split("\n"):
        current, in_fence = _consume_block_line(line, current, in_fence, blocks)
    if current is not None:
        raise ValueError(f"unterminated migration-check block: {current.block_id}")
    return blocks


def _row_notes(text: str, row_id: str) -> str:
    for _lineno, cells in _iter_check_rows(text):
        if len(cells) == MIN_CHECK_ROW_CELLS and cells[0] == f"`{row_id}`":
            return cells[3]
    return ""


def _row_failures(
    text: str, row_id: str, row: Row, block: TaggedBlock | None, pooled_mean: float
) -> list[str]:
    """Return the structural failures for one check row."""
    failures: list[str] = []
    if row.not_equivalent:
        if block is not None:
            failures.append(f"not-equivalent row {row_id} must not carry a command block")
        notes = _row_notes(text, row_id)
        adr_numbers = list(
            dict.fromkeys(number.removeprefix("ADR-") for number in ADR_RE.findall(notes))
        )
        if not adr_numbers:
            failures.append(f"not-equivalent row {row_id} must link an ADR in its notes")
        for number in adr_numbers:
            if not any(ADR_DIR.glob(f"{number}-*.md")):
                failures.append(
                    f"not-equivalent row {row_id} cites {number}, but "
                    f"docs/adr/{number}-*.md does not exist"
                )
        explanation = ADR_RE.sub(" ", notes)
        explanation = re.sub(r"\[[^\]]*\]\([^)]*\)", " ", explanation)
        explanation = re.sub(r"`[^`]*`", " ", explanation)
        if len(re.findall(r"[A-Za-z][A-Za-z0-9_-]*", explanation)) < MIN_EXPLANATION_WORDS:
            failures.append(
                f"not-equivalent row {row_id} must explain why it is not equivalent, "
                "not only cite an ADR"
            )
    elif block is None:
        failures.append(f"equivalent row {row_id} has no migration-check block")
    elif row.expected is None or abs(row.expected - pooled_mean) > SCORE_TOLERANCE:
        failures.append(
            f"row {row_id} quotes {row.expected}, snapshot pooled mean is {pooled_mean}"
        )
    return failures


def check_page(text: str, pooled_mean: float) -> list[str]:
    """Structural gate: return the list of failures (empty when the page holds)."""
    rows = parse_rows(text)
    blocks = parse_blocks(text)
    if not rows:
        return ["page carries no check rows"]
    if not blocks:
        return ["page carries no migration-check command blocks"]
    failures: list[str] = []
    for row_id, row in rows.items():
        failures.extend(_row_failures(text, row_id, row, blocks.get(row_id), pooled_mean))
    for block_id in blocks:
        if block_id not in rows:
            failures.append(f"migration-check block {block_id} has no table row")
    return failures


def _resolve_cli_binary(binary: str | None) -> str | None:
    candidate = binary or os.environ.get("VMAF_BIN")
    if not candidate:
        return None
    if re.search(r"[\\/]", candidate):
        path = Path(candidate).expanduser()
        if not path.is_absolute():
            path = REPO_ROOT / path
        resolved = path.resolve()
        if not resolved.is_file():
            raise ValueError(f"vmaf binary not found: {resolved}")
        return str(resolved)
    return which(candidate)


def _safe_run(cmd: list[str], allowed: list[str], *, cwd: Path = REPO_ROOT) -> str:
    """Run a row command from the repository root; return stdout only.

    stderr is diagnostics, not score data: keeping it out of the returned text
    stops an FFmpeg warning or a Python traceback from reaching the JSON
    parsers.
    """
    result = run_command(
        cmd,
        allowed_executables=allowed,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout_seconds=900,
        check=True,
    )
    return result.stdout or ""


def _probe(cmd: list[str], allowed: list[str]) -> tuple[int, str]:
    """Run a toolchain probe and return (exit status, stdout + stderr)."""
    try:
        result = run_command(
            cmd,
            allowed_executables=allowed,
            capture_output=True,
            text=True,
            timeout_seconds=900,
            check=False,
        )
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        CommandOutputLimitExceeded,
    ) as exc:
        return 1, str(exc)
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def _pooled_mean_from_data(data: object) -> float:
    """Read a pooled vmaf mean from the CLI, Python or FFmpeg JSON shape."""
    if not isinstance(data, dict):
        raise TypeError(f"score JSON must be an object, got {type(data).__name__}")
    if "pooled_metrics" in data:
        pooled = data["pooled_metrics"]
        if not isinstance(pooled, dict):
            raise TypeError(f"pooled_metrics must be an object, got {pooled!r}")
        vmaf = pooled.get("vmaf")
        if not isinstance(vmaf, dict):
            raise TypeError(f"pooled_metrics.vmaf must be an object, got {vmaf!r}")
        return _finite_number(vmaf.get("mean"), "pooled vmaf mean")
    if "aggregate" in data:
        aggregate = data["aggregate"]
        if not isinstance(aggregate, dict):
            raise TypeError(f"aggregate must be an object, got {aggregate!r}")
        return _finite_number(aggregate.get("VMAF_score"), "aggregate VMAF_score")
    raise ValueError("unrecognized JSON score schema")


def _json_pooled_mean(output: str) -> float:
    try:
        data = json.loads(output)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    return _pooled_mean_from_data(data)


def _score_parsers() -> dict[str, Callable[[str], float]]:
    def pooled_from_json(output: str) -> float:
        return _json_pooled_mean(output)

    def wrapper_json_or_frames(output: str) -> float:
        try:
            data = json.loads(output)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid wrapper JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise TypeError(f"wrapper JSON must be an object, got {type(data).__name__}")
        vmaf = data.get("vmaf")
        if isinstance(vmaf, dict):
            return _finite_number(vmaf.get("vmaf_hd"), "wrapper vmaf_hd")
        if isinstance(vmaf, list):
            if not vmaf:
                raise ValueError("wrapper JSON carries no frames")
            scores: list[float] = []
            for index, frame in enumerate(vmaf):
                if not isinstance(frame, dict):
                    raise TypeError(
                        f"wrapper frame {index} must be an object, got {type(frame).__name__}"
                    )
                scores.append(_finite_number(frame.get("vmaf"), f"wrapper frame {index} vmaf"))
            return sum(scores) / len(scores)
        raise ValueError("unrecognized wrapper JSON score schema")

    return {
        "cli": pooled_from_json,
        "python": pooled_from_json,
        "ffmpeg": pooled_from_json,
        "wrapper": wrapper_json_or_frames,
    }


def _join_command(block: TaggedBlock) -> list[str]:
    """Split a documented command block into one argv, honouring backslash
    continuations, the shell's quoting and trailing `#` comments.

    The blocks are shell snippets, so shell rules apply: a backslash-newline
    continues the line, quotes group one argument, and an unquoted `#` starts
    a comment. Splitting on whitespace alone would keep the quotes (and any
    explanatory comment) as arguments of the command. An unescaped newline
    would silently join two commands, so it is rejected.
    """
    raw = block.command.rstrip("\n")
    continued = re.sub(r"\\[ \t]*\n", " ", raw)
    if "\n" in continued:
        raise ValueError(f"command block {block.block_id} holds more than one command")
    try:
        return shlex.split(continued, comments=True, posix=True)
    except ValueError as exc:
        raise ValueError(f"cannot parse command block {block.block_id}: {exc}") from exc


def _run_cli_row(argv: list[str], cli_binary: str | None) -> tuple[str | None, str]:
    if cli_binary is None:
        return "no vmaf binary (--bin or $VMAF_BIN)", ""
    argv[0] = cli_binary
    return None, _safe_run(argv, [cli_binary])


def _run_python_row(argv: list[str], cli_binary: str | None) -> tuple[str | None, str]:
    status, output = _probe([sys.executable, "-c", "import vmaf"], [sys.executable])
    if status != 0:
        return f"python package 'vmaf' not importable: {output.strip()}", ""
    argv[0] = sys.executable
    return None, _safe_run(argv, [sys.executable])


def _run_ffmpeg_row(argv: list[str], cli_binary: str | None) -> tuple[str | None, str]:
    filter_match = FILTER_RE.search(" ".join(argv))
    filter_name = filter_match.group(1) if filter_match else "libvmaf"
    status, output = _probe(["ffmpeg", "-h", f"filter={filter_name}"], ["ffmpeg"])
    if status != 0 or "Unknown filter" in output or filter_name not in output:
        return f"no ffmpeg carrying the {filter_name} filter", ""
    return None, _safe_run(argv, ["ffmpeg"])


def _run_wrapper_row(argv: list[str], cli_binary: str | None) -> tuple[str | None, str]:
    tool = argv[0]
    if which(tool) is None:
        return f"tool not on PATH: {tool}", ""
    if not all((FIXTURE_DIR / name).is_file() for name in ("dis.mkv", "ref.mkv")):
        raise ValueError(
            f"tool present but wrapped fixture pair missing under "
            f"{FIXTURE_DIR} — build it with the wrap commands in the migration page"
        )
    return None, _safe_run(argv, [tool])


ROW_RUNNERS = {
    "cli": _run_cli_row,
    "python": _run_python_row,
    "ffmpeg": _run_ffmpeg_row,
    "wrapper": _run_wrapper_row,
}


def _run_row(block: TaggedBlock, cli_binary: str | None) -> tuple[str | None, str]:
    """Run one row's command where its toolchain allows; return (skip reason, output).

    A non-None skip reason means the row did not run; otherwise the output
    string carries the row's score.
    """
    argv = _join_command(block)
    if not argv:
        raise ValueError("empty command")
    return ROW_RUNNERS[block.exec_class](argv, cli_binary)


def _required_row_failures(required: list[str], executed_ids: set[str]) -> list[str]:
    return [
        f"required row {row_id} did not execute"
        for row_id in required
        if row_id not in executed_ids
    ]


def _execute_rows(
    args: argparse.Namespace, blocks: dict[str, TaggedBlock], pooled_mean: float
) -> list[str]:
    failures: list[str] = []
    parsers = _score_parsers()
    executed = 0
    executed_ids: set[str] = set()
    try:
        cli_binary = _resolve_cli_binary(args.bin)
    except ValueError as exc:
        return [str(exc)]

    for block_id, block in blocks.items():
        try:
            skip, output = _run_row(block, cli_binary)
        except ValueError as exc:
            failures.append(f"row {block_id}: {exc}")
            continue
        except (
            OSError,
            subprocess.SubprocessError,
            CommandFailed,
            CommandOutputLimitExceeded,
        ) as exc:
            failures.append(f"row {block_id} failed to run: {exc}")
            continue
        if skip is not None:
            print(f"SKIP {block_id} ({skip})")
            continue
        executed += 1
        executed_ids.add(block_id)
        try:
            score = parsers[block.exec_class](output)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            failures.append(f"row {block_id} output unparseable: {exc}")
            continue
        if abs(score - pooled_mean) > SCORE_TOLERANCE:
            failures.append(f"row {block_id} scored {score}, snapshot pooled mean is {pooled_mean}")
        else:
            print(f"OK {block_id}: {score}")
    failures.extend(_required_row_failures(args.require, executed_ids))
    if executed == 0:
        failures.append(
            "--execute ran no rows (no toolchain present); a requested execution "
            "must execute at least the cli rows"
        )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--page", type=Path, default=DEFAULT_PAGE)
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--bin", default=None, help="binary overriding $VMAF_BIN")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="run the rows where their toolchain exists (default: structural only)",
    )
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="ROW_ID",
        help="fail when this row did not execute; repeat for each row a job needs",
    )
    args = parser.parse_args(argv)
    if args.require and not args.execute:
        parser.error("--require needs --execute")

    try:
        text = _read(args.page)
        pooled_mean = snapshot_pooled_mean(args.snapshot)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"UNREADABLE: {exc}")
        return EXIT_UNREADABLE

    try:
        failures = check_page(text, pooled_mean)
    except ValueError as exc:
        print(f"UNREADABLE: {exc}")
        return EXIT_UNREADABLE
    if args.execute:
        try:
            blocks = parse_blocks(text)
        except ValueError as exc:
            failures.append(str(exc))
        else:
            failures.extend(_execute_rows(args, blocks, pooled_mean))
    if failures:
        for failure in failures:
            print(f"FAIL {failure}")
        return EXIT_FAILURE
    print("OK — migration equivalence rows match the snapshot")
    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
