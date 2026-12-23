# Parity: kept in step with ensure-containers.sh (this file's UTF-8 BOM serves
# Windows PowerShell 5.1 only and has no Bash-side counterpart; every
# behaviour must match the ensure-containers.sh sibling).
# Scrub sensitive env vars before any subprocess
# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }

# V52-AI (v0.2.52): MCP fork-bomb mitigation. If an orchestrator update
# is in progress, skip container startup entirely. See the .sh sibling
# for the full rationale. Treats missing-file / parse-error / stale-
# deadline as "no active update" (proceed normally — same as today's
# pre-fix behaviour).
$VctRootDir = if ($env:VCT_STATE_DIR) { $env:VCT_STATE_DIR } else { Join-Path $env:USERPROFILE ".vct" }
$VctUpdateLockfile = Join-Path $VctRootDir ".update-in-progress.json"
if (Test-Path $VctUpdateLockfile) {
    try {
        $LockData = Get-Content $VctUpdateLockfile -Raw | ConvertFrom-Json
        $DeadlineStr = $LockData.expected_completion_by
        if ($DeadlineStr) {
            # PowerShell parses ISO-8601 with `Z` suffix natively.
            $Deadline = [datetime]::Parse($DeadlineStr).ToUniversalTime()
            $NowUtc = [datetime]::UtcNow
            if ($NowUtc -lt $Deadline) {
                [Console]::Error.WriteLine("[ensure-containers] orchestrator update in progress; skipping container startup until update completes")
                exit 0
            }
        }
    } catch {
        # Soft-fail: corrupt/unreadable lockfile means no active update,
        # proceed with container startup.
    }
}

# ensure-containers.ps1
# Ensure all required containers are running (background, non-blocking).
# Mirror of ensure-containers.sh.
#
# Compose-dir resolution: ONE home, `_lib/compose-dir.ps1` (v0.2.100) - the
# same order as before, but a directory whose parent is not the orchestrator
# clone (no vct-module.json with id "orchestrator") is REFUSED: a project's
# copy of the compose files would create containers on EMPTY default
# volumes. The refusal names VCT_ORCHESTRATOR_ROOT.
#
# WHICH containers, and what may be done to each (v0.2.97): ONE call,
# `python -m vco_lib.service_lifecycle plan --json`, reads the launcher.db
# `service_endpoints` rows and hands back the compose service list and a
# per-container policy. A VCO-managed service is started, created by compose
# when missing, and re-created when it is a zombie. An ADOPTED container is
# only ever started BY NAME: never `rm`, never composed (a compose re-create
# would bring it back on the installer's default, EMPTY volume). Every
# compose call names its services explicitly with `--no-deps` — there is no
# bare `up -d` (plan invariant I1). Mirror of ensure-containers.sh.
#
# Zombie-recovery (PR-13, v0.2.11, 2026-05-16):
#   After OOM events, podman containers may report State.Status=running
#   with State.Pid=<dead pid>. The conmon monitor was killed alongside the
#   container, so nobody triggered runc cleanup; the container exists in
#   podman's DB but its PID does not exist. `podman restart` then fails
#   with "container with given ID already exists: OCI runtime error".
#   We probe State.Pid via Get-Process; if dead, run `runc delete --force`;
#   a VCO-managed container is then removed and re-created by
#   `python -m vco_lib.service_lifecycle up --recreate` - ONLY after the
#   data-identity guard proved compose mounts its live data (v0.2.100; a
#   refusal removes nothing), an adopted one only gets `start` (v0.2.97). Each recovery
#   attempt is appended to
#   $env:LOCALAPPDATA\vct\container-recovery.jsonl for audit.

. "$PSScriptRoot/_lib/stderr-cap.ps1"

$ScriptDir = $PSScriptRoot
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path

# Source canonical container-name registry. Supplies $VcoRequiredContainers.
$LibFile = Join-Path $ScriptDir "_lib\container-names.ps1"
if (Test-Path $LibFile) {
    . $LibFile
} else {
    # Fallback if _lib is missing (very old install pre-PR-2): the same
    # override-only rule (v0.2.97 — the plan supplies the default set).
    $VcoRequiredContainers = @()
    if ($env:VCT_REQUIRED_CONTAINERS) {
        $VcoRequiredContainers = @($env:VCT_REQUIRED_CONTAINERS -split '\s+' | Where-Object { $_ })
    }
}

# Resolve the compose dir (see the header): $ComposeDir, or $ComposeDirRefusal
# when the only candidate is not the orchestrator's own infrastructure\.
. (Join-Path $ScriptDir "_lib\compose-dir.ps1")
$VcoComposeDir = Resolve-VcoComposeDir -RepoRoot $RepoRoot
$ComposeDir = $VcoComposeDir.Dir
$ComposeDirRefusal = $VcoComposeDir.Refusal

# Resolve orchestrator root (used to locate the GPU-safe wrapper script).
$OrchRoot = $env:VCT_ORCHESTRATOR_ROOT
if (-not $OrchRoot) {
    $candidate = Join-Path $RepoRoot "scripts\launch-claude-mcp-stack.ps1"
    if (Test-Path $candidate) { $OrchRoot = $RepoRoot }
}
$WrapperScript = ""
if ($OrchRoot) {
    $candidate = Join-Path $OrchRoot "scripts\launch-claude-mcp-stack.ps1"
    if (Test-Path $candidate) { $WrapperScript = $candidate }
}

