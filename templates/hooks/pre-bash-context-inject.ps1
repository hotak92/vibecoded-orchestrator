# Pre-bash context injection hook -- THIN WRAPPER (v0.2.101 injection
# redesign, PLAN-V02101 section C1). OS-PARITY: ports the .sh sibling.
# Fires BEFORE the Bash tool executes.
#
#   stdin -> hook_context_router.py bash --intent-out <state> --claim -> emit envelope
#
# The ROUTER owns every retrieval decision: intent classification
# (READ/EDIT/SEARCH/MECHANICAL -- MECHANICAL spawns no producer and injects
# nothing), query building from target paths/symbols (NEVER command text),
# the section 2.1 noise gates, seen-store dedupe, per-turn budget, query
# cache and the RL retrieval events (rl_kg_search --injection-profile
# --task-type).
#
# What this wrapper still owns (WP-D 2): the bash_task_<session>_<cmdhash>.json
# state file + the pre_bash outcome event -- now for every
# READ/EDIT/SEARCH-classified command (UPSTREAM of the old 500-char gate),
# with intent/targets/symbols added to both payloads (additive keys;
# post-bash-context-record pairing UNCHANGED) -- and the Emit-AdditionalContext
# envelope around the router's text.
#
# One process per tool call (v0.2.110): the hook is registered ONCE, with no
# `if` rules (v0.2.101-v0.2.109 registered one handler per command word, and
# Claude Code started one process per MATCHING handler -- up to 29 of this
# wrapper for one compound command on a measured Windows machine). The words
# live in the committed table _lib/command-prefilter.txt (rendered from
# vco_lib.inject_intent's verb tables); _lib/command-prefilter.ps1 checks
# them BEFORE any Python starts. --claim stays: the router takes an
# O_CREAT|O_EXCL claim per call before any side effect, so a second
# registration of this hook (a user's settings that still carry an old copy)
# cannot inject or record a call twice -- the losing run exits silently.
#
# RETIRED here (v0.2.101, owner-approved section C1): the 500-char threshold
# (VCT_BASH_KG_THRESHOLD_CHARS -- classification replaces it; the knob no
# longer exists), the noise-strip query build, the Test-VcoCodegraphBashGate
# branch (the whole _lib/codegraph-query lib was retired with this, its last
# caller), and the wrapper-side KG search/dedup (router-owned).
#
# Kill switches: VCT_DISABLE_HOOKS and VCO_INJECT_PROFILE=off (via
# _lib/inject-budget.ps1), both checked BEFORE any spawn. Missing venv /
# router -> silent no-op. Never exit non-zero.
# MUST MATCH pre-bash-context-inject.sh.

# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)

# v0.2.105: the hook's start, for the router's run deadline AND its hard
# end-to-end deadline (the harness timeout counts from HERE).
# One home: _lib/hook-start.ps1 (MUST MATCH the .sh sibling's call).
$HookStartLib = Join-Path $PSScriptRoot "_lib/hook-start.ps1"
if (Test-Path $HookStartLib) { . $HookStartLib; Set-VcoHookStartedAt }

