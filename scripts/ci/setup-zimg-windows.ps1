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

function Read-LinuxProcessRecord {
    param([int]$Id)
    $stat = [IO.File]::ReadAllText("/proc/$Id/stat")
    # comm can contain spaces and parentheses. The suffix starts at field 3.
    $end = $stat.LastIndexOf([char]41)
    $fields = $stat.Substring($end + 1).Trim() -split "\s+"
    if ($end -lt 0 -or $fields.Count -lt 20) {
        throw "invalid process stat record for $Id"
    }
    $startTick = [uint64]$fields[19]
    @{ ParentId = [int]$fields[1]; StartTime = $startTick; Exited = $fields[0] -in "Z", "X" }
}

if ($IsWindows) {
    # Use the PID query behind PowerShell Parent, before its lookup can hide errors.
    $parentQuery = [Microsoft.PowerShell.ProcessCodeMethods].GetMethod(
        "GetParentPid", [Reflection.BindingFlags]"NonPublic, Static")
}

function Register-ProcessReadFailure {
    param([System.Diagnostics.Process]$Process, [hashtable]$Unidentified, [string]$Reason)
    try {
        if ($Process.HasExited -eq $true) {
            return
        }
        $current = Find-ProcessById -Id $Process.Id
        if ($null -eq $current -or $current.HasExited -eq $true) {
            return
        }
    }
    catch {
        $Reason += " | process lookup failed: $($_.Exception.Message)"
    }
    $Unidentified[$Process.Id] = $Reason
}

function Read-ProcessRecord {
    param([System.Diagnostics.Process]$Process, [hashtable]$Unidentified,
        [switch]$HoldHandle, [switch]$IncludeParent)
    try {
        if (-not $IsWindows) {
            return Read-LinuxProcessRecord -Id $Process.Id
        }
        if ($HoldHandle -or $IncludeParent) {
            # Hold the Windows process before reading either part of its identity.
            $null = $Process.get_Handle()
        }
        $parentId = 0
        if ($IncludeParent) {
            # NtQueryInformationProcess reads the inherited PID through that handle.
            $parentId = $parentQuery.Invoke($null, @($Process))
            if ($parentId -eq -1) {
                throw "NtQueryInformationProcess failed for $($Process.Id)"
            }
        }
        @{ ParentId = $parentId; StartTime = $Process.get_StartTime(); Exited = $Process.HasExited }
    }
    catch {
        Register-ProcessReadFailure -Process $Process -Unidentified $Unidentified -Reason $_.Exception.Message
    }
}

function Add-AncestryCandidate {
    param([hashtable]$ByParent, [int]$ParentId, [object]$Candidate)
    if ($ParentId -le 0) {
        return
    }
    if (-not $ByParent.ContainsKey($ParentId)) {
        $ByParent[$ParentId] = [System.Collections.Generic.List[object]]::new()
    }
    $ByParent[$ParentId].Add($Candidate)
}

function Read-ProcessAncestry {
    param([hashtable]$Unidentified)
    $table = @{}
    $byParent = @{}
    foreach ($candidate in Get-Process -ErrorAction Stop) {
        if ($IsWindows) {
            $table[$candidate.Id] = $candidate
            continue
        }
        $record = Read-ProcessRecord -Process $candidate -Unidentified $Unidentified
        if ($null -eq $record -or $record.Exited) {
            continue
        }
        $record.Process = $candidate
        $table[$candidate.Id] = $record
        Add-AncestryCandidate -ByParent $byParent -ParentId $record.ParentId -Candidate $record
    }
    if ($IsWindows) {
        # Use the table as a shortlist. Opening full handles on unrelated system
        # processes can fail. The walk validates each shortlisted child by handle.
        $hints = Get-CimInstance -ClassName Win32_Process -Property ProcessId,ParentProcessId -OperationTimeoutSec 5
        foreach ($hint in $hints) {
            $candidate = $table[[int]$hint.ProcessId]
            if ($null -ne $candidate) {
                Add-AncestryCandidate -ByParent $byParent -ParentId $hint.ParentProcessId -Candidate $candidate
            }
        }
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
        if ($IsWindows) {
            # The held process prevents reuse while we read the current object.
            $current = Read-ProcessRecord -Process $current -Unidentified $Unidentified
        }
        $liveStart = $current.StartTime
        if ($null -ne $liveStart -and $liveStart -eq $entry.StartTime -and -not $current.Exited) {
            if ($IsWindows -or (Test-LinuxWalkParent -Entry $entry -Unidentified $Unidentified)) {
                $entry
            }
        }
    }
}

