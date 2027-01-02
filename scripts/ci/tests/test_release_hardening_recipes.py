# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Every recipe that builds a release artifact keeps the hardening settings (issue 2748).

Text checks only, so they run on every host: each `meson setup` of a release
Dockerfile or script passes the release native file, and the `vmaf` executable
keeps `pie : true`.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROFILE = "core/native/release-hardening.ini"
RELEASE_DOCKERFILES = {
    "Dockerfile.go-server",
    "docker/Dockerfile.controller",
    "docker/Dockerfile.node",
    "docker/Dockerfile.production",
    "docker/Dockerfile.production-gpu",
    "docker/Dockerfile.tester",
}
SHELL_RECIPES = (
    "scripts/ci/build-oneapi-libvmaf.sh",
    "scripts/release/build-native-release-artifacts.sh",
)


def _meson_setups(relative_path: str) -> list[str]:
    """Each `meson setup` command of a shell recipe or Dockerfile, on one line."""
    lines = (ROOT / relative_path).read_text(encoding="utf-8").splitlines()
    code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    joined = code.replace("\\\n", " ")
    return re.findall(r"meson setup [^\n&|;]*", joined)


def test_the_release_dockerfiles_are_the_known_set() -> None:
    candidates = [*ROOT.glob("Dockerfile*"), *ROOT.glob("docker/Dockerfile*")]
    names = (path.relative_to(ROOT).as_posix() for path in candidates)
    assert {name for name in names if _meson_setups(name)} == RELEASE_DOCKERFILES


def test_every_meson_setup_passes_the_release_profile() -> None:
    for recipe in (*sorted(RELEASE_DOCKERFILES), *SHELL_RECIPES):
        commands = _meson_setups(recipe)
        assert commands, f"{recipe}: no `meson setup` found"
        for command in commands:
            assert f"--native-file {PROFILE}" in command, f"{recipe}: {command}"


def test_the_linux_wheel_build_passes_the_release_profile() -> None:
    text = (ROOT / "scripts/ci/build-wheel-libvmafx.py").read_text(encoding="utf-8")
    assert 'cmd.append("--native-file")' in text
    assert 'cmd.append(str(root / "core" / "native" / "release-hardening.ini"))' in text


def test_the_supply_chain_workflow_runs_the_hardening_checker() -> None:
    text = (ROOT / ".github/workflows/supply-chain.yml").read_text(encoding="utf-8")
    assert "python3 scripts/release/check_release_hardening.py" in text
    assert "artifacts/vmaf artifacts/libvmaf.so* artifacts/libvmafx.so*" in text


def test_the_production_image_removes_the_staged_cli_run_path() -> None:
    text = (ROOT / "docker/Dockerfile.production").read_text(encoding="utf-8")
    assert "patchelf --remove-rpath /dist/bin/vmaf" in text


def test_the_vmaf_executable_is_position_independent() -> None:
    text = (ROOT / "core/tools/meson.build").read_text(encoding="utf-8")
    target = re.search(r"(?ms)^vmaf = executable\(\n(.*?)^\)", text)
    assert target, "core/tools/meson.build: no `vmaf = executable(` target"
    assert re.search(r"(?m)^\s*pie : true,$", target.group(1))


def test_the_sycl_link_of_the_vmaf_executable_passes_fpie() -> None:
    # icpx builds its offload wrapper object at link time: without -fPIE there,
    # `pie : true` fails with "creating DT_TEXTREL in a PIE".
    text = (ROOT / "core/tools/meson.build").read_text(encoding="utf-8")
    block = re.search(
        r"(?ms)^if get_option\('enable_sycl'\) and cxx\.get_argument_syntax\(\) == 'gcc'\n(.*?)^endif",
        text,
    )
    assert block, "core/tools/meson.build: no gcc-syntax SYCL link block"
    assert re.search(r"(?m)^\s*vmaf_cli_link_args \+= \['-fPIE'\]$", block.group(1))
    target = re.search(r"(?ms)^vmaf = executable\(\n(.*?)^\)", text)
    assert target and "link_args : vmaf_cli_link_args," in target.group(1)
