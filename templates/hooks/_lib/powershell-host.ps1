# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# _lib/powershell-host.ps1 - v0.2.113: the PowerShell running this script, as
# a path another process can start.
#
# PowerShell 7 from the Microsoft Store runs from its package folder
# (C:\Program Files\WindowsApps\Microsoft.PowerShell_...\pwsh.exe), a
# protected folder whose name changes with every update (starting it from there
# worked with 7.7.1 on Windows 11, 2026-12-23). The Store's own way in is the alias
# %LOCALAPPDATA%\Microsoft\WindowsApps\pwsh.exe; without it (the user can turn
# aliases off) Windows PowerShell 5.1, which every hook supports, runs instead.
#
# Dotted by session-lock.ps1, ensure-containers.ps1, context-size-check.ps1 and
# scripts/rc-native.ps1. A script that restarts itself asks here and never reads
# its own process path (tests/test_v02113_powershell_host.py).
#
# ps1-only by design (PS1_ONLY_LIB in .github/scripts/check_hook_parity.py and
# tests/test_v0292_sibling_parity_blind_spots.py): bash has no Store package.

function Get-VcoPowerShellHost {
    param([string]$RunningPath = [System.Diagnostics.Process]::GetCurrentProcess().MainModule.FileName)
    if ($RunningPath.Replace('/', '\') -notmatch '(?i)\\windowsapps\\') { return $RunningPath }
    if ($env:LOCALAPPDATA) {
        $alias = [System.IO.Path]::Combine($env:LOCALAPPDATA, 'Microsoft', 'WindowsApps', 'pwsh.exe')
        # Get-Item, not [IO.File]::Exists: the alias is a link only the shell follows.
        if (Get-Item -LiteralPath $alias -Force -ErrorAction SilentlyContinue) { return $alias }
    }
    return [System.IO.Path]::Combine([string]$env:SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
}
