# Parity: kept in step with context-size-check.sh (the v0.2.92 PowerShell
# parsing fixes were Windows-specific; every behaviour must match the .sh
# sibling).
# Parity-touch 2026-05-08: bash shebang of sibling .sh switched from #!/bin/bash to #!/usr/bin/env bash for macOS portability. PS1 has no shebang to change; this comment is the parity-required modification.
# Scrub sensitive env vars (this hook doesn't need credentials)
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
    try { . "$PSScriptRoot/_lib/hook-timing.ps1"; Start-VcoHookTiming -Hook 'context-size-check' -BudgetS 10 } catch { }
}
try {
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)
# Context Size Check Hook (PowerShell port)
# Monitor CONTEXT_STATE.md size and surface a warning when threshold exceeded.

. "$PSScriptRoot/_lib/stderr-cap.ps1"
# Shared session_id parse + path-safety sanitise (Get-VcoHookSessionId). One
# implementation for all four context hooks; see _lib/session-id.ps1.
. "$PSScriptRoot/_lib/session-id.ps1"

$ContextFile = ".claude/CONTEXT_STATE.md"

# Project root: the ONE rule (_lib/project-root.ps1, must match
# vco_lib/project_root.py): CLAUDE_PROJECT_DIR, else the nearest marked VCO
# project above the current location. None -> nothing to do (no state is written).
. (Join-Path $PSScriptRoot "_lib/project-root.ps1")
$ProjectDir = Get-VcoProjectRoot
if (-not $ProjectDir) { exit 0 }

# v0.2.97: the thresholds are the bundled session-state module's settings
# (launcher/bundled_manifests/vct-session-state.json) — CONTEXT_STATE_MAX_LINES
# (default 500; the notice starts at 60% of it) and MEMORY_MAX_LINES (default
# 200). Each resolves: the environment variable -> the vct-hub /env through the
# shipped resolver .claude/scripts/vct_secrets_resolve.ps1 (hub -> file store ->
# the project's .env) -> the default; outside 50..2000 or not a number -> the
# default. MUST MATCH resolve_threshold in context-size-check.sh.
#
# Cost (v0.2.97, review R6 F51): ONE resolver child for whichever settings the
# environment does not set (`resolve-many`) -- it was one full PowerShell
# start-up per key -- with its hub time bounded by VCT_RESOLVE_MAX_TIME=1, so
# a hub port that accepts and then hangs costs at most ~1 s (it was up to
# 2 x 5 s); after that the file store / .env / defaults answer, silently.
$ResolvedSettings = @{}
$UnsetSettings = @(@('CONTEXT_STATE_MAX_LINES', 'MEMORY_MAX_LINES') |
    Where-Object { -not [Environment]::GetEnvironmentVariable($_) })
if ($UnsetSettings.Count -gt 0) {
    $resolver = Join-Path $PSScriptRoot "../scripts/vct_secrets_resolve.ps1"
    if (Test-Path $resolver) {
        # A child process: the resolver writes its answer with
        # [Console]::Out.Write, which an in-process `&` call cannot capture.
        . "$PSScriptRoot/_lib/powershell-host.ps1"
        $pwshExe = Get-VcoPowerShellHost
        $priorBudget = $env:VCT_RESOLVE_MAX_TIME
        $env:VCT_RESOLVE_MAX_TIME = "1"
        try {
            $resolvedLines = & $pwshExe -NoProfile -File $resolver resolve-many $ProjectDir $UnsetSettings 2>$null
        } catch {
            $resolvedLines = @()
        } finally {
            if ($null -eq $priorBudget) { Remove-Item Env:VCT_RESOLVE_MAX_TIME -ErrorAction SilentlyContinue }
            else { $env:VCT_RESOLVE_MAX_TIME = $priorBudget }
        }
        foreach ($line in @($resolvedLines)) {
            if ("$line" -match '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $ResolvedSettings[$Matches[1]] = $Matches[2] }
        }
    }
}

# MUST MATCH resolve_threshold in context-size-check.sh, AND the bounds
# 50..2000 and the defaults 500 / 200 MUST MATCH the `min` / `max` /
# `default` of launcher/bundled_manifests/vct-session-state.json (R7b F12 —
# tests/test_v0297_session_state_settings.py drives this function with the
# manifest's own bounds).
function Resolve-Threshold {
    param([string]$Key, [int]$Default)
    $value = [Environment]::GetEnvironmentVariable($Key)
    if (-not $value) { $value = $ResolvedSettings[$Key] }
    $n = 0
    if (-not ("$value" -match '^[0-9]+$') -or -not [int]::TryParse("$value", [ref]$n)) { return $Default }
    if ($n -lt 50 -or $n -gt 2000) { return $Default }
    return $n
}

$MaxLines = Resolve-Threshold -Key "CONTEXT_STATE_MAX_LINES" -Default 500
$WarnLines = [int][Math]::Floor($MaxLines * 3 / 5)
$MemoryMaxLines = Resolve-Threshold -Key "MEMORY_MAX_LINES" -Default 200

# Track C (v0.2.65): must match templates/hooks/context-size-check.sh. The
# shared Get-VcoHookSessionId parses session_id from the SessionStart stdin
# payload so we can also size-check this session's own CONTEXT_STATE file.
# Empty when payload absent/malformed → per-session block skipped.
# Defense-in-depth (review C-1): the helper sanitises the id to [A-Za-z0-9_-]
# before it reaches the file path below (hostile `/`/`..` → "default").
$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }
$SessionId = Get-VcoHookSessionId -Stdin $HookStdin

