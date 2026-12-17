#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The clang-tidy lanes are measured in the dev container (ADR-1471).

Three things can drift apart without anyone seeing it, and each one turns a
baseline into numbers no other machine reproduces:

* what a lane configures (``TIDY_RATCHET_SETUP_<lane>`` in the Makefile) and
  what the hosted ``Tidy Ratchet`` job configures for ``cpu``;
* the clang-tidy the container entry point installs and the one the hosted job
  installs;
* what ``scripts/dev/tidy-lane.sh`` sends into the container and brings back.

The host side of the entry point is driven here against a stand-in ``docker``,
so the cases run without the image.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MAKEFILE = ROOT / "Makefile"
SCRIPT = ROOT / "scripts/dev/tidy-lane.sh"
HIP_WRAPPER = ROOT / "scripts/ci/clang-tidy-hip.sh"
WORKFLOW = ROOT / ".github/workflows/lint-and-format.yml"
NIGHTLY = ROOT / ".github/workflows/nightly.yml"
CONTAINERFILE = ROOT / "dev/Containerfile"
CONTAINER_LANES = ("cpu", "clang", "cuda", "hip", "sycl", "arm64", "integrations", "rust")
LLVM_KEY_MIN_RETRIES = 6
LLVM_KEY_MIN_RETRY_DELAY_S = 10
APT_OPTIONS = "-o Acquire::Retries=30 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30"
RUST_TEST_VERSION = "1.99.0"

# The entry point is a bash script that drives docker and GNU tar: it runs on
# the Linux workstation that has the dev image. Elsewhere its cases are skipped
# and the configuration contract above still runs.
LINUX_ONLY = unittest.skipUnless(
    sys.platform.startswith("linux"),
    "scripts/dev/tidy-lane.sh needs bash, docker and GNU tar: the lanes run from a Linux host",
)
POSIX_ONLY = unittest.skipUnless(
    os.name == "posix", "the clang-tidy wrappers are POSIX shell scripts"
)

FAKE_DOCKER = """#!/bin/sh
# Stand-in for docker: records every call, keeps the tar stream of `cp -`.
printf '%s\\n' "$*" >>"$FAKE_DOCKER_DIR/calls"
case "$1" in
  image) exit "${FAKE_IMAGE_RC:-0}" ;;
  create) echo fakecid ;;
  cp)
    if [ "$2" = "-" ]; then
      cat >"$FAKE_DOCKER_DIR/source.tar"
    else
      cp "$FAKE_DOCKER_DIR"/out/* "$3" 2>/dev/null || exit 1
    fi
    ;;
  start) exit "${FAKE_START_RC:-0}" ;;
esac
exit 0
"""


def variable(name: str) -> list[str]:
    """The words of a Makefile variable, line continuations joined."""
    text = MAKEFILE.read_text(encoding="utf-8").replace("\\\n", " ")
    match = re.search(rf"^{re.escape(name)}\s*:?=(.*)$", text, re.MULTILINE)
    if match is None:
        raise AssertionError(f"{name} is not defined in the Makefile")
    return match.group(1).split()


def job_text(workflow: Path, job_id: str) -> str:
    """One job of a workflow file, line continuations joined."""
    text = workflow.read_text(encoding="utf-8")
    start = text.index(f"\n  {job_id}:\n")
    following = re.search(r"\n  [A-Za-z0-9_-]+:\n", text[start + 1 :])
    end = start + 1 + following.start() if following else len(text)
    return text[start:end].replace("\\\n", " ")


# The hosted jobs that measure the cpu lane: the required `Tidy Ratchet` and the
# nightly full scan.
HOSTED_CPU_JOBS = ((WORKFLOW, "clang-tidy-ratchet"), (NIGHTLY, "clang-tidy-full"))


class LaneConfiguration(unittest.TestCase):
    def test_hosted_cpu_jobs_run_the_makefile_lane(self) -> None:
        """T-TIDY-RATCHET-UNMEASURED-AS-CLEAN-2026-10-06: one definition of the cpu lane.

        A hosted job that repeated the lane's `meson setup` line still built
        another set of translation units: it left out the MATLAB MEX compile
        commands (TIDY_RATCHET_COMPDB_cpu) the container adds.
        """
        for workflow, job_id in HOSTED_CPU_JOBS:
            with self.subTest(job=job_id):
                job = job_text(workflow, job_id)
                self.assertRegex(job, r"make tidy-ratchet-build LANE=cpu ")
                self.assertRegex(job, r"make tidy-ratchet LANE=cpu ")
                self.assertNotIn("meson setup", job)
                self.assertNotIn("scripts/ci/tidy-ratchet.py --lane", job)
                self.assertNotIn("write-compile-commands.py", job)

    def test_hosted_cpu_jobs_install_the_containers_vpl(self) -> None:
        """The container has libvpl-dev, so its cpu build has the VPL translation units."""
        self.assertIn("libvpl-dev", CONTAINERFILE.read_text(encoding="utf-8"))
        for workflow, job_id in HOSTED_CPU_JOBS:
            with self.subTest(job=job_id):
                job = job_text(workflow, job_id)
                apt_list = re.search(r"\.github/apt/([a-zA-Z0-9_-]+\.txt)", job)
                if apt_list:
                    packages = (ROOT / ".github/apt" / apt_list.group(1)).read_text(
                        encoding="utf-8"
                    )
                    self.assertRegex(packages, r"(?m)^\s*libvpl-dev\s*$")
                else:
                    self.assertRegex(job, r"apt-get install -y [^\n]*\blibvpl-dev\b")

    def test_cpu_lane_adds_the_mex_compile_commands(self) -> None:
        self.assertIn("scripts/ci/gen-mex-compile-commands.py", variable("TIDY_RATCHET_COMPDB_cpu"))

    def test_cpu_measures_no_optional_runtime(self) -> None:
        """The hosted runner has no ONNX Runtime; the container does."""
        self.assertIn("-Denable_dnn=disabled", variable("TIDY_RATCHET_SETUP_cpu"))

    def test_gpu_lanes_turn_their_device_compiler_on(self) -> None:
        required = {
            "cuda": {"-Denable_cuda=true", "-Denable_nvcc=true"},
            "hip": {"-Denable_hip=true", "-Denable_hipcc=true"},
            "sycl": {"-Denable_sycl=true"},
        }
        for lane, flags in required.items():
            with self.subTest(lane=lane):
                options = set(variable(f"TIDY_RATCHET_SETUP_{lane}"))
                self.assertLessEqual(flags, options)
                self.assertIn("-Denable_dnn=enabled", options)

    def test_every_lane_configures_without_lto(self) -> None:
        for lane in CONTAINER_LANES:
            with self.subTest(lane=lane):
                self.assertIn("-Db_lto=false", variable(f"TIDY_RATCHET_SETUP_{lane}"))

    def test_arm64_cross_files_exist_and_name_the_containers_emulator(self) -> None:
        """Ubuntu 26.04 has `qemu-aarch64`; the first cross file names the static one."""
        setup = variable("TIDY_RATCHET_SETUP_arm64")
        files = [setup[i + 1] for i, word in enumerate(setup) if word == "--cross-file"]
        self.assertEqual(
            files,
            ["build-aux/aarch64-linux-gnu.ini", "build-aux/aarch64-linux-gnu-qemu-user.ini"],
        )
        override = (ROOT / files[1]).read_text(encoding="utf-8")
        self.assertIn("exe_wrapper = ['qemu-aarch64', '-L', '/usr/aarch64-linux-gnu']", override)
        self.assertIn("qemu-user", SCRIPT.read_text(encoding="utf-8"))

    def test_cpu_reads_the_embedded_mcp_server(self) -> None:
        """core/src/mcp and its tests are in no other lane's compile database."""
        options = variable("TIDY_RATCHET_SETUP_cpu")
        for flag in (
            "-Denable_mcp=true",
            "-Denable_mcp_sse=enabled",
            "-Denable_mcp_uds=true",
            "-Denable_mcp_stdio=true",
        ):
            self.assertIn(flag, options)

    def test_clang_lane_builds_the_fuzz_harnesses_and_measures_only_them(self) -> None:
        """libFuzzer needs clang; the gcc lanes cannot configure -Dfuzz=true."""
        self.assertEqual(
            variable("TIDY_RATCHET_COMPILERS_clang"), ["CC=clang-22", "CXX=clang++-22"]
        )
        self.assertIn("-Dfuzz=true", variable("TIDY_RATCHET_SETUP_clang"))
        self.assertEqual(
            variable("TIDY_RATCHET_EXTRA_clang"),
            ["--select", "core/test/fuzz/", "--select", "core/src/read_json_model.c"],
        )

    def test_metal_job_is_the_makefile_configuration(self) -> None:
        """The macOS lane has no container; its job repeats the Makefile line."""
        job = (ROOT / ".github/workflows/tidy-metal.yml").read_text(encoding="utf-8")
        job = job.replace("\\\n", " ")
        match = re.search(
            r'^\s*((?:[A-Z]+=\S+\s+)*)meson setup "\$TIDY_BUILD_DIR" core(.*)$', job, re.MULTILINE
        )
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group(1).split(), variable("TIDY_RATCHET_COMPILERS_metal"))
        self.assertEqual(
            sorted(match.group(2).split()), sorted(variable("TIDY_RATCHET_SETUP_metal"))
        )
        self.assertIn("llvm@22", job)
        self.assertTrue((ROOT / "scripts/ci/tidy-baseline-metal.json").is_file())

    def test_hip_lane_dispatches_kernels_to_the_rocm_clang_tidy(self) -> None:
        self.assertIn("$(CURDIR)/scripts/ci/clang-tidy-hip.sh", variable("TIDY_RATCHET_EXTRA_hip"))

    def test_container_and_hosted_job_install_the_same_clang_tidy(self) -> None:
        """Check that hosted CPU jobs install and select the container's clang-tidy major."""
        script = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^CLANG_TIDY_MAJOR=(\d+)$", script, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        for workflow, job_id in HOSTED_CPU_JOBS:
            with self.subTest(job=job_id):
                job = job_text(workflow, job_id)
                self.assertIn(f"sudo bash scripts/ci/install-llvm.sh {match.group(1)}", job)
                self.assertIn(f"CLANG_TIDY_BIN=/usr/bin/clang-tidy-{match.group(1)}", job)

    def test_make_targets_run_the_entry_point(self) -> None:
        text = MAKEFILE.read_text(encoding="utf-8")
        self.assertIn("tidy-lane:\n\tscripts/dev/tidy-lane.sh $(TIDY_LANE_ARGS) $(LANE)\n", text)
        self.assertIn(
            "tidy-lane-write:\n\tscripts/dev/tidy-lane.sh --write $(TIDY_LANE_ARGS) $(LANE)\n",
            text,
        )

    def test_a_baseline_exists_for_every_container_lane(self) -> None:
        for lane in CONTAINER_LANES:
            with self.subTest(lane=lane):
                self.assertTrue((ROOT / f"scripts/ci/tidy-baseline-{lane}.json").is_file())


