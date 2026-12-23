# Parity: kept in step with pre-compact-save.sh (this file's UTF-8 BOM serves
# Windows PowerShell 5.1 only and has no Bash-side counterpart; every
# behaviour must match the pre-compact-save.sh sibling).
# parity-confirmation 2026-05-10: .sh sibling now uses _lib/find-python.sh; this .ps1 already used _lib/find-python.ps1 — true parity, no asymmetric fix.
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
# pre-compact-save.ps1
# Fires BEFORE every context compaction (PreCompact event, matcher "*" --
# v0.2.102 W6-D widened it from "auto": the vendor hooks doc gives PreCompact
# exactly two matcher values, manual and auto, and a manual /compact under
# matcher "auto" saved NOTHING, so the reinject hook replayed a stale
# snapshot after every manual compaction).
# Saves a snapshot of current working state so compact-context-reinject.ps1
# can restore it after compaction.
#
# v0.2.102 W6-K (owner 2026-10-11): the "Recently Changed Files (last 5 min)"
# section (which actually listed files newer than CONTEXT_STATE.md -- a
# mislabelled heuristic) is replaced by "the last N modified files since the
# last compaction (or the chat's start when none)": the boundary comes from
# existing state (.claude/context/last-compact-marker, else the transcript's
# first-entry timestamp), files are listed newest-first, and N is the
# VCO_SNAPSHOT_FILELIST_N knob (default 30). The precompact_prune.py
# invocation was REMOVED the same round (owner-approved removal) -- the
# script no longer ships and the bundle update orphan-deletes the installed
# copy; compact-context-reinject no longer emits a pruned-summary section.

. "$PSScriptRoot/_lib/stderr-cap.ps1"

# Read stdin once and reuse. The hook contract delivers the full payload
# (including session_id and transcript_path) via stdin JSON; CLAUDE_*
# env vars are NOT populated by Claude Code (verified 2026-05-08).
$HookStdin = ""
try { $HookStdin = Read-VcoHookStdin } catch { }
if (-not $HookStdin) { $HookStdin = "{}" }

$SessionId = ""
try {
    $payload = $HookStdin | ConvertFrom-Json -ErrorAction Stop
    if ($payload -and $payload.session_id) { $SessionId = [string]$payload.session_id }
} catch {
    # Malformed/empty stdin — fall through to "default" below.
}
if (-not $SessionId) { $SessionId = "default" }

# v0.2.102 W6-C2: a SUBAGENT's compaction (UNVERIFIED whether PreCompact
# fires for one) must not touch the MAIN chat's snapshot or last-compact
# marker -- agent_id present -> nothing to save. Correct either way.
# MUST MATCH pre-compact-save.sh.
try {
    if ($payload -and $payload.agent_id) { exit 0 }
} catch { }

# Project root: the ONE rule (_lib/project-root.ps1, must match
# vco_lib/project_root.py): CLAUDE_PROJECT_DIR, else the nearest marked VCO
# project above the current location. None -> every write below (snapshot, marker, force-flush flag) is skipped.
. (Join-Path $PSScriptRoot "_lib/project-root.ps1")
$ProjectDir = Get-VcoProjectRoot
if (-not $ProjectDir) {
    [Console]::Error.WriteLine("pre-compact-save: no VCO project encloses $((Get-Location).Path); snapshot not saved")
    exit 0
}
$SnapshotFile = Join-Path $ProjectDir ".claude/context/pre-compact-snapshot.md"
$SnapshotDir = Split-Path $SnapshotFile -Parent

if (-not (Test-Path $SnapshotDir)) {
    New-Item -ItemType Directory -Path $SnapshotDir -Force | Out-Null
}

