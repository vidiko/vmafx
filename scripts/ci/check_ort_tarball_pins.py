#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Guard ONNX Runtime workflow sources and ClangBuildAnalyzer tarball pins.

The ONNX Runtime NuGet pin table is the single source for CPU and GPU installs.
ClangBuildAnalyzer downloads retain their existing digest and order checks.
Exit codes: 0 success, 1 findings, 2 I/O or configuration error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

EXIT_SUCCESS = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
HEX_RE = re.compile(r"^[a-f0-9]{64}$")
STEP_START_RE = re.compile(r"^(\s*)-\s+(?:name|uses|run):")
GENERIC_STEP_RE = re.compile(r"^(\s*)-\s+")
TAR_EXTRACT_RE = re.compile(r"\btar\b.*?(?:-[a-zA-Z0-9]*x|--extract)")
SHA_CHECK_RE = re.compile(r"\bsha256sum\b.*?(?:--check|-c\b)")
GPU_MARKER_RE = re.compile(r"onnxruntime-[^\s\"'/]*-gpu")
MAX_COMMAND_LINES = 256
MAX_STEP_LINES = 10000
# Skip quoted strings and expansions when finding shell command boundaries or comments.
WORKFLOW_BOUNDARY_RE = re.compile(
    r"""\\.\#?|'[^']*'|"(?:\\.|`(?:\\.|[^`\\]++)*`|\$\([^()]*\)|\$\{[^}]*\}|\$|[^"\\$`]++)*"|"""
    r"""`(?:\\.|[^`\\]++)*`|\$\([^()]*\)|\$\{[^}]*\}|"""
    r"""(?P<stop>\|\||[;|]|&&|(?<![<>])&(?!>)|(?<!\S)\#.*|\Z)"""
)
STEP_ITEM_PREFIX_RE = re.compile(r"^(\s*)-(?=\s|$)")
RUN_BLOCK_SCALAR_RE = re.compile(r"^run:\s*[|>](?:[+-]?[1-9]?|[1-9]?[+-]?)\s*$")
YAML_BINDING_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*):\s+(.+?)\s*$")
CONTAINER_BINDING_RE = re.compile(r"^\s*(?:ARG|ENV)\s+([A-Za-z_][A-Za-z0-9_]*)=(.+?)\s*$")
LITERAL_BINDING_RE = re.compile(r"""(["']?)([A-Za-z0-9_.+-]+)\1(?:\s+#.*)?""")
GUARDED_COMMENT_MARKERS: tuple[str, ...] = (
    "ort_nuget_install.py",
    "api.nuget.org",
    "nuget.org/api/v2/package",
    "onnxruntime/releases/download",
    "microsoft.ml.onnxruntime",
)
UNPROVABLE_COMMENT_PREFIX_CHARS: frozenset[str] = frozenset({"'", '"', "`", "$", "\\"})
COMMENT_BOUNDARY_FINDING = "comment boundary before ONNX Runtime marker not provable"
HELPER_FLAGS: frozenset[str] = frozenset(
    {
        "--package",
        "--version",
        "--prefix",
        "--pkgconfig-dir",
        "--cache-dir",
        "--print-pin",
    }
)
MAX_HELPER_FLAGS = len(HELPER_FLAGS)
CONTAINER_SHAPE_FINDING = "container ort_nuget_install.py instruction violates canonical RUN shape"
CONTAINER_RUN_RE = re.compile(r"^RUN\s+(?!-|\s*\[)(.+)$", re.I)
CONTAINER_FORBIDDEN_RE = re.compile(
    r"[\"'`;|(){}]|<<|\$\(|(?<!&)&(?!&)|\beval\b|\b(?:sh|bash)\s+-[A-Za-z]*c\b|\benv\s"
)
CONTAINER_ORT_ASSIGN_RE = re.compile(r"^(?:export\s+)?ORT_VERSION=([0-9]+(?:\.[0-9]+)+)$")
CONTAINER_HELPER_CMD_RE = re.compile(
    r"^python3\s+(?:/build/vmaf/)?scripts/ci/ort_nuget_install\.py"
    r"((?:\s+--[a-z-]+(?:=|\s+)(?!-)\S+)+)$"
)
CONTAINER_HELPER_VERSION_REF_RE = re.compile(
    r'(--version(?:=|\s+))(?:\$ORT_VERSION|\$\{ORT_VERSION\}|"\$ORT_VERSION"|"\$\{ORT_VERSION\}")'
)
CONTAINER_FLAG_PAIR_RE = re.compile(
    r"""(?:\s+|^)(--[a-z-]+)(?:=|\s+)(?!-)((?:'[^']*'|"(?:\\.|[^"\\])*"|[^\s"'])+)"""
)
CONTAINER_VERSION_ARG_RE = re.compile(
    r'^(?:[0-9]+(?:\.[0-9]+)+|\$ORT_VERSION|\$\{ORT_VERSION\}|"\$ORT_VERSION"|"\$\{ORT_VERSION\}")$'
)
PACKAGE_VALUE_RE = re.compile(r"""^(["']?)([A-Za-z0-9_-]+)\1$""")
CONTAINER_FLAG_VALUE_RE = re.compile(
    r"""^(?:[A-Za-z0-9_./][A-Za-z0-9_./-]*"""
    r"""|'(?![-\s])[A-Za-z0-9_./:;-]+'"""
    r"""|"(?![-\s])(?:[A-Za-z0-9_./:;-]|\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)+")$"""
)
NUGET_ADDRESS_RE = re.compile(
    r"(?:api\.nuget\.org/v3-flatcontainer/|nuget\.org/api/v2/package/)([^/\s]+)",
    re.I,
)
ORT_PACKAGE_RE = re.compile(r"microsoft\.ml\.onnxruntime(?:[.a-z0-9_-]*)", re.I)


