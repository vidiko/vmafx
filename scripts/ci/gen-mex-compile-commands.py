#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Add the MATLAB MEX and standalone C sources to compile_commands.json for the `cpu` lane.

This script adds compile-database entries for translation units that meson never builds:
1. The twelve MATLAB MEX sources under ``compat/python-vmaf/matlab/`` with the stub
   headers in ``scripts/ci/lint-stubs/matlab/`` (T-TIDY-MATLAB-MEX-UNMEASURED-2026-09-22).
2. The LD_PRELOAD fault injector ``ffmpeg-patches/test/fault_inject_libvmaf.c`` built
   against the installed/staged libvmaf headers.
3. The upstream parity harness ``scripts/dev/upstream_parity_harness.c`` built against
   internal headers and ``vmaf_feature_collector_get()``.
4. The compat ABI consumer ``scripts/dev/compat_abi_consumer.c`` and its LD_PRELOAD plant
   ``scripts/dev/compat_abi_plant.c`` (ADR-3339), measured against the fork's public
   ``libvmaf`` headers, which declare the same API as Netflix's.
5. The Go suite's C API reference ``pkg/libvmaf/testdata/c_api_pooled_mean.c``, which the
   Go tests compile themselves.
6. The Windows-only sources ``core/tools/compat/win32/getopt.c`` and
   ``core/tools/test/test_vmaf_windows_utf8_argv.cpp``, parsed for the mingw-w64 target.
7. The node's eBPF program ``cmd/vmafx-node/bpf/rclone_bypass.bpf.c``, parsed for the BPF
   target against its own ``vmlinux.h``.
8. ``core/test/test_sycl_cuda_serial_upload_lifetime.c``, which meson builds only with CUDA
   and SYCL together. ``core/src/picture.h`` then needs the ffnvcodec headers.
9. The Windows-only tests ``core/test/test_mkdirp_unc.c`` and
   ``core/test/test_mkdirp_root_lookups.c``, parsed for the mingw-w64 target as C23.

Usage: gen-mex-compile-commands.py <build-dir>