function Test-LinuxWalkParent {
    param([object]$Entry, [hashtable]$Unidentified)
    # A parent can recycle while the rest of the snapshot is being read.
    $record = Read-ProcessRecord -Process $Entry.Process -Unidentified $Unidentified
    $null -ne $record -and -not $record.Exited -and $record.StartTime -eq $Entry.StartTime
}

function Read-TreeChild {
    param([object]$Candidate, [object]$Parent, [hashtable]$Seen, [hashtable]$Unidentified)
    $child = $Candidate
    if ($IsWindows) {
        if ($Seen.ContainsKey($Candidate.Id)) {
            return
        }
        $child = Read-ProcessRecord -Process $Candidate -Unidentified $Unidentified -IncludeParent
        if ($null -ne $child) {
            $child.Process = $Candidate
        }
    }
    if ($null -ne $child -and -not $child.Exited -and
        $child.ParentId -eq $Parent.Process.Id -and $child.StartTime -ge $Parent.StartTime) {
        return $child
    }
    if ($IsWindows) {
        $Candidate.Dispose()
    }
}

# Retain observed descendants when their parent exits. During polling, only
# live identities seed the walk. During a Windows stop, the held handles also
# let exited members seed it because their children keep the original PPID.
function Add-ProcessTree {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [switch]$IncludeExitedParents)
    $snapshot = Read-ProcessAncestry -Unidentified $Unidentified
    $members = @($Root) + @($Seen.Values)
    $generation = if ($IncludeExitedParents) {
        @($members.Where({ $null -ne $_.StartTime }))
    } else {
        @(Get-LiveSeeds -Table $snapshot.Table -Members $members -Unidentified $Unidentified)
    }
    for ($depth = 0; $depth -lt 64 -and $generation.Count -gt 0; $depth++) {
        $next = @()
        foreach ($entry in $generation) {
            foreach ($candidate in $snapshot.ByParent[$entry.Process.Id]) {
                $child = Read-TreeChild -Candidate $candidate -Parent $entry -Seen $Seen -Unidentified $Unidentified
                if ($null -eq $child -or $child.Process.Id -eq $Root.Process.Id -or
                    $child.StartTime -eq $Seen[$child.Process.Id].StartTime) {
                    continue
                }
                $Seen[$child.Process.Id] = $child
                if ($IsWindows -or (Test-LinuxWalkParent -Entry $child -Unidentified $Unidentified)) {
                    $next += $child
                }
            }
        }
        $generation = $next
    }
    if ($generation.Count -gt 0) {
        throw "vcpkg process ancestry exceeded 64 levels"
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
    $record = Read-ProcessRecord -Process $current -Unidentified $Unidentified
    $null -ne $record -and $record.StartTime -eq $Entry.StartTime
}

