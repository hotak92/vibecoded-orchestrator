# Parity: kept in step with verify-container-ports.sh (this file's UTF-8 BOM serves
# Windows PowerShell 5.1 only and has no Bash-side counterpart; every
# behaviour must match the verify-container-ports.sh sibling).
# Parity-touch 2026-12-13 (v0.2.111): the .sh sibling dropped its private
# json_str for the shared _lib/json-escape.sh (a carriage return was lost,
# other control characters written raw). No .ps1-side change: this file
# already builds the same row with ConvertTo-Json, which escapes them.
# Scrub sensitive env vars before any subprocess
# Canonical list: _lib/scrub-env.ps1; the inline list is the fallback for a missing lib.
if ([System.IO.File]::Exists("$PSScriptRoot/_lib/scrub-env.ps1")) { . "$PSScriptRoot/_lib/scrub-env.ps1"; Invoke-VctScrubSecretEnv } else {
foreach ($v in 'SUPABASE_KEY','SUPABASE_URL','GITHUB_TOKEN','GH_TOKEN','OPENAI_API_KEY','ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','AWS_ACCESS_KEY_ID','TELEGRAM_BOT_TOKEN','POSTGRES_PASSWORD','VERCEL_TOKEN','CLAUDE_API_KEY') {
    if (Test-Path "Env:$v") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
}
}
if ($env:VCT_DISABLE_HOOKS) { exit 0 }
# verify-container-ports.ps1 — host-side container-port watchdog (2026-05-08).
#
# PowerShell sibling of verify-container-ports.sh. Engine-agnostic:
# detects "container says running but host port doesn't answer" for
# both podman (state-DB desync) and docker (silent app-level crash).
# Recovery is engine-specific: podman → guarded remove + compose up; docker
# → restart.
#
# Engine selection: $env:VCT_CONTAINER_RUNTIME wins; otherwise prefer
# podman (project convention), fall back to docker.
#
# Bypass: $env:VCT_SKIP_PORT_WATCHDOG = "1"
# Verbose: $env:VCT_PORT_WATCHDOG_VERBOSE = "1"
#
# Log: every run appends ONE JSON line to
# <project>/.claude/logs/container_port_check.jsonl (<project> =
# $env:CLAUDE_PROJECT_DIR, else the project this hook is installed in):
# timestamp, runtime, each service's result (healthy | slow | zombie |
# absent, with the container and port) and the action taken (none | skipped
# + reason | waiting_for_session_lock | lock_busy | recovered + what was
# done to each zombie). A run that finds a zombie re-runs itself detached
# under the session lock, so it writes the detection line and the re-run
# writes the recovery line.
# Soft-fail: a log that cannot be written never changes what the hook does.
# MUST MATCH the record verify-container-ports.sh writes.

. "$PSScriptRoot/_lib/stderr-cap.ps1"
# R10 J5: the detached record-boot-refusal spawn below goes through the ONE
# guarded spawn home (argument quoting, hidden window, soft-fail).
. "$PSScriptRoot/_lib/resolve-powershell.ps1"

if ($env:VCT_SKIP_PORT_WATCHDOG -eq "1") { return }

