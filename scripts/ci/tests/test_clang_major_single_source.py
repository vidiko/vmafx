#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Verify the workflow and apt-list clang literals name build-config.env's CLANG_MAJOR.

The Linux CI legs build with a versioned clang in the workflows and install its
runtime packages from `.github/apt/*.txt` lists, and all of them repeat the
major as literals because YAML cannot source build-config.env at parse time. A
literal that names another major is the drift that once split ROCm across
build.yml and libvmaf-build-matrix.yml; `check_clang_major()` refuses it, so
bumping the compiler moves every mirror -- comments included -- in the same
pull request.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Protocol, cast

ROOT = Path(__file__).resolve().parents[3]

sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

SPEC = importlib.util.spec_from_file_location(
    "workflow_versions", ROOT / "scripts/ci/check-workflow-versions.py"
)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

GIT = shutil.which("git") or "/usr/bin/git"


class ClangMajorGate(Protocol):
    def check_clang_major(self, root: Path, want: str | None) -> list[str]: ...

    def load_config(self, root: Path) -> dict[str, str]: ...


GATE = cast(ClangMajorGate, MODULE)
WANT = "22"

WORKFLOW = (
    "jobs:\n"
    "  build:\n"
    "    steps:\n"
    "      - name: Install dependencies\n"
    "        run: |\n"
    "          sudo bash scripts/ci/install-llvm.sh {major}\n"
    "      - name: Build\n"
    "        env:\n"
    "          CC: ccache clang-{major}\n"
    "          CXX: ccache clang++-{major}\n"
    "          LDFLAGS: -fuse-ld=lld-{major}\n"
    "      - name: Lint\n"
    "        run: |\n"
    "          /usr/bin/clang-tidy-{major} --version | grep -F 'LLVM version {major}.'\n"
)

APT_LIST = (
    "# lld-{major} keeps the linker in the same LLVM major as the\n"
    "# clang-{major} installed above; clang-tools-{major} lints.\n"
    "clang-tidy-{major}\n"
    "clang-tools-{major}\n"
    "libclang-rt-{major}-dev\n"
    "libomp-{major}-dev\n"
    "lld-{major}\n"
)


class ClangMajorSingleSource(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.write(".github/workflows/build.yml", WORKFLOW.format(major=WANT))
        self.write(".github/apt/sanitizers.txt", APT_LIST.format(major=WANT))

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def prepare_repo(self) -> None:
        """Make the scratch repo a git checkout with the pinned files the other checks need."""
        run_command(
            [GIT, "init", "-q", str(self.repo)],
            allowed_executables=(GIT,),
            check=True,
            env=self.env,
        )
        for name in (
            "build-config.env",
            ".node-version",
            "rust-toolchain.toml",
            "Cargo.toml",
            "core/src/rust/Cargo.toml",
        ):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text((ROOT / name).read_text(), encoding="utf-8")

    def test_matching_literals_pass(self) -> None:
        self.assertEqual(GATE.check_clang_major(self.repo, WANT), [])

    def test_repository_literals_match_config(self) -> None:
        want = GATE.load_config(ROOT).get("CLANG_MAJOR")
        self.assertEqual(GATE.check_clang_major(ROOT, want), [])

    def test_missing_config_value_fails(self) -> None:
        self.assertEqual(
            GATE.check_clang_major(self.repo, None),
            ["build-config.env defines no CLANG_MAJOR"],
        )

    def test_differing_workflow_literal_fails(self) -> None:
        self.write(".github/workflows/build.yml", WORKFLOW.format(major=WANT))
        self.write(".github/workflows/other.yml", WORKFLOW.format(major="21"))
        problems = GATE.check_clang_major(self.repo, WANT)
        # Every versioned literal in the drifted workflow: install-llvm.sh,
        # clang, clang++, lld, clang-tidy and its LLVM version guard.
        self.assertEqual(len(problems), 6, problems)
        self.assertTrue(all("pins LLVM major 21" in problem for problem in problems))

    def test_differing_apt_literal_fails(self) -> None:
        self.write(".github/apt/sanitizers.txt", APT_LIST.format(major=WANT))
        self.write(
            ".github/apt/sanitizers.txt",
            APT_LIST.format(major=WANT).replace(f"-{WANT}", "-20"),
        )
        problems = GATE.check_clang_major(self.repo, WANT)
        # Every occurrence, comments included: the apt list names the major in
        # two comment lines and five package lines.
        self.assertEqual(len(problems), 8, problems)
        self.assertTrue(all("pins LLVM major 20" in problem for problem in problems))

    def test_workflow_checker_entrypoint_retains_clang_major_validation(self) -> None:
        self.prepare_repo()
        drifted = WORKFLOW.format(major=WANT).replace(f"clang-{WANT}", "clang-21", 1)
        for text, status in ((WORKFLOW.format(major=WANT), 0), (drifted, 1)):
            with self.subTest(status=status):
                (self.repo / ".github/workflows/build.yml").write_text(text, encoding="utf-8")
                result = run_command(
                    [sys.executable, str(ROOT / "scripts/ci/check-workflow-versions.py")],
                    allowed_executables=(sys.executable,),
                    cwd=self.repo,
                    env=self.env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)

    def test_no_literal_at_all_fails(self) -> None:
        self.write(".github/workflows/build.yml", "jobs: {}\n")
        self.write(".github/apt/sanitizers.txt", "ninja-build\n")
        problems = GATE.check_clang_major(self.repo, WANT)
        self.assertEqual(len(problems), 1)
        self.assertIn("no versioned clang/LLVM literal", problems[0])


if __name__ == "__main__":
    unittest.main()
