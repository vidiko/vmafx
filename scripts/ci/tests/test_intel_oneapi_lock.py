# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Offline regression tests for the dev image's Intel apt transaction."""

from __future__ import annotations

import io
import re
import sys
import unittest
from fnmatch import fnmatchcase
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "dev/scripts"))
import intel_oneapi_lock as lock  # noqa: E402

CONTAINERFILE = ROOT / "dev/Containerfile"
OLD_INSTALL = """RUN apt-get --error-on=any -o Acquire::Retries=30 update && apt-get install -y --no-install-recommends \\
    intel-basekit"""


def check_install(text: str) -> None:
    """Reject bare toolkit packages even in a second, continued RUN."""
    for command in re.split(r"[;&|\n]", text.replace("\\\n", " ")):
        if command.lstrip().startswith("#"):
            continue
        install = re.search(r"\bapt(?:-get)?\b.*?\binstall\s+(.*)", command)
        if install and re.search(
            r"""(?:^|[\s'"])intel-(?:basekit|oneapi-)[\w.+-]*(?![\w.+=-])""", install[1]
        ):
            raise ValueError(f"unlocked Intel install: {command.strip()}")


class ContainerTest(unittest.TestCase):
    """The cached SDK stage must consume the lock and check the result."""

    def test_container(self) -> None:
        """Check the real install, including both sides of apt."""
        text = CONTAINERFILE.read_text()
        check_install(text)
        self.assertIn("install-intel-oneapi.sh --mode=repo", text)
        self.assertIn("intel_oneapi_lock.py --preferences > /etc/apt/preferences.d/", text)
        self.assertIn("mapfile -t packages < <(grep -v '^#' /tmp/intel-oneapi.lock)", text)
        self.assertIn("/opt/intel/oneapi/compiler/latest/bin/icpx --version", text)
        self.assertIn('apt-get install -y --no-install-recommends "${packages[@]}"', text)
        self.assertIn(
            "'intel-basekit*' 'intel-oneapi-*' | python3 /tmp/intel_oneapi_lock.py --verify", text
        )

    def test_floating_install(self) -> None:
        """Plant the original command and a quoted compiler beside the lock."""
        for line in (OLD_INSTALL, 'RUN apt install "intel-oneapi-compiler-dpcpp-cpp"'):
            with self.assertRaisesRegex(ValueError, "unlocked Intel install"):
                check_install(CONTAINERFILE.read_text() + "\n" + line)

    def test_other_packages(self) -> None:
        """Explicit versions and separately pinned drivers are outside this guard."""
        check_install("RUN apt-get install intel-basekit=2025.3.2-19 intel-ocloc")


def numeric(version: str) -> tuple[tuple[int, ...], int]:
    """Compare the fixture's numeric upstream components, then Debian revision."""
    upstream, _, revision = version.partition("-")
    return tuple(map(int, upstream.split("."))), int(revision or "0")


def read_dependencies() -> dict[str, str]:
    """Map each recorded package to its Intel dependencies, comma-separated as in dpkg."""
    fixture: dict[str, list[str]] = {}
    needs: list[str] = []
    for line in Path(__file__).with_name("intel-oneapi-depends.txt").read_text().splitlines():
        if line.startswith("  "):
            needs.append(line.strip())
        else:
            needs = fixture.setdefault(line, [])
    return {operand: ", ".join(deps) for operand, deps in fixture.items()}


def check_dependencies(locked: dict[str, str], fixture: dict[str, str]) -> None:
    """Check all Intel edges, refusing unfamiliar relationship syntax."""
    for parent, requires in fixture.items():
        for dep in requires.split(","):
            if "intel-" not in dep:
                continue
            match = re.fullmatch(r"(intel-[\w.+-]+)(?: \(>= ([\d.-]+)\))?", dep.strip())
            if not match:
                raise ValueError(f"unsupported dependency: {dep}")
            name, minimum = match.groups()
            if name not in locked or (minimum and numeric(locked[name]) < numeric(minimum)):
                raise ValueError(f"{parent} requires {dep.strip()}")
    if set(fixture) != {f"{name}={version}" for name, version in locked.items()}:
        raise ValueError("fixture does not match lock")


def priority(prefs: str, package: str, version: str) -> int:
    """Apply the first matching specific record, with apt's ordinary default."""
    for record in prefs.strip().split("\n\n"):
        names, pin, value = record.splitlines()
        patterns = names.removeprefix("Package: ").split()
        if any(fnmatchcase(package, p) for p in patterns) and fnmatchcase(
            version, pin.removeprefix("Pin: version ")
        ):
            return int(value.removeprefix("Pin-Priority: "))
    return 500


