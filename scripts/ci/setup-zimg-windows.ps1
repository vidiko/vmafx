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
    [int]$Attempts = 2
)

$ErrorActionPreference = 'Stop'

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
    if ($process.WaitForExit($AttemptSeconds * 1000)) {
        if ($process.ExitCode -eq 0) {
            break
        }
        Write-Warning "vcpkg install attempt $attempt of $Attempts for $Triplet exited $($process.ExitCode)"
    }
    else {
        # Kill($true) also stops the processes vcpkg started, its downloads included.
        $process.Kill($true)
        $process.WaitForExit()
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