class TrackedDownload:
    """Specification of a tracked release tarball download."""

    def __init__(
        self,
        name: str,
        marker: str,
        sha_var: str,
        version_var: str,
        has_gpu_flavour: bool = False,
    ) -> None:
        self.name = name
        self.marker = marker
        self.sha_var = sha_var
        self.version_var = version_var
        self.has_gpu_flavour = has_gpu_flavour
        self.sha_re = re.compile(rf"\b{re.escape(sha_var)}\b\s*[:=]\s*[\"']?([^\"'\s#\\]+)[\"']?")
        self.version_re = re.compile(
            rf"\b{re.escape(version_var)}\b\s*[:=]\s*[\"']?([0-9.]+)[\"']?"
        )


TRACKED_DOWNLOADS: tuple[TrackedDownload, ...] = (
    TrackedDownload(
        name="ONNX Runtime",
        marker="onnxruntime/releases/download",
        sha_var="ORT_SHA256",
        version_var="ORT_VERSION",
        has_gpu_flavour=True,
    ),
    TrackedDownload(
        name="ClangBuildAnalyzer",
        marker="aras-p/ClangBuildAnalyzer/archive",
        sha_var="CLANGBUILDANALYZER_SHA256",
        version_var="CLANGBUILDANALYZER_VERSION",
        has_gpu_flavour=False,
    ),
)


def _find_workflow_block(lines: list[str], site_idx: int) -> tuple[int, int]:
    """Find start and end line indices of the workflow step enclosing site_idx."""
    n = len(lines)
    start_idx = site_idx
    indent = 6
    for j in range(site_idx, -1, -1):
        m = STEP_START_RE.match(lines[j]) or GENERIC_STEP_RE.match(lines[j])
        if m:
            start_idx = j
            indent = len(m.group(1))
            break

    end_idx = n - 1
    for j in range(site_idx + 1, n):
        line = lines[j]
        m = GENERIC_STEP_RE.match(line)
        if m and len(m.group(1)) <= indent:
            end_idx = j - 1
            break
        m_key = re.match(r"^(\s*)([a-zA-Z0-9_-]+):\s*$", line)
        if m_key and len(m_key.group(1)) <= indent:
            end_idx = j - 1
            break
    return start_idx, end_idx


def _continues_line(text: str) -> bool:
    """Return True when text ends with an odd number of backslashes."""
    return (len(text) - len(text.rstrip("\\"))) % 2 == 1


def _append_continued_part(parts: list[str], text: str, allow_more: bool) -> bool:
    """Append text without its continuation backslash and return whether it continues."""
    continues = _continues_line(text)
    parts.append(text[:-1] if continues else text)
    return continues and allow_more


def _container_instruction(
    lines: list[str], site_idx: int
) -> tuple[int, int, str | None, str | None]:
    """Return start index, end index, spaced text and fused text for an instruction."""
    start_idx = site_idx
    for j in range(site_idx - 1, max(-1, site_idx - 2 - MAX_COMMAND_LINES), -1):
        stripped = lines[j].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not _continues_line(stripped):
            break
        start_idx = j

    parts: list[str] = []
    end_idx = start_idx
    for idx in range(start_idx, min(len(lines), start_idx + MAX_COMMAND_LINES)):
        end_idx = idx
        stripped = lines[idx].strip()
        if idx > start_idx and (not stripped or stripped.startswith("#")):
            continue
        if not _append_continued_part(parts, stripped, True):
            return start_idx, end_idx, " ".join(parts), "".join(parts)
    return start_idx, end_idx, None, None


def _find_docker_block(lines: list[str], site_idx: int) -> tuple[int, int]:
    """Find start and end line indices of container instruction and preceding ARGs/ENVs."""
    run_idx, end_idx, _, _ = _container_instruction(lines, site_idx)
    start_idx = run_idx
    for j in range(run_idx - 1, max(-1, run_idx - 1 - MAX_STEP_LINES), -1):
        line = lines[j]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or re.match(r"^\s*(?:ARG|ENV)\b", line):
            start_idx = j
            continue
        break
    return start_idx, max(site_idx, end_idx)


def find_block_for_site(lines: list[str], site_idx: int, is_workflow: bool) -> tuple[int, int]:
    """Find the (start_idx, end_idx) 0-indexed bounds of the block enclosing site_idx."""
    if is_workflow:
        return _find_workflow_block(lines, site_idx)
    return _find_docker_block(lines, site_idx)


def _check_sha_pin(
    entry: TrackedDownload,
    block_lines: list[str],
    start_idx: int,
    site_line_num: int,
    path: Path,
) -> tuple[str | None, int, list[str]]:
    """Verify sha pin presence and validity in block."""
    sha_val: str | None = None
    sha_line_num: int = site_line_num
    findings: list[str] = []

    for offset, b_line in enumerate(block_lines):
        m = entry.sha_re.search(b_line)
        if m:
            sha_val = m.group(1).strip()
            sha_line_num = start_idx + offset + 1
            break

    if sha_val is None:
        findings.append(
            f"{path}:{site_line_num}: {entry.name}: missing {entry.sha_var} pin in block"
        )
    elif not HEX_RE.match(sha_val):
        findings.append(
            f"{path}:{sha_line_num}: {entry.name}: malformed {entry.sha_var} hex digest: '{sha_val}'"
        )

    return sha_val, sha_line_num, findings


