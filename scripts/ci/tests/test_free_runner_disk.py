#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check runner disk cleanup, its safety boundary and workflow use with stubbed commands."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]

SCRIPT = Path(__file__).resolve().parents[1] / "free-runner-disk.sh"
BASH = shutil.which("bash") or "bash"
GITHUB_DIR = Path(__file__).resolve().parents[3] / ".github"
WORKFLOW = GITHUB_DIR / "workflows" / "dev-container-build.yml"
HOSTED = {"RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux", "GITHUB_ACTIONS": "true"}
MIRROR = {**HOSTED, "GITEA_ACTIONS": "true"}
BASE_DIRS = [
    "/usr/share/dotnet",
    "/usr/local/lib/android",
    "/opt/ghc",
    "/opt/hostedtoolcache/CodeQL",
]
STUBS = r"""
df() { :; }
tail() { :; }
sudo() { printf '%s\n' sudo "$@"; return "${SUDO_STATUS:-0}"; }
source "$0" "$@"
"""


def run(*args: str, **runner: str) -> subprocess.CompletedProcess[str]:
    """Expose only the simulated runner variables and prevent external command lookup."""
    return subprocess.run(  # noqa: S603 -- fixed bash executable and script argv
        [BASH, "-c", STUBS, str(SCRIPT), *args],
        env={**runner, "PATH": "/dev/null"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


class FreeRunnerDisk(unittest.TestCase):
    def test_hosted_linux_uses_the_listed_directories(self) -> None:
        """Only the fixed SDK paths printed by --list may reach sudo."""
        listed = run("--list", **HOSTED)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        paths = listed.stdout.splitlines()
        self.assertEqual(paths, [*BASE_DIRS, "/usr/local/.ghcup", "/usr/share/swift"])
        for runner in (HOSTED, {**HOSTED, "GITEA_ACTIONS": "false"}):
            with self.subTest(runner=runner):
                cleanup = run(**runner)
                self.assertEqual(cleanup.returncode, 0, cleanup.stderr)
                self.assertEqual(cleanup.stderr, "")
                self.assertEqual(cleanup.stdout.splitlines(), ["sudo", "rm", "-rf", "--", *paths])

    def test_failed_sudo_propagates_on_hosted_linux(self) -> None:
        """A failed removal must stop the script before the final disk report."""
        cleanup = run(**HOSTED, SUDO_STATUS="42")
        self.assertEqual(cleanup.returncode, 42, cleanup.stderr)
        self.assertTrue(cleanup.stdout.startswith("sudo\n"))

    def test_other_environments_list_only_the_original_paths_and_skip_cleanup(self) -> None:
        """Gitea overrides hosted markers, and each required marker must match."""
        cases = [
            {},
            MIRROR,
            {**HOSTED, "RUNNER_ENVIRONMENT": "self-hosted"},
            {**HOSTED, "RUNNER_OS": "macOS"},
            {**HOSTED, "GITHUB_ACTIONS": "false"},
            *({k: v for k, v in HOSTED.items() if k != missing} for missing in HOSTED),
        ]
        for runner in cases:
            with self.subTest(runner=runner):
                listed = run("--list", **runner)
                self.assertEqual(listed.returncode, 0, listed.stderr)
                self.assertEqual(listed.stderr, "")
                self.assertEqual(listed.stdout.splitlines(), BASE_DIRS)
                cleanup = run(**runner)
                self.assertEqual(cleanup.stdout, "")
                self.assertEqual(cleanup.returncode, 0, cleanup.stderr)
                self.assertIn("Skipping disk cleanup", cleanup.stderr)
                self.assertIn("GitHub-hosted Linux", cleanup.stderr)

    def test_invalid_arguments_are_refused(self) -> None:
        """Invalid arguments must fail even when cleanup would be skipped."""
        for runner in (HOSTED, MIRROR, {}):
            for args in [("--remove-everything",), ("--list", "extra"), ("",)]:
                with self.subTest(runner=runner, args=args):
                    result = run(*args, **runner)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("usage", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_dev_container_job_frees_disk_before_building(self) -> None:
        document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        job = document["jobs"]["dev-container-build-work"]
        self.assertEqual(job["runs-on"], "ubuntu-26.04")
        runs = [str(step.get("run", "")) for step in job["steps"]]
        free = [i for i, text in enumerate(runs) if "scripts/ci/free-runner-disk.sh" in text]
        build = [i for i, text in enumerate(runs) if "build-dev-container-stage.sh" in text]
        self.assertTrue(free, "the job does not call free-runner-disk.sh")
        self.assertTrue(build, "the job has no image build step")
        self.assertLess(free[0], build[0])

    def test_no_workflow_removes_the_directories_itself(self) -> None:
        """Check workflows and actions against the entire hosted allowlist."""
        listed = run("--list", **HOSTED).stdout.splitlines()
        self.assertTrue(listed)
        self.assertEqual(inline_removals(GITHUB_DIR, listed), [])

    def test_an_inline_removal_is_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "workflows").mkdir()
            (root / "workflows" / "planted.yml").write_text(
                "steps:\n  - run: sudo rm -r" + "f /opt/ghc\n"
                "  - run: bash scripts/ci/free-runner-disk.sh\n",
                encoding="utf-8",
            )
            found = inline_removals(root, ["/usr/share/dotnet", "/opt/ghc"])
        self.assertEqual(found, ["workflows/planted.yml:2"])


def inline_removals(root: Path, directories: list[str]) -> list[str]:
    """Return ``path:line`` for each YAML line under root that runs rm on a listed directory."""
    found = []
    for path in sorted(root.rglob("*.y*ml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, start=1):
            words = line.split()
            if "rm" in words and any(directory in words for directory in directories):
                found.append(f"{path.relative_to(root).as_posix()}:{number}")
    return found


if __name__ == "__main__":
    unittest.main()
