# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# agent-alerts-deliver.ps1 - v0.2.102 W6-C2 (census F8).
# OS-PARITY: ports the .sh sibling. Surfaces the alerts a SUBAGENT hit to its
# PARENT as additionalContext: PostToolUse (matcher *) for Agent|Task naming
# the agent delivers that finished agent's rows; any other MAIN-CHAT
# PostToolUse (W6-C2 fix round, review R4c-10) and UserPromptSubmit deliver
# every pending row of the session (background completions, late
# SubagentStop jobs). A subagent's own events deliver nothing (vco_lib
# decides). SessionStart (startup, clear, compact; registered with the argument
# session-start, v0.2.113) delivers the subagents that died on a provider error
# and are still unfinished (.claude/state/agent_stopped.jsonl), which must
# outlive a compaction. The reader, the row format and the locking live in ONE place:
# vco_lib/agent_alerts.py. Cost when nothing is pending: one .NET directory
# listing and no cmdlet, so close to the bare PowerShell start; no Python.
# Always exits 0. Alerts pending with no resolvable
# VCO venv (a broken install) are said out loud, never skipped in silence.
#
# MUST MATCH agent-alerts-deliver.sh.

# Env scrub FIRST (canonical list: _lib/scrub-env.ps1; parity gate
# tests/test_scrub_env_parity_v0273.py; order gate tests/test_hooks_disable_guard.py:
# the scrub precedes the VCT_DISABLE_HOOKS guard in every hook). Plain .NET calls,
# no Test-Path/Remove-Item, so the no-pending fast path below pays no cmdlet
# module autoload for it. [NullString]::Value (a real null; a bare $null becomes ""
# and, on .NET 9, sets an empty variable) removes it for this process and every
# child it starts.
# Canonical list: _lib/scrub-env.ps1 (parity test pins the inline copy to it).
# Hot path (fires on every prompt / tool result): the inline list first, plain
# .NET, no second file to parse; the canonical lib (which may carry extra names)
# is loaded below, only on the path that goes on to start anything.
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    [System.Environment]::SetEnvironmentVariable($v, [NullString]::Value)
}

if ($env:VCT_DISABLE_HOOKS) { exit 0 }

# Fast path FIRST: nothing pending -> exit before any cmdlet runs (owner
# ruling on the v0.2.102 Fable re-check, W6-ALERTS2). This hook runs on EVERY
# main-chat tool call (matcher *), and the first use of a cmdlet such as
# Get-ChildItem / Test-Path / Join-Path autoloads its module: measured on
# pwsh 7.4 (Linux), the old fast path (env scrub via Test-Path Env:, stdin
# read, Join-Path, two Get-ChildItem) cost ~87 ms on top of the bare ~175 ms
# interpreter start; this one (plain .NET calls, string paths, the pending
# path moved to _lib/) costs ~29 ms (medians: 262 -> 204 ms). The env
# scrub (above, .NET only) costs no autoload; the stdin read moves below the
# check. "Pending" includes an
# orphaned delivery claim (<file>.jsonl.delivering.<pid>, left by a delivery
# killed mid-way): only Python re-adopts it, so it must not be hidden behind
# this exit (review R5-1); the one pattern agent_alerts_*.jsonl* covers both.
# An unlistable state dir counts as nothing pending, as the .sh glob does.
# MUST MATCH the .sh.
$ScriptDir = $PSScriptRoot
$ProjectRoot = $env:CLAUDE_PROJECT_DIR
if (-not $ProjectRoot) { $ProjectRoot = $ScriptDir + '/../..' }
$StateDir = $ProjectRoot + '/.claude/state'
$hasPending = $false
$SessionStart = $args.Count -gt 0 -and [string]$args[0] -eq 'session-start'
try {
    if ($SessionStart) {
        $hasPending = [System.IO.File]::Exists($StateDir + '/agent_stopped.jsonl')
    } elseif ([System.IO.Directory]::Exists($StateDir)) {
        $hasPending = [System.IO.Directory]::GetFiles($StateDir, 'agent_alerts_*.jsonl*').Length -gt 0
    }
} catch { $hasPending = $false }
if (-not $hasPending) { exit 0 }
# Something is pending and children may start: the canonical scrub (its list can
# carry names the inline one lacks) before anything else.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    [System.Environment]::SetEnvironmentVariable($v, [NullString]::Value)
}
}
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)

# Something is pending: the rest lives in _lib/ so PowerShell does not parse
# it on every no-pending call (see that file). A missing lib is a broken
# install: said on stderr AND to the model (plain PostToolUse stderr never
# reaches it), never skipped in silence.
$PendingLib = $ScriptDir + '/_lib/agent-alerts-deliver-pending.ps1'
if (-not [System.IO.File]::Exists($PendingLib)) {
    $plMsg = "[Subagent alerts] Alerts your subagents hit are pending in $StateDir (agent_alerts_*.jsonl*, agent_stopped.jsonl) but cannot be read: .claude/hooks/_lib/agent-alerts-deliver-pending.ps1 is missing (a broken VCO install - repair it with the orchestrator update). Read those files directly."
    [Console]::Error.WriteLine("agent-alerts-deliver: $plMsg")
    $plStdin = ""
    try { $plStdin = Read-VcoHookStdin } catch { }
    $plEvent = if ($plStdin -match '"UserPromptSubmit"') { "UserPromptSubmit" } else { "PostToolUse" }
    if ($SessionStart) { $plEvent = "SessionStart" }
    Write-Output (@{ hookSpecificOutput = @{ hookEventName = $plEvent; additionalContext = $plMsg } } | ConvertTo-Json -Compress -Depth 4)
    exit 0
}
. $PendingLib
Invoke-AgentAlertsPendingDelivery -ScriptDir $ScriptDir -ProjectRoot $ProjectRoot -StateDir $StateDir -SessionStart $SessionStart
exit 0
