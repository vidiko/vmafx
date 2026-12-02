# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Install zimg and a working pkg-config on a Windows CI runner, and export both
# to the steps that follow (ADR-3396).
#
# The default build needs zimg, and Meson finds it through pkg-config. The only
# pkg-config on a hosted runner is Strawberry Perl's, which Meson refuses as
# broken, so the job installs pkgconf from vcpkg and names it in PKG_CONFIG.
#
# The triplet must match the C runtime of the build, because a static zimg
# carries that runtime into the link: `x64-windows-static-md` for /MD, which is
# what a release buildtype selects, and `x64-windows-static` for -Db_vscrt=mt.
#
# zimg's pkg-config file names libstdc++ as a private library by default, and a
# static link reads it: `link` then stops at LNK1181 on stdc++.lib. MSVC has no
# such library and its own C++ runtime links on its own, so the name is removed.
#
# Usage: pwsh -File scripts/ci/setup-zimg-windows.ps1 -Triplet <vcpkg triplet>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Triplet,

    # One vcpkg install attempt may run this long; then it and every process it
    # started are stopped. The slowest healthy install measured took 541 s (31
    # Windows jobs, 2026-12-02), so 900 s keeps a margin of 1.66.
    [ValidateRange(1, 3600)]
    [int]$AttemptSeconds = 900,

    # Attempts in all, the first one included.
    [ValidateRange(1, 3)]
    [int]$Attempts = 2,

    # After a stop, vcpkg and every process it started have this long to exit;
    # one still running then fails the step, so no attempt runs next to it.
    [ValidateRange(1, 600)]
    [int]$StopSeconds = 60
)

$ErrorActionPreference = 'Stop'

# How often a running attempt reads the processes vcpkg started.
$PollMilliseconds = 2000

# Add to $Seen, keyed by process ID, every process that $Root or a process
# already in $Seen started, from one read of the process table; a walk of at
# most 64 generations. A process stays in $Seen after its parent exits, so the
# stop still reaches it: from then on it names no parent on Windows, and on
# Linux it names the process that adopted it.
#
# What this leaves open: a process that a descendant starts and leaves behind
# within one $PollMilliseconds interval, before any read sees it, is never
# stopped, and the step can then fail on it running next to the retry or end
# with it still running. A Windows job object would close that window; see
# docs/development/ci.md for when to switch.
function Add-ProcessTree {
    param(
        [Parameter(Mandatory = $true)][System.Diagnostics.Process]$Root,
        [Parameter(Mandatory = $true)][hashtable]$Seen
    )
    $byParent = @{}
    foreach ($candidate in Get-Process) {
        $parent = $candidate.Parent
        if ($null -eq $parent) {
            continue
        }
        if (-not $byParent.ContainsKey($parent.Id)) {
            $byParent[$parent.Id] = [System.Collections.Generic.List[System.Diagnostics.Process]]::new()
        }
        $byParent[$parent.Id].Add($candidate)
    }
    $generation = @($Root.Id) + @($Seen.Keys)
    for ($depth = 0; $depth -lt 64 -and $generation.Count -gt 0; $depth++) {
        $next = @()
        foreach ($id in $generation) {
            if (-not $byParent.ContainsKey($id)) {
                continue
            }
            foreach ($child in $byParent[$id]) {
                if ($child.Id -eq $Root.Id -or $Seen.ContainsKey($child.Id)) {
                    continue
                }
                $next += $child.Id
                try {
                    # An open handle keeps the process ID from reuse on Windows,
                    # and the exit readable after the process has gone.
                    $null = $child.Handle
                }
                catch [System.ComponentModel.Win32Exception], [System.InvalidOperationException] {
                    # Exited since the read, or not ours to open: nothing to stop.
                    continue
                }
                $Seen[$child.Id] = $child
            }
        }
        $generation = $next
    }
}

# Wait for $Process for at most $Milliseconds on a monotonic clock, and read the
# processes it started into $Seen every $PollMilliseconds meanwhile. True when
# it exited in time.
function Wait-Attempt {
    param(
        [Parameter(Mandatory = $true)][System.Diagnostics.Process]$Process,
        [Parameter(Mandatory = $true)][hashtable]$Seen,
        [Parameter(Mandatory = $true)][int]$Milliseconds
    )
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    # Every pass but the last waits a whole interval, so this bound is enough.
    $passes = [int][Math]::Ceiling($Milliseconds / $PollMilliseconds)
    for ($pass = 0; $pass -lt $passes; $pass++) {
        $left = $Milliseconds - $clock.ElapsedMilliseconds
        if ($left -le 0) {
            break
        }
        if ($Process.WaitForExit([int][Math]::Min($PollMilliseconds, $left))) {
            return $true
        }
        Add-ProcessTree -Root $Process -Seen $Seen
    }
    $false
}

