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
#      switch. Checked HERE, before any Python starts: the process env wins
#      (an explicit value, on or off), else the VCT_TELEMETRY line of the
#      orchestrator's .env, which install.py writes and the launcher /
#      `vct-cli telemetry on|off` change (vco_lib.telemetry_switch). Only true/1/yes/on
#      (any case) is on -- the same rule as uploader._disabled(), which
#      checks it again: the resolved value is handed to the child.
#   2. Per-category consent in ~/.vibecoded/config.json (rl_data: the
#      launcher's upload toggle). Checked when an event is QUEUED, and again
#      by the uploader, which deletes a withdrawn category's events unsent.
#
# Nearly free for everyone who did not opt in: switch 1 off -> exit 0 with no
# interpreter started; no queue file -> the same. Always exit 0; the upload
# runs detached and bounds itself (uploader.MAX_RUN_SECONDS, single-flight).
# Its output goes to .claude/logs/telemetry_upload.log (+ .err: Start-Process
# cannot send both streams to one file). MUST MATCH the .sh sibling.

# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }

. "$PSScriptRoot/_lib/stderr-cap.ps1"

$ScriptDir = $PSScriptRoot
$ProjectRoot = if ($env:CLAUDE_PROJECT_DIR) {
    $env:CLAUDE_PROJECT_DIR
} else {
    (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
}

. (Join-Path $ScriptDir "_lib/resolve-vco-venv.ps1")

# Switch 1: the process env first (VCT_TELEMETRY, else the alias -- an empty
# value counts as unset, as in uploader._disabled()) ...
$Telemetry = if ($env:VCT_TELEMETRY) { $env:VCT_TELEMETRY } elseif ($env:VIBECODED_TELEMETRY) { $env:VIBECODED_TELEMETRY } else { "" }
if (-not $Telemetry) {
    # ... else the orchestrator's .env. The rule is the resolver's,
    # `vco_lib.telemetry_switch.resolve` (its line rule
    # `vco_lib.envfile.env_value(..., last_wins=True)`): an optional `export `
    # prefix, blanks around the key, LAST match wins, one matching pair of
    # quotes stripped. Locked to it, and to the .sh, by the shared case table
    # tests/fixtures/telemetry_master_switch_cases.json.
    # -cmatch: the key is case-sensitive, as grep is in the .sh.
    # MUST MATCH session-stop-telemetry-upload.sh.
    $EnvFile = Resolve-VcoOrchestratorScript -ScriptDir $ScriptDir -RelPath ".env"
    if ($EnvFile) {
        try {
            foreach ($line in (Get-Content -LiteralPath $EnvFile -ErrorAction Stop)) {
                if ($line -cmatch '^\s*(?:export \s*)?VCT_TELEMETRY\s*=(.*)$') {
                    $v = $Matches[1].Trim()
                    if ($v.Length -ge 2 -and $v[0] -eq $v[$v.Length - 1] -and ($v[0] -eq '"' -or $v[0] -eq "'")) {
                        $v = $v.Substring(1, $v.Length - 2)
                    }
                    # No `break`: a later assignment overrides (last wins).
                    $Telemetry = $v
                }
            }
        } catch { }
    }
}
$Telemetry = ($Telemetry -replace '\s', '').ToLowerInvariant()
if (@('true', '1', 'yes', 'on') -notcontains $Telemetry) { exit 0 }

# Nothing was ever queued on this machine -> nothing to upload.
# Get-VcoMetricsUserHome mirrors pathlib.Path.home(), which the queue uses.
. (Join-Path $ScriptDir "_lib/metrics-dir.ps1")
$UserHome = Get-VcoMetricsUserHome
if (-not $UserHome -or -not (Test-Path -LiteralPath (Join-Path $UserHome ".vibecoded/telemetry.db") -PathType Leaf)) { exit 0 }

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
# as stop-drain-citations.ps1 does. The child inherits the RESOLVED switch
# value and only the orchestrator root on PYTHONPATH.
. (Join-Path $ScriptDir "_lib/resolve-powershell.ps1")
try {
    $env:VCT_TELEMETRY = $Telemetry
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