class LockTest(unittest.TestCase):
    """Use only the selected Intel package records, without a network or apt."""

    def setUp(self) -> None:
        """Load the real operands and their version-specific dependency fields."""
        self.locked = lock.packages(lock.LOCK.read_text().splitlines())
        self.fixture = read_dependencies()

    def test_complete(self) -> None:
        """Cover every package, including architecture-independent components."""
        check_dependencies(self.locked, self.fixture)

    def test_missing_and_old(self) -> None:
        """Deleting a transitive package or lowering a required build must fail."""
        cases = (("intel-oneapi-common-vars", None), ("intel-oneapi-base-toolkit", "2025.3.1-99"))
        for name, version in cases:
            broken = self.locked.copy()
            if version:
                broken[name] = version
            else:
                del broken[name]
            with self.assertRaisesRegex(ValueError, f"requires {name}"):
                check_dependencies(broken, self.fixture)

    def test_stale_fixture(self) -> None:
        """A missing record or an unsupported Intel constraint cannot pass silently."""
        with self.assertRaisesRegex(ValueError, "fixture does not match"):
            check_dependencies(self.locked, {})
        with self.assertRaisesRegex(ValueError, "unsupported dependency"):
            check_dependencies(self.locked, {"test": "intel-oneapi-new (<< 2)"})

    def test_preferences(self) -> None:
        """Offer newer builds and unseen package names alongside all locked versions."""
        prefs = lock.preferences(self.locked)
        for name, version in self.locked.items():
            self.assertEqual(priority(prefs, name, version), 1001, name)
            self.assertEqual(priority(prefs, name, "2099.1.0-1"), -1, name)
        for name in ("intel-oneapi-new", "intel-basekit-next"):
            self.assertEqual(priority(prefs, name, "2099.1.0-1"), -1, name)
        self.assertEqual(priority(prefs, "intel-ocloc", "1.0-1"), 500)

    def test_refusal_first(self) -> None:
        """A wildcard refusal before the exact match would block the locked version."""
        prefs = lock.preferences(self.locked)
        exact, refusal = prefs.rsplit("\n\n", 1)
        reversed_prefs = f"{refusal}\n\n{exact}"
        self.assertEqual(priority(reversed_prefs, lock.COMPILER, self.locked[lock.COMPILER]), -1)

    def test_verify(self) -> None:
        """Reject a changed, missing or additional package after installation."""
        lock.verify(self.locked, self.locked)
        missing = self.locked.copy()
        del missing["intel-oneapi-common-vars"]
        for broken in (
            missing,
            self.locked | {"intel-basekit": "1-1"},
            self.locked | {"intel-oneapi-new": "1-1"},
        ):
            with self.assertRaisesRegex(ValueError, "installed oneAPI"):
                lock.verify(self.locked, broken)

    def test_refresh(self) -> None:
        """The dpkg capture round-trips the fixture and rejects incomplete installs."""
        rows = [f"installed {name} , {deps}" for name, deps in self.fixture.items()]
        self.assertEqual(lock.snapshot(rows), self.fixture)
        known_name = "not-installed intel-oneapi-dpcpp-cpp-compiler= , "
        self.assertEqual(lock.snapshot([*rows, known_name]), self.fixture)
        with self.assertRaisesRegex(ValueError, "unexpected dpkg"):
            lock.snapshot([*rows, "unpacked intel-oneapi-new=1-1 , "])

    def test_write_lock(self) -> None:
        """A chosen compiler reproduces both files. A different build writes neither."""
        data = "".join(f"installed {key} , {deps}\n" for key, deps in self.fixture.items())
        source = lock.LOCK.read_text().splitlines()[1].removeprefix("# Source: ")
        version = self.locked[lock.COMPILER]
        argv = ["intel_oneapi_lock.py", "--source", source, "--write-lock", version]
        with (
            patch.object(sys, "argv", argv),
            patch.object(sys, "stdin", io.StringIO(data)),
            patch.object(sys, "stderr", io.StringIO()),
            patch.object(Path, "write_text", autospec=True) as write,
        ):
            lock.main()
            fixture = Path(__file__).with_name("intel-oneapi-depends.txt")
            write.assert_any_call(fixture, fixture.read_text())
            write.assert_any_call(lock.LOCK, lock.LOCK.read_text())
            write.reset_mock()
            argv[-1] = "2099.1.0-1"
            sys.stdin.seek(0)
            with self.assertRaises(SystemExit):
                lock.main()
            write.assert_not_called()

    def test_source_is_required(self) -> None:
        """A lock names the build it came from, so a refresh without one stops."""
        self.assertRegex(lock.LOCK.read_text(), r"(?m)^# Source: .*run [0-9]+")
        argv = ["intel_oneapi_lock.py", "--write-lock", "1-1"]
        with patch.object(sys, "argv", argv), patch.object(sys, "stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                lock.main()
            self.assertIn("--source", err.getvalue())

    def test_invalid_operands(self) -> None:
        """Never pass a wildcard, duplicate, driver, option or empty lock to apt."""
        lines = lock.LOCK.read_text().splitlines()
        for bad in ("intel-basekit=*", lines[-1], "intel-ocloc=1-1", "--allow-unauthenticated"):
            with self.assertRaises(ValueError):
                lock.packages([*lines, bad])
        with self.assertRaisesRegex(ValueError, "missing Base Kit"):
            lock.packages([])