# Stop $Target and every process in $Seen, each with the processes it started,
# then wait for all of them for at most $Seconds in all; throw if one still
# runs then.
function Stop-ProcessTree {
    param(
        [Parameter(Mandatory = $true)][System.Diagnostics.Process]$Target,
        [Parameter(Mandatory = $true)][hashtable]$Seen,
        [Parameter(Mandatory = $true)][int]$Seconds
    )
    # A last read right before the stop.
    Add-ProcessTree -Root $Target -Seen $Seen
    $members = @($Target) + @($Seen.Values)
    foreach ($member in $members) {
        try {
            # Kill($true) also stops what the process started since the last read.
            $member.Kill($true)
        }
        catch [System.ComponentModel.Win32Exception], [System.AggregateException] {
            # A process that is already exiting, or one the kill could not reach:
            # the wait below decides whether the attempt is over.
            Write-Warning "stopping process $($member.Id) of vcpkg raised: $($_.Exception.Message)"
        }
    }
    # One budget for all of them, on a monotonic clock.
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    $running = @()
    foreach ($member in $members) {
        $left = [Math]::Max(0, $Seconds * 1000 - $clock.ElapsedMilliseconds)
        if (-not $member.WaitForExit([int]$left)) {
            $running += $member.Id
        }
    }
    if ($running.Count -gt 0) {
        throw "process(es) $($running -join ', ') of vcpkg still ran $Seconds s after the stop"
    }
}

# A vcpkg download can hang without end: on 2026-12-02 one stopped at
# `Downloading msys2-coreutils-8.32-5` until the job's 120-minute limit (job
# 143457007517). Each attempt therefore runs as a child process with a time
# limit, and a stopped or failed attempt is tried again. vcpkg writes a
# download to a part file named after its process ID and renames it only when
# it is complete, so a stopped attempt leaves nothing the next one reads.
$vcpkg = (Get-Command vcpkg -CommandType Application -TotalCount 1).Source
$arguments = 'install', "zimg:$Triplet", "pkgconf:$Triplet"
for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
    $process = Start-Process -FilePath $vcpkg -ArgumentList $arguments -NoNewWindow -PassThru
    # Reading the handle once keeps it open, so ExitCode can be read after the
    # process exits; a process started this way reports no exit code without it.
    $null = $process.Handle
    $seen = @{}
    $exited = Wait-Attempt -Process $process -Seen $seen -Milliseconds ($AttemptSeconds * 1000)
    if ($exited -and $process.ExitCode -eq 0) {
        break
    }
    if ($exited) {
        Write-Warning "vcpkg install attempt $attempt of $Attempts for $Triplet exited $($process.ExitCode)"
    }
    # A failed attempt can leave processes it started running, and one past its
    # limit still runs: both are stopped the same way before the next attempt.
    Stop-ProcessTree -Target $process -Seen $seen -Seconds $StopSeconds
    if (-not $exited) {
        # vcpkg can exit on its own between the timed wait and the stop. Kill
        # returns without an error for a process that has exited, and an exit
        # code of 0 there is a complete install: a stop ends with -1 on Windows.
        $raced = $process.ExitCode -eq 0
        if ($raced) {
            break
        }
        Write-Warning "vcpkg install attempt $attempt of $Attempts for $Triplet ran past $AttemptSeconds s; stopped it and its child processes"
    }
    if ($attempt -eq $Attempts) {
        throw "vcpkg install failed for $Triplet after $Attempts attempt(s) of at most $AttemptSeconds s each"
    }
}

$prefix = "$env:VCPKG_INSTALLATION_ROOT/installed/$Triplet" -replace '\\', '/'
$pkgconf = "$prefix/tools/pkgconf/pkgconf.exe"
$pcDir = "$prefix/lib/pkgconfig"
$searchPath = if ($env:PKG_CONFIG_PATH) { "$pcDir;$env:PKG_CONFIG_PATH" } else { $pcDir }

foreach ($file in "$prefix/lib/pkgconfig/zimg.pc", "$prefix/debug/lib/pkgconfig/zimg.pc") {
    if (Test-Path $file) {
        $text = (Get-Content -Raw $file) -replace '-lstdc\+\+', ''
        Set-Content -NoNewline -Path $file -Value $text
    }
}

$env:PKG_CONFIG_PATH = $searchPath
& $pkgconf --exists 'zimg >= 2.7'
if ($LASTEXITCODE -ne 0) {
    throw "$pkgconf cannot resolve zimg >= 2.7 from $pcDir (exit $LASTEXITCODE)"
}
$staticLibs = & $pkgconf --static --libs zimg
if ($LASTEXITCODE -ne 0 -or "$staticLibs" -match 'stdc\+\+') {
    throw "zimg.pc still asks a static link for libstdc++: $staticLibs"
}
Write-Host "zimg $(& $pkgconf --modversion zimg) through $pkgconf"

Add-Content -Path $env:GITHUB_ENV -Value "PKG_CONFIG=$pkgconf"
Add-Content -Path $env:GITHUB_ENV -Value "PKG_CONFIG_PATH=$searchPath"
