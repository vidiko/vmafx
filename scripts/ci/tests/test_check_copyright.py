# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary test coverage for check-copyright.sh (HISS-15)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CHECK_SCRIPT = ROOT / "scripts/ci/check-copyright.sh"
SCRIPT_TIMEOUT_S = 60
SPDX_TAG = "SPDX-License" + "-Identifier:"
# The suffixes check-copyright.sh reads for the SPDX rule.
SPDX_SUFFIXES = frozenset(
    {
        ".c", ".h", ".cpp", ".cxx", ".cc", ".hpp", ".hxx", ".cu", ".cuh", ".hip", ".mm", ".metal",
        ".go", ".py", ".pyx", ".rs", ".sh",
    }
)  # fmt: skip


def git_bash_candidates(git: str | None = None) -> list[str]:
    """Candidate Git for Windows Bash paths, derived from Git and Program Files."""
    candidates: list[Path] = []
    git_exe = git if git is not None else shutil.which("git")
    if git_exe:
        git_path = Path(git_exe).resolve()
        for root in (git_path.parent, git_path.parent.parent):
            candidates.extend((root / "bin/bash.exe", root / "usr/bin/bash.exe"))
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(variable)
        if base:
            root = Path(base) / "Git"
            candidates.extend((root / "bin/bash.exe", root / "usr/bin/bash.exe"))
    return [candidate.as_posix() for candidate in candidates]


def locate_git_bash() -> str:
    """The installed Git for Windows Bash, or an empty string when none is found."""
    for candidate in git_bash_candidates():
        if Path(candidate).is_file():
            return candidate
    return ""


def usable_bash(found: str | None, windows: bool, located: str | None = None) -> str:
    """The bash to run the hook with.

    On Windows, bash.exe in System32 or WindowsApps starts WSL, where the Windows paths of
    these tests do not exist, so Git for Windows' bash is located through Git itself and
    the standard Program Files locations (ADR-1364, core/test/dnn/meson.build).
    """
    if not windows:
        return found or "/bin/bash"
    if found and not any(part in found.lower() for part in ("system32", "windowsapps")):
        return found
    git_bash = locate_git_bash() if located is None else located
    return git_bash or "bash"


BASH = usable_bash(shutil.which("bash"), os.name == "nt")


def live_spdx_exception() -> str:
    """A tracked file the repository's SPDX exception list holds and that has no SPDX line.

    Read from the list rather than named here: a fixed name stops testing anything the day
    its entry is retired (the ten Pelorus mirror entries went with ADR-2817).
    """
    listed = tomllib.loads(
        (ROOT / ".config/lint-exceptions.d/spdx.toml").read_text(encoding="utf-8")
    ).get("exception", [])
    for entry in listed:
        rel = str(entry["path"])
        path = ROOT / rel
        head = "".join(path.read_text(encoding="utf-8").splitlines(keepends=True)[:40])
        if path.suffix in SPDX_SUFFIXES and SPDX_TAG not in head:
            return rel
    raise AssertionError("spdx.toml lists no checked file without an SPDX line to test against")


