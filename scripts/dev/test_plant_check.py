#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary coverage for plant_check.py (HISS-15).

Each case builds a disposable git repository. The build stub copies the source file to the
object path, and stops copying after a set number of builds, which reproduces a build that
keeps a stale object. No compiler is needed.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import plant_check

from scripts.lib.safe_subprocess import run as run_command

GIT_TIMEOUT_S = 60
SOURCE = "value = 1\n" + "".join(f"filler {n}\n" for n in range(8)) + "tail = 0\n"
BUILD_STUB = """\
import pathlib, shutil, sys
src, obj, counter, limit = sys.argv[1:5]
count = pathlib.Path(counter)
done = int(count.read_text()) if count.exists() else 0
count.write_text(str(done + 1))
if done < int(limit):
    pathlib.Path(obj).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, obj)
"""
TEST_CODE = "import sys; sys.exit(1 if 'value = 2' in open(sys.argv[1]).read() else 0)"


class PlantCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.build = self.root / "build"
        self.repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.invalid",
        )
        fixture_environment = patch.dict(os.environ, env, clear=True)
        fixture_environment.start()
        self.addCleanup(fixture_environment.stop)
        self.git("init", "-q", "-b", "master")
        self.source.write_text(SOURCE, encoding="utf-8")
        self.git("add", "src.c")
        self.git("commit", "-q", "-m", "fixture")
        (self.root / "build_stub.py").write_text(BUILD_STUB, encoding="utf-8")

    @property
    def source(self) -> Path:
        return self.repo / "src.c"

    def git(self, *args: str) -> str:
        git = shutil.which("git")
        if git is None:
            self.fail("git is not on PATH")
        result = run_command(
            [git, "-C", str(self.repo), *args],
            allowed_executables=(git,),
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=GIT_TIMEOUT_S,
        )
        return str(result.stdout)

    def plant(self, old: str, new: str) -> Path:
        """A patch replacing `old` with `new` in src.c; the work tree stays clean."""
        self.source.write_text(SOURCE.replace(old, new), encoding="utf-8")
        path = self.root / "plant.patch"
        path.write_text(self.git("diff"), encoding="utf-8")
        self.git("checkout", "--", "src.c")
        return path

    def check(
        self,
        plant: Path,
        copies: int = 99,
        test: list[str] | None = None,
        obj: str = "obj.o",
        build: list[str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        """Run plant_check.main; the build stub copies the source for the first `copies` builds."""
        test_cmd = test or [sys.executable, "-c", TEST_CODE, str(self.build / "obj.o")]
        build_cmd = shlex.join(
            build
            or [
                sys.executable,
                str(self.root / "build_stub.py"),
                str(self.source),
                str(self.build / "obj.o"),
                str(self.root / "builds"),
                str(copies),
            ]
        )
        argv = [
            "--repo", str(self.repo),
            "--build-dir", str(self.build),
            "--object", obj,
            "--plant", str(plant),
            "--build-cmd", build_cmd,
            "--",
            *test_cmd,
        ]  # fmt: skip
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = plant_check.main(argv)
        return rc, json.loads(out.getvalue())

    def listed(self, value: object) -> list[object]:
        if not isinstance(value, list):
            self.fail(f"expected a list, got {value!r}")
        return value

    def mapping(self, value: object) -> dict[str, dict[str, object]]:
        if not isinstance(value, dict):
            self.fail(f"expected an object, got {value!r}")
        return value

    def builds(self) -> int:
        counter = self.root / "builds"
        return int(counter.read_text()) if counter.exists() else 0

    def assert_tree_clean(self) -> None:
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.source.read_text(encoding="utf-8"), SOURCE)

    def test_plant_caught_and_restore_rebuilt_is_proved(self) -> None:
        rc, report = self.check(self.plant("value = 1", "value = 2"))
        self.assertEqual((rc, report["verdict"], report["failures"]), (0, "proved", []))
        steps = self.mapping(report["steps"])
        self.assertEqual(steps["restore"]["hashes"], steps["clean"]["hashes"])
        self.assertNotEqual(steps["plant"]["hashes"], steps["clean"]["hashes"])
        self.assertEqual(self.builds(), 3)
        self.assert_tree_clean()

    def test_plant_the_test_misses_fails(self) -> None:
        rc, report = self.check(self.plant("filler 3", "filler three"))
        self.assertEqual(rc, 1)
        self.assertEqual(
            report["failures"], ["planted test passed: the test does not catch the plant"]
        )
        self.assert_tree_clean()

    def test_stale_restore_names_the_build(self) -> None:
        # The third build keeps the planted object, as ninja does after a restore with an old mtime.
        rc, report = self.check(self.plant("value = 1", "value = 2"), copies=2)
        self.assertEqual(rc, 1)
        failures = self.listed(report["failures"])
        self.assertEqual(failures[0], "restored build differs from the clean build: obj.o")
        self.assertIn("restored test failed (rc 1)", failures)
        self.assert_tree_clean()

    def test_plant_never_compiled_is_named(self) -> None:
        rc, report = self.check(self.plant("value = 1", "value = 2"), copies=1)
        self.assertEqual(rc, 1)
        failures = self.listed(report["failures"])
        self.assertEqual(failures[0], "plant not compiled into obj.o")
        self.assertIn("planted test passed: the test does not catch the plant", failures)
        self.assert_tree_clean()

    def test_dirty_file_under_the_patch_is_refused_before_any_build(self) -> None:
        plant = self.plant("value = 1", "value = 2")
        dirty = SOURCE.replace("tail = 0", "tail = 9")
        self.source.write_text(dirty, encoding="utf-8")
        rc, report = self.check(plant)
        self.assertEqual((rc, report["verdict"]), (2, "refused"))
        self.assertIn(
            "uncommitted changes in files the patch touches: src.c", str(report["reason"])
        )
        self.assertEqual(self.builds(), 0)
        self.assertEqual(self.source.read_text(encoding="utf-8"), dirty)

    def test_patch_that_does_not_apply_is_refused(self) -> None:
        plant = self.plant("value = 1", "value = 2")
        self.source.write_text(SOURCE.replace("value = 1", "value = 5"), encoding="utf-8")
        self.git("commit", "-q", "-am", "moved on")
        rc, report = self.check(plant)
        self.assertEqual((rc, report["verdict"]), (2, "refused"))
        self.assertIn("patch does not apply", str(report["reason"]))
        self.assertEqual(self.builds(), 0)

    def test_relative_test_program_resolves_against_the_work_tree(self) -> None:
        tester = self.root / "run_test.py"
        tester.write_text(
            f"#!{sys.executable}\n{TEST_CODE.replace('; ', chr(10))}\n", encoding="utf-8"
        )
        tester.chmod(0o755)
        rc, report = self.check(
            self.plant("value = 1", "value = 2"), test=["../run_test.py", str(self.build / "obj.o")]
        )
        self.assertEqual((rc, report["verdict"]), (0, "proved"))
        self.assert_tree_clean()

    def test_unknown_test_program_is_refused(self) -> None:
        rc, report = self.check(
            self.plant("value = 1", "value = 2"), test=["./no-such-test-program"]
        )
        self.assertEqual((rc, report["verdict"]), (2, "refused"))
        self.assertIn("command not found: ./no-such-test-program", str(report["reason"]))
        self.assertEqual(self.builds(), 0)

    def test_empty_object_path_is_refused_before_any_build(self) -> None:
        rc, report = self.check(self.plant("value = 1", "value = 2"), obj="")
        self.assertEqual((rc, report["verdict"]), (2, "refused"))
        self.assertIn("empty --object path", str(report["reason"]))
        self.assertEqual(self.builds(), 0)

    def test_gcc_lto_object_stops_after_the_clean_build(self) -> None:
        self.source.write_text(SOURCE + "section .gnu.lto_main\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "lto object")
        rc, report = self.check(self.plant("value = 1", "value = 2"))
        self.assertEqual((rc, report["verdict"]), (1, "failed"))
        self.assertEqual(
            self.listed(report["failures"]),
            [
                "object holds GCC LTO bytecode, which differs on every compile: obj.o "
                "(build without LTO, e.g. meson configure -Db_lto=false, or with -frandom-seed)"
            ],
        )
        self.assertEqual(self.builds(), 1)
        self.assertEqual(
            self.source.read_text(encoding="utf-8"), SOURCE + "section .gnu.lto_main\n"
        )

    def test_plant_that_stops_applying_after_the_clean_build_fails(self) -> None:
        plant = self.plant("value = 1", "value = 2")
        rewrite = (
            "import pathlib, shutil, sys; src, obj = map(pathlib.Path, sys.argv[1:3]); "
            "obj.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(src, obj); "
            "src.write_text(src.read_text().replace('value = 1', 'value = 7'))"
        )
        build = [sys.executable, "-c", rewrite, str(self.source), str(self.build / "obj.o")]
        rc, report = self.check(plant, build=build)
        self.assertEqual((rc, report["verdict"]), (1, "failed"))
        found = " ".join(str(item) for item in self.listed(report["failures"]))
        self.assertIn("plant did not apply after the clean build", found)
        self.assertEqual(list(self.mapping(report["steps"])), ["clean"])

    def test_test_output_over_the_capture_limit_still_restores(self) -> None:
        plant = self.plant("value = 1", "value = 2")
        loud = "import sys; sys.stdout.write('x' * (5 << 20)); " + TEST_CODE.removeprefix(
            "import sys; "
        )
        rc, report = self.check(plant, test=[sys.executable, "-c", loud, str(self.build / "obj.o")])
        self.assertEqual((rc, report["verdict"]), (0, "proved"))
        self.assertEqual(list(self.mapping(report["steps"])), ["clean", "plant", "restore"])
        self.assert_tree_clean()

    def test_dirty_non_ascii_file_under_the_patch_is_refused(self) -> None:
        cafe = self.repo / "caf\u00e9.c"
        cafe.write_text(SOURCE, encoding="utf-8")
        self.git("add", cafe.name)
        self.git("commit", "-q", "-m", "second file")
        cafe.write_text(SOURCE.replace("value = 1", "value = 2"), encoding="utf-8")
        plant = self.root / "cafe.patch"
        plant.write_text(self.git("diff"), encoding="utf-8")
        cafe.write_text(SOURCE.replace("tail = 0", "tail = 9"), encoding="utf-8")
        rc, report = self.check(plant)
        self.assertEqual((rc, report["verdict"]), (2, "refused"))
        self.assertIn("uncommitted changes", str(report["reason"]))
        self.assertEqual(self.builds(), 0)

    def test_rename_patch_is_refused_before_any_build(self) -> None:
        self.git("mv", "src.c", "moved.c")
        plant = self.root / "rename.patch"
        plant.write_text(self.git("diff", "--cached", "-M"), encoding="utf-8")
        self.git("reset", "-q", "--hard", "HEAD")
        self.source.write_text(SOURCE.replace("tail = 0", "tail = 9"), encoding="utf-8")
        rc, report = self.check(plant)
        self.assertEqual((rc, report["verdict"]), (2, "refused"))
        self.assertIn("renames or copies", str(report["reason"]))
        self.assertEqual(self.builds(), 0)

    def test_glob_characters_in_a_patched_name_match_only_that_file(self) -> None:
        starred, plain = self.repo / "f*.c", self.repo / "fa.c"
        starred.write_text(SOURCE, encoding="utf-8")
        plain.write_text(SOURCE, encoding="utf-8")
        self.git("--literal-pathspecs", "add", starred.name, plain.name)
        self.git("commit", "-q", "-m", "glob names")
        starred.write_text(SOURCE.replace("tail = 0", "tail = 1"), encoding="utf-8")
        plant = self.root / "starred.patch"
        plant.write_text(self.git("diff"), encoding="utf-8")
        self.git("checkout", "--", ".")
        plain.write_text(SOURCE.replace("tail = 0", "tail = 9"), encoding="utf-8")
        files = plant_check.patch_files(self.repo, plant)
        self.assertEqual(files, ["f*.c"])
        try:
            plant_check.refuse_dirty(self.repo, files)
        except plant_check.Refusal as error:
            self.fail(f"a dirty file the patch does not touch was matched as a glob: {error}")

    def test_fewer_than_three_steps_is_never_proved(self) -> None:
        clean = plant_check.Step("clean", build_rc=0, test_rc=0, hashes={"obj.o": "a"})
        found = plant_check.failures([clean], True)
        self.assertEqual(found, ["the check stopped before all three steps ran: clean"])

    def test_docs_example_builds_once_and_tests_its_own_build_dir(self) -> None:
        doc = Path(__file__).resolve().parents[2] / "docs/development/plant-check.md"
        text = doc.read_text(encoding="utf-8")
        start = text.index("python3 scripts/dev/plant_check.py")
        call = shlex.split(text[start : text.index("```", start)].replace("\\\n", " "))
        build_dir = call[call.index("--build-dir") + 1]
        program = call[call.index("--") + 1]
        self.assertTrue(
            program.startswith(f"./{build_dir}/"),
            f"the example tests {program}, which the {build_dir} build does not relink",
        )
        self.assertIn(f"ninja -C {build_dir}\n", text[:start], "the test program must exist first")

    def test_failing_clean_test_stops_before_the_plant(self) -> None:
        self.source.write_text(SOURCE.replace("value = 1", "value = 2"), encoding="utf-8")
        self.git("commit", "-q", "-am", "broken base")
        rc, report = self.check(self.plant("filler 3", "filler three"))
        self.assertEqual(rc, 1)
        self.assertEqual(report["failures"], ["clean test failed (rc 1)"])
        self.assertEqual(self.builds(), 1)
        self.assertEqual(self.git("status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
