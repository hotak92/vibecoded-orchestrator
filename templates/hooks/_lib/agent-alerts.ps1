# _lib/agent-alerts.ps1 - v0.2.102 W6-C2 fix round (review R4c-2/R4c-3).
#
# File one alert a SUBAGENT hit, for delivery to its PARENT
# (agent-alerts-deliver). The path, the row format and the append/claim
# locking live in ONE place, vco_lib/agent_alerts.py; this helper only hands
# it the row's inputs as JSON on stdin (`python -m vco_lib.agent_alerts
# append`). Hooks used to hand-build the row and Add-Content it, racing a
# delivery's claim of the same file.
#
# Add-VcoAgentAlert -ScriptDir -ProjectRoot -SessionId -AgentId -AgentType
#                   -Kind -Message [-File]
#   Returns $true when filed (or nothing to file: no agent id), $false when
#   the alert could NOT be filed. Never silent on failure: an unresolvable
#   VCO venv is a BROKEN install and is said so on stderr; callers add their
#   own louder channel.
#
# Send-VcoAgentAlertsPayload -ScriptDir -ProjectRoot -Command -Payload
#   (v0.2.113) hands the hook payload to that subcommand (stopped | finished):
#   the record of a subagent that died on a provider error
#   (vco_lib/agent_stopped.py). $false and a stderr line when it could not.
#
# Dot-sourced, never executed. MUST MATCH _lib/agent-alerts.sh.

# The VCO venv python, or $null when it is not resolvable.
function Get-VcoAgentAlertsPython {
    param([string]$ScriptDir)
    if (-not (Get-Command Resolve-VcoVenvPython -ErrorAction SilentlyContinue)) {
        $venvLib = Join-Path $ScriptDir "_lib/resolve-vco-venv.ps1"
        if (Test-Path -LiteralPath $venvLib) { . $venvLib }
    }
    $venvPy = $null
    if (Get-Command Resolve-VcoVenvPython -ErrorAction SilentlyContinue) {
        $venvPy = Resolve-VcoVenvPython -ScriptDir $ScriptDir
    }
    if ($venvPy -and (Test-Path -LiteralPath $venvPy)) { return $venvPy }
    return $null
}

# ASCII-only on the pipe: Windows PowerShell 5.1 encodes a native pipe with
# $OutputEncoding (ASCII), which would mangle a non-ASCII path. Outside a JSON
# string there is no non-ASCII character, so the escape is always valid JSON.
function ConvertTo-VcoAsciiJson {
    param([string]$Json)
    return [regex]::Replace($Json, '[^\x00-\x7F]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
}

function Send-VcoAgentAlertsPayload {
    param([string]$ScriptDir, [string]$ProjectRoot, [string]$Command, [string]$Payload)
    $venvPy = Get-VcoAgentAlertsPython -ScriptDir $ScriptDir
    if (-not $venvPy) {
        [Console]::Error.WriteLine("agent-alerts: VCO venv not resolvable - a stopped subagent's record was NOT updated ($Command; broken VCO install, repair it with the orchestrator update)")
        return $false
    }
    try {
        (ConvertTo-VcoAsciiJson $Payload) | & $venvPy -m vco_lib.agent_alerts $Command --project-root $ProjectRoot | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        [Console]::Error.WriteLine("agent-alerts: $Command failed: $($_.Exception.Message)")
        return $false
    }
}

function Add-VcoAgentAlert {
    param(
        [string]$ScriptDir,
        [string]$ProjectRoot,
        [string]$SessionId,
        [string]$AgentId,
        [string]$AgentType,
        [string]$Kind,
        [string]$Message,
        [string]$File = ""
    )
    if (-not $AgentId) { return $true }
    $venvPy = Get-VcoAgentAlertsPython -ScriptDir $ScriptDir
    if (-not $venvPy) {
        [Console]::Error.WriteLine("agent-alerts: VCO venv not resolvable - this subagent alert was NOT filed for the parent (broken VCO install; repair it with the orchestrator update): $Message")
        return $false
    }
    $row = [ordered]@{
        session_id = $SessionId
        agent_id   = $AgentId
        agent_type = $AgentType
        kind       = $Kind
        message    = $Message
    }
    if ($File) { $row["file"] = $File }
    $json = ConvertTo-VcoAsciiJson ($row | ConvertTo-Json -Compress -Depth 4)
    try {
        $json | & $venvPy -m vco_lib.agent_alerts append --project-root $ProjectRoot
        if ($LASTEXITCODE -ne 0) { throw "exit $LASTEXITCODE" }
    } catch {
        [Console]::Error.WriteLine("agent-alerts: filing this subagent alert for the parent FAILED: $Message")
        return $false
    }
    return $true
}
