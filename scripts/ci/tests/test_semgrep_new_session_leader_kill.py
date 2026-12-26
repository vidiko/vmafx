#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Planted-defect recall for the new-session leader-only kill Semgrep rule.

`vmaf-py-new-session-leader-only-kill` in `.semgrep.yml` refuses `.kill()`,
`.terminate()`, `.send_signal(...)` and `os.kill(proc.pid, ...)` on a child
process started in its own session (`start_new_session=True`) or process group
(`process_group=...`) unless the same function also signals that child's group
(`signal_process_group` or `os.killpg` with `proc.pid`, `os.getpgid(proc.pid)`,
or a local name assigned from either). Signalling only the leader, or an
unrelated process group, leaves detached descendants running and holding pipes
open (PR 3745).

Reuses `SemgrepRuleHarness` from `test_semgrep_cleanup_process_control` and
`SemgrepVendoredScope` from `test_semgrep_vendored_scope`.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci.tests import test_semgrep_cleanup_process_control as cleanup_harness
from scripts.ci.tests import test_semgrep_vendored_scope as vendored_scope

ROOT = Path(__file__).resolve().parents[3]
RULE = "vmaf-py-new-session-leader-only-kill"
HOOK_ID = "test-semgrep-new-session-leader-kill"
PLANTED_PATHS = (
    "scripts/ci/planted_leader_kill.py",
    "tools/planted_leader_kill.py",
)
PLANTED_PY = """\
import asyncio
import contextlib
import os
import signal
import subprocess
from subprocess import Popen

from scripts.lib import safe_subprocess
from scripts.lib.safe_subprocess import signal_process_group


def bad_popen_start_new_session(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()  # reported
        raise


def bad_with_popen_start_new_session(cmd):
    with Popen(cmd, start_new_session=True) as proc:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()  # reported
            raise


async def bad_asyncio_start_new_session(cmd):
    proc = await asyncio.create_subprocess_exec(*cmd, start_new_session=True)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except TimeoutError:
        proc.kill()  # reported
        raise


def bad_popen_process_group(cmd):
    proc = subprocess.Popen(cmd, process_group=0)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()  # reported
        raise


def bad_with_popen_process_group(cmd):
    with subprocess.Popen(cmd, process_group=0) as proc:
        proc.terminate()  # reported


async def bad_asyncio_process_group(cmd):
    proc = await asyncio.create_subprocess_exec(*cmd, process_group=0)
    proc.terminate()  # reported


def bad_popen_process_group_send_signal(cmd):
    proc = subprocess.Popen(cmd, process_group=0)
    proc.send_signal(signal.SIGKILL)  # reported


def good_os_killpg(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.kill()
        raise


def good_signal_process_group(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            signal_process_group(proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            proc.kill()
        raise


def good_no_new_session(cmd):
    proc = subprocess.Popen(cmd)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise


def good_spawn_only(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    return proc


def good_kill_in_different_function(proc):
    proc.kill()
"""

