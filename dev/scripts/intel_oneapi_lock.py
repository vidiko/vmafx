#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Pin the dev image's oneAPI packages and record a tested release from dpkg."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

LOCK = Path(__file__).resolve().with_name("intel-oneapi.lock")
COMPILER = "intel-oneapi-compiler-dpcpp-cpp"
HEADER = """\
# Exact Intel oneAPI packages of dev/Containerfile. Written by a command, not by hand.
# Source: {source}
# Update: dev/scripts/intel_oneapi_lock.py --write-lock COMPILER_VERSION --source BUILD
# (docs/development/dev-mcp.md, section Refresh the Intel oneAPI lock)
"""


def packages(lines: list[str]) -> dict[str, str]:
    """Accept only distinct, exact Intel apt operands, never patterns or options."""
    result: dict[str, str] = {}
    for line in lines:
        if line.startswith("#"):
            continue
        if not re.fullmatch(
            r"intel-(?:basekit|oneapi-[a-z0-9.+-]+)=[0-9]+(?:\.[0-9]+)*-[0-9]+", line
        ):
            raise ValueError(f"invalid Intel package: {line!r}")
        name, version = line.split("=")
        if name in result:
            raise ValueError(f"duplicate package: {name}")
        result[name] = version
    if "intel-basekit" not in result or COMPILER not in result:
        raise ValueError("missing Base Kit or compiler")
    return result


def preferences(locked: dict[str, str]) -> str:
    """Put exact versions first because apt takes the first specific match."""
    records = [
        f"Package: {name}\nPin: version {version}\nPin-Priority: 1001"
        for name, version in locked.items()
    ]
    records.append("Package: intel-oneapi-* intel-basekit*\nPin: version *\nPin-Priority: -1")
    return "\n\n".join(records)


def verify(locked: dict[str, str], installed: dict[str, str]) -> None:
    """Compare installed versions with the complete transaction."""
    if locked != installed:
        missing = sorted(locked.items() - installed.items())
        extra = sorted(installed.items() - locked.items())
        raise ValueError(f"installed oneAPI mismatch: missing {missing}, unexpected {extra}")


def snapshot(lines: list[str]) -> dict[str, str]:
    """Collect exact operands and dependency fields from dpkg-query.

    dpkg also lists names it knows only from the fields of other packages.
    They carry the state "not-installed" and no version.
    """
    rows: dict[str, str] = {}
    for line in lines:
        status, operand, depends = line.split(" ", 2)
        if status == "not-installed":
            continue
        if status != "installed" or operand in rows:
            raise ValueError(f"unexpected dpkg record: {line}")
        rows[operand] = depends.strip(", ")
    return rows


def dependency_text(rows: dict[str, str]) -> str:
    """Write each package and, indented below it, one Intel dependency per line."""
    text = ""
    for operand in sorted(rows):
        needs = [dep.strip() for dep in rows[operand].split(",") if "intel-" in dep]
        text += "".join([f"{operand}\n", *(f"  {dep}\n" for dep in needs)])
    return text


def main() -> None:
    """Render preferences, verify the image or capture a chosen reference install."""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preferences", action="store_true")
    modes.add_argument("--verify", action="store_true")
    modes.add_argument("--write-lock", metavar="COMPILER_VERSION")
    parser.add_argument("--source", help="build the set comes from, for --write-lock")
    args = parser.parse_args()
    if bool(args.write_lock) != bool(args.source):
        parser.error("--write-lock and --source go together")
    if args.preferences:
        print(preferences(packages(LOCK.read_text().splitlines())))
        return
    rows = snapshot(sys.stdin.read().splitlines())
    installed = packages(list(rows))
    if args.verify:
        verify(packages(LOCK.read_text().splitlines()), installed)
        print(f"oneAPI lock matches: {len(installed)} packages, compiler {installed[COMPILER]}")
        return
    if installed[COMPILER] != args.write_lock:
        parser.error(f"expected compiler {args.write_lock}, found {installed[COMPILER]}")
    fixture = LOCK.parents[2] / "scripts/ci/tests/intel-oneapi-depends.txt"
    fixture.write_text(dependency_text(rows))
    header = HEADER.format(source=args.source)
    LOCK.write_text(header + "".join(f"{key}\n" for key in sorted(rows)))


if __name__ == "__main__":
    main()
