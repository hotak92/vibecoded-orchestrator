# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# _lib/hook-timing.ps1 -- a log line that NAMES a slow or killed hook.
# OS-PARITY: ports _lib/hook-timing.sh (read it for the full rationale).
#
# v0.2.110 (lane HOOKS). Writes <metrics dir>/hook_timing.jsonl:
#   * "hook_slow"   -- this run ENDED after half its budget (or after
#     VCO_HOOK_TIMING_LOG_MS when set; 0 = log every run);
#   * "hook_no_end" -- a start marker <metrics dir>/hook_runs/
#     <hook>.<budget-s>.<pid>.<start-ms>.run older than its budget plus 2 s:
#     the harness killed that run (or it crashed). Logged by the NEXT
#     instrumented run, which claims the marker for itself first.
# Fields: hook, os, elapsed/age ms, budget, pid, free RAM in MiB (from .NET's
# GC memory info where the runtime has it -- PowerShell 7; null on Windows
# PowerShell 5.1, where every other source costs a WMI query) and the count
# of instrumented hook runs alive at that moment.
#
# Usage (first thing after the kill switches):
#   . "$PSScriptRoot/_lib/hook-timing.ps1"
#   Start-VcoHookTiming -Hook <stem> -BudgetS <timeout-s>
#   try {
#       ...the hook...
#   } finally { Complete-VcoHookTiming }
# A killed process never reaches the finally block -- its marker stays, and
# that is the record. <timeout-s> MUST MATCH the registered timeout
# (tests/test_v02110_hook_timing.py). Never throws into the caller.
# MUST MATCH _lib/hook-timing.sh.
#
# Plain ASCII only. Dot-sourced, never executed.

$script:VhtMarker = ''
$script:VhtLibDir = $PSScriptRoot
# Bound hook_timing.jsonl with one backup (.1); total disk <= ~2x cap.
# MUST MATCH $_VHT_LOG_MAX_BYTES in _lib/hook-timing.sh.
$script:VhtLogMaxBytes = 5242880
try {
    if (-not (Get-Command Resolve-VcoMetricsDirs -ErrorAction SilentlyContinue)) {
        $vhtMetricsLib = Join-Path $PSScriptRoot 'metrics-dir.ps1'
        if ([System.IO.File]::Exists($vhtMetricsLib)) { . $vhtMetricsLib }
    }
} catch { }

function Get-VhtNowMs {
    return [long]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())
}

function Get-VhtOs {
    if ($PSVersionTable.PSVersion.Major -lt 6) { return 'windows' }
    if ($IsWindows) { return 'windows' }
    if ($IsMacOS) { return 'macos' }
    if ($IsLinux) { return 'linux' }
    return 'other'
}

function Get-VhtFreeMb {
    try {
        if ([System.IO.File]::Exists('/proc/meminfo')) {
            foreach ($l in [System.IO.File]::ReadAllLines('/proc/meminfo')) {
                if ($l -match '^MemAvailable:\s+(\d+)') { return [string][math]::Floor([long]$Matches[1] / 1024) }
            }
        }
        $gcInfo = [System.GC].GetMethod('GetGCMemoryInfo', [Type[]]@())
        if ($null -ne $gcInfo) {
            $i = [System.GC]::GetGCMemoryInfo()
            if ($i.TotalAvailableMemoryBytes -gt 0) {
                return [string]([math]::Floor(($i.TotalAvailableMemoryBytes - $i.MemoryLoadBytes) / 1MB))
            }
        }
    } catch { }
    return 'null'
}

function Write-VhtLog {
    param([string]$Line)
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($Line + "`n")
        # FileShare.None serializes concurrent hook writes (and rotation) on
        # both Windows (share-mode lock) and Unix (.NET FileMode.Append uses
        # lseek rather than O_APPEND, so unlocked concurrent appends overwrite).
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            try {
                if ([System.IO.File]::Exists($script:VhtLog)) {
                    $len = (New-Object System.IO.FileInfo($script:VhtLog)).Length
                    if ($len -ge $script:VhtLogMaxBytes) {
                        $bak = $script:VhtLog + '.1'
                        try {
                            if ([System.IO.File]::Exists($bak)) {
                                [System.IO.File]::Replace($script:VhtLog, $bak, [NullString]::Value)
                            } else {
                                [System.IO.File]::Move($script:VhtLog, $bak)
                            }
                        } catch { }
                    }
                }
                $fs = New-Object System.IO.FileStream(
                    $script:VhtLog,
                    [System.IO.FileMode]::Append,
                    [System.IO.FileAccess]::Write,
                    [System.IO.FileShare]::None)
                try {
                    $fs.Write($bytes, 0, $bytes.Length)
                } finally {
                    $fs.Dispose()
                }
                return
            } catch [System.IO.IOException] {
                [System.Threading.Thread]::Sleep(5)
            }
        }
    } catch { }
}