# Hook input arrives as JSON on stdin (parsed below; read here so the
# prefilter can see the command first).
$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }
# v0.2.110: the prefilter -- no Python for a command that names nothing the
# classifier can use (see the header). A missing lib never skips the hook.
$PrefilterLib = Join-Path $PSScriptRoot "_lib/command-prefilter.ps1"
if ([System.IO.File]::Exists($PrefilterLib)) {
    . $PrefilterLib
    if (-not (Test-VcoCommandPrefilter -Hook 'pre-bash-context-inject' -Tools @('Bash', 'PowerShell') -Payload $HookStdin)) { exit 0 }
}
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.ps1; 10 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates). The
# rest of the hook runs inside try/finally so every exit path ends the timing.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/hook-timing.ps1")) {
    try { . "$PSScriptRoot/_lib/hook-timing.ps1"; Start-VcoHookTiming -Hook 'pre-bash-context-inject' -BudgetS 10 } catch { }
}
try {

# VCO-CENTRALIZED-KG: read-side delegator (PR #171 / 0.1.7). v0.2.101: the
#   delegate is claude_mcp_servers/scripts/hook_context_router.py (KG +
#   code-graph legs loaded in-process, both access-aware via the weaviate_mcp
#   server helpers reading VCT_KG_ACCESS_LIST / VCT_CODE_GRAPH_ACCESS_LIST).
#   This hook does NOT query Weaviate directly; env propagates by subprocess
#   inheritance. See tests/test_kg_access_list.py for the consumer contract.

. "$PSScriptRoot/_lib/stderr-cap.ps1"
if (Test-Path "$PSScriptRoot/_lib/emit-context.ps1") {
    . "$PSScriptRoot/_lib/emit-context.ps1"
}

$ScriptDir = $PSScriptRoot
$ProjectRoot = if ($env:CLAUDE_PROJECT_DIR) {
    $env:CLAUDE_PROJECT_DIR
} else {
    (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
}

$LibDir = Join-Path $ScriptDir "_lib"
$FindPy = Join-Path $LibDir "find-python.ps1"
if (Test-Path $FindPy) { . $FindPy }
if (-not $PY) { exit 0 }

$SessionIdLib = Join-Path $LibDir "session-id.ps1"
if (Test-Path $SessionIdLib) { . $SessionIdLib }
# v0.2.101: the injection kill switch (VCO_INJECT_PROFILE=off).
$InjectBudgetLib = Join-Path $LibDir "inject-budget.ps1"
if (Test-Path $InjectBudgetLib) { . $InjectBudgetLib }
if ((Get-Command Test-VcoInjectProfileOff -ErrorAction SilentlyContinue) -and (Test-VcoInjectProfileOff)) {
    exit 0
}

# The hook input (read into $HookStdin above) is JSON. The FULL payload is
# forwarded to the router untouched; this parse extracts only the wrapper's
# fields (tool guard, session id, command for the pairing hash). MUST MATCH
# the .sh parse.
$ToolName = ""
$SessionId = ""
$Command = ""
$ToolUseId = ""
try {
    $payload = $HookStdin | ConvertFrom-Json -ErrorAction Stop
    if ($payload) {
        if ($payload.tool_name)  { $ToolName = [string]$payload.tool_name }
        if ($payload.session_id) { $SessionId = [string]$payload.session_id }
        if ($payload.tool_input -and $payload.tool_input.command) {
            $Command = [string]$payload.tool_input.command
        }
        if ($payload.tool_use_id) { $ToolUseId = [string]$payload.tool_use_id }
    }
} catch { }

# Bash, or the PowerShell tool (v0.2.102 W5-D -- the only shell tool on
# Windows without Git Bash; the router reads its command through
# vco_lib.powershell_command's Bash-equivalent translation).
if ($ToolName -ne "Bash" -and $ToolName -ne "PowerShell") { exit 0 }
if (-not $Command) { exit 0 }

if (Get-Command Get-VcoHookSessionId -ErrorAction SilentlyContinue) {
    $SessionId = Get-VcoHookSessionId -Stdin $HookStdin
}
if (-not $SessionId) { $SessionId = "default" }
if ($SessionId -and $SessionId -ne "default") {
    $env:VCT_SESSION_ID = $SessionId
}

# === Deterministic cmd hash for state-file pairing (UNCHANGED contract) ===
# .NET MD5 -> first 16 hex chars -- same value the .sh sibling's hashlib.md5
# produces (test_v52_m_prepost_hooks pins both spellings).
$md5 = [System.Security.Cryptography.MD5]::Create()
$bytes = [System.Text.Encoding]::UTF8.GetBytes($Command)
$CmdHash = (($md5.ComputeHash($bytes) | ForEach-Object { $_.ToString("x2") }) -join "").Substring(0, 16)
if (-not $CmdHash) {
    $CmdHash = (($Command -replace '[^A-Za-z0-9_]', '_'))
    if ($CmdHash.Length -gt 32) { $CmdHash = $CmdHash.Substring(0, 32) }
}
$CmdLen = $Command.Length

# v0.2.102 W3R-3: the pairing state is keyed by the CALL, not the command
# (two concurrent identical calls, distinct tool_use_ids, used to share one
# state file). Same sanitize ladder as the router's bash_claim_path. MUST
# MATCH the .sh sibling and post-bash-context-record.ps1.
$Tuid = ($ToolUseId -replace '[^A-Za-z0-9_-]', '')
if ($Tuid.Length -gt 64) { $Tuid = $Tuid.Substring(0, 64) }

$StateDir = Join-Path $ProjectRoot ".claude/state"
if (-not (Test-Path $StateDir)) {
    New-Item -ItemType Directory -Path $StateDir -Force -ErrorAction SilentlyContinue | Out-Null
}
# The router's classification handoff (WP-D 2). Named like the state file so
# the 1d GC covers it. MUST MATCH the .sh sibling. Per SPAWN ($PID, v0.2.101
# N2): the two spawns of one multi-match call share session + hash, and a
# shared name let the winner's intent reach the loser (or the loser's delete
# remove it before the winner read it).
$IntentFile = Join-Path $StateDir "bash_intent_${SessionId}_${CmdHash}_${PID}.json"

# === Resolve venv + the router (orchestrator-root script, F3 discipline) ===
. (Join-Path $ScriptDir "_lib/resolve-vco-venv.ps1")
$VenvPy = Resolve-VcoVenvPython -ScriptDir $ScriptDir
if (-not $VenvPy -or -not (Test-Path $VenvPy)) { exit 0 }
$Router = Resolve-VcoOrchestratorScript -ScriptDir $ScriptDir -RelPath "claude_mcp_servers/scripts/hook_context_router.py"
if (-not $Router) { $Router = Join-Path $ProjectRoot "claude_mcp_servers/scripts/hook_context_router.py" }
if (-not (Test-Path $Router)) { exit 0 }
# Pin the CALLING project's identity for the router + producers.
$env:CLAUDE_PROJECT_DIR = $ProjectRoot

# === Run the router (single interpreter; inner budget VCO_INJECT_BUDGET_S) ===
$Inject = ""
try {
    $Inject = ($HookStdin | & $VenvPy $Router "bash" "--intent-out" $IntentFile "--claim" 2>$null) -join "`n"
} catch { $Inject = "" }
if ($null -eq $Inject) { $Inject = "" }

# === Read the classification back (WP-D 2 gate for state + outcome) ===
# Manual JSON string-array building (not ConvertTo-Json -AsArray, which is
# PS7+ only -- the resolve-powershell ladder still supports 5.1 machines).
function ConvertTo-VcoJsonStringArray($items) {
    if (-not $items) { return "[]" }
    $parts = @()
    foreach ($it in @($items)) {
        $s = [string]$it
        $s = $s.Replace('\', '\\').Replace('"', '\"')
        $parts += ('"' + $s + '"')
    }
    return '[' + ($parts -join ',') + ']'
}
$Intent = ""
$TargetsJson = "[]"
$SymbolsJson = "[]"
if (Test-Path -LiteralPath $IntentFile) {
    try {
        $intentObj = Get-Content -LiteralPath $IntentFile -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ($intentObj.intent)  { $Intent = [string]$intentObj.intent }
        if ($intentObj.targets) { $TargetsJson = ConvertTo-VcoJsonStringArray $intentObj.targets }
        if ($intentObj.symbols) { $SymbolsJson = ConvertTo-VcoJsonStringArray $intentObj.symbols }
    } catch { }
    Remove-Item -LiteralPath $IntentFile -Force -ErrorAction SilentlyContinue
}

# v0.2.29 GC (deliberate 1d threshold, unchanged): pairing state + intents.
Get-ChildItem -File $StateDir -Filter "bash_task_*.json" -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-1) } |
    Remove-Item -Force -ErrorAction SilentlyContinue
Get-ChildItem -File $StateDir -Filter "bash_intent_*.json" -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-1) } |
    Remove-Item -Force -ErrorAction SilentlyContinue

