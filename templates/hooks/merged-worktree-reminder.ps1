# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# merged-worktree-reminder.ps1 -- SessionStart (startup) hook: remind the
# assistant about git worktrees whose work is already merged but that still
# sit on disk (v0.2.114). MUST MATCH merged-worktree-reminder.sh.
#
# The decision lives in ONE place, vco_lib/merged_worktrees.py; this wrapper
# only scrubs the environment, finds the project root and the interpreter and
# hands the module's text to the model as additionalContext. It NEVER deletes
# anything, never uses the network, prints nothing when there is nothing to
# say, and always exits 0.

# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)
. "$PSScriptRoot/_lib/stderr-cap.ps1"

# Project root: the ONE rule (_lib/project-root.ps1).
. (Join-Path $PSScriptRoot "_lib/project-root.ps1")
$ProjectRoot = Get-VcoProjectRoot
if (-not $ProjectRoot) { exit 0 }

$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }
$EventName = ""; $Source = ""; $SessionCwd = ""
if ($HookStdin) {
    try {
        $payload = $HookStdin | ConvertFrom-Json -ErrorAction Stop
        if ($payload -is [System.Management.Automation.PSCustomObject]) {
            if ($payload.hook_event_name -is [string]) { $EventName = $payload.hook_event_name }
            if ($payload.source -is [string]) { $Source = $payload.source }
            if ($payload.cwd -is [string]) { $SessionCwd = $payload.cwd }
        }
    } catch { }
}
if ($EventName -and $EventName -ne "SessionStart") { exit 0 }
if ($Source -and $Source -ne "startup") { exit 0 }

$FindPy = Join-Path $PSScriptRoot "_lib/find-python.ps1"
if (Test-Path -LiteralPath $FindPy) { . $FindPy }
if (-not $PY) { exit 0 }
$RunPy = $PY
$VenvLib = Join-Path $PSScriptRoot "_lib/resolve-vco-venv.ps1"
if (Test-Path -LiteralPath $VenvLib) {
    . $VenvLib
    try {
        $VcoVenvPython = Resolve-VcoVenvPython -ScriptDir $PSScriptRoot
        if ($VcoVenvPython -and (Test-Path -LiteralPath $VcoVenvPython)) { $RunPy = $VcoVenvPython }
    } catch { }
}

$ArgList = @("-m", "vco_lib.merged_worktrees", "report", "--project", $ProjectRoot)
if ($SessionCwd) { $ArgList += @("--cwd", $SessionCwd) }
$Reminder = ""
try {
    $Reminder = (& $RunPy @ArgList 2>$null | Out-String)
    if ($LASTEXITCODE -ne 0) { $Reminder = "" }
} catch { $Reminder = "" }
if (-not $Reminder -or -not $Reminder.Trim()) { exit 0 }
$Msg = $Reminder.Trim()
Write-Output (@{ hookSpecificOutput = @{ hookEventName = "SessionStart"; additionalContext = $Msg } } | ConvertTo-Json -Compress -Depth 4)
exit 0
