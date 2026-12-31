# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary cases for scripts/release/distribution.py.

Every case loads the real packaging/manifest.toml and changes one thing in memory. The
negative cases are the disagreements the check exists for: a channel that names an
artifact no pipeline builds, a licence that differs from the licensing record or the
package manifest, a producer job that does not exist. The boundary cases generate the
Homebrew formula and the conda recipe for an artifact with no GPU backend and for one
with every backend, and the winget manifests are validated against the vendored schemas.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import jsonschema
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.ci import check_licence_metadata as licence_check  # noqa: E402
from scripts.ci import check_python_dependency_locks as locks  # noqa: E402
from scripts.ci import precommit_scope  # noqa: E402
from scripts.lib.safe_subprocess import TextCommandResult  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402
from scripts.release import distribution  # noqa: E402

DIGESTS = {"source": "a" * 64, "winget": "b" * 64}
SCHEMAS = ROOT / "packaging/schemas/winget-1.12.0"


def manifest() -> dict[str, Any]:
    return copy.deepcopy(distribution.load(ROOT))


class CheckTests(unittest.TestCase):
    def assert_problem(self, data: dict[str, Any], text: str) -> None:
        problems = distribution.check(ROOT, data)
        self.assertTrue(any(text in p for p in problems), problems)

    def test_tree_manifest_passes(self) -> None:
        self.assertEqual(distribution.check(ROOT, manifest()), [])

    def test_channel_naming_unbuilt_artifact_fails(self) -> None:
        data = manifest()
        data["channels"]["crates-io"]["artifacts"] = ["crate-vmafx"]
        self.assert_problem(data, "artifact 'crate-vmafx' is not built (#2320)")

    def test_channel_naming_unknown_artifact_fails(self) -> None:
        data = manifest()
        data["channels"]["github-release"]["artifacts"].append("native-linux-riscv64")
        self.assert_problem(data, "'native-linux-riscv64' is not in the manifest")

    def test_licence_missing_a_record_licence_fails(self) -> None:
        data = manifest()
        artifact = data["artifacts"]["native-linux-x86_64"]
        artifact["licence"] = artifact["licence"].replace(" AND MIT", "")
        self.assert_problem(data, "native-linux-x86_64")

    def test_licence_beyond_the_package_field_fails(self) -> None:
        data = manifest()
        data["artifacts"]["vmaf-mcp-wheel"]["licence"] += " AND MIT"
        self.assert_problem(data, "vmaf-mcp-wheel")

    def test_licence_without_text_fails(self) -> None:
        data = manifest()
        data["artifacts"]["models"]["licence"] += " AND LicenseRef-No-Text"
        self.assert_problem(data, "models: no LICENSES/LicenseRef-No-Text.txt")

    def test_missing_producer_job_fails(self) -> None:
        data = manifest()
        data["artifacts"]["tester-windows-x64"]["producer"]["job"] = "Build the zip (OS/2)"
        self.assert_problem(data, "defines no job 'Build the zip (OS/2)'")

    def test_missing_producer_workflow_fails(self) -> None:
        data = manifest()
        data["artifacts"]["models"]["producer"]["workflow"] = "gone.yml"
        self.assert_problem(data, "producer workflow 'gone.yml' does not exist")

    def test_producer_and_tracking_together_fail(self) -> None:
        data = manifest()
        data["artifacts"]["models"]["tracking"] = "#1"
        self.assert_problem(data, "exactly one of producer and tracking")

    def test_native_wheel_without_licence_record_fails(self) -> None:
        data = manifest()
        artifact = data["artifacts"]["vmafx-wheel"]
        del artifact["licence_record"]
        artifact["package"] = "bindings/python/pyproject.toml"
        self.assert_problem(data, "vmafx-wheel: bundles libvmafx; needs a licence_record")

    def test_wheel_licence_reverted_to_eupl_fails(self) -> None:
        data = manifest()
        data["artifacts"]["vmafx-wheel"]["licence"] = "EUPL-1.2"
        self.assert_problem(data, "vmafx-wheel")

    def test_unknown_backend_fails(self) -> None:
        data = manifest()
        data["artifacts"]["source"]["backends"] = ["cpu", "vulkan"]
        self.assert_problem(data, "unknown backends ['vulkan']")

    def test_planned_channel_without_issue_fails(self) -> None:
        data = manifest()
        del data["channels"]["homebrew"]["tracking"]
        self.assert_problem(data, "channel homebrew: a planned channel")

    def test_main_exit_codes(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(distribution.main(["--root", str(ROOT), "check"]), 0)
            with tempfile.TemporaryDirectory() as empty:
                self.assertEqual(distribution.main(["--root", empty, "check"]), 2)


class GenerateTests(unittest.TestCase):
    def generate(self, data: dict[str, Any], version: str = "1.0.0") -> dict[str, str]:
        return distribution.generate(data, version, DIGESTS)

    def test_no_gpu_backend_boundary(self) -> None:
        files = self.generate(manifest())
        formula, recipe = files["homebrew/vmafx.rb"], files["conda-forge/recipe.yaml"]
        for flag in ("-Denable_cuda=false", "-Denable_sycl=false", "-Denable_hip=false",
                     "-Denable_metal=disabled"):  # fmt: skip
            self.assertIn(f'"{flag}"', formula)
            self.assertIn(flag, recipe)

    def test_every_backend_boundary(self) -> None:
        data = manifest()
        data["artifacts"]["source"]["backends"] = list(distribution.BACKENDS)
        files = self.generate(data)
        for flag in ("-Denable_cuda=true", "-Denable_sycl=true", "-Denable_hip=true",
                     "-Denable_metal=enabled"):  # fmt: skip
            self.assertIn(f'"{flag}"', files["homebrew/vmafx.rb"])
            self.assertIn(flag, files["conda-forge/recipe.yaml"])

    def test_licence_record_reaches_every_recipe(self) -> None:
        files = self.generate(manifest())
        recipe = yaml.safe_load(files["conda-forge/recipe.yaml"])
        licence = manifest()["artifacts"]["source"]["licence"]
        self.assertEqual(recipe["about"]["license"], licence)
        self.assertIn("LICENSES/LicenseRef-LIVE-BRISQUE.txt", recipe["about"]["license_file"])
        formula = files["homebrew/vmafx.rb"]
        self.assertIn(
            "  license all_of: [\n"
            '    "BSD-2-Clause",\n'
            '    "BSD-2-Clause-Patent",\n'
            '    "BSD-3-Clause",\n'
            '    "EUPL-1.2",\n'
            '    "ISC",\n'
            '    "MIT",\n'
            '    "Unlicense",\n'
            "    :cannot_represent,\n"
            "  ]\n",
            formula,
        )
        longest = max(map(len, formula.splitlines()))
        self.assertLessEqual(longest, 118)
        self.assertNotIn("LicenseRef-", formula)

    def test_ruby_licence_boundaries(self) -> None:
        for licence, want in (
            ("EUPL-1.2", '"EUPL-1.2"'),
            ("EUPL-1.2 AND MIT", 'all_of: ["EUPL-1.2", "MIT"]'),
            ("LicenseRef-LIVE-BRISQUE", ":cannot_represent"),
            ("MIT AND LicenseRef-LIVE-BRISQUE", 'all_of: ["MIT", :cannot_represent]'),
        ):
            with self.subTest(licence=licence):
                self.assertEqual(distribution.ruby_licence({"licence": licence}), want)

    def test_ruby_licence_refuses_what_all_of_cannot_state(self) -> None:
        for licence in ("MIT OR ISC", "MIT AND (ISC OR Zlib)", "GPL-2.0 WITH LLVM-exception"):
            with self.subTest(licence=licence):
                with self.assertRaisesRegex(distribution.DistributionError, "no `all_of` form"):
                    distribution.ruby_licence({"licence": licence})

    def test_homebrew_desc_refuses_a_summary_nobody_reviewed(self) -> None:
        reviewed = distribution.BASE_SUMMARY + distribution.GPU_CLAIM
        for summary in (
            "",
            distribution.BASE_SUMMARY,
            f"CUDA12-accelerated {reviewed}",
            f"NVIDIA {reviewed}",
            f"{reviewed} and SIMD",
            reviewed.lower(),
        ):
            for backends in (["cpu"], ["cpu", "cuda"]):
                with self.subTest(summary=summary, backends=backends):
                    with self.assertRaisesRegex(distribution.DistributionError, "not the reviewed"):
                        distribution.homebrew_desc(summary, {"backends": backends})

    def test_homebrew_desc_names_gpu_backends_only_for_a_gpu_build(self) -> None:
        summary = manifest()["project"]["summary"]
        cpu = "Perceptual video quality assessment (VMAF)"
        for backends in (["cpu"], [], ["cpu", "unknown"]):
            with self.subTest(backends=backends):
                self.assertEqual(distribution.homebrew_desc(summary, {"backends": backends}), cpu)
        for name in distribution.BACKENDS[1:]:
            with self.subTest(backend=name):
                got = distribution.homebrew_desc(summary, {"backends": ["cpu", name]})
                self.assertEqual(got, cpu + " with GPU backends")

    def test_ruby_licence_breaks_a_line_over_the_brew_limit(self) -> None:
        fixed = len('  license all_of: ["MIT", ""]')
        for extra, broken in ((0, False), (1, True)):
            name = "x" * (118 - fixed + extra)  # 118: the brew style limit, not our constant
            ids = {"MIT", name}
            with (
                self.subTest(extra=extra),
                mock.patch.object(licence_check.licensing, "spdx_ids", return_value=ids),
            ):
                got = distribution.ruby_licence({"licence": "unused"})
                self.assertEqual("\n" in got, broken)

    def test_formula_claims_gpu_backends_only_when_it_builds_one(self) -> None:
        data = manifest()
        self.assertTrue(data["project"]["summary"].endswith(distribution.GPU_CLAIM))
        formula = self.generate(data)["homebrew/vmafx.rb"]
        self.assertNotIn("GPU", formula)
        self.assertIn('"-Denable_cuda=false"', formula)
        data["artifacts"]["source"]["backends"] = ["cpu", "cuda"]
        formula = self.generate(data)["homebrew/vmafx.rb"]
        self.assertIn("with GPU backends", formula)
        self.assertIn('"-Denable_cuda=true"', formula)

    def test_formula_test_block_needs_the_exact_version(self) -> None:
        formula = self.generate(manifest())["homebrew/vmafx.rb"]
        self.assertIn(
            "assert_match(/^VMAFX #{Regexp.escape(version.to_s)} /,"
            ' shell_output("#{bin}/vmafx --version 2>&1"))',
            formula,
        )

    def test_formula_scores_a_clip_with_the_default_model(self) -> None:
        """A build without xxd has no built-in model, and only a score shows it."""
        formula = self.generate(manifest())["homebrew/vmafx.rb"]
        self.assertIn('uses_from_macos "vim" => :build', formula)
        block = formula.split("  test do\n", 1)[1]
        call = next(line for line in block.splitlines() if 'system bin/"vmafx"' in line)
        self.assertIn('"-r", "clip.y4m", "-d", "clip.y4m"', call)
        self.assertNotIn("model", call)
        self.assertIn("""assert_match '"vmaf"', (testpath/"score.json").read""", block)
        self.assertIn(r'"FRAME\n" + ("\x80" *', block)

    def test_formula_declares_zimg_while_the_build_requires_it(self) -> None:
        """enable_zimg is on by default and a missing zimg stops the configure step."""
        options = (ROOT / "core/meson_options.txt").read_text(encoding="utf-8")
        self.assertRegex(options, r"option\('enable_zimg',[^)]*?value: true")
        formula = self.generate(manifest())["homebrew/vmafx.rb"]
        self.assertNotIn("enable_zimg", formula)
        self.assertIn('  depends_on "zimg"\n', formula)
        self.assertIn('  depends_on "pkgconf" => :build\n', formula)

    def test_formula_links_no_name_libvmaf_installs(self) -> None:
        """homebrew-core's libvmaf owns bin/vmaf, the library, the headers and libvmaf.pc."""
        formula = self.generate(manifest())["homebrew/vmafx.rb"]
        self.assertIn('"--prefix=#{libexec}", "--libdir=#{libexec}/lib"', formula)
        self.assertIn('rpath(source: libexec/"bin", target: libexec/"lib")', formula)
        linked = re.findall(r'libexec/"bin/([^"]+)"', formula)
        self.assertEqual(linked, ["vmafx", "vmaf-perShot", "vmaf_roi"])
        self.assertEqual(formula.count("install_symlink"), 1)

    def test_formula_links_only_programs_the_build_installs(self) -> None:
        build = (ROOT / "core/tools/meson.build").read_text(encoding="utf-8")
        for name in distribution.HOMEBREW_PROGRAMS:
            with self.subTest(program=name):
                self.assertRegex(build, rf"(executable\(\s*|install_symlink\()'{name}'")
        # Homebrew builds take the POSIX branch, where vmafx is a symlink; the
        # executable of that name is the Windows branch.
        self.assertRegex(build, r"(?m)^\s*install_symlink\('vmafx',")

    @staticmethod
    def link_programs(prefix: Path, unlinked: str, foreign: str) -> None:
        """Link the programs as the two kegs do, except *unlinked*; libvmaf's keg links *foreign*."""
        prefix.mkdir(parents=True)
        links = {
            "vmaf": "libvmaf",
            "vmafx": "vmafx",
            "vmaf-perShot": "vmafx",
            "vmaf_roi": "vmafx",
        }
        if foreign:
            links[foreign] = "libvmaf"
        for program, keg in links.items():
            if program != unlinked:
                target = f"../Cellar/{keg}/1.0/bin/{program}"
                (prefix / program).symlink_to(target)

    @staticmethod
    def write_stand_ins(root: Path, failing: str, signal_name: str, signal_at: str) -> None:
        """Write the commands that the proof script finds first on its path."""
        interrupt = {signal_at: f"kill -{signal_name} $PPID\n"}
        stand_ins = {
            "docker": f'{interrupt.get("docker", "")}"${{@: -3}}" >"{root}/out" 2>"{root}/err"\nrc=$?\n'
            f'cat "{root}/out"\ncat "{root}/err" >&2\nexit "$rc"\n',
            "cp": "exit 0\n",
            "mktemp": f'"{shutil.which("mktemp")}" "$@"\n{interrupt.get("mktemp", "")}',
            "brew": 'case "$*" in\n'
            f'  --prefix) echo "{root}/prefix"; exit 0 ;;\n'
            '  "install --quiet "*) step=pour; echo "poured ffmpeg" ;;\n'
            '  "install --build-from-source "*)\n'
            '    step=install; echo "built vmafx"; echo "install warning" >&2 ;;\n'
            '  "test "*) step=test; echo "At least one model" ;;\n'
            '  "linkage "*) step=linkage; echo "checked libraries" ;;\n'
            "  *) exit 0 ;;\n"
            "esac\n"
            f'if [[ "$step" == "{failing}" ]]; then\n'
            '  echo "$step error" >&2\n  exit 1\nfi\n',
        }
        for name, body in stand_ins.items():
            (root / name).write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
            (root / name).chmod(0o755)

    def prove(
        self,
        *arguments: str,
        failing: str = "",
        unlinked: str = "",
        foreign: str = "",
        signal_name: str = "",
        signal_at: str = "",
    ) -> TextCommandResult:
        """Run the proof's container script with a stand-in brew whose *failing* step fails.

        The docker stand-in hands stdout over before stderr, the worst order the
        two separate streams of a real container can arrive in. The prefix holds
        libvmaf's own vmaf link, as in the real container; *unlinked* names one
        program the formula fails to link, *foreign* one that libvmaf's keg links
        instead. *signal_name* reaches the script while the *signal_at* command
        runs. Every run must leave its temporary folder empty.
        """
        bash = shutil.which("bash")
        assert bash is not None
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tmp").mkdir()
            self.link_programs(root / "prefix/bin", unlinked, foreign)
            self.write_stand_ins(root, failing, signal_name, signal_at)
            formula = root / "vmafx.rb"
            formula.write_text("class Vmafx < Formula\nend\n", encoding="utf-8")
            script = str(ROOT / "scripts/release/prove-homebrew-formula.sh")
            run = run_command(
                [bash, script, *arguments, str(formula)],
                env={
                    **os.environ,
                    "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                    "TMPDIR": str(root / "tmp"),
                },
                allowed_executables=(bash,),
                capture_output=True,
                text=True,
                timeout_seconds=60,
            )
            self.assertEqual(list((root / "tmp").iterdir()), [])
            return run

    @unittest.skipIf(sys.platform == "win32", "the proof runs a Linux container from bash")
    def test_proof_searches_only_the_failed_step_for_the_reason(self) -> None:
        for reason, code in (
            ("At least one model", 0),
            ("test error", 0),
            ("== test", 1),
            ("poured ffmpeg", 1),
            ("built vmafx", 1),
            ("install warning", 1),
            ("never printed", 1),
            ("\nnever printed", 2),
            ("test error\nnever printed", 2),
        ):
            with self.subTest(reason=reason):
                run = self.prove("--expect-failure", "test", reason, failing="test")
                self.assertEqual(run.returncode, code, run.stdout + run.stderr)

    @unittest.skipIf(sys.platform == "win32", "the proof runs a Linux container from bash")
    def test_proof_names_the_step_that_failed(self) -> None:
        for step in ("install", "test", "linkage"):
            with self.subTest(step=step):
                run = self.prove(failing=step)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(f"failed step '{step}', expected 'none'", run.stderr)
                run = self.prove("--expect-failure", step, f"{step} error", failing=step)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    @unittest.skipIf(sys.platform == "win32", "the proof runs a Linux container from bash")
    def test_proof_without_a_failing_step(self) -> None:
        run = self.prove()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        run = self.prove("--expect-failure", "test", "test error")
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("failed step 'none', expected 'test'", run.stderr)

    @unittest.skipIf(sys.platform == "win32", "the proof runs a Linux container from bash")
    def test_proof_tells_a_broken_container_from_a_missing_program(self) -> None:
        run = self.prove(failing="pour")
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("before the formula was judged", run.stderr)
        for program in distribution.HOMEBREW_PROGRAMS:
            with self.subTest(program=program):
                run = self.prove(unlinked=program)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(f"not linked by vmafx: {program}\n", run.stdout)
                self.assertIn("does not link all its programs", run.stderr)
                run = self.prove(foreign=program)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(f"not linked by vmafx: {program}\n", run.stdout)

    @unittest.skipIf(sys.platform == "win32", "the proof runs a Linux container from bash")
    def test_interrupted_proof_gives_no_verdict(self) -> None:
        for signal_name, code in (("INT", 130), ("TERM", 143)):
            for signal_at in ("mktemp", "docker"):
                with self.subTest(signal=signal_name, at=signal_at):
                    run = self.prove(signal_name=signal_name, signal_at=signal_at)
                    self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                    self.assertNotIn("homebrew formula:", run.stdout)
                    self.assertEqual("poured ffmpeg" in run.stdout, signal_at == "docker")

    def test_winget_manifests_match_the_vendored_schemas(self) -> None:
        files = self.generate(manifest(), "1.0.0-rc.4")
        kinds = {"VMAFx.VMAFX.yaml": "version",
                 "VMAFx.VMAFX.locale.en-US.yaml": "defaultLocale",
                 "VMAFx.VMAFX.installer.yaml": "installer"}  # fmt: skip
        for name, kind in kinds.items():
            schema = json.loads((SCHEMAS / f"manifest.{kind}.1.12.0.json").read_text())
            document = yaml.safe_load(files[f"winget/{name}"])
            jsonschema.validate(document, schema)

    def test_winget_schema_refuses_a_broken_manifest(self) -> None:
        files = self.generate(manifest())
        schema = json.loads((SCHEMAS / "manifest.installer.1.12.0.json").read_text())
        document = yaml.safe_load(files["winget/VMAFx.VMAFX.installer.yaml"])
        document["Installers"][0]["InstallerSha256"] = "not a digest"
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(document, schema)

    def test_index_lists_versioned_files(self) -> None:
        files = self.generate(manifest(), "1.0.0-rc.4")
        pypi = json.loads(files["index/pypi.json"])
        names = [name for entry in pypi["artifacts"] for name in entry["files"]]
        self.assertIn("vmaf_mcp-1.0.0rc4-py3-none-any.whl", names)
        planned = json.loads(files["index/winget.json"])
        self.assertEqual((planned["state"], planned["tracking"]), ("planned", "#2319"))

    def test_bad_version_and_digest_are_refused(self) -> None:
        with self.assertRaises(distribution.DistributionError):
            self.generate(manifest(), "v1.0")
        with self.assertRaises(distribution.DistributionError):
            distribution.generate(manifest(), "1.0.0", {"source": "a" * 63, "winget": "b" * 64})


SCRIPT = re.compile(
    r"""(?:^|\$\(|&&|\|\||;)\s*(?:python[\d.]*\s+(?:-\w+\s+)*)?"""
    r"""['"]?(?:\./)?((?:[\w-]+/)*[\w.-]+\.py)['"]?(?=\s|\)|$)"""
)


def _import_names(source: Path) -> set[str]:
    """Collect absolute top-level imports without executing the release script."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source.read_bytes(), filename=str(source))):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names.add(node.module.split(".")[0])
    return names - sys.stdlib_module_names


def _local_imports(source: Path, root: Path) -> set[Path]:
    """Include package initializers and the licensing tool loaded by path."""
    local = {root / p for p in precommit_scope.python_imports(source, root)}
    if str(source) == licence_check.__file__:
        local.add(licence_check.LICENSING_TOOL)
    local.update(root / parent / "__init__.py" for parent in source.relative_to(root).parents)
    return {path for path in local if path.is_file()}


def _third_party(script: Path, root: Path) -> set[str]:
    """Follow repository imports once per file, refusing to truncate the walk."""
    pending = {script}
    seen: set[Path] = set()
    external: set[str] = set()
    for _ in range(precommit_scope.MAX_IMPORT_FILES):
        if not pending:
            return external
        source = pending.pop()
        seen.add(source)
        local = _local_imports(source, root)
        local_names = {
            Path(path.relative_to(base).parts[0]).stem
            for base in precommit_scope.search_bases(source, root)
            for path in local
            if path.is_relative_to(base)
        }
        external.update(_import_names(source) - local_names)
        pending.update(local - seen)
    if pending:
        raise AssertionError(f"{script}: import walk exceeded its file bound")
    return external


# pip options that put packages where the job's interpreter does not import from.
RELOCATING_OPTIONS = ("--target", "--prefix", "--root")
# pip's own option that shares a prefix with --prefix; an exact match wins.
EXACT_OPTIONS = frozenset({"--pre"})


def _relocates(tokens: list[str]) -> bool:
    """True when an install goes to another location, in any spelling pip accepts.

    pip parses with optparse, which takes ``--opt=value`` and any unambiguous
    abbreviation of a long option (``--tar dir``); the short ``-t`` arrives split
    from its value by the lock checker's normalisation.
    """
    for arg in tokens:
        if arg == "-t":
            return True
        name = arg.split("=", 1)[0]
        if not name.startswith("--") or name == "--" or name in EXACT_OPTIONS:
            continue
        if any(option.startswith(name) for option in RELOCATING_OPTIONS):
            return True
    return False


def _installed(line: str) -> set[str]:
    """Count only direct, hash-checked pip installs of manifest locks into this interpreter."""
    pinned: set[str] = set()
    if not re.match(r"^(?:python[\d.]* -m )?pip[\d.]* install\b", line):
        return pinned
    for tokens in locks._pip_install_tokens(line):
        if "--require-hashes" not in tokens or _relocates(tokens):
            continue
        for path in locks._requirement_targets(tokens):
            if path in locks.manifest_outputs(ROOT):
                pinned.update(locks._lock_pins(ROOT / path, path))
    return pinned


def _missing(job: str, steps: list[dict[str, Any]]) -> set[str]:
    """Check each invocation against the locks installed earlier in this job."""
    installed: set[str] = set()
    missing: set[str] = set()
    for step in steps:
        if "actions/setup-python@" in step.get("uses", ""):
            installed.clear()
        for _, line in locks.logical_lines(step.get("run", "")):
            for script in SCRIPT.findall(line):
                for module in _third_party(ROOT / script, ROOT):
                    package = "pyyaml" if module == "yaml" else locks._canonical_name(module)
                    if package not in installed:
                        missing.add(
                            f"{job}: {script} imports {module} without a prior {package} lock"
                        )
            if "if" not in step:
                installed.update(_installed(line))
    return missing


class SupplyChainTests(unittest.TestCase):
    """Catch missing release dependencies on pull requests before the tag-only job runs."""

    def setUp(self) -> None:
        """Read the real workflow afresh for each mutation."""
        workflow = ROOT / ".github/workflows/supply-chain.yml"
        self.jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]

    def test_supply_chain_script_locks(self) -> None:
        """Every job must provide its own scripts' third-party imports."""
        for job, spec in self.jobs.items():
            with self.subTest(job=job):
                self.assertEqual(_missing(job, spec.get("steps", [])), set())

    def test_homebrew_formula_is_proven_before_the_token(self) -> None:
        """No tap pull request for a formula nobody installed next to ffmpeg."""
        steps = self.jobs["homebrew-tap"]["steps"]
        proof = [i for i, s in enumerate(steps) if "prove-homebrew-formula.sh" in s.get("run", "")]
        token = [i for i, s in enumerate(steps) if "create-github-app-token" in s.get("uses", "")]
        self.assertEqual((len(proof), len(token)), (1, 1))
        self.assertLess(proof[0], token[0])
        # No condition, masked exit status or other shell: a failed proof stops the job.
        self.assertLessEqual(set(steps[proof[0]]), {"name", "run", "timeout-minutes"})
        command = 'scripts/release/prove-homebrew-formula.sh "$RUNNER_TEMP/tap/Formula/vmafx.rb"'
        self.assertEqual(steps[proof[0]]["run"].strip(), command)

    def test_homebrew_without_install(self) -> None:
        """Removing the install must identify the failing job, script and import."""
        steps = self.jobs["homebrew-tap"]["steps"]
        bare = [step for step in steps if "pip install" not in step.get("run", "")]
        self.assertIn(
            "homebrew-tap: scripts/release/distribution.py imports yaml without a prior pyyaml lock",
            _missing("homebrew-tap", bare),
        )

    def test_lock_must_precede_first_use(self) -> None:
        """A wrong lock, an echoed command or a later install cannot supply the import."""
        install = "python -m pip install --require-hashes -r requirements/locks/docs-check.txt"
        run = {"run": 'url="$(python3 scripts/release/distribution.py source-url)"'}
        for command in (
            install.replace("docs-check", "jsonschema"),
            install.replace("--require-hashes ", ""),
            "echo " + install,
        ):
            steps = [{"run": command}, run, {"run": install}]
            self.assertTrue(_missing("planted", steps))
        self.assertFalse(_missing("planted", [{"run": install}, run]))

    def test_install_to_another_location_does_not_count(self) -> None:
        """Every spelling of --target, --prefix and --root leaves the import unsupplied."""
        install = "python -m pip install --require-hashes -r requirements/locks/docs-check.txt"
        run = {"run": 'url="$(python3 scripts/release/distribution.py source-url)"'}
        for option in (
            "--target d",
            "--target=d",
            "-t d",
            "-td",
            "--tar d",
            "--prefix d",
            "--prefix=d",
            "--prefi d",
            "--root d",
            "--root=d",
        ):
            with self.subTest(option=option):
                planted = install.replace("install ", f"install {option} ")
                self.assertTrue(_missing("planted", [{"run": planted}, run]))

    def test_install_options_that_keep_the_location_still_count(self) -> None:
        """Paired controls: options sharing a prefix with a location option still count."""
        install = "python -m pip install --require-hashes -r requirements/locks/docs-check.txt"
        run = {"run": 'url="$(python3 scripts/release/distribution.py source-url)"'}
        for option in (
            "",
            "--pre",
            "--prefer-binary",
            "--root-user-action=ignore",
            "--no-deps",
        ):
            with self.subTest(option=option or "none"):
                control = install.replace(
                    "install ", f"install {option} " if option else "install "
                )
                self.assertFalse(_missing("planted", [{"run": control}, run]))

    def test_transitive_import_cycle(self) -> None:
        """Follow sibling and relative imports across a cycle and exclude the standard library."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "entry.py"
            script.write_text("from helpers import nested\n", encoding="utf-8")
            helpers = root / "helpers"
            helpers.mkdir()
            (helpers / "nested.py").write_text("from . import leaf\n", encoding="utf-8")
            (helpers / "leaf.py").write_text("import entry, sys, yaml\n", encoding="utf-8")
            self.assertEqual(_third_party(script, root), {"yaml"})


class TapFormulaTests(unittest.TestCase):
    def test_tap_formula_is_header_plus_formula(self) -> None:
        text = distribution.tap_formula(manifest(), "1.2.3", "c" * 64)
        self.assertTrue(text.startswith(distribution.TAP_HEADER))
        body = text[len(distribution.TAP_HEADER) :]
        self.assertEqual(body, distribution.homebrew_formula(manifest(), "1.2.3", "c" * 64))
        self.assertIn("v1.2.3.tar.gz", text)
        self.assertIn("c" * 64, text)

    def test_tap_formula_refuses_bad_digest_and_version(self) -> None:
        with self.assertRaises(distribution.DistributionError):
            distribution.tap_formula(manifest(), "1.2.3", "C" * 64)
        with self.assertRaises(distribution.DistributionError):
            distribution.tap_formula(manifest(), "1.2", "c" * 64)

    def test_prerelease_version_boundary(self) -> None:
        text = distribution.tap_formula(manifest(), "1.0.0-rc.3", "d" * 64)
        self.assertIn("v1.0.0-rc.3.tar.gz", text)

    def test_main_homebrew_writes_only_the_tap_formula(self) -> None:
        with tempfile.TemporaryDirectory() as out, contextlib.redirect_stdout(io.StringIO()):
            rc = distribution.main(["--root", str(ROOT), "homebrew", "--version", "1.2.3",
                                    "--source-sha256", "e" * 64, "--out", out])  # fmt: skip
            self.assertEqual(rc, 0)
            written = sorted(str(p.relative_to(out)) for p in Path(out).rglob("*") if p.is_file())
            self.assertEqual(written, ["Formula/vmafx.rb"])
            text = (Path(out) / "Formula/vmafx.rb").read_text(encoding="utf-8")
            self.assertTrue(text.startswith(distribution.TAP_HEADER))

    def test_main_homebrew_bad_digest_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as out, contextlib.redirect_stderr(io.StringIO()):
            rc = distribution.main(["--root", str(ROOT), "homebrew", "--version", "1.2.3",
                                    "--source-sha256", "x", "--out", out])  # fmt: skip
            self.assertEqual(rc, 2)
            self.assertFalse(any(Path(out).iterdir()))

    def test_main_source_url_prints_tag_archive(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = distribution.main(["--root", str(ROOT), "source-url", "--version", "1.2.3"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(),
                         "https://github.com/vidiko/vmafx/archive/refs/tags/v1.2.3.tar.gz")  # fmt: skip

    def test_main_source_url_prerelease_boundary(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = distribution.main(["--root", str(ROOT), "source-url", "--version", "1.0.0-rc.4"])
        self.assertEqual(rc, 0)
        self.assertTrue(out.getvalue().strip().endswith("/v1.0.0-rc.4.tar.gz"))

    def test_main_source_url_refuses_bad_version(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = distribution.main(["--root", str(ROOT), "source-url", "--version", "v1.2"])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