NEGATIVE_PY = """\
import asyncio
import contextlib
import os
import signal
import subprocess
from os import killpg
from subprocess import Popen

from scripts.lib import safe_subprocess
from scripts.lib.safe_subprocess import signal_process_group


def clean_os_killpg_before_kill(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.kill()


def clean_os_killpg_getpgid_before_kill(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    proc.kill()


def clean_local_pid_signal_process_group(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    pid = proc.pid
    signal_process_group(pid, signal.SIGKILL)
    proc.kill()


def clean_local_pgid_bare_killpg_and_send_signal(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(signal.SIGQUIT)
    pgid = os.getpgid(proc.pid)
    killpg(pgid, signal.SIGKILL)
    proc.kill()


def clean_with_popen_signal_process_group(cmd):
    with Popen(cmd, start_new_session=True) as proc:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            signal_process_group(proc.pid, signal.SIGKILL)
            proc.terminate()


async def clean_asyncio_qualified_signal_process_group(cmd):
    proc = await asyncio.create_subprocess_exec(*cmd, start_new_session=True)
    with contextlib.suppress(OSError):
        safe_subprocess.signal_process_group(proc.pid, signal.SIGKILL)
    proc.kill()


def clean_process_group_with_killpg(cmd):
    proc = subprocess.Popen(cmd, process_group=0)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.kill()


def clean_default_session(cmd):
    proc = subprocess.Popen(cmd)
    proc.kill()


def clean_explicit_false_and_none(cmd):
    first = subprocess.Popen(cmd, start_new_session=False)
    first.kill()
    second = subprocess.Popen(cmd, process_group=None)
    second.terminate()


def clean_negative_process_group(cmd):
    # process_group=-1 makes no group: CPython calls setpgid only for values >= 0.
    proc = subprocess.Popen(cmd, process_group=-1)
    proc.kill()


def clean_alias_reused_after_group_signal(cmd, other_pid):
    # The first killpg names this child's group; reusing the alias later keeps that.
    proc = subprocess.Popen(cmd, start_new_session=True)
    gid = proc.pid
    os.killpg(gid, signal.SIGKILL)
    gid = other_pid
    os.killpg(gid, signal.SIGKILL)
    proc.kill()


def spawn_detached(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    return proc


def stop_elsewhere(proc):
    proc.kill()


def clean_zero_probe_then_group_signal(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.killpg(proc.pid, 0)
    os.killpg(proc.pid, signal.SIGTERM)
    proc.kill()


def clean_send_signal_zero_probe(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(0)
    return proc


def clean_send_signal_zero_constant_probe(cmd):
    probe = 0
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(probe)
    return proc


def clean_send_signal_zero_keyword_probe(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(signal=0)
    return proc


def clean_send_signal_zero_sig_keyword_probe(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(sig=0)
    return proc
"""

BOUNDARY_PY = """\
import asyncio
import os
import signal
import subprocess
import subprocess as sp

from scripts.lib.safe_subprocess import signal_process_group


def send_signal_does_not_count_as_group_kill(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(signal.SIGQUIT)  # reported
    proc.kill()  # reported


def send_signal_only_without_kill(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(signal.SIGQUIT)  # reported


def killpg_other_pid_does_not_exempt_child(cmd, other_pid):
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.killpg(other_pid, signal.SIGKILL)
    proc.kill()  # reported


def signal_process_group_other_child_does_not_exempt(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    other = subprocess.Popen(cmd, start_new_session=True)
    signal_process_group(other.pid, signal.SIGKILL)
    other.kill()
    proc.kill()  # reported


def local_pid_of_other_child_does_not_exempt(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    other = subprocess.Popen(cmd, start_new_session=True)
    pid = other.pid
    signal_process_group(pid, signal.SIGKILL)
    proc.kill()  # reported


def kill_of_non_detached_sibling_variable(cmd):
    detached = subprocess.Popen(cmd, start_new_session=True)
    attached = subprocess.Popen(cmd)
    attached.kill()
    return detached


def reassigned_group_alias_does_not_exempt(cmd, other_pid):
    proc = subprocess.Popen(cmd, start_new_session=True)
    gid = proc.pid
    gid = other_pid
    os.killpg(gid, signal.SIGKILL)
    proc.kill()  # reported


def negative_zero_process_group_makes_a_group(cmd):
    # -0 == 0: setpgid(0, 0) puts the child in a new group.
    proc = subprocess.Popen(cmd, process_group=-0)
    proc.kill()  # reported


def signal_zero_probe_does_not_exempt(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.killpg(proc.pid, 0)
    proc.kill()  # reported


def signal_zero_constant_does_not_exempt(cmd):
    probe = 0
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.killpg(proc.pid, probe)
    proc.kill()  # reported


def send_signal_after_zero_probe_is_reported(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(0)
    proc.send_signal(signal.SIGTERM)  # reported


def send_signal_keyword_is_reported(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(signal=signal.SIGTERM)  # reported


def send_signal_popen_sig_keyword_is_reported(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.send_signal(sig=signal.SIGTERM)  # reported


async def asyncio_shell_is_reported(cmd):
    proc = await asyncio.create_subprocess_shell(cmd, start_new_session=True)
    proc.kill()  # reported


def module_alias_is_reported(cmd):
    proc = sp.Popen(cmd, start_new_session=True)
    proc.kill()  # reported


def os_kill_of_the_leader_is_reported(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.kill(proc.pid, signal.SIGKILL)  # reported


def os_kill_signal_zero_probe_is_clean(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.kill(proc.pid, 0)
"""