# Container runtime + compose: ONE home — `python -m vco_lib.containers resolve`
# (v0.2.92 PLAN-EXTENSION §3.5 / R13). This hook used to mirror the
# podman/docker + compose-form detection inline (as did two sibling hooks,
# install.py and the launcher), and the four copies had drifted in their
# compose preference order. Class A of the A>B>C rule: one Python
# implementation; `--shared` lets the three session-start hooks share one answer.
# Loud-fail: if the resolver cannot run at all (no interpreter, broken
# install), say so on stderr and skip — never fall back to an inline copy.
$LibDir = Join-Path $PSScriptRoot "_lib"
$FindPy = Join-Path $LibDir "find-python.ps1"
if (Test-Path $FindPy) { . $FindPy }
$RunPy = $PY
$VenvLib = Join-Path $LibDir "resolve-vco-venv.ps1"
if (Test-Path $VenvLib) {
    . $VenvLib
    try {
        $VcoVenvPython = Resolve-VcoVenvPython -ScriptDir $PSScriptRoot
        if ($VcoVenvPython -and (Test-Path $VcoVenvPython)) { $RunPy = $VcoVenvPython }
    } catch { }
}
if (-not $RunPy) {
    Write-Output "ensure-containers: no Python interpreter for vco_lib.containers (broken VCO install?); skipping"
    exit 0
}
# v0.2.111 PN-4 (parity with vco_spawn_gpu_session_check in the .sh sibling,
# the rationale is there): `python -m vco_lib.gpu_verify --session` decides
# everything (CPU rows probe nothing; L1 plus Linux-container L0; never L2),
# spawned detached on BOTH ways out of the locked run — the end of a resolved
# run and the no-runtime exit. MUST MATCH ensure-containers.sh.
function Start-VcoGpuSessionCheck {
    $GpuPsLib = Join-Path $ScriptDir "_lib\resolve-powershell.ps1"
    if (-not (Get-Command Start-VcoDetachedProcess -ErrorAction SilentlyContinue) -and (Test-Path $GpuPsLib)) {
        try { . $GpuPsLib } catch { }
    }
    $GpuVerifyArgs = @('-m', 'vco_lib.gpu_verify', '--session')
    if (Get-Command Start-VcoDetachedProcess -ErrorAction SilentlyContinue) {
        Start-VcoDetachedProcess -FilePath $RunPy -ArgumentList $GpuVerifyArgs -WorkingDirectory $RepoRoot
    } else {
        # A damaged hooks folder without the spawn helper: plain hidden
        # Start-Process, as the engine-start fallback does.
        try {
            $startArgs = @{ FilePath = $RunPy; ArgumentList = $GpuVerifyArgs
                            WorkingDirectory = $RepoRoot; WindowStyle = 'Hidden' }
            if ($IsWindows -eq $false) { $startArgs.Remove('WindowStyle') }
            Start-Process @startArgs | Out-Null
        } catch { }
    }
}
# v0.2.97 (R7a F10, parity with the .sh sibling — the rationale is there):
# "reconcile -> plan -> act" runs under the per-user session lock shared with
# verify-container-ports. Busy past 6 s: nothing is done this session.
. (Join-Path $LibDir "session-lock.ps1")
# R8 G3 (parity with the .sh sibling): the locked part runs DETACHED, so the
# 15 s timeout's kill never reaches the lock holder mid-`compose up`.
if (-not $env:VCO_SESSION_DETACHED) {
    Invoke-VcoSessionHookDetached -RunPy $RunPy -Hook "ensure-containers" -ScriptPath $PSCommandPath
    exit 0
}
$VcoSessionLock = Enter-VcoSessionLock -RunPy $RunPy -WaitSeconds 6
if (-not $VcoSessionLock.Held) {
    Write-Output "ensure-containers: verify-container-ports is recovering a container right now; left the containers to it this session (the next session re-checks them)"
    exit 0
}
$VcoRt = $null
$VcoRtRc = $null
# Capture the resolver's stderr instead of discarding it (v0.2.92 MAJOR-6):
# `2>$null` used to throw the reason away, so a crash on Windows printed
# "resolve failed (rc=N)" with nothing to act on while the .sh sibling
# printed the stderr tail.
$VcoRtErr = Join-Path ([System.IO.Path]::GetTempPath()) "vco-containers-resolve.$PID.err"
try {
    $VcoRtJson = & $RunPy -m vco_lib.containers resolve --json --shared 2>$VcoRtErr
    $VcoRtRc = $LASTEXITCODE
    if ($VcoRtRc -in 0, 3, 4) { $VcoRt = ($VcoRtJson | Out-String) | ConvertFrom-Json }
} catch { $VcoRt = $null }
# A runtime found in the usual install locations but not on this PATH: run it by name.
if ($VcoRt -and $VcoRt.search_path) { $env:PATH = [string]$VcoRt.search_path }
if (-not $VcoRt) {
    $VcoRtWhy = ""
    if (Test-Path $VcoRtErr) { $VcoRtWhy = ((Get-Content $VcoRtErr -Tail 3) -join " ").Trim() }
    Remove-Item $VcoRtErr -ErrorAction SilentlyContinue
    Write-Output "ensure-containers: vco_lib.containers resolve failed (rc=$VcoRtRc): $VcoRtWhy; skipping"
    exit 0
}
Remove-Item $VcoRtErr -ErrorAction SilentlyContinue
# v0.2.92 BLOCKER-4 + MAJOR-6: the resolver REFUSES a pinned-but-unusable
# runtime (podman and docker have per-runtime named volumes, so driving the
# one the user did not pin brings the stack up EMPTY) and hands back the
# refusal as its reason. Report it on STDOUT, not stderr: a SessionStart
# hook's stderr is not surfaced to the user when the hook exits 0 - only
# stdout is injected as session context, and an unread report is not a report.
if ($VcoRt.state -ne "resolved") {
    # `absent` is a true fact (nothing installed / daemon down / a refused
    # pin); `unknown` means a probe could not run. Both are skips, both said.
    Write-Output "ensure-containers: $($VcoRt.reason); skipping"
    # R9 H4 (parity with the .sh sibling): a REFUSED PIN is the one skip a
    # machine cannot clear by itself and that nothing else records on the
    # session path (no boot service by default, no update run) - record
    # `container_runtime_unusable` through the ONE Python emitter, the same
    # entry point the boot wrapper uses (`python -m vco_lib.runtime_reconcile
    # record-boot-refusal`, which dedupes per condition_id and writes
    # NOTHING unless the root is an installed clone - `state/install/`
    # present; a dev checkout or the test suite records nothing).
    # Best effort, never blocks the session.
    # The CLI bounds ITSELF (R9 H7). No --root: it writes the ledger of the
    # clone whose runtime.txt the resolver just read (same install-root ladder).
    if ($VcoRt.requested) {
        try {
            [void](& $RunPy -m vco_lib.runtime_reconcile record-boot-refusal --source session --reason ($VcoRt.reason) 2>$null)
        } catch { }
    }
    # v0.2.103 (owner 2026-10-15; parity with the .sh sibling): the engine
    # itself may just be DOWN - the resolver's "absent" is often "installed
    # but not running" (Docker Desktop not launched after a reboot, podman
    # machine stopped, socket down). Start it in the background through the
    # ONE home, `python -m vco_lib.container_engine_start ensure`:
    # idempotent (an engine that answers is a no-op), starts ONLY the
    # runtime this install uses (a refused pin is started, never swapped),
    # soft-fail, honours VCT_CONTAINER_ENGINE_AUTOSTART=0. The detached
    # spawn (_lib/resolve-powershell.ps1, windowless on Windows) returns
    # immediately and never blocks the hook. Only when a runtime
    # binary exists ($VcoRt.installed) - with nothing installed there is
    # nothing to start.
    if ($VcoRt.installed) {
        # V02103-VERIFY-R31 M-1 (parity with the .sh sibling): the CLI
        # records its own outcome in <vct_root>\logs\engine-start.log (it
        # rotates that file itself — sole ownership), but a child that dies
        # before it can write anything leaves its stderr nowhere (a
        # detached Start-Process discards it). The spawner therefore gives
        # the child's stderr its OWN file,
        # <vct_root>\logs\engine-start.stderr.log — MUST MATCH
        # vco_lib.container_engine_start.ENGINE_START_STDERR_LOG, the .sh
        # sibling and the Rust spawner — OVERWRITTEN on every spawn (2>),
        # so it is bounded by construction (the latest spawn's stderr) and never
        # shares a handle with the CLI's rotating engine-start.log (the
        # parent pwsh used to hold the append-redirect target open while
        # the CLI appended to and rotated the SAME file). Encoding: on Windows
        # PowerShell 5.1 the inner `2>` of a native command writes UTF-16LE
        # text wrapped in NativeCommandError records — acceptable in a raw
        # per-spawn crash file (pwsh 7 writes plain UTF-8); this file is
        # NOT the CLI's UTF-8 rotating log. What this capture sees on the
        # HOOK path: the spawn is reached only after vco_lib has run twice
        # (run-detached, containers resolve), so a fully-broken venv exits
        # the hook earlier — this file captures failures specific to
        # container_engine_start; the Rust spawner is the one that sees a
        # fully-broken venv. The state dir is resolved exactly like the
        # Python home (vco_lib.paths.vct_root_dir): $env:VCT_STATE_DIR
        # trimmed of surrounding whitespace like Python's .strip(), or
        # %USERPROFILE%\.vct. When the lib, the interpreter or the file is
        # unavailable, fall back to the old direct discard spawn — a log
        # problem must never stop an engine start or fail the hook.
        $EngineStateDir = "$env:VCT_STATE_DIR".Trim()
        $EngineRoot = if ($EngineStateDir) { $EngineStateDir }
                      elseif ($env:USERPROFILE) { Join-Path $env:USERPROFILE ".vct" }
                      else { Join-Path $HOME ".vct" }
        $EngineLogDir = Join-Path $EngineRoot "logs"
        $EngineErr = Join-Path $EngineLogDir "engine-start.stderr.log"
        $EngineSpawned = $false
        try {
            $EnginePsLib = Join-Path $ScriptDir "_lib\resolve-powershell.ps1"
            if (Test-Path $EnginePsLib) { . $EnginePsLib }
            if (Get-Command Start-VcoDetachedPwsh -ErrorAction SilentlyContinue) {
                try {
                    New-Item -ItemType Directory -Path $EngineLogDir -Force -ErrorAction Stop | Out-Null
                } catch { }
                # Writability probe for the child's stderr target.
                $EngineProbe = $null
                try {
                    $EngineProbe = [System.IO.File]::Open($EngineErr, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)
                } catch { $EngineProbe = $null }
                if ($EngineProbe) {
                    $EngineProbe.Close()
                    # PowerShell single quotes are LITERAL ('' escapes a
                    # quote), so a path with $, spaces or backticks cannot
                    # re-parse here (the same quoting stop-codegraph-drain.ps1
                    # uses). 2> = the child's stderr ONLY, TRUNCATED per
                    # spawn (bounded by construction; stdout stays
                    # discarded), matching the .sh sibling.
                    $q = { param($v) "'" + ($v -replace "'", "''") + "'" }
                    $EngineInner = "& " + (& $q $RunPy) + " -m vco_lib.container_engine_start ensure 2> " + (& $q $EngineErr)
                    # R31 L-4: Start-VcoDetachedPwsh NEVER throws — it
                    # reports a failed spawn on stderr and returns nothing.
                    # -PassThru hands back the process object, so
                    # $EngineSpawned is set only when the wrapper really
                    # spawned, and the direct fallback below runs when it
                    # did not.
                    $EngineProc = Start-VcoDetachedPwsh -Command $EngineInner -PowerShellExe $PsExe -PassThru
                    $EngineSpawned = [bool]$EngineProc
                }
            }
        } catch { $EngineSpawned = $false }
        if (-not $EngineSpawned -and (Get-Command Start-VcoDetachedProcess -ErrorAction SilentlyContinue)) {
            # v0.2.105: the direct fallback goes through the ONE windowless
            # spawn home too (a Start-Process child gets a console window that
            # -WindowStyle Hidden only asks to hide). It reports its own
            # failure on stderr and never throws.
            Start-VcoDetachedProcess -FilePath $RunPy -ArgumentList @('-m', 'vco_lib.container_engine_start', 'ensure')
            $EngineSpawned = $true
        }
        if (-not $EngineSpawned) {
            # Last resort, only when _lib/resolve-powershell.ps1 itself could
            # not be loaded (a damaged hooks folder): plain Start-Process.
            try {
                $startArgs = @{ FilePath = $RunPy
                                ArgumentList = @('-m', 'vco_lib.container_engine_start', 'ensure')
                                WindowStyle = 'Hidden' }
                if ($IsWindows -eq $false) { $startArgs.Remove('WindowStyle') }
                Start-Process @startArgs | Out-Null
            } catch { }
        }
    }
    Start-VcoGpuSessionCheck
    exit 0
}
$Runtime = $VcoRt.runtime
# v0.2.97 (R8 follow-up, parity with the .sh sibling): the resolver answered
# the OTHER runtime because the install's record names one that is not
# installed and the other holds VCO's data (case (a) of the read-only record
# reconcile — requested_via + record_reconciled say so, the reason carries the
# story). One stdout line so the user sees what happened; nothing was written,
# the next update re-records it.
if ($VcoRt.record_reconciled) {
    Write-Output "ensure-containers: $($VcoRt.reason)"
}
# User can override the compose invocation via VCT_COMPOSE_CMD.
$ComposeCmd = if ($env:VCT_COMPOSE_CMD) { $env:VCT_COMPOSE_CMD } elseif ($VcoRt.compose) { ($VcoRt.compose -join " ") } else { "" }