# ── The run log (see the header) ─────────────────────────────────────────
$PortCheckProject = if ($env:CLAUDE_PROJECT_DIR) { $env:CLAUDE_PROJECT_DIR } else { Join-Path $PSScriptRoot "..\.." }
$PortCheckLog = Join-Path $PortCheckProject ".claude/logs/container_port_check.jsonl"
$script:LogRuntime = ""
$script:LogContainers = [System.Collections.ArrayList]::new()
$script:LogRecovery = [System.Collections.ArrayList]::new()
function Get-VcoServiceOf {
    param([string]$Name)
    if ($Name -like "*weaviate*") { return "weaviate" }
    if ($Name -like "*local_models*") { return "local_models" }
    if ($Name -like "*ollama*") { return "local_models" }
    if ($Name -like "*code_embed*") { return "code_embed" }
    return ""
}
function Add-VcoLogContainer {
    param([string]$Name, [int]$Port, [string]$Result)
    [void]$script:LogContainers.Add(@{ service = (Get-VcoServiceOf $Name); container = $Name; port = $Port; result = $Result })
}
function Add-VcoLogRecovery {
    param([string]$Name, [string]$Action, [string]$Detail = "")
    [void]$script:LogRecovery.Add([ordered]@{ container = $Name; service = (Get-VcoServiceOf $Name); action = $Action; detail = $Detail })
}
function Write-VcoPortCheckLog {
    param([string]$Action, [string]$Reason = "")
    try {
        # The per-service summary: the most telling state of the service's
        # watched containers (zombie > slow > healthy); absent when none runs.
        $services = [ordered]@{}
        foreach ($svc in @("weaviate", "local_models", "code_embed")) {
            $best = $null
            $rank = 0
            foreach ($c in $script:LogContainers) {
                if ($c.service -ne $svc) { continue }
                $rk = switch ($c.result) { "zombie" { 3 } "slow" { 2 } "healthy" { 1 } default { 0 } }
                if ($rk -gt $rank) { $rank = $rk; $best = $c }
            }
            if ($best) {
                $services[$svc] = [ordered]@{ result = $best.result; container = $best.container; port = [int]$best.port }
            } else {
                $services[$svc] = [ordered]@{ result = "absent" }
            }
        }
        $record = [ordered]@{
            timestamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'")
            hook      = "verify-container-ports"
            runtime   = [string]$script:LogRuntime
            services  = $services
            action    = $Action
        }
        if ($Reason) { $record.reason = $Reason }
        if ($script:LogRecovery.Count -gt 0) { $record.recovery = @($script:LogRecovery.ToArray()) }
        $line = ConvertTo-Json -InputObject $record -Compress -Depth 6
        $dir = Split-Path $PortCheckLog -Parent
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force -ErrorAction Stop | Out-Null }
        [System.IO.File]::AppendAllText($PortCheckLog, $line + "`n")
    } catch { }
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
    Write-Output "verify-container-ports: no Python interpreter for vco_lib.containers (broken VCO install?); skipping"
    Write-VcoPortCheckLog -Action "skipped" -Reason "no Python interpreter for vco_lib (broken VCO install?)"
    return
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
if (-not $VcoRt) {
    $VcoRtWhy = ""
    if (Test-Path $VcoRtErr) { $VcoRtWhy = ((Get-Content $VcoRtErr -Tail 3) -join " ").Trim() }
    Remove-Item $VcoRtErr -ErrorAction SilentlyContinue
    Write-Output "verify-container-ports: vco_lib.containers resolve failed (rc=$VcoRtRc): $VcoRtWhy; skipping"
    Write-VcoPortCheckLog -Action "skipped" -Reason "vco_lib.containers resolve failed (rc=$VcoRtRc)"
    return
}
Remove-Item $VcoRtErr -ErrorAction SilentlyContinue
# v0.2.92 BLOCKER-4 + MAJOR-6: the resolver REFUSES a pinned-but-unusable
# runtime (podman and docker have per-runtime named volumes, so driving the
# one the user did not pin brings the stack up EMPTY) and hands back the
# refusal as its reason. Report it on STDOUT, not stderr: a SessionStart
# hook's stderr is not surfaced to the user when the hook exits 0 - only
# stdout is injected as session context, and an unread report is not a report.
if ($VcoRt.state -ne "resolved") {
    # Probe-only watchdog: quiet on a plain "no runtime" host (ensure-containers
    # already said it), but a REFUSED PIN is a user action, so it is reported.
    if ($VcoRt.requested) {
        Write-Output "verify-container-ports: $($VcoRt.reason); skipping"
        # R9 H4/H7 (parity with the .sh sibling): also in the ledger. R10 J5:
        # FIRED DETACHED, never waited for - the record can sit on the ledger
        # lock a 10 s-bound update holds after a resolve that already spent
        # up to ~30 s probing, and the sum passes this hook's 30 s budget
        # (Claude Code would discard the refusal line above with the rest of
        # the output). Start-VcoDetachedProcess = the ONE guarded spawn home
        # (argument quoting, hidden window, soft-fail); the CLI bounds itself
        # and writes only an installed clone's ledger.
        # R11 L4: ONE fixed per-user file, TRUNCATED each spawn (Start-Process
        # redirect overwrites) — the per-PID pair used to leave two files in
        # %TEMP% per refused-pin session. The null device the .sh sibling uses
        # is NOT reachable here: Start-Process rejects identical
        # -RedirectStandard* paths on every edition and the helper's divert
        # would fabricate `/dev/null.err` / `NUL.err`, so a fixed truncated
        # pair (`.log` + `.log.err`) is the closest leak-free equivalent.
        $RecOut = Join-Path ([System.IO.Path]::GetTempPath()) "vco-record-refusal.log"
        [void](Start-VcoDetachedProcess -FilePath $RunPy `
            -ArgumentList @('-m', 'vco_lib.runtime_reconcile', 'record-boot-refusal',
                            '--source', 'session', '--reason', [string]$VcoRt.reason) `
            -RedirectStandardOutput $RecOut -RedirectStandardError "$RecOut.err")
    }
    Write-VcoPortCheckLog -Action "skipped" -Reason $(if ($VcoRt.reason) { [string]$VcoRt.reason } else { "no usable container runtime" })
    return
}
$runtime = $VcoRt.runtime
$script:LogRuntime = $runtime
# R9 H5 (parity with the .sh sibling, whose `eval` of `resolve --shell` applies
# it): a runtime found only in the usual install locations
# (vco_lib/tool_search_dirs.toml) comes with the PATH that reaches it by name.
if ($VcoRt.search_path) { $env:PATH = [string]$VcoRt.search_path }
# Compose driver as an argv array.
$composeArgs = if ($VcoRt.compose) { @($VcoRt.compose) } else { @($runtime, "compose") }

