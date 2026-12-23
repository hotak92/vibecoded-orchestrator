# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# _lib/container-pid.ps1 - may this host call a "running" container dead?
# The ONE rule for ensure-containers and verify-container-ports. MUST MATCH
# _lib/container-pid.sh (which explains it) and `container_is_zombie` in
# launcher/src-tauri/src/commands/lifecycle.rs.
#
# A container is dead only on positive proof: podman, on Linux, the engine
# named a PID, that PID is not in /proc, and the engine is on this very host
# (Test-VcoEngineIsThisHost). On Windows and macOS the PID belongs to the podman machine's
# own kernel: Get-Process there answers for an unrelated process, or finds
# none and used to call every healthy container dead.

function Test-VcoLinuxHost {
    # Windows PowerShell 5.1 has no $IsLinux and runs on Windows only.
    $v = Get-Variable -Name IsLinux -ErrorAction SilentlyContinue
    return [bool]($v -and $v.Value)
}

# podman's own "false" settles it; an old podman, or a client that goes
# through the engine's socket, must name this host's hostname and kernel
# (never under WSL), and its record of the container's PID must be on this
# host. The .sh sibling says why.
function Test-VcoEngineIsThisHost {
    param([string]$Runtime, [string]$ContainerPid, [string]$Container)
    $ask = {
        param([string]$Format)
        try { (& $Runtime info --format $Format 2>$null | Out-String).Trim() } catch { "" }
    }
    if ((& $ask '{{.Host.ServiceIsRemote}}') -eq "false") { return $true }
    $kernel = "$(uname -r 2>$null)".Trim()
    if (-not $kernel -or $kernel -match 'microsoft') { return $false }
    if ((& $ask '{{.Host.Hostname}} {{.Host.Kernel}}') -cne "$("$(uname -n 2>$null)".Trim()) $kernel") { return $false }
    try {
        $record = (& $Runtime inspect $Container --format '{{.ConmonPidFile}}' 2>$null | Out-String).Trim()
        if (-not $record.StartsWith("/")) { return $false }
        $pidFile = $record.Substring(0, $record.LastIndexOf("/")) + "/pidfile"
        return ([IO.File]::ReadAllText($pidFile)).Trim() -ceq $ContainerPid
    } catch { return $false }
}

# $false = proven dead; $true = alive or not judgeable from here.
function Test-VcoContainerPidAlive {
    param([string]$Runtime, [string]$ContainerPid, [string]$Container)
    if ($Runtime -ne "podman") { return $true }
    if (-not (Test-VcoLinuxHost)) { return $true }
    if ($ContainerPid -notmatch '^[0-9]+$') { return $true }
    if ($ContainerPid -ne "0" -and (Test-Path -LiteralPath "/proc/$ContainerPid")) { return $true }
    return -not (Test-VcoEngineIsThisHost -Runtime $Runtime -ContainerPid $ContainerPid -Container $Container)
}
