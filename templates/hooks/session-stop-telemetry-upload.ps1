# Parity: kept in step with session-stop-telemetry-upload.sh (this file's
# detached spawn, Start-VcoDetachedProcess, is the Windows twin of the .sh
# setsid / nohup detach, and its UTF-8 BOM serves Windows PowerShell 5.1 only;
# every other behaviour must match the .sh sibling).
# Stop-hook telemetry upload (v0.2.111)
# OS-PARITY: ports the .sh sibling. Fires at turn-end (Stop). When the user
# opted in, uploads the consented telemetry events queued in
# ~/.vibecoded/telemetry.db to the /telemetry edge function, by spawning
# `python -m VCThelpers.telemetry` DETACHED (uploader.py::main).
#
# Two switches, both required (defence in depth; docs/TELEMETRY.md):
#   1. VCT_TELEMETRY (alias VIBECODED_TELEMETRY) -- the telemetry master
#      switch. Checked HERE, before any Python starts, under the rule of
#      vco_lib.telemetry_switch.resolve: three sources -- the process env's
#      VCT_TELEMETRY, its alias, and the VCT_TELEMETRY line of the
#      orchestrator's .env. Each says on (true/1/yes/on, any case, blanks
#      ignored), nothing (absent/empty/blank) or off (anything else). An
#      explicit OFF anywhere wins: on only when one source says on and none
#      says off. The child gets the resolved value.
#   2. Per-category consent in ~/.vibecoded/config.json (rl_data: the
#      launcher's upload toggle). Checked when an event is QUEUED, and again
#      by the uploader, which deletes a withdrawn category's events unsent.
#
# An explicit off in this process's environment while the .env says on is
# recorded in ~/.vibecoded/telemetry_upload.status (`environment_off
# <variable>`) for the launcher, which cannot see a shell's environment; the
# file is removed in every other case. No interpreter is started for it.
#
# Nearly free for everyone who did not opt in: switch 1 off -> exit 0 with no
# interpreter started; no ~/.vibecoded/telemetry.pending marker (nothing
# queued since the last upload emptied the queue) -> the same. Always exit 0;
# the upload runs detached and bounds itself (uploader.MAX_RUN_SECONDS,
# single-flight). Its output goes to .claude/logs/telemetry_upload.log (+ .err:
# Start-Process cannot send both streams to one file). MUST MATCH the .sh sibling.

# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }

$ScriptDir = $PSScriptRoot
$ProjectRoot = if ($env:CLAUDE_PROJECT_DIR) {
    $env:CLAUDE_PROJECT_DIR
} else {
    (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
}

# Libs: stderr-cap is optional (as in the .sh); every other lib is required
# -- a missing one ends the hook quietly, the .sh's `command -v ... || exit 0`.
$LibStderrCap = Join-Path $ScriptDir "_lib/stderr-cap.ps1"
if (Test-Path -LiteralPath $LibStderrCap -PathType Leaf) { . $LibStderrCap }
foreach ($lib in @("resolve-vco-venv.ps1", "metrics-dir.ps1", "strip-one-quote-pair.ps1", "resolve-powershell.ps1")) {
    if (-not (Test-Path -LiteralPath (Join-Path $ScriptDir "_lib/$lib") -PathType Leaf)) { exit 0 }
}
. (Join-Path $ScriptDir "_lib/resolve-vco-venv.ps1")
. (Join-Path $ScriptDir "_lib/metrics-dir.ps1")
. (Join-Path $ScriptDir "_lib/strip-one-quote-pair.ps1")
# resolve-powershell.ps1 (checked above) is dot-sourced only before the spawn.

# One source's say: 'on' | 'off' | '' (nothing). MUST MATCH _tm_vote in the .sh.
function Get-VcoTelemetryVote([string]$v) {
    $s = ([string]$v) -replace '\s', ''
    if (-not $s) { return '' }
    if (@('true', '1', 'yes', 'on') -contains $s.ToLowerInvariant()) { return 'on' }
    return 'off'
}

# The .env source: the LAST VCT_TELEMETRY assignment, an optional `export `
# prefix, blanks around the key, ONE matching pair of quotes stripped
# (Strip-OneQuotePair, the line rule of vco_lib.envfile.env_value).
# -cmatch: the key is case-sensitive, as grep is in the .sh. MUST MATCH the .sh.
$FileValue = ""
$EnvFile = Resolve-VcoOrchestratorScript -ScriptDir $ScriptDir -RelPath ".env"
if ($EnvFile) {
    try {
        foreach ($line in (Get-Content -LiteralPath $EnvFile -ErrorAction Stop)) {
            if ($line -cmatch '^\s*(?:export \s*)?VCT_TELEMETRY\s*=(.*)$') {
                # No `break`: a later assignment overrides (last wins).
                $FileValue = Strip-OneQuotePair ($Matches[1].Trim())
            }
        }
    } catch { }
}
$FileVote = Get-VcoTelemetryVote $FileValue
$EnvVote = Get-VcoTelemetryVote $env:VCT_TELEMETRY
$AliasVote = Get-VcoTelemetryVote $env:VIBECODED_TELEMETRY

# Get-VcoMetricsUserHome mirrors pathlib.Path.home(), which the queue uses.
$UserHome = Get-VcoMetricsUserHome
$StatusFile = if ($UserHome) { Join-Path $UserHome ".vibecoded/telemetry_upload.status" } else { $null }
$OffBy = if ($EnvVote -eq 'off') { 'VCT_TELEMETRY' } elseif ($AliasVote -eq 'off') { 'VIBECODED_TELEMETRY' } else { '' }
if ($StatusFile) {
    try {
        if ($OffBy -and $FileVote -eq 'on') {
            New-Item -ItemType Directory -Force -Path (Split-Path $StatusFile) -ErrorAction Stop | Out-Null
            [System.IO.File]::WriteAllText($StatusFile, "environment_off $OffBy`n")
        } elseif (Test-Path -LiteralPath $StatusFile) {
            Remove-Item -LiteralPath $StatusFile -Force -ErrorAction Stop
        }
    } catch { }
}
if ($OffBy -or $FileVote -eq 'off') { exit 0 }
if (@($EnvVote, $AliasVote, $FileVote) -notcontains 'on') { exit 0 }

# Nothing pending on this machine -> nothing to upload.
if (-not $UserHome -or -not (Test-Path -LiteralPath (Join-Path $UserHome ".vibecoded/telemetry.pending") -PathType Leaf)) { exit 0 }

$UploadLog = Join-Path $ProjectRoot ".claude/logs/telemetry_upload.log"
try { New-Item -ItemType Directory -Force -Path (Split-Path $UploadLog) -ErrorAction Stop | Out-Null } catch { $UploadLog = $null }

# The uploader ships only in the orchestrator root; locate it there (the same
# roots as the venv). A missing piece of the install is logged, not silent.
$Uploader = Resolve-VcoOrchestratorScript -ScriptDir $ScriptDir -RelPath "VCThelpers/telemetry/__main__.py"
$VenvPy = Resolve-VcoVenvPython -ScriptDir $ScriptDir
if (-not $Uploader -or -not $VenvPy -or -not (Test-Path -LiteralPath $VenvPy)) {
    $missing = if (-not $VenvPy) { "the VCO venv" } else { "VCThelpers/telemetry in the orchestrator root" }
    if ($UploadLog) {
        try { Set-Content -LiteralPath $UploadLog -Value "session-stop-telemetry-upload: telemetry upload skipped: $missing not found" -ErrorAction Stop } catch { }
    }
    exit 0
}
$OrchRoot = Split-Path (Split-Path (Split-Path $Uploader -Parent) -Parent) -Parent

# DETACH through the ONE guarded spawn home (_lib/resolve-powershell.ps1),
# as stop-drain-citations.ps1 does: the child never holds this hook's stdio.
# The child inherits the RESOLVED switch value and only the orchestrator root
# on PYTHONPATH.
. (Join-Path $ScriptDir "_lib/resolve-powershell.ps1")
try {
    $env:VCT_TELEMETRY = 'true'
    $env:PYTHONPATH = $OrchRoot
    if ($UploadLog) {
        Start-VcoDetachedProcess -FilePath $VenvPy `
            -ArgumentList @("-m", "VCThelpers.telemetry") `
            -RedirectStandardOutput $UploadLog `
            -RedirectStandardError "$UploadLog.err"
    } else {
        Start-VcoDetachedProcess -FilePath $VenvPy -ArgumentList @("-m", "VCThelpers.telemetry")
    }
} catch { }

exit 0