# v0.2.97 (R7a F10, parity with the .sh sibling — the rationale is there):
# detection runs unlocked; a zombie is recovered only under the per-user
# session lock shared with ensure-containers, after the session reconcile,
# and detection is REPEATED under the lock (ensure-containers may have
# recovered it meanwhile). Ports are the rows' (the plan), not literals.
function Read-VcoLifecyclePlan {
    try { return ((& $RunPy -m vco_lib.service_lifecycle plan --json 2>$null | Out-String) | ConvertFrom-Json) } catch { return $null }
}
$lcPlan = Read-VcoLifecyclePlan
function Get-VcoProbePort {
    param([string]$Service, [int]$Default)
    if ($lcPlan -and $lcPlan.services -and $lcPlan.services.$Service -and $lcPlan.services.$Service.port) {
        return [int]$lcPlan.services.$Service.port
    }
    return $Default
}

# Container | host_port | probe_kind | probe_endpoint
#
# v0.2.15 maintainer-leak fix: stopped hardcoding weaviate_claude /
# ollama_claude / code_embed_claude — those names only ever existed
# on the maintainer's own pre-VCO machine. Real VCO installs use
# vco_*. We row-expand each service across every known historical name
# (canonical → v0.1.x unprefixed → maintainer-era), and the
# Test-ContainerRunning check below skips rows whose container doesn't
# exist. This makes the hook portable across all generations of VCO
# install without removing recovery support for users on legacy names.
#
# Authoritative registry lives in vco_lib/containers.py (Python) and
# templates/hooks/_lib/container-names.{sh,ps1} (shell). Sync this list
# when those change — the test_pr2_templates_portability tests pin
# them together.
function Get-VcoWatchList {
    $wv = Get-VcoProbePort -Service "weaviate" -Default 8081
    $ol = Get-VcoProbePort -Service "local_models" -Default 11435
    $ce = Get-VcoProbePort -Service "code_embed" -Default 11440
    return @(
    # Weaviate — canonical first
    @{ Name = "vco_weaviate";        Port = $wv; Kind = "http"; Endpoint = "/v1/meta" }
    @{ Name = "weaviate";            Port = $wv; Kind = "http"; Endpoint = "/v1/meta" }
    @{ Name = "weaviate_claude";     Port = $wv; Kind = "http"; Endpoint = "/v1/meta" }
    # Local model server (`local_models` service; llama-server since v0.2.111).
    # /v1/models: the one listing it AND an adopted Ollama answer — MUST
    # MATCH vco_lib.service_adoption.HEALTH_PATHS["local_models"].
    @{ Name = "vco_local_models";    Port = $ol; Kind = "httpkey"; Endpoint = "/v1/models" }
    @{ Name = "vco_ollama";          Port = $ol; Kind = "httpkey"; Endpoint = "/v1/models" }
    @{ Name = "ollama";              Port = $ol; Kind = "httpkey"; Endpoint = "/v1/models" }
    @{ Name = "ollama_claude";       Port = $ol; Kind = "httpkey"; Endpoint = "/v1/models" }
    # Code-embedding service
    @{ Name = "vco_code_embed";      Port = $ce; Kind = "tcp";  Endpoint = "" }
    @{ Name = "vct_code_embed";      Port = $ce; Kind = "tcp";  Endpoint = "" }
    @{ Name = "code_embed";          Port = $ce; Kind = "tcp";  Endpoint = "" }
    @{ Name = "code_embed_claude";   Port = $ce; Kind = "tcp";  Endpoint = "" }
    # NOTE: v0.2.50 audit F3 (2026-06-08) — the `model_router_claude;11436`
    # row that previously lived here was a maintainer-machine leak (same
    # shape as the `_claude` suffix family v0.2.15 already cleaned up
    # for weaviate/ollama/code_embed). There is no canonical
    # `vco_model_router` service in compose or install.py; the model-
    # router runs only on the maintainer's host. Drop the row to stop
    # this hook from polling port 11436 on every install.
    )
}

