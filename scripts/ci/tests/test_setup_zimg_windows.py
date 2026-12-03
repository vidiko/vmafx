# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Every Windows job installs zimg through one script, with its C runtime's triplet, and the
script bounds each vcpkg install attempt and tries a stopped or failed one again."""

from __future__ import annotations

import os
import re
import shutil
import signal
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.lib.safe_subprocess import CommandTimedOut
from scripts.lib.safe_subprocess import run as run_command

REPO = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO / ".github" / "workflows"
SCRIPT = REPO / "scripts" / "ci" / "setup-zimg-windows.ps1"
TRIPLET = "x64-windows-static-md"
CALL = re.compile(r"setup-zimg-windows\.ps1 -Triplet (\S+)")
DIRECT_INSTALL = re.compile(r"vcpkg install [\"']?zimg:")
EXPECTED_CALLS = {
    "build.yml": ["x64-windows-static-md"],
    "ffmpeg-integration.yml": ["x64-windows-static-md"],
    "libvmaf-build-matrix.yml": ["x64-windows-static-md", "arm64-windows-static-md"],
    "windows-tester-bundle.yml": ["$env:ZIMG_TRIPLET"],
}


def direct_installs(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if DIRECT_INSTALL.search(line)]


def test_no_workflow_installs_zimg_on_its_own() -> None:
    found = {
        path.name: direct_installs(path.read_text(encoding="utf-8"))
        for path in sorted(WORKFLOWS.glob("*.yml"))
    }
    assert {name: lines for name, lines in found.items() if lines} == {}


def test_a_direct_install_is_refused() -> None:
    assert direct_installs('  vcpkg install "zimg:$triplet"\n') != []
    assert direct_installs("  vcpkg install zimg:x64-windows-static\n") != []


def test_a_script_call_is_not_a_direct_install() -> None:
    assert direct_installs("  run: pwsh -File scripts/ci/setup-zimg-windows.ps1 -Triplet x\n") == []


def test_each_windows_workflow_names_its_runtime_triplet() -> None:
    found = {
        workflow: CALL.findall((WORKFLOWS / workflow).read_text(encoding="utf-8"))
        for workflow in EXPECTED_CALLS
    }
    assert found == EXPECTED_CALLS


def test_the_script_removes_libstdcxx_and_reads_it_back() -> None:
    script = (REPO / "scripts" / "ci" / "setup-zimg-windows.ps1").read_text(encoding="utf-8")
    assert "-replace '-lstdc\\+\\+', ''" in script
    assert "--static --libs zimg" in script
    assert "-match 'stdc\\+\\+'" in script


def test_the_tester_zip_triplet_follows_the_zip_runtime() -> None:
    text = (WORKFLOWS / "windows-tester-bundle.yml").read_text(encoding="utf-8")
    assert (
        "ZIMG_TRIPLET: ${{ matrix.gpu == 'sycl' && 'x64-windows-static-md'"
        " || format('{0}-windows-static', matrix.arch) }}" in text
    )
    options = (REPO / "scripts" / "ci" / "build-windows-tester-bundle.py").read_text(
        encoding="utf-8"
    )
    assert '"-Db_vscrt=mt"' in options
    assert 'SYCL_OPTIONS = ("-Denable_sycl=true", "-Db_vscrt=md"' in options


# A stand-in for vcpkg. A call with other arguments than `install zimg:<triplet>
# pkgconf:<triplet>` exits 8, and a call that meets a process of an earlier call still running
# exits 10, so a retry next to the attempt before it fails. Call n reads its mode from line n of
# $STUB_DIR/modes: `hang` starts a child process that outlives a kill of the stand-in alone and
# waits for it, `hang3` starts three, `orphan` starts a helper that starts a child process and
# exits after 4 s, leaving the child to its adopter, and then hangs, `fail` exits 7, `failchild`
# starts a child process, lives 3 s and exits 7 without it, and `ok` installs a pkgconf
# stand-in and a zimg.pc that names libstdc++. $STUB_DIR/child<n> lists the
# processes that call n started and that must not outlive the attempt.
VCPKG_STAND_IN = r"""#!/usr/bin/env bash
n=$(($(cat "$STUB_DIR/calls" 2>/dev/null || echo 0) + 1))
echo "$n" >"$STUB_DIR/calls"
if [ "$#" -ne 3 ] || [ "$1" != install ] || [ "$2" != "zimg:$STUB_TRIPLET" ] ||
    [ "$3" != "pkgconf:$STUB_TRIPLET" ]; then
    echo "vcpkg stand-in call $n: unexpected arguments: $*"
    exit 8
