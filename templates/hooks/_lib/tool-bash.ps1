# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# _lib/tool-bash.ps1 - v0.2.113: the bash that runs Claude Code's Bash tool.
#
# Dotted by lean-ctx-rewrite.ps1 (no bash -> the command stays raw), by
# _lib/lean-ctx-tee.ps1 (which runs the original command with it), by
# _lib/route-touched-path.ps1 and by scripts/migrate-shared-kg-schema.ps1 (a
# project that has only the .sh wrappers). On Windows
# it is looked up the way Claude Code does: CLAUDE_CODE_GIT_BASH_PATH, else
# Git for Windows' bin\bash.exe found from git.exe, else a bash on PATH that is
# not the WSL launcher (System32 / WindowsApps - another machine's filesystem).
# MUST MATCH vco_lib/windows_bash.py (tests/test_v02113_windows_bash.py runs
# both on one table).
#
# ps1-only by design (PS1_ONLY_LIB in .github/scripts/check_hook_parity.py and
# tests/test_v0292_sibling_parity_blind_spots.py): a .sh hook already runs in
# the bash in question.

# The pure Windows rule: paths in, path or "" out.
function Select-VcoWindowsBash {
    param([string]$Pinned, [string]$GitExe, [string[]]$BashOnPath)
    if ($Pinned -and (Test-Path -LiteralPath $Pinned -PathType Leaf)) { return $Pinned }
    if ($GitExe) {
        # <git>\cmd\git.exe, <git>\bin\git.exe or <git>\mingw64\bin\git.exe
        $dir = Split-Path -Parent $GitExe
        foreach ($level in 1, 2) {
            if ($dir) { $dir = Split-Path -Parent $dir }
            if (-not $dir) { break }
            $bash = Join-Path (Join-Path $dir "bin") "bash.exe"
            if (Test-Path -LiteralPath $bash -PathType Leaf) { return $bash }
        }
    }
    foreach ($bash in $BashOnPath) {
        if ($bash -and $bash.Replace("/", "\") -notmatch '(?i)\\windows\\system32\\|\\windowsapps\\') {
            return $bash
        }
    }
    return ""
}

function Get-VcoToolBash {
    $onPath = @(Get-Command bash -CommandType Application -All -ErrorAction SilentlyContinue |
        ForEach-Object { $_.Source })
    if ([System.Environment]::OSVersion.Platform -ne [System.PlatformID]::Win32NT) {
        if ($onPath.Count) { return $onPath[0] }
        return ""
    }
    $git = @(Get-Command git -CommandType Application -ErrorAction SilentlyContinue |
        ForEach-Object { $_.Source })
    $gitExe = if ($git.Count) { $git[0] } else { "" }
    return (Select-VcoWindowsBash -Pinned "$env:CLAUDE_CODE_GIT_BASH_PATH".Trim() `
        -GitExe $gitExe -BashOnPath $onPath)
}