$verbose = ($env:VCT_PORT_WATCHDOG_VERBOSE -eq "1")

# This machine is never asked through a proxy. An empty WebProxy means "direct";
# it works in Windows PowerShell 5.1, which has no -NoProxy.
$DirectSession = New-Object Microsoft.PowerShell.Commands.WebRequestSession -Property @{ Proxy = (New-Object System.Net.WebProxy) }

function Test-PortHttp {
    param([int]$Port, [string]$Endpoint)
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port$Endpoint" -TimeoutSec 3 -UseBasicParsing -WebSession $DirectSession -ErrorAction Stop
        return $resp.StatusCode -ge 200 -and $resp.StatusCode -lt 400
    } catch {
        return $false
    }
}

# v0.2.111 NETX: the local model server's key FILE (its path has ONE home,
# vco_lib.local_model_server.api_key); the listing needs the key (only
# /health is public). The key is read in-process, never put in argv. No
# readable key -> the local-models rows are not probed, with the fix named.
$LmKeyFile = ""
try { $LmKeyFile = ((& $RunPy -m vco_lib.local_model_server.api_key path 2>$null | Out-String).Trim()) } catch { $LmKeyFile = "" }
if (-not $LmKeyFile -or -not (Test-Path -LiteralPath $LmKeyFile -PathType Leaf)) {
    Write-Output "verify-container-ports: the local model server API key $LmKeyFile is not readable - run python install.py --update; its port is not probed"
    $LmKeyFile = ""
}

function Test-PortHttpKey {
    param([int]$Port, [string]$Endpoint)
    if (-not $LmKeyFile) { return $false }
    try {
        $key = (Get-Content -LiteralPath $LmKeyFile -Raw -ErrorAction Stop).Trim()
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port$Endpoint" -TimeoutSec 3 -UseBasicParsing -WebSession $DirectSession `
            -Headers @{ Authorization = "Bearer $key" } -ErrorAction Stop
        return $resp.StatusCode -ge 200 -and $resp.StatusCode -lt 400
    } catch {
        return $false
    }
}

function Test-PortTcp {
    param([int]$Port)
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $task = $client.ConnectAsync("127.0.0.1", $Port)
        if ($task.Wait(3000)) {
            $client.Close()
            return $true
        }
        return $false
    } catch {
        return $false
    }
}

function Test-ContainerRunning {
    param([string]$Name)
    $names = & $runtime ps --filter "name=^$Name`$" --format "{{.Names}}" 2>$null
    return $names -contains $Name
}

# Tells real "running" from a zombie state-DB entry. The rule (only where the
# engine runs on this very host) has ONE home, shared with ensure-containers.
. (Join-Path $LibDir "container-pid.ps1")
function Test-ContainerPidAlive {
    param([string]$Name)
    $pidStr = (& $runtime inspect $Name --format "{{.State.Pid}}" 2>$null | Out-String).Trim()
    return Test-VcoContainerPidAlive -Runtime $runtime -ContainerPid $pidStr -Container $Name
}