fi
for pid in $(cat "$STUB_DIR"/child* 2>/dev/null); do
    case "$(ps -o stat= -p "$pid")" in
    "" | Z*) ;;
    *)
        echo "vcpkg stand-in call $n: process $pid of an earlier call still runs"
        exit 10
        ;;
    esac
done
mode=$(sed -n "${n}p" "$STUB_DIR/modes")
echo "vcpkg stand-in call $n: $mode"
case "$mode" in
hang)
    sleep 300 </dev/null >/dev/null 2>&1 &
    echo "$!" >"$STUB_DIR/child$n"
    wait
    ;;
hang3)
    echo "$$" >"$STUB_DIR/root$n"
    for _ in 1 2 3; do
        sleep 300 </dev/null >/dev/null 2>&1 &
        echo "$!" >>"$STUB_DIR/child$n"
    done
    wait
    ;;
orphan)
    (
        sleep 300 </dev/null >/dev/null 2>&1 &
        echo "$!" >>"$STUB_DIR/child$n"
        sleep 4
    ) </dev/null >/dev/null 2>&1 &
    sleep 300 </dev/null >/dev/null 2>&1 &
    echo "$!" >>"$STUB_DIR/child$n"
    wait
    ;;
fail)
    exit 7
    ;;
failchild)
    sleep 300 </dev/null >/dev/null 2>&1 &
    echo "$!" >"$STUB_DIR/child$n"
    sleep 3
    exit 7
    ;;
ok)
    prefix="$VCPKG_INSTALLATION_ROOT/installed/$STUB_TRIPLET"
    mkdir -p "$prefix/tools/pkgconf" "$prefix/lib/pkgconfig"
    printf 'Libs.private: -lstdc++\n' >"$prefix/lib/pkgconfig/zimg.pc"
    printf '#!/usr/bin/env bash\ncase "$1" in --static) echo -lzimg ;; --modversion) echo 3.0.6 ;; esac\n' \
        >"$prefix/tools/pkgconf/pkgconf.exe"
    chmod +x "$prefix/tools/pkgconf/pkgconf.exe"
    ;;
*)
    exit 9
    ;;
esac
"""


@dataclass(frozen=True)
class ScriptRun:
    returncode: int
    output: str
    calls: int
    children: tuple[int, ...]
    exports: tuple[str, ...]
    roots: tuple[int, ...]

    @property
    def diagnostic(self) -> str:
        """Join wrapped lines of PowerShell's error display."""
        return re.sub(r"\n[ \t]+\|[ \t]+", " ", self.output)


def pwsh_or_skip() -> str:
    """Require the Unix PowerShell fixture on GitHub Actions."""
    pwsh = shutil.which("pwsh")
    if os.name == "nt" or pwsh is None:
        reason = "the vcpkg stand-in needs a Unix runner with pwsh"
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(reason)
        pytest.skip(reason)
    assert pwsh is not None
    return pwsh


