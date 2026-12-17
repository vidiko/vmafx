#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Planted-defect recall for the cleanup process-control OSError Semgrep rule.

`vmaf-py-cleanup-process-control-oserror` in `.semgrep.yml` refuses unguarded
process-control calls (`terminate`, `kill`, `send_signal`, `os.kill`, `os.killpg`)
inside `except` handlers and `finally` blocks in `safe_subprocess.py` and its
vendored `rc1-tester` copy. Without an `OSError` guard, a cleanup failure such as
`PermissionError` when Windows refuses `TerminateProcess` on an already-exited
child replaces the exception being handled (PR 3745).

Each test proves one axis of the rule:

- `test_planted_defect_recall`: copies the real `.semgrep.yml` into a temporary
  project, writes `PLANTED_PY` to both `IN_SCOPE` paths, and verifies that each
  reports every unguarded cleanup call and none of the `OSError`-guarded,
  non-process-receiver, `try`-body, or plain calls.
- `test_out_of_scope_path_not_scanned`: writes `PLANTED_PY` to `OUT_OF_SCOPE` and
  one `IN_SCOPE` control path, proving `paths.include` bounds the rule while the
  harness still detects findings in scope.
- `test_real_modules_zero_findings`: scans both real `safe_subprocess` copies at
  `ROOT` and requires zero findings.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci.tests import test_semgrep_vendored_scope as vendored_scope
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
RULE = "vmaf-py-cleanup-process-control-oserror"
IN_SCOPE = (
    "scripts/lib/safe_subprocess.py",
    "tools/rc1-tester/src/vmaf_rc1_tester/_safe_subprocess.py",
)
OUT_OF_SCOPE = "scripts/lib/other_module.py"
PLANTED_PY = """\
import contextlib
import os
import signal


def reap_after_job_failure(transport):
    try:
        transport.assign()
    except BaseException:
        try:
            transport.terminate()  # reported: PR 3745 shape, reaper inlined
        except ProcessLookupError:
            pass
        raise


def cleanup_suppress_narrow(process):
    try:
        process.start()
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            process.kill()  # reported
        raise


def cleanup_named_handler(proc):
    try:
        proc.start()
    except ValueError as exc:
        proc.send_signal(signal.SIGTERM)  # reported
        raise RuntimeError("start failed") from exc


def cleanup_finally(child):
    try:
        child.run()
    finally:
        child.kill()  # reported


def cleanup_os_kill(pid):
    try:
        os.waitpid(pid, 0)
    finally:
        os.kill(pid, signal.SIGKILL)  # reported


def cleanup_dotted(self):
    try:
        self.run()
    except BaseException:
        self.process.terminate()  # reported
        raise


def good_converted(transport):
    try:
        transport.terminate()
    except ProcessLookupError:
        return
    except OSError as exc:
        raise RuntimeError("terminate failed") from exc


def good_suppress(process):
    try:
        process.start()
    except BaseException:
        with contextlib.suppress(OSError):
            process.kill()
        raise


def good_suppress_tuple(process):
    try:
        process.start()
    except BaseException:
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()
        raise


def good_inner_oserror(process):
    try:
        process.start()
    except BaseException:
        try:
            process.kill()
        except OSError:
            pass
        raise


def good_inner_tuple(pid):
    try:
        os.waitpid(pid, 0)
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass


def good_receiver_not_process(job):
    try:
        job.assign()
    except BaseException:
        job.terminate()
        raise


def good_try_body(process):
    try:
        process.kill()
    except ProcessLookupError:
        return


def good_plain(process):
    process.kill()
"""

PLANTED_HITS = tuple(n for n, line in enumerate(PLANTED_PY.splitlines(), 1) if "# reported" in line)