function Find-VcoZombies {
$zombies = @()
$script:healthy = 0
$script:absent = 0
$script:LogContainers.Clear()

foreach ($entry in (Get-VcoWatchList)) {
    $name = $entry.Name
    $port = $entry.Port
    $kind = $entry.Kind
    $endpoint = $entry.Endpoint

    if (-not (Test-ContainerRunning $name)) {
        $script:absent++
        if ($verbose) { Write-Output "verify-container-ports: $name not running (skip)" }
        continue
    }

    # A dead main PID is a zombie whatever its port says; the port is probed
    # only for a live (or uncheckable) PID (parity with the .sh sibling).
    if (Test-ContainerPidAlive $name) {
        $ok = if ($kind -eq "http") { Test-PortHttp $port $endpoint }
              elseif ($kind -eq "httpkey") { Test-PortHttpKey $port $endpoint }
              else { Test-PortTcp $port }
        if ($ok) {
            $script:healthy++
            Add-VcoLogContainer -Name $name -Port $port -Result "healthy"
            if ($verbose) { Write-Output "verify-container-ports: $name :$port OK" }
        } else {
            Add-VcoLogContainer -Name $name -Port $port -Result "slow"
            if ($verbose) { Write-Output "verify-container-ports: $name :$port slow (PID alive, starting up?)" }
        }
        continue
    }

    Add-VcoLogContainer -Name $name -Port $port -Result "zombie"
    $zombies += @{ Name = $name; Port = $port }
}
return ,$zombies
}

$zombies = Find-VcoZombies
if ($zombies.Count -eq 0) {
    if ($verbose) { Write-Output "verify-container-ports: $($script:healthy) healthy, $($script:absent) absent, 0 zombies" }
    Write-VcoPortCheckLog -Action "none"
    return
}
# Recover only under the session lock, after the reconcile, on a repeated
# detection (see the header of this section).
. (Join-Path $LibDir "session-lock.ps1")
# R8 G3 (parity with the .sh sibling): recovery runs DETACHED, so the 30 s
# timeout's kill never reaches the lock holder mid-recovery; the detached
# run repeats detection, then takes the lock.
if (-not $env:VCO_SESSION_DETACHED) {
    Write-VcoPortCheckLog -Action "waiting_for_session_lock"
    Invoke-VcoSessionHookDetached -RunPy $RunPy -Hook "verify-container-ports" -ScriptPath $PSCommandPath
    return
}
$VcoSessionLock = Enter-VcoSessionLock -RunPy $RunPy -WaitSeconds 15
if (-not $VcoSessionLock.Held) {
    Write-Output "verify-container-ports: $($zombies.Count) zombie container(s) seen, but ensure-containers still holds the session lock; not recovered here (the next session re-checks)"
    Write-VcoPortCheckLog -Action "lock_busy" -Reason "ensure-containers held the session lock"
    return
}
# Exit 5 = the rows are not known to be current: nothing is removed on them.
& $RunPy -m vco_lib.service_lifecycle session-reconcile --if-stale 60 --require-fresh 2>$null | ForEach-Object { Write-Output $_ }
$rowsChecked = ($LASTEXITCODE -eq 0)
$lcPlan = Read-VcoLifecyclePlan
$zombies = Find-VcoZombies
if ($zombies.Count -eq 0) {
    if ($verbose) { Write-Output "verify-container-ports: recovered meanwhile (ensure-containers); nothing to do" }
    Write-VcoPortCheckLog -Action "none"
    return
}

Write-Output "🩺 Container port-binding watchdog: $($zombies.Count) zombie state(s) detected"
Write-Output "   (container says 'running' but host port is unbound AND container PID is dead)"

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
# The compose dir: ONE home, _lib/compose-dir.ps1 (shared with
# ensure-containers; parity with the .sh sibling) - the installer's
# infrastructure\ first. v0.2.100 (L1-F17): a directory whose parent is not
# the orchestrator clone is REFUSED.
. (Join-Path $PSScriptRoot "_lib\compose-dir.ps1")
$VcoComposeDir = Resolve-VcoComposeDir -RepoRoot $projectRoot
$composeDir = $VcoComposeDir.Dir
$composeDirRefusal = $VcoComposeDir.Refusal

