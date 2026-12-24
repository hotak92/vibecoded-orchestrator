# Parity: kept in step with post-edit-outcome.sh (both siblings' Unix-epoch
# stamps are pinned by tests/test_v0292_ps1_unix_epoch_parity.py; every
# behaviour must match the post-edit-outcome.sh sibling).
# V52-M (v0.2.52) — post-edit outcome event recorder
# OS-PARITY: ports the .sh sibling. Fires AFTER Edit OR Write tool
# executes. Emits an edit_outcome event with diff size + whether the
# file existed before. Pairing strategy: trainer joins on (session_id,
# file_path, ts_window) since pre-edit's task_id isn't shared via a
# state file (the context router serves many edits from its cache without
# minting a task_id; see the .sh sibling).
# v0.2.102: rows also carry agent_id ("" = main chat), as in the .sh.
# v0.2.102 W6-PCHK: post_check is filled by a detached poller from the
# checkers' status records (.claude/state/last_compile_status_<pathkey>_
# <agentkey>.json, written by py-compile-check); a file no checker covers
# gets no_signal at once; the row is never dropped. Window:
# VCT_EDIT_POST_CHECK_SECS (default 20). ONE home:
# vco_lib/edit_post_check.py. MUST MATCH the .sh sibling.

# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)

. "$PSScriptRoot/_lib/stderr-cap.ps1"

$ScriptDir = $PSScriptRoot
$ProjectRoot = if ($env:CLAUDE_PROJECT_DIR) {
    $env:CLAUDE_PROJECT_DIR
} else {
    (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
}

$LibDir = Join-Path $ScriptDir "_lib"
$FindPy = Join-Path $LibDir "find-python.ps1"
if (Test-Path $FindPy) { . $FindPy }

$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }

$ToolName = ""
$SessionId = ""
$FilePath = ""
$OldLen = 0
$NewLen = 0
$AgentIdRaw = ""
try {
    $payload = $HookStdin | ConvertFrom-Json -ErrorAction Stop
    if ($payload) {
        if ($payload.tool_name) { $ToolName = [string]$payload.tool_name }
        if ($payload.session_id) { $SessionId = [string]$payload.session_id }
        if ($payload.agent_id) { $AgentIdRaw = [string]$payload.agent_id }
        if ($payload.tool_input) {
            if ($payload.tool_input.file_path) { $FilePath = [string]$payload.tool_input.file_path }
            $oldStr = if ($payload.tool_input.old_string) { [string]$payload.tool_input.old_string } else { '' }
            $newStr = if ($payload.tool_input.new_string) { [string]$payload.tool_input.new_string } else { '' }
            $content = if ($payload.tool_input.content) { [string]$payload.tool_input.content } else { '' }
            if (-not $newStr -and $content) { $newStr = $content }
            $OldLen = $oldStr.Length
            $NewLen = $newStr.Length
        }
    }
} catch { }

if ($ToolName -ne "Edit" -and $ToolName -ne "Write") { exit 0 }
if (-not $FilePath) { exit 0 }
if (-not $SessionId) { $SessionId = "default" }

# v0.2.102 W6-C2 (census F13): the subagent that made the edit, sanitised by
# the ONE agent-id rule (_lib/session-id.ps1); empty = the main chat.
# MUST MATCH the .sh sibling.
$AgentId = ""
$SessionIdLibPath = Join-Path $ScriptDir "_lib/session-id.ps1"
if ($AgentIdRaw -and (Test-Path $SessionIdLibPath)) {
    . $SessionIdLibPath
    $AgentId = Get-VcoSanitizedAgentId -Raw $AgentIdRaw
}

# === file_existed_before heuristic ===
# Edit always operates on existing files; Write can create or overwrite.
# For Write, query git ls-files; fail-open to 0 (new file) when git
# unavailable or path is outside any repo.
$FileExistedBefore = 1
if ($ToolName -eq "Write") {
    $FileExistedBefore = 0
    if (Get-Command git -ErrorAction SilentlyContinue) {
        try {
            $dir = Split-Path $FilePath -Parent
            $name = Split-Path $FilePath -Leaf
            git -C $dir ls-files --error-unmatch -- $name *>$null
            if ($LASTEXITCODE -eq 0) { $FileExistedBefore = 1 }
        } catch { }
    }
}

# === diff_size ===
$DiffSize = if ($ToolName -eq "Write") {
    $NewLen
} else {
    [Math]::Abs($NewLen - $OldLen)
}

$NowTsMs = [long][DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()

# === Resolve venv + emit ===
. (Join-Path $ScriptDir "_lib/resolve-vco-venv.ps1")
$VenvPy = Resolve-VcoVenvPython -ScriptDir $ScriptDir

if ($VenvPy -and (Test-Path $VenvPy)) {
    # v0.2.102 W6-PCHK: the fields travel as key=value argv items, never
    # interpolated into the Python source, and never as an empty argv item
    # (Windows PowerShell 5.1 drops those). The row, the poller and the
    # sweep live in vco_lib/edit_post_check.py. MUST MATCH the .sh sibling.
    $pyCode = @"
import os, sys
# v0.2.94: pin the project root the hook already resolved for THIS child.
# A rootless embedding_service._detect_project_root() falls through to
# Path.cwd() (rule 4) and reconciles THAT directory's deferral ledger,
# rewriting its CLAUDE.md -- in a detached child, cwd is whatever the
# harness gave us, not the project. KG_BASE_DIR is rule 2 of the same
# ladder and already means the project folder path; setdefault, so an
# explicit VS Code / launcher value still wins.
_vco_project_root = r'''$ProjectRoot'''
if _vco_project_root:
    os.environ.setdefault('KG_BASE_DIR', _vco_project_root)
project_id = None
try:
    from vco_lib.project_config import resolve_for_project
    cfg = resolve_for_project(os.environ.get('CLAUDE_PROJECT_DIR', r'''$ProjectRoot'''))
    project_id = cfg.get('project_id') if isinstance(cfg, dict) else None
except Exception:
    pass
try:
    from claude_mcp_servers.rl_client.outcome_emit import emit_outcome_event
    from vco_lib.edit_post_check import record_edit_outcome_from_argv
except Exception as exc:
    sys.stderr.write('post-edit-outcome: edit_outcome not recorded, VCO install is broken: %r\n' % (exc,))
else:
    try:
        record_edit_outcome_from_argv(sys.argv[1:], project_root=_vco_project_root, emit=emit_outcome_event, project_id=project_id)
    except Exception as exc:
        sys.stderr.write('post-edit-outcome: edit_outcome failed: %r\n' % (exc,))
"@
    $pyArgs = @(
        "tool=$ToolName", "file=$FilePath", "diff=$DiffSize",
        "existed=$FileExistedBefore", "ts=$NowTsMs", "agent=$AgentId",
        "session=$SessionId"
    )
    try {
        # As a file, never through `python -`: an interpreter still reading its
        # program from a pipe outlived a killed hook on Windows (v0.2.113).
        . (Join-Path $ScriptDir "_lib/run-python-program.ps1")
        Invoke-VcoPythonProgram -Python $VenvPy -Body $pyCode -Arguments $pyArgs 2>$null
    } catch { }
}

exit 0
