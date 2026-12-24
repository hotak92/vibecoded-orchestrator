# Parity: kept in step with post-git-commit-kg-sync.sh (this file's UTF-8 BOM serves
# Windows PowerShell 5.1 only and has no Bash-side counterpart; every
# behaviour must match the post-git-commit-kg-sync.sh sibling).
# Parity-touch 2026-05-08: bash shebang of sibling .sh switched from #!/bin/bash to #!/usr/bin/env bash for macOS portability. PS1 has no shebang to change; this comment is the parity-required modification.
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
. "$PSScriptRoot/_lib/hook-stdin.ps1"  # UTF-8 payload read + UTF-8 output (before stderr-cap)
if ($env:CLAUDE_CODE_DISABLE_AUTO_MEMORY) { exit 0 }

# VCO-CENTRALIZED-KG: spawns a background `claude` CLI subprocess (PR #171 / 0.1.7).
#   The reviewer invokes the weaviate-kg MCP tools (hybrid_search,
#   store_knowledge_node) - those go through claude_mcp_servers/weaviate_mcp/
#   server.py which is access-aware via VCT_KG_ACCESS_LIST. Hybrid_search
#   reads from self+shared+peers; store_knowledge_node writes to the
#   project's own collection (writes are not multi-source). This hook
#   itself does NOT query Weaviate. Env propagation: Start-Process
#   inherits the current process env, so VCT_KG_ACCESS_LIST flows into
#   the spawned `claude` process and from there into the MCP server.

# post-git-commit-kg-sync.ps1
# Spawn the background KG reviewer for the commit. Mirror of
# post-git-commit-kg-sync.sh.
#
# v0.2.103 (owner rulings 2026-10-15): this is a THIN wrapper. Everything
# else lives in ONE home, .claude/scripts/kg_reviewer_backend.py `run`
# (with vco_lib.kg_reviewer_prompt / _model / _guard): the commit capture
# and research-first prompt, the model choice (one machine-wide setting,
# default Sonnet; non-flash gateway fallback or skip), the knowledge/-only
# tool scope, the post-run validator that reverts forbidden edits, the
# isolated `kg-sync: <hash> <subject>` commit of the reviewer's own files,
# and the recursion guard (a `kg-sync:` commit is never reviewed).
#
# Which commit was made, and in which repository (the project's own or one
# inside its folder), is that script's `commits` answer too
# (vco_lib.kg_reviewer_commit, debounce included): this hook never reads HEAD
# of the project folder, which says nothing about a commit made elsewhere.
# MUST MATCH the .sh sibling.

. "$PSScriptRoot/_lib/stderr-cap.ps1"
# $PsExe + the ONE guarded detached-spawn home (Start-VcoDetachedProcess).
. "$PSScriptRoot/_lib/resolve-powershell.ps1"

# No `claude`-on-PATH check here (v0.2.103 R7 F6) - must match the .sh
# sibling: whether a reviewer can run is the backend's decision, in ONE
# home. Without the CLI its chain logs every claude rung as unavailable and
# can still reach the consent-gated OpenAI rung; an early silent exit here
# made that rung dead and left no log line or ledger row.

# The project root is the VCO PROJECT folder (the one that owns .claude/),
# resolved by the ONE hook rule (_lib/project-root.ps1, mirror of
# vco_lib.project_root) - must match the .sh sibling. It is NOT `git
# rev-parse --show-toplevel`: a project may live inside a parent repo, where
# the toplevel is the PARENT and has no .claude/ (v0.2.103 final review
# M-1). Git commands below run inside the project folder, so git itself
# still finds the enclosing repo. Only a folder with no VCO marker at all
# (never an installed project: the hook is registered in its
# .claude/settings.json) falls back to the repo toplevel, then the current
# location - the pre-v0.2.103 behaviour.
. "$PSScriptRoot/_lib/project-root.ps1"
# The ONE JSON line builder for the kg-commit-reviews.jsonl row written below
# (v0.2.111 replaced this hook's private `\`/`"` escaping, which wrote a tab
# or another control character of a commit subject raw). MUST MATCH the .sh
# sibling, which escapes every value through _lib/json-escape.sh.
. "$PSScriptRoot/_lib/json-escape.ps1"
$ProjectRoot = Get-VcoProjectRoot -Start (Get-Location).Path
if (-not $ProjectRoot) {
    $ProjectRoot = (& git rev-parse --show-toplevel 2>$null | Out-String).Trim()
}
if (-not $ProjectRoot) { $ProjectRoot = (Get-Location).Path }
$LogDir = Join-Path $ProjectRoot ".claude/logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
$logFile = Join-Path $LogDir "kg-commit-review.log"
$HookCwd = (Get-Location).Path