# v0.2.97 (plan invariant I1 + the zombie gate, parity with the .sh
# sibling): only a VCO-managed service (launcher.db service_endpoints plan,
# re-read above after the reconcile) is removed and re-created - by
# `python -m vco_lib.service_lifecycle up --recreate` (v0.2.100 AD-4), which
# removes it only AFTER the data-identity guard proved compose mounts its
# live data, and composes that ONE service with `--no-deps` through the one
# retry/heal home. An adopted container, or one
# whose service has no row yet, is never removed. No readable plan ->
# nothing is re-created.

foreach ($z in $zombies) {
    $name = $z.Name
    $port = $z.Port
    Write-Output "   → recovering $name (port :$port) via $runtime"
    if ($runtime -eq "podman") {
        if (-not $lcPlan) {
            Write-Output "     ! the service_endpoints plan could not be read - $name left as is (manual: $runtime start $name)"
            Add-VcoLogRecovery -Name $name -Action "left_as_is" -Detail "the service_endpoints plan could not be read"
            continue
        }
        $policy = @($lcPlan.containers | Where-Object { $_.container -eq $name }) | Select-Object -First 1
        if (-not $policy -or $policy.on_zombie -ne 'recreate') {
            # Not VCO-managed (adopted / unlisted / no row yet - ownership
            # unknown): ensure-containers cleans its orphan runtime state and
            # starts it BY NAME; never removed.
            Write-Output "     ! $name is not VCO-managed - never removed or re-created here (manual: $runtime start $name)"
            Add-VcoLogRecovery -Name $name -Action "left_as_is" -Detail "not VCO-managed"
            continue
        }
        if (-not $rowsChecked) {
            # The session reconcile did not complete: the row may be stale.
            Write-Output "     ! the service_endpoints rows could not be re-checked this session - $name left as is (manual: $runtime start $name)"
            Add-VcoLogRecovery -Name $name -Action "left_as_is" -Detail "the service_endpoints rows could not be re-checked"
            continue
        }
        $service = [string]$policy.service
        # Podman state-DB desync: remove + recreate (`podman restart` is a
        # no-op because Podman thinks the container is alive) - through the
        # ONE guarded verb, never an `rm` here.
        if ($composeDirRefusal) {
            Write-Output "     ! $composeDirRefusal ($name left as is)"
            Add-VcoLogRecovery -Name $name -Action "left_as_is" -Detail "compose dir is not the orchestrator's infrastructure/"
            continue
        }
        if (-not $composeDir) {
            Write-Output "     ! could not auto-detect the compose dir - $name left as is (set VCT_ORCHESTRATOR_ROOT; manual: $runtime start $name)"
            Add-VcoLogRecovery -Name $name -Action "left_as_is" -Detail "no compose directory found"
            continue
        }
        $upRc = 1
        try {
            $upOut = @(& $RunPy -m vco_lib.service_lifecycle up --shell --services $service `
                --recreate $service --compose-dir $composeDir --compose-cmd ($composeArgs -join ' ') `
                --runtime $runtime 2>&1)
            $upRc = $LASTEXITCODE
        } catch { $upOut = @("$_"); $upRc = 1 }
        foreach ($line in $upOut) {
            $text = [string]$line
            if ($text -and $text -notmatch '^vco_up_') { Write-Output "     $text" }
        }
        switch ($upRc) {
            0 { Add-VcoLogRecovery -Name $name -Action "recreated" -Detail "service_lifecycle up --recreate $service" }
            3 { Add-VcoLogRecovery -Name $name -Action "left_as_is" -Detail "recreate refused: data identity not proven" }
            default { Add-VcoLogRecovery -Name $name -Action "failed" -Detail "service_lifecycle up exited $upRc" }
        }
    } else {
        # Docker silent-crash: state DB is reliable, so the app inside
        # has wedged. Restart cycles PID 1 and is enough.
        & $runtime restart $name *>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Output "     ! $runtime restart $name failed; manual: $runtime logs $name"
            Add-VcoLogRecovery -Name $name -Action "failed" -Detail "$runtime restart failed"
        } else {
            Add-VcoLogRecovery -Name $name -Action "restarted"
        }
    }
}
Write-VcoPortCheckLog -Action "recovered"

Write-Output "   recovery complete; first KG/local-model call may take 20-30s while services warm up"
