# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# agent-brief-kg-inject.ps1 -- Windows sibling of agent-brief-kg-inject.sh.
# PreToolUse(Agent|Task) wrapper for the v0.2.101 injection redesign
# (PLAN-V02101 section C4). See the .sh sibling for the full rationale. MUST
# MATCH it.
#
# Output contract -- DIFFERENT from the other injection wrappers: the router
# prints the COMPLETE updatedInput envelope (every original tool_input field
# echoed, only `prompt` modified) and this wrapper passes it through
# VERBATIM -- no Emit-AdditionalContext wrapping, and NEVER a
# permissionDecision "allow" (that would auto-approve the spawn).
#
# v0.2.105 -- PRE-FLIGHT VENDOR-KEY PROBE, run FIRST: `python -m
# vco_lib.gateway_preflight` refuses (permissionDecision "deny") a launch whose
# agent pins a gateway model the running gateway definitely cannot serve; see
# the .sh sibling. MUST MATCH it.

# Scrub sensitive env vars before any subprocess spawning
# (list MUST MATCH _lib/scrub-env.ps1; enforced by the scrub parity gate).
# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.ps1; 10 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates). The
# whole hook runs inside try/finally so every exit path ends the timing.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/hook-timing.ps1")) {
    try { . "$PSScriptRoot/_lib/hook-timing.ps1"; Start-VcoHookTiming -Hook 'agent-brief-kg-inject' -BudgetS 10 } catch { }
}
try {
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)

# v0.2.105: the hook's start, for the router's run deadline AND its hard
# end-to-end deadline (the harness timeout counts from HERE).
# One home: _lib/hook-start.ps1 (MUST MATCH the .sh sibling's call).
$HookStartLib = Join-Path $PSScriptRoot "_lib/hook-start.ps1"
if (Test-Path $HookStartLib) { . $HookStartLib; Set-VcoHookStartedAt }

$ScriptDir = $PSScriptRoot
$ProjectRoot = if ($env:CLAUDE_PROJECT_DIR) { $env:CLAUDE_PROJECT_DIR } else { (Resolve-Path (Join-Path $ScriptDir "..\..")).Path }

# Resolve the VCO venv + the router script (both live ONLY in the
# orchestrator root -- v0.2.100 F3 discipline; the router still runs with
# THIS project's CLAUDE_PROJECT_DIR/env).
$Venv = ""
$Router = ""
$ResolveVenv = Join-Path $ScriptDir "_lib/resolve-vco-venv.ps1"
if (Test-Path $ResolveVenv) {
    . $ResolveVenv
    $resolvedVenv = Resolve-VcoVenvPython -ScriptDir $ScriptDir
    if ($resolvedVenv) { $Venv = $resolvedVenv }
    if (Get-Command Resolve-VcoOrchestratorScript -ErrorAction SilentlyContinue) {
        $Router = Resolve-VcoOrchestratorScript -ScriptDir $ScriptDir -RelPath "claude_mcp_servers/scripts/hook_context_router.py"
    }
}
if (-not $Venv) { exit 0 }
$env:CLAUDE_PROJECT_DIR = $ProjectRoot

# stdin passthrough (see read-context-inject.ps1 for the R31 rationale).
$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }

# v0.2.105 pre-flight (see the header). Its stdout is EITHER nothing OR the
# complete deny envelope (vco_lib.gateway_preflight's contract), so any output
# is passed through verbatim and ends the hook. Its stderr is left alone: a
# broken install is reported there, loudly, and the launch is not refused.
# MUST MATCH the .sh sibling.
if ($HookStdin) {
    $Preflight = ""
    try { $Preflight = ($HookStdin | & $Venv -m vco_lib.gateway_preflight) -join "`n" } catch { }
    if ($Preflight -and ($Preflight -match '\S')) {
        Write-Output $Preflight
        exit 0
    }
}
if (-not $Router) { exit 0 }

# The broken-install notice is keyed per SESSION -- extract the payload's
# session_id the pattern way (no JSON parser needed at this stage). The
# extraction has ONE home: Get-VcoHookFastSessionId in _lib/session-id.ps1
# (wave-2 review nit-7 -- was an inline copy here; it lives in session-id,
# NOT inject-budget, because the notice must work when inject-budget is the
# MISSING lib). A missing session-id.ps1 leaves $VcoSid "" (accepted).
$VcoSid = ""
$FastSidLib = Join-Path $PSScriptRoot "_lib/session-id.ps1"
if (Test-Path $FastSidLib) {
    . $FastSidLib
    # v0.2.102 W6-C2: keyed PER AGENT (<sid>__<agent_id> for a subagent's
    # call) so a subagent's notice cannot consume the parent's sentinel.
    # MUST MATCH the .sh sibling.
    if (Get-Command Get-VcoHookFastAgentKey -ErrorAction SilentlyContinue) {
        $VcoSid = Get-VcoHookFastAgentKey -HookStdin $HookStdin
    } elseif (Get-Command Get-VcoHookFastSessionId -ErrorAction SilentlyContinue) {
        $VcoSid = Get-VcoHookFastSessionId -HookStdin $HookStdin
    }
}

# v0.2.101: kill-switch fast path (VCO_INJECT_PROFILE=off). The lib is on
# Get-VcoRequiredHookLibs' critical set: when it is MISSING that is a broken
# install -- report it on stderr (once per session). This hook's stdout is the
# harness updatedInput envelope, so the notice CANNOT ride an
# additionalContext here; stderr + the SessionStart probe are the channels.
# MUST MATCH the .sh sibling.
$InjectBudgetLib = Join-Path $ScriptDir "_lib/inject-budget.ps1"
if (Test-Path $InjectBudgetLib) {
    . $InjectBudgetLib
    if (Test-VcoInjectProfileOff) { exit 0 }
} else {
    $EmitHelper = Join-Path $ScriptDir "_lib/emit-context.ps1"
    if (Test-Path $EmitHelper) { . $EmitHelper }
    if (Get-Command Emit-VcoMissingHookLibNotice -ErrorAction SilentlyContinue) {
        [void](Emit-VcoMissingHookLibNotice -HooksDir $ScriptDir -ProjectRoot $ProjectRoot -SessionId $VcoSid -Lib "inject-budget")
    }
}

$Envelope = ""
if ($HookStdin) {
    try { $Envelope = ($HookStdin | & $Venv $Router 'agent' 2>$null) -join "`n" } catch { }
}

# The router's stdout IS the harness envelope (hookSpecificOutput.
# updatedInput, or nothing). Pass it through verbatim.
if ($Envelope -and ($Envelope -match '\S')) {
    Write-Output $Envelope
}
exit 0
} finally {
    if (Get-Command Complete-VcoHookTiming -ErrorAction SilentlyContinue) { Complete-VcoHookTiming }
}
