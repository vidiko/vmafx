#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""An apt index refresh rides out a mirror answering 503, then fails by name (ADR-3660).

A loopback repository answers 503 for the first N InRelease requests and 404 after
that, so apt falls back to the unsigned Release file of a `[trusted=yes]` source.
apt-get runs unprivileged against a private state tree, and the retry delay cap is
0 s, so the retry count decides the result, not wall time.
"""

from __future__ import annotations

import getpass
import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.ci.check_job_timeout_budget import APT_ACQUIRE_RETRIES  # noqa: E402
from scripts.lib.http_stand_in import StandIn  # noqa: E402
from scripts.lib.safe_subprocess import TextCommandResult  # noqa: E402
from scripts.lib.safe_subprocess import run as run_command  # noqa: E402

SUITE = "resolute"
DISTS = f"/ubuntu/dists/{SUITE}"
INRELEASE = f"{DISTS}/InRelease"
PACKAGES = "main/binary-amd64/Packages"
# apt retries a 503 only when the answer carries a body (apt methods/basehttp.cc);
# StandIn sends one with every error status.
SERVICE_UNAVAILABLE = 503
MISSING = 404
# The value every refresh carried before ADR-3660: 1 + 2 + 4 s of retries.
OLD_RETRIES = 3
APT_FAILED = 100
APT_TIMEOUT_S = 120
SKIP_REASON = (
    "apt-get not on PATH: the retry window is measured on Debian/Ubuntu hosts "
    "(Tooling Tests on ubuntu-26.04)"
)


def release_text() -> bytes:
    """Release file listing one empty Packages index."""
    digest = hashlib.sha256(b"").hexdigest()
    return (
        f"Origin: stub\nSuite: {SUITE}\nCodename: {SUITE}\nArchitectures: amd64\n"
        "Components: main\nDate: Thu, 10 Dec 2026 00:00:00 UTC\nSHA256:\n"
        f" {digest} 0 {PACKAGES}\n"
    ).encode("ascii")


def stub_repository(fails: int) -> StandIn:
    """Repository whose InRelease answers 503 `fails` times, then 404."""
    return StandIn(
        [SERVICE_UNAVAILABLE] * fails,
        bodies={f"{DISTS}/Release": release_text(), f"{DISTS}/{PACKAGES}": b""},
        unlisted_status=MISSING,
    )


def private_tree(root: Path, base: str) -> list[str]:
    """Create a private apt state tree under `root`; return the -o pairs that select it."""
    for sub in ("lists/partial", "cache/archives/partial", "etc/apt.conf.d", "etc/preferences.d"):
        (root / sub).mkdir(parents=True)
    (root / "etc/sources.list.d").mkdir()
    sources = root / "etc/sources.list"
    sources.write_text(f"deb [trusted=yes] {base}/ubuntu {SUITE} main\n", encoding="utf-8")
    settings = {
        "Dir::Etc": f"{root}/etc",
        "Dir::Etc::sourcelist": str(sources),
        "Dir::Etc::sourceparts": f"{root}/etc/sources.list.d",
        "Dir::Etc::parts": f"{root}/etc/apt.conf.d",
        "Dir::State": str(root),
        "Dir::State::Lists": f"{root}/lists",
        "Dir::Cache": f"{root}/cache",
        "Dir::Cache::archives": f"{root}/cache/archives",
        "Debug::NoLocking": "true",
        "APT::Sandbox::User": getpass.getuser(),
        "APT::Architecture": "amd64",
        "Acquire::http::Proxy::127.0.0.1": "DIRECT",
        "Acquire::Retries::Delay::Maximum": "0",
    }
    options: list[str] = []
    for key, value in settings.items():
        options += ["-o", f"{key}={value}"]
    return options


def refresh(base: str, retries: int) -> TextCommandResult:
    """Run one unprivileged apt index refresh against the stub at `base`, in the C locale."""
    with tempfile.TemporaryDirectory(prefix="apt-retry-window-") as scratch:
        argv = [
            "apt-get",
            *private_tree(Path(scratch), base),
            "--error-on=any",
            "-o",
            f"Acquire::Retries={retries}",
            "update",
        ]
        return run_command(
            argv,
            allowed_executables=("apt-get",),
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout_seconds=APT_TIMEOUT_S,
        )


@unittest.skipIf(shutil.which("apt-get") is None, SKIP_REASON)
class AptRetryWindowTests(unittest.TestCase):
    """The pinned retry count turns a 503 burst into success, up to its bound."""

    def measure(self, fails: int, retries: int) -> tuple[TextCommandResult, int, str]:
        """Refresh against a stub failing `fails` times; return result, InRelease count, URL."""
        with stub_repository(fails) as server:
            result = refresh(server.base, retries)
            return result, server.requests.count(INRELEASE), server.url(INRELEASE)

    def test_burst_inside_the_window_succeeds(self) -> None:
        """Positive: five 503 answers cost five retries, then the index arrives."""
        result, requests, _ = self.measure(5, APT_ACQUIRE_RETRIES)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(requests, 6)

    def test_last_retry_succeeds(self) -> None:
        """Boundary: a burst as long as the retry count ends on the last retry."""
        result, requests, _ = self.measure(APT_ACQUIRE_RETRIES, APT_ACQUIRE_RETRIES)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(requests, APT_ACQUIRE_RETRIES + 1)

    def test_burst_past_the_window_fails_by_name(self) -> None:
        """Negative: one 503 past the window fails the refresh and names the file."""
        result, requests, url = self.measure(APT_ACQUIRE_RETRIES + 1, APT_ACQUIRE_RETRIES)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, APT_FAILED, output)
        self.assertEqual(requests, APT_ACQUIRE_RETRIES + 1)
        self.assertIn(f"Failed to fetch {url}", output)
        self.assertIn(str(SERVICE_UNAVAILABLE), output)

    def test_old_retry_count_fails_the_same_burst(self) -> None:
        """Planted old value: three retries do not outlast five 503 answers."""
        result, requests, url = self.measure(5, OLD_RETRIES)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, APT_FAILED, output)
        self.assertEqual(requests, OLD_RETRIES + 1)
        self.assertIn(f"Failed to fetch {url}", output)


if __name__ == "__main__":
    unittest.main()
