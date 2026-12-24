# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# PowerShell wrapper for detect_workflow_needs.py (Windows sibling).
# PS 5.1 compatible. Pure-stdlib Python — no venv required.

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Target = Join-Path $ScriptDir "detect_workflow_needs.py"

if (-not (Test-Path $Target)) {
    Write-Error "detect_workflow_needs.py not found next to this wrapper ($ScriptDir)"
    exit 1
}

# The hooks' interpreter lookup: the VCO venv, else a REAL Python on PATH
# (never the Microsoft Store stub a bare `python` starts on Windows).
. (Join-Path $ScriptDir "../hooks/_lib/find-python.ps1")
if (-not $PY) {
    Write-Error "No Python interpreter found"
    exit 1
}

& $PY $Target @args
exit $LASTEXITCODE