function Wait-StoppedMembers {
    param([object[]]$Members, [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock,
        [hashtable]$Unidentified, [hashtable]$KillFailures,
        [System.Collections.Generic.List[string]]$Errors)
    $running = @()
    foreach ($entry in $Members) {
        $member = $entry.Process
        $exited = $false
        try {
            $left = [Math]::Max(0, $Seconds * 1000 - $clock.ElapsedMilliseconds)
            $exited = $member.WaitForExit([int]$left)
            if (-not $IsWindows) {
                # The .NET wait tracks a PID. Check the observed identity's exit.
                $record = Read-ProcessRecord -Process $member -Unidentified $Unidentified
                $exited = $null -eq $record -or $record.Exited -or $record.StartTime -ne $entry.StartTime
            }
            if (-not $exited) {
                $running += $member.Id
            }
        }
        catch {
            $Errors.Add("could not wait for vcpkg process $($member.Id): $($_.Exception.Message)")
        }
        if (-not $exited -and $KillFailures.ContainsKey($member)) {
            $Errors.Add($KillFailures[$member])
        }
    }
    if ($running.Count -gt 0) {
        $Errors.Add("process(es) $($running -join ", ") of vcpkg still ran $Seconds s after the stop")
    }
}

function Stop-Members {
    param([object[]]$Members, [hashtable]$Unidentified, [hashtable]$Stop,
        [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock)
    foreach ($entry in $Members) {
        $member = $entry.Process
        $key = [ValueTuple[int, object]]::new($member.Id, $entry.StartTime)
        if (-not $Stop.Checked.Add($key)) {
            continue
        }
        try {
            if ($IsWindows -and $null -ne $entry.StartTime) {
                $Stop.Waiting.Add($entry)
            }
            if (-not (Test-ProcessIdentity -Entry $entry -Unidentified $Unidentified)) {
                continue
            }
            if (-not $IsWindows) {
                $Stop.Waiting.Add($entry)
            }
            if ($null -ne $Clock -and $Clock.ElapsedMilliseconds -ge $Seconds * 1000) {
                continue
            }
            # Windows holds the native handle. Linux still signals by PID, so
            # reuse between the recheck and kill is possible. pidfd_open and
            # pidfd_send_signal would need native interop compiled by Add-Type.
            # Production runs on Windows, where the handle already blocks reuse.
            $member.Kill($true)
        }
        catch [System.ComponentModel.Win32Exception] {
            $Stop.KillFailures[$member] = "could not stop vcpkg process $($member.Id): $($_.Exception.Message)"
        }
        catch {
            # AggregateException can describe an unobserved child. Exit of the
            # process we called Kill on does not verify that child has exited.
            $Stop.Errors.Add("could not stop vcpkg process $($member.Id): $($_.Exception.Message)")
        }
    }
}

function Stop-NewMembers {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified,
        [int]$Seconds, [System.Diagnostics.Stopwatch]$Clock, [hashtable]$Stop)
    # Linux Kill(true) makes a best-effort SIGSTOP, lists children, sends
    # SIGKILL, then recurses through the list. It does not wait for exit.
    # This scan can find late children of still-live held identities. Orphans
    # are reparented on Linux and cannot be recovered through their old PPID.
    for ($pass = 0; $pass -lt 64 -and $Clock.ElapsedMilliseconds -lt $Seconds * 1000; $pass++) {
        $checked = $Stop.Checked.Count
        $scanFailed = $false
        try {
            Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified -IncludeExitedParents:$IsWindows
        }
        catch {
            $Stop.Errors.Add("post-kill process table read failed: $($_.Exception.Message)")
            $scanFailed = $true
        }
        Stop-Members -Members @($Seen.Values) -Unidentified $Unidentified -Stop $Stop -Clock $Clock -Seconds $Seconds
        if ($scanFailed -or $Stop.Checked.Count -eq $checked) {
            return
        }
    }
    $Stop.Errors.Add("vcpkg process tree did not settle within the stop scan limit or $Seconds s")
}

function Stop-ProcessTree {
    param([object]$Root, [hashtable]$Seen, [hashtable]$Unidentified, [int]$Seconds)
    $stop = @{
        Errors = [System.Collections.Generic.List[string]]::new()
        Waiting = [System.Collections.Generic.List[object]]::new()
        Checked = [System.Collections.Generic.HashSet[ValueTuple[int, object]]]::new()
        KillFailures = @{}
    }
    try {
        Add-ProcessTree -Root $Root -Seen $Seen -Unidentified $Unidentified -IncludeExitedParents:$IsWindows
    }
    catch {
        $stop.Errors.Add("final process table read failed: $($_.Exception.Message)")
    }
    Stop-Members -Members (@($Root) + @($Seen.Values)) -Unidentified $Unidentified -Stop $stop
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    Stop-NewMembers -Root $Root -Seen $Seen -Unidentified $Unidentified -Seconds $Seconds -Clock $clock -Stop $stop
    Wait-StoppedMembers -Members $stop.Waiting.ToArray() -Seconds $Seconds -Clock $clock -Unidentified $Unidentified -KillFailures $stop.KillFailures -Errors $stop.Errors
    foreach ($id in $Unidentified.Keys) {
        $stop.Errors.Add("could not verify identity of vcpkg process ${id}: $($Unidentified[$id])")
    }
    if ($stop.Errors.Count -gt 0) {
        throw ($stop.Errors -join " | ")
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
    $rootRecord = Read-ProcessRecord -Process $process -Unidentified $unidentified -HoldHandle
    $root = [pscustomobject]@{ Process = $process; StartTime = $rootRecord.StartTime }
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
$version = & $pkgconf --modversion zimg
if ($LASTEXITCODE -ne 0) {
    throw "$pkgconf could not report the zimg version (exit $LASTEXITCODE)"
}
Write-Host "zimg $version through $pkgconf"

Add-Content -Path $env:GITHUB_ENV -Value "PKG_CONFIG=$pkgconf"
Add-Content -Path $env:GITHUB_ENV -Value "PKG_CONFIG_PATH=$searchPath"
