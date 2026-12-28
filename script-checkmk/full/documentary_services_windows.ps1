# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#
# Checkmk agent plugin: documentary system services (Windows).
# Emits a single section <<<documentary_services:sep(124)>>> with one line
# per Windows service. The collection runs at most once per interval
# (default 30 days); in between the cached output is printed.
# Install as C:\ProgramData\checkmk\agent\plugins\documentary_services.ps1

$VERSION = "0.1.0"
$ErrorActionPreference = 'Continue'
$IntervalSeconds = 2592000
if ($env:DOCUMENTARY_SERVICES_INTERVAL) {
    try { $IntervalSeconds = [int]$env:DOCUMENTARY_SERVICES_INTERVAL } catch { }
}
$stateDir = $env:MK_STATEDIR
if (-not $stateDir) {
    if ($env:MK_CONFDIR) { $stateDir = $env:MK_CONFDIR }
    else { $stateDir = Join-Path $env:ProgramData 'checkmk\agent\state' }
}
$cacheFile = Join-Path $stateDir 'documentary_services.txt'
$stampFile = Join-Path $stateDir 'documentary_services.last'

function Sanitize([string]$s) {
    if ($null -eq $s) { return '' }
    return ($s -replace '[|\r\n]', ' ').Trim()
}

$now = [int]([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
$fresh = $false
if ((Test-Path -LiteralPath $cacheFile) -and (Test-Path -LiteralPath $stampFile)) {
    try {
        $last = [int](Get-Content -LiteralPath $stampFile -ErrorAction Stop | Select-Object -First 1)
        if (($now - $last) -lt $IntervalSeconds) { $fresh = $true }
    } catch { $fresh = $false }
}
if ($fresh) {
    Get-Content -LiteralPath $cacheFile -Encoding UTF8
    exit 0
}

$lines = New-Object System.Collections.Generic.List[string]
$status = 'ok'
try {
    $svcs = Get-CimInstance -ClassName Win32_Service -ErrorAction Stop | Sort-Object Name
    foreach ($s in $svcs) {
        $name = Sanitize $s.Name
        $disp = Sanitize $s.DisplayName
        $state = Sanitize $s.State
        $start = Sanitize $s.StartMode
        $lines.Add(("windows|{0}|{1}|{2}||{3}||{4}|ok" -f $name, $disp, $state, $start, $now))
    }
} catch {
    $lines.Add(("windows|__collection__||||||{0}|failed" -f $now))
    $status = 'failed'
}

$out = @('<<<documentary_services:sep(124)>>>') + $lines.ToArray()
if ($status -eq 'ok') {
    try {
        New-Item -ItemType Directory -Force -Path $stateDir -ErrorAction Stop | Out-Null
        [IO.File]::WriteAllText($cacheFile, (($out -join "`n") + "`n"), (New-Object System.Text.UTF8Encoding($false)))
        [IO.File]::WriteAllText($stampFile, [string]$now, (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}
$out | ForEach-Object { Write-Output $_ }
exit 0