# Session reconcile FIRST (v0.2.97, parity with the .sh sibling — the
# ordering rationale is there): `python -m vco_lib.service_endpoints
# reconcile --phase session --json`, run by `service_lifecycle
# session-reconcile` as a time-bounded child (8 s of this hook's budget),
# soft-failing to one stdout line. The emit site of
# `service_endpoint_unreachable`; it corrects the rows the plan below reads.
try {
    # `--if-stale 60`: once per minute across both container hooks (R7a F10).
    & $RunPy -m vco_lib.service_lifecycle session-reconcile --if-stale 60 2>$null | ForEach-Object { Write-Output $_ }
} catch { }

# The lifecycle plan: which containers, and what may be done to each
# (v0.2.97 — see the header). Loud-fail like the runtime resolver above: a
# plan that cannot be read means NOTHING is started, never a fallback to the
# old whole-stack `up -d` (which would compose-create adopted services).
$VcoLcErr = Join-Path ([System.IO.Path]::GetTempPath()) "vco-service-lifecycle.$PID.err"
$VcoLcArgs = @('-m', 'vco_lib.service_lifecycle', 'plan', '--json')
if (@($VcoRequiredContainers).Count -gt 0) { $VcoLcArgs += @('--required', (@($VcoRequiredContainers) -join ' ')) }
$VcoLc = $null
$VcoLcRc = $null
try {
    $VcoLcJson = & $RunPy @VcoLcArgs 2>$VcoLcErr
    $VcoLcRc = $LASTEXITCODE
    if ($VcoLcRc -eq 0) { $VcoLc = ($VcoLcJson | Out-String) | ConvertFrom-Json }
} catch { $VcoLc = $null }
if (-not $VcoLc) {
    $VcoLcWhy = ""
    if (Test-Path $VcoLcErr) { $VcoLcWhy = ((Get-Content $VcoLcErr -Tail 3) -join " ").Trim() }
    Remove-Item $VcoLcErr -ErrorAction SilentlyContinue
    Write-Output "ensure-containers: vco_lib.service_lifecycle plan failed (rc=$VcoLcRc): $VcoLcWhy; skipping"
    exit 0
}
Remove-Item $VcoLcErr -ErrorAction SilentlyContinue