Existing entries for the same files are replaced. A tree missing any required source
or stub header exits 1, so the lane cannot go clean by measuring nothing.
"""

from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MEX_ROOT = Path("compat/python-vmaf/matlab")
STUB_DIR = Path("scripts/ci/lint-stubs/matlab")
STUB_HEADERS = ("mex.h", "matrix.h")
FAULT_INJECT_SOURCE = Path("ffmpeg-patches/test/fault_inject_libvmaf.c")
HARNESS_SOURCE = Path("scripts/dev/upstream_parity_harness.c")
ABI_CONSUMER_SOURCE = Path("scripts/dev/compat_abi_consumer.c")
ABI_PLANT_SOURCE = Path("scripts/dev/compat_abi_plant.c")
POOLED_MEAN_SOURCE = Path("pkg/libvmaf/testdata/c_api_pooled_mean.c")
WIN32_GETOPT_SOURCE = Path("core/tools/compat/win32/getopt.c")
WIN32_ARGV_SOURCE = Path("core/tools/test/test_vmaf_windows_utf8_argv.cpp")
BPF_SOURCE = Path("cmd/vmafx-node/bpf/rclone_bypass.bpf.c")
SYCL_CUDA_SOURCE = Path("core/test/test_sycl_cuda_serial_upload_lifetime.c")
MKDIRP_UNC_SOURCE = Path("core/test/test_mkdirp_unc.c")
MKDIRP_ROOT_LOOKUPS_SOURCE = Path("core/test/test_mkdirp_root_lookups.c")
MINGW_TARGET = "x86_64-w64-windows-gnu"
EXPECTED_ARGC = 2  # the script and the build directory


def mex_sources(repo_root: Path) -> list[Path]:
    """Every C source under the MATLAB harness, relative to *repo_root*."""
    return sorted(p.relative_to(repo_root) for p in (repo_root / MEX_ROOT).rglob("*.c"))


def mex_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    return [
        "cc",
        "-std=gnu11",
        f"-I{repo_root / STUB_DIR}",
        f"-I{(repo_root / source).parent}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


def fault_inject_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    return [
        "cc",
        "-std=gnu11",
        "-D_GNU_SOURCE",
        f"-I{build_dir / 'include'}",
        f"-I{repo_root / 'core/include'}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


def harness_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    return [
        "cc",
        "-std=gnu11",
        "-O1",
        "-DPARITY_COLLECTOR_ACCESSOR",
        f"-I{repo_root / 'core/include'}",
        f"-I{build_dir / 'include'}",
        f"-I{repo_root / 'core/src'}",
        f"-I{build_dir / 'src'}",
        f"-I{build_dir}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


def public_api_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    return [
        "cc",
        "-std=gnu11",
        f"-I{build_dir / 'include'}",
        f"-I{repo_root / 'core/include'}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


def win32_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    cxx = source.suffix == ".cpp"
    return [
        "clang++" if cxx else "clang",
        f"--target={MINGW_TARGET}",
        "-std=c++23" if cxx else "-std=gnu11",
        f"-I{repo_root / 'core/tools/compat/win32'}",
        f"-I{repo_root / 'core/tools'}",
        f"-I{repo_root / 'core/test'}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


def win32_test_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    # The include directories meson gives the Windows mkdirp test executables.
    return [
        "clang",
        f"--target={MINGW_TARGET}",
        "-std=c23",
        f"-I{build_dir / 'include'}",
        f"-I{repo_root / 'core/include'}",
        f"-I{repo_root / 'core/test'}",
        f"-I{repo_root / 'core/src'}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


def bpf_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    # The flags gen.go hands bpf2go; the target architecture picks bpf_tracing.h's
    # register names and any one of them parses the program.
    return [
        "clang",
        "--target=bpfel",
        "-D__TARGET_ARCH_x86",
        "-O2",
        "-g",
        f"-I{(repo_root / source).parent}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


def sycl_cuda_argv(source: Path, build_dir: Path, repo_root: Path) -> list[str]:
    return [
        "cc",
        "-std=gnu11",
        "-DHAVE_CUDA=1",
        "-DHAVE_SYCL=1",
        f"-I{build_dir / 'include'}",
        f"-I{repo_root / 'core/include'}",
        f"-I{repo_root / 'core/src'}",
        f"-I{build_dir / 'src'}",
        f"-I{repo_root / 'core/test'}",
        "-c",
        str(repo_root / source),
        "-o",
        "/dev/null",
    ]


STANDALONE_BUILDERS: dict[Path, Callable[[Path, Path, Path], list[str]]] = {
    FAULT_INJECT_SOURCE: fault_inject_argv,
    HARNESS_SOURCE: harness_argv,
    ABI_CONSUMER_SOURCE: public_api_argv,
    ABI_PLANT_SOURCE: fault_inject_argv,
    POOLED_MEAN_SOURCE: public_api_argv,
    WIN32_GETOPT_SOURCE: win32_argv,
    WIN32_ARGV_SOURCE: win32_argv,
    BPF_SOURCE: bpf_argv,
    SYCL_CUDA_SOURCE: sycl_cuda_argv,
    MKDIRP_UNC_SOURCE: win32_test_argv,
    MKDIRP_ROOT_LOOKUPS_SOURCE: win32_test_argv,
}
STANDALONE_SOURCES = tuple(STANDALONE_BUILDERS)


def entry_for(source: Path, build_dir: Path, repo_root: Path) -> dict[str, str]:
    """One compile-database entry for *source* (relative to *repo_root*)."""
    rel = source.relative_to(repo_root) if source.is_absolute() else source
    builder = STANDALONE_BUILDERS.get(rel, mex_argv)
    argv = builder(rel, build_dir, repo_root)
    return {
        "directory": str(build_dir),
        "command": shlex.join(argv),
        "file": str(repo_root / rel),
    }


def validate_sources(repo_root: Path) -> tuple[list[Path], list[str]]:
    """Return (sources, errors) checking all required files exist."""
    errors: list[str] = []
    missing_stubs = [h for h in STUB_HEADERS if not (repo_root / STUB_DIR / h).is_file()]
    if missing_stubs:
        errors.append(f"missing stub headers {missing_stubs}")
    sources = mex_sources(repo_root)
    if not sources:
        errors.append("no MEX source found")
    missing_standalone = [s for s in STANDALONE_SOURCES if not (repo_root / s).is_file()]
    if missing_standalone:
        errors.append(f"missing standalone sources {missing_standalone}")
    return [*sources, *STANDALONE_SOURCES], errors


def merge(existing: list[dict[str, str]], added: list[dict[str, str]]) -> list[dict[str, str]]:
    """*existing* without the entries *added* replaces, then *added*."""
    replaced = {entry["file"] for entry in added}
    return [entry for entry in existing if entry.get("file") not in replaced] + added


def main(argv: list[str]) -> int:
    if len(argv) != EXPECTED_ARGC:
        print(f"usage: {argv[0]} <build-dir>", file=sys.stderr)
        return 2
    build_dir = Path(argv[1]).resolve()
    sources, errors = validate_sources(REPO_ROOT)
    if errors:
        print(f"error: {'; '.join(errors)}", file=sys.stderr)
        return 1
    compdb = build_dir / "compile_commands.json"
    existing = json.loads(compdb.read_text(encoding="utf-8"))
    added = [entry_for(src, build_dir, REPO_ROOT) for src in sources]
    compdb.write_text(json.dumps(merge(existing, added), indent=2) + "\n", encoding="utf-8")
    print(f"gen-mex-compile-commands: {len(added)} extra entries in {compdb}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