class CheckCopyrightTests(unittest.TestCase):
    """Test suite verifying check-copyright.sh enforces Copyright and SPDX."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work_dir = Path(self.tmp.name)

    def run_check(
        self, *files: Path | str, cwd: Path | None = None, today: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run scripts/ci/check-copyright.sh on the provided files.

        Verifies touched files satisfy copyright notice and SPDX tag requirements.
        """
        env = dict(os.environ)
        if today:
            env["LINT_EXCEPTIONS_TODAY"] = today
        return subprocess.run(  # noqa: S603 -- fixed bash executable and script argv
            [BASH, str(CHECK_SCRIPT), *(str(f) for f in files)],
            cwd=str(cwd or self.work_dir),
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=SCRIPT_TIMEOUT_S,
        )

    def test_bash_is_never_the_wsl_launcher(self) -> None:
        located = "D:/Tools/Git/bin/bash.exe"
        for found, windows, expected in (
            ("/usr/bin/bash", False, "/usr/bin/bash"),
            (None, False, "/bin/bash"),
            ("C:\\Windows\\System32\\bash.exe", True, located),
            ("C:\\Users\\u\\AppData\\Local\\Microsoft\\WindowsApps\\bash.exe", True, located),
            (None, True, located),
            ("D:\\Git\\usr\\bin\\bash.exe", True, "D:\\Git\\usr\\bin\\bash.exe"),
        ):
            with self.subTest(found=found, windows=windows):
                self.assertEqual(usable_bash(found, windows, located), expected)

    def test_git_bash_candidates_follow_the_git_installation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Git"
            git_exe = root / "cmd/git.exe"
            bash = root / "bin/bash.exe"
            git_exe.parent.mkdir(parents=True)
            bash.parent.mkdir(parents=True)
            git_exe.write_bytes(b"")
            bash.write_bytes(b"")
            candidates = git_bash_candidates(str(git_exe))
        self.assertIn(bash.resolve().as_posix(), candidates[:4])

    def test_usable_bash_needs_a_located_git_bash(self) -> None:
        self.assertEqual(usable_bash("C:\\Windows\\System32\\bash.exe", True, ""), "bash")
        self.assertEqual(usable_bash(None, True, ""), "bash")

    @unittest.skipIf(os.name == "nt", "Windows file names hold no carriage return")
    def test_a_carriage_return_inside_a_path_is_kept(self) -> None:
        file = self.work_dir / "mid\rdle.c"
        file.write_text("int x = 0;\n", encoding="utf-8")
        res = self.run_check(file)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("missing Copyright header", res.stderr)

    def test_a_trailing_carriage_return_reaches_the_filter_output(self) -> None:
        # The filter, not the shell, owns line endings: a final CR belongs to the path.
        result = subprocess.run(  # noqa: S603 -- fixed interpreter and script argv
            [
                sys.executable,
                str(ROOT / "scripts/ci/lint_exceptions.py"),
                "filter",
                "spdx",
                "--",
                "trailing.c\r",
            ],
            capture_output=True,
            check=False,
            timeout=SCRIPT_TIMEOUT_S,
        )
        self.assertEqual((result.returncode, result.stdout), (0, b"trailing.c\r\n"), result.stderr)

    def test_valid_c_file_passes(self) -> None:
        file = self.work_dir / "sample.c"
        file.write_text(
            f"/*\n * Copyright 2026 Lusoris\n * {SPDX_TAG} EUPL-1.2\n */\nint x = 0;\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")

    def test_valid_cpp_file_passes(self) -> None:
        file = self.work_dir / "sample.cpp"
        file.write_text(
            f"/*\n * Copyright 2016-2020 Netflix, Inc.\n * {SPDX_TAG} BSD-2-Clause-Patent\n */\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_valid_cuda_file_passes(self) -> None:
        file = self.work_dir / "sample.cu"
        file.write_text(
            f"// Copyright 2026 Lusoris\n// {SPDX_TAG} EUPL-1.2\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_valid_go_file_passes(self) -> None:
        file = self.work_dir / "sample.go"
        file.write_text(
            f"// {SPDX_TAG} EUPL-1.2\npackage main\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_valid_python_file_passes(self) -> None:
        file = self.work_dir / "sample.py"
        file.write_text(
            f"#!/usr/bin/env python3\n# {SPDX_TAG} EUPL-1.2\nimport sys\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_c_file_missing_copyright_fails(self) -> None:
        file = self.work_dir / "missing_copy.c"
        file.write_text(
            f"/*\n * {SPDX_TAG} EUPL-1.2\n */\nint x = 0;\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 1)
        self.assertIn("ADR-0105", res.stderr)
        self.assertIn("missing Copyright header", res.stderr)

    def test_c_file_missing_spdx_fails(self) -> None:
        file = self.work_dir / "missing_spdx.c"
        file.write_text(
            "/*\n * Copyright 2026 Lusoris\n */\nint x = 0;\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 1)
        self.assertIn("ADR-1250", res.stderr)
        self.assertIn(f"missing {SPDX_TAG[:-1]}", res.stderr)

    def test_python_file_missing_spdx_fails(self) -> None:
        file = self.work_dir / "missing_spdx.py"
        file.write_text(
            "import os\nprint('hello')\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 1)
        self.assertIn("ADR-1250", res.stderr)
        self.assertIn(f"missing {SPDX_TAG[:-1]}", res.stderr)

    def test_go_file_missing_spdx_fails(self) -> None:
        file = self.work_dir / "missing_spdx.go"
        file.write_text(
            "package main\nfunc main() {}\n",
            encoding="utf-8",
        )
        res = self.run_check(file)
        self.assertEqual(res.returncode, 1)
        self.assertIn("ADR-1250", res.stderr)
        self.assertIn(f"missing {SPDX_TAG[:-1]}", res.stderr)

    def test_header_in_every_adr_1250_language_passes(self) -> None:
        for name, comment in (
            ("k.hip", "//"),
            ("k.metal", "//"),
            ("k.mm", "//"),
            ("k.rs", "//"),
            ("k.sh", "#"),
            ("k.pyx", "#"),
        ):
            with self.subTest(name=name):
                file = self.work_dir / name
                file.write_text(
                    f"{comment} Copyright 2026 Lusoris\n{comment} {SPDX_TAG} EUPL-1.2\n",
                    encoding="utf-8",
                )
                res = self.run_check(file)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_missing_spdx_fails_in_every_adr_1250_language(self) -> None:
        # The hook once selected c, c++, cuda, go and python only: a headerless .hip, .metal,
        # .rs, .sh or .pyx passed unseen.
        for name in ("k.hip", "k.metal", "k.mm", "k.rs", "k.sh", "k.pyx"):
            with self.subTest(name=name):
                file = self.work_dir / name
                file.write_text("// Copyright 2026 Lusoris\nint x;\n", encoding="utf-8")
                res = self.run_check(file)
                self.assertEqual(res.returncode, 1)
                self.assertIn("ADR-1250", res.stderr)

    def test_hip_and_metal_missing_copyright_fail(self) -> None:
        for name in ("k.hip", "k.metal", "k.mm"):
            with self.subTest(name=name):
                file = self.work_dir / name
                file.write_text(f"// {SPDX_TAG} EUPL-1.2\n", encoding="utf-8")
                res = self.run_check(file)
                self.assertEqual(res.returncode, 1)
                self.assertIn("ADR-0105", res.stderr)

    def test_no_path_pattern_skips_a_headerless_file(self) -> None:
        # The script once skipped *generated*, *config.h.in, matlab and pelorus paths by name.
        for rel in (
            "core/src/interop/pelorus_test.c",
            "compat/python-vmaf/matlab/x/mex.c",
            "core/include/libvmaf/pelorus/x.h",
            "api/zz_generated_deepcopy.go",
        ):
            with self.subTest(rel=rel):
                file = self.work_dir / rel
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("int y = 1;\n", encoding="utf-8")
                res = self.run_check(file)
                self.assertEqual(res.returncode, 1, res.stderr)

    def test_declared_exception_holds_until_it_expires(self) -> None:
        spdx_exception = live_spdx_exception()
        self.assertEqual(self.run_check(spdx_exception, cwd=ROOT).returncode, 0)
        late = self.run_check(spdx_exception, cwd=ROOT, today="2099-01-01")
        self.assertEqual(late.returncode, 1)
        self.assertIn("ADR-1250", late.stderr)

    def test_declared_exception_is_per_rule(self) -> None:
        # The MEX sources are excepted from the copyright rule only: their SPDX line is read.
        mex = "compat/python-vmaf/matlab/strred/matlabPyrTools/MEX/corrDn.c"
        self.assertEqual(self.run_check(mex, cwd=ROOT).returncode, 0)
        late = self.run_check(mex, cwd=ROOT, today="2099-01-01")
        self.assertEqual(late.returncode, 1)
        self.assertIn("ADR-0105", late.stderr)
        self.assertNotIn("ADR-1250", late.stderr)

    def test_nonexistent_file_skipped(self) -> None:
        nonexistent = self.work_dir / "does_not_exist.c"
        res = self.run_check(nonexistent)
        self.assertEqual(res.returncode, 0)

    def test_spdx_in_first_40_lines_passes(self) -> None:
        file = self.work_dir / "late_header.py"
        lines = ["# comment line\n"] * 38 + [
            f"# {SPDX_TAG} EUPL-1.2\n",
            "import os\n",
        ]
        file.write_text("".join(lines), encoding="utf-8")
        res = self.run_check(file)
        self.assertEqual(res.returncode, 0)

    def test_spdx_beyond_40_lines_fails(self) -> None:
        file = self.work_dir / "too_late_header.py"
        lines = ["# comment line\n"] * 41 + [
            f"# {SPDX_TAG} EUPL-1.2\n",
            "import os\n",
        ]
        file.write_text("".join(lines), encoding="utf-8")
        res = self.run_check(file)
        self.assertEqual(res.returncode, 1)
        self.assertIn("ADR-1250", res.stderr)


if __name__ == "__main__":
    unittest.main()
