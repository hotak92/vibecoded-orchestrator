# Parity: kept in step with pre-vercel-token-guard.sh (this side parses JSON natively
# via ConvertFrom-Json and never invokes Python; every behaviour must
# match the .sh sibling).
# parity-confirmation 2026-05-16 (PR-32, Group K Phase B): full body parity
# audit confirmed — every .sh-side guard check is present in this .ps1 sibling:
#   - Sensitive env-var scrub (foreach loop below, lines 3-5) mirrors .sh
# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
#     `unset SUPABASE_KEY ...` (line 4 of sibling).
#   - VCT_DISABLE_HOOKS short-circuit (line 6) mirrors `.sh` line 5.
#   - Tool-name == "Bash" early-out (line 33) mirrors `.sh` line 55.
#   - Vercel + --token regex match (lines 36-37) mirrors `.sh` lines 69-70.
#     .sh uses `LEAN_CTX_OFF=1 command grep -qE` to bypass any lean-ctx
#     wrapping of the grep binary; PowerShell uses the -match operator
#     (native regex engine, no external binary, no lean-ctx interposition
#     possible) — same matching semantics, no equivalent guard needed.
#   - Block + exit 2 with multi-line stderr (lines 39-55) mirrors `.sh`
#     lines 71-85 (cat heredoc + exit 2).
# Parity-touch 2026-05-08: bash shebang of sibling .sh switched from #!/bin/bash to #!/usr/bin/env bash for macOS portability. PS1 has no shebang to change; this comment is the parity-required modification.
# Scrub sensitive env vars before any subprocess spawning
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.ps1; 15 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates). The
# whole hook runs inside try/finally so every exit path ends the timing.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/hook-timing.ps1")) {
    try { . "$PSScriptRoot/_lib/hook-timing.ps1"; Start-VcoHookTiming -Hook 'pre-vercel-token-guard' -BudgetS 15 } catch { }
}
try {
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)
# pre-vercel-token-guard.ps1
# PreToolUse hook: Block `vercel --token=...` invocations that would leak the
# token back into stdout (Claude Code shows tool output to the user/agent).
# Mirror of pre-vercel-token-guard.sh.

. "$PSScriptRoot/_lib/stderr-cap.ps1"

# Hook input arrives as JSON on stdin per Claude Code v2.1.x spec.
# Positional args ($args) and $env:CLAUDE_TOOL_NAME etc. are EMPTY —
# verified empirically 2026-05-08 via stdin-capture diagnostic.
$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }
$ToolName = ""
$cmd = ""
try {
    $payload = $HookStdin | ConvertFrom-Json -ErrorAction Stop
    if ($payload) {
        if ($payload.tool_name) { $ToolName = [string]$payload.tool_name }
        if ($payload.tool_input -and $payload.tool_input.command) {
            $cmd = [string]$payload.tool_input.command
        }
    }
} catch {
    # Empty/malformed stdin — keep variables at defaults
}

# Bash, or the PowerShell tool (v0.2.102 W5-D -- the only shell tool on
# Windows without Git Bash).
if ($ToolName -ne "Bash" -and $ToolName -ne "PowerShell") { exit 0 }

# Match `vercel` (or path/local-bin variants, incl. a PowerShell `\` path and
# the vercel.cmd / vercel.exe shims) followed somewhere by --token=... or
# --token <value>.
$hasVercel = $cmd -match '(^|[\s/\\])vercel(\.cmd|\.exe)?(\s|$)'
$hasToken  = $cmd -match '--token[= ]'

if ($hasVercel -and $hasToken -and $ToolName -eq "Bash") {
    # The Bash tool on Windows (Git Bash): name the Bash form.
    $stderrText = @"
BLOCKED: ``vercel --token=...`` echoes the token back in stdout (in the
``next:`` block on success), which leaks ``vcp_*`` strings into the tool-result
view. Use the env var instead, which the CLI reads transparently and never
prints:

    export VERCEL_TOKEN=`$(.claude/scripts/vct_secrets_resolve.sh "`$PWD" vercel_token) && \
      ./node_modules/.bin/vercel deploy --prod --yes

If you really need --token (e.g. machine that has no env access), pipe the
output through ``2>&1 | tail -3`` or redirect stderr to /dev/null and only
keep stdout (vercel writes the deployment URL on stdout, errors on stderr).
"@
    [Console]::Error.WriteLine($stderrText)
    exit 2
}

if ($hasVercel -and $hasToken) {
    $stderrText = @"
BLOCKED: ``vercel --token=...`` echoes the token back in stdout (in the
``next:`` block on success), which leaks ``vcp_*`` strings into the tool-result
view. Use the env var instead, which the CLI reads transparently and never
prints:

    `$env:VERCEL_TOKEN = (.claude/scripts/vct_secrets_resolve.ps1 `$PWD vercel_token); ``
      .\node_modules\.bin\vercel deploy --prod --yes

If you really need --token (e.g. machine that has no env access), pipe the
output through ``2>&1 | Select-Object -Last 3`` or redirect stderr and only
keep stdout (vercel writes the deployment URL on stdout, errors on stderr).
"@
    [Console]::Error.WriteLine($stderrText)
    exit 2
}
exit 0
} finally {
    if (Get-Command Complete-VcoHookTiming -ErrorAction SilentlyContinue) { Complete-VcoHookTiming }
}