def _check_verification_order(
    entry: TrackedDownload,
    block_lines: list[str],
    start_idx: int,
    site_line_num: int,
    path: Path,
) -> list[str]:
    """Verify sha256sum --check occurs after download and before tar -x."""
    findings: list[str] = []
    check_line_num: int | None = None
    tar_line_num: int | None = None

    for offset, b_line in enumerate(block_lines):
        line_no = start_idx + offset + 1
        if check_line_num is None and SHA_CHECK_RE.search(b_line):
            check_line_num = line_no
        if tar_line_num is None and TAR_EXTRACT_RE.search(b_line):
            tar_line_num = line_no

    if check_line_num is None:
        findings.append(f"{path}:{site_line_num}: {entry.name}: missing sha256sum --check in block")
    elif check_line_num <= site_line_num:
        findings.append(
            f"{path}:{check_line_num}: {entry.name}: sha256sum --check occurs before or at download line {site_line_num}"
        )

    if tar_line_num is not None and check_line_num is not None and tar_line_num <= check_line_num:
        findings.append(
            f"{path}:{tar_line_num}: {entry.name}: tar extraction occurs before sha256sum --check on line {check_line_num}"
        )

    return findings


def _extract_site_metadata(entry: TrackedDownload, block_text: str) -> tuple[str, str]:
    """Extract flavour (cpu/gpu/default) and version from block text."""
    flavour = "default"
    if entry.has_gpu_flavour:
        flavour = "gpu" if GPU_MARKER_RE.search(block_text) else "cpu"

    version_match = entry.version_re.search(block_text)
    if version_match:
        version = version_match.group(1)
    else:
        url_match = re.search(r"/v([0-9.]+)[/.]", block_text)
        version = url_match.group(1) if url_match else "unknown"
    return flavour, version


def _match_tracked_entry(line: str) -> TrackedDownload | None:
    """Return matching TrackedDownload for a line if present."""
    for entry in TRACKED_DOWNLOADS:
        if entry.marker in line:
            return entry
    return None


def _check_pin_entry(pin_file: Path, pkg_name: str, version: str, pin: Any) -> list[str]:
    """Validate a single version entry's sha256 and size."""
    if not isinstance(pin, dict):
        return [f"{pin_file}: malformed pin entry for {pkg_name} {version}"]
    findings: list[str] = []
    sha = pin.get("sha256")
    if not isinstance(sha, str) or not HEX_RE.fullmatch(sha):
        findings.append(f"{pin_file}: malformed sha256 pin for {pkg_name} {version}")
    size = pin.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        findings.append(f"{pin_file}: invalid size pin for {pkg_name} {version}")
    return findings


