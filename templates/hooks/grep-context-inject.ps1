# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# grep-context-inject.ps1 -- Windows sibling of grep-context-inject.sh.
# PreToolUse(Grep) wrapper for the v0.2.101 injection redesign
# (PLAN-V02101 section C6): stdin -> the ONE router (surface `grep`) ->
# Emit-AdditionalContext envelope. Exact-symbol lookup only, no KG leg,
# identifier gating in vco_lib/inject_intent. See the .sh sibling for the
# full rationale. MUST MATCH it.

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
    try { . "$PSScriptRoot/_lib/hook-timing.ps1"; Start-VcoHookTiming -Hook 'grep-context-inject' -BudgetS 10 } catch { }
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

$EmitHelper = Join-Path $ScriptDir "_lib/emit-context.ps1"
if (Test-Path $EmitHelper) { . $EmitHelper }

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
if (-not $Venv -or -not $Router) { exit 0 }
$env:CLAUDE_PROJECT_DIR = $ProjectRoot

# stdin passthrough (see read-context-inject.ps1 for the R31 rationale).
$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }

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

# v0.2.101: kill-switch fast path (VCO_INJECT_PROFILE=off) -- the router
# re-checks it. The lib is on Get-VcoRequiredHookLibs' critical set: when it
# is MISSING that is a broken install -- report it loudly (once per session,
# both channels) and keep running (the router owns the real enforcement).
# MUST MATCH the .sh sibling.
$InjectBudgetLib = Join-Path $ScriptDir "_lib/inject-budget.ps1"
if (Test-Path $InjectBudgetLib) {
    . $InjectBudgetLib
    if (Test-VcoInjectProfileOff) { exit 0 }
} elseif (Get-Command Emit-VcoMissingHookLibNotice -ErrorAction SilentlyContinue) {
    $script:InjectLibNotice = Emit-VcoMissingHookLibNotice -HooksDir $ScriptDir -ProjectRoot $ProjectRoot -SessionId $VcoSid -Lib "inject-budget"
}

$InjectText = ""
if ($HookStdin) {
    try { $InjectText = ($HookStdin | & $Venv $Router 'grep' 2>$null) -join "`n" } catch { }
}

# ONE envelope per invocation: the (optional) broken-install notice and the
# (optional) injection text share it -- plain PreToolUse stdout is discarded,
# so the notice must ride the same additionalContext envelope.
$Out = ""
if ($InjectText -and ($InjectText -match '\S')) { $Out = "[Grep context]:`n`n$InjectText" }
if ($script:InjectLibNotice) {
    if ($Out) { $Out = "$($script:InjectLibNotice)`n`n$Out" } else { $Out = "$($script:InjectLibNotice)" }
}
if ($Out -and ($Out -match '\S')) {
    if (Get-Command Emit-AdditionalContext -ErrorAction SilentlyContinue) {
        Emit-AdditionalContext $Out 'PreToolUse'
    }
}
exit 0
} finally {
    if (Get-Command Complete-VcoHookTiming -ErrorAction SilentlyContinue) { Complete-VcoHookTiming }
}
