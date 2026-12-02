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
    for _ in 1 2 3; do
        sleep 300 </dev/null >/dev/null 2>&1 &
        echo "$!" >>"$STUB_DIR/child$n"
    done
    wait
    ;;
orphan)
    (
        sleep 300 </dev/null >/dev/null 2>&1 &
        echo "$!" >"$STUB_DIR/child$n"
        sleep 4
    ) </dev/null >/dev/null 2>&1 &
    sleep 300 </dev/null >/dev/null 2>&1 &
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


def pwsh_or_skip() -> str:
    pwsh = shutil.which("pwsh")
    if os.name == "nt":
        pytest.skip("the vcpkg stand-in is a bash script; the Windows CI jobs run the real install")
    elif pwsh is None and os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail("pwsh is missing, but every GitHub-hosted runner image ships it")
    elif pwsh is None:
        pytest.skip("pwsh is not installed")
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
    for pid in run.children:
        if running(pid):
            os.kill(pid, signal.SIGKILL)


def run_script(
    tmp_path: Path,
    modes: tuple[str, ...],
    *args: str,
    script: Path = SCRIPT,
    timeout_seconds: float = 60.0,
) -> ScriptRun:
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
    )


def mutant(tmp_path: Path, old: str, new: str, *more: tuple[str, str]) -> Path:
    text = SCRIPT.read_text(encoding="utf-8")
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
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "still runs" not in run.output
        assert not running(run.children[0])
    finally:
        stop_children(run)


def test_a_read_of_the_processes_only_at_the_stop_misses_a_child_left_behind(
    tmp_path: Path,
) -> None:
    script = mutant(tmp_path, "Add-ProcessTree -Root $Process -Seen $Seen", "")
    work = tmp_path / "work"
    work.mkdir()
    run = child_left_behind(work, script)
    try:
        assert (run.calls, len(run.children), run.exports) == (2, 1, ()), run.output
        assert run.returncode != 0
        assert (
            f"vcpkg stand-in call 2: process {run.children[0]} of an earlier call still runs"
            in run.output
        )
    finally:
        stop_children(run)


def test_a_retry_next_to_a_live_child_of_the_attempt_before_fails(
    tmp_path: Path,
) -> None:
    script = mutant(
        tmp_path,
        "Stop-ProcessTree -Target $process -Seen $seen -Seconds $StopSeconds",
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
ATTEMPT_WAIT = "Wait-Attempt -Process $process -Seen $seen -Milliseconds ($AttemptSeconds * 1000)"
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
    assert f"for {TRIPLET} ran past 900 s" in run.output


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
    "Stop-ProcessTree -Target $process -Seen $seen -Seconds $StopSeconds",
    "if (-not $exited) { Stop-ProcessTree -Target $process -Seen $seen -Seconds $StopSeconds }",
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


def test_the_defaults_are_two_attempts_of_900_seconds_and_a_60_second_stop() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "[int]$AttemptSeconds = 900," in script
    assert "[int]$Attempts = 2," in script
    assert "[int]$StopSeconds = 60\n" in script
    assert "$PollMilliseconds = 2000\n" in script


def test_an_attempt_without_a_time_limit_hangs_the_step(tmp_path: Path) -> None:
    script = mutant(
        tmp_path,
        "$Process.WaitForExit([int][Math]::Min($PollMilliseconds, $left))",
        "$Process.WaitForExit()",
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


KILL_OF_VCPKG_ALONE = ("$member.Kill($true)", "if ($member -eq $Target) { $member.Kill() }")
# A 2 s attempt and one 4 s wait shared by its three children take 6 s, plus the start and exit
# of pwsh. One 4 s wait for each child takes at least 2 + 3 * 4 = 14 s.
SHARED_STOP_STEP_SECONDS = 11
ONE_WAIT_EACH = (
    "$left = [Math]::Max(0, $Seconds * 1000 - $clock.ElapsedMilliseconds)",
    "$left = $Seconds * 1000",
)


def stop_of_three_children(tmp_path: Path, *plants: tuple[str, str]) -> tuple[ScriptRun, float]:
    """Run a hung attempt whose stop leaves its three children running, and time the step."""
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
        named = re.search(r"process\(es\) ([0-9, ]+) of vcpkg still ran 4 s", run.output)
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
        f"if ($member -eq $Target) {{ $member.Kill() }} else {{ {RAISE_WIN32} }}",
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
        named = re.search(r"process\(es\) ([0-9, ]+) of vcpkg still ran 2 s", run.output)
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
        # pwsh wraps the error text at the console width, so only its start is matched.
        assert (
            'Exception calling "Kill" with "1" argument(s): "No process is associated' in run.output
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