def running(pid: int) -> bool:
    """True while the process runs; a zombie that waits for its reaper counts as stopped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not Path("/proc/self/stat").exists():
        return True
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def stop_children(run: ScriptRun) -> None:
    """Remove recorded stand-in processes left running by a plant."""
    for pid in (*run.roots, *run.children):
        if running(pid):
            os.kill(pid, signal.SIGKILL)


def run_script(
    tmp_path: Path,
    modes: tuple[str, ...],
    *args: str,
    script: Path = SCRIPT,
    timeout_seconds: float = 60.0,
) -> ScriptRun:
    """Run one script against a fresh vcpkg fixture within an outer deadline."""
    pwsh = pwsh_or_skip()
    bin_dir = tmp_path / "bin"
    stub_dir = tmp_path / "stub"
    bin_dir.mkdir()
    stub_dir.mkdir()
    vcpkg = bin_dir / "vcpkg"
    vcpkg.write_text(VCPKG_STAND_IN, encoding="utf-8")
    vcpkg.chmod(0o755)
    (stub_dir / "modes").write_text("".join(f"{mode}\n" for mode in modes), encoding="utf-8")
    env_file = tmp_path / "github-env"
    env_file.write_text("", encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "STUB_DIR": str(stub_dir),
        "STUB_TRIPLET": TRIPLET,
        "VCPKG_INSTALLATION_ROOT": str(tmp_path / "vcpkg"),
        "GITHUB_ENV": str(env_file),
        "POWERSHELL_TELEMETRY_OPTOUT": "1",
        "POWERSHELL_UPDATECHECK": "Off",
        "NO_COLOR": "1",
    }
    argv = [pwsh, "-NoProfile", "-NonInteractive", "-File", str(script), "-Triplet", TRIPLET]
    result = run_command(
        [*argv, *args],
        allowed_executables=[pwsh],
        env=env,
        capture_output=True,
        stderr_to_stdout=True,
        text=True,
        timeout_seconds=timeout_seconds,
    )
    calls = stub_dir / "calls"
    return ScriptRun(
        returncode=result.returncode,
        output=str(result.stdout),
        calls=int(calls.read_text(encoding="utf-8")) if calls.exists() else 0,
        children=tuple(
            int(pid)
            for path in sorted(stub_dir.glob("child*"))
            for pid in path.read_text(encoding="utf-8").split()
        ),
        exports=tuple(env_file.read_text(encoding="utf-8").splitlines()),
        roots=tuple(
            int(path.read_text(encoding="utf-8")) for path in sorted(stub_dir.glob("root*"))
        ),
    )


def mutant(
    tmp_path: Path, old: str, new: str, *more: tuple[str, str], source: Path = SCRIPT
) -> Path:
    """Apply uniquely anchored plants to a temporary copy of the script."""
    text = source.read_text(encoding="utf-8")
    for before, after in ((old, new), *more):
        assert text.count(before) == 1, before
        text = text.replace(before, after)
    path = tmp_path / "mutant.ps1"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_hung_attempt_is_stopped_with_its_children_and_tried_again(
    tmp_path: Path,
) -> None:
    run = run_script(tmp_path, ("hang", "ok"), "-AttemptSeconds", "2")
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "attempt 1 of 2" in run.output
        assert "ran past 2 s; stopped it and its child processes" in run.output
        # The stand-in's second call found the child of the first one gone.
        assert not running(run.children[0])
        assert [line.split("=", 1)[0] for line in run.exports] == [
            "PKG_CONFIG",
            "PKG_CONFIG_PATH",
        ]
    finally:
        stop_children(run)


def child_left_behind(work: Path, script: Path = SCRIPT) -> ScriptRun:
    # The helper lives past the first read of the process table and exits before the stop, so
    # its child names no parent of the attempt then; only an earlier read holds it.
    return run_script(work, ("orphan", "ok"), "-AttemptSeconds", "6", script=script)


def test_a_child_left_behind_by_its_exited_parent_is_stopped(tmp_path: Path) -> None:
    run = child_left_behind(tmp_path)
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 2), run.output
        assert "still runs" not in run.output
        assert not any(running(pid) for pid in run.children)
    finally:
        stop_children(run)


def test_orphan_fixture_without_direct_child_record_has_one_child_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    direct_record = '    echo "$!" >>"$STUB_DIR/child$n"\n    wait\n    ;;\nfail)'
    assert VCPKG_STAND_IN.count(direct_record) == 1
    # Leave the direct child out of the retry's list, but keep its PID for teardown.
    teardown_only = direct_record.replace("child$n", "root$n")
    monkeypatch.setitem(
        globals(), "VCPKG_STAND_IN", VCPKG_STAND_IN.replace(direct_record, teardown_only)
    )
    run = child_left_behind(tmp_path)
    try:
        assert (run.returncode, run.calls, len(run.children), len(run.roots)) == (
            0,
            2,
            1,
            1,
        ), run.output
        assert not any(running(pid) for pid in (*run.roots, *run.children))
    finally:
        stop_children(run)


def test_a_read_of_the_processes_only_at_the_stop_misses_a_child_left_behind(
    tmp_path: Path,
) -> None:
    script = mutant(tmp_path, POLL_SCAN, "")
    work = tmp_path / "work"
    work.mkdir()
    run = child_left_behind(work, script)
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 2, ()), run.output
        assert run.returncode != 0
        survivors = [pid for pid in run.children if running(pid)]
        assert len(survivors) == 1, run.output
        assert (
            f"vcpkg stand-in call 2: process {survivors[0]} of an earlier call still runs"
            in run.output
        )
    finally:
        stop_children(run)


def test_a_retry_next_to_a_live_child_of_the_attempt_before_fails(
    tmp_path: Path,
) -> None:
    script = mutant(
        tmp_path,
        ATTEMPT_STOP,
        "$process.Kill(); $null = $process.WaitForExit(5000)",
    )
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("hang", "ok"), "-AttemptSeconds", "2", script=script)
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 1, ()), run.output
        assert run.returncode != 0
        assert (
            f"vcpkg stand-in call 2: process {run.children[0]} of an earlier call still runs"
            in run.output
        )
    finally:
        stop_children(run)


# vcpkg finishes between the timed wait and the stop: the plant makes the wait report a time-out
# for an install that has exited, so the stop meets a process that is gone.
ATTEMPT_WAIT = (
    "Wait-Attempt -Root $root -Seen $seen -Unidentified $unidentified "
    "-Milliseconds ($AttemptSeconds * 1000)"
)
ATTEMPT_STOP = (
    "Stop-ProcessTree -Root $root -Seen $seen -Unidentified $unidentified -Seconds $StopSeconds"
)
POLL_SCAN = """        try {
            Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified
        }
        catch {
            throw "poll process table read failed: $($_.Exception.Message)"
        }"""
RACED_WAIT = (ATTEMPT_WAIT, f"({ATTEMPT_WAIT}) -and $false")


def test_an_install_that_finishes_before_the_stop_counts(tmp_path: Path) -> None:
    script = mutant(tmp_path, *RACED_WAIT)
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok", "ok"), script=script)
    assert (run.returncode, run.calls) == (0, 1), run.output
    assert "ran past" not in run.output
    assert [line.split("=", 1)[0] for line in run.exports] == [
        "PKG_CONFIG",
        "PKG_CONFIG_PATH",
    ]


def test_a_stop_that_ignores_the_exit_code_tries_a_finished_install_again(
    tmp_path: Path,
) -> None:
    script = mutant(tmp_path, *RACED_WAIT, ("$raced = $process.ExitCode -eq 0", "$raced = $false"))
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok", "ok"), script=script)
    assert (run.calls, run.exports) == (2, ()), run.output
    assert run.returncode != 0
    assert "Last attempt ran past 900 s" in run.diagnostic


def test_two_hung_attempts_fail_the_step(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("hang", "hang", "ok"), "-AttemptSeconds", "2")
    try:
        assert (run.calls, len(run.children)) == (2, 2), run.output
        assert run.returncode != 0
        assert f"vcpkg install failed for {TRIPLET} after 2 attempt(s)" in run.output
        assert not any(running(pid) for pid in run.children)
        assert run.exports == ()
    finally:
        stop_children(run)


def test_a_failed_attempt_is_tried_again(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("fail", "ok"))
    assert (run.returncode, run.calls) == (0, 2), run.output
    assert "attempt 1 of 2 for x64-windows-static-md exited 7" in run.output


STOP_OF_A_FAILED_ATTEMPT = (
    ATTEMPT_STOP,
    f"if (-not $exited) {{ {ATTEMPT_STOP} }}",
)


def test_a_failed_attempt_is_stopped_with_the_child_it_left_before_the_retry(
    tmp_path: Path,
) -> None:
    run = run_script(tmp_path, ("failchild", "ok"))
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "attempt 1 of 2 for x64-windows-static-md exited 7" in run.output
        assert "still runs" not in run.output
        assert not running(run.children[0])
    finally:
        stop_children(run)


def test_a_retry_next_to_the_child_of_a_failed_attempt_fails(tmp_path: Path) -> None:
    script = mutant(tmp_path, *STOP_OF_A_FAILED_ATTEMPT)
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("failchild", "ok"), script=script)
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 1, ()), run.output
        assert run.returncode != 0
        assert (
            f"vcpkg stand-in call 2: process {run.children[0]} of an earlier call still runs"
            in run.output
        )
    finally:
        stop_children(run)


def test_a_healthy_install_runs_once_and_exports_pkg_config(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("ok",))
    assert (run.returncode, run.calls) == (0, 1), run.output
    assert "WARNING" not in run.output
    prefix = f"{tmp_path}/vcpkg/installed/{TRIPLET}"
    assert run.exports == (
        f"PKG_CONFIG={prefix}/tools/pkgconf/pkgconf.exe",
        f"PKG_CONFIG_PATH={prefix}/lib/pkgconfig",
    )
    pc = Path(prefix) / "lib" / "pkgconfig" / "zimg.pc"
    assert "stdc++" not in pc.read_text(encoding="utf-8")


def test_attempts_stop_at_the_bound(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("fail", "fail", "ok"))
    assert (run.calls, run.exports) == (2, ()), run.output
    assert run.returncode != 0
    assert f"vcpkg install failed for {TRIPLET} after 2 attempt(s)" in run.output


def test_one_attempt_is_not_tried_again(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("fail", "ok"), "-Attempts", "1")
    assert (run.calls, run.exports) == (1, ()), run.output
    assert run.returncode != 0
    assert f"vcpkg install failed for {TRIPLET} after 1 attempt(s)" in run.output


def test_bounds_outside_their_range_are_refused_by_name(tmp_path: Path) -> None:
    for name, value in (
        ("Attempts", "0"),
        ("Attempts", "4"),
        ("AttemptSeconds", "0"),
        ("AttemptSeconds", "3601"),
        ("StopSeconds", "0"),
        ("StopSeconds", "601"),
    ):
        case = tmp_path / f"{name}-{value}"
        case.mkdir()
        run = run_script(case, ("ok",), f"-{name}", value)
        assert (run.calls, run.exports) == (0, ()), (name, value, run.output)
        assert run.returncode != 0, (name, value)
        assert f"Cannot validate argument on parameter '{name}'" in run.output, run.output


def test_bounds_at_the_edge_of_their_range_are_accepted(tmp_path: Path) -> None:
    for name, value in (
        ("Attempts", "3"),
        ("AttemptSeconds", "1"),
        ("AttemptSeconds", "3600"),
        ("StopSeconds", "1"),
        ("StopSeconds", "600"),
    ):
        case = tmp_path / f"{name}-{value}"
        case.mkdir()
        run = run_script(case, ("ok",), f"-{name}", value)
        assert (run.returncode, run.calls, len(run.exports)) == (0, 1, 2), (
            name,
            run.output,
        )
    raised_minimum = mutant(tmp_path, "[ValidateRange(1, 3600)]", "[ValidateRange(2, 3600)]")
    run = run_script(tmp_path, ("ok",), "-AttemptSeconds", "1", script=raised_minimum)
    assert run.returncode != 0 and run.calls == 0, run.output
    assert "Cannot validate argument on parameter 'AttemptSeconds'" in run.output


def test_the_defaults_are_two_attempts_of_900_seconds_and_a_60_second_stop() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "[int]$AttemptSeconds = 900," in script
    assert "[int]$Attempts = 2," in script
    assert "[int]$StopSeconds = 60\n" in script
    assert "$PollMilliseconds = 2000\n" in script


def test_an_attempt_without_a_time_limit_hangs_the_step(tmp_path: Path) -> None:
    script = mutant(
        tmp_path,
        "$Root.Process.WaitForExit([int][Math]::Min($PollMilliseconds, $left))",
        "$Root.Process.WaitForExit()",
    )
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(CommandTimedOut):
        run_script(
            work,
            ("hang", "ok"),
            "-AttemptSeconds",
            "2",
            script=script,
            timeout_seconds=10,
        )


KILL_OF_VCPKG_ALONE = ("$member.Kill($true)", "if ($member -eq $Root.Process) { $member.Kill() }")
# A 2 s attempt and one 4 s wait shared by its three children take 6 s, plus the start and exit
# of pwsh. One 4 s wait for each child takes at least 2 + 3 * 4 = 14 s.
SHARED_STOP_STEP_SECONDS = 11
ONE_WAIT_EACH = (
    "$left = [Math]::Max(0, $Seconds * 1000 - $clock.ElapsedMilliseconds)",
    "$left = $Seconds * 1000",
)


def stop_of_three_children(tmp_path: Path, *plants: tuple[str, str]) -> tuple[ScriptRun, float]:
    """Time a stop that leaves three children running."""
    script = mutant(tmp_path, *KILL_OF_VCPKG_ALONE, *plants)
    work = tmp_path / "work"
    work.mkdir()
    started = time.monotonic()
    run = run_script(
        work, ("hang3", "ok"), "-AttemptSeconds", "2", "-StopSeconds", "4", script=script
    )
    return run, time.monotonic() - started


def test_a_kill_of_vcpkg_alone_fails_on_its_children_within_one_shared_wait(
    tmp_path: Path,
) -> None:
    run, step_seconds = stop_of_three_children(tmp_path)
    try:
        assert (run.calls, len(run.children), run.exports) == (1, 3, ()), run.output
        assert run.returncode != 0
        assert step_seconds < SHARED_STOP_STEP_SECONDS, step_seconds
        named = re.search(r"process\(es\) ([0-9, ]+) of vcpkg still ran 4 s", run.diagnostic)
        assert named is not None, run.output
        assert sorted(int(pid) for pid in named.group(1).split(", ")) == sorted(run.children)
        assert all(running(pid) for pid in run.children)
    finally:
        stop_children(run)


def test_one_wait_for_each_process_overruns_the_shared_stop_time(tmp_path: Path) -> None:
    run, step_seconds = stop_of_three_children(tmp_path, ONE_WAIT_EACH)
    try:
        assert (run.calls, len(run.children), run.exports) == (1, 3, ()), run.output
        assert run.returncode != 0
        assert step_seconds >= SHARED_STOP_STEP_SECONDS, step_seconds
    finally:
        stop_children(run)


# Each plant raises from a .NET call as the kill itself would.
RAISE_WIN32 = '$null = [System.Diagnostics.Process]::Start("/no-such-program-for-the-test")'
RAISE_AGGREGATE = '[System.Threading.Tasks.Task]::FromException([Exception]::new("planted")).Wait()'
RAISE_OTHER = "[System.Diagnostics.Process]::new().Kill($true)"


def stop_error_is_a_warning(tmp_path: Path, plant: str, message: str) -> None:
    script = mutant(tmp_path, "$member.Kill($true)", f"$member.Kill($true); {plant}")
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("hang", "ok"), "-AttemptSeconds", "2", script=script)
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "stopping process " in run.output
        assert message in run.output
        assert not running(run.children[0])
    finally:
        stop_children(run)


def test_a_win32_error_of_the_stop_is_a_warning_and_the_wait_decides(
    tmp_path: Path,
) -> None:
    stop_error_is_a_warning(tmp_path, RAISE_WIN32, "An error occurred trying to start process")


def test_an_aggregate_error_of_the_stop_is_a_warning_and_the_wait_decides(
    tmp_path: Path,
) -> None:
    stop_error_is_a_warning(tmp_path, RAISE_AGGREGATE, "One or more errors occurred. (planted)")


def test_a_stop_error_that_leaves_a_process_running_fails_the_step(
    tmp_path: Path,
) -> None:
    # The plant replaces the kill of each child process of vcpkg, so the wait meets it running.
    # vcpkg itself is stopped: its output is the step's, and a live vcpkg would hold it open.
    script = mutant(
        tmp_path,
        KILL_OF_VCPKG_ALONE[0],
        f"if ($member -eq $Root.Process) {{ $member.Kill() }} else {{ {RAISE_WIN32} }}",
    )
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(
        work, ("hang", "ok"), "-AttemptSeconds", "2", "-StopSeconds", "2", script=script
    )
    try:
        assert (run.calls, len(run.children), run.exports) == (1, 1, ()), run.output
        assert run.returncode != 0
        assert "An error occurred trying to start process" in run.output
        named = re.search(r"process\(es\) ([0-9, ]+) of vcpkg still ran 2 s", run.diagnostic)
        assert named is not None, run.output
        assert named.group(1) == str(run.children[0])
    finally:
        stop_children(run)


def test_any_other_error_of_the_stop_fails_the_step(tmp_path: Path) -> None:
    script = mutant(tmp_path, "$member.Kill($true)", f"$member.Kill($true); {RAISE_OTHER}")
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("hang", "ok"), "-AttemptSeconds", "2", script=script)
    try:
        assert (run.calls, run.exports) == (1, ()), run.output
        assert run.returncode != 0
        assert (
            'Exception calling "Kill" with "1" argument(s): "No process is associated'
            in run.diagnostic
        )
    finally:
        stop_children(run)


def test_an_install_without_the_triplet_on_pkgconf_fails(tmp_path: Path) -> None:
    script = mutant(tmp_path, '"pkgconf:$Triplet"', "'pkgconf'")
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("ok", "ok"), script=script)
    assert (run.calls, run.exports) == (2, ()), run.output
    assert run.returncode != 0
    assert f"unexpected arguments: install zimg:{TRIPLET} pkgconf\n" in run.output


@contextmanager
def unrelated_tree(tmp_path: Path) -> Iterator[tuple[int, int]]:
    """Start an isolated parent and child with a deadline independent of the test script."""
    pwsh_or_skip()
    bash = shutil.which("bash")
    assert bash is not None
    pids = tmp_path / "unrelated-pids"
    ready = tmp_path / "unrelated-ready"
    argv = [
        bash,
        "-c",
        'sleep 30 & printf "%s %s\\n" "$$" "$!" >"$1"; touch "$2"; wait',
        "unrelated",
        str(pids),
        str(ready),
    ]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            run_command,
            argv,
            allowed_executables=[bash],
            env={"PATH": os.environ.get("PATH", "")},
            timeout_seconds=35.0,
        )
        for _ in range(100):
            if ready.exists() or future.done():
                break
            time.sleep(0.02)
        if future.done():
            future.result(timeout=0)
        assert ready.exists(), "unrelated process did not start"
        parent, child = (int(pid) for pid in pids.read_text(encoding="utf-8").split())
        try:
            assert running(parent) and running(child)
            yield parent, child
        finally:
            for pid in (child, parent):
                if running(pid):
                    os.kill(pid, signal.SIGKILL)
            future.result(timeout=5)


def stale_member(pid: int) -> str:
    """Plant a held PID whose recorded start time predates the replacement."""
    return (
        f"$replacement = Get-Process -Id {pid}\n"
        f"$Seen[{pid}] = [pscustomobject]@{{ Process = $replacement; "
        "StartTime = $replacement.StartTime.AddMinutes(-1) }\n"
    )


LIVE_SEED = """        if ($null -ne $liveStart -and $liveStart -eq $entry.StartTime) {
            $entry
        }"""
PID_ONLY_SEED = """        if ($null -ne $liveStart) {
            [pscustomobject]@{ Process = $current; StartTime = $liveStart }
        }"""
STOP_MEMBERS = "    foreach ($entry in @($Root) + @($Seen.Values)) {"
KILL_IDENTITY_CHECK = """            if (-not (Test-ProcessIdentity -Entry $entry -Unidentified $Unidentified)) {
                continue
            }"""
BASELINE_GENERATION = "    $generation = @($Root.Id) + @($Seen.Keys)"
BASELINE = os.environ.get("VMAFX_ZIMG_BASELINE")


def run_mutant_attempt(tmp_path: Path, script: Path, *args: str, mode: str = "hang") -> ScriptRun:
    """Use a short stop budget and leave a second stand-in call available."""
    work = tmp_path / "work"
    work.mkdir()
    return run_script(work, (mode, "ok"), *args, "-StopSeconds", "2", script=script)


def test_recycled_pid_does_not_seed_the_walk(tmp_path: Path) -> None:
    # Set VMAFX_ZIMG_BASELINE to the script from c6b79de726 to replay the old Seen shape.
    seeds = ("identity", "pid-only", "baseline") if BASELINE else ("identity", "pid-only")
    for seed in seeds:
        case = tmp_path / seed
        case.mkdir()
        with unrelated_tree(case) as (parent, child):
            if seed == "baseline":
                assert BASELINE is not None
                script = mutant(
                    case,
                    BASELINE_GENERATION,
                    f"    $Seen[{parent}] = Get-Process -Id {parent}\n{BASELINE_GENERATION}",
                    source=Path(BASELINE),
                )
            else:
                scan = "    $snapshot = Read-ProcessAncestry"
                seed_plant = (scan, stale_member(parent) + scan)
                bypass = ((LIVE_SEED, PID_ONLY_SEED),) if seed == "pid-only" else ()
                script = mutant(case, *seed_plant, *bypass)
            run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
            try:
                assert (run.returncode, run.calls) == (0, 2), run.output
                # The PID-only plant kills the child. Its waiting parent can then exit.
                if seed != "pid-only":
                    assert running(parent) is (seed == "identity")
                assert running(child) is (seed == "identity")
            finally:
                stop_children(run)


def test_stop_rechecks_the_identity_before_killing(tmp_path: Path) -> None:
    for check_identity in (True, False):
        case = tmp_path / str(check_identity)
        case.mkdir()
        with unrelated_tree(case) as (parent, child):
            member_plant = (STOP_MEMBERS, stale_member(parent) + STOP_MEMBERS)
            bypass = () if check_identity else ((KILL_IDENTITY_CHECK, ""),)
            script = mutant(case, *member_plant, *bypass)
            run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
            try:
                assert (run.returncode, run.calls) == (0, 2), run.output
                assert (running(parent), running(child)) == (check_identity, check_identity)
            finally:
                stop_children(run)


TABLE_READ = "    foreach ($candidate in Get-Process -ErrorAction Stop) {"
SECOND_READ_THROWS = (
    TABLE_READ,
    """    $script:TableReads++
    if ($script:TableReads -eq 2) { throw "planted table read error" }
