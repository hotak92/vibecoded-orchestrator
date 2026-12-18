# Run a command under VCO's machine-wide RAM-sized job slots and memory cap.
# Usage: <project>/.claude/scripts/vco-heavy-run.ps1 <cap> <command...>   (cap with a unit: 512M, 4G, 8G)
# All policy lives in vco_lib/heavy_run.py. This wrapper only resolves VCO's venv.
# PARITY: the bash vco-heavy-run must keep the same import gate and forwarding.

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Resolve-Path (Join-Path $ScriptDir "..\..")
$LadderImport = "import vco_lib"

$LadderLib = Join-Path $ScriptDir "vct_venv_ladder.ps1"
if (-not (Test-Path $LadderLib)) {
    [Console]::Error.WriteLine("vco-heavy-run: ERROR - missing $LadderLib")
    [Console]::Error.WriteLine("vco-heavy-run: (broken install - re-run the orchestrator install)")
    [Console]::Error.WriteLine("$([char]0x26A0)$([char]0xFE0F)  vco-heavy-run did NOT run (exit 1): its shared venv ladder is missing. See the lines above.")
    exit 1
}
. $LadderLib

$VenvPython = Resolve-VctLadderPython -ScriptDir $ScriptDir `
    -ProjectRoot $ProjectRoot -ImportProbe $LadderImport
if (-not $VenvPython) {
    Write-VctLadderRefusal -Tool "vco-heavy-run" -ImportProbe $LadderImport `
        -ScriptDir $ScriptDir -ProjectRoot $ProjectRoot
    Write-VctLadderRefusalSummary -Tool "vco-heavy-run" -ExitCode 1
    exit 1
}

& $VenvPython -m vco_lib.heavy_run @args
exit $LASTEXITCODE
