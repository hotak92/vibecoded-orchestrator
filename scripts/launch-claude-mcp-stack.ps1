#!/usr/bin/env pwsh
# launch-claude-mcp-stack.ps1 — boot-safe compose-up for the Claude MCP stack.
#
# Windows sibling of scripts/launch-claude-mcp-stack.sh (v0.2.9 Bug J +
# PR-12 Bug A/B + PR-22 PR-32 v0.2.10/.11/.12 fixes).
#
# v0.2.14 Bug #2 (2026-05-17): cross-OS wrapper materialization. Before
# this file shipped, Windows installs hit two failure modes:
#
#   1. launcher/src-tauri/src/commands/lifecycle.rs::find_stack_wrapper
#      probes for launch-claude-mcp-stack.ps1 on Windows. The file did
#      not exist, so the launcher silently fell back to direct compose
#      calls — losing the CDI-wait, runtime resolution, daemon-access
#      checks, and override-file logic that the .sh wrapper provides.
#
#   2. templates/windows/claude-mcp-containers.task.xml.template invoked
#      `bash scripts/launch-claude-mcp-stack.sh` via cmd.exe. This
#      required Git Bash or WSL on PATH; install-time logged a soft
#      warning when neither was present, but the Scheduled Task itself
#      then failed silently on every logon.
#
# This file ports the bash wrapper's logic to PowerShell 5.1+ (cross-
# compatible with PowerShell Core 7+). Functional parity matrix:
#
#   bash function              | this file
#   ---------------------------|------------------------------------------
#   log()                      | Write-StackLog
#   resolve_runtime_file()     | Resolve-RuntimeFile
#   _runtime_usable()          | Test-RuntimeUsable
#   _bounded()                 | Invoke-WithTimeout
#   detect_runtime()           | Find-Runtime
#   has_nvidia()               | Test-HasNvidia
#   wait_for_cdi()             | Wait-ForCdi (Windows: no-op; see note)
#   overlay_exists()           | Test-OverlayExists
#   pick_compose_invocation()  | Get-ComposeInvocation
#   is_stack_dir()             | Test-StackDir
#   own_stack_dir()            | Get-OwnStackDir
#   resolve_working_dir()      | Resolve-WorkingDir
#   reconcile_record()         | Invoke-RecordReconcile
#   record_boot_refusal()      | Register-BootRefusal
#   augment_tool_path()        | Update-ToolPath
#   main()                     | Invoke-Main
#
# GPU on Windows: Docker Desktop and Podman both run via WSL2; GPU
# passthrough requires the host-side NVIDIA-WSL2 driver and Docker
# Desktop >= 4.16. The bash wrapper's nvidia-smi + /var/run/cdi/nvidia.yaml
# probes are Linux-host-only. This file's Test-HasNvidia returns $false
# on Windows by default (the WSL distro is where compose actually runs,
# not the Windows host) — the user falls through to CPU-only compose,
# which is the safe default. A future revision could shell into WSL2
# to probe; out of scope for v0.2.14.
#
# Exit codes (mirror the bash wrapper):
#   0   success
#   2   FATAL: working directory does not exist / cd failed
#   3   FATAL: no container runtime found, or the pinned one is refused —
#       recorded as `container_runtime_unusable` in the own clone's
#       UPDATE_DEFERRED ledger (R8 G6)
#   4   FATAL: pick_compose_invocation rejected runtime/gpu combo
#   5   FATAL: a vco_lib step (plan / provider / guard / compose-args)
#       could not run — nothing composed
#   6   the data-identity guard refused a service (nothing removed; the
#       cleared ones were composed)
#   *   compose's own exit code is propagated as-is — 125 included
#       (v0.2.100 L2-F08: mapping it to 0 let callers book a failed heal
#       as success)
#
# Soft-fail discipline: every non-fatal failure path logs + falls
# through to a graceful default (mirrors `set +e` semantics in bash).
#
# Compat: targets Windows PowerShell 5.1 (shipped in every Win10+) AND
# PowerShell Core 7+. No PS Core-only cmdlets, no PS 6+ syntax. Uses
# full cmdlet names (no aliases) for readability.

# Set strict mode for safety. v3 (not Latest) so PS 5.1 doesn't reject
# uninitialized-variable references inside string expansion — there are
# legitimate cases (e.g. `$env:VCT_FOO` reads) where the variable may
# not exist. We catch those via Test-Path / null comparisons.
Set-StrictMode -Version 3.0

# Soft-fail by default (mirrors `set +u` in bash sense and `set +e`).
# Individual probe calls override this locally with try/catch.
$ErrorActionPreference = 'Continue'

# ---------------------------------------------------------------------------
# Configuration. Override via env if you need to:
#   - VCT_STACK_WORKING_DIR   — directory containing compose.yaml
#   - VCT_STACK_LOG_FILE      — log path (default: $env:TEMP\claude-mcp-containers.log)
#   - VCT_STACK_CDI_TIMEOUT   — seconds to wait for CDI yaml (default: 30,
#                                 unused on Windows where CDI is WSL-internal)
#   - VCT_STACK_RUNTIME_FILE  — explicit runtime.txt path. When set, wins
#                                 over candidate-path search.
#   - VCT_ORCHESTRATOR_ROOT   — orchestrator install root (used as one of
#                                 the runtime.txt candidate-path roots).
#   - VCT_STACK_GPU_OVERLAY   — overlay filename for podman path
#                                 (default: infrastructure/podman-compose.gpu.yml)
#   - VCT_STACK_GPU_OVERLAY_DOCKER — overlay for docker path
#                                 (default: infrastructure/docker-compose.gpu.yml)
#   - VCT_STACK_COMPOSE_OVERRIDE  — user-machine compose override
#                                 (default: compose.override.yaml). Resolved
#                                 relative to VCT_STACK_WORKING_DIR; auto-
#                                 applied iff the file exists and is non-empty.
#   - VCT_CONTAINER_RUNTIME   — explicit runtime preference (docker|podman),
#                                 highest-priority override above runtime.txt.
# ---------------------------------------------------------------------------

function Get-EnvOrDefault {
    param(
        [Parameter(Mandatory=$true)][string] $Name,
        [Parameter(Mandatory=$true)][string] $Default
    )
    $value = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrEmpty($value)) { return $Default }
    return $value
}

# Default working dir: portable fallback. Prefer VCT_ORCHESTRATOR_ROOT
# (set by the launcher / install.py); otherwise derive from this script's
# location (this script lives in <orchestrator>/scripts/, so the parent
# is the orchestrator root). The systemd unit / Task XML always sets
# VCT_STACK_WORKING_DIR explicitly so this default rarely fires.
if ($env:VCT_ORCHESTRATOR_ROOT) {
    $script:DefaultStackRoot = $env:VCT_ORCHESTRATOR_ROOT
} elseif ($PSScriptRoot) {
    $script:DefaultStackRoot = Split-Path -Parent $PSScriptRoot
} elseif ($MyInvocation.MyCommand.Path) {
    $script:DefaultStackRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
} else {
    $script:DefaultStackRoot = $env:USERPROFILE
}
# v0.2.97: the INSTALLER's compose (<root>/infrastructure) is the default when
# it exists — see the bash sibling: composing a VCO-managed service from the
# legacy claude_mcp_servers/ home gives it that project's label (and, for
# Ollama, its differently-named volume).
if (Test-Path -LiteralPath (Join-Path $script:DefaultStackRoot "infrastructure/docker-compose.yml") -PathType Leaf) {
    $script:DefaultWorkingDir = Join-Path $script:DefaultStackRoot "infrastructure"
} else {
    $script:DefaultWorkingDir = Join-Path $script:DefaultStackRoot "claude_mcp_servers"
}
# v0.2.97: remember which file knobs the CALLER set, so Invoke-Main can adapt
# the defaults to the working dir's layout (Update-FileDefaults), and whether
# the caller handed over a service list (VCO_COMPOSE_SERVICES). See the bash
# sibling's header for the whole service-selection contract (plan invariant
# I1: never a bare whole-stack `up -d`; an adopted service is never composed).
$script:ComposeFileSet       = -not [string]::IsNullOrEmpty($env:VCT_STACK_COMPOSE_FILE)
$script:GpuOverlaySet        = -not [string]::IsNullOrEmpty($env:VCT_STACK_GPU_OVERLAY)
$script:GpuOverlayDockerSet  = -not [string]::IsNullOrEmpty($env:VCT_STACK_GPU_OVERLAY_DOCKER)
$script:CallerServicesSet    = Test-Path Env:VCO_COMPOSE_SERVICES
$script:CallerServices       = if ($script:CallerServicesSet) { [string]$env:VCO_COMPOSE_SERVICES } else { '' }
$script:VctStackWorkingDir       = Get-EnvOrDefault 'VCT_STACK_WORKING_DIR' $script:DefaultWorkingDir
$script:VctStackLogFile          = Get-EnvOrDefault 'VCT_STACK_LOG_FILE' (Join-Path $env:TEMP 'claude-mcp-containers.log')
$script:VctStackCdiTimeout       = [int](Get-EnvOrDefault 'VCT_STACK_CDI_TIMEOUT' '30')
$script:VctStackGpuOverlay       = Get-EnvOrDefault 'VCT_STACK_GPU_OVERLAY' 'infrastructure/podman-compose.gpu.yml'
$script:VctStackGpuOverlayDocker = Get-EnvOrDefault 'VCT_STACK_GPU_OVERLAY_DOCKER' 'infrastructure/docker-compose.gpu.yml'
$script:VctStackComposeFile      = Get-EnvOrDefault 'VCT_STACK_COMPOSE_FILE' 'compose.yaml'
$script:VctStackComposeOverride  = Get-EnvOrDefault 'VCT_STACK_COMPOSE_OVERRIDE' 'compose.override.yaml'