@LINUX_ONLY
class HostSide(unittest.TestCase):
    """scripts/dev/tidy-lane.sh up to and after the container run."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        (self.repo / "scripts/dev").mkdir(parents=True)
        (self.repo / "scripts/ci").mkdir()
        shutil.copy(SCRIPT, self.repo / "scripts/dev/tidy-lane.sh")
        (self.repo / "Makefile").write_text("all:\n", encoding="utf-8")
        (self.repo / "scripts/ci/tidy-baseline-cpu.json").write_text("old\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        self._git("init", "--quiet")
        self._git("add", ".")
        self._git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "x",
        )
        self.docker_dir = self.tmp / "docker"
        (self.docker_dir / "bin").mkdir(parents=True)
        (self.docker_dir / "out").mkdir()
        fake = self.docker_dir / "bin/docker"
        fake.write_text(FAKE_DOCKER, encoding="utf-8")
        fake.chmod(0o755)
        self.out = self.tmp / "reports"

    def _git(self, *args: str) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        git = shutil.which("git")
        self.assertIsNotNone(git, "git is needed to build the fixture checkout")
        assert git is not None
        subprocess.run(  # noqa: S603 -- fixed Git commands in a disposable fixture
            [git, "-C", str(self.repo), *args], check=True, env=env, timeout=60
        )

    def _run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        environ = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environ.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            PATH=f"{self.docker_dir / 'bin'}{os.pathsep}{environ['PATH']}",
            FAKE_DOCKER_DIR=str(self.docker_dir),
            **env,
        )
        return subprocess.run(  # noqa: S603 -- the script under test, in its fixture
            [str(self.repo / "scripts/dev/tidy-lane.sh"), "--out", str(self.out), *args],
            capture_output=True,
            text=True,
            env=environ,
            check=False,
            timeout=120,
        )

    def _calls(self) -> list[str]:
        calls = self.docker_dir / "calls"
        return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []

    def _sent(self) -> list[str]:
        data = (self.docker_dir / "source.tar").read_bytes()
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            return sorted(archive.getnames())

    def test_checkout_goes_in_as_a_tar_and_nothing_is_mounted(self) -> None:
        (self.repo / "untracked.c").write_text("int a;\n", encoding="utf-8")
        (self.repo / "build").mkdir()
        (self.repo / "build/ignored.o").write_text("x", encoding="utf-8")
        result = self._run("--jobs", "3", "cpu")
        self.assertEqual(result.returncode, 0, result.stderr)
        create = next(call for call in self._calls() if call.startswith("create "))
        self.assertIn("--cpus 3", create)
        self.assertIn("--user 0:0", create)
        self.assertNotIn(" -v ", create)
        self.assertNotIn("--mount", create)
        self.assertTrue(
            create.endswith(
                "vmaf-dev-mcp:local /tmp/vmafx-tidy/src/scripts/dev/tidy-lane.sh "
                "--in-container --jobs 3 cpu"
            ),
            create,
        )
        sent = self._sent()
        self.assertIn("vmafx-tidy/src/Makefile", sent)
        self.assertIn("vmafx-tidy/src/scripts/dev/tidy-lane.sh", sent)
        self.assertIn("vmafx-tidy/src/untracked.c", sent)  # not yet added, not ignored
        self.assertFalse([name for name in sent if "ignored.o" in name or ".git/" in name])
        self.assertEqual(self._calls()[-1], "rm -f fakecid")

    def test_all_runs_the_seven_container_lanes(self) -> None:
        self.assertEqual(self._run("all").returncode, 0)
        create = next(call for call in self._calls() if call.startswith("create "))
        self.assertTrue(
            create.endswith(
                "--in-container --jobs 8 cpu clang cuda hip sycl arm64 integrations rust"
            ),
            create,
        )

    def test_ratchet_exit_code_is_the_scripts(self) -> None:
        result = self._run("cuda", FAKE_START_RC="3")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self._calls()[-1], "rm -f fakecid")

    def test_write_brings_the_baseline_back(self) -> None:
        (self.docker_dir / "out/tidy-baseline-cpu.json").write_text("new\n", encoding="utf-8")
        (self.docker_dir / "out/tidy-ratchet-cpu.json").write_text("{}\n", encoding="utf-8")
        result = self._run("--write", "cpu")
        self.assertEqual(result.returncode, 0, result.stderr)
        baseline = self.repo / "scripts/ci/tidy-baseline-cpu.json"
        self.assertEqual(baseline.read_text(encoding="utf-8"), "new\n")
        self.assertTrue((self.out / "tidy-ratchet-cpu.json").is_file())
        create = next(call for call in self._calls() if call.startswith("create "))
        self.assertTrue(create.endswith("--in-container --jobs 8 --write cpu"), create)

    def test_write_never_copies_a_stale_baseline_from_the_report_directory(self) -> None:
        """A baseline left in the shared report directory by an earlier run is not this run's."""
        self.out.mkdir()
        (self.out / "tidy-baseline-cpu.json").write_text("stale\n", encoding="utf-8")
        (self.docker_dir / "out/tidy-ratchet-cpu.json").write_text("{}\n", encoding="utf-8")
        result = self._run("--write", "cpu")
        baseline = self.repo / "scripts/ci/tidy-baseline-cpu.json"
        self.assertEqual(baseline.read_text(encoding="utf-8"), "old\n")
        self.assertNotEqual(result.returncode, 0, "a write that produced no baseline must fail")
        self.assertIn("produced no baseline for cpu", result.stderr)

    def test_a_fresh_baseline_wins_over_a_stale_one(self) -> None:
        self.out.mkdir()
        (self.out / "tidy-baseline-cpu.json").write_text("stale\n", encoding="utf-8")
        (self.docker_dir / "out/tidy-baseline-cpu.json").write_text("new\n", encoding="utf-8")
        result = self._run("--write", "cpu")
        self.assertEqual(result.returncode, 0, result.stderr)
        baseline = self.repo / "scripts/ci/tidy-baseline-cpu.json"
        self.assertEqual(baseline.read_text(encoding="utf-8"), "new\n")

    def test_only_reaches_the_ratchet_for_a_scoped_measurement(self) -> None:
        (self.repo / "core/src").mkdir(parents=True)
        (self.repo / "core/src/a.c").write_text("int a;\n", encoding="utf-8")
        (self.docker_dir / "out/tidy-baseline-hip.json").write_text("new\n", encoding="utf-8")
        result = self._run("--write", "--only", "core/src/a.c", "--only", "Makefile", "hip")
        self.assertEqual(result.returncode, 0, result.stderr)
        create = next(call for call in self._calls() if call.startswith("create "))
        self.assertTrue(
            create.endswith("--jobs 8 --write --only core/src/a.c --only Makefile hip"), create
        )

    def test_only_rejects_paths_outside_the_checkout(self) -> None:
        for path in ("/etc/passwd", "../x.c", "missing.c", "a b.c"):
            with self.subTest(path=path):
                self.assertEqual(self._run("--only", path, "cpu").returncode, 5)
        self.assertEqual(self._calls(), [])

    def test_a_check_never_touches_the_baseline(self) -> None:
        (self.docker_dir / "out/tidy-baseline-cpu.json").write_text("new\n", encoding="utf-8")
        self.assertEqual(self._run("cpu").returncode, 0)
        baseline = self.repo / "scripts/ci/tidy-baseline-cpu.json"
        self.assertEqual(baseline.read_text(encoding="utf-8"), "old\n")

    def test_a_tracked_file_deleted_in_the_working_tree_is_skipped(self) -> None:
        (self.repo / "Makefile").unlink()
        result = self._run("cpu")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("vmafx-tidy/src/Makefile", self._sent())

    def test_unknown_lane_and_bad_arguments_are_usage_errors(self) -> None:
        for args in (("metal",), (), ("--jobs", "0", "cpu"), ("--jobs", "x", "cpu"), ("--bogus",)):
            with self.subTest(args=args):
                result = self._run(*args)
                self.assertEqual(result.returncode, 5, result.stderr)
        self.assertEqual(self._calls(), [])  # docker was never reached

    def test_missing_image_is_reported_before_anything_is_created(self) -> None:
        result = self._run("cpu", FAKE_IMAGE_RC="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("image 'vmaf-dev-mcp:local' not found", result.stderr)
        self.assertFalse([call for call in self._calls() if call.startswith("create")])


FAKE_MAKE = """#!/bin/sh
# Stand-in for make: records its arguments, fails the way make reports a
# failing recipe (exit 2 and an "Error N" line) when the test asks for it.
printf '%s\\n' "$*" >>"$FAKE_MAKE_CALLS"
lane=""
for arg in "$@"; do
  case "$arg" in LANE=*) lane="${arg#LANE=}" ;; esac
done
case "$1" in
  tidy-ratchet-build) code="${FAKE_BUILD_RC:-0}" ;;
  *) code="$(printenv "FAKE_RATCHET_RC_$lane")" || code=0 ;;
esac
[ "${code:-0}" -eq 0 ] && exit 0
printf 'make: *** [Makefile:1: %s] Error %s\\n' "$1" "$code"
exit 2
"""


FAKE_APT = """#!/bin/sh
set -eu
printf "%s\\n" "$*" >>"$FAKE_APT_LOG"
operation=""
sourcelist=""
sourceparts=""
error_on_any=0
for arg in "$@"; do
  case "$arg" in
    update|install) operation="$arg" ;;
    Dir::Etc::sourcelist=*) sourcelist="${arg#*=}" ;;
    Dir::Etc::sourceparts=*) sourceparts="${arg#*=}" ;;
    --error-on=any) error_on_any=1 ;;
  esac
done
case "$operation" in
  install)
    if [ -f "${FAKE_APT_FAIL_INSTALL_ONCE:-}" ]; then
      rm -- "$FAKE_APT_FAIL_INSTALL_ONCE"
      exit 100
    fi
    while [ "$1" != install ]; do shift; done
    shift
    for arg in "$@"; do
      case "$arg" in
        clang*|libclang-rt*)
          if [ ! -f "$FAKE_APT_LLVM_READ" ]; then
            printf "E: Unable to locate package %s\\n" "$arg" >&2
            exit 100
          fi
          ;;
      esac
    done
    for arg in "$@"; do
      case "$arg" in
        -*) ;;
        *) printf "%s\\n" "$arg" >>"$FAKE_APT_INSTALLED" ;;
      esac
    done
    exit 0
    ;;
  update)
    if [ -f "${FAKE_APT_FAIL_UPDATE_ONCE:-}" ] &&
      [ "$(cat -- "$FAKE_APT_FAIL_UPDATE_ONCE")" = "$sourcelist" ]; then
      rm -- "$FAKE_APT_FAIL_UPDATE_ONCE"
      printf "E: Failed to fetch %s\\n" "$sourcelist" >&2
      exit 100
    fi
    ;;
  *) exit 2 ;;
esac
if [ -n "$sourcelist" ] && [ "$sourceparts" = - ]; then
  if [ ! -f "$sourcelist" ]; then
    printf "W: Could not read source list %s\\n" "$sourcelist" >&2
    exit 0
  fi
  set -- "$sourcelist"
else
  set -- "$FAKE_APT_ETC"/sources.list.d/* "$FAKE_APT_ETC"/sources.list
fi
for source in "$@"; do
  [ -f "$source" ] && [ -s "$source" ] || continue
  # A non-transient BROKEN fetch always fails. A TRANSIENT fetch needs strict update mode.
  if grep -qw BROKEN "$source"; then
    printf "E: Failed to fetch %s\\n" "$source" >&2
    exit 100
  else
    status=$?
    [ "$status" -eq 1 ] || exit "$status"
  fi
  if grep -qw TRANSIENT "$source"; then
    if [ "$error_on_any" -eq 1 ]; then
      printf "E: Failed to fetch %s\\n" "$source" >&2
      exit 100
    fi
    printf "W: Failed to fetch %s\\n" "$source" >&2
    printf "W: Some index files failed to download. They have been ignored, or old ones used instead.\\n" >&2
    exit 0
  else
    status=$?
    [ "$status" -eq 1 ] || exit "$status"
  fi
  if [ "${source##*/}" = llvm-tidy.list ]; then
    : >"$FAKE_APT_LLVM_READ"
  fi
done
"""

FAKE_CURL = """#!/bin/sh
printf "%s\\n" "$*" >>"$FAKE_CURL_LOG" || exit 1
for arg in "$@"; do
  if [ "$arg" = "$FAKE_APT_ETC/trusted.gpg.d/apt.llvm.org.asc" ]; then
    printf "fixture key\\n" >"$arg"
    exit $?
  fi
done
printf "curl fixture refused to write outside its APT directory\\n" >&2
exit 1
"""


@LINUX_ONLY
class ContainerSide(unittest.TestCase):
    """scripts/dev/tidy-lane.sh --in-container against a stand-in make and clang-tidy."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.work = self.tmp / "work"
        baselines = self.work / "src/scripts/ci"
        baselines.mkdir(parents=True)
        for lane in ("cpu", "cuda"):
            (baselines / f"tidy-baseline-{lane}.json").write_text(
                '{\n  "clang_tidy_version": "22.1.8",\n  "tus": 1\n}\n', encoding="utf-8"
            )
        (self.tmp / "bin").mkdir()
        make = self.tmp / "bin/make"
        make.write_text(FAKE_MAKE, encoding="utf-8")
        make.chmod(0o755)
        self.calls = self.tmp / "make-calls"
        self.apt_etc = self.tmp / "apt"
        self.source_parts = self.apt_etc / "sources.list.d"
        self.source_parts.mkdir(parents=True)
        (self.apt_etc / "trusted.gpg.d").mkdir()
        self.ubuntu = self.source_parts / "ubuntu.sources"
        self.ubuntu.write_text("Types: deb\n", encoding="utf-8")
        self.llvm = self.source_parts / "llvm-tidy.list"
        self.apt_log = self.tmp / "apt.log"
        self.apt_installed = self.tmp / "apt-installed"
        self.curl_log = self.tmp / "curl.log"
        self._write_stub("apt-get", FAKE_APT)
        self._stub("pkg-config", 0)

    def _write_stub(self, name: str, script: str) -> None:
        """Install an executable stand-in on the fixture PATH."""
        stub = self.tmp / "bin" / name
        stub.write_text(script, encoding="utf-8")
        stub.chmod(0o755)

    def _stub(self, name: str, code: int) -> None:
        self._write_stub(name, f"#!/bin/sh\nexit {code}\n")

    def _apt_calls(self) -> list[str]:
        """Return APT invocations in the order they ran."""
        return (
            self.apt_log.read_text(encoding="utf-8").splitlines() if self.apt_log.exists() else []
        )

    def _assert_apt_refreshes(
        self, *sources: Path, package: str, additional_packages: tuple[str, ...] = ()
    ) -> None:
        """Check refresh scope, list retention and installation order."""
        self.assertEqual(
            self._apt_calls(),
            [
                f"{APT_OPTIONS} --error-on=any -o Dir::Etc::sourcelist={source} "
                "-o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 update -qq"
                for source in sources
            ]
            + [
                f"{APT_OPTIONS} install -y -qq --no-install-recommends {packages}"
                for packages in (package, *additional_packages)
            ],
        )

    def test_a_zimg_install_that_leaves_no_package_stops_the_lane(self) -> None:
        self._stub("pkg-config", 1)
        self._stub("apt-get", 0)
        result = self._run("cpu")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("zimg's development files did not install", result.stdout + result.stderr)

    def test_zimg_refresh_ignores_broken_cuda_source(self) -> None:
        """The zimg installation needs only the distribution archive."""
        (self.source_parts / "cuda.list").write_text("BROKEN\n", encoding="utf-8")
        self._write_stub(
            "pkg-config", '#!/bin/sh\ngrep -qx libzimg-dev "$FAKE_APT_INSTALLED" 2>/dev/null\n'
        )
        result = self._run("cpu")
        apt_calls = self._apt_calls()
        updates = [call for call in apt_calls if "update" in call.split()]
        for update in updates:
            self.assertRegex(update, r"(?:^| )-o Dir::Etc::sourceparts=-(?: |$)")
            self.assertRegex(update, r"(?:^| )-o Dir::Etc::sourcelist=\S+")
            self.assertNotIn("cuda.list", update)
        self.assertNotIn("cuda.list", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            apt_calls[-1:],
            [f"{APT_OPTIONS} install -y -qq --no-install-recommends libzimg-dev"],
        )
        self._assert_apt_refreshes(self.ubuntu, package="libzimg-dev")

    def test_clang_tidy_refresh_ignores_broken_cuda_source(self) -> None:
        """Installing clang-tidy refreshes LLVM first, then its dependencies."""
        (self.source_parts / "cuda.list").write_text("BROKEN\n", encoding="utf-8")
        self._write_stub("curl", FAKE_CURL)
        self._stub("sha256sum", 0)
        result = self._run("cpu", install_tidy=True)
        apt_calls = self._apt_calls()
        updates = [call for call in apt_calls if "update" in call.split()]
        for update in updates:
            self.assertRegex(update, r"(?:^| )-o Dir::Etc::sourceparts=-(?: |$)")
            self.assertRegex(update, r"(?:^| )-o Dir::Etc::sourcelist=\S+")
            self.assertNotIn("cuda.list", update)
        self.assertNotIn("cuda.list", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            apt_calls[-1:],
            [f"{APT_OPTIONS} install -y -qq --no-install-recommends clang-tidy-22"],
        )
        self._assert_apt_refreshes(self.llvm, self.ubuntu, package="clang-tidy-22")

    def test_clang_tidy_refresh_ignores_transient_cuda_source(self) -> None:
        """A transient failure outside the selected lists cannot stop setup."""
        (self.source_parts / "cuda.list").write_text("TRANSIENT\n", encoding="utf-8")
        self._write_stub("curl", FAKE_CURL)
        self._stub("sha256sum", 0)
        result = self._run("cpu", install_tidy=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("cuda.list", result.stdout + result.stderr)
        self._assert_apt_refreshes(self.llvm, self.ubuntu, package="clang-tidy-22")

    def _stub_clang_compiler_setup(self) -> None:
        """Supply clang and the LLVM key tools, with libFuzzer absent until install."""
        self._stub("clang-22", 0)
        self._write_stub(
            "ls", '#!/bin/sh\ngrep -qx libclang-rt-22-dev "$FAKE_APT_INSTALLED" 2>/dev/null\n'
        )
        self._write_stub("curl", FAKE_CURL)
        self._stub("sha256sum", 0)

    def _assert_shared_llvm_setup(self) -> None:
        """Verify both installs share the key download and the two scoped refreshes."""
        self._stub_clang_compiler_setup()
        result = self._run("clang", install_tidy=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        downloads = self.curl_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(downloads), 1, "expected one LLVM key download")
        self._assert_apt_refreshes(
            self.llvm,
            self.ubuntu,
            package="clang-tidy-22",
            additional_packages=("clang-22 libclang-rt-22-dev",),
        )

    def test_clang_lane_reuses_clang_tidy_llvm_setup(self) -> None:
        """Installing clang-tidy and the compiler uses a single LLVM setup."""
        self._assert_shared_llvm_setup()

    def test_clang_lane_ignores_stale_llvm_apt_ready_marker(self) -> None:
        """A leftover marker cannot skip LLVM setup on a new run."""
        (self.work / "llvm-apt-ready").touch()
        self._assert_shared_llvm_setup()

    def test_clang_lanes_reuse_llvm_setup_after_failed_install(self) -> None:
        """With clang-tidy preinstalled, a second clang lane reuses both refreshes."""
        self._stub_clang_compiler_setup()
        fail_once = self.tmp / "apt-fail-install-once"
        fail_once.touch()
        result = self._run("clang", "clang", FAKE_APT_FAIL_INSTALL_ONCE=str(fail_once))
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        lane_exits = re.findall(r"^== tidy lane clang: exit (\d+)$", result.stdout, re.M)
        self.assertEqual(lane_exits, ["4", "0"], result.stdout)
        downloads = self.curl_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(downloads), 1, "expected one LLVM key download across clang lanes")
        packages = "clang-22 libclang-rt-22-dev"
        self._assert_apt_refreshes(
            self.llvm, self.ubuntu, package=packages, additional_packages=(packages,)
        )

    def test_clang_lanes_repeat_llvm_setup_after_failed_distribution_refresh(self) -> None:
        """Retry both lists before installing after an incomplete LLVM setup."""
        self._stub_clang_compiler_setup()
        fail_once = self.tmp / "apt-fail-update-once"
        fail_once.write_text(f"{self.ubuntu}\n", encoding="utf-8")
        result = self._run("clang", "clang", FAKE_APT_FAIL_UPDATE_ONCE=str(fail_once))
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 4, output)
        self.assertIn(
            f"the distribution archive package list refresh failed ({self.ubuntu})", output
        )
        lane_exits = re.findall(r"^== tidy lane clang: exit (\d+)$", result.stdout, re.M)
        self.assertEqual(lane_exits, ["4", "0"], result.stdout)
        downloads = self.curl_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(downloads), 2, "expected a new LLVM key download after refresh failed")
        self._assert_apt_refreshes(
            self.llvm, self.ubuntu, self.llvm, self.ubuntu, package="clang-22 libclang-rt-22-dev"
        )

    def _run_with_llvm_list_contents(self, content: str) -> subprocess.CompletedProcess[str]:
        """Run clang with a fixture override for the LLVM list contents."""
        bash_env = self.tmp / "llvm-list-write"
        bash_env.write_text(
            "printf() {\n"
            '  case "$1" in\n'
            "    'deb [signed-by='*) builtin printf '%s' \"$FAKE_LLVM_LIST_CONTENT\" ;;\n"
            '    *) builtin printf "$@" ;;\n'
            "  esac\n"
            "}\n",
            encoding="utf-8",
        )
        return self._run("clang", BASH_ENV=str(bash_env), FAKE_LLVM_LIST_CONTENT=content)

    def test_clang_lane_writes_its_own_list_with_clang_tidy_preinstalled(self) -> None:
        """A missing libFuzzer runtime requires LLVM even with clang-tidy installed."""
        self._stub_clang_compiler_setup()
        self.assertFalse(self.llvm.exists())
        result = self._run("clang")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("https://apt.llvm.org/", self.llvm.read_text(encoding="utf-8"))
        self._assert_apt_refreshes(self.llvm, self.ubuntu, package="clang-22 libclang-rt-22-dev")

    def test_clang_compiler_refuses_a_broken_llvm_list(self) -> None:
        """A preinstalled clang-tidy still leaves LLVM necessary for the compiler."""
        self._stub_clang_compiler_setup()
        result = self._run_with_llvm_list_contents("BROKEN\n")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(f"apt.llvm.org package list refresh failed ({self.llvm})", output)
        (refresh,) = self._apt_calls()
        self.assertIn(" update ", refresh)

    def test_clang_compiler_refuses_a_transient_llvm_failure(self) -> None:
        """A transient LLVM fetch failure must stop setup before any install."""
        self._stub_clang_compiler_setup()
        result = self._run_with_llvm_list_contents("TRANSIENT\n")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(f"apt.llvm.org package list refresh failed ({self.llvm})", output)
        (refresh,) = self._apt_calls()
        self.assertIn(" update ", refresh)

    def _run_rust_install(
        self, rustup_body: str, *, production_bounds: bool = False, **env: str
    ) -> subprocess.CompletedProcess[str]:
        """Run the extracted Rust setup with production or one-second bounds."""
        (self.work / "src/build-config.env").write_text(
            f'RUST_VERSION="{RUST_TEST_VERSION}"\n', encoding="utf-8"
        )
        self._write_stub("rustup", f"#!/bin/sh\n{rustup_body}\n")
        for tool in ("cargo", "rustc"):
            self._write_stub(
                tool,
                '#!/bin/sh\n[ -f "$FAKE_RUST_INSTALLED" ] || exit 1\n'
                f'echo "{tool} {RUST_TEST_VERSION} (fixture)"\n',
            )
        script_text = SCRIPT.read_text(encoding="utf-8")
        functions = "\n".join(
            _extract_shell_function(script_text, name)
            for name in (
                "die",
                "pinned_rust_version",
                "have_rust_toolchain",
                "ensure_rust_toolchain",
            )
        )
        bounds = []
        for name in ("RUST_INSTALL_TIMEOUT_S", "RUST_INSTALL_KILL_AFTER_S"):
            if production_bounds:
                assignments = re.findall(rf"^{name}=.*$", script_text, re.M)
                self.assertEqual(len(assignments), 1, f"expected one line starting with {name}=")
                bounds.extend(assignments)
            else:
                bounds.append(f"{name}=1")
        harness = "\n".join(("set -euo pipefail", *bounds, functions, "ensure_rust_toolchain"))
        bash = shutil.which("bash", path=os.defpath)
        assert bash is not None, "bash is required for the Linux tidy lane"
        return subprocess.run(  # noqa: S603  # nosec B603 -- fixed bash harness, no shell
            [bash, "-c", harness],
            capture_output=True,
            text=True,
            env={
                "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.defpath}",
                "WORK": str(self.work),
                "RUST_PREFIX": str(self.tmp / "rust"),
                "FAKE_RUST_INSTALLED": str(self.tmp / "rust-installed"),
                **env,
            },
            check=False,
            timeout=15,
        )

    def test_rust_install_uses_production_timeout_bounds(self) -> None:
        """Pin the deadline, kill grace period and argument order passed to timeout."""
        timeout_log = self.tmp / "timeout.log"
        self._write_stub(
            "timeout",
            '#!/bin/sh\nset -eu\nprintf "%s\\n" "$@" >>"$FAKE_TIMEOUT_LOG"\n'
            ': >"$FAKE_RUST_INSTALLED"\nexit 0\n',
        )
        result = self._run_rust_install(
            "exit 0", production_bounds=True, FAKE_TIMEOUT_LOG=str(timeout_log)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            timeout_log.read_text(encoding="utf-8").splitlines(),
            [
                "--kill-after=5s",
                "900s",
                "rustup",
                "toolchain",
                "install",
                RUST_TEST_VERSION,
                "--profile",
                "minimal",
            ],
        )

    def test_rust_install_times_out_with_version_and_bound(self) -> None:
        """Stop a slow rustup and include both the pinned version and time limit."""
        result = self._run_rust_install('sleep 5\n: >"$FAKE_RUST_INSTALLED"')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            f"the Rust {RUST_TEST_VERSION} toolchain did not install within 1s", result.stderr
        )
        self.assertFalse((self.tmp / "rust-installed").exists())

    def test_rust_install_reports_forced_kill_with_version_and_bound(self) -> None:
        """A rustup that ignores TERM is killed and both time bounds are reported."""
        result = self._run_rust_install("trap '' TERM\nsleep 30\n: >\"$FAKE_RUST_INSTALLED\"")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("rustup was killed", result.stderr)
        self.assertIn(
            f"the Rust {RUST_TEST_VERSION} toolchain did not install: timeout exited 137 "
            "after a KILL (TERM at 1s, KILL 1s later, or a KILL from outside the lane)",
            result.stderr,
        )
        self.assertFalse((self.tmp / "rust-installed").exists())

    def test_rust_install_failure_keeps_versioned_diagnostic(self) -> None:
        """Report an ordinary rustup failure with the pinned version."""
        result = self._run_rust_install("exit 1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            result.stderr, f"tidy-lane: the Rust {RUST_TEST_VERSION} toolchain did not install\n"
        )

    def test_rust_install_accepts_matching_tools(self) -> None:
        """Accept cargo and rustc at the pinned version after rustup succeeds."""
        result = self._run_rust_install(
            f'[ "$*" = "toolchain install {RUST_TEST_VERSION} --profile minimal" ] || exit 1\n'
            ': >"$FAKE_RUST_INSTALLED"'
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.tmp / "rust-installed").exists())

    def test_clang_compiler_refuses_an_empty_llvm_list(self) -> None:
        """An empty LLVM list stops the compiler install before APT runs."""
        self._stub_clang_compiler_setup()
        self.llvm.touch()
        result = self._run_with_llvm_list_contents("")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(f"apt.llvm.org package list {self.llvm} is missing or empty", output)
        self.assertEqual(self._apt_calls(), [])

    def test_clang_compiler_refuses_when_the_codename_read_fails(self) -> None:
        """A failed os-release read stops setup in the conditional build subshell."""
        self._stub_clang_compiler_setup()
        bash_env = self.tmp / "fail-os-release-read"
        bash_env.write_text("function . { return 1; }\n", encoding="utf-8")
        result = self._run("clang", BASH_ENV=str(bash_env))
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("could not read the distribution codename", output)
        self.assertFalse(self.llvm.exists())
        self.assertEqual(self._apt_calls(), [])

    def test_zimg_refuses_a_broken_distribution_list(self) -> None:
        """A failure in the selected distribution archive prevents installation."""
        self.ubuntu.write_text("BROKEN\n", encoding="utf-8")
        self._stub("pkg-config", 1)
        result = self._run("cpu")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(
            f"the distribution archive package list refresh failed ({self.ubuntu})", output
        )
        (refresh,) = self._apt_calls()
        self.assertIn(" update ", refresh)

    def _assert_missing_distribution_list_refused(self) -> None:
        """Check that an unrelated source cannot supply the distribution."""
        self.ubuntu.unlink()
        (self.source_parts / "cuda.list").write_text(
            "deb https://example.invalid/ stable main\n", encoding="utf-8"
        )
        self._assert_no_distribution_install()

    def _assert_no_distribution_install(self) -> None:
        """Check all candidate paths appear in the refusal before any APT call."""
        self._stub("pkg-config", 1)
        result = self._run("cpu")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("no distribution archive package list found", output)
        for path in (
            self.ubuntu,
            self.source_parts / "debian.sources",
            self.apt_etc / "sources.list",
        ):
            self.assertIn(str(path), output)
        self.assertEqual(self._apt_calls(), [])

    def test_zimg_refuses_missing_distribution_list(self) -> None:
        """The lane names the three expected lists when none exists."""
        self._assert_missing_distribution_list_refused()

    def test_zimg_refuses_empty_legacy_distribution_list(self) -> None:
        """An empty sources.list cannot stand in for the distribution archive."""
        (self.apt_etc / "sources.list").touch()
        self._assert_missing_distribution_list_refused()

    def test_zimg_refuses_empty_deb822_distribution_list(self) -> None:
        """Neither distribution's empty deb822 list can supply the archive."""
        self.ubuntu.unlink()
        for source in (self.ubuntu, self.source_parts / "debian.sources"):
            with self.subTest(source=source.name):
                source.touch()
                try:
                    self._assert_no_distribution_install()
                finally:
                    source.unlink()

    def _run(
        self, *args: str, tidy: str = "22.1.8", install_tidy: bool = False, **env: str
    ) -> subprocess.CompletedProcess[str]:
        clang_tidy = self.tmp / "clang-tidy"
        tidy_before_install = ""
        if install_tidy:
            tidy_before_install = (
                'if ! grep -qx clang-tidy-22 "$FAKE_APT_INSTALLED" 2>/dev/null; then\n'
                '  echo "Ubuntu LLVM version 21.1.0"\n'
                "  exit 0\n"
                "fi\n"
            )
        clang_tidy.write_text(
            f'#!/bin/sh\n{tidy_before_install}echo "Ubuntu LLVM version {tidy}"\n', encoding="utf-8"
        )
        clang_tidy.chmod(0o755)
        environ = dict(os.environ)
        environ.update(
            PATH=f"{self.tmp / 'bin'}{os.pathsep}{environ['PATH']}",
            TIDY_LANE_WORK=str(self.work),
            TIDY_LANE_CLANG_TIDY=str(clang_tidy),
            FAKE_MAKE_CALLS=str(self.calls),
            VERSION_CODENAME="resolute",
            TIDY_LANE_APT_ETC=str(self.apt_etc),
            FAKE_APT_ETC=str(self.apt_etc),
            FAKE_APT_LOG=str(self.apt_log),
            FAKE_APT_INSTALLED=str(self.apt_installed),
            FAKE_APT_LLVM_READ=str(self.apt_installed.with_name("apt-llvm-read")),
            FAKE_CURL_LOG=str(self.curl_log),
            **env,
        )
        return subprocess.run(  # noqa: S603 -- the script under test, fixed path
            [str(SCRIPT), "--in-container", "--jobs", "2", *args],
            capture_output=True,
            text=True,
            env=environ,
            check=False,
            timeout=120,
        )

    def _calls(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []

    def test_a_lane_is_built_then_measured_with_the_lane_clang_tidy(self) -> None:
        result = self._run("cpu")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        build, ratchet = self._calls()
        self.assertTrue(build.startswith("tidy-ratchet-build LANE=cpu "), build)
        self.assertIn(f"TIDY_RATCHET_BUILD_DIR={self.work}/build-cpu", build)
        self.assertIn("TIDY_RATCHET_JOBS=2", build)
        self.assertTrue(ratchet.startswith("tidy-ratchet LANE=cpu "), ratchet)
        self.assertIn(f"CLANG_TIDY_BIN={self.tmp}/clang-tidy", ratchet)
        self.assertIn(f"--jobs 2 --report {self.work}/out/tidy-ratchet-cpu.json", ratchet)
        self.assertIn("== tidy lane cpu (clang-tidy 22.1.8, 2 jobs)", result.stdout)

    def test_the_ratchets_code_is_read_back_through_make(self) -> None:
        result = self._run("cpu", FAKE_RATCHET_RC_cpu="3")
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn("== tidy lane cpu: exit 3", result.stdout)

    def test_the_highest_code_of_several_lanes_wins(self) -> None:
        result = self._run("cpu", "cuda", FAKE_RATCHET_RC_cpu="3", FAKE_RATCHET_RC_cuda="2")
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn("== tidy lane cuda: exit 2", result.stdout)

    def test_a_lane_that_does_not_build_is_not_measured(self) -> None:
        result = self._run("cpu", FAKE_BUILD_RC="1")
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertEqual(len(self._calls()), 1)  # the build; no ratchet
        self.assertIn("lane cpu did not build; nothing was measured", result.stdout)

    def test_a_check_under_another_clang_tidy_is_refused(self) -> None:
        result = self._run("cpu", tidy="22.1.9")
        self.assertEqual(result.returncode, 5, result.stdout)
        self.assertEqual(self._calls(), [])
        self.assertIn("clang-tidy 22.1.9 is installed, but", result.stdout)
        self.assertIn("tidy-baseline-cpu.json was measured with 22.1.8", result.stdout)

    def test_a_scoped_write_under_another_clang_tidy_is_refused(self) -> None:
        result = self._run("--write", "--only", "Makefile", "cpu", tidy="22.1.9")
        self.assertEqual(result.returncode, 5, result.stdout)
        self.assertEqual(self._calls(), [])

    def test_a_full_write_moves_the_baseline_to_the_installed_version(self) -> None:
        result = self._run("--write", "cpu", tidy="22.1.9")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("clang-tidy 22.1.9 replaces 22.1.8", result.stdout)
        self.assertTrue(self._calls()[1].startswith("tidy-ratchet-write LANE=cpu "))
        self.assertTrue((self.work / "out/tidy-baseline-cpu.json").is_file())

    def test_a_failed_write_leaves_no_baseline_to_copy_back(self) -> None:
        result = self._run("--write", "cpu", FAKE_RATCHET_RC_cpu="4")
        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertFalse((self.work / "out/tidy-baseline-cpu.json").exists())


@POSIX_ONLY
class HipWrapper(unittest.TestCase):
    """scripts/ci/clang-tidy-hip.sh picks the clang-tidy by translation unit."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for name in ("host-tidy", "rocm-tidy"):
            tool = self.tmp / name
            tool.write_text(f'#!/bin/sh\necho "{name} $*"\n', encoding="utf-8")
            tool.chmod(0o755)

    def _run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        environ = dict(os.environ)
        environ.update(
            CLANG_TIDY_BIN=str(self.tmp / "host-tidy"),
            HIP_CLANG_TIDY_BIN=str(self.tmp / "rocm-tidy"),
        )
        environ.update(env)
        return subprocess.run(  # noqa: S603 -- the wrapper under test, fixed path
            [str(HIP_WRAPPER), *args],
            capture_output=True,
            text=True,
            env=environ,
            check=False,
            timeout=60,
        )

    def test_host_translation_units_use_the_lane_clang_tidy(self) -> None:
        result = self._run(
            "-p", "build", "--extra-arg=-I/opt/rocm/include", "core/src/hip/common.c"
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            result.stdout.strip(),
            "host-tidy -p build --extra-arg=-I/opt/rocm/include core/src/hip/common.c",
        )

    def test_kernels_use_the_rocm_clang_tidy_on_the_host_job(self) -> None:
        # A .hip TU compiles twice, for the host and for the device, and
        # clang-tidy analyses the driver's first job. ROCm 10.0's clang (LLVM
        # 23) listed the host job first, ROCm 10.1's (LLVM 24) lists the device
        # job first: the lane measured another compilation without a word, 23
        # findings more in four headers. The wrapper names the job the
        # baselines were measured on.
        result = self._run("-p", "build", "core/src/feature/hip/integer_psnr/psnr_score.hip")
        self.assertEqual(
            result.stdout.strip(),
            "rocm-tidy --extra-arg=--cuda-host-only -p build "
            "core/src/feature/hip/integer_psnr/psnr_score.hip",
        )

    def test_host_translation_units_get_no_offload_flag(self) -> None:
        result = self._run("-p", "build", "core/src/hip/common.c")
        self.assertNotIn("--cuda-host-only", result.stdout)

    def test_version_is_the_lane_clang_tidys(self) -> None:
        self.assertEqual(self._run("--version").stdout.strip(), "host-tidy --version")

    def test_an_option_ending_in_hip_is_not_a_kernel(self) -> None:
        result = self._run("--extra-arg=-I/x.hip", "core/src/hip/common.c")
        self.assertTrue(result.stdout.startswith("host-tidy "), result.stdout)

    def test_missing_rocm_clang_tidy_is_an_error_not_a_clean_file(self) -> None:
        result = self._run("k.hip", HIP_CLANG_TIDY_BIN=str(self.tmp / "absent"))
        self.assertEqual(result.returncode, 127)
        self.assertRegex(result.stderr, r"^error: clang-tidy binary '.*absent' not found")


def _extract_shell_function(script_text: str, name: str) -> str:
    """Extract one top-level shell function definition from scripts/dev/tidy-lane.sh."""
    match = re.search(rf"(?ms)^{re.escape(name)}\(\) \{{\n.*?\n\}}", script_text)
    if match is None:
        raise AssertionError(f"shell function {name} not found in scripts/dev/tidy-lane.sh")
    return match.group(0)


class AptTransportOptions(unittest.TestCase):
    """Keep downloads through every apt-get invocation on the same transport settings."""

    def test_every_apt_get_call_uses_shared_options(self) -> None:
        """Require literal retries, shared timeouts, and fail-closed APT updates."""
        script_text = SCRIPT.read_text(encoding="utf-8").replace("\\\n", " ")
        calls = [
            line.strip()
            for line in script_text.splitlines()
            if not line.lstrip().startswith("#") and re.search(r"\bapt-get(?=\s|$)", line)
        ]
        self.assertTrue(calls, "no apt-get invocations found")
        for call in calls:
            self.assertIn('apt-get -o Acquire::Retries=30 "${APT_TIMEOUT_OPTIONS[@]}"', call)
            if "update" in call.split():
                self.assertIn("--error-on=any", call)


def _llvm_key_download_has_retry_window(script_text: str) -> bool:
    """Require a delayed retry window and fail-closed guard on the LLVM key fetch."""
    body = _extract_shell_function(script_text, "write_llvm_apt_list").replace("\\\n", " ")
    download = re.search(
        r'(?m)^\s*curl (?P<flags>[^\n]+) "\$LLVM_APT_SIGNER_URL" -o "\$key" \|\|\s*\n'
        r'\s*die "apt\.llvm\.org key download failed; refusing to install"$',
        body,
    )
    if download is None:
        return False
    flags = download.group("flags")
    options = dict(re.findall(r"(?<!\S)--(retry|retry-delay)\s+([0-9]+)(?!\S)", flags))
    return (
        int(options.get("retry", "0")) >= LLVM_KEY_MIN_RETRIES
        and int(options.get("retry-delay", "0")) >= LLVM_KEY_MIN_RETRY_DELAY_S
        and "--retry-all-errors" in flags.split()
    )


class LlvmKeyDownloadRetry(unittest.TestCase):
    """Keep apt.llvm.org connection refusals retrying beyond the old seven seconds."""

    @staticmethod
    def _script(flags: str) -> str:
        return (
            "write_llvm_apt_list() {\n"
            f'  curl -fsSL {flags} --max-time 60 "$LLVM_APT_SIGNER_URL" -o "$key" ||\n'
            '    die "apt.llvm.org key download failed; refusing to install"\n'
            "}\n"
        )

    def test_key_download_has_delayed_retries_and_dies_on_failure(self) -> None:
        self.assertTrue(_llvm_key_download_has_retry_window(SCRIPT.read_text(encoding="utf-8")))

    def test_planted_old_retry_window_is_rejected(self) -> None:
        self.assertFalse(
            _llvm_key_download_has_retry_window(self._script("--retry 3 --retry-all-errors"))
        )

    def test_retry_delay_boundary(self) -> None:
        for delay, accepted in ((9, False), (10, True)):
            with self.subTest(delay=delay):
                self.assertEqual(
                    _llvm_key_download_has_retry_window(
                        self._script(f"--retry 6 --retry-delay {delay} --retry-all-errors")
                    ),
                    accepted,
                )

    def test_retry_count_boundary(self) -> None:
        for retries, accepted in ((5, False), (6, True)):
            with self.subTest(retries=retries):
                self.assertEqual(
                    _llvm_key_download_has_retry_window(
                        self._script(f"--retry {retries} --retry-delay 10 --retry-all-errors")
                    ),
                    accepted,
                )

    def test_planted_missing_all_errors_is_rejected(self) -> None:
        self.assertFalse(
            _llvm_key_download_has_retry_window(self._script("--retry 8 --retry-delay 15"))
        )

    def test_planted_missing_failure_guard_is_rejected(self) -> None:
        script = self._script("--retry 8 --retry-delay 15 --retry-all-errors")
        self.assertFalse(_llvm_key_download_has_retry_window(script.replace(" ||\n", "\n")))


@POSIX_ONLY
class LaneEnvironmentFailure(unittest.TestCase):
    """Propagate apt refresh and setup failures in scripts/dev/tidy-lane.sh under !/||."""

    def setUp(self) -> None:
        """Create isolated stub binaries for apt-get and pkg-config."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.state = self.tmp / "pkg-config-called"
        self.apt_log = self.tmp / "apt.log"
        self.llvm = self.tmp / "llvm-tidy.list"
        (self.tmp / "sources.list").write_text("BROKEN\n", encoding="utf-8")
        apt_stub = self.bin_dir / "apt-get"
        apt_stub.write_text(FAKE_APT, encoding="utf-8")
        apt_stub.chmod(0o755)
        pkg_stub = self.bin_dir / "pkg-config"
        pkg_stub.write_text(
            '#!/bin/sh\nif [ ! -e "$FAKE_PKG_STATE" ]; then\n'
            '  : >"$FAKE_PKG_STATE"\n  exit 1\nfi\nexit 0\n',
            encoding="utf-8",
        )
        pkg_stub.chmod(0o755)

    def _run_extracted_harness(
        self, script_text: str, *, command: str = "lane_environment cpu"
    ) -> subprocess.CompletedProcess[str]:
        """Run the extracted zimg setup and APT helpers under `if ! (...)`."""
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash is required to test extracted tidy-lane functions")
        if self.state.exists():
            self.state.unlink()
        if self.apt_log.exists():
            self.apt_log.unlink()
        extracted = "\n\n".join(
            _extract_shell_function(script_text, fn)
            for fn in (
                "die",
                "refresh_apt_list",
                "distro_apt_list",
                "refresh_distro_apt_list",
                "ensure_zimg_dev",
                "lane_environment",
            )
        )
        apt_timeout_options = next(
            line for line in script_text.splitlines() if line.startswith("APT_TIMEOUT_OPTIONS=(")
        )
        harness = (
            "set -euo pipefail\n"
            'ZIMG_PACKAGES="libzimg-dev"\n'
            f"{apt_timeout_options}\n"
            f"{extracted}\n"
            f"if ! ({command}); then exit 7; fi\n"
        )
        env = {
            "PATH": f"{self.bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "APT_ETC": str(self.tmp),
            "FAKE_PKG_STATE": str(self.state),
            "FAKE_APT_ETC": str(self.tmp),
            "FAKE_APT_LOG": str(self.apt_log),
            "FAKE_APT_INSTALLED": str(self.tmp / "apt-installed"),
            "FAKE_APT_LLVM_READ": str(self.tmp / "apt-llvm-read"),
        }
        return subprocess.run(  # noqa: S603  # nosec B603 -- fixed bash harness, no shell
            [bash, "-c", harness],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )

    def test_apt_update_failure_stops_lane_environment_under_negated_subshell(self) -> None:
        """Refuse stale-index installs even when `if ! (...)` disables errexit."""
        script_text = SCRIPT.read_text(encoding="utf-8")
        result = self._run_extracted_harness(script_text)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn(
            f"the distribution archive package list refresh failed ({self.tmp / 'sources.list'}); "
            "refusing to install from stale package lists",
            result.stderr,
        )
        logged = self.apt_log.read_text(encoding="utf-8")
        self.assertNotIn("install", logged)

    def test_planted_unguarded_refresh_swallows_failure_under_negated_subshell(self) -> None:
        """Prove that removing the refresh guard lets an install run with stale lists."""
        script_text = SCRIPT.read_text(encoding="utf-8")
        refresh = _extract_shell_function(script_text, "refresh_apt_list")
        unguarded, removed = re.subn(
            r"(\bupdate -qq) \|\|\n[ \t]+die [^\n]+",
            r"\1",
            refresh,
        )
        self.assertEqual(removed, 1)
        result = self._run_extracted_harness(script_text.replace(refresh, unguarded, 1))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" install ", self.apt_log.read_text(encoding="utf-8"))

    def _refresh_llvm_list(self, script_text: str) -> subprocess.CompletedProcess[str]:
        """Call the extracted LLVM refresh in the negated subshell."""
        return self._run_extracted_harness(
            script_text, command='refresh_apt_list apt.llvm.org "$APT_ETC/llvm-tidy.list"'
        )

    def _assert_invalid_llvm_list_refused(self) -> None:
        """Require a diagnostic and no APT invocation for an invalid list."""
        result = self._refresh_llvm_list(SCRIPT.read_text(encoding="utf-8"))
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn(f"apt.llvm.org package list {self.llvm} is missing or empty", result.stderr)
        self.assertFalse(self.apt_log.exists())

    def test_refresh_refuses_a_missing_list_under_negated_subshell(self) -> None:
        """A missing file must fail before APT can warn and return zero."""
        self._assert_invalid_llvm_list_refused()

    def test_refresh_refuses_an_empty_list_under_negated_subshell(self) -> None:
        """An empty file must fail before APT can return zero without reading a source."""
        self.llvm.touch()
        self._assert_invalid_llvm_list_refused()

    def test_planted_missing_list_check_allows_a_warn_only_refresh(self) -> None:
        """Prove that removing the list check lets a missing list appear refreshed."""
        script_text = SCRIPT.read_text(encoding="utf-8")
        refresh = _extract_shell_function(script_text, "refresh_apt_list")
        unchecked, removed = re.subn(
            r'(?m)^  \[ -f "\$list" \] && \[ -s "\$list" \] \|\|\n    die [^\n]+\n',
            "",
            refresh,
        )
        self.assertEqual(removed, 1)
        result = self._refresh_llvm_list(script_text.replace(refresh, unchecked, 1))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"W: Could not read source list {self.llvm}", result.stderr)
        (call,) = self.apt_log.read_text(encoding="utf-8").splitlines()
        self.assertIn(" update ", call)

    def test_planted_missing_strict_flag_allows_a_warn_only_refresh(self) -> None:
        """Show that apt-get accepts the same transient failure in default mode."""
        self.llvm.write_text("TRANSIENT\n", encoding="utf-8")
        script_text = SCRIPT.read_text(encoding="utf-8")
        strict = self._refresh_llvm_list(script_text)
        self.assertEqual(strict.returncode, 7, strict.stderr)
        self.assertIn(f"E: Failed to fetch {self.llvm}", strict.stderr)
        self.assertIn(f"apt.llvm.org package list refresh failed ({self.llvm})", strict.stderr)

        refresh = _extract_shell_function(script_text, "refresh_apt_list")
        self.assertIn(" --error-on=any ", refresh)
        warn_only = refresh.replace(" --error-on=any ", " ", 1)
        result = self._refresh_llvm_list(script_text.replace(refresh, warn_only, 1))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"W: Failed to fetch {self.llvm}", result.stderr)
        self.assertIn("W: Some index files failed to download", result.stderr)
        self.assertFalse((self.tmp / "apt-llvm-read").exists())


if __name__ == "__main__":
    unittest.main()