# ---------------------------------------------------------------------------
# Windows reserved-port-range warning (v0.2.64).
#
# WinNAT / Hyper-V auto-allocate a dynamic TCP range (e.g. 11410-11509) and
# mark it EXCLUDED; any port inside can no longer be bound. VCO's default
# VCO's default local_models (11435) / code_embed (11440) ports sometimes land inside it. The
# container then shows "Up" but the host port silently fails to bind and the
# KG goes mute. The range MOVES across Windows updates/reboots, so a returning
# user can be bitten even if install worked once.
#
# This MUST stay logically identical to vco_lib/windows_reserved_ports.py
# (the install-time path) — parse `netsh int ipv4 show excludedportrange tcp`,
# test each port against the inclusive ranges, warn (or note the elevated fix).
# Warn-only here: a session-start hook must never mutate system state.
#
# Linux/macOS no-op: $IsWindows is $false on PowerShell Core off Windows
# (Windows PowerShell 5.1 has no $IsWindows automatic var → treat $null as
# "assume Windows", which is correct because 5.1 only runs on Windows).
# ---------------------------------------------------------------------------
function Test-VcoReservedPorts {
    $onWindows = (-not (Test-Path Variable:\IsWindows)) -or $IsWindows
    if (-not $onWindows) { return }

    $ollamaPort = if ($env:LOCAL_MODELS_PORT) { [int]$env:LOCAL_MODELS_PORT } else { 11435 }
    $codeEmbedPort = if ($env:CODE_EMBED_PORT) { [int]$env:CODE_EMBED_PORT } else { 11440 }
    $weaviatePort = if ($env:WEAVIATE_PORT) { [int]$env:WEAVIATE_PORT } else { 8081 }
    $targets = @(
        @{ Label = "local_models"; Port = $ollamaPort },
        @{ Label = "code_embed"; Port = $codeEmbedPort },
        @{ Label = "weaviate"; Port = $weaviatePort }
    )

    $raw = ""
    try {
        $raw = (& netsh int ipv4 show excludedportrange tcp 2>$null | Out-String)
    } catch {
        # Soft-fail: netsh missing / errored → can't confirm → do nothing.
        return
    }
    if (-not $raw) { return }

    # Parse data rows: exactly two integers per line. Header / dashes / the
    # asterisk footnote carry no bare integer pairs, so they never match.
    # Mirrors parse_excluded_ranges(): second >= first ⇒ inclusive end,
    # otherwise ⇒ a count from first (the "Number of Ports" layout).
    $ranges = @()
    foreach ($line in ($raw -split "`r?`n")) {
        if ($line -match '^\s*(\d+)\s+(\d+)\s*$') {
            $first = [int]$Matches[1]
            $second = [int]$Matches[2]
            if ($first -le 0 -or $first -gt 65535) { continue }
            if ($second -ge $first -and $second -le 65535) {
                $start = $first; $end = $second
            } else {
                $start = $first; $end = $first + [Math]::Max($second, 1) - 1
            }
            if ($end -gt 65535) { $end = 65535 }
            $ranges += ,@($start, $end)
        }
    }
    if ($ranges.Count -eq 0) { return }

    foreach ($t in $targets) {
        foreach ($r in $ranges) {
            if ($t.Port -ge $r[0] -and $t.Port -le $r[1]) {
                [Console]::Error.WriteLine("[ensure-containers] WARNING: $($t.Label) port $($t.Port) is inside a Windows reserved TCP range ($($r[0])-$($r[1])). The container will start but the host port WILL NOT bind, and the knowledge graph will go silently mute.")
                [Console]::Error.WriteLine("[ensure-containers] To fix, run this in an ELEVATED (Administrator) terminal:")
                [Console]::Error.WriteLine("    netsh int ipv4 add excludedportrange protocol=tcp startport=$($t.Port) numberofports=1 store=persistent")
                # R42 sweep: two lines, never `net stop winnat && net start
                # winnat`. This advice is introduced as "run this in an
                # ELEVATED terminal", and the elevated terminal Windows 10/11
                # opens by default is PowerShell 5.1 — which rejects `&&` as a
                # syntax error. Mirrors vco_lib/windows_reserved_ports.py.
                [Console]::Error.WriteLine("    net stop winnat")
                [Console]::Error.WriteLine("    net start winnat")
                break
            }
        }
    }
}

