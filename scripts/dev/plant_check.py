#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Prove a test against a planted defect, and prove that each build compiled what it claims.

A planted-case check builds and tests the clean tree, plants the defect, rebuilds and expects
the test to fail, then restores the source, rebuilds and expects the test to pass again. Each
build can silently keep an old object: a source restored with an old modification time leaves
the planted object in place, so the "restored" run tests the planted code.

This helper runs the three steps on a git work tree and hashes every named object after each
build:

- clean: build, hash, test; the test must pass;
- plant: ``git apply <patch>``, build, hash, test; every object must differ from the clean
  one and the test must fail;
- restore: ``git apply -R <patch>`` (git writes the files anew), build, hash, test; every
  object must equal the clean one and the test must pass.

GCC LTO objects differ on every compile, so the helper stops after the clean build when a
named object carries LTO bytecode. The restore always runs once the patch is applied.
Exit 0: proved. Exit 1: a check failed.
Exit 2: refused before any build (dirty file under the patch, patch that does not apply,
patch that renames or copies a file, command not found, empty object path).
See docs/development/plant-check.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.lib.safe_subprocess import CommandTimedOut
from scripts.lib.safe_subprocess import run as run_command

GIT_TIMEOUT_S = 120
MAX_OBJECTS = 64
# GCC names its LTO bytecode sections .gnu.lto_*; their bytes differ on every compile unless
# -frandom-seed is given, so a byte comparison of two builds of the same source cannot match.
GCC_LTO_SECTION = b".gnu.lto_"
NUMSTAT_FIELDS = 3  # added, deleted, path
STATUS_PREFIX = 3  # "XY " before the path in git status --porcelain
PLANT_NOT_APPLIED = (
    "plant did not apply after the clean build (did the build rewrite a file it touches?)"
)


class Refusal(Exception):
    """A reason to stop before any build, reported with exit code 2."""


@dataclass(frozen=True)
class Config:
    repo: Path
    build_dir: Path
    objects: tuple[str, ...]
    plant: Path
    build_cmd: tuple[str, ...]
    test_cmd: tuple[str, ...]
    timeout_s: float


@dataclass
class Step:
    name: str
    build_rc: int = -1
    test_rc: int = -1
    hashes: dict[str, str | None] = field(default_factory=dict)
    lto: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "build_rc": self.build_rc,
            "test_rc": self.test_rc,
            "hashes": self.hashes,
        }


def resolve(argv: Sequence[str], cwd: Path) -> tuple[str, ...]:
    """The argument list with an absolute program; Refusal when it is not found.

    A program path with a separator (``./build/test_x``) is taken relative to ``cwd``, where the
    command runs; a bare name is looked up on PATH."""
    if not argv:
        raise Refusal("empty command")
    name = argv[0]
    if "/" in name or os.sep in name:
        candidate = (cwd / name).resolve()
        program = str(candidate) if os.access(candidate, os.X_OK) and candidate.is_file() else None
    else:
        program = shutil.which(name)
    if program is None:
        raise Refusal(f"command not found: {name}")
    return (program, *argv[1:])


def run(argv: Sequence[str], cwd: Path, timeout_s: float) -> int:
    """Return code of one command; a timeout reads as 124.

    The output goes to the null device. The helper reads only return codes, and captured
    output is bounded (4 MiB in safe_subprocess), which would stop a long build mid-cycle."""
    with Path(os.devnull).open("w", encoding="utf-8") as sink:
        try:
            result = run_command(
                list(argv),
                allowed_executables=(argv[0],),
                cwd=cwd,
                stdout=sink,
                stderr=sink,
                text=True,
                errors="replace",
                timeout_seconds=timeout_s,
            )
        except CommandTimedOut:
            return 124
    return result.returncode


def git(repo: Path, *args: str) -> tuple[int, str]:
    """Return code and standard output of one git command in the work tree.

    Undecodable bytes survive as surrogate escapes, so a path read here can be passed back."""
    program = resolve(["git"], repo)[0]
    result = run_command(
        [program, "-C", str(repo), *args],
        allowed_executables=(program,),
        capture_output=True,
        text=True,
        errors="surrogateescape",
        timeout_seconds=GIT_TIMEOUT_S,
    )
    return result.returncode, str(result.stdout)


