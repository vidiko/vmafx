#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Both setup scripts install shfmt through one per-architecture pin (issue 3101)."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.lib.safe_subprocess import TextCommandResult  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

INSTALL = ROOT / "scripts/setup/install-shfmt.sh"
UBUNTU = ROOT / "scripts/setup/ubuntu.sh"
FEDORA = ROOT / "scripts/setup/fedora.sh"
CONFIG = ROOT / "build-config.env"
BASH = Path(r"C:\Program Files\Git\bin\bash.exe")
if not BASH.is_file():
    BASH = Path(shutil.which("bash") or "bash")


def posix(path: Path) -> str:
    text = path.as_posix()
    if ":" not in text:
        return text
    drive, rest = text.split(":", 1)
    return f"/{drive.lower()}{rest}"


CASES = {
    "x86_64": ("amd64", "SHFMT_SHA256_LINUX_AMD64"),
    "aarch64": ("arm64", "SHFMT_SHA256_LINUX_ARM64"),
    "armv7l": ("arm", "SHFMT_SHA256_LINUX_ARM"),
    "i686": ("386", "SHFMT_SHA256_LINUX_386"),
}


def config_value(name: str) -> str:
    prefix = f'{name}="'
    for line in CONFIG.read_text(encoding="utf-8").splitlines():
        if line.startswith(prefix) and line.endswith('"'):
            return line[len(prefix) : -1]
    raise AssertionError(f"build-config.env declares no {name}")


def resolve(machine: str) -> TextCommandResult:
    return run_command(
        [str(BASH), posix(INSTALL), "--resolve", machine],
        allowed_executables=(str(BASH),),
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        timeout_seconds=30,
    )


def ubuntu_copies_missing_shfmt(text: str) -> list[str]:
    """Find COPY instructions that stage ubuntu.sh without its sibling installer."""
    ubuntu = UBUNTU.relative_to(ROOT).as_posix()
    helper = INSTALL.relative_to(ROOT).as_posix()
    missing = []
    for line in text.replace("\\\n", " ").splitlines():
        words = line.split()
        if not words or words[0].upper() != "COPY":
            continue
        sources = words[1:-1]
        if ubuntu in sources and helper not in sources:
            missing.append(line.strip())
    return missing


def write_stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)


def install(
    machine: str, payload: str, matching: dict[str, str]
) -> tuple[TextCommandResult, list[str]]:
    """Run install mode with stub commands; `matching` maps a digest key to its payload."""
    with tempfile.TemporaryDirectory(prefix="shfmt-install-") as directory:
        root = Path(directory)
        binary = root / "bin"
        binary.mkdir()
        log = root / "calls"
        served = root / "payload"
        served.write_text(payload, encoding="utf-8", newline="\n")
        config = CONFIG.read_text(encoding="utf-8")
        for key, content in matching.items():
            digest = hashlib.sha256(content.encode()).hexdigest()
            config = config.replace(config_value(key), digest)
        (root / "build-config.env").write_text(config, encoding="utf-8", newline="\n")
        record = f'printf "%s %s\\n" "${{0##*/}}" "$*" >> "{posix(log)}"'
        # The script writes to the path that follows -o.
        write_stub(
            binary / "curl",
            f'{record}\nwhile [ "$1" != -o ]; do shift; done\ncat "{posix(served)}" > "$2"',
        )
        write_stub(binary / "install", record)
        write_stub(binary / "sudo", '"$@"')
        # The download stays under TMPDIR, which goes away with this directory.
        write_stub(binary / "rm", "exit 0")
        # PATH holds only what the script needs: a host shfmt would end install mode early.
        for tool in ("awk", "cat", "dirname", "head", "mktemp", "sed", "sha256sum"):
            found = posix(Path(shutil.which(tool) or f"/usr/bin/{tool}"))
            write_stub(binary / tool, f'exec "{found}" "$@"')
        result = run_command(
            [str(BASH), posix(INSTALL), machine],
            allowed_executables=(str(BASH),),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            env={
                "PATH": posix(binary),
                "TMPDIR": posix(root),
                "VMAFX_REPO_ROOT": posix(root),
            },
            cwd=root,
            timeout_seconds=30,
        )
        calls = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
        return result, calls