def _check_package_fields(pin_file: Path, name: str, data: dict[str, Any]) -> list[str]:
    """Check installer metadata for a package."""
    findings = []
    for field in ("source", "header_dir"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            findings.append(f"{pin_file}: invalid {field} for package {name}")
    libraries = data.get("libraries")
    if (
        not isinstance(libraries, list)
        or not libraries
        or any(not isinstance(item, str) or not item.strip() for item in libraries)
    ):
        findings.append(f"{pin_file}: invalid libraries for package {name}")
    return findings


def _validate_pin_table(pin_file: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Parse and validate ort-nuget-pins.json."""
    raw = json.loads(pin_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}, [f"{pin_file}: root must be an object"]
    packages = raw.get("packages")
    if "packages" not in raw and "versions" in raw:
        packages = {"cpu": raw}
    if not isinstance(packages, dict) or not packages:
        return {}, [f"{pin_file}: missing packages table"]
    findings: list[str] = []
    legacy = "packages" not in raw
    valid = {}
    for pkg_name, pkg_data in packages.items():
        if not isinstance(pkg_data, dict):
            findings.append(f"{pin_file}: malformed package {pkg_name}")
            continue
        if not legacy:
            findings.extend(_check_package_fields(pin_file, pkg_name, pkg_data))
        versions = pkg_data.get("versions") if isinstance(pkg_data, dict) else None
        if not isinstance(versions, dict) or not versions:
            findings.append(f"{pin_file}: missing versions for package {pkg_name}")
            continue
        valid[pkg_name] = pkg_data
        for version, pin in versions.items():
            findings.extend(_check_pin_entry(pin_file, pkg_name, str(version), pin))
    return valid, findings


def _strip_workflow_comment(line: str) -> str:
    """Return line up to the first unquoted shell or YAML comment."""
    for index, match in enumerate(WORKFLOW_BOUNDARY_RE.finditer(line)):
        if index > MAX_STEP_LINES:
            break
        stop = match["stop"]
        if stop and stop.startswith("#"):
            return line[: match.start()]
    return line


def _provable_comment_head(text: str, joined: bool = False) -> str | None:
    """Return comment-stripped head if provable, whole text if no `#`, else None."""
    head = _strip_workflow_comment(text)
    if len(head) == len(text):
        return text
    if joined or any(ch in head for ch in UNPROVABLE_COMMENT_PREFIX_CHARS):
        return None
    return head


def _check_workflow_comment_boundary(line: str, joined: bool = False) -> tuple[str, bool]:
    """Strip a workflow comment and report whether the `#` boundary is provable."""
    provable_head = _provable_comment_head(line, joined=joined)
    if provable_head is not None:
        return provable_head, True
    head = _strip_workflow_comment(line)
    tail = line[len(head) :].lower()
    if not any(marker in tail for marker in GUARDED_COMMENT_MARKERS):
        return head, True
    return head, False


def _advance_past_continuations(lines: list[str], idx: int, step_end_idx: int) -> int:
    """Return the final physical line index of an over-limit continuation."""
    end_idx = idx
    for pos in range(idx, min(step_end_idx + 1, idx + MAX_STEP_LINES)):
        end_idx = pos
        if not _continues_line(lines[pos]) or pos == step_end_idx:
            break
    return end_idx


def _workflow_logical_line(
    lines: list[str], start_idx: int, step_end_idx: int
) -> tuple[int, str | None, str | None]:
    """Join backslash-continued workflow lines starting at start_idx."""
    first = lines[start_idx].lstrip()
    if first.startswith("#"):
        return start_idx, first, first
    parts: list[str] = []
    simple_prefix = True
    limit = min(step_end_idx + 1, start_idx + MAX_COMMAND_LINES)
    for idx in range(start_idx, limit):
        raw = lines[idx].lstrip()
        head = _strip_workflow_comment(raw) if simple_prefix else raw
        if len(head) < len(raw) and not any(ch in head for ch in UNPROVABLE_COMMENT_PREFIX_CHARS):
            parts.append(head)
            return idx, " ".join(parts), "".join(parts)
        simple_prefix = simple_prefix and not any(
            ch in raw for ch in UNPROVABLE_COMMENT_PREFIX_CHARS
        )
        if not _append_continued_part(parts, raw, idx < step_end_idx):
            return idx, " ".join(parts), "".join(parts)
    return _advance_past_continuations(lines, limit, step_end_idx), None, None


def _extract_literal_binding(match: re.Match[str] | None, name: str) -> str | None:
    """Return literal binding value when match binds name to an allow-listed literal."""
    if match is None or match.group(1) != name:
        return None
    literal = LITERAL_BINDING_RE.fullmatch(match.group(2))
    return literal.group(2) if literal else None


def _normalize_step_first_line(line: str) -> str:
    """Replace a leading YAML sequence `-` with a space to align step keys."""
    match = STEP_ITEM_PREFIX_RE.match(line)
    if match is None:
        return line
    idx = len(match.group(1))
    return f"{line[:idx]} {line[idx + 1 :]}"


def _step_key_indent(norm_lines: list[str]) -> int:
    """Return the column of step-level YAML keys (`name:`, `env:`, `run:`)."""
    for line in norm_lines[:MAX_STEP_LINES]:
        stripped = line.lstrip(" ")
        if stripped and not stripped.startswith("#"):
            return len(line) - len(stripped)
    return 0


def _is_unclosed_quoted_scalar(value: str) -> bool:
    """Return True when a YAML scalar opens a quote that does not close on the same line."""
    if not value or value[0] not in ("'", '"'):
        return False
    if not value[1:] or value[-1] != value[0]:
        return True
    return value[0] == '"' and _continues_line(value[:-1])


def _extract_step_env_binding(
    clean: str, name: str, indent: int, env_indent: int | None
) -> tuple[int, bool, str | None]:
    """Validate one line inside step `env:` and return name's literal binding if matched."""
    target = indent if env_indent is None else env_indent
    if indent < target:
        return target, False, None
    if indent > target:
        return target, True, None
    match = YAML_BINDING_RE.fullmatch(clean)
    if match is None or _is_unclosed_quoted_scalar(match.group(2)):
        return target, False, None
    return target, True, _extract_literal_binding(match, name)


def _advance_workflow_yaml_state(
    clean: str,
    indent: int,
    key_indent: int,
    in_env: bool,
    seen_env: bool,
    env_indent: int | None,
    name: str,
) -> tuple[bool, bool, bool, int | None, str | None]:
    """Update `(in_run, in_env, seen_env, env_indent)` and extract an allowed binding."""
    if indent == key_indent:
        stripped = clean.lstrip(" ")
        if stripped.rstrip() == "env:" and not seen_env:
            return False, True, True, None, None
        match = YAML_BINDING_RE.fullmatch(clean)
        tainted = seen_env or (match is not None and _is_unclosed_quoted_scalar(match.group(2)))
        is_run = RUN_BLOCK_SCALAR_RE.match(stripped) is not None
        return is_run, False, tainted, None, None
    if in_env and indent > key_indent:
        next_indent, keep_env, value = _extract_step_env_binding(clean, name, indent, env_indent)
        return False, keep_env, seen_env, next_indent, value
    return False, False, seen_env, None, None


def _count_run_scalar_sites(
    raw_line: str, stripped: str, run_cont: str, site_re: re.Pattern[str]
) -> tuple[int, str]:
    """Count binding sites in one `run:` block line and track fused continuation prefix."""
    if not stripped:
        return 0, ""
    if stripped.startswith("#") and not run_cont:
        return 0, ""
    head = _provable_comment_head(raw_line, joined=bool(run_cont))
    target = raw_line if head is None else head
    hits = len(site_re.findall(target))
    combined = f"{run_cont}{target.lstrip(' ')}"
    if _continues_line(combined):
        return hits, combined[:-1]
    if run_cont:
        comb_head = _provable_comment_head(combined, joined=True)
        hits += len(site_re.findall(combined if comb_head is None else comb_head))
    return hits, ""


def _resolve_workflow_binding(
    block_lines: list[str], name: str, site_re: re.Pattern[str]
) -> tuple[str | None, str]:
    """Require name to be bound once as a literal under the step's own env: key."""
    norm_lines = (
        [_normalize_step_first_line(block_lines[0]), *block_lines[1:MAX_STEP_LINES]]
        if block_lines
        else []
    )
    key_indent = _step_key_indent(norm_lines)
    in_run = in_env = seen_env = False
    env_indent: int | None = None
    run_cont = ""
    count = 0
    resolved: str | None = None
    for raw_line in norm_lines[:MAX_STEP_LINES]:
        stripped = raw_line.lstrip(" ")
        indent = len(raw_line) - len(stripped)
        if in_run and (not stripped or indent > key_indent):
            extra, run_cont = _count_run_scalar_sites(raw_line, stripped, run_cont, site_re)
            count += extra
            continue
        in_run = False
        run_cont = ""
        if not stripped or stripped.startswith("#"):
            continue
        clean = _strip_workflow_comment(raw_line)
        head = _provable_comment_head(raw_line, joined=False)
        hits = len(site_re.findall(raw_line if head is None else head))
        count += hits
        in_run, in_env, seen_env, env_indent, candidate = _advance_workflow_yaml_state(
            clean, indent, key_indent, in_env, seen_env, env_indent, name
        )
        if count == 1 and hits == 1 and candidate is not None:
            resolved = candidate
    if count == 0:
        return None, "missing"
    if count != 1 or resolved is None:
        return None, "ambiguous"
    return resolved, ""


def _resolve_container_binding(
    block_lines: list[str], name: str, site_re: re.Pattern[str]
) -> tuple[str | None, str]:
    """Count binding sites for name in container ARG/ENV lines and require one literal."""
    count = 0
    resolved: str | None = None
    for raw_line in block_lines[:MAX_STEP_LINES]:
        if raw_line.lstrip().startswith("#"):
            continue
        clean = _strip_workflow_comment(raw_line)
        hits = len(site_re.findall(clean))
        count += hits
        if count == 1 and hits == 1:
            resolved = _extract_literal_binding(CONTAINER_BINDING_RE.fullmatch(clean), name)
    if count == 0:
        return None, "missing"
    if count != 1 or resolved is None:
        return None, "ambiguous"
    return resolved, ""


def _resolve_single_binding(
    block_lines: list[str], name: str, is_workflow: bool
) -> tuple[str | None, str]:
    """Count binding sites for name in block_lines and require one literal binding."""
    if len(block_lines) > MAX_STEP_LINES:
        return None, "step binding limit exceeded"
    escaped = re.escape(name)
    site_re = re.compile(rf"(?:(?<![\w$])(?<!\$\{{){escaped}(?!\w)|(?<=\$\{{){escaped}(?![\w\}}]))")
    if is_workflow:
        return _resolve_workflow_binding(block_lines, name, site_re)
    return _resolve_container_binding(block_lines, name, site_re)


def _parse_helper_flag_pairs(flags_tail: str) -> list[tuple[str, str]] | None:
    """Parse flags_tail end-to-end into (flag, value) pairs, rejecting leftovers."""
    stripped = flags_tail.strip()
    if not stripped or "`" in stripped or "$(" in stripped:
        return None
    pairs: list[tuple[str, str]] = []
    pos = 0
    for _ in range(MAX_HELPER_FLAGS + 1):
        if pos == len(stripped):
            return pairs
        match = CONTAINER_FLAG_PAIR_RE.match(stripped, pos)
        if match is None:
            return None
        pairs.append((match.group(1), match.group(2)))
        pos = match.end()
    return None


def _valid_helper_flag_value(flag: str, value: str) -> bool:
    """Return True when value matches the allow-listed syntax for flag."""
    if flag == "--version":
        return CONTAINER_VERSION_ARG_RE.fullmatch(value) is not None
    if "ORT_VERSION" in value:
        return False
    if flag == "--package":
        return PACKAGE_VALUE_RE.fullmatch(value) is not None
    return CONTAINER_FLAG_VALUE_RE.fullmatch(value) is not None


def _valid_container_helper_flags(flags_tail: str) -> bool:
    """Return True when every helper flag is known, unique, and has an allowed value."""
    pairs = _parse_helper_flag_pairs(flags_tail)
    if not pairs:
        return False
    seen: set[str] = set()
    for flag, value in pairs[:MAX_HELPER_FLAGS]:
        if flag not in HELPER_FLAGS or flag in seen or not _valid_helper_flag_value(flag, value):
            return False
        seen.add(flag)
    return True


def _parse_container_segment(raw_seg: str, persistent: list[str], calls: list[str]) -> bool:
    """Validate one &&-separated simple command in a container helper instruction."""
    seg = raw_seg.strip()
    if not seg or "&" in seg:
        return False
    if "ort_nuget_install.py" in seg:
        cmd_match = CONTAINER_HELPER_CMD_RE.fullmatch(seg)
        if cmd_match is None or not _valid_container_helper_flags(cmd_match.group(1)):
            return False
        override = persistent[-1].split("=", 1)[1] if persistent else None
        tail = cmd_match.group(1)
        if override is not None:
            tail = CONTAINER_HELPER_VERSION_REF_RE.sub(rf"\g<1>{override}", tail)
        calls.append(f"ort_nuget_install.py{tail}")
        return True
    if "ORT_VERSION" in seg:
        if CONTAINER_ORT_ASSIGN_RE.fullmatch(seg) is None:
            return False
        persistent.append(seg)
    return True


def _parse_container_helper_instruction(command: str, fused: str) -> list[str] | None:
    """Validate canonical container RUN shape and return helper calls with active bindings."""
    token_count = command.count("ort_nuget_install.py")
    if token_count == 0 or fused.count("ort_nuget_install.py") != token_count:
        return None
    run_match = CONTAINER_RUN_RE.fullmatch(command.strip())
    if run_match is None:
        return None
    body = run_match.group(1)
    normalized = (
        body.replace('"${ORT_VERSION}"', "$ORT_VERSION")
        .replace('"$ORT_VERSION"', "$ORT_VERSION")
        .replace("${ORT_VERSION}", "$ORT_VERSION")
    )
    if CONTAINER_FORBIDDEN_RE.search(normalized):
        return None
    raw_segments = body.split("&&", MAX_COMMAND_LINES + 1)
    if len(raw_segments) > MAX_COMMAND_LINES:
        return None
    persistent: list[str] = []
    calls: list[str] = []
    for raw_seg in raw_segments[:MAX_COMMAND_LINES]:
        if not _parse_container_segment(raw_seg, persistent, calls):
            return None
    return calls if len(calls) == token_count else None


def _container_helper_calls(lines: list[str], site_idx: int) -> list[str] | None:
    """Extract allow-listed helper calls in a container instruction whose token is on site_idx.

    Canonical grammar for a container instruction holding ort_nuget_install.py:
    - RUN <cmd> (no RUN flags, no exec form RUN [, no heredoc <<), joined across <= 256 lines
    - <cmd> splits on && only (<= 256 simple commands); refuses ;, ||, |, &, (, ), `, $(,
      { or } outside ${ORT_VERSION}, eval, sh -c, bash -c, env , and quotes outside
      "${ORT_VERSION}" or "$ORT_VERSION"
    - helper simple command matches fullmatch:
      python3 [/build/vmaf/]scripts/ci/ort_nuget_install.py <flags>
      (/build/vmaf/ allowed for dev/Containerfile:745), with flags from ort_nuget_install.py
      (--package, --version, --prefix, --pkgconfig-dir, --cache-dir, --print-pin), each at
      most once, and --version in {<literal>, $ORT_VERSION, ${ORT_VERSION}, "${ORT_VERSION}",
      "$ORT_VERSION"}
    - non-helper simple command naming ORT_VERSION matches fullmatch:
      [export ]ORT_VERSION=<literal>
    - any non-canonical instruction is refused once with CONTAINER_SHAPE_FINDING
    """
    run_idx, _, command, fused = _container_instruction(lines, site_idx)
    if command is None or fused is None:
        return None
    prior = sum(
        lines[j].count("ort_nuget_install.py")
        for j in range(run_idx, min(site_idx, run_idx + MAX_COMMAND_LINES))
        if not lines[j].lstrip().startswith("#")
    )
    calls = _parse_container_helper_instruction(command, fused)
    if calls is None:
        return None if prior == 0 else []
    count = lines[site_idx].count("ort_nuget_install.py")
    selected = calls[prior : prior + count]
    return selected if len(selected) == count else None


def _workflow_helper_calls(command: str) -> list[str] | None:
    """Extract shell commands in a logical workflow line that invoke ort_nuget_install.py."""
    calls: list[str] = []
    start = 0
    for index, match in enumerate(WORKFLOW_BOUNDARY_RE.finditer(command)):
        if index == MAX_STEP_LINES:
            return None
        if match["stop"] is None:
            continue
        if "ort_nuget_install.py" in command[start : match.start()]:
            calls.append(command[start : match.start()])
        if match["stop"].startswith("#"):
            break
        start = match.end()
    return calls


def _helper_command(
    lines: list[str],
    site_idx: int,
    end_idx: int,
    is_workflow: bool = True,
    command: str | None = None,
) -> list[str] | None:
    """Collect shell helper call(s) at site_idx, rejecting excessively long continuations."""
    if not is_workflow:
        return _container_helper_calls(lines, site_idx)
    if command is None:
        _, command, _ = _workflow_logical_line(lines, site_idx, end_idx)
    if command is None:
        return None
    return _workflow_helper_calls(command)


def _resolve_helper_version(
    block_lines: list[str],
    raw_version: str | None,
    is_workflow: bool,
) -> tuple[str | None, str]:
    """Resolve the literal or single-site bound ORT_VERSION for a helper call."""
    if raw_version is None:
        return None, ""
    if raw_version.strip('"') not in ("$ORT_VERSION", "${ORT_VERSION}"):
        return raw_version, ""
    version, err = _resolve_single_binding(block_lines, "ORT_VERSION", is_workflow)
    if err == "step binding limit exceeded":
        return None, err
    if err == "ambiguous":
        return None, "ambiguous ORT_VERSION in step"
    return version, ""


def _check_helper_call(
    block_lines: list[str],
    call_text: str,
    packages: dict[str, dict[str, Any]],
    is_workflow: bool,
) -> str:
    """Verify the package and version of a single helper invocation."""
    _, sep, tail = call_text.partition("ort_nuget_install.py")
    if not sep or not _valid_container_helper_flags(tail):
        return "invalid ort_nuget_install.py arguments in step"
    pairs = dict(_parse_helper_flag_pairs(tail) or ())
    pkg_name = pairs.get("--package", "cpu").strip("\"'")
    version, message = _resolve_helper_version(block_lines, pairs.get("--version"), is_workflow)
    if message:
        return message
    if pkg_name not in packages:
        return f"unknown ONNX Runtime package '{pkg_name}' in step"
    if version is None:
        return "missing ORT_VERSION in step calling ort_nuget_install.py"
    if version not in packages[pkg_name].get("versions", {}):
        return f"unpinned ORT_VERSION '{version}' for package '{pkg_name}'"
    return ""


def _check_helper_step(
    lines: list[str],
    site_idx: int,
    path: Path,
    packages: dict[str, dict[str, Any]],
    is_workflow: bool,
    command: str | None = None,
) -> list[str]:
    """Verify helper invocation(s) whose token is on site_idx."""
    start_idx, end_idx = find_block_for_site(lines, site_idx, is_workflow)
    calls = _helper_command(lines, site_idx, end_idx, is_workflow, command)
    line_no = site_idx + 1
    if calls is None:
        msg = (
            "helper command continuation exceeds limit" if is_workflow else CONTAINER_SHAPE_FINDING
        )
        return [f"{path}:{line_no}: {msg}"]
    if is_workflow:
        block_lines = lines[start_idx : end_idx + 1]
    else:
        run_idx = _container_instruction(lines, site_idx)[0]
        block_lines = lines[start_idx:run_idx]
    findings: list[str] = []
    for call_text in calls[:MAX_STEP_LINES]:
        message = _check_helper_call(block_lines, call_text, packages, is_workflow)
        if message:
            findings.append(f"{path}:{line_no}: {message}")
    return findings


def _nuget_binding_problem(segments: list[str], block_lines: list[str], is_workflow: bool) -> str:
    """Require each dynamic NuGet package segment to resolve to one unrelated literal ID."""
    if len(block_lines) > MAX_STEP_LINES:
        return "step binding limit exceeded"
    var_re = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})")
    invalid = False
    names: list[str] = []
    for seg in segments[:MAX_COMMAND_LINES]:
        refs = var_re.findall(seg)
        names.extend(g1 or g2 for g1, g2 in refs[:MAX_COMMAND_LINES])
        invalid = invalid or len(refs) != 1 or bool(var_re.sub("", seg))
    for name in names[:MAX_COMMAND_LINES]:
        value, err = _resolve_single_binding(block_lines, name, is_workflow)
        if value is not None and ORT_PACKAGE_RE.fullmatch(value):
            return "ONNX Runtime download must use helper"
        if err or value is None or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
            return "NuGet download with unresolved package"
    return "NuGet download with unresolved package" if invalid else ""