# Resolve the directory that contains THIS script — used as one fallback
# root for runtime.txt resolution. $PSScriptRoot is empty when the script
# is dot-sourced from an interactive shell; fall back to $MyInvocation.
$script:VctScriptDir = $PSScriptRoot
if ([string]::IsNullOrEmpty($script:VctScriptDir)) {
    if ($MyInvocation.MyCommand.Path) {
        $script:VctScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
    } else {
        $script:VctScriptDir = ''
    }
}

# The clone this wrapper belongs to — the install it serves (R8 G5): its
# runtime.txt is THE record, its infrastructure/ the fallback compose home, its
# ledger where an exit 3 is recorded (G6). Mirrors bash _VCT_OWN_ROOT.
$script:VctOwnRoot = ''
if ($script:VctScriptDir) {
    try { $script:VctOwnRoot = [System.IO.Path]::GetFullPath((Join-Path $script:VctScriptDir '..')).TrimEnd('\', '/') } catch { $script:VctOwnRoot = '' }
}
$script:StackPy = $null
$script:RuntimePinRefusalReason = ''

# Test flag — when set, suppress Invoke-Main when the script is dot-sourced
# AND not invoked directly. Mirrors `if [ "${BASH_SOURCE[0]}" = "${0}" ]`.
$script:VctScriptInvokedDirectly = $false

# ---------------------------------------------------------------------------
# Write-StackLog :: append a timestamped line to the log file. Best-effort;
# never errors. Mirrors bash log().
#
# Output also goes to stderr (Write-Host on the Error stream) so the
# Scheduled Task captures it in the Last Run details and Get-WinEvent
# Microsoft-Windows-TaskScheduler/Operational picks it up.
# ---------------------------------------------------------------------------
function Write-StackLog {
    param([Parameter(Mandatory=$true, ValueFromRemainingArguments=$true)][string[]] $Message)
    $ts = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $line = "$ts [launch-claude-mcp-stack] $($Message -join ' ')"
    # Best-effort file write; suppress all errors (matches bash `|| true`).
    try {
        $logDir = Split-Path -Parent $script:VctStackLogFile
        if ($logDir -and -not (Test-Path -LiteralPath $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force -ErrorAction SilentlyContinue | Out-Null
        }
        Add-Content -LiteralPath $script:VctStackLogFile -Value $line -ErrorAction SilentlyContinue
    } catch {
        # Swallow — log is best-effort.
    }
    # Always emit to host stream so callers see it even when the log file
    # is unwritable. Use Write-Information for cleanliness on PS Core, but
    # fall back to Write-Output for PS 5.1.
    [Console]::Out.WriteLine($line)
}

# ---------------------------------------------------------------------------
# Test-CommandExists :: PowerShell equivalent of `command -v <cmd>`.
# Returns $true iff the named command resolves to an executable on PATH.
# ---------------------------------------------------------------------------
function Test-CommandExists {
    param([Parameter(Mandatory=$true)][string] $Name)
    $cmd = Get-Command -Name $Name -ErrorAction SilentlyContinue
    return $null -ne $cmd
}

# Resolve-Program :: the full path PATH names for a program, else the name.
# A process started by its bare name is looked for in System32 first, so
# another docker.exe there ran instead of the one Test-CommandExists saw.
function Resolve-Program {
    param([Parameter(Mandatory=$true)][string] $Name)
    $app = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($app) { return $app.Source }
    return $Name
}

# ---------------------------------------------------------------------------
# Invoke-WithTimeout :: run a script block and kill it after $TimeoutSec.
# Returns the script block's stdout (collected as string) and the exit
# code via the $ExitCode parameter (by reference). Mirrors `timeout 5 cmd`.
#
# We use Start-Process + WaitForExit instead of jobs because jobs add
# ~500ms per-invocation overhead in PS 5.1 (significant when probing
# multiple runtimes back-to-back).
# ---------------------------------------------------------------------------
function Invoke-WithTimeout {
    param(
        [Parameter(Mandatory=$true)][string] $Executable,
        [Parameter(Mandatory=$true)][string[]] $ArgumentList,
        [Parameter(Mandatory=$false)][int] $TimeoutSec = 5
    )
    # Returns hashtable @{ ExitCode = N; StdOut = "..."; StdErr = "..."; TimedOut = $bool }
    $result = @{ ExitCode = -1; StdOut = ''; StdErr = ''; TimedOut = $false }
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = Resolve-Program $Executable
        # PS 5.1's ProcessStartInfo does not expose ArgumentList (added
        # in .NET Core 2.1+). We always build the Arguments string by
        # quoting each arg that contains whitespace. This is the lowest
        # common denominator that works on both PS 5.1 and PS Core 7+.
        $quoted = $ArgumentList | ForEach-Object {
            if ($_ -match '\s') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
        }
        $psi.Arguments = ($quoted -join ' ')
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
            try { $proc.Kill() } catch { }
            $result.TimedOut = $true
            return $result
        }
        $result.ExitCode = $proc.ExitCode
        $result.StdOut = $proc.StandardOutput.ReadToEnd()
        $result.StdErr = $proc.StandardError.ReadToEnd()
        return $result
    } catch {
        return $result
    }
}

# ---------------------------------------------------------------------------
# Test-RuntimeUsable :: given a runtime token (lowercase: "docker" or
# "podman"), return $true iff the runtime is actually usable on this host
# (binary exists AND its daemon / WSL backend is reachable).
#
# Mirrors bash _runtime_usable. Detection rules:
#   docker → `docker info` exit 0 AND output contains a "Server:" or
#            "Server Version:" line. The Client section appears even
#            without daemon access; the Server section requires reach.
#   podman → `podman info` exit 0 (rootless / podman-machine includes
#            its own probes; podman info exits non-zero if the storage
#            backend isn't initialized).
#   anything else → not usable.
#
# Both probes carry a 5s timeout — a hung daemon socket must NOT block
# Task Scheduler indefinitely.
# ---------------------------------------------------------------------------
function Test-RuntimeUsable {
    param([Parameter(Mandatory=$true)][string] $Token)
    switch ($Token.ToLowerInvariant()) {
        'docker' {
            if (-not (Test-CommandExists 'docker')) { return $false }
            $result = Invoke-WithTimeout -Executable 'docker' -ArgumentList @('info') -TimeoutSec 5
            if ($result.TimedOut -or $result.ExitCode -ne 0) { return $false }
            # Server: section presence is the daemon-access proxy.
            if ($result.StdOut -match '(?m)^(Server:|Server Version:)') {
                return $true
            }
            return $false
        }
        'podman' {
            if (-not (Test-CommandExists 'podman')) { return $false }
            $result = Invoke-WithTimeout -Executable 'podman' -ArgumentList @('info') -TimeoutSec 5
            if ($result.TimedOut -or $result.ExitCode -ne 0) { return $false }
            return $true
        }
        default { return $false }
    }
}

# ---------------------------------------------------------------------------
# Resolve-RuntimeFile :: returns the path of THE runtime.txt record — the
# runtime.txt pin. Empty string when there is none (unpinned). Mirrors bash
# resolve_runtime_file.
#
# Candidates (first that records podman/docker wins):
#   1. $env:VCT_STACK_RUNTIME_FILE if explicitly set (caller override)
#   2. <own clone>\state\install\runtime.txt — the install this wrapper
#      belongs to and serves (R8 G5), the record Python and Rust read.
# VCT_STACK_WORKING_DIR (a compose dir, possibly a stale Task/unit working
# dir — PR-12 Bug C) and VCT_ORCHESTRATOR_ROOT are NOT candidates: another
# clone's record could pin this install's stack onto empty volumes. A
# differing record there is logged, never used.
#
# A candidate that is missing, empty or names no runtime is skipped. One
# whose runtime is DOWN is NOT skipped: it is the pin, and Find-Runtime
# refuses it (or, for the own clone's record, reconciles it read-only).
# ---------------------------------------------------------------------------
function Get-OwnRuntimeFile {
    if (-not $script:VctOwnRoot) { return '' }
    return (Join-Path (Join-Path (Join-Path $script:VctOwnRoot 'state') 'install') 'runtime.txt')
}

function Read-RuntimeToken {
    param([Parameter(Mandatory=$true)][string] $Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '' }
    try {
        $line = Get-Content -LiteralPath $Path -TotalCount 1 -ErrorAction SilentlyContinue
        if ($null -ne $line) { return ($line.Trim()).ToLowerInvariant() }
    } catch { }
    return ''
}

function Write-ForeignRecordNote {
    param([string] $Used, [string] $Token)
    $orchRoot = [Environment]::GetEnvironmentVariable('VCT_ORCHESTRATOR_ROOT')
    if ([string]::IsNullOrEmpty($orchRoot)) { return }
    $foreign = Join-Path (Join-Path (Join-Path $orchRoot 'state') 'install') 'runtime.txt'
    if ($foreign -eq $Used) { return }
    $ftok = Read-RuntimeToken -Path $foreign
    if (($ftok -eq 'podman' -or $ftok -eq 'docker') -and $ftok -ne $Token) {
        Write-StackLog "note: $foreign records $ftok, but this wrapper serves the install whose record is $Used ($Token) - ignoring the other clone's record"
    }
}

function Resolve-RuntimeFile {
    $candidates = New-Object System.Collections.Generic.List[string]
    $explicit = [Environment]::GetEnvironmentVariable('VCT_STACK_RUNTIME_FILE')
    if (-not [string]::IsNullOrEmpty($explicit)) {
        [void] $candidates.Add($explicit)
    }
    $own = Get-OwnRuntimeFile
    if ($own) { [void] $candidates.Add($own) }

    $seen = ''
    foreach ($cand in $candidates) {
        # De-dup adjacent identical candidates (common when env vars
        # collapse to the same path on default installs).
        if ($cand -eq $seen) { continue }
        $seen = $cand
        if (-not (Test-Path -LiteralPath $cand -PathType Leaf)) { continue }
        $token = ''
        try {
            $line = Get-Content -LiteralPath $cand -TotalCount 1 -ErrorAction SilentlyContinue
            if ($null -ne $line) {
                $token = ($line.Trim()).ToLowerInvariant()
            }
        } catch {
            continue
        }
        if ($token -eq 'podman' -or $token -eq 'docker') {
            Write-ForeignRecordNote -Used $cand -Token $token
            return $cand
        }
        if (-not [string]::IsNullOrEmpty($token)) {
            Write-StackLog "runtime.txt at $cand names '$token', not podman or docker — ignoring it"
        }
    }
    return ''
}

# ---------------------------------------------------------------------------
# Write-RuntimePinRefusal :: THE one line for a pinned runtime that cannot be
# used — naming the pin's source and the fix. MUST MATCH bash refuse_pin.
# ---------------------------------------------------------------------------
function Write-RuntimePinRefusal {
    param(
        [Parameter(Mandatory=$true)][string] $Pinned,
        [Parameter(Mandatory=$true)][string] $Source,
        [Parameter(Mandatory=$true)][string] $Why
    )
    $other = if ($Pinned -eq 'docker') { 'podman' } else { 'docker' }
    $change = if ($Source -eq 'VCT_CONTAINER_RUNTIME') {
        "unset VCT_CONTAINER_RUNTIME (or set it to $other) if the data is not in $Pinned"
    } else {
        "set VCT_CONTAINER_RUNTIME=$other if the data is not in $Pinned (the install recorded $Pinned in $Source)"
    }
    $script:RuntimePinRefusalReason = "the container runtime is pinned to $Pinned by $Source, but $Why — starting nothing (the stack's data is in $Pinned's volumes; $other would start it on empty ones). Fix: start $Pinned, or $change."
    Write-StackLog "FATAL: $($script:RuntimePinRefusalReason)"
}

# ---------------------------------------------------------------------------
# Get-StackPython :: the interpreter Invoke-Main resolved, else resolve one.
# Invoke-RecordReconcile :: the READ-ONLY form of install.py's runtime-record
# reconcile (python -m vco_lib.runtime_reconcile boot — the one home of the
# decision; this wrapper never rewrites state). Returns the runtime to use for
# THIS boot when VCO's own record is stale, else ''. Mirrors bash
# reconcile_record.
# Register-BootRefusal :: R8 G6 — records the exit 3 in the own clone's
# ledger through the one Python emitter. Best effort. Mirrors bash
# record_boot_refusal.
# ---------------------------------------------------------------------------
function Get-StackPython {
    if ($script:StackPy) { return $script:StackPy }
    return (Resolve-StackPython)
}

# ---------------------------------------------------------------------------
# Update-ToolPath :: R9 H1(b)/H5 — mirrors bash augment_tool_path. A boot
# task's PATH may lack the directory podman/docker (or a compose front-end)
# is installed in; the ONE table (vco_lib/tool_search_dirs.toml, through
# `python -m vco_lib.tool_search_dirs search-path`) names where to look, and
# the directory of every tool found outside PATH is added per the table's
# placement (Windows' entries are all appended after PATH). PATH itself is kept
# as it is. Soft: no answer leaves PATH as it is.
# ---------------------------------------------------------------------------
function Update-ToolPath {
    $py = Get-StackPython
    if (-not $py) { return }
    try {
        $run = Invoke-StackPy -Python $py -Arguments @('vco_lib.tool_search_dirs', 'search-path')
    } catch { return }
    if ($run.Rc -ne 0) { return }
    $p = ([string]$run.Stdout).Trim()
    if ($p -and $p -ne $env:PATH) {
        $env:PATH = $p
        Write-StackLog "container runtime tools found outside this task's PATH; PATH is now: $p"
    }
}

function Invoke-RecordReconcile {
    $py = Get-StackPython
    if (-not $py -or -not $script:VctOwnRoot) { return '' }
    try {
        $run = Invoke-StackPy -Python $py -Arguments @('vco_lib.runtime_reconcile', 'boot', '--root', $script:VctOwnRoot, '--json')
        if ($run.Rc -ne 0) { return '' }
        $res = $run.Stdout | ConvertFrom-Json
    } catch { return '' }
    if ($res.outcome -eq 'rewritten' -and $res.runtime) {
        Write-StackLog $res.detail
        return [string]$res.runtime
    }
    return ''
}

# R9 H7: the Python emitter bounds its own wait for the ledger lock an
# in-flight update may hold (BOOT_LEDGER_LOCK_TIMEOUT_S, non-blocking
# retries, then it skips with a log line), so this never stalls boot.
function Register-BootRefusal {
    param([string] $Reason)
    $py = Get-StackPython
    if (-not $py -or -not $script:VctOwnRoot) { return }
    try {
        [void](Invoke-StackPy -Python $py -Arguments @('vco_lib.runtime_reconcile', 'record-boot-refusal', '--root', $script:VctOwnRoot, '--reason', $Reason))
    } catch { }
}

# ---------------------------------------------------------------------------
# Find-Runtime :: returns one of "docker", "podman-compose", "podman compose"
# or "". Mirrors bash detect_runtime.
#
# THE pin rule (vco_lib.containers.runtime_pin, v0.2.97):
#   1. VCT_CONTAINER_RUNTIME=podman|docker is a PIN ("auto"/unset: none).
#   2. Else the first runtime.txt Resolve-RuntimeFile finds is a PIN.
#   A pinned runtime is the ONLY candidate. When it is not usable (binary
#   missing, daemon / machine down, or podman without a compose front-end)
#   Write-RuntimePinRefusal logs one line, $script:RuntimePinRefused is set
#   and '' is returned: starting the stack under the OTHER runtime would
#   create its containers on that runtime's empty volumes next to the real
#   data (plan invariants I1/I2). Supersedes PR-12 Bug B's fall-through.
#   3. Unpinned: podman first (preferred default — no group-perm gotcha on
#      Windows since podman-machine runs in WSL2 with the user's own
#      subordinate uids), then docker.
#   4. '' (no usable runtime).
# ---------------------------------------------------------------------------
$script:RuntimePinRefused = $false
function Get-PodmanComposeForm {
    if (Test-CommandExists 'podman-compose') { return 'podman-compose' }
    $help = Invoke-WithTimeout -Executable 'podman' -ArgumentList @('compose','--help') -TimeoutSec 3
    if (-not $help.TimedOut -and $help.ExitCode -eq 0) { return 'podman compose' }
    return ''
}

function Find-Runtime {
    $script:RuntimePinRefused = $false
    $pin = ''
    $pinSource = ''
    $envPref = [Environment]::GetEnvironmentVariable('VCT_CONTAINER_RUNTIME')
    if (-not [string]::IsNullOrEmpty($envPref)) {
        $envPref = $envPref.Trim().ToLowerInvariant()
        if ($envPref -eq 'podman' -or $envPref -eq 'docker') {
            $pin = $envPref
            $pinSource = 'VCT_CONTAINER_RUNTIME'
        } elseif ($envPref -ne '' -and $envPref -ne 'auto') {
            Write-StackLog "VCT_CONTAINER_RUNTIME='$envPref' is not a recognized runtime token; ignoring"
        }
    }
    if (-not $pin) {
        $runtimeFile = Resolve-RuntimeFile
        if (-not [string]::IsNullOrEmpty($runtimeFile)) {
            $pin = Read-RuntimeToken -Path $runtimeFile
            $pinSource = $runtimeFile
        }
    }

    # R8 G5: VCO's OWN record (never VCT_CONTAINER_RUNTIME, never an explicit
    # VCT_STACK_RUNTIME_FILE) is reconciled read-only when its runtime is not
    # usable, so a stale record does not strand the stack at boot.
    $ownFile = Get-OwnRuntimeFile
    if ($pin -and $ownFile -and $pinSource -eq $ownFile -and -not (Test-RuntimeUsable -Token $pin)) {
        $reconciled = Invoke-RecordReconcile
        if ($reconciled -and $reconciled -ne $pin) {
            $pin = $reconciled
            $pinSource = "$pinSource (stale; reconciled to $reconciled for this boot)"
        }
    }

    if ($pin) {
        if (-not (Test-RuntimeUsable -Token $pin)) {
            Write-RuntimePinRefusal -Pinned $pin -Source $pinSource -Why "$pin is not usable (not installed, or ``$pin info`` fails: daemon / machine not running)"
            $script:RuntimePinRefused = $true
            return ''
        }
        if ($pin -eq 'docker') { return 'docker' }
        $form = Get-PodmanComposeForm
        if ($form) { return $form }
        Write-RuntimePinRefusal -Pinned 'podman' -Source $pinSource -Why "neither podman-compose nor ``podman compose`` is available"
        $script:RuntimePinRefused = $true
        return ''
    }

    # Unpinned: podman first — preferred default.
    if (Test-RuntimeUsable -Token 'podman') {
        $form = Get-PodmanComposeForm
        if ($form) { return $form }
        Write-StackLog "podman daemon is reachable but neither 'podman-compose' nor 'podman compose' is available — falling through to docker"
    }

    # Then docker.
    if (Test-RuntimeUsable -Token 'docker') {
        return 'docker'
    }

    # No usable runtime.
    return ''
}

# ---------------------------------------------------------------------------
# Test-HasNvidia :: return $true iff nvidia-smi reports at least one GPU
# on the Windows HOST. Note: this is the host-side probe — the WSL2 distro
# where containers actually run has its own nvidia-smi exposed via the
# NVIDIA-WSL2 driver, but we don't probe inside WSL from here (that would
# require knowing the distro name + invoking `wsl.exe -d <distro> ...`,
# both of which can vary per-machine).
#
# Pragmatic Windows policy: default to $false (CPU-only compose) unless
# nvidia-smi is on the Windows PATH AND reports a GPU. This matches what
# the bash wrapper would do on a non-Linux host (its uname check falls
# through to CPU-mode).
# ---------------------------------------------------------------------------
function Test-HasNvidia {
    if (-not (Test-CommandExists 'nvidia-smi')) { return $false }
    $result = Invoke-WithTimeout -Executable 'nvidia-smi' -ArgumentList @('-L') -TimeoutSec 2
    if ($result.TimedOut -or $result.ExitCode -ne 0) { return $false }
    if ($result.StdOut -match '(?m)^GPU \d+:') { return $true }
    return $false
}

# ---------------------------------------------------------------------------
# Wait-ForCdi :: on Linux, polls /var/run/cdi/nvidia.yaml. On Windows,
# CDI is internal to the WSL2 distro — there is no Windows-host CDI
# file to poll. We treat this as immediately-ready (return $true) when
# Test-HasNvidia was true; the actual CDI handoff happens inside WSL
# before the container starts, and Docker Desktop's GPU runtime hook
# handles its own readiness check. Mirrors the bash wrapper's
# "docker runtime: skipping CDI wait" branch.
# ---------------------------------------------------------------------------
function Wait-ForCdi {
    # Windows-host CDI does not exist. The bash wrapper's loop polls
    # /var/run/cdi/nvidia.yaml; the analogous file would live inside the
    # WSL2 distro at the same path. We don't reach into WSL here — the
    # container runtime (Docker Desktop / podman-machine) handles its
    # own CDI readiness when it boots its WSL distro at host login.
    return $true
}

# ---------------------------------------------------------------------------
# Test-OverlayExists :: pure helper, returns $true iff the argument is a
# non-empty existing regular file. Mirrors bash overlay_exists.
# ---------------------------------------------------------------------------
function Test-OverlayExists {
    param([Parameter(Mandatory=$false)][string] $Path)
    if ([string]::IsNullOrEmpty($Path)) { return $false }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    try {
        $item = Get-Item -LiteralPath $Path -ErrorAction Stop
        return $item.Length -gt 0
    } catch {
        return $false
    }
}

# ---------------------------------------------------------------------------
# Get-ComposeInvocation :: given (runtime, gpu_mode, [working_dir]),
# return a hashtable with the argv that should be invoked.
#
# Mirrors bash pick_compose_invocation. Output format:
#   @{
#       Command = 'docker' | 'podman-compose' | 'podman' ;
#       Args = @('compose', '-f', 'compose.yaml', ...) ;
#       OverlayMissingWarned = $true|$false ;
#       Ok = $true ;
#       ErrorCode = 0
#   }
# Or on failure:
#   @{ Ok = $false ; ErrorCode = 1|2 }
#
# ErrorCode 1: empty runtime
# ErrorCode 2: unknown runtime token
#
# Side-channel `OverlayMissingWarned` is set when gpu_mode=gpu but the
# overlay file doesn't exist on disk (matches bash's OVERLAY_MISSING_WARNED
# global flag — surfaced as a structured field instead of a script-scoped
# variable so tests can assert on it cleanly).
# ---------------------------------------------------------------------------
function Get-ComposeInvocation {
    param(
        # AllowEmptyString lets the soft-fail branch (`'' -> ErrorCode=1`)
        # below execute when callers pass "" explicitly. Without this
        # attribute, PowerShell's mandatory-param validation rejects the
        # empty string BEFORE the function body runs — non-interactive
        # invocations then receive $null back and `exit $null` collapses
        # to exit 0, masking the soft-fail. The bash sibling has no such
        # quirk because bash treats "" as a present-but-empty positional
        # parameter naturally. v0.2.15 fix.
        [Parameter(Mandatory=$true)][AllowEmptyString()][string] $Runtime,
        [Parameter(Mandatory=$true)][AllowEmptyString()][string] $GpuMode,
        [Parameter(Mandatory=$false)][string] $WorkingDir = '',
        # v0.2.100 (F-W1-14): the label family of the compose engine that
        # will PARSE the overlay (Get-LabelFamily). Empty → the runtime name
        # decides (the historical contract the pick tests pin).
        [Parameter(Mandatory=$false)][string] $Family = ''
    )
    if ([string]::IsNullOrEmpty($WorkingDir)) { $WorkingDir = (Get-Location).Path }

    # Pick the right overlay filename per runtime.
    $overlay = ''
    switch ($Runtime) {
        'docker'           { $overlay = $script:VctStackGpuOverlayDocker }
        'podman-compose'   { $overlay = $script:VctStackGpuOverlay }
        'podman compose'   { $overlay = $script:VctStackGpuOverlay }
        ''                 { return @{ Ok = $false; ErrorCode = 1 } }
        default            { return @{ Ok = $false; ErrorCode = 2 } }
    }
    switch ($Family) {
        'podman' { $overlay = $script:VctStackGpuOverlay }
        'docker' { $overlay = $script:VctStackGpuOverlayDocker }
    }

    # Resolve overlay path against working_dir for existence-check, but
    # emit the path EXACTLY as configured (so log output and the on-disk
    # check share semantics with the bash version).
    $resolvedOverlay = ''
    if (-not [string]::IsNullOrEmpty($overlay)) {
        if ([System.IO.Path]::IsPathRooted($overlay)) {
            $resolvedOverlay = $overlay
        } else {
            $resolvedOverlay = Join-Path $WorkingDir $overlay
        }
    }

    # The "use the overlay flag" decision is the AND of:
    #   - gpu_mode is "gpu"
    #   - an overlay path was configured for this runtime
    #   - that overlay actually exists on disk
    $useOverlay = $false
    $overlayMissingWarned = $false
    if ($GpuMode -eq 'gpu' -and -not [string]::IsNullOrEmpty($overlay)) {
        if (Test-OverlayExists -Path $resolvedOverlay) {
            $useOverlay = $true
        } else {
            $overlayMissingWarned = $true
        }
    }

    # PR-22 (2026-05-16): user-machine compose override. Resolved relative
    # to working_dir when not absolute. Auto-applied iff the file exists
    # and is non-empty.
    $useOverride = $false
    if (-not [string]::IsNullOrEmpty($script:VctStackComposeOverride)) {
        if ([System.IO.Path]::IsPathRooted($script:VctStackComposeOverride)) {
            $resolvedOverride = $script:VctStackComposeOverride
        } else {
            $resolvedOverride = Join-Path $WorkingDir $script:VctStackComposeOverride
        }
        if (Test-Path -LiteralPath $resolvedOverride -PathType Leaf) {
            try {
                $item = Get-Item -LiteralPath $resolvedOverride -ErrorAction Stop
                if ($item.Length -gt 0) { $useOverride = $true }
            } catch { }
        }
    }

    # Build the argv. Order matters:
    #   1. -f compose.yaml          (base)
    #   2. -f <gpu-overlay>         (GPU additions, when applicable)
    #   3. -f <user-override>       (LAST so it wins on conflicts)
    $args = New-Object System.Collections.Generic.List[string]
    $command = ''
    $extraPrefix = @()
    switch ($Runtime) {
        'docker' {
            $command = 'docker'
            $extraPrefix = @('compose')
        }
        'podman-compose' {
            $command = 'podman-compose'
            $extraPrefix = @()
        }
        'podman compose' {
            $command = 'podman'
            $extraPrefix = @('compose')
        }
    }
    foreach ($p in $extraPrefix) { [void] $args.Add($p) }
    [void] $args.Add('-f')
    [void] $args.Add($script:VctStackComposeFile)
    if ($useOverlay) {
        [void] $args.Add('-f')
        [void] $args.Add($overlay)
    }
    if ($useOverride) {
        [void] $args.Add('-f')
        [void] $args.Add($script:VctStackComposeOverride)
    }

    return @{
        Ok                   = $true
        ErrorCode            = 0
        Command              = $command
        Args                 = $args.ToArray()
        OverlayMissingWarned = $overlayMissingWarned
    }
}

# ---------------------------------------------------------------------------
# Format-Invocation :: render the Get-ComposeInvocation hashtable back to
# a space-separated string for log output (mirrors the bash wrapper's
# `log "exec: $argv up -d"` line and the test assertions in
# tests/test_launch_claude_mcp_stack_pick.py which compare against the
# space-joined string form).
# ---------------------------------------------------------------------------
function Format-Invocation {
    param([Parameter(Mandatory=$true)][hashtable] $Invocation)
    if (-not $Invocation.Ok) { return '' }
    # Note: do NOT shell-quote here. Bash's pick_compose_invocation also
    # emits a raw space-joined string; the tests compare against that
    # literal. Quoting would be added by the actual launch (Start-Process
    # / .NET ProcessStartInfo).
    $parts = @($Invocation.Command) + $Invocation.Args
    return ($parts -join ' ')
}

# ---------------------------------------------------------------------------
# Update-FileDefaults :: fit the DEFAULT compose-file / overlay names to the
# working dir's layout (v0.2.97). Mirrors bash adapt_file_defaults: a
# compose.yaml-less dir with docker-compose.yml (infrastructure/) uses that;
# an overlay missing under infrastructure/ but present in the dir itself is
# used from the dir. Caller-set knobs are never touched.
# ---------------------------------------------------------------------------
function Update-FileDefaults {
    param([Parameter(Mandatory=$true)][string] $Dir)
    if (-not $script:ComposeFileSet -and
        -not (Test-Path -LiteralPath (Join-Path $Dir 'compose.yaml') -PathType Leaf) -and
        (Test-Path -LiteralPath (Join-Path $Dir 'docker-compose.yml') -PathType Leaf)) {
        $script:VctStackComposeFile = 'docker-compose.yml'
    }
    if (-not $script:GpuOverlaySet -and
        -not (Test-Path -LiteralPath (Join-Path $Dir $script:VctStackGpuOverlay) -PathType Leaf)) {
        $leaf = Split-Path -Leaf $script:VctStackGpuOverlay
        if (Test-Path -LiteralPath (Join-Path $Dir $leaf) -PathType Leaf) { $script:VctStackGpuOverlay = $leaf }
    }
    if (-not $script:GpuOverlayDockerSet -and
        -not (Test-Path -LiteralPath (Join-Path $Dir $script:VctStackGpuOverlayDocker) -PathType Leaf)) {
        $leaf = Split-Path -Leaf $script:VctStackGpuOverlayDocker
        if (Test-Path -LiteralPath (Join-Path $Dir $leaf) -PathType Leaf) { $script:VctStackGpuOverlayDocker = $leaf }
    }
}

# ---------------------------------------------------------------------------
# Test-StackDir :: $true iff $Dir is a compose home (docker-compose.yml or the
# legacy compose.yaml). Get-OwnStackDir :: THIS wrapper's clone's compose home
# (infrastructure/, else claude_mcp_servers/), or ''. Mirror bash
# is_stack_dir / own_stack_dir.
# ---------------------------------------------------------------------------
function Test-StackDir {
    param([string] $Dir)
    if ([string]::IsNullOrEmpty($Dir) -or -not (Test-Path -LiteralPath $Dir -PathType Container)) { return $false }
    foreach ($f in @('docker-compose.yml', 'compose.yaml', $script:VctStackComposeFile)) {
        if ($f -and (Test-Path -LiteralPath (Join-Path $Dir $f) -PathType Leaf)) { return $true }
    }
    return $false
}

function Get-OwnStackDir {
    if (-not $script:VctOwnRoot) { return '' }
    foreach ($d in @('infrastructure', 'claude_mcp_servers')) {
        $cand = Join-Path $script:VctOwnRoot $d
        if (Test-StackDir -Dir $cand) { return $cand }
    }
    return ''
}

# Resolve-WorkingDir :: R8 G5 — a VCT_STACK_WORKING_DIR that is not a compose
# home (a moved / re-cloned install's old Task/unit working dir — PR-12 Bug C)
# is logged and replaced by THIS wrapper's own clone's, whose compose names the
# same volumes — never an empty stack elsewhere. Mirrors bash
# resolve_working_dir.
function Resolve-WorkingDir {
    if (Test-StackDir -Dir $script:VctStackWorkingDir) { return }
    $ownDir = Get-OwnStackDir
    if ($ownDir -and $ownDir -ne $script:VctStackWorkingDir) {
        Write-StackLog "VCT_STACK_WORKING_DIR=$($script:VctStackWorkingDir) is not a VCO compose directory (stale?) - using this wrapper's own clone: $ownDir"
        $script:VctStackWorkingDir = $ownDir
    }
}

# ---------------------------------------------------------------------------
# Resolve-StackPython :: an interpreter that can import vco_lib from THIS
# checkout (the script lives in <root>/scripts). Mirrors bash
# resolve_stack_python: VCO_VENV_PYTHON, the hooks' shared resolver,
# <root>/.venv, then a REAL python on PATH (the hooks' find-python, which
# skips the Microsoft Store stubs). $null when none.
# ---------------------------------------------------------------------------
function Resolve-StackPython {
    $root = if ($script:VctScriptDir) { Split-Path -Parent $script:VctScriptDir } else { '' }
    if ($env:VCO_VENV_PYTHON -and (Test-Path -LiteralPath $env:VCO_VENV_PYTHON -PathType Leaf)) {
        return $env:VCO_VENV_PYTHON
    }
    if ($root) {
        $lib = Join-Path $root 'templates/hooks/_lib/resolve-vco-venv.ps1'
        if (Test-Path -LiteralPath $lib -PathType Leaf) {
            . $lib
            try {
                $py = Resolve-VcoVenvPython -ScriptDir (Join-Path $root 'templates/hooks')
                if ($py -and (Test-Path -LiteralPath $py -PathType Leaf)) { return $py }
            } catch { }
        }
        foreach ($candidate in @('.venv/Scripts/python.exe', '.venv/bin/python')) {
            $p = Join-Path $root $candidate
            if (Test-Path -LiteralPath $p -PathType Leaf) { return $p }
        }
        $lib = Join-Path $root 'templates/hooks/_lib/find-python.ps1'
        if (Test-Path -LiteralPath $lib -PathType Leaf) {
            $PY = $null
            . $lib
            if ($PY) { return $PY }
        }
    }
    return $null
}

# ---------------------------------------------------------------------------
# Invoke-StackPy :: `python -m <Module> <Arguments>` with THIS checkout first
# on PYTHONPATH. Returns @{ Rc; Stdout; Stderr }.
# ---------------------------------------------------------------------------
function Invoke-StackPy {
    param(
        [Parameter(Mandatory=$true)][string] $Python,
        [Parameter(Mandatory=$true)][string[]] $Arguments
    )
    $root = if ($script:VctScriptDir) { Split-Path -Parent $script:VctScriptDir } else { '' }
    $sep = [System.IO.Path]::PathSeparator
    $saved = $env:PYTHONPATH
    $errFile = Join-Path ([System.IO.Path]::GetTempPath()) "vco-stack-py.$PID.err"
    try {
        if ($root) { $env:PYTHONPATH = if ($saved) { "$root$sep$saved" } else { $root } }
        $out = & $Python -m @Arguments 2>$errFile
        $rc = $LASTEXITCODE
    } finally {
        $env:PYTHONPATH = $saved
    }
    $err = ''
    if (Test-Path -LiteralPath $errFile) {
        $err = ((Get-Content -LiteralPath $errFile -Tail 3) -join ' ').Trim()
        Remove-Item -LiteralPath $errFile -ErrorAction SilentlyContinue
    }
    return @{ Rc = $rc; Stdout = ($out | Out-String); Stderr = $err }
}

# ---------------------------------------------------------------------------
# Get-RuntimeParts :: the runtime binary and the compose command for a
# Find-Runtime token. Mirrors bash runtime_parts. $null for an unknown token.
# ---------------------------------------------------------------------------
function Get-RuntimeParts {
    param([Parameter(Mandatory=$true)][AllowEmptyString()][string] $Runtime)
    switch ($Runtime) {
        'docker'         { return @{ Bin = 'docker'; Compose = 'docker compose' } }
        'podman-compose' { return @{ Bin = 'podman'; Compose = 'podman-compose' } }
        'podman compose' { return @{ Bin = 'podman'; Compose = 'podman compose' } }
    }
    return $null
}

# ---------------------------------------------------------------------------
# Invoke-GpuVerify :: the POST-START GPU check (v0.2.101 plan items 1+5).
# Whether the GPU actually reached the RUNNING container is verified by the
# ONE Python home, vco_lib.gpu_verify — no PowerShell mirror. A 'missing'
# verdict writes the compose_gpu_device_missing deferral row into the
# orchestrator root's UPDATE_DEFERRED.md; 'unknown' records nothing.
# $Reason: 'overlay' (the GPU overlay was applied) | 'degraded' (the host
# has an NVIDIA GPU but this wrapper composed CPU-only). Mirrors bash
# gpu_verify_after_up. Never fails the boot.
# ---------------------------------------------------------------------------
function Invoke-GpuVerify {
    param(
        [Parameter(Mandatory=$true)][string] $Python,
        [Parameter(Mandatory=$true)][string] $RuntimeBin,
        [string] $Reason = 'overlay'
    )
    $gvArgs = @('vco_lib.gpu_verify', '--runtime', $RuntimeBin, '--reason', $Reason)
    if ($script:VctOwnRoot) { $gvArgs += @('--install-root', $script:VctOwnRoot) }
    if ($script:VctStackWorkingDir) { $gvArgs += @('--infra-dir', $script:VctStackWorkingDir) }
    $run = Invoke-StackPy -Python $Python -Arguments $gvArgs
    foreach ($line in ($run.Stdout -split "`n")) {
        if ($line.Trim()) { Write-StackLog $line.TrimEnd() }
    }
    if ($run.Rc -ne 0) {
        Write-StackLog "WARNING: post-start GPU check exited rc=$($run.Rc) (ignored)"
    }
}

# ---------------------------------------------------------------------------
# Get-LabelFamily :: podman | docker — the label family of the compose engine
# that will run, from the ONE rule (vco_lib.compose_provider: detect +
# overlay_candidates). Mirrors bash detect_label_family. '' when Python
# cannot say.
# ---------------------------------------------------------------------------
function Get-LabelFamily {
    param(
        [Parameter(Mandatory=$true)][string] $Python,
        [Parameter(Mandatory=$true)][string] $RuntimeBin,
        [Parameter(Mandatory=$true)][string] $ComposeCmd
    )
    $code = @'
import sys
from vco_lib import compose_provider as cp
p = cp.detect(sys.argv[1], argv=sys.argv[2].split())
print("" if p is None else
      "podman" if cp.overlay_candidates(p, None)[0].startswith("podman-compose") else "docker")
'@
    $root = if ($script:VctScriptDir) { Split-Path -Parent $script:VctScriptDir } else { '' }
    $sep = [System.IO.Path]::PathSeparator
    $saved = $env:PYTHONPATH
    try {
        if ($root) { $env:PYTHONPATH = if ($saved) { "$root$sep$saved" } else { $root } }
        # v0.2.106: the body runs as a temp FILE through the hooks' shared
        # _lib/run-python-program.ps1 - `& $Python -c $code` loses every
        # embedded double quote under Windows PowerShell 5.1 (this wrapper
        # documents itself as 5.1-compatible). A missing helper is a broken
        # checkout: label detection answers '' (this function's documented
        # "cannot say" contract), never a hard failure.
        $runPyLib = if ($script:VctScriptDir) {
            Join-Path (Join-Path (Split-Path -Parent $script:VctScriptDir) "templates") "hooks/_lib/run-python-program.ps1"
        } else { '' }
        if (-not $runPyLib -or -not (Test-Path -LiteralPath $runPyLib)) { return '' }
        . $runPyLib
        $out = Invoke-VcoPythonProgram -Python $Python -Body $code -Arguments @($RuntimeBin, $ComposeCmd) 2>$null
        if ($LASTEXITCODE -ne 0) { return '' }
    } finally {
        $env:PYTHONPATH = $saved
    }
    return (($out | Out-String).Trim())
}

# ---------------------------------------------------------------------------
# ConvertFrom-UpShell :: the `vco_up_<key>=<shell-quoted list>` lines of
# `service_lifecycle up --shell` → @{ cleared; refused; removed } arrays.
# ---------------------------------------------------------------------------
function ConvertFrom-UpShell {
    param([Parameter(Mandatory=$true)][AllowEmptyString()][string] $Text)
    $result = @{ cleared = @(); refused = @(); removed = @() }
    foreach ($line in ($Text -split "`n")) {
        if ($line -match '^vco_up_(cleared|refused|removed)=(.*)$') {
            $value = $Matches[2].Trim().Trim("'")
            $result[$Matches[1]] = @($value -split '\s+' | Where-Object { $_ })
        }
    }
    return $result
}

# ---------------------------------------------------------------------------
# Invoke-Main :: orchestrate the boot-safe compose-up. Mirrors bash main().
#
# Returns the exit code the script should propagate.
# ---------------------------------------------------------------------------
# Resolve the bind host and invoke compose only after validation succeeds.
# Returning 5 before ProcessStartInfo is the no-compose failure contract.
function Invoke-ComposeWithValidatedBindHost {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory=$true)]$Invocation,
        [Parameter(Mandatory=$true)][string[]]$UpArgs,
        [Parameter(Mandatory=$true)][string]$StackPy
    )

    # Actually invoke compose with the explicit service list. Resolve the
    # bind host through the SAME Python SSOT as the POSIX wrapper; process
    # env outranks .env, so explicitly overwrite any inherited hostile value.
    $bindRun = Invoke-StackPy -Python $stackPy -Arguments @('vco_lib.compose_env', 'bind-host')
    $bindHost = if ($bindRun.Rc -eq 0) { $bindRun.Stdout.Trim() } else { '' }
    if ($bindHost -ne '127.0.0.1' -and $bindHost -ne '0.0.0.0') {
        Write-StackLog "FATAL: vco_lib.compose_env bind-host failed - nothing composed: $($bindRun.Stderr)"
        return 5
    }
    $finalArgs = @($invocation.Args) + $upArgs
    # Use Start-Process / .NET ProcessStartInfo so we can capture the
    # real exit code (`&` in PS does not always preserve it cleanly
    # for native-cmd outputs containing newlines).
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = Resolve-Program $invocation.Command
    # See Invoke-WithTimeout: PS 5.1 needs the legacy Arguments
    # string; we quote whitespace-bearing tokens by hand.
    $quoted = $finalArgs | ForEach-Object {
        if ($_ -match '\s') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
    }
    $psi.Arguments = ($quoted -join ' ')
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.WorkingDirectory = $script:VctStackWorkingDir
    $psi.EnvironmentVariables['VCT_BIND_HOST'] = $bindHost
    $rc = 0
    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
        # Start BOTH async drains BEFORE waiting: a chatty child must never
        # block on a full stdout/stderr pipe while we wait for it to exit.
        $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        $proc.WaitForExit()
        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        $rc = $proc.ExitCode
        if (-not [string]::IsNullOrEmpty($stdout)) {
            foreach ($line in $stdout -split "`n") {
                if ($line -ne '') { Write-StackLog "compose-stdout: $($line.TrimEnd())" }
            }
        }
        if (-not [string]::IsNullOrEmpty($stderr)) {
            foreach ($line in $stderr -split "`n") {
                if ($line -ne '') { Write-StackLog "compose-stderr: $($line.TrimEnd())" }
            }
        }
    } catch {
        Write-StackLog "FATAL: failed to spawn $($invocation.Command): $_"
        return 5
    }
    return $rc

}