$lines = New-Object System.Collections.ArrayList
[void]$lines.Add("# Pre-Compaction Snapshot")
[void]$lines.Add("Saved: $((Get-Date).ToString('o'))")
[void]$lines.Add("")
[void]$lines.Add("## Modified Files (git status, top 30)")
try {
    $gitStatus = & git -C $ProjectDir status --short 2>$null
    if ($gitStatus) {
        $statusLines = @($gitStatus) | Select-Object -First 30
        foreach ($l in $statusLines) { [void]$lines.Add($l) }
    }
} catch { }
[void]$lines.Add("")
[void]$lines.Add("## Recently Modified Files (newest first, since the last compaction)")
# The ONE listing (v0.2.113): vco_lib/recent_files.py decides the boundary
# (.claude/context/last-compact-marker, else the chat's start), the count
# (VCO_SNAPSHOT_FILELIST_N) and which directories are never entered. Without
# the VCO venv, or when it fails, say so: a heading that promised a file list
# must not stand over an empty section. MUST MATCH the .sh.
$ListWhy = "no Python interpreter resolved for vco_lib"
try {
    . (Join-Path $PSScriptRoot "_lib/resolve-vco-venv.ps1")
    $VenvPy = Resolve-VcoVenvPython -ScriptDir $PSScriptRoot
    if ($VenvPy) {
        $found = @($HookStdin | & $VenvPy -m vco_lib.recent_files --project $ProjectDir 2>$null)
        if ($LASTEXITCODE -eq 0) {
            $ListWhy = ""
            foreach ($f in $found) { [void]$lines.Add([string]$f) }
        } else { $ListWhy = "vco_lib.recent_files failed" }
    }
} catch { $ListWhy = "vco_lib.recent_files failed" }
if ($ListWhy) {
    [void]$lines.Add("(file list unavailable: $ListWhy; the git status above is unaffected)")
    [Console]::Error.WriteLine("pre-compact-save: $ListWhy; the Recently Modified Files listing was skipped")
}
[void]$lines.Add("")

# BOM-free (review R5-8): the snapshot is re-injected verbatim by
# compact-context-reinject; a BOM would ride into the model's context.
. (Join-Path $PSScriptRoot "_lib/utf8-nobom.ps1")
Set-VcoUtf8Content -Path $SnapshotFile -Value $lines

# Update the last-compact marker (epoch seconds) -- written BEFORE the next
# invocation's file list reads it, i.e. exactly after this compact.
# v0.2.102 W6-K: the precompact_prune.py invocation that used to sit here was
# removed with the script (owner-approved removal); the marker is what the
# file list above uses as its boundary on the NEXT compaction.
$Marker = Join-Path $ProjectDir ".claude/context/last-compact-marker"
try {
    # FLOOR, never round: `Get-Date -UFormat %s` rounds to the nearest
    # second on some builds, which can stamp the marker UP TO a second into
    # the future and make the next run's file list miss files written right
    # after the compaction. Same integer-second granularity as the .sh
    # sibling's `date +%s`.
    [long][Math]::Floor([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0) |
        Out-File -FilePath $Marker -Encoding ascii
} catch { }

# Set compact flag for diff-context-inject to reset its baseline.
# Project-local .claude/state/ — see diff-context-inject.ps1 for the
# rationale (resume-across-reboot, $TMPDIR wipe immunity). Filename is
# `ctx_compact_flag_*` to namespace within the shared dir and to stay
# in lockstep with diff-context-inject.ps1's reader.
$SnapshotDir2 = Join-Path $ProjectDir ".claude/state"
if (-not (Test-Path $SnapshotDir2)) {
    New-Item -ItemType Directory -Path $SnapshotDir2 -Force | Out-Null
}
$flag = Join-Path $SnapshotDir2 "ctx_compact_flag_$SessionId"
New-Item -ItemType File -Path $flag -Force | Out-Null

# V52-N (2026-06-09): signal running RL citation monitors to flush their
# accumulated answer window before the context goes away. The MCP's
# _rl_answer_monitor polls every 2 s for this sentinel and, when present,
# fires with whatever's accumulated regardless of the natural 25k-token
# threshold. Without this, every PreCompact event silently drops in-flight
# citation events (the transcript-window-based extractor can't recover
# from a compacted-away mid-answer state).
$Sentinel = Join-Path $ProjectDir ".claude/state/rl_monitors_force_flush.flag"
$SentinelDir = Split-Path $Sentinel -Parent
if (-not (Test-Path $SentinelDir)) {
    New-Item -ItemType Directory -Path $SentinelDir -Force | Out-Null
}
try {
    # Unix epoch seconds, UTC - must match the .sh sibling's `date +%s` (PS 5.1
    # `Get-Date -UFormat %s` returns LOCAL time, so it is not used here).
    [long][DateTimeOffset]::UtcNow.ToUnixTimeSeconds() | Set-Content -Path $Sentinel -Encoding ascii
} catch {
    # Fallback: at minimum ensure the file exists so the MCP picks it up.
    New-Item -ItemType File -Path $Sentinel -Force | Out-Null
}
exit 0