# === State file + pre_bash outcome event: READ/EDIT/SEARCH only ===
if ($Intent -eq "READ" -or $Intent -eq "EDIT" -or $Intent -eq "SEARCH") {
    $StateFile = Join-Path $StateDir "bash_task_${SessionId}_${CmdHash}.json"
    # v0.2.102 W3R-3: per-CALL pairing when the harness names the call
    # (post-bash derives the same suffix); legacy hash-only name otherwise.
    if ($Tuid) {
        $StateFile = Join-Path $StateDir "bash_task_${SessionId}_${CmdHash}_${Tuid}.json"
    }
    # Multi-match double spawns (wave-2 review nit-5) cannot reach here twice:
    # only the spawn that won the router's --claim gets an intent (v0.2.101
    # N2 -- the pre-N2 "fresh state file" guard here was a check-then-write
    # that two cold spawns could both pass). MUST MATCH the .sh sibling.
    $TaskHex = ([guid]::NewGuid().ToString("N")).Substring(0, 8)
    $TaskId = "pre_bash_$TaskHex"
    $StartTsMs = [long][DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()

    $state = @{
        task_id = $TaskId
        start_ts_ms = $StartTsMs
        session_id = $SessionId
        cmd_hash = $CmdHash
        cmd_len = $CmdLen
        intent = $Intent
        targets = @()
        symbols = @()
        # W3R-3 additive key (empty when the payload carried no tool_use_id).
        tool_use_id = $Tuid
    }
    try { $state.targets = @($TargetsJson | ConvertFrom-Json) } catch { }
    try { $state.symbols = @($SymbolsJson | ConvertFrom-Json) } catch { }
    # BOM-free (review R5-8). A MISSING helper is a broken install: say so on
    # stderr (review R6-3) instead of letting the dot-source throw into the
    # catch below, where the skipped pairing write was silent. The hook still
    # never fails. The .sh sibling writes this file inline from Python and
    # sources no helper for it, so it has no such case.
    $Utf8NoBomLib = Join-Path $PSScriptRoot "_lib/utf8-nobom.ps1"
    if (Test-Path -LiteralPath $Utf8NoBomLib) {
        try {
            . $Utf8NoBomLib
            Set-VcoUtf8Content -Path $StateFile -Value ($state | ConvertTo-Json -Compress) -NoNewline
        } catch { }
    } else {
        [Console]::Error.WriteLine("[VCO broken install] .claude/hooks/_lib/utf8-nobom.ps1 is missing; the pre_bash pairing state was not written, so this command's bash_outcome event cannot be paired (re-run the bundle update).")
    }

    # === F-LOG (v0.2.70): the pre_bash pairing event (WP-D 2 payload) ===
    $QuerySnippet = if ($Command.Length -gt 120) { $Command.Substring(0, 120) } else { $Command }
    $env:VCT_PREBASH_QUERY = $QuerySnippet
    $env:VCT_PREBASH_TASK_ID = $TaskId
    $env:VCT_PREBASH_CMD_LEN = [string]$CmdLen
    $env:VCT_PREBASH_TS_MS = [string]$StartTsMs
    $env:VCT_PREBASH_SESSION = $SessionId
    $env:VCT_PREBASH_INTENT = $Intent
    $env:VCT_PREBASH_TARGETS = $TargetsJson
    $env:VCT_PREBASH_SYMBOLS = $SymbolsJson
    $env:VCT_PROJECT_ROOT = $ProjectRoot
    $preBashPy = @"
import os
_vco_project_root = r'''$ProjectRoot'''
if _vco_project_root:
    os.environ.setdefault('KG_BASE_DIR', _vco_project_root)
try:
    from vco_lib.project_config import resolve_for_project
    cfg = resolve_for_project(os.environ.get('CLAUDE_PROJECT_DIR', os.environ.get('VCT_PROJECT_ROOT', '')))
    project_id = cfg.get('project_id') if isinstance(cfg, dict) else None
except Exception:
    project_id = None
def _int(name):
    try:
        return int(os.environ.get(name, '0') or '0')
    except (TypeError, ValueError):
        return 0
def _list(name):
    import json as _json
    try:
        v = _json.loads(os.environ.get(name, '[]') or '[]')
        return v if isinstance(v, list) else []
    except Exception:
        return []
try:
    from claude_mcp_servers.rl_client.outcome_emit import emit_outcome_event
    emit_outcome_event(
        event_type='pre_bash',
        task_id=os.environ.get('VCT_PREBASH_TASK_ID', ''),
        task_type='pre_bash',
        payload={
            'cmd_len': _int('VCT_PREBASH_CMD_LEN'),
            'query': os.environ.get('VCT_PREBASH_QUERY', ''),
            'ts_ms': _int('VCT_PREBASH_TS_MS'),
            'intent': os.environ.get('VCT_PREBASH_INTENT', ''),
            'targets': _list('VCT_PREBASH_TARGETS'),
            'symbols': _list('VCT_PREBASH_SYMBOLS'),
        },
        session_id=os.environ.get('VCT_PREBASH_SESSION', ''),
        project_id=project_id,
    )
except Exception:
    pass
"@
    # v0.2.105: a DETACHED process, never an inline call. Inline, the emit
    # (hub config resolve + event post: seconds under load) ran inside the
    # hook's 10 s window and timed it out; the .sh sibling backgrounds it with
    # its stdio detached (MUST MATCH). The spawn goes through the ONE guarded
    # spawn home (_lib/resolve-powershell.ps1), whose POSIX branch also
    # detaches the child's stdio from the hook's pipes. A missing helper is a
    # broken install: say so, and skip the event rather than block the hook.
    $SpawnLib = Join-Path $PSScriptRoot "_lib/resolve-powershell.ps1"
    if (Test-Path -LiteralPath $SpawnLib) {
        try {
            . $SpawnLib
            Start-VcoDetachedProcess -FilePath $VenvPy -ArgumentList @('-c', $preBashPy)
        } catch { }
    } else {
        [Console]::Error.WriteLine("[VCO broken install] .claude/hooks/_lib/resolve-powershell.ps1 is missing; this command's pre_bash outcome event was not emitted (re-run the bundle update).")
    }
}

# === Emit the router's injection text (if any) ===
$trimmed = ($Inject -replace '\s+', '')
if ($trimmed) {
    if (Get-Command Emit-AdditionalContext -ErrorAction SilentlyContinue) {
        $firstLine = $Command -split "`n" | Select-Object -First 1
        if ($firstLine.Length -gt 80) { $firstLine = $firstLine.Substring(0, 80) }
        $out = [System.Text.StringBuilder]::new()
        [void]$out.AppendLine("[Pre-bash context for: ${firstLine}]:")
        [void]$out.AppendLine("")
        [void]$out.Append($Inject)
        [void]$out.AppendLine("")
        Emit-AdditionalContext $out.ToString() 'PreToolUse'
    }
}

exit 0
} finally {
    if (Get-Command Complete-VcoHookTiming -ErrorAction SilentlyContinue) { Complete-VcoHookTiming }
}