def _check_nuget_download(
    lines: list[str], idx: int, path: Path, line: str, is_workflow: bool
) -> list[str]:
    """Reject direct runtime downloads and unresolved NuGet package variables."""
    lower = line.lower()
    if "curl " not in lower and "wget " not in lower and "https://" not in lower:
        return []
    raw_packages = NUGET_ADDRESS_RE.findall(line)
    if len(raw_packages) > MAX_COMMAND_LINES:
        return [f"{path}:{idx + 1}: NuGet address limit exceeded"]
    packages = [pkg.replace('"', "").replace("'", "") for pkg in raw_packages[:MAX_COMMAND_LINES]]
    if ORT_PACKAGE_RE.search(" ".join([line, *packages])):
        return [f"{path}:{idx + 1}: ONNX Runtime download must use helper"]
    dynamic = [
        pkg for pkg in packages[:MAX_COMMAND_LINES] if not re.fullmatch(r"[A-Za-z0-9_.-]+", pkg)
    ]
    if not dynamic:
        return []
    start_idx, end_idx = find_block_for_site(lines, idx, is_workflow)
    block_lines = lines[start_idx : end_idx + 1]
    problem = _nuget_binding_problem(dynamic, block_lines, is_workflow)
    return [f"{path}:{idx + 1}: {problem}"] if problem else []