function Invoke-Main {
    param([Parameter(ValueFromRemainingArguments=$true)][string[]] $RemainingArgs)
    # Optional leading verb: the launcher (lifecycle.rs::run_stack_wrapper)
    # passes `start` / `restart`; both have always meant "bring the services
    # up". Everything after it is an explicit compose service list (v0.2.97).
    $names = @($RemainingArgs | Where-Object { $_ })
    $subcmd = ''
    if ($names.Count -gt 0 -and @('up', 'start', 'restart') -contains $names[0]) {
        $subcmd = $names[0]
        $names = @($names | Select-Object -Skip 1)
    }

    Write-StackLog "starting (working_dir=$($script:VctStackWorkingDir) cdi_timeout=$($script:VctStackCdiTimeout) subcommand='$subcmd')"

    Resolve-WorkingDir
    if (-not (Test-Path -LiteralPath $script:VctStackWorkingDir -PathType Container)) {
        Write-StackLog "FATAL: working directory does not exist: $($script:VctStackWorkingDir)"
        return 2
    }
    try {
        Push-Location -LiteralPath $script:VctStackWorkingDir -ErrorAction Stop
    } catch {
        Write-StackLog "FATAL: cd $($script:VctStackWorkingDir) failed: $_"
        return 2
    }
    try {
        Update-FileDefaults -Dir $script:VctStackWorkingDir

        # The service_endpoints plan (VCO-managed list + adopted containers).
        $stackPy = Resolve-StackPython
        $script:StackPy = $stackPy
        if (-not $stackPy) {
            Write-StackLog "FATAL: no Python interpreter to read the service_endpoints plan (broken VCO install?) - nothing composed"
            return 5
        }
        # Before any runtime probe: a runtime installed outside this task's
        # PATH is found (and driven) instead of read as absent (R9 H1(b)/H5).
        Update-ToolPath
        $planRun = Invoke-StackPy -Python $stackPy -Arguments @('vco_lib.service_lifecycle', 'plan', '--json')
        $plan = $null
        if ($planRun.Rc -eq 0) { try { $plan = $planRun.Stdout | ConvertFrom-Json } catch { $plan = $null } }
        if (-not $plan) {
            Write-StackLog "FATAL: vco_lib.service_lifecycle plan failed (rc=$($planRun.Rc)) - nothing composed: $($planRun.Stderr)"
            return 5
        }
        $managed = @($plan.compose_services)
        $adopted = @($plan.adopted_containers)
        $fromPlan = $false
        if ($names.Count -gt 0) {
            $requested = $names
        } elseif ($script:CallerServicesSet) {
            $requested = @($script:CallerServices -split '\s+' | Where-Object { $_ })
        } else {
            $requested = $managed
            $fromPlan = $true
        }
        $selected = @()
        foreach ($s in $requested) {
            if ($managed -contains $s) {
                if ($selected -notcontains $s) { $selected += $s }
            } else {
                Write-StackLog "skipping '$s': not a VCO-managed service in launcher.db service_endpoints (an adopted service is never composed)"
            }
        }
        if ($selected.Count -eq 0 -and (-not $fromPlan -or $adopted.Count -eq 0)) {
            Write-StackLog "nothing to compose: no VCO-managed service selected"
            return 0
        }

        $runtime = Find-Runtime
        if ([string]::IsNullOrEmpty($runtime)) {
            # A refused pin already logged the one line naming the pin and
            # the fix (Write-RuntimePinRefusal).
            $reason = $script:RuntimePinRefusalReason
            if (-not $script:RuntimePinRefused) {
                $reason = "no container runtime found (tried VCT_CONTAINER_RUNTIME, runtime.txt, podman, docker)"
                Write-StackLog "FATAL: $reason"
            }
            # R8 G6: exit 3 is recorded where session start and the launcher look.
            Register-BootRefusal -Reason $reason
            return 3
        }
        Write-StackLog "runtime=$runtime"

        $gpuMode = 'cpu'
        # gpuExpected: the HOST has an NVIDIA GPU, so a GPU in the container
        # is owed even when this wrapper degraded the boot to CPU-only
        # compose — the post-start check (Invoke-GpuVerify) turns that
        # degrade into a deferral row instead of a bare log line (v0.2.101
        # plan item 1). Mirrors bash gpu_expected / gpu_reason.
        $gpuExpected = $false
        $gpuReason = 'overlay'
        # Mirrors bash `case "$(uname -s)" in Linux) ... esac`. PowerShell
        # is primarily a Windows-host story here; on Windows we delegate
        # GPU readiness to the container runtime (Docker Desktop /
        # podman-machine WSL2 distro). Non-Linux hosts default to CPU.
        # NOT `$isWindows`: PowerShell 7 defines the read-only automatic
        # `$IsWindows` (names are case-insensitive), so assigning it threw
        # "Cannot overwrite variable IsWindows" and ended Invoke-Main before
        # compose ever ran on pwsh 7 — found by driving this script (v0.2.97).
        $onWindowsHost = [System.Environment]::OSVersion.Platform.ToString().StartsWith('Win')
        if ($onWindowsHost) {
            if (Test-HasNvidia) {
                Write-StackLog "nvidia detected on Windows host; relying on $runtime's WSL2/GPU runtime hook (no Windows-host CDI poll)"
                $gpuExpected = $true
                $gpuMode = 'gpu'
            } else {
                Write-StackLog "no NVIDIA GPU detected (nvidia-smi absent on Windows host) — CPU-only compose"
                $gpuMode = 'cpu'
            }
        } else {
            # Cross-OS pwsh on Linux/macOS. Mirror the bash wrapper's
            # behavior as closely as we can without re-implementing
            # /var/run/cdi/nvidia.yaml parsing in PowerShell.
            if (Test-HasNvidia) {
                $gpuExpected = $true
                if ($runtime -eq 'docker') {
                    Write-StackLog "docker runtime: skipping CDI wait (docker uses runtime hook)"
                    $gpuMode = 'gpu'
                } else {
                    # podman on Linux: would normally Wait-ForCdi, but the
                    # PS port doesn't have a fully-faithful poller. Default
                    # conservative: log + CPU-only.
                    Write-StackLog "WARNING: NVIDIA detected on non-Windows host but PowerShell wrapper does not poll /var/run/cdi/nvidia.yaml — degrading to CPU-only. Use the .sh wrapper on Linux for full CDI handling."
                    $gpuMode = 'cpu'
                    $gpuReason = 'degraded'
                }
            } else {
                Write-StackLog "no NVIDIA GPU detected — CPU-only compose"
                $gpuMode = 'cpu'
            }
        }

        $parts = Get-RuntimeParts -Runtime $runtime
        if ($null -eq $parts) {
            Write-StackLog "FATAL: unknown runtime token '$runtime' - nothing composed"
            return 4
        }
        $family = Get-LabelFamily -Python $stackPy -RuntimeBin $parts.Bin -ComposeCmd $parts.Compose
        if ([string]::IsNullOrEmpty($family)) {
            Write-StackLog "FATAL: vco_lib.compose_provider could not name the compose engine for '$($parts.Compose)' - nothing composed"
            return 5
        }
        Write-StackLog "compose engine label family: $family"

        $invocation = Get-ComposeInvocation -Runtime $runtime -GpuMode $gpuMode -WorkingDir $script:VctStackWorkingDir -Family $family
        if (-not $invocation.Ok) {
            Write-StackLog "FATAL: Get-ComposeInvocation rejected runtime=$runtime gpu_mode=$gpuMode (error_code=$($invocation.ErrorCode))"
            return 4
        }
        if ($invocation.OverlayMissingWarned) {
            $missing = if ($runtime -eq 'docker') { $script:VctStackGpuOverlayDocker } else { $script:VctStackGpuOverlay }
            Write-StackLog "WARNING: inline-GPU compose assumed — overlay file '$(Join-Path $script:VctStackWorkingDir $missing)' not found, proceeding without overlay"
        }
        # Adopted containers (somebody else's, started BY NAME, never
        # composed) come up on the boot path only.
        if ($fromPlan) {
            $rtBin = $parts.Bin
            foreach ($name in $adopted) {
                & $rtBin start $name *> $null
                if ($LASTEXITCODE -eq 0) {
                    Write-StackLog "started adopted container $name (by name - never re-created)"
                } else {
                    Write-StackLog "WARNING: could not start adopted container $name"
                }
            }
        }

        # The data-identity guard FIRST (v0.2.100 F-W2-14): each selected
        # service is cleared by the guarded verb before this wrapper composes
        # it; a refused one is never composed and nothing is removed. The
        # wrapper composes itself because only it knows the GPU overlay (the
        # verb's documented --guard-only contract). Mirrors bash guard_services.
        $guardRefused = @()
        if ($selected.Count -gt 0) {
            $guardRun = Invoke-StackPy -Python $stackPy -Arguments @('vco_lib.service_lifecycle', 'up', '--shell',
                '--guard-only', '--services', ($selected -join ' '), '--compose-dir', $script:VctStackWorkingDir,
                '--compose-cmd', $parts.Compose, '--runtime', $parts.Bin)
            if ($guardRun.Rc -ne 0 -and $guardRun.Rc -ne 3) {
                Write-StackLog "FATAL: vco_lib.service_lifecycle up --guard-only could not run for '$($selected -join ' ')' (rc=$($guardRun.Rc)) - nothing composed: $($guardRun.Stderr)"
                return 5
            }
            foreach ($line in ($guardRun.Stdout -split "`n")) {
                if ($line -and $line -notmatch '^vco_up_') { Write-StackLog "guard: $($line.TrimEnd())" }
            }
            $verdict = ConvertFrom-UpShell -Text $guardRun.Stdout
            $selected = @($verdict.cleared)
            $guardRefused = @($verdict.refused)
            if ($guardRefused.Count -gt 0) {
                Write-StackLog "the data-identity guard refused: $($guardRefused -join ' ') (left exactly as it is; see UPDATE_DEFERRED.md)"
            }
            if ($selected.Count -eq 0) {
                Write-StackLog "nothing cleared to compose"
                return 6
            }
        }

        # The `up` argv for EXACTLY the selected services, from the one home
        # of the rule (`--no-deps`; code_embed only with the gpu profile, not
        # at all in CPU mode). An empty list is NO compose call.
        $composeArgs = @('vco_lib.service_lifecycle', 'compose-args', '--json',
                         '--services', ($selected -join ' '), '--gpu-mode', $gpuMode)
        if ($env:VCT_STACK_BUILD -eq '1') { $composeArgs += '--build' }
        $upRun = Invoke-StackPy -Python $stackPy -Arguments $composeArgs
        $upArgs = $null
        if ($upRun.Rc -eq 0) { try { $upArgs = @(($upRun.Stdout | ConvertFrom-Json).args) } catch { $upArgs = $null } }
        if ($null -eq $upArgs) {
            Write-StackLog "FATAL: vco_lib.service_lifecycle compose-args failed for '$($selected -join ' ')' - nothing composed: $($upRun.Stderr)"
            return 5
        }
        if ($upArgs.Count -eq 0) {
            Write-StackLog "nothing to compose (selected: '$($selected -join ' ')', gpu_mode=$gpuMode)"
            return 0
        }
        $argvString = Format-Invocation -Invocation $invocation
        Write-StackLog "exec: $argvString $($upArgs -join ' ')"

        $rc = Invoke-ComposeWithValidatedBindHost -Invocation $invocation -UpArgs $upArgs -StackPy $stackPy

        Write-StackLog "compose exited rc=$rc"
        # v0.2.101 (plan items 1+5): on success, verify the GPU actually
        # reached the running container (deferral row when it did not;
        # nothing on uncertainty). The CDI/poller CPU degrade routes through
        # the SAME verdict via gpuReason='degraded'. Mirrors bash.
        if ($rc -eq 0 -and $gpuExpected) {
            Invoke-GpuVerify -Python $stackPy -RuntimeBin $parts.Bin -Reason $gpuReason
        }
        # v0.2.100 (L2-F08): passed through as it is — 125 ("one or more
        # containers failed to start") included. Mirrors the bash wrapper.
        if ($rc -eq 0 -and $guardRefused.Count -gt 0) { return 6 }
        return $rc
    } finally {
        Pop-Location -ErrorAction SilentlyContinue
    }
}

# ---------------------------------------------------------------------------
# Entrypoint guard. Mirrors bash `if [ "${BASH_SOURCE[0]}" = "${0}" ]`.
#
# In PowerShell, the analog is comparing $MyInvocation.InvocationName
# / $MyInvocation.MyCommand.Path to the entry script. When the file is
# dot-sourced (`. .\launch-claude-mcp-stack.ps1`) the InvocationName is
# `.` and we skip Invoke-Main. When run directly (`powershell -File
# .\launch-claude-mcp-stack.ps1` or `pwsh -File ...`), InvocationName
# is the file path and we call Invoke-Main with the user's args.
#
# $MyInvocation.Line on direct invocation contains the powershell.exe
# command line; on dot-source it contains the dot-source command.
# ---------------------------------------------------------------------------
if ($MyInvocation.InvocationName -ne '.') {
    # Direct invocation. Forward $args to Invoke-Main; capture its
    # return value as the script's exit code.
    $script:VctScriptInvokedDirectly = $true
    $exitCode = Invoke-Main @args
    if ($null -eq $exitCode) { $exitCode = 0 }
    exit $exitCode
}