$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }

# Check if the commit actually succeeded - look for failure markers in the
# tool_response embedded in the JSON payload. We use a substring scan rather
# than depending on jq.
$LibDir = Join-Path $PSScriptRoot "_lib"
$FindPy = Join-Path $LibDir "find-python.ps1"
if (Test-Path $FindPy) { . $FindPy }
$ToolResponseStr = ""
if ($HookStdin -and $PY) {
    try {
        $ToolResponseStr = ($HookStdin | & $PY -c "import sys,json; d=json.load(sys.stdin); v=d.get('tool_response',''); print(v if isinstance(v,str) else json.dumps(v))" 2>$null | Out-String).Trim()
    } catch { }
}
if ($ToolResponseStr -match '(nothing to commit|no changes added|error:|fatal:)') { exit 0 }

# v0.2.105 L-KGREV: the session that triggered this review, so the reviewer
# can file its "N files left uncommitted" alert for THIS chat (the shipped
# agent-alerts-deliver hook then shows it on the next prompt / tool call).
# Absent -> no --session-id at all: the session-start / compaction re-inject
# line is then the channel. MUST MATCH the .sh sibling.
$SessionId = ""
if ($HookStdin -and $PY) {
    try {
        $SessionId = ($HookStdin | & $PY -c "import sys,json; d=json.load(sys.stdin); print(d.get('session_id') or '')" 2>$null | Out-String).Trim()
    } catch { $SessionId = "" }
}