def _scan_source_markers(
    lines: list[str], idx: int, path: Path, text: str, is_workflow: bool
) -> list[str]:
    """Check release tarball markers and direct NuGet downloads on text."""
    findings: list[str] = []
    if "onnxruntime/releases/download" in text.lower():
        findings.append(f"{path}:{idx + 1}: old ONNX Runtime release source forbidden")
    findings.extend(_check_nuget_download(lines, idx, path, text, is_workflow))
    return findings


def _scan_workflow_candidate(
    lines: list[str],
    idx: int,
    path: Path,
    packages: dict[str, dict[str, Any]] | None,
    candidate: str,
    joined: bool = False,
) -> list[str]:
    """Check one joined workflow candidate (spaced or fused) for ORT source rules."""
    if candidate.lstrip().startswith("#"):
        return []
    clean, provable = _check_workflow_comment_boundary(candidate, joined=joined)
    if not provable:
        return [f"{path}:{idx + 1}: {COMMENT_BOUNDARY_FINDING}"]
    findings = _scan_source_markers(lines, idx, path, clean, True)
    if "ort_nuget_install.py" in clean and packages is not None:
        findings.extend(_check_helper_step(lines, idx, path, packages, True, clean))
    return findings


def _scan_workflow_line(
    lines: list[str],
    idx: int,
    path: Path,
    packages: dict[str, dict[str, Any]] | None,
) -> tuple[int, list[str]]:
    """Join continuations from idx and check workflow ONNX Runtime rules once."""
    line = lines[idx]
    if line.lstrip().startswith("#"):
        return idx, []
    if not _continues_line(line):
        return idx, _scan_workflow_candidate(lines, idx, path, packages, line, joined=False)
    _, step_end_idx = _find_workflow_block(lines, idx)
    end_idx, spaced, fused = _workflow_logical_line(lines, idx, step_end_idx)
    if spaced is None or fused is None:
        return end_idx, [f"{path}:{idx + 1}: helper command continuation exceeds limit"]
    findings = _scan_workflow_candidate(lines, idx, path, packages, spaced, joined=True)
    if fused != spaced:
        findings.extend(_scan_workflow_candidate(lines, idx, path, packages, fused, joined=True))
    return end_idx, list(dict.fromkeys(findings))