# Known gap (issue 3838): the exemption binds the variable name for the whole function, so a
# group signal to the first child also exempts a leader-only kill after the name is rebound.
KNOWN_GAP_PY = """\
import os
import signal
import subprocess


def rebinding_after_group_signal(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.kill()
"""

# Known gaps (issue 3935): the rule reads one function at a time and needs the literal keyword on
# the spawn call, so none of these leader-only kills is reported. Each entry is one planted file.
UNREPORTED_PY = {
    "helper": """\
import subprocess


def stop(proc):
    proc.kill()


def run(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    stop(proc)
""",
    "attribute": """\
import subprocess


class Runner:
    def start(self, cmd):
        self.proc = subprocess.Popen(cmd, start_new_session=True)

    def stop(self):
        self.proc.kill()
""",
    "keyword_dictionary": """\
import subprocess


def run(cmd):
    options = {}
    options["start_new_session"] = True
    proc = subprocess.Popen(cmd, **options)
    proc.kill()
""",
    "setsid": """\
import os
import subprocess


def run(cmd):
    proc = subprocess.Popen(cmd, preexec_fn=os.setsid)
    proc.kill()
""",
    "expression_flag": """\
import os
import subprocess


def run(cmd):
    proc = subprocess.Popen(cmd, start_new_session=os.name == "posix")
    proc.kill()
""",
    "run_timeout": """\
import subprocess


def run(cmd):
    subprocess.run(cmd, start_new_session=True, timeout=5)
""",
    "import_alias": """\
from subprocess import Popen as Spawn


def run(cmd):
    proc = Spawn(cmd, start_new_session=True)
    proc.kill()
""",
    "timer": """\
import subprocess
import threading


def run(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    threading.Timer(5, proc.kill).start()
""",
    "walrus": """\
import subprocess


def run(cmd):
    if (proc := subprocess.Popen(cmd, start_new_session=True)).wait():
        proc.kill()
""",
    "async_with": """\
import asyncio


async def run(cmd):
    async with await asyncio.create_subprocess_exec(*cmd, start_new_session=True) as proc:
        proc.kill()
""",
    "module_level": """\
import subprocess

proc = subprocess.Popen(["true"], start_new_session=True)
proc.kill()
""",
    "other_branch": """\
import os
import signal
import subprocess


def run(cmd, whole_group):
    proc = subprocess.Popen(cmd, start_new_session=True)
    if whole_group:
        os.killpg(proc.pid, signal.SIGKILL)
    else:
        proc.kill()
""",
}

# Reported although safe: a name reused for a later child that is not detached, and a group signal
# sent by a helper the rule does not know. Use another name, or signal_process_group.
OVER_REPORTED_PY = """\
import subprocess

from cleanup import kill_tree


def reused_name(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    proc.wait()
    proc = subprocess.Popen(cmd)
    proc.kill()  # reported


def custom_group_helper(cmd):
    proc = subprocess.Popen(cmd, start_new_session=True)
    kill_tree(proc)
    proc.kill()  # reported
"""

# signal_process_group passes its signal to os.killpg: every call form (bare or module-qualified
# callee, three group expressions, positional or keyword arguments in either order) exempts the
# child for a real signal and reports a signal-0 probe, literal or propagated (PR 3827 round 8).
SPG_CALLEES = ("signal_process_group", "safe_subprocess.signal_process_group")
SPG_GROUPS = ("proc.pid", "os.getpgid(proc.pid)", "getpgid(proc.pid)")
SPG_ARGS = (
    "{group}, {sig}",
    "{group}, selected_signal={sig}",
    "group_id={group}, selected_signal={sig}",
    "selected_signal={sig}, group_id={group}",
)
SPG_SIGNALS = (("sigterm", "signal.SIGTERM"), ("zero", "0"), ("zero_constant", "probe"))
SPG_HEADER = (
    "import os",
    "import signal",
    "import subprocess",
    "from os import getpgid",
    "",
    "from scripts.lib import safe_subprocess",
    "from scripts.lib.safe_subprocess import signal_process_group",
)