class SemgrepRuleHarness(unittest.TestCase):
    """Shared Semgrep scan and temporary-project harness for `.semgrep.yml` rule tests."""

    rule: str = RULE
    planted_source: str = PLANTED_PY
    temp_prefix: str = "vmafx-semgrep-cpc-"

    def setUp(self) -> None:
        """Prepare the isolated Semgrep launcher from the vendored-scope test helper."""
        self.launcher = vendored_scope.SemgrepVendoredScope("setUp")
        self.launcher.setUp()

    def scan(
        self,
        project: Path,
        targets: list[str],
        *,
        config: str = ".semgrep.yml",
        extra_args: Sequence[str] = (),
    ) -> dict[str, list[int]]:
        """Return finding lines per path for `self.rule`, from `config`."""
        prefix, executable = self.launcher.semgrep_argv(project)
        argv = [
            *prefix,
            "scan",
            f"--config={config}",
            "--json",
            "--quiet",
            "--metrics=off",
            "--disable-version-check",
            "--jobs",
            "1",
            *extra_args,
            *targets,
        ]
        env = dict(os.environ)
        env_dir = Path(tempfile.gettempdir()) / "vmafx-semgrep-env"
        env_dir.mkdir(parents=True, exist_ok=True)
        env.setdefault("XDG_CONFIG_HOME", str(env_dir))
        env.setdefault("SEMGREP_SETTINGS_FILE", str(env_dir / "semgrep-settings.yaml"))
        env.setdefault("SEMGREP_LOG_FILE", str(env_dir / "semgrep.log"))
        proc = run_command(
            argv,
            allowed_executables=(executable,),
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout_seconds=300,
            max_output_bytes=16 * 1_048_576,
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        report = json.loads(proc.stdout)
        # A rule Semgrep cannot load reports no findings at all; fail on it by name.
        rule_errors = [
            error
            for error in report.get("errors", [])
            if "rule" in str(error.get("type", "")).lower()
        ]
        self.assertEqual(rule_errors, [], "Semgrep could not load .semgrep.yml")
        lines: dict[str, list[int]] = {}
        for result in report.get("results", []):
            if result["check_id"].rsplit(".", 1)[-1] == self.rule:
                path = Path(result["path"])
                if path.is_absolute():
                    with contextlib.suppress(ValueError):
                        path = path.relative_to(project)
                lines.setdefault(path.as_posix(), []).append(result["start"]["line"])
        return {path: sorted(found) for path, found in lines.items()}

    def planted_project(
        self,
        rel_paths: Sequence[str],
        *,
        source: str | None = None,
        copy_ignore: bool = False,
    ) -> Path:
        """Create a temporary project with `.semgrep.yml` and planted source at `rel_paths`."""
        temp = tempfile.TemporaryDirectory(prefix=self.temp_prefix)
        self.addCleanup(temp.cleanup)
        project = Path(temp.name)
        shutil.copyfile(ROOT / ".semgrep.yml", project / ".semgrep.yml")
        if copy_ignore:
            shutil.copyfile(ROOT / ".semgrepignore", project / ".semgrepignore")
        content = self.planted_source if source is None else source
        for rel_path in rel_paths:
            target = project / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return project


class SemgrepCleanupProcessControl(SemgrepRuleHarness):
    """Verify recall, path scope, and real-module cleanliness for the cleanup rule."""

    def test_planted_defect_recall(self) -> None:
        """Assert both in-scope paths report all planted defects and no clean cases."""
        self.assertEqual(PLANTED_HITS, (11, 22, 30, 38, 45, 52))
        project = self.planted_project(IN_SCOPE)
        lines = self.scan(project, list(IN_SCOPE))
        for path in IN_SCOPE:
            self.assertEqual(
                lines.get(path),
                list(PLANTED_HITS),
                f"{path} must report each unguarded cleanup call and none of the clean cases",
            )
        self.assertEqual(set(lines), set(IN_SCOPE))

    def test_out_of_scope_path_not_scanned(self) -> None:
        """Assert `OUT_OF_SCOPE` has no findings while an `IN_SCOPE` control still reports."""
        project = self.planted_project((OUT_OF_SCOPE, IN_SCOPE[0]))
        out_lines = self.scan(project, [OUT_OF_SCOPE])
        self.assertEqual(
            out_lines,
            {},
            f"out-of-scope path must not be reported by {RULE}: {out_lines}",
        )
        in_lines = self.scan(project, [IN_SCOPE[0]])
        self.assertEqual(in_lines.get(IN_SCOPE[0]), list(PLANTED_HITS))

    def test_real_modules_zero_findings(self) -> None:
        """Assert zero findings when scanning both real `safe_subprocess` copies."""
        lines = self.scan(ROOT, list(IN_SCOPE))
        self.assertEqual(
            lines,
            {},
            f"unexpected findings for rule {RULE} in real modules: {lines}",
        )


if __name__ == "__main__":
    unittest.main()