function Start-VcoHookTiming {
    param([string]$Hook, [int]$BudgetS)
    try {
        $script:VhtMarker = ''
        $script:VhtHook = ($Hook -replace '[^A-Za-z0-9_-]', '')
        if (-not $script:VhtHook -or $BudgetS -le 0) { return }
        $script:VhtBudget = $BudgetS
        $script:VhtT0 = Get-VhtNowMs
        if (-not (Get-Command Resolve-VcoMetricsDirs -ErrorAction SilentlyContinue)) { return }
        if (-not $script:VcoMetricsDir) { Resolve-VcoMetricsDirs }
        if (-not $script:VcoMetricsDir) { return }
        $script:VhtDir = Join-Path $script:VcoMetricsDir 'hook_runs'
        $script:VhtLog = Join-Path $script:VcoMetricsDir 'hook_timing.jsonl'
        if (-not [System.IO.Directory]::Exists($script:VhtDir)) {
            [void][System.IO.Directory]::CreateDirectory($script:VhtDir)
        }
        $running = 1
        foreach ($m in [System.IO.Directory]::GetFiles($script:VhtDir, '*.run')) {
            $n = [System.IO.Path]::GetFileName($m)
            if ($n -notmatch '^([A-Za-z0-9_-]+)\.([0-9]+)\.([0-9]+)\.([0-9]+)\.run$') { continue }
            $h = $Matches[1]; $b = [long]$Matches[2]; $p = [long]$Matches[3]; $ms = [long]$Matches[4]
            $age = $script:VhtT0 - $ms
            if ($age -gt ($b * 1000 + 2000)) {
                # Opening the marker for this process alone is the claim, then
                # the rename. A rename alone let two sweepers win on Windows:
                # both had the file open before either one renamed it.
                $claim = '{0}.{1}.{2}.claim' -f $m, $PID, ([Guid]::NewGuid().ToString('N').Substring(0, 8))
                $own = $null
                try {
                    $own = [System.IO.File]::Open($m, 'Open', 'Read', 'Delete')
                    [System.IO.File]::Move($m, $claim)
                } catch { continue } finally { if ($own) { $own.Dispose() } }
                try { [System.IO.File]::Delete($claim) } catch { }
                Write-VhtLog ('{{"ts":"{0}","event":"hook_no_end","hook":"{1}","os":"{2}","age_ms":{3},"budget_s":{4},"pid":{5},"free_mb":{6},"running":{7}}}' -f `
                    [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ', [Globalization.CultureInfo]::InvariantCulture), $h, (Get-VhtOs), $age, $b, $p, (Get-VhtFreeMb), $running)
            } else {
                $running++
            }
        }
        $script:VhtRunning = $running
        $marker = Join-Path $script:VhtDir ('{0}.{1}.{2}.{3}.run' -f $script:VhtHook, $BudgetS, $PID, $script:VhtT0)
        [System.IO.File]::WriteAllText($marker, '')
        $script:VhtMarker = $marker
    } catch {
        $script:VhtMarker = ''
    }
}

function Complete-VcoHookTiming {
    try {
        if (-not $script:VhtMarker) { return }
        $marker = $script:VhtMarker
        $script:VhtMarker = ''
        try { [System.IO.File]::Delete($marker) } catch { }
        $elapsed = (Get-VhtNowMs) - $script:VhtT0
        $threshold = [long]$script:VhtBudget * 500
        $raw = [string]$env:VCO_HOOK_TIMING_LOG_MS
        if ($raw -match '^[0-9]+$') { $threshold = [long]$raw }
        if ($elapsed -lt $threshold) { return }
        Write-VhtLog ('{{"ts":"{0}","event":"hook_slow","hook":"{1}","os":"{2}","elapsed_ms":{3},"budget_s":{4},"pid":{5},"free_mb":{6},"running":{7}}}' -f `
            [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ', [Globalization.CultureInfo]::InvariantCulture), $script:VhtHook, (Get-VhtOs), $elapsed, $script:VhtBudget, $PID, (Get-VhtFreeMb), $script:VhtRunning)
    } catch { }
}
