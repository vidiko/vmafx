# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The FFmpeg pins agree with every container default and the release signature."""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import ffmpeg_patch_stack as stack
from scripts.ci import ffmpeg_shared_series_fixture as shared_series
from scripts.ci import test_ffmpeg_patch_workflow_contract as contract
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[2]
CERTIFICATE = ROOT / "scripts/ci/testdata/ffmpeg-fix-series-release-cert.pem"
PIN = re.compile(r'(?m)^FFMPEG_FIX_SERIES_(REPO|TAG)="([^"\s]+)"$')
LITERAL_TAG = re.compile(r"(?m)^[ \t]*(?i:ARG)[ \t]+FFMPEG_TAG=(\S+)")


def mirror_faults(name: str, source: str, tag: str) -> list[str]:
    """Name each literal FFMPEG_TAG default the refresh does not own or that is stale."""
    values = [v.strip("\"'") for v in LITERAL_TAG.findall(source) if "$" not in v]
    faults = [f"{name}: {value}, the pin is {tag}" for value in values if value != tag]
    if values and name not in stack.MIRRORS:
        faults.append(f"{name}: not in MIRRORS")
    return faults


def series_pins() -> dict[str, str]:
    """Return the pinned series repository and tag of build-config.env."""
    pins = dict(PIN.findall((ROOT / "build-config.env").read_text()))
    if set(pins) != {"REPO", "TAG"}:
        raise AssertionError(f"build-config.env series pins: {pins}")
    return pins


def cosign_identity(repo: str, tag: str) -> str:
    """Fetch a local release as *repo* and *tag*; return the identity given to cosign."""
    remote, base, commit = stack.configuration(ROOT)
    with tempfile.TemporaryDirectory() as directory:
        p = Path(directory)
        env = contract._setup_cosign_test_fixture(p, p / "tuf_root.txt")
        # The stubbed download serves this path; SHA256SUMS now lists the tagged name.
        tagged, sha = shared_series.tarball(
            p / "release", base, commit, {"0001-fix.patch": "diff\n"}, tag=tag
        )
        tagged.replace(p / "release" / f"ffmpeg-patches-{shared_series.TAG}.tar.gz")
        (p / "bin/cosign").write_text(
            '#!/bin/sh\n[ "$1" = verify-blob ] || exit 1\n'
            'while [ "$#" -gt 1 ]; do\n'
            '  if [ "$1" = --certificate-identity ]; then\n'
            f'    printf "%s\\n" "$2" >"{p / "identity"}"\n'
            "    exit $?\n  fi\n  shift\ndone\nexit 1\n"
        )
        Path(env["BUILD_CONFIG"]).write_text(
            f'FFMPEG_REMOTE="{remote}"\nFFMPEG_TAG="{base}"\nFFMPEG_COMMIT="{commit}"\n'
            f'FFMPEG_FIX_SERIES_REPO="{repo}"\nFFMPEG_FIX_SERIES_TAG="{tag}"\n'
            f'FFMPEG_FIX_SERIES_SHA256="{sha}"\n'
        )
        run_command(
            [contract.BASH, str(ROOT / "scripts/ci/ffmpeg-shared-series.sh"), "fetch", f"{p}/out"],
            allowed_executables=(contract.BASH,),
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout_seconds=60,
        )
        return (p / "identity").read_text().strip()


def certificate_identity() -> str:
    """Return the URI in the release certificate's subject alternative name."""
    result = run_command(
        ["openssl", "x509", "-noout", "-ext", "subjectAltName", "-in", str(CERTIFICATE)],
        allowed_executables=("openssl",),
        capture_output=True,
        text=True,
        check=True,
        timeout_seconds=10,
    )
    (uri,) = re.findall(r"URI:([^,\s]+)", result.stdout)
    return str(uri)


class MirrorPins(unittest.TestCase):
    """The refresh owns every literal FFMPEG_TAG default in a container file."""

    def test_every_tracked_container_default_is_a_current_mirror(self) -> None:
        """Read the tracked files, not the mirror list, so a new file cannot hide."""
        _, tag, _ = stack.configuration(ROOT)
        listed = run_command(
            ["git", "-C", str(ROOT), "ls-files", "-z", "--", "*Dockerfile*", "*Containerfile*"],
            allowed_executables=("git",),
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=60,
        )
        names = [name for name in listed.stdout.split("\0") if name]
        self.assertLessEqual(set(stack.MIRRORS), set(names))
        faults = [f for n in names for f in mirror_faults(n, (ROOT / n).read_text(), tag)]
        self.assertEqual(faults, [])

    def test_unlisted_and_stale_defaults_are_faults(self) -> None:
        """A matching value does not excuse an unlisted file, nor a listing a stale value."""
        unlisted = mirror_faults("Containerfile.extra", "ARG FFMPEG_TAG=n2.0", "n2.0")
        self.assertEqual(unlisted, ["Containerfile.extra: not in MIRRORS"])
        stale = mirror_faults(stack.MIRRORS[0], 'ARG FFMPEG_TAG="n1.0"', "n2.0")
        self.assertEqual(stale, [f"{stack.MIRRORS[0]}: n1.0, the pin is n2.0"])

    def test_inherited_defaults_are_not_mirrors(self) -> None:
        """A bare or computed argument has no literal default to keep current."""
        source = "ARG FFMPEG_TAG\nARG FFMPEG_TAG=$BASE\n"
        self.assertEqual(mirror_faults("Containerfile.extra", source, "n2.0"), [])


class ReleaseIdentity(unittest.TestCase):
    """cosign is asked for the identity that signed the pinned release."""

    def test_pinned_identity_is_the_certificate_identity(self) -> None:
        """The pins and the Fulcio certificate of the release's SHA256SUMS agree."""
        pins = series_pins()
        self.assertEqual(cosign_identity(pins["REPO"], pins["TAG"]), certificate_identity())

    def test_other_repository_or_tag_is_another_identity(self) -> None:
        """A release of another owner or tag cannot pass for the pinned one."""
        pins, signed = series_pins(), certificate_identity()
        other = "https://github.com/example/ffmpeg-patches"
        self.assertNotEqual(cosign_identity(other, pins["TAG"]), signed)
        self.assertNotEqual(cosign_identity(pins["REPO"], "v0.7.0"), signed)


if __name__ == "__main__":
    unittest.main()