def _scan_container_line(
    lines: list[str], idx: int, path: Path, packages: dict[str, dict[str, Any]] | None
) -> list[str]:
    """Check container instructions, including continued RUN and ADD commands."""
    line = lines[idx]
    if not line.strip() or line.lstrip().startswith("#"):
        return []
    start_idx, _, command, fused = _container_instruction(lines, idx)
    if command is None or fused is None:
        if idx == start_idx:
            return [f"{path}:{idx + 1}: container command continuation exceeds limit"]
        return []
    findings: list[str] = []
    if idx == start_idx:
        findings = _scan_source_markers(lines, idx, path, f"{command} {fused}", False)
        if (
            packages is not None
            and "ort_nuget_install.py" in fused
            and "ort_nuget_install.py" not in command
        ):
            findings.append(f"{path}:{idx + 1}: {CONTAINER_SHAPE_FINDING}")
    if "ort_nuget_install.py" in line and packages is not None:
        findings.extend(_check_helper_step(lines, idx, path, packages, False))
    return findings


def scan_file(
    path: Path,
    packages: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[str], list[tuple[str, str, str, str, Path, int]]]:
    """Scan a file for tracked tarball download sites."""
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as err:
        raise OSError(f"Cannot read {path}: {err}") from err

    lines = content.splitlines()
    is_workflow = path.suffix in (".yml", ".yaml")
    findings: list[str] = []
    site_records: list[tuple[str, str, str, str, Path, int]] = []
    workflow_skip_until = -1

    for i, line in enumerate(lines):
        if is_workflow:
            if i > workflow_skip_until:
                workflow_skip_until, step_findings = _scan_workflow_line(lines, i, path, packages)
                findings.extend(step_findings)
        else:
            findings.extend(_scan_container_line(lines, i, path, packages))
        entry = _match_tracked_entry(line)
        if entry is None or entry.name == "ONNX Runtime":
            continue

        site_line_num = i + 1
        start_idx, end_idx = find_block_for_site(lines, i, is_workflow)
        block_lines = lines[start_idx : end_idx + 1]
        block_text = "\n".join(block_lines)

        sha_val, sha_line_num, sha_findings = _check_sha_pin(
            entry, block_lines, start_idx, site_line_num, path
        )
        findings.extend(sha_findings)
        findings.extend(
            _check_verification_order(entry, block_lines, start_idx, site_line_num, path)
        )

        flavour, version = _extract_site_metadata(entry, block_text)
        if sha_val and HEX_RE.match(sha_val):
            site_records.append((entry.name, flavour, version, sha_val, path, sha_line_num))

    return findings, site_records


