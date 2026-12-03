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

# Maximum wait between process-table reads, excluding the time spent reading.
$PollMilliseconds = 2000

# Get-Process distinguishes an absent PID from other lookup errors.
function Find-ProcessById {
    param([int]$Id)
    try {
        Get-Process -Id $Id -ErrorAction Stop
    }
    catch {
        if ($_.FullyQualifiedErrorId -notlike 'NoProcessFoundForGivenId,*') {
            throw
        }
    }
}

function Read-ProcessStartTime {
    param([System.Diagnostics.Process]$Process, [hashtable]$Unidentified, [switch]$HoldHandle)
    try {
        if ($HoldHandle) {
            # On Windows the handle keeps the ID from reuse and the exit code readable.
            $null = $Process.get_Handle()
        }
        $Process.get_StartTime()
    }
    catch {
        $reason = $_.Exception.Message
        if ($Process.HasExited -eq $true) {
            return
        }
        try {
            # The process can disappear after Get-Process returned its object.
            $current = Find-ProcessById -Id $Process.Id
            if ($null -eq $current -or $current.HasExited -eq $true) {
                return
            }
        }
        catch {
            $reason += " | process lookup failed: $($_.Exception.Message)"
        }
        $Unidentified[$Process.Id] = $reason
    }
}

function Read-ProcessAncestry {
    $table = @{}
    $byParent = @{}
    foreach ($candidate in Get-Process -ErrorAction Stop) {
        $table[$candidate.Id] = $candidate
        $parent = $candidate.Parent
        if ($null -eq $parent) {
            continue
        }
        # Parent lookup supplies the parent's start time as well as its ID.
        $key = [ValueTuple[int, datetime]]::new($parent.Id, $parent.StartTime)
        if (-not $byParent.ContainsKey($key)) {
            $byParent[$key] = [System.Collections.Generic.List[System.Diagnostics.Process]]::new()
        }
        $byParent[$key].Add($candidate)
    }
    @{ Table = $table; ByParent = $byParent }
}

function Get-LiveSeeds {
    param([hashtable]$Table, [object[]]$Members, [hashtable]$Unidentified)
    foreach ($entry in $Members) {
        $current = $Table[$entry.Process.Id]
        if ($null -eq $current -or $null -eq $entry.StartTime) {
            continue
        }
        $liveStart = Read-ProcessStartTime -Process $current -Unidentified $Unidentified
        if ($null -ne $liveStart -and $liveStart -eq $entry.StartTime) {
            $entry
        }
    }
}

# Keep observed descendants after their parent exits. The exited parent cannot
# lead to an orphan: the orphan names no parent on Windows and names its adopter
# on Linux. Only identities still in this table read seed the walk.
#
# A descendant started and orphaned between reads can escape the stop. See
# docs/development/ci.md for when to switch to a Windows job object.
function Add-ProcessTree {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified)
    $snapshot = Read-ProcessAncestry
    $generation = @(Get-LiveSeeds -Table $snapshot.Table -Members (@($Root) + @($Seen.Values)) -Unidentified $Unidentified)
    for ($depth = 0; $depth -lt 64 -and $generation.Count -gt 0; $depth++) {
        $next = @()
        foreach ($entry in $generation) {
            $key = [ValueTuple[int, datetime]]::new($entry.Process.Id, $entry.StartTime)
            foreach ($child in $snapshot.ByParent[$key]) {
                if ($child.Id -eq $Root.Process.Id) {
                    continue
                }
                $startTime = Read-ProcessStartTime -Process $child -Unidentified $Unidentified -HoldHandle
                if ($null -eq $startTime -or $startTime -eq $Seen[$child.Id].StartTime) {
                    continue
                }
                $member = [pscustomobject]@{ Process = $child; StartTime = $startTime }
                $Seen[$child.Id] = $member
                $next += $member
            }
        }
        $generation = $next
    }
}

# Wait up to $PollMilliseconds per pass, then read the process table.
function Wait-Attempt {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [int]$Milliseconds)
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    $passes = [int][Math]::Ceiling($Milliseconds / $PollMilliseconds)
    for ($pass = 0; $pass -lt $passes; $pass++) {
        $left = $Milliseconds - $clock.ElapsedMilliseconds
        if ($left -le 0) {
            break
        }
        if ($Root.Process.WaitForExit([int][Math]::Min($PollMilliseconds, $left))) {
            return $true
        }
        try {
            Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified
        }
        catch {
            throw "poll process table read failed: $($_.Exception.Message)"
        }
    }
    $false
}