def numstat_paths(out: str) -> list[str]:
    """Paths in ``git apply --numstat -z`` output: ``added TAB deleted TAB path NUL`` per file."""
    rows = [field.split("\t", NUMSTAT_FIELDS - 1) for field in out.split("\0") if field]
    return [row[-1] for row in rows if len(row) == NUMSTAT_FIELDS and row[-1]]


def patch_files(repo: Path, plant: Path) -> list[str]:
    """Paths the patch touches; Refusal when it does not apply, renames or copies, or is empty.

    ``git apply --numstat`` names only the destination of a rename or copy, so the source would
    escape the uncommitted-change check; a plant is an edit in place, and such patches are
    refused."""
    rc, _ = git(repo, "apply", "--check", str(plant))
    if rc != 0:
        raise Refusal(f"patch does not apply to the work tree: {plant}")
    rc, summary = git(repo, "apply", "--summary", str(plant))
    if rc != 0 or any(
        line.lstrip().startswith(("rename ", "copy ")) for line in summary.splitlines()
    ):
        raise Refusal(
            f"patch renames or copies a file; write the plant as an edit in place: {plant}"
        )
    rc, out = git(repo, "apply", "--numstat", "-z", str(plant))
    files = numstat_paths(out)
    if rc != 0 or not files:
        raise Refusal(f"patch touches no file: {plant}")
    return files


def refuse_dirty(repo: Path, files: Sequence[str]) -> None:
    """Refusal when a file under the patch has uncommitted changes (the restore would lose them).

    Paths are literal pathspecs, so a name with glob characters matches only itself."""
    rc, out = git(
        repo,
        "--literal-pathspecs",
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=no",
        "--",
        *files,
    )
    if rc != 0:
        raise Refusal(f"git status failed in {repo}")
    dirty = [entry[STATUS_PREFIX:] for entry in out.split("\0") if len(entry) > STATUS_PREFIX]
    if dirty:
        raise Refusal("uncommitted changes in files the patch touches: " + ", ".join(dirty))


def digest(path: Path) -> str | None:
    """SHA-256 of a file, or None when it does not exist."""
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def holds_gcc_lto(path: Path) -> bool:
    """Whether an object file carries GCC LTO bytecode sections."""
    return path.is_file() and GCC_LTO_SECTION in path.read_bytes()


def build_and_test(config: Config, name: str) -> Step:
    """One step: build the objects, hash them, run the test."""
    step = Step(name)
    step.build_rc = run(config.build_cmd, config.repo, config.timeout_s)
    step.hashes = {obj: digest(config.build_dir / obj) for obj in config.objects}
    step.lto = tuple(obj for obj in config.objects if holds_gcc_lto(config.build_dir / obj))
    step.test_rc = run(config.test_cmd, config.repo, config.timeout_s)
    return step


def cycle(config: Config) -> tuple[list[Step], bool, list[str]]:
    """Run clean, plant and restore; the restore runs whenever the patch was applied.

    Returns the steps run, whether the tree was restored (or never planted), and failures
    that no step records, such as a plant that stopped applying after the clean build."""
    steps = [build_and_test(config, "clean")]
    if steps[0].build_rc != 0 or steps[0].test_rc != 0 or steps[0].lto:
        return steps, True, []
    rc, _ = git(config.repo, "apply", str(config.plant))
    if rc != 0:
        return steps, True, [PLANT_NOT_APPLIED]
    try:
        steps.append(build_and_test(config, "plant"))
    finally:
        restored = git(config.repo, "apply", "-R", str(config.plant))[0] == 0
    if restored:
        steps.append(build_and_test(config, "restore"))
    return steps, restored, []


def build_failures(steps: Sequence[Step]) -> list[str]:
    """Failed builds and objects a build did not produce."""
    found = [f"{s.name} build failed (rc {s.build_rc})" for s in steps if s.build_rc != 0]
    found += [
        f"object missing after the {s.name} build: {o}"
        for s in steps
        for o, h in s.hashes.items()
        if h is None
    ]
    return found