""" + TABLE_READ,
)
READ_COUNTER = (
    "function Read-ProcessAncestry {",
    "$script:TableReads = 0\nfunction Read-ProcessAncestry {",
)
POLL_ABORTS = ("        $waitError = $_.Exception.Message", "        throw")
STOP_ABORTS = (
    '        $errors.Add("final process table read failed: $($_.Exception.Message)")',
    '        throw "final process table read failed: $($_.Exception.Message)"',
)


def test_process_table_read_failure_still_stops_the_tree(tmp_path: Path) -> None:
    # A plant that aborts cleanup leaves vcpkg live. Keep its pipes separate
    # so the harness can observe the step's error and then tear down the stand-in.
    redirect = (
        " -NoNewWindow -PassThru",
        " -PassThru -RedirectStandardOutput (Join-Path $env:STUB_DIR 'vcpkg-out')"
        " -RedirectStandardError (Join-Path $env:STUB_DIR 'vcpkg-err')",
    )
    for phase, seconds, abort in (("poll", "5", POLL_ABORTS), ("final", "2", STOP_ABORTS)):
        for cleanup in (True, False):
            case = tmp_path / f"{phase}-{cleanup}"
            case.mkdir()
            plant = () if cleanup else (abort,)
            # A root-only kill makes the recorded children depend on the held-member stops.
            root_only = (
                "$member.Kill($true)",
                "if ($member -eq $Root.Process) { $member.Kill() } else { $member.Kill($true) }",
            )
            script = mutant(case, *SECOND_READ_THROWS, READ_COUNTER, root_only, redirect, *plant)
            run = run_mutant_attempt(case, script, "-AttemptSeconds", seconds, mode="hang3")
            try:
                assert (run.calls, len(run.roots), len(run.children)) == (1, 1, 3), run.output
                assert run.returncode != 0
                output = run.diagnostic
                assert f"{phase} process table read failed: planted table read error" in output
                assert [running(pid) for pid in (*run.roots, *run.children)] == [not cleanup] * 4
                if cleanup and phase == "final":
                    assert "Last attempt ran past 2 s (exit code " in output
            finally:
                stop_children(run)


TERMINAL_REASON = (
    '    $failure = "vcpkg install failed for $Triplet after $attempt attempt(s). Last attempt $reason"',
    '    $failure = "vcpkg install failed for $Triplet after $attempt attempt(s)"',
)


def test_terminal_error_names_the_last_attempt(tmp_path: Path) -> None:
    for mode, reason in (("hang", "ran past 2 s (exit code 137)"), ("fail", "exited 7")):
        for report_reason in (True, False):
            case = tmp_path / f"{mode}-{report_reason}"
            case.mkdir()
            script = SCRIPT if report_reason else mutant(case, *TERMINAL_REASON)
            run = run_mutant_attempt(
                case, script, "-AttemptSeconds", "2", "-Attempts", "1", mode=mode
            )
            try:
                assert (run.calls, run.exports) == (1, ()), run.output
                assert run.returncode != 0
                output = run.diagnostic
                assert (f"Last attempt {reason}" in output) is report_reason
            finally:
                stop_children(run)


IDENTITY_FAILURE = (
    "        $Process.get_StartTime()",
    """        if ($HoldHandle -and $Process.ProcessName -eq "sleep") {
            throw "planted start time error"
        }
        $Process.get_StartTime()""",
)
FORGET_UNIDENTIFIED = ("        $Unidentified[$Process.Id] = $reason", "")


def test_unidentified_member_prevents_retry(tmp_path: Path) -> None:
    for fail_closed in (True, False):
        case = tmp_path / str(fail_closed)
        case.mkdir()
        bypass = () if fail_closed else (FORGET_UNIDENTIFIED,)
        script = mutant(case, *IDENTITY_FAILURE, *bypass)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2")
        try:
            assert len(run.children) == 1, run.output
            assert not running(run.children[0])
            assert (run.returncode, run.calls) == ((1, 1) if fail_closed else (0, 2)), run.output
            if fail_closed:
                output = run.diagnostic
                assert f"could not verify identity of vcpkg process {run.children[0]}" in output
                assert "planted start time error" in output
        finally:
            stop_children(run)


REAP_BEFORE_START_TIME_READ = (
    "        $Process.get_StartTime()",
    """        if ($HoldHandle -and $Process.ProcessName -eq "sleep" -and !$script:ReapedTestPid) {
            $script:ReapedTestPid = $Process.Id
            $Process.Kill()
            if (-not $Process.WaitForExit(1000)) { throw "fixture child did not exit" }
            throw "planted start time read after exit"
        }
        $Process.get_StartTime()""",
)
STALE_EXIT_STATUS = (
    "        if ($Process.HasExited -eq $true) {",
    "        if ($Process.Id -ne $script:ReapedTestPid -and $Process.HasExited -eq $true) {",
)
SKIP_ABSENCE_CHECK = (
    "            if ($null -eq $current -or $current.HasExited -eq $true) {",
    "            if ($false) {",
)


def test_absent_member_with_stale_exit_status_does_not_prevent_retry(tmp_path: Path) -> None:
    for check_absence in (True, False):
        case = tmp_path / str(check_absence)
        case.mkdir()
        bypass = () if check_absence else (SKIP_ABSENCE_CHECK,)
        script = mutant(case, *REAP_BEFORE_START_TIME_READ, STALE_EXIT_STATUS, *bypass)
        run = run_mutant_attempt(case, script, "-AttemptSeconds", "2", mode="hang3")
        try:
            assert (len(run.roots), len(run.children)) == (1, 3), run.output
            assert not any(running(pid) for pid in (*run.roots, *run.children))
            assert (run.returncode, run.calls) == ((0, 2) if check_absence else (1, 1)), run.output
            if not check_absence:
                assert "planted start time read after exit" in run.diagnostic
        finally:
            stop_children(run)