def _spg_matrix_source() -> str:
    """Return one function per call form and signal; `# reported` marks the signal-0 kills."""
    lines = list(SPG_HEADER)
    for c, callee in enumerate(SPG_CALLEES):
        for g, group in enumerate(SPG_GROUPS):
            for a, args in enumerate(SPG_ARGS):
                for label, sig in SPG_SIGNALS:
                    lines += ["", "", f"def spg_{c}_{g}_{a}_{label}(cmd):"]
                    if sig == "probe":
                        lines.append("    probe = 0")
                    lines.append("    proc = subprocess.Popen(cmd, start_new_session=True)")
                    lines.append(f"    {callee}({args.format(group=group, sig=sig)})")
                    lines.append("    proc.kill()" + ("" if label == "sigterm" else "  # reported"))
    return "\n".join(lines) + "\n"


SPG_MATRIX_PY = _spg_matrix_source()
SPG_MATRIX_HITS = tuple(
    n for n, line in enumerate(SPG_MATRIX_PY.splitlines(), 1) if "# reported" in line
)

PLANTED_HITS = tuple(n for n, line in enumerate(PLANTED_PY.splitlines(), 1) if "# reported" in line)
BOUNDARY_HITS = tuple(
    n for n, line in enumerate(BOUNDARY_PY.splitlines(), 1) if "# reported" in line
)


