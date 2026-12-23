# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# _lib/container-pid.ps1 - may this host call a "running" container dead?
# The ONE rule for ensure-containers and verify-container-ports. MUST MATCH
# _lib/container-pid.sh (which explains it) and `container_is_zombie` in
# launcher/src-tauri/src/commands/lifecycle.rs.
#
# A container is dead only on positive proof: podman, on Linux, the engine
# named a PID, that PID is not in /proc, and podman says it is not driving a
# remote engine. On Windows and macOS the PID belongs to the podman machine's
# own kernel: Get-Process there answers for an unrelated process, or finds
# none and used to call every healthy container dead.

function Test-VcoLinuxHost {
    # Windows PowerShell 5.1 has no $IsLinux and runs on Windows only.
    $v = Get-Variable -Name IsLinux -ErrorAction SilentlyContinue
    return [bool]($v -and $v.Value)
}

# $false = proven dead; $true = alive or not judgeable from here.
function Test-VcoContainerPidAlive {
    param([string]$Runtime, [string]$ContainerPid)
    if ($Runtime -ne "podman") { return $true }
    if (-not (Test-VcoLinuxHost)) { return $true }
    if ($ContainerPid -notmatch '^[0-9]+$') { return $true }
    if ($ContainerPid -ne "0" -and (Test-Path -LiteralPath "/proc/$ContainerPid")) { return $true }
    $remote = ""
    try {
        $remote = (& $Runtime info --format '{{.Host.ServiceIsRemote}}' 2>$null | Out-String).Trim()
    } catch { $remote = "" }
    return $remote -ne "false"
}