class ShfmtSetup(unittest.TestCase):
    def test_dockerfiles_copy_the_shared_installer_with_ubuntu_setup(self) -> None:
        git = shutil.which("git") or "git"
        result = run_command(
            [git, "ls-files", "-z", "--", ":(glob)**/Dockerfile*", ":(glob)**/*.Dockerfile"],
            allowed_executables=(git,),
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=30,
        )
        dockerfiles = result.stdout.rstrip("\0").split("\0")
        self.assertTrue(result.stdout)
        for name in dockerfiles:
            with self.subTest(dockerfile=name):
                text = (ROOT / name).read_text(encoding="utf-8")
                self.assertEqual(ubuntu_copies_missing_shfmt(text), [])

    def test_dockerfile_missing_the_shared_installer_is_detected(self) -> None:
        path = ROOT / "docker/dev/ubuntu-26.04.Dockerfile"
        text = path.read_text(encoding="utf-8")
        helper = INSTALL.relative_to(ROOT).as_posix()
        self.assertEqual(ubuntu_copies_missing_shfmt(text), [])
        planted = text.replace(f"{helper} ", "", 1)
        self.assertEqual(
            ubuntu_copies_missing_shfmt(planted),
            ["COPY build-config.env scripts/setup/ubuntu.sh /tmp/"],
        )

    def test_the_pin_is_in_build_config(self) -> None:
        self.assertEqual(config_value("SHFMT_VERSION"), "v3.13.1")

    def test_each_architecture_maps_to_its_own_digest(self) -> None:
        for machine, (asset, digest_key) in CASES.items():
            with self.subTest(machine=machine):
                result = resolve(machine)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), f"{asset} {config_value(digest_key)}")

    def test_an_unknown_architecture_is_refused(self) -> None:
        result = resolve("riscv64")
        self.assertEqual(result.returncode, 2)
        self.assertIn("go install mvdan.cc/sh/v3/cmd/shfmt@v3.13.1", result.stderr)

    def test_an_installed_shfmt_skips_the_architecture_check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shfmt-installed-") as directory:
            temporary = Path(directory)
            binary = temporary / "bin"
            binary.mkdir()
            (binary / "shfmt").write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
            (binary / "shfmt").chmod(0o755)
            marker = temporary / "curl-called"
            (binary / "curl").write_text(
                f"#!/usr/bin/env sh\n: > {posix(marker)}\nexit 1\n", encoding="utf-8"
            )
            (binary / "curl").chmod(0o755)
            env = {
                "PATH": f"{posix(binary)}:/usr/bin:/bin",
                "HOME": os.environ.get("HOME", str(temporary)),
                "VMAFX_REPO_ROOT": posix(ROOT),
            }
            result = run_command(
                [str(BASH), posix(INSTALL), "riscv64"],
                allowed_executables=(str(BASH),),
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                env=env,
                cwd=temporary,
                timeout_seconds=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(marker.exists())

    def test_both_setup_scripts_call_the_shared_installer(self) -> None:
        for script in (UBUNTU, FEDORA):
            with self.subTest(script=script.name):
                text = script.read_text(encoding="utf-8")
                calls = [line.strip() for line in text.splitlines()]
                self.assertIn('bash "$SCRIPT_DIR/install-shfmt.sh"', calls)
                self.assertNotIn("SHFMT_VERSION=", text)
                self.assertNotIn("linux_amd64", text)

    def test_a_matching_digest_installs_the_asset_of_the_machine(self) -> None:
        for machine, (asset, digest_key) in CASES.items():
            with self.subTest(machine=machine):
                payload = f"shfmt for {asset}\n"
                result, calls = install(machine, payload, {digest_key: payload})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 2, calls)
                self.assertTrue(calls[0].startswith("curl "), calls)
                self.assertTrue(
                    calls[0].endswith(
                        " https://github.com/mvdan/sh/releases/download/v3.13.1/"
                        f"shfmt_v3.13.1_linux_{asset}"
                    ),
                    calls,
                )
                self.assertRegex(calls[1], r"^install -m 0755 \S+ /usr/local/bin/shfmt$")

    def test_a_wrong_digest_stops_before_install(self) -> None:
        for machine in CASES:
            with self.subTest(machine=machine):
                result, calls = install(machine, "tampered\n", {})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("digest mismatch", result.stderr)
                self.assertEqual([call.split()[0] for call in calls], ["curl"])


if __name__ == "__main__":
    unittest.main()