# ---------------------------------------------------------------------------
# Test-PidAlive :: $true if PID is a live process, $false otherwise.
# Windows: Get-Process. Cross-platform PowerShell on Linux/macOS also
# supports Get-Process; that's the canonical liveness probe here.
# ---------------------------------------------------------------------------
function Test-PidAlive {
    param([Parameter(Mandatory=$true)] $TargetPid)
    if (-not $TargetPid) { return $false }
    if ($TargetPid -eq 0 -or $TargetPid -eq "0") { return $false }
    try {
        $p = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue
        return $null -ne $p
    } catch {
        return $false
    }
}

# ---------------------------------------------------------------------------
# Get-RuncRoot :: probe likely runc-state directories. Windows podman runs
# under WSL2; the runc state lives inside the WSL filesystem (not directly
# accessible from Windows), so this is best-effort and may return $null.
# ---------------------------------------------------------------------------
function Get-RuncRoot {
    if ($env:VCT_RUNC_ROOT -and (Test-Path $env:VCT_RUNC_ROOT)) {
        return $env:VCT_RUNC_ROOT
    }
    # Windows podman desktop machines use a Hyper-V/WSL VM; runc state is
    # not addressable from Windows. Linux PowerShell hosts may reach the
    # rootless path though.
    $candidates = @(
        "/run/user/$(id -u 2>$null)/runc",
        "/run/runc",
        (Join-Path $HOME ".local/share/containers/storage/runc")
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

# ---------------------------------------------------------------------------
# Write-RecoveryLog :: append a JSON line to the recovery audit log.
# Linux/macOS PowerShell: ~/.local/state/vct/container-recovery.jsonl
# Windows: $env:LOCALAPPDATA\vct\container-recovery.jsonl
# ---------------------------------------------------------------------------
function Write-RecoveryLog {
    param(
        [string]$Container,
        [string]$Action,
        [string]$Reason
    )
    $stateDir = $null
    if ($env:LOCALAPPDATA) {
        $stateDir = Join-Path $env:LOCALAPPDATA "vct"
    } elseif ($env:XDG_STATE_HOME) {
        $stateDir = Join-Path $env:XDG_STATE_HOME "vct"
    } else {
        $stateDir = Join-Path $HOME ".local/state/vct"
    }
    try {
        if (-not (Test-Path $stateDir)) {
            New-Item -ItemType Directory -Path $stateDir -Force -ErrorAction SilentlyContinue | Out-Null
        }
        $logFile = Join-Path $stateDir "container-recovery.jsonl"
        $ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        $line = '{"timestamp":"' + $ts + '","container":"' + $Container + '","action":"' + $Action + '","reason":"' + $Reason + '"}'
        Add-Content -Path $logFile -Value $line -ErrorAction SilentlyContinue
    } catch { }
}

# ---------------------------------------------------------------------------
# Test-IsGpuService :: $true for the compose services the GPU-safe wrapper
# should bring up (local_models, code_embed).
# ---------------------------------------------------------------------------
function Test-IsGpuService {
    param([string]$Service)
    return ($Service -eq 'local_models' -or $Service -eq 'code_embed')
}

# ---------------------------------------------------------------------------
# Invoke-ComposeUpServices :: bring up EXACTLY the named compose services
# through ONE Python verb, `vco_lib.service_lifecycle up` (v0.2.100; mirrors
# compose_up_services in the .sh sibling): each service is first cleared by
# the data-identity guard (a refused one is never removed or composed, and is
# ledgered), the zombies in $script:ZombieServices are removed only AFTER
# their guard passed, and compose runs through the one retry/heal home -
# this hook never retries `--build` or spells a compose command itself. For
# GPU services the CDI-wait wrapper composes, after the verb guarded
# (`--guard-only`). Sets $script:UpCleared / UpRefused / UpRemoved. Returns
# 0 composed (or nothing left), 1 failed, 2 no compose/dir, 3 dir refused.
# Messages go straight to stdout via [Console]::Out: a function's pipeline
# output would otherwise become part of its RETURN value.
# ---------------------------------------------------------------------------
function Invoke-ComposeUpServices {
    param([bool]$Build, [string[]]$Services)
    $Services = @($Services | Where-Object { $_ })
    $script:UpCleared = @(); $script:UpRefused = @(); $script:UpRemoved = @()
    if ($Services.Count -eq 0) { return 0 }
    if ($ComposeDirRefusal) {
        [Console]::Out.WriteLine("ensure-containers: $ComposeDirRefusal")
        return 3
    }
    if (-not $ComposeCmd -or -not $ComposeDir -or -not (Test-Path $ComposeDir)) { return 2 }
    $wantsGpu = @($Services | Where-Object { Test-IsGpuService -Service $_ }).Count -gt 0
    # v0.2.113: the PowerShell wrapper. This used to start the .sh one with
    # `bash`, which on a Windows machine with WSL is WSL's: it cannot open the
    # script's path, so the GPU services never came up from this hook.
    $useWrapper = $wantsGpu -and $WrapperScript -and (Test-Path $WrapperScript)
    $pyArgs = @('-m', 'vco_lib.service_lifecycle', 'up', '--shell', '--services', ($Services -join ' '),
                '--recreate', (@($script:ZombieServices) -join ' '), '--compose-dir', $ComposeDir,
                '--compose-cmd', $ComposeCmd, '--runtime', $Runtime)
    if ($Build) { $pyArgs += '--build' }
    if ($useWrapper) { $pyArgs += '--guard-only' }
    $rc = 1
    try {
        $lines = @(& $RunPy @pyArgs)
        $rc = $LASTEXITCODE
    } catch { $lines = @(); $rc = 1 }
    foreach ($line in $lines) {
        if ($line -match "^vco_up_(cleared|refused|removed)='?(.*?)'?$") {
            $vals = @($Matches[2] -split '\s+' | Where-Object { $_ })
            switch ($Matches[1]) {
                'CLEARED' { $script:UpCleared = $vals }
                'REFUSED' { $script:UpRefused = $vals }
                'REMOVED' { $script:UpRemoved = $vals }
            }
        } elseif ($line) {
            [Console]::Out.WriteLine($line)
        }
    }
    if ($useWrapper) {
        if ($script:UpCleared.Count -eq 0) { return 0 }
        if (-not $env:VCT_STACK_WORKING_DIR) { $env:VCT_STACK_WORKING_DIR = $ComposeDir }
        $env:VCT_STACK_BUILD = if ($Build) { '1' } else { '' }
        $wrapperHost = [System.Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
        & $wrapperHost -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $WrapperScript up @($script:UpCleared) | ForEach-Object { [Console]::Out.WriteLine($_) }
        $wrapperRc = $LASTEXITCODE
        Remove-Item Env:VCT_STACK_BUILD -ErrorAction SilentlyContinue
        if ($wrapperRc -eq 0) {
            [Console]::Out.WriteLine("Ran launch-claude-mcp-stack.ps1 wrapper for: $($script:UpCleared -join ' ')")
            return 0
        }
        [Console]::Error.WriteLine("ensure-containers: wrapper invocation failed for: $($script:UpCleared -join ' ')")
        return 1
    }
    if ($rc -eq 1) { return 1 }
    return 0
}

# ---------------------------------------------------------------------------
# Clear-ZombieState :: `runc delete --force` the container's orphan OCI
# state. Touches no container record and no data.
# ---------------------------------------------------------------------------
function Clear-ZombieState {
    param([string]$Name)
    $containerId = ""
    try {
        # v0.2.105: the lookup lives in vco_lib (the ONE home, A of the
        # A>B>C rule - no PowerShell mirror of the probe here). The old
        # inline `{{.Id}}` probe worked on podman too; only
        # service_adoption's `{{json .Id}}` variant was podman-broken.
        $containerId = (& $RunPy -m vco_lib.containers container-id $Name --runtime $Runtime 2>$null | Out-String).Trim()
    } catch { }
    if (Get-Command runc -ErrorAction SilentlyContinue) {
        $runcRoot = Get-RuncRoot
        if ($runcRoot -and $containerId) {
            try {
                & runc --root $runcRoot delete --force $containerId 2>$null | Out-Null
            } catch { }
        }
    }
}

# ---------------------------------------------------------------------------
# Invoke-ZombieAction :: act on a zombie container per its lifecycle policy
# (mirrors handle_zombie in the .sh sibling).
#   recreate (VCO-managed) -> runc cleanup, and the service is queued for the
#     ONE guarded `up` below, which removes the container only after the
#     data-identity guard passed (never here: a refused recreate keeps it).
#   start (adopted / unlisted) -> runc cleanup + `start` BY NAME. Never `rm`:
#     a compose re-create would bring it back on the installer's EMPTY volume.
# ---------------------------------------------------------------------------
function Invoke-ZombieAction {
    param([string]$Name, [string]$Service, [string]$Action)

    # v0.2.50 audit F6 (2026-06-08): the zombie state-DB-desync failure
    # mode is Podman-specific (rootless conmon vanishes without writing
    # the exit event). On Docker the centralised daemon manages State.*
    # honestly; the PID-alive cross-check at the caller can fire
    # spuriously (Docker PIDs live in a VM on macOS/Windows; even on
    # Linux Docker the host-side State.Pid is semantically different
    # from podman's). Running runc delete + `docker rm --force` on a
    # healthy Docker container produces noisy unnecessary recreate
    # cycles. Mirror verify-container-ports.ps1::Test-ContainerPidAlive.
    if ($Runtime -ne "podman") { return }
    switch ($Action) {
        'recreate' {
            Clear-ZombieState -Name $Name
            # The `rm --force` (which cleans the state DB row even when the
            # OCI bundle is gone) runs inside the guarded `up` verb.
            $script:ComposeList += $Service
            $script:ZombieServices += $Service
            $script:ZombieRecreated += $Name
        }
        'start' {
            Clear-ZombieState -Name $Name
            $startOk = $false
            try {
                & $Runtime start $Name 2>$null | Out-Null
                $startOk = ($LASTEXITCODE -eq 0)
            } catch { $startOk = $false }
            if ($startOk) {
                Write-RecoveryLog -Container $Name -Action "recovered" -Reason "zombie pid; runc cleanup+start (not VCO-managed: never removed)"
                Write-Output "ensure-containers: restarted zombie container '$Name' (not VCO-managed: cleaned its runtime state and started it, never removed it)"
                $script:recovered++
            } else {
                Write-RecoveryLog -Container $Name -Action "failed" -Reason "zombie pid; start after runc cleanup failed (not VCO-managed: never removed)"
                Write-Output "ensure-containers: '$Name' is in a zombie state and could not be started; VCO does not remove a container it does not manage - check it with its owner ($Runtime start $Name)"
            }
        }
        default {
            Write-RecoveryLog -Container $Name -Action "skipped" -Reason "zombie pid; lifecycle policy leaves it alone"
        }
    }
}

$started = 0
$script:recovered = 0
# The compose services to bring up, in ONE explicit-list call at the end
# (parity with compose_list in the .sh sibling). Adopted containers never
# land here.
$script:ComposeList = @()
$script:ZombieServices = @()
$script:ZombieRecreated = @()
# v0.2.92 BLOCKER-1 (parity with needs_code_embed_build in the .sh sibling):
# code_embed is the ONE compose service BUILT from the checkout, so a stale
# image survives every update. Set only when THAT container is missing: an
# unconditional `--build` on a session-start hook would rebuild a 6 GB CUDA
# image every time any container went away.
$needsCodeEmbedBuild = $false
# v0.2.50 audit F6 (2026-06-08): zombie detection (running status with
# dead PID per Get-Process) is Podman-specific. On Docker the State.Pid
# value carries different host-side semantics (containerd PID, VM PID on
# macOS/Windows). Skip the PID-alive cross-check for non-podman runtimes
# and trust Docker's State.Status.
$ZombieDetectionEnabled = ($Runtime -eq "podman")
foreach ($policy in @($VcoLc.containers)) {
    $container = [string]$policy.container
    $service = [string]$policy.service
    if ($policy.on_missing -eq 'ignore' -and $policy.on_zombie -eq 'ignore' -and $policy.on_stopped -eq 'ignore') {
        continue  # disabled / not autostarted: VCO leaves it alone
    }
    $status = "missing"
    try {
        $status = (& $Runtime inspect $container --format '{{.State.Status}}' 2>$null | Out-String).Trim()
        if (-not $status) { $status = "missing" }
    } catch { $status = "missing" }

    if ($status -eq "running" -or $status -eq "stopping") {
        if (-not $ZombieDetectionEnabled) {
            # Docker / rootful runtime: trust State.Status.
            continue
        }
        $containerPid = "0"
        try {
            $containerPid = (& $Runtime inspect $container --format '{{.State.Pid}}' 2>$null | Out-String).Trim()
        } catch { }
        # A live `stopping` container is left to finish its teardown.
        if (Test-PidAlive -TargetPid $containerPid) { continue }
        Write-RecoveryLog -Container $container -Action "detected" -Reason "$status status with dead pid=$containerPid"
        Invoke-ZombieAction -Name $container -Service $service -Action ([string]$policy.on_zombie)
        continue
    } elseif ($status -eq "missing") {
        if ($policy.on_missing -eq 'compose') {
            $script:ComposeList += $service
            if ($service -eq 'code_embed') { $needsCodeEmbedBuild = $true }
        } elseif ($policy.on_missing -eq 'report') {
            Write-Output "ensure-containers: container '$container' does not exist; it is not VCO-managed, so VCO does not create it (see ``python -m vco_lib.service_endpoints show``)"
        }
    } elseif ($policy.on_stopped -eq 'start') {
        # Exists but stopped: start it BY NAME (managed or adopted).
        try {
            & $Runtime start $container 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { $started++ }
        } catch { }
    }
}

if ($script:ComposeList.Count -gt 0) {
    # Warn BEFORE compose-up: a reserved-range conflict makes compose-up
    # "succeed" while the host port silently never binds. Surfacing it here
    # gives the user the fix instead of a cryptic bind error / mute KG.
    Test-VcoReservedPorts
    $upRc = Invoke-ComposeUpServices -Build $needsCodeEmbedBuild -Services $script:ComposeList
    if ($upRc -eq 2) {
        if (-not $ComposeCmd) {
            [Console]::Error.WriteLine("ensure-containers: $Runtime has no compose available (tried '$Runtime compose' and standalone) -- install $Runtime-compose or the compose plugin")
        } else {
            [Console]::Error.WriteLine("ensure-containers: no compose directory found (tried VCT_COMPOSE_DIR, VCT_INFRASTRUCTURE_DIR, VCT_ORCHESTRATOR_ROOT\infrastructure, $RepoRoot\infrastructure, $RepoRoot\claude_mcp_servers) -- set VCT_INFRASTRUCTURE_DIR or VCT_ORCHESTRATOR_ROOT in .claude\env")
        }
    }
    foreach ($name in $script:ZombieRecreated) {
        if (@($script:UpRemoved) -contains $name) {
            if ($upRc -eq 0) {
                Write-RecoveryLog -Container $name -Action "recovered" -Reason "zombie pid; runc+rm+recreate (data identity proven)"
                Write-Output "ensure-containers: recovered zombie container '$name'"
                $script:recovered++
            } else {
                Write-RecoveryLog -Container $name -Action "failed" -Reason "removed; compose up failed"
            }
        } else {
            $zRunning = (& $Runtime inspect -f '{{.State.Running}}' $name 2>$null | Out-String).Trim()
            if ($zRunning -eq "true") {
                Write-RecoveryLog -Container $name -Action "left_as_is" -Reason "zombie pid; not recreated, started by name instead (a version move is made only by python install.py --update)"
            } else {
                Write-RecoveryLog -Container $name -Action "left_as_is" -Reason "zombie pid; recreate refused or not run (data identity not proven or version differs; a version move is made only by python install.py --update)"
            }
        }
    }
}
$recovered = $script:recovered

# v0.2.107: a Weaviate container VCO did not create keeps its own compose, so
# VCO cannot write a memory limit at create time. ONE Python verb
# (vco_lib.weaviate_memory, the limit's one home) applies it IN PLACE --
# `<runtime> update --memory`, never a recreate, never a restart -- and it runs
# at every ensure because an in-place limit does not survive a restart on
# podman 4.9. It does nothing for VCO's own container (its compose carries the
# limit), for a container that already has a limit, or when the user switched
# it off (VCO_WEAVIATE_FOREIGN_LIMIT=off). It prints one line only when it
# changed something or could not (`--quiet`: applied, failed, or unreadable).
& $RunPy -m vco_lib.weaviate_memory ensure-foreign-limit --quiet 2>$null | ForEach-Object { Write-Output $_ }

# v0.2.111: the model listing can stay green while every embed fails. Run ONE
# bounded real embed probe, detached like the rest of this session-start work;
# the Python verb owns the verdict, ownership, toggle, pause and rate gates.
# MUST MATCH ensure-containers.sh.
# The spawn helper lives in _lib/resolve-powershell.ps1, which the earlier
# dot-source loads only on the unresolved-runtime branch (that branch exits
# before this point), so load it here on the resolved path. A damaged hooks
# folder that lacks it falls back to a plain hidden Start-Process, as the
# engine-start block above does.
$OllamaHealthPsLib = Join-Path $ScriptDir "_lib\resolve-powershell.ps1"
if (-not (Get-Command Start-VcoDetachedProcess -ErrorAction SilentlyContinue) -and (Test-Path $OllamaHealthPsLib)) {
    try { . $OllamaHealthPsLib } catch { }
}
$OllamaHealthArgs = @('-m', 'vco_lib.local_models_ops', 'ollama-health', '--json')
if (Get-Command Start-VcoDetachedProcess -ErrorAction SilentlyContinue) {
    Start-VcoDetachedProcess -FilePath $RunPy -ArgumentList $OllamaHealthArgs -WorkingDirectory $RepoRoot
} else {
    try {
        $startArgs = @{ FilePath = $RunPy; ArgumentList = $OllamaHealthArgs
                        WorkingDirectory = $RepoRoot; WindowStyle = 'Hidden' }
        if ($IsWindows -eq $false) { $startArgs.Remove('WindowStyle') }
        Start-Process @startArgs | Out-Null
    } catch { }
}

if ($started -gt 0) { Write-Output "Started $started container(s) via $Runtime" }
if ($recovered -gt 0) { Write-Output "Recovered $recovered zombie container(s) via $Runtime" }
# v0.2.111 PN-4: the GPU session check (see Start-VcoGpuSessionCheck).
Start-VcoGpuSessionCheck
exit 0