class SemgrepNewSessionLeaderKill(cleanup_harness.SemgrepRuleHarness):
    """Verify recall, negative exemptions, boundaries, and real-tree cleanliness."""

    rule = RULE
    planted_source = PLANTED_PY
    temp_prefix = "vmafx-semgrep-nslk-"

    def test_positive_planted_leader_only_kills_reported(self) -> None:
        """Positive: leader-only kill, terminate, or send_signal on a detached child reports."""
        self.assertEqual(PLANTED_HITS, (17, 26, 35, 44, 50, 55, 60))
        project = self.planted_project(PLANTED_PATHS, copy_ignore=True)
        explicit = self.scan(project, list(PLANTED_PATHS), extra_args=("--no-git-ignore",))
        whole_tree = self.scan(project, ["."], extra_args=("--no-git-ignore",))
        for mode, lines in (("explicit", explicit), ("whole-tree", whole_tree)):
            for path in PLANTED_PATHS:
                self.assertEqual(
                    lines.get(path),
                    list(PLANTED_HITS),
                    f"{mode} scan on {path} must report all planted defects and no clean cases",
                )
            self.assertEqual(set(lines), set(PLANTED_PATHS))

    def test_negative_group_signalled_and_non_detached_spawns_ignored(self) -> None:
        """Negative: child-tied group kills, non-detached spawns and signal 0 probes are clean."""
        target = "scripts/ci/clean_leader_kill.py"
        project = self.planted_project((target,), source=NEGATIVE_PY)
        lines = self.scan(project, [target], extra_args=("--no-git-ignore",))
        self.assertEqual(lines, {}, f"clean process-group cases must not be reported: {lines}")

    def test_boundary_send_signal_and_distinct_receiver_binding(self) -> None:
        """Boundary: send_signal, other or signal-zero group kills, process_group=-0 report."""
        self.assertEqual(
            BOUNDARY_HITS, (12, 13, 18, 24, 32, 40, 55, 61, 67, 74, 80, 85, 90, 95, 100, 105)
        )
        target = "scripts/ci/boundary_leader_kill.py"
        project = self.planted_project((target,), source=BOUNDARY_PY)
        lines = self.scan(project, [target], extra_args=("--no-git-ignore",))
        self.assertEqual(lines, {target: list(BOUNDARY_HITS)})

    def test_boundary_signal_process_group_call_form_matrix(self) -> None:
        """Boundary: every signal_process_group form exempts SIGTERM and reports a signal-0 probe."""
        forms = len(SPG_CALLEES) * len(SPG_GROUPS) * len(SPG_ARGS)
        self.assertEqual(forms, 24)
        self.assertEqual(SPG_MATRIX_PY.count("\ndef spg_"), forms * len(SPG_SIGNALS))
        self.assertEqual(len(SPG_MATRIX_HITS), forms * 2)
        target = "scripts/ci/spg_matrix_leader_kill.py"
        project = self.planted_project((target,), source=SPG_MATRIX_PY)
        lines = self.scan(project, [target], extra_args=("--no-git-ignore",))
        self.assertEqual(lines, {target: list(SPG_MATRIX_HITS)})

    def test_known_gap_rebinding_after_group_signal_is_unreported(self) -> None:
        """Known gap (issue 3838): a group signal also exempts a kill after the name is rebound.

        This fails once the rule reports the case: move it to BOUNDARY_PY with a `# reported`
        marker then and close issue 3838.
        """
        target = "scripts/ci/known_gap_leader_kill.py"
        project = self.planted_project((target,), source=KNOWN_GAP_PY)
        lines = self.scan(project, [target], extra_args=("--no-git-ignore",))
        self.assertEqual(lines, {}, f"known gap closed; move the case to BOUNDARY_PY: {lines}")

    def test_known_gaps_outside_one_function_are_unreported(self) -> None:
        """Known gaps (issue 3935): helper, attribute, keyword dictionary and the rest are missed.

        A name listed by the failure is reported now: move its case to BOUNDARY_PY with a
        `# reported` marker and drop it from the rule's comment.
        """
        targets = {f"scripts/ci/known_gap_{name}.py": name for name in UNREPORTED_PY}
        control = "scripts/ci/reported_leader_kill.py"
        project = self.planted_project((control,), source=PLANTED_PY)
        for target, name in targets.items():
            path = project / target
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(UNREPORTED_PY[name], encoding="utf-8")
        lines = self.scan(project, [control, *targets], extra_args=("--no-git-ignore",))
        self.assertEqual(lines.pop(control, None), list(PLANTED_HITS), "the scan must report")
        self.assertEqual([targets[path] for path in lines], [], "known gaps closed")

    def test_known_over_reports_are_pinned(self) -> None:
        """Boundary: a reused name and an unknown group helper are reported although safe."""
        expected = [
            n for n, line in enumerate(OVER_REPORTED_PY.splitlines(), 1) if "# reported" in line
        ]
        self.assertEqual(len(expected), 2)
        target = "scripts/ci/over_reported_leader_kill.py"
        project = self.planted_project((target,), source=OVER_REPORTED_PY)
        lines = self.scan(project, [target], extra_args=("--no-git-ignore",))
        self.assertEqual(lines, {target: expected})

    def test_boundary_rule_has_no_path_filter_and_hook_covers_python_trees(self) -> None:
        """Boundary: the rule carries no paths filter and the hook selects every required input."""
        self.assertIsInstance(self.launcher, vendored_scope.SemgrepVendoredScope)
        rules = yaml.safe_load((ROOT / ".semgrep.yml").read_text(encoding="utf-8"))["rules"]
        matched_rules = [entry for entry in rules if entry.get("id") == RULE]
        self.assertEqual(len(matched_rules), 1)
        self.assertNotIn("paths", matched_rules[0])
        self.assertEqual(matched_rules[0]["languages"], ["python"])
        self.assertEqual(matched_rules[0]["severity"], "ERROR")

        pre_commit = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
        hooks = [h for repo in pre_commit["repos"] for h in repo["hooks"] if h.get("id") == HOOK_ID]
        self.assertEqual(len(hooks), 1)
        selector = re.compile(str(hooks[0]["files"]))
        for required in (
            ".semgrep.yml",
            ".semgrepignore",
            ".pre-commit-config.yaml",
            "scripts/ci/tests/test_semgrep_new_session_leader_kill.py",
            "scripts/ci/tests/test_semgrep_vendored_scope.py",
            "scripts/top.py",
            "tools/rc1-tester/src/x.py",
            ".config/lefthook/scripts/common.py",
            "dev-llm/run.py",
            "mcp-server/vmaf-mcp/server.py",
            "testdata/bench.py",
            "ai/e2e/test_mini_retrain_e2e.py",
            "compat/x.py",
            "core/tools/x.py",
            "python/vmaf/x.py",
        ):
            self.assertRegex(required, selector)
        for excluded in ("core/src/libvmaf.c", "docs/index.md", "other/script.py"):
            self.assertNotRegex(excluded, selector)

    def test_positive_real_tree_zero_findings(self) -> None:
        """Positive: scanning the real repository with .semgrep.yml reports zero findings."""
        lines = self.scan(ROOT, ["."])
        self.assertEqual(
            lines,
            {},
            f"unexpected findings for rule {RULE} in real repository: {lines}",
        )


if __name__ == "__main__":
    unittest.main()