def plant_failures(clean: Step, plant: Step) -> list[str]:
    """The plant must change every object and make the test fail."""
    found = [
        f"plant not compiled into {o}" for o, h in plant.hashes.items() if h == clean.hashes[o]
    ]
    if plant.test_rc == 0:
        found.append("planted test passed: the test does not catch the plant")
    return found


def restore_failures(clean: Step, back: Step) -> list[str]:
    """The restore must rebuild every object to its clean bytes and make the test pass.

    The hash check comes first: a stale object makes the test fail too, and the hash names
    the build as the cause instead of the fix."""
    found = [
        f"restored build differs from the clean build: {o}"
        for o, h in back.hashes.items()
        if h != clean.hashes[o]
    ]
    if back.test_rc != 0:
        found.append(f"restored test failed (rc {back.test_rc})")
    return found


STEP_NAMES = ("clean", "plant", "restore")


def failures(steps: Sequence[Step], restored: bool, notes: Sequence[str] = ()) -> list[str]:
    """Every failed check, in the order the steps ran; proved needs all three steps."""
    clean = steps[0]
    found = build_failures(steps)
    found += notes
    if clean.test_rc != 0:
        found.append(f"clean test failed (rc {clean.test_rc})")
    found += [
        f"object holds GCC LTO bytecode, which differs on every compile: {o} "
        "(build without LTO, e.g. meson configure -Db_lto=false, or with -frandom-seed)"
        for o in clean.lto
    ]
    if not restored:
        found.append("restore failed: the work tree still holds the plant")
    ran = {step.name: step for step in steps}
    if "plant" in ran:
        found += plant_failures(clean, ran["plant"])
    if "restore" in ran:
        found += restore_failures(clean, ran["restore"])
    if not found and tuple(ran) != STEP_NAMES:
        found.append("the check stopped before all three steps ran: " + ", ".join(ran))
    return found


DESCRIPTION = "Prove a test against a planted defect, and prove that each build compiled it."


def parse(argv: Sequence[str]) -> Config:
    """Configuration from the command line: options, then ``--`` and the test command."""
    args = list(argv)
    if "--" not in args:
        raise Refusal("missing '--' before the test command")
    split = args.index("--")
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("--repo", type=Path, default=Path(), help="git work tree (default .)")
    parser.add_argument("--build-dir", type=Path, required=True, help="ninja build directory")
    parser.add_argument(
        "--object",
        action="append",
        required=True,
        dest="objects",
        help="object path relative to the build directory; repeat for more",
    )
    parser.add_argument("--plant", type=Path, required=True, help="patch that plants the defect")
    parser.add_argument(
        "--build-cmd",
        help="build command (default: a full ninja -C <build-dir> build, so binaries relink)",
    )
    parser.add_argument("--timeout", type=float, default=1800.0, help="seconds per build or test")
    opts = parser.parse_args(args[:split])
    if len(opts.objects) > MAX_OBJECTS:
        raise Refusal(f"at most {MAX_OBJECTS} objects")
    if any(not name.strip() for name in opts.objects):
        raise Refusal("empty --object path: name the object file the plant compiles into")
    repo = opts.repo.resolve()
    build_dir = opts.build_dir if opts.build_dir.is_absolute() else repo / opts.build_dir
    build = shlex.split(opts.build_cmd) if opts.build_cmd else ["ninja", "-C", str(build_dir)]
    return Config(
        repo,
        build_dir,
        tuple(opts.objects),
        opts.plant.resolve(),
        resolve(build, repo),
        resolve(args[split + 1 :], repo),
        opts.timeout,
    )


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config = parse(sys.argv[1:] if argv is None else argv)
        refuse_dirty(config.repo, patch_files(config.repo, config.plant))
    except Refusal as error:
        print(json.dumps({"verdict": "refused", "reason": str(error)}))
        return 2
    steps, restored, notes = cycle(config)
    found = failures(steps, restored, notes)
    report = {
        "verdict": "proved" if not found else "failed",
        "failures": found,
        "steps": {step.name: step.as_dict() for step in steps},
    }
    print(json.dumps(report, indent=2))
    return 0 if not found else 1


if __name__ == "__main__":
    raise SystemExit(main())