def _find_target_files(repo_root: Path) -> list[Path]:
    """Find all candidate files under repo_root."""
    patterns = [
        ".github/workflows/*.yml",
        ".github/workflows/*.yaml",
        "Dockerfile*",
        "Containerfile*",
        "**/Dockerfile*",
        "**/Containerfile*",
    ]
    target_files: list[Path] = []
    for pat in patterns:
        for path in sorted(repo_root.glob(pat)):
            if path.is_file():
                target_files.append(path)
    return sorted(set(target_files))


def _load_pins_for_check(
    root: Path | None, files: list[Path] | None
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Resolve and validate the ONNX Runtime NuGet pin file."""
    base = root if root is not None else DEFAULT_ROOT
    pin_file = base / "scripts/ci/ort-nuget-pins.json"
    if not pin_file.exists() and files is not None:
        pin_file = DEFAULT_ROOT / "scripts/ci/ort-nuget-pins.json"
    packages, pin_findings = _validate_pin_table(pin_file)
    return packages, pin_findings


def _resolve_target_files(root: Path | None, files: list[Path] | None) -> list[Path]:
    """Return explicit target files or discover candidate files under root."""
    if files:
        return files
    return _find_target_files(root if root else DEFAULT_ROOT)


def _scan_target_files(
    target_files: list[Path],
    packages: dict[str, dict[str, Any]],
) -> tuple[list[str], list[tuple[str, str, str, str, Path, int]]]:
    """Scan candidate files other than the NuGet pin table."""
    all_findings: list[str] = []
    all_sites: list[tuple[str, str, str, str, Path, int]] = []
    for path in target_files:
        if path.name == "ort-nuget-pins.json":
            continue
        findings, sites = scan_file(path, packages=packages)
        all_findings.extend(findings)
        all_sites.extend(sites)
    return all_findings, all_sites


def _check_cross_site_digests(
    all_sites: list[tuple[str, str, str, str, Path, int]],
) -> list[str]:
    """Report conflicting SHA-256 digests across sites sharing (name, flavour, version)."""
    findings: list[str] = []
    known_pairs: dict[tuple[str, str, str], tuple[str, Path, int]] = {}
    for entry_name, flavour, version, sha_val, path, line_no in all_sites:
        key = (entry_name, flavour, version)
        if key not in known_pairs:
            known_pairs[key] = (sha_val, path, line_no)
            continue
        orig_sha, orig_path, orig_line = known_pairs[key]
        if orig_sha != sha_val:
            findings.append(
                f"{path}:{line_no}: {entry_name}: conflicting sha256 for ({flavour}, {version}): "
                f"'{sha_val}' vs '{orig_sha}' at {orig_path}:{orig_line}"
            )
    return findings


def check_tarball_pins(
    root: Path | None = None,
    files: list[Path] | None = None,
) -> tuple[int, list[str]]:
    """Scan candidate files for tracked download verification."""
    target_files = _resolve_target_files(root, files)
    try:
        packages, pin_findings = _load_pins_for_check(root, files)
    except (OSError, ValueError, KeyError, TypeError) as err:
        return EXIT_ERROR, [f"check_ort_tarball_pins: error: {err}"]

    all_findings = list(pin_findings)
    try:
        scan_findings, all_sites = _scan_target_files(target_files, packages)
    except OSError as err:
        return EXIT_ERROR, [f"check_ort_tarball_pins: error: {err}"]

    all_findings.extend(scan_findings)
    all_findings.extend(_check_cross_site_digests(all_sites))
    if all_findings:
        return EXIT_FINDINGS, all_findings
    return EXIT_SUCCESS, []


check_ort_pins = check_tarball_pins


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify SHA-256 verification on all tracked release tarball downloads (ADR-3334, ADR-3336)."
    )
    parser.add_argument("--root", type=Path, default=None, help="Root directory to scan from.")
    parser.add_argument("files", nargs="*", type=Path, help="Specific files to scan.")
    args = parser.parse_args()

    files = [f.resolve() for f in args.files] if args.files else None
    root = args.root.resolve() if args.root else None

    if root and not root.is_dir():
        print(f"check_ort_tarball_pins: error: root directory not found: {root}", file=sys.stderr)
        return EXIT_ERROR

    if files:
        for f in files:
            if not f.exists():
                print(f"check_ort_tarball_pins: error: file not found: {f}", file=sys.stderr)
                return EXIT_ERROR

    code, findings = check_tarball_pins(root=root, files=files)
    if code == EXIT_ERROR:
        for err in findings:
            print(err, file=sys.stderr)
        return EXIT_ERROR

    if code == EXIT_FINDINGS:
        for finding in findings:
            print(finding)
        return EXIT_FINDINGS

    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