function Test-ProcessIdentity {
    param([object]$Entry, [hashtable]$Unidentified)
    if ($null -eq $Entry.StartTime) {
        return $false
    }
    try {
        $current = Find-ProcessById -Id $Entry.Process.Id
    }
    catch {
        $Unidentified[$Entry.Process.Id] = $_.Exception.Message
        return $false
    }
    if ($null -eq $current) {
        return $false
    }
    $startTime = Read-ProcessStartTime -Process $current -Unidentified $Unidentified
    $null -ne $startTime -and $startTime -eq $Entry.StartTime
}

function Wait-StoppedMembers {
    param([object[]]$Members, [int]$Seconds, [System.Collections.Generic.List[string]]$Errors)
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    $running = @()
    foreach ($member in $Members) {
        try {
            $left = [Math]::Max(0, $Seconds * 1000 - $clock.ElapsedMilliseconds)
            if (-not $member.WaitForExit([int]$left)) {
                $running += $member.Id
            }
        }
        catch {
            $Errors.Add("could not wait for vcpkg process $($member.Id): $($_.Exception.Message)")
        }
    }
    if ($running.Count -gt 0) {
        $Errors.Add("process(es) $($running -join ', ') of vcpkg still ran $Seconds s after the stop")
    }
}

function Stop-ProcessTree {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [int]$Seconds)
    $errors = [System.Collections.Generic.List[string]]::new()
    try {
        Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified
    }
    catch {
        $errors.Add("final process table read failed: $($_.Exception.Message)")
    }
    $waiting = @()
    foreach ($entry in @($Root) + @($Seen.Values)) {
        $member = $entry.Process
        try {
            if (-not (Test-ProcessIdentity -Entry $entry -Unidentified $Unidentified)) {
                continue
            }
            $waiting += $member
            # Kill($true) reaches children started since the read. The held native
            # handle prevents PID reuse on Windows. Unix can recycle the ID
            # between the fresh identity check and the kill.
            $member.Kill($true)
        }
        catch [System.ComponentModel.Win32Exception], [System.AggregateException] {
            Write-Warning "stopping process $($member.Id) of vcpkg raised: $($_.Exception.Message)"
        }
        catch {
            $errors.Add("could not stop vcpkg process $($member.Id): $($_.Exception.Message)")
        }
    }
    Wait-StoppedMembers -Members $waiting -Seconds $Seconds -Errors $errors
    foreach ($id in $Unidentified.Keys) {
        $errors.Add("could not verify identity of vcpkg process ${id}: $($Unidentified[$id])")
    }
    if ($errors.Count -gt 0) {
        throw ($errors -join ' | ')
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
    $seen = @{}
    $unidentified = @{}
    $rootStart = Read-ProcessStartTime -Process $process -Unidentified $unidentified -HoldHandle
    $root = [pscustomobject]@{ Process = $process; StartTime = $rootStart }
    $exited = $false
    $waitError = $null
    $stopError = $null
    try {
        $exited = Wait-Attempt -Root $root -Seen $seen -Unidentified $unidentified -Milliseconds ($AttemptSeconds * 1000)
    }
    catch {
        $waitError = $_.Exception.Message
    }
    if ($exited -and $process.ExitCode -eq 0 -and $unidentified.Count -eq 0) {
        break
    }
    if ($exited) {
        Write-Warning "vcpkg install attempt $attempt of $Attempts for $Triplet exited $($process.ExitCode)"
    }
    try {
        Stop-ProcessTree -Root $root -Seen $seen -Unidentified $unidentified -Seconds $StopSeconds
    }
    catch {
        $stopError = $_.Exception.Message
    }
    $exitCode = $process.ExitCode
    $reason = if ($null -ne $waitError) {
        "wait failed: $waitError"
    } elseif ($exited) {
        "exited $exitCode"
    } else {
        "ran past $AttemptSeconds s"
    }
    if (-not $exited -and $null -ne $exitCode) {
        $reason += " (exit code $exitCode)"
    }
    $failure = "vcpkg install failed for $Triplet after $attempt attempt(s). Last attempt $reason"
    if ($null -ne $stopError) {
        throw "$failure. Cleanup failed: $stopError"
    }
    if ($null -ne $waitError) {
        throw $failure
    }
    if (-not $exited) {
        # vcpkg can exit 0 on its own between the timed wait and the stop.
        $raced = $process.ExitCode -eq 0
        if ($raced) {
            break
        }
        Write-Warning "vcpkg install attempt $attempt of $Attempts for $Triplet ran past $AttemptSeconds s; stopped it and its child processes"
    }
    if ($attempt -eq $Attempts) {
        throw $failure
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
