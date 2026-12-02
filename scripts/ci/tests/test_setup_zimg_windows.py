# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Every Windows job installs zimg through one script, with its C runtime's triplet, and the
script bounds each vcpkg install attempt and tries a stopped or failed one again."""

from __future__ import annotations

import os
import re
import shutil
import signal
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
# pkgconf:<triplet>` exits 8. Call n reads its mode from line n of $STUB_DIR/modes: `hang` starts
# a child process that outlives a kill of the stand-in alone and waits for it, `fail` exits 7, and
# `ok` installs a pkgconf stand-in and a zimg.pc that names libstdc++.
VCPKG_STAND_IN = r"""#!/usr/bin/env bash
n=$(($(cat "$STUB_DIR/calls" 2>/dev/null || echo 0) + 1))
echo "$n" >"$STUB_DIR/calls"
if [ "$#" -ne 3 ] || [ "$1" != install ] || [ "$2" != "zimg:$STUB_TRIPLET" ] ||
    [ "$3" != "pkgconf:$STUB_TRIPLET" ]; then
    echo "vcpkg stand-in call $n: unexpected arguments: $*"
    exit 8
fi
mode=$(sed -n "${n}p" "$STUB_DIR/modes")
echo "vcpkg stand-in call $n: $mode"
case "$mode" in
hang)
    sleep 300 </dev/null >/dev/null 2>&1 &
    echo "$!" >"$STUB_DIR/child$n"
    wait
    ;;
fail)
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
            int(path.read_text(encoding="utf-8")) for path in sorted(stub_dir.glob("child*"))
        ),
        exports=tuple(env_file.read_text(encoding="utf-8").splitlines()),
    )


def mutant(tmp_path: Path, old: str, new: str) -> Path:
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path = tmp_path / "mutant.ps1"
    path.write_text(text.replace(old, new), encoding="utf-8")
    return path


def test_a_hung_attempt_is_stopped_with_its_children_and_tried_again(tmp_path: Path) -> None:
    run = run_script(tmp_path, ("hang", "ok"), "-AttemptSeconds", "2")
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "attempt 1 of 2" in run.output
        assert "ran past 2 s; stopped it and its child processes" in run.output
        # The script waits for the child before it goes on, so it has exited by now.
        assert not running(run.children[0])
        assert [line.split("=", 1)[0] for line in run.exports] == [
            "PKG_CONFIG",
            "PKG_CONFIG_PATH",
        ]
    finally:
        stop_children(run)


# vcpkg finishes between the timed wait and the stop: the plant makes the wait report a time-out
# for an install that has exited, so the stop meets a process that is gone.
RACED_WAIT = (
    "$process.WaitForExit($AttemptSeconds * 1000)",
    "$process.WaitForExit($AttemptSeconds * 1000) -and $false",
)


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
    script = mutant(tmp_path, *RACED_WAIT)
    text = script.read_text(encoding="utf-8")
    check = "$raced = $process.ExitCode -eq 0"
    assert text.count(check) == 1
    script.write_text(text.replace(check, "$raced = $false"), encoding="utf-8")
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


def test_bounds_outside_their_range_are_refused(tmp_path: Path) -> None:
    for name, value in (
        ("-Attempts", "0"),
        ("-Attempts", "4"),
        ("-AttemptSeconds", "0"),
        ("-AttemptSeconds", "3601"),
        ("-StopSeconds", "0"),
        ("-StopSeconds", "601"),
    ):
        case = tmp_path / f"{name.lstrip('-')}-{value}"
        case.mkdir()
        run = run_script(case, ("ok",), name, value)
        assert (run.calls, run.exports) == (0, ()), (name, value, run.output)
        assert run.returncode != 0, (name, value)


def test_the_defaults_are_two_attempts_of_900_seconds_and_a_60_second_stop() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "[int]$AttemptSeconds = 900," in script
    assert "[int]$Attempts = 2," in script
    assert "[int]$StopSeconds = 60\n" in script


def test_an_attempt_without_a_time_limit_hangs_the_step(tmp_path: Path) -> None:
    script = mutant(
        tmp_path,
        "$process.WaitForExit($AttemptSeconds * 1000)",
        "$process.WaitForExit()",
    )
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(CommandTimedOut):
        run_script(work, ("hang", "ok"), "-AttemptSeconds", "2", script=script, timeout_seconds=10)


def test_a_kill_of_vcpkg_alone_fails_on_the_child_still_running(tmp_path: Path) -> None:
    script = mutant(tmp_path, "$Target.Kill($true)", "$Target.Kill()")
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(
        work, ("hang", "ok"), "-AttemptSeconds", "2", "-StopSeconds", "2", script=script
    )
    try:
        assert (run.calls, len(run.children), run.exports) == (1, 1, ()), run.output
        assert run.returncode != 0
        assert f"process(es) {run.children[0]} of vcpkg still ran 2 s after the stop" in run.output
        assert running(run.children[0])
    finally:
        stop_children(run)


# Each plant runs after the real kill, inside the same try block, and raises from a .NET call
# as the kill itself would.
RAISE_WIN32 = '$null = [System.Diagnostics.Process]::Start("/no-such-program-for-the-test")'
RAISE_AGGREGATE = '[System.Threading.Tasks.Task]::FromException([Exception]::new("planted")).Wait()'
RAISE_OTHER = "[System.Diagnostics.Process]::new().Kill($true)"


def stop_error_is_a_warning(tmp_path: Path, plant: str, message: str) -> None:
    script = mutant(tmp_path, "$Target.Kill($true)", f"$Target.Kill($true); {plant}")
    work = tmp_path / "work"
    work.mkdir()
    run = run_script(work, ("hang", "ok"), "-AttemptSeconds", "2", script=script)
    try:
        assert (run.returncode, run.calls, len(run.children)) == (0, 2, 1), run.output
        assert "stopping vcpkg (process " in run.output
        assert message in run.output
        assert not running(run.children[0])
    finally:
        stop_children(run)


def test_a_win32_error_of_the_stop_is_a_warning_and_the_wait_decides(tmp_path: Path) -> None:
    stop_error_is_a_warning(tmp_path, RAISE_WIN32, "An error occurred trying to start process")


def test_an_aggregate_error_of_the_stop_is_a_warning_and_the_wait_decides(
    tmp_path: Path,
) -> None:
    stop_error_is_a_warning(tmp_path, RAISE_AGGREGATE, "One or more errors occurred. (planted)")


def test_any_other_error_of_the_stop_fails_the_step(tmp_path: Path) -> None:
    script = mutant(tmp_path, "$Target.Kill($true)", f"$Target.Kill($true); {RAISE_OTHER}")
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