# Test-ContextSizeThreshold: emit a size alert/notice for $File against the
# shared MaxLines/WarnLines thresholds. $Label is the display label. Reused for
# both the shared CONTEXT_STATE.md and the Track C per-session file — one
# threshold implementation, two callers (matches the .sh check_size_thresholds).
function Test-ContextSizeThreshold {
    param(
        [string]$File,
        [string]$Label
    )
    $lineCount = 0
    if (Test-Path $File) {
        $lineCount = (Get-Content $File -ErrorAction SilentlyContinue | Measure-Object -Line).Lines
    }

    if ($lineCount -ge $MaxLines) {
        Write-Output @"

$Label Size Alert (CRITICAL)
========================================================================
Current size: $lineCount lines (threshold: $MaxLines lines)

$Label has exceeded the recommended size. This can cause:
- Context bloat (losing track of current work)
- Catastrophic forgetting (old decisions not extracted)
- Reduced session efficiency

Recommended Action:
   Spawn doc-maintainer agent to refresh ${Label}:

   "Please spawn the doc-maintainer agent to refresh $Label"

   The agent will:
   1. Extract completed work to canonical docs (ARCHITECTURE.md, DECISIONS_LOG.md, etc.)
   2. Move historical context to knowledge graph nodes
   3. Keep only current work (the 250-350 line working range)
   4. Preserve all knowledge (no catastrophic forgetting)

========================================================================

"@
    } elseif ($lineCount -ge $WarnLines) {
        Write-Output @"

$Label Size Notice
========================================================================
Current size: $lineCount lines (warning threshold: $WarnLines lines)

$Label is approaching the recommended size limit of $MaxLines lines.

Consider refreshing soon with the doc-maintainer agent to:
- Extract completed work to canonical docs
- Keep $Label focused on current work
- Prevent context bloat

========================================================================

"@
    }
}

# 1. The shared CONTEXT_STATE.md rollup (original behaviour).
Test-ContextSizeThreshold -File $ContextFile -Label "CONTEXT_STATE.md"

# 2. Track C: this session's own CONTEXT_STATE file, IF it exists. Gated on a
# resolved session_id AND file existence — single-session projects pay nothing.
if ($SessionId) {
    $SessionCtxFile = Join-Path $ProjectDir ".claude/context/CONTEXT_STATE_$SessionId.md"
    if (Test-Path $SessionCtxFile) {
        Test-ContextSizeThreshold -File $SessionCtxFile -Label "CONTEXT_STATE_$SessionId.md"
    }
}

# 3. Claude Code's auto-memory MEMORY.md for this project (v0.2.97, the
# MEMORY_MAX_LINES setting): <claude home>/projects/<project path, every
# non-alphanumeric char -> '-'>/memory/MEMORY.md. MUST MATCH the .sh sibling.
$ClaudeHome = if ($env:VCT_CLAUDE_DIR) { $env:VCT_CLAUDE_DIR } elseif ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $HOME ".claude" }
$MemorySlug = $ProjectDir -replace '[^A-Za-z0-9]', '-'
$MemoryFile = Join-Path $ClaudeHome "projects/$MemorySlug/memory/MEMORY.md"
if (Test-Path $MemoryFile) {
    $memoryLines = (Get-Content $MemoryFile -ErrorAction SilentlyContinue | Measure-Object -Line).Lines
    if ($memoryLines -ge $MemoryMaxLines) {
        Write-Output @"

MEMORY.md Size Notice
========================================================================
Current size: $memoryLines lines (threshold: $MemoryMaxLines lines)

Claude Code loads only the first 200 lines of MEMORY.md into each session.
Keep it a one-line-per-entry index and move detail into topic files.

========================================================================

"@
    }
}

exit 0
} finally {
    if (Get-Command Complete-VcoHookTiming -ErrorAction SilentlyContinue) { Complete-VcoHookTiming }
}