Push-Location $ProjectRoot
try {
    $ReviewerChain = Join-Path $ProjectRoot ".claude/scripts/kg_reviewer_backend.py"
    # Loud-fail rule - must match the .sh sibling: a missing python or a
    # missing shipped reviewer script is a BROKEN install, named on stderr, in
    # kg-commit-review.log and in this commit's kg-commit-reviews.jsonl row
    # (`broken_install`). v0.2.103: the commit is then NOT reviewed - the
    # guard that keeps the reviewer inside knowledge/ and reverts forbidden
    # edits is Python, so an unguarded spawn would bypass the boundaries the
    # owner requires; the pre-v0.2.103 direct `claude` spawn (and its
    # turn-budget mirror) is retired, superseded by the guarded run.
    $BrokenParts = @()
    if (-not $PY) {
        if (Test-Path $FindPy) { $BrokenParts += "no Python interpreter found (_lib/find-python.ps1 resolved none)" }
        else { $BrokenParts += "$FindPy is missing, so no Python interpreter was resolved" }
    }
    if (-not (Test-Path $ReviewerChain)) { $BrokenParts += "$ReviewerChain is missing" }
    $BrokenInstall = $BrokenParts -join "; "

    $CommitRepo = ""; $CommitSha = ""; $CommitHash = ""; $CommitMsg = ""
    if (-not $BrokenInstall) {
        # One line, fields separated by 0x1f: repo, full sha, short sha, subject.
        $commitLine = ""
        $commitRc = 1
        $commitErr = "$logFile.commits.err"
        try {
            # No `Select-Object -First`: it ends the pipeline before the exit
            # code is known.
            $commitOut = @($HookStdin | & $PY $ReviewerChain commits --project-root $ProjectRoot --log $logFile --cwd $HookCwd 2>$commitErr)
            $commitRc = $LASTEXITCODE
            if ($commitOut.Count -gt 0) { $commitLine = $commitOut[0] }
        } catch { }
        if ($commitRc -ne 0) {
            try { Add-Content -Path $logFile -Value (Get-Content $commitErr -Raw -ErrorAction Stop) -ErrorAction Stop } catch { }
        }
        Remove-Item $commitErr -Force -ErrorAction SilentlyContinue
        if ($commitRc -ne 0) {
            $BrokenInstall = "$ReviewerChain could not say which commit was made (exit $commitRc; its error is in $logFile)"
        } elseif (-not $commitLine) {
            exit 0  # already reviewed, or not reviewable (said so in the log)
        } else {
            $CommitRepo, $CommitSha, $CommitHash, $CommitMsg = ([string]$commitLine).Split([char]0x1f, 4)
        }
    }
    if ($BrokenInstall) {
        # Nothing can say which commit it was: name the project's own HEAD.
        $CommitHash = (& git rev-parse --verify --short HEAD 2>$null | Out-String).Trim()
        $CommitMsg = (& git log -1 --format=%s 2>$null | Out-String).Trim()
    }

    $proc = $null
    if ($BrokenInstall) {
        $brokenLine = "post-git-commit-kg-sync: broken install: $BrokenInstall - the KG reviewer did NOT review this commit (its guarded run needs both); repair it with the project's bundle update (launcher: project Settings -> Update bundle)"
        [Console]::Error.WriteLine($brokenLine)
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        try { Add-Content -Path $logFile -Value "[$stamp] $brokenLine" -ErrorAction Stop } catch { }
    } else {
        # Through the ONE guarded spawn home (_lib/resolve-powershell.ps1).
        # The reviewer appends its own lines to kg-commit-review.log, so the
        # process's stdout/stderr go to SIDE files: a redirect onto the log
        # itself would truncate it on every spawn and hold it open while the
        # reviewer appends (and naming one file for both streams is rejected
        # on every edition). No --max-turns / --model here: each is ONE knob
        # owned by the chain (VCO_KG_REVIEW_MAX_TURNS; VCO_KG_REVIEW_MODEL /
        # launcher Preferences).
        $reviewArgs = @($ReviewerChain, 'run', '--project-root', $ProjectRoot, '--commit', $CommitSha, '--log', $logFile)
        if ($CommitRepo) { $reviewArgs += @('--repo', $CommitRepo) }
        if ($SessionId) { $reviewArgs += @('--session-id', $SessionId) }
        $proc = Start-VcoDetachedProcess -FilePath $PY `
            -ArgumentList $reviewArgs `
            -RedirectStandardOutput "$logFile.out" -RedirectStandardError "$logFile.err" `
            -WorkingDirectory $ProjectRoot -PassThru
    }

    # A commit that could not be named gets no row.
    if (-not $CommitHash) { exit 0 }
    $ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    # One row from an ordered set of fields: same keys, same order as the
    # .sh sibling; every string value is escaped by ConvertTo-VcoJsonLine.
    $row = [ordered]@{
        timestamp = $ts
        commit    = $CommitHash
        message   = $CommitMsg
    }
    if ($CommitRepo) { $row.repo = $CommitRepo }
    # A failed (or skipped) spawn leaves $proc null: record a JSON null
    # rather than the malformed `"pid":}`.
    $row.pid = if ($proc) { $proc.Id } else { $null }
    if ($BrokenInstall) { $row.broken_install = $BrokenInstall }
    $line = ConvertTo-VcoJsonLine $row
    try { Add-Content -Path (Join-Path $LogDir "kg-commit-reviews.jsonl") -Value $line -ErrorAction Stop } catch { }

# No stdout: PostToolUse plain stdout is dropped per the v2.1.x
# contract, AND this hook runs `async: true` (fire-and-forget). Any
# emit here would be doubly discarded - leave it silent.
} finally { Pop-Location }
exit 0
