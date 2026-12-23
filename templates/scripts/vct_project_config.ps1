# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# v0.2.113: the .sh sibling looks for a real python3 and jq under Git Bash
# (vct_windows_tools.sh); this file parses JSON with PowerShell and needs neither.
#
# vct_project_config.ps1 — PowerShell counterpart of
# `vct_project_config.sh`. See the .sh header for the full contract;
# this file mirrors the bash version's behaviour using PowerShell-
# native primitives (Invoke-WebRequest in a portable try/catch wrapper
# that handles non-2xx responses on BOTH PS 5.1 and PS 7+).
#
# Compatibility (v0.2.53 Track H W-P1-4): supports BOTH Windows
# PowerShell 5.1 (bundled with every Win7+ install) and PowerShell 7+
# (pwsh.exe — separate install). Earlier revisions used the PS 7+ only
# `-SkipHttpErrorCheck` flag, which parse-fails on PS 5.1 and causes
# the access-matrix gate to fail closed — bricking KG writes on every
# stock Windows machine until the user manually installed pwsh 7. The
# new Invoke-HubRequest helper achieves the same "read non-2xx body
# inline" semantics by catching the WebException PS 5.1 throws and
# extracting StatusCode + body from the exception's Response property.
#
# Usage:
#   .\vct_project_config.ps1 -Project <folder> [-Field <name>]
#       Print the full config JSON for <folder>, or one field's value.
#   .\vct_project_config.ps1 -ResolveProject <folder>
#       Print the project_id (UUID) for <folder>.
#   .\vct_project_config.ps1 -HubPort
#       Print the port the hub is reached on (Get-HubPort: VCT_HUB_PORT ->
#       hub.port -> 7700). MUST MATCH the .sh `hub-port` subcommand. (The
#       SSRF guard no longer calls it: since v0.2.100 vco_lib.ssrf_url resolves
#       the hub port itself.)
#
# Exit codes (identical to bash):
#   0  success
#   1  hub unreachable
#   2  project not registered
#   3  service misconfigured (primary KG binding missing)
#   4  field not found
#   5  forbidden (403 — scoped-credential boundary refusal; NOT transient,
#      so callers must NOT env-fallback. The hub returns 403 when the
#      coarse global hub.token is presented on a per-project /env|/config
#      route (refused unconditionally since v0.2.97 removed
#      VCT_HUB_LEGACY_GLOBAL_ENV), or a token minted for a DIFFERENT
#      project is presented. Fix: present the scoped hub.token.<id> (this
#      resolver already prefers it; the hub mints one on first request).
#  64  usage error

[CmdletBinding(DefaultParameterSetName = 'Config')]
param(
    [Parameter(ParameterSetName = 'Config', Mandatory = $true, Position = 0)]
    [string]$Project,

    [Parameter(ParameterSetName = 'Config', Mandatory = $false)]
    [string]$Field,

    [Parameter(ParameterSetName = 'ResolveOnly', Mandatory = $true)]
    [string]$ResolveProject,

    [Parameter(ParameterSetName = 'HubPortOnly', Mandatory = $true)]
    [switch]$HubPort
)

# VCO-REWIRE-BEGIN: orchestrator-root-resolution
# NOTHING IS BAKED HERE, AND THAT IS THE ANSWER — not an omission.
#
# This script needs no orchestrator root: the hub owns every lookup and is
# found through $env:VCT_HUB_PORT / $env:VCT_HUB_TOKEN or through the
# hub.port / hub.token files under the VCT state dir — all resolvable at run
# time on any machine. Baking a clone path here would add a variable nothing
# reads. `tests/test_v0292_cli_root_resolution_and_prefix.py::
# TestTheShellPairDecision` pins the absence.
#
# The sentinels stay because they declare the span `vco_lib/rewire.py` owns;
# it walks this file at install time and, finding no placeholder, returns it
# byte-identical. Prior text here said this file is "kept in lockstep by the
# template-drift gate" with its .sh sibling. That gate was REMOVED in PR-39 /
# v0.2.12 and nothing enforced the claim; what IS enforced is that the pair
# both EXIST (`TestTheShellPairDecision::test_both_flavours_stay_in_lockstep`
# — a missing .ps1 sibling is a Windows outage). The two are separate
# languages and were never byte-identical to each other.
# VCO-REWIRE-END: orchestrator-root-resolution

$ErrorActionPreference = 'Stop'

# Resolver protocol version this client understands. MUST stay in
# lock-step with `RESOLVER_PROTOCOL_VERSION` in vco_lib/project_config.py
# and the bash sibling. When the hub reports a HIGHER value, we emit
# one best-effort stderr warning (forward-compat safety net) and
# continue — the hub's response shape is additive across versions.
$Script:RESOLVER_PROTOCOL_VERSION = 1

# v0.2.24-A4: schema_version drift now routes through Emit-Warning's
# cross-invocation rate-limit (suppression key keyed on hub_version, not
# on PID). The process-local one-shot guard was removed — Emit-Warning's
# JSONL-backed suppression handles dedup across the entire 5-min window.
function Test-SchemaVersionWarning {
    param([string]$Body)
    if (-not $Body) { return }
    try {
        $obj = $Body | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return
    }
    # Missing field → pre-v0.2.22 hub. No warning.
    $prop = $obj.PSObject.Properties['schema_version']
    if ($null -eq $prop) { return }
    $raw = $prop.Value
    if ($null -eq $raw) { return }
    $hubVersion = 0
    if (-not [int]::TryParse([string]$raw, [ref]$hubVersion)) {
        # Malformed value — defensive degradation, no warning, no crash.
        return
    }
    if ($hubVersion -gt $Script:RESOLVER_PROTOCOL_VERSION) {
        $line = ("[vct_project_config] WARNING: hub schema_version={0} > client RESOLVER_PROTOCOL_VERSION={1}; some fields may be unknown. Update the orchestrator clone or downgrade the hub." -f `
            $hubVersion, $Script:RESOLVER_PROTOCOL_VERSION)
        # Suppression key keyed on the OBSERVED hub version (not on PID)
        # so every hook invocation against the same drifted hub shares
        # one 5-min window.
        Emit-Warning `
            -ErrorKind "schema_version_drift" `
            -Detail ("hub_version={0} client_version={1}" -f $hubVersion, $Script:RESOLVER_PROTOCOL_VERSION) `
            -SuppressKey ("schema_version_drift_{0}" -f $hubVersion) `
            -StderrLine $line
    }
}

function Write-Err {
    param([string]$Message)
    [Console]::Error.WriteLine("[vct-project-config] $Message")
}

# ── Rate-limited fall-through warning emission ─────────────────────────
#
# Mirrors templates/scripts/vct_project_config.sh _emit_warning() and
# vco_lib/resolver_warn.py emit_warning_if_allowed(). When the script
# falls through to its env-fallback path, ONE diagnostic line is
# emitted to stderr per (pid, error_kind) per 5-min window. The
# suppression state is persisted at
#     $env:VCT_STATE_DIR\cache\resolver_warn.jsonl
# (or $HOME\.vct\cache\resolver_warn.jsonl). VCO_HOOK_DEBUG=1 bypasses.
#
# Concurrency: writes go through System.IO.FileStream with FileShare.Read
# in a tight scope as a coarse mutex; concurrent writers serialize on
# the open. We don't use [System.Threading.Mutex] because Mutex on
# Linux pwsh is process-local (not OS-wide); a file-based lock matches
# the bash flock semantics.
#
# Rotation: when the JSONL exceeds 1 MiB, truncate to most-recent 100
# rows.

function Get-RWStateDir {
    if ($Env:VCT_STATE_DIR) { return $Env:VCT_STATE_DIR }
    return (Join-Path $HOME ".vct")
}

function Get-RWCacheDir { return (Join-Path (Get-RWStateDir) "cache") }
function Get-RWJsonlPath { return (Join-Path (Get-RWCacheDir) "resolver_warn.jsonl") }
function Get-RWLockPath { return (Join-Path (Get-RWCacheDir) "resolver_warn.jsonl.lock") }

function Initialize-RWCacheDir {
    $dir = Get-RWCacheDir
    if (-not (Test-Path $dir)) {
        try { New-Item -ItemType Directory -Path $dir -Force | Out-Null } catch { }
    }
}

function Test-RWShouldSuppress {
    param([string]$Key, [long]$Now)
    $jsonl = Get-RWJsonlPath
    if (-not (Test-Path $jsonl)) { return $false }
    $marker = "`"key`":`"$Key`""
    $lastTs = $null
    try {
        $lines = Get-Content -LiteralPath $jsonl -ErrorAction Stop
    } catch { return $false }
    foreach ($line in $lines) {
        if ($line -and $line.Contains($marker)) {
            if ($line -match '"ts":(\d+)') {
                $lastTs = [long]$Matches[1]
            }
        }
    }
    if ($null -eq $lastTs) { return $false }
    $delta = $Now - $lastTs
    return ($delta -ge 0 -and $delta -lt 300)
}

function Invoke-RWMaybeRotate {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return }
    try {
        $size = (Get-Item -LiteralPath $Path).Length
    } catch { return }
    if ($size -le 1048576) { return }
    try {
        $tail = Get-Content -LiteralPath $Path -Tail 100 -ErrorAction Stop
        $tmp = "$Path.rot.tmp"
        # BOM-free on 5.1 and 7+ (review R5-8). The same write as Set-VcoUtf8Content
        # in hooks/_lib/utf8-nobom.ps1 - spelled out here because this script is
        # self-contained (its functions are also run standalone) and does not
        # dot-source hooks/_lib.
        $tailText = (@($tail) | ForEach-Object { [string]$_ + [Environment]::NewLine }) -join ''
        [System.IO.File]::WriteAllText($tmp, $tailText, (New-Object System.Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $tmp -Destination $Path -Force
    } catch {
        try { Remove-Item -LiteralPath "$Path.rot.tmp" -ErrorAction SilentlyContinue } catch { }
    }
}

function ConvertTo-RWJsonString {
    param([string]$Value)
    if ($null -eq $Value) { return "" }
    # Self-contained by design (this resolver is relocated as one file), but
    # complete: PowerShell's serializer escapes every C0 control. Strip only
    # the surrounding quotes; callers embed the result inside a JSON string.
    # Serialise a COPY: on Windows PowerShell 5.1 a string read by Get-Content
    # carries note properties on its instance (the [string] parameter keeps
    # that instance), and ConvertTo-Json would write it as an object.
    $plain = [string]::new([char[]]$Value)
    $json = ConvertTo-Json -InputObject $plain -Compress
    return $json.Substring(1, $json.Length - 2)
}

function Emit-Warning {
    # Optional overrides (v0.2.24-A4):
    #   -SuppressKey  → replaces the default "<pid>:<ErrorKind>" key.
    #                   Use when the same warning should be suppressed
    #                   ACROSS PIDs (e.g. schema_version_drift_<v>).
    #   -StderrLine   → replaces the default
    #                   "[vct] project_config: ..." line verbatim.
    param(
        [Parameter(Mandatory = $true)][string]$ErrorKind,
        [string]$Detail = '',
        [string]$SuppressKey = '',
        [string]$StderrLine = ''
    )
    $pid_ = $PID
    $consumer = Split-Path -Leaf $PSCommandPath
    if (-not $consumer) { $consumer = 'vct_project_config.ps1' }
    if ($SuppressKey) {
        $key = $SuppressKey
    } else {
        $key = "${pid_}:${ErrorKind}"
    }
    $now = [long][Math]::Floor(([DateTimeOffset]::UtcNow.ToUnixTimeSeconds()))

    Initialize-RWCacheDir

    if ($Env:VCO_HOOK_DEBUG -ne '1') {
        if (Test-RWShouldSuppress -Key $key -Now $now) { return }
    }

    # Stderr line: default fixed shape matches bash + python siblings.
    # Caller may pass -StderrLine to override (used by schema-version
    # drift so the legacy "[vct_project_config] WARNING: ..." format
    # stays stable across the rate-limit refactor).
    if ($StderrLine) {
        [Console]::Error.WriteLine($StderrLine)
    } else {
        [Console]::Error.WriteLine(
            "[vct] project_config: ${ErrorKind}: ${Detail}. Falling back to env. (rate-limited; set VCO_HOOK_DEBUG=1 to see every occurrence)"
        )
    }

    # Cap detail at 200 chars (approximation of 200 bytes for ASCII-heavy text).
    $clipped = if ($Detail.Length -gt 200) { $Detail.Substring(0, 200) } else { $Detail }
    $user = if ($Env:USER) { $Env:USER } elseif ($Env:USERNAME) { $Env:USERNAME } else { 'unknown' }

    $row = '{{"ts":{0},"pid":{1},"consumer":"{2}","consumer_pid":{1},"error_kind":"{3}","key":"{4}","detail":"{5}","user":"{6}"}}' -f `
        $now, $pid_, `
        (ConvertTo-RWJsonString $consumer), `
        (ConvertTo-RWJsonString $ErrorKind), `
        (ConvertTo-RWJsonString $key), `
        (ConvertTo-RWJsonString $clipped), `
        (ConvertTo-RWJsonString $user)

    $jsonl = Get-RWJsonlPath
    $lockPath = Get-RWLockPath
    # Coarse mutex: open the lockfile with FileShare.None so concurrent
    # writers queue. Then append to the JSONL with FileShare.Read. Wrap
    # in retry-loop (50 ms × 20) for race robustness.
    $lockStream = $null
    $attempts = 0
    while ($null -eq $lockStream -and $attempts -lt 20) {
        try {
            $lockStream = [System.IO.File]::Open(
                $lockPath,
                [System.IO.FileMode]::OpenOrCreate,
                [System.IO.FileAccess]::ReadWrite,
                [System.IO.FileShare]::None
            )
        } catch {
            Start-Sleep -Milliseconds 50
            $attempts++
        }
    }
    try {
        # BOM-free on 5.1 and 7+ (review R5-8). The same write as Add-VcoUtf8Content
        # in hooks/_lib/utf8-nobom.ps1 - spelled out here because this script is
        # self-contained (its functions are also run standalone) and does not
        # dot-source hooks/_lib.
        [System.IO.File]::AppendAllText($jsonl, $row + [Environment]::NewLine,
            (New-Object System.Text.UTF8Encoding($false)))
    } catch {
        # Append failed (disk full etc.) — warning was already emitted.
    } finally {
        if ($null -ne $lockStream) {
            try { $lockStream.Close() } catch { }
            try { $lockStream.Dispose() } catch { }
        }
    }

    Invoke-RWMaybeRotate -Path $jsonl
}

# ── Hub port discovery ──────────────────────────────────────────────────
# CORRUPT-INPUT CONTRACT (F-8) — MUST MATCH the bash sibling
# `vct_project_config.sh::hub_port` and the python sibling
# `vco_lib/hub_ensure.py::resolve_hub_port` (which `project_config` uses):
#   * a valid port is an integer in 1..65535 (`ConvertTo-HubPort`);
#   * env `VCT_HUB_PORT` set but not a valid port → ONE rate-limited stderr
#     warning (kind `hub_port_invalid`) and FALL THROUGH to `hub.port`, then
#     7700 (v0.2.97 owner ruling: the file names the running hub). NEVER
#     throw (a bare `[int]$Env:VCT_HUB_PORT` cast raised a TERMINATING error
#     that took the Windows hook host down — F-8 item #2).
#   * `hub.port` non-empty but not a valid port → warn (`hub_port_invalid`)
#     + default; UNREADABLE → warn (`hub_port_unreadable`) + default (F-8
#     item #3); absent or empty → silent default.

# The port `$Value` names as an [int], or $null when it is not an integer in
# 1..65535. Never throws.
function ConvertTo-HubPort {
    # THE value rule (R7b F9) — MUST MATCH `vco_lib.hub_ensure.parse_hub_port`
    # and every other hub-port reader (tests/fixtures/hub_port_cases.json):
    # trim C-locale whitespace at the ends, then ASCII [0-9]{1,5} in 1..65535.
    # `\d` is NOT used: .NET matches every Unicode numeral with it, and the
    # `[long]` cast of such a value then THREW under `$ErrorActionPreference =
    # 'Stop'` — this function must never throw. `-cmatch` + `\z` pin an
    # ASCII-only, whole-string match (`$` would also accept a trailing LF).
    param([string]$Value)
    if ($null -eq $Value) { return $null }
    $v = $Value.Trim([char[]]@([char]32, [char]9, [char]10, [char]11, [char]12, [char]13))
    if ($v -cmatch '\A[0-9]{1,5}\z') {
        $n = [int]::Parse($v, [System.Globalization.CultureInfo]::InvariantCulture)
        if ($n -ge 1 -and $n -le 65535) { return $n }
    }
    return $null
}

# A hub-PORT warning, through the same rate-limited emitter. R7b F25(c): the
# default Emit-Warning line ends "Falling back to env.", which is true for a
# config-resolution failure and FALSE here — a bad port falls back to
# hub.port / 7700 (the detail says which) and resolution carries on against
# the hub. MUST MATCH `_emit_port_warning` in vct_project_config.sh.
function Emit-PortWarning {
    param(
        [Parameter(Mandatory = $true)][string]$ErrorKind,
        [string]$Detail = ""
    )
    Emit-Warning -ErrorKind $ErrorKind -Detail $Detail `
        -StderrLine "[vct] project_config: ${ErrorKind}: ${Detail}. (rate-limited; set VCO_HOOK_DEBUG=1 to see every occurrence)"
}

function Get-HubPort {
    if ($Env:VCT_HUB_PORT) {
        $fromEnv = ConvertTo-HubPort $Env:VCT_HUB_PORT
        if ($null -ne $fromEnv) { return $fromEnv }
        Emit-PortWarning -ErrorKind "hub_port_invalid" `
            -Detail "VCT_HUB_PORT is not a port (1-65535); falling back to hub.port, then 7700"
    }
    $stateDir = if ($Env:VCT_STATE_DIR) { $Env:VCT_STATE_DIR } else { Join-Path $HOME ".vct" }
    $portFile = Join-Path $stateDir "hub.port"
    if (Test-Path $portFile) {
        $raw = $null
        try {
            # The WHOLE content, untrimmed here: `ConvertTo-HubPort` trims the
            # ends only, so `78 11` / a second line stays invalid. An empty
            # file reads as $null — that is "no port", not "unreadable".
            $raw = Get-Content -Raw -Path $portFile -ErrorAction Stop
        } catch {
            Emit-PortWarning -ErrorKind "hub_port_unreadable" `
                -Detail "hub.port is not readable; using default 7700"
            return 7700
        }
        if ($null -eq $raw) { $raw = "" }
        $fromFile = ConvertTo-HubPort $raw
        if ($null -ne $fromFile) { return $fromFile }
        if ($raw.Trim().Length -gt 0) {
            Emit-PortWarning -ErrorKind "hub_port_invalid" `
                -Detail "hub.port does not hold a port (1-65535); using default 7700"
        }
        # empty (whitespace-only / truncated write) → silent default.
    }
    return 7700
}

# ── Hub token discovery ─────────────────────────────────────────────────
# CORRUPT-INPUT CONTRACT (F-8) — MUST MATCH the bash sibling
# `vct_project_config.sh::hub_token` and the python sibling
# `vco_lib/project_config.py::_discover_hub` (token branch):
#   * env `VCT_HUB_TOKEN` set → used verbatim after trim (any non-empty
#     string is a legitimate token; no format to validate). v0.2.91: the
#     pin still wins on every FIRST attempt; only a PROVABLE refusal
#     (401/403) triggers the one-shot on-disk retry in `Invoke-Hub`
#     (`Get-StaleEnvFallbackToken`), disabled by VCT_HUB_TOKEN_STRICT=1.
#   * `hub.token` present but UNREADABLE → emit ONE rate-limited stderr
#     warning (kind `hub_token_unreadable`) and return $null. The token
#     has NO sane default, so unreadable/absent → "no token" → caller
#     degrades to hub_unreachable. NEVER throw (the previous
#     `Get-Content -Raw` had no try/catch — F-8 item #3).
# v0.2.76 Part 4 — PER-PROJECT TOKEN PREFERENCE (MUST MATCH the bash
# sibling `vct_project_config.sh::hub_token` and
# `vco_lib/project_config.py::_project_token`): Get-HubToken accepts an
# OPTIONAL -ProjectId. When given AND a readable `hub.token.<ProjectId>`
# exists, that scoped token is returned in preference to the global
# `hub.token`. `VCT_HUB_TOKEN` still wins over both. Falls back to the
# global token when no per-project file exists (compat window). The
# `by-path` lookup passes no id → global token; only the `/config` +
# `/env` calls pass the resolved id.
function Get-HubToken {
    param([string]$ProjectId = '')
    if ($Env:VCT_HUB_TOKEN) {
        $t = $Env:VCT_HUB_TOKEN.Trim()
        if ($t.Length -gt 0) { return $t }
    }
    $stateDir = if ($Env:VCT_STATE_DIR) { $Env:VCT_STATE_DIR } else { Join-Path $HOME ".vct" }
    if ($ProjectId) {
        $projFile = Join-Path $stateDir "hub.token.$ProjectId"
        if (Test-Path $projFile) {
            try {
                $rawP = (Get-Content -Raw -Path $projFile -ErrorAction Stop).Trim()
                if ($rawP.Length -gt 0) { return $rawP }
            } catch {
                # Unreadable per-project file → fall through to the global
                # token (compat), not a hard failure.
            }
        }
    }
    $tokenFile = Join-Path $stateDir "hub.token"
    if (Test-Path $tokenFile) {
        try {
            $raw = (Get-Content -Raw -Path $tokenFile -ErrorAction Stop).Trim()
        } catch {
            Emit-Warning -ErrorKind "hub_token_unreadable" `
                -Detail "hub.token is not readable; treating as no token"
            return $null
        }
        if ($raw.Length -gt 0) { return $raw }
    }
    return $null
}

# ── Stale-env hub-token fallback (v0.2.91, WP-D item 4) ─────────────────
#
# MUST MATCH the SSOT `vco_lib/project_config.py::_stale_env_token_fallback`
# and the mirrors in `vct_project_config.sh`, `vct_secrets_resolve.sh`,
# `vct_secrets_resolve.ps1`, `claude_mcp_servers/wrappers/_base.py`,
# `launcher/tools/vct-cli/src/main.rs` and `tools/vct-secrets/vct`.
# Locked by tests/test_stale_env_token_parity_v0291.py (the F-8
# quadruplet + the Python SSOT driven through the same fixtures).
#
# WHY: `$Env:VCT_HUB_TOKEN` wins over the file on every FIRST attempt
# (the tests/dev pin contract). But the hub regenerates `hub.token` on
# each start, so a shell that exported the token before an update
# presents a value the hub refuses — every resolve then 401s until that
# shell dies. After a PROVABLE refusal (401/403) we retry ONCE with the
# on-disk token and emit one definitive line. Nothing loops, respawns,
# or restarts; a failed retry keeps today's error path (and exit codes).

# The ONE definitive line. Byte-identical across every mirror.
$script:StaleEnvTokenMessage = 'stale VCT_HUB_TOKEN in env overridden by on-disk hub.token — run `unset VCT_HUB_TOKEN` or open a new shell'
$script:StaleEnvTokenWarned = $false

function Write-StaleEnvTokenWarning {
    # Once per process; routed through the rate-limited emitter (this
    # script's stderr policy) with an explicit line override — the
    # default "Falling back to env." shape would be a lie here, since
    # the resolution SUCCEEDED with the on-disk token.
    if (-not $script:StaleEnvTokenWarned) {
        $script:StaleEnvTokenWarned = $true
        Emit-Warning -ErrorKind "hub_token_stale_env" `
            -Detail $script:StaleEnvTokenMessage `
            -StderrLine ("[vct] project_config: hub_token_stale_env: " + $script:StaleEnvTokenMessage)
    }
}

function Get-HubTokenOnDisk {
    # Returns the ON-DISK token, IGNORING $Env:VCT_HUB_TOKEN, preserving
    # this call-site's scoped-vs-global semantics (scoped
    # `hub.token.<ProjectId>` preferred when an id is given). Returns
    # $null when nothing readable exists. NEVER warns — this is the
    # fallback probe, not the primary discovery path.
    param([string]$ProjectId = '')
    $stateDir = if ($Env:VCT_STATE_DIR) { $Env:VCT_STATE_DIR } else { Join-Path $HOME ".vct" }
    if ($ProjectId) {
        $projFile = Join-Path $stateDir "hub.token.$ProjectId"
        if (Test-Path $projFile) {
            try {
                $rawP = (Get-Content -Raw -Path $projFile -ErrorAction Stop).Trim()
                if ($rawP.Length -gt 0) { return $rawP }
            } catch {
                # Unreadable per-project file → fall through to global.
            }
        }
    }
    $tokenFile = Join-Path $stateDir "hub.token"
    if (Test-Path $tokenFile) {
        try {
            $raw = (Get-Content -Raw -Path $tokenFile -ErrorAction Stop).Trim()
            if ($raw.Length -gt 0) { return $raw }
        } catch {
            # Unreadable → treated as "no on-disk token".
        }
    }
    return $null
}

function Test-StaleEnvRetryIsDefinitive {
    # $true when a stale-env RETRY's status PROVES the fallback credential
    # was accepted. MUST MATCH the SSOT
    # `vco_lib/project_config.py::_retry_answer_is_definitive` and every
    # other mirror.
    param([int]$Status)
    if ($Status -ge 200 -and $Status -lt 300) { return $true }
    return ($Status -eq 404)
}

function Get-StaleEnvFallbackToken {
    # Returns the on-disk token to retry with, or $null to leave today's
    # path alone. Rules, in order (identical in every mirror):
    #   1. VCT_HUB_TOKEN_STRICT=1        → $null (the pin is authoritative)
    #   2. VCT_HUB_TOKEN unset/empty     → $null (nothing was pinned)
    #   3. no readable on-disk token     → $null (nothing better to try)
    #   4. on-disk == env (trimmed)      → $null (the pin is not stale)
    param([string]$ProjectId = '')
    # Trimmed, case-sensitive comparison to the literal 1 — the SSOT's
    # spelling, so a value written with a trailing newline/CR means the
    # same thing in bash, PowerShell, Rust and Python.
    if ($Env:VCT_HUB_TOKEN_STRICT -and
        $Env:VCT_HUB_TOKEN_STRICT.Trim() -ceq '1') { return $null }
    if (-not $Env:VCT_HUB_TOKEN) { return $null }
    $envTok = $Env:VCT_HUB_TOKEN.Trim()
    if ($envTok.Length -eq 0) { return $null }
    $diskTok = Get-HubTokenOnDisk -ProjectId $ProjectId
    if ($null -eq $diskTok -or $diskTok.Length -eq 0) { return $null }
    if ($diskTok -ceq $envTok) { return $null }
    return $diskTok
}

# ── HTTP helper ─────────────────────────────────────────────────────────
# Returns a hashtable: @{ Status = <int>; Body = <string> } on success,
# @{ Status = 0; Body = '' } if token is missing, or $null on connection
# failure.
#
# Compatibility (W-P1-4): works on BOTH PS 7+ (where Invoke-WebRequest
# treats non-2xx as a normal response when -SkipHttpErrorCheck is set)
# AND PS 5.1 (where Invoke-WebRequest throws WebException on 4xx/5xx and
# we extract StatusCode + body from the exception's Response property).
# We deliberately do NOT use -SkipHttpErrorCheck — that flag parse-fails
# on PS 5.1 before the cmdlet runs, taking the whole script down with
# it. The try/catch below covers both modes uniformly.
function Invoke-Hub {
    # v0.2.76 Part 4: optional -ProjectId for a per-project route
    # (`/config`, `/env`). When set, Get-HubToken prefers the scoped
    # `hub.token.<id>`. The `by-path` lookup passes no id → global token.
    param([string]$PathAndQuery, [string]$ProjectId = '')
    $port = Get-HubPort
    $token = Get-HubToken -ProjectId $ProjectId
    if ($null -eq $token) {
        return @{ Status = 0; Body = '' }
    }
    $result = Invoke-HubWithToken -PathAndQuery $PathAndQuery -Port $port -Token $token
    # v0.2.91 (WP-D item 4): a PROVABLE credential refusal is the ONLY
    # trigger for the one-shot on-disk-token retry. Every other status —
    # and a strict pin, an absent env token, an identical on-disk token,
    # a retry that is ALSO refused, or a retry that cannot complete —
    # falls through to the original result, so the exit-code contract in
    # the header is byte-identical.
    if ($null -ne $result -and ($result.Status -eq 401 -or $result.Status -eq 403)) {
        $fallback = Get-StaleEnvFallbackToken -ProjectId $ProjectId
        if ($null -ne $fallback) {
            $retry = Invoke-HubWithToken -PathAndQuery $PathAndQuery -Port $port -Token $fallback
            # ADOPT only an answer that PROVES the fallback credential
            # was accepted: 2xx, or 404 (the hub answers "no row" only
            # AFTER its auth middleware accepted the bearer — a post-auth
            # answer like a 200). Anything else — 5xx included — proves
            # nothing, so the ORIGINAL refusal stands and no definitive
            # line is emitted (v0.2.91 wave-3, MINOR-1).
            if ($null -ne $retry -and
                (Test-StaleEnvRetryIsDefinitive -Status $retry.Status)) {
                Write-StaleEnvTokenWarning
                return $retry
            }
        }
    }
    return $result
}

function Invoke-HubWithToken {
    # ONE request with an explicit bearer. Returns @{Status;Body} or
    # $null on a connection-level failure (refused / DNS / TLS).
    param([string]$PathAndQuery, [int]$Port, [string]$Token)
    $url = "http://127.0.0.1:${Port}/api/v1/${PathAndQuery}"
    $headers = @{ Authorization = "Bearer $Token" }
    # This machine is never asked through a proxy. An empty WebProxy means "direct";
    # it works in Windows PowerShell 5.1, which has no -NoProxy.
    $DirectSession = New-Object Microsoft.PowerShell.Commands.WebRequestSession -Property @{ Proxy = (New-Object System.Net.WebProxy) }
    try {
        $resp = Invoke-WebRequest -Uri $url -Method Get -UseBasicParsing `
            -Headers $headers -TimeoutSec 5 -WebSession $DirectSession `
            -ErrorAction Stop
        return @{ Status = [int]$resp.StatusCode; Body = $resp.Content }
    } catch [System.Net.WebException] {
        # PS 5.1 throws WebException for 4xx/5xx. Extract status + body
        # from the response stream. If the exception carries no Response
        # (connection-level failure: refused, DNS, TLS handshake),
        # fall through to the catch-all below.
        $webResp = $_.Exception.Response
        if ($null -eq $webResp) {
            return $null
        }
        try {
            $status = [int]$webResp.StatusCode
        } catch {
            $status = 0
        }
        $body = ''
        try {
            $stream = $webResp.GetResponseStream()
            if ($null -ne $stream) {
                $reader = New-Object System.IO.StreamReader($stream)
                try {
                    $body = $reader.ReadToEnd()
                } finally {
                    $reader.Dispose()
                }
            }
        } catch {
            # Body read failed (stream already disposed, encoding error);
            # return what we have (status was the load-bearing field).
            $body = ''
        }
        if ($status -gt 0) {
            return @{ Status = $status; Body = $body }
        }
        return $null
    } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
        # PS 7 path: HttpResponseException is the PS 7-native error type
        # thrown when -SkipHttpErrorCheck is NOT set. Same shape as the
        # WebException branch above — extract status + body.
        $psResp = $_.Exception.Response
        if ($null -eq $psResp) {
            return $null
        }
        $status = 0
        try { $status = [int]$psResp.StatusCode } catch { }
        # PS 7's $_.ErrorDetails.Message often carries the body verbatim.
        $body = ''
        try {
            if ($_.ErrorDetails -and $_.ErrorDetails.Message) {
                $body = [string]$_.ErrorDetails.Message
            }
        } catch { }
        if ($status -gt 0) {
            return @{ Status = $status; Body = $body }
        }
        return $null
    } catch {
        # Connection refused / DNS / TLS error / any other unmatched
        # exception — no response.
        return $null
    }
}

# ── Project ID resolution ───────────────────────────────────────────────
function Test-LooksLikePath {
    param([string]$Value)
    if ($Value.StartsWith("/") -or $Value.StartsWith("./") -or $Value.StartsWith("../")) { return $true }
    if ($Value.Contains("/") -or $Value.Contains("\")) { return $true }
    # Windows drive prefix: "C:..." etc.
    if ($Value.Length -ge 2 -and $Value.Substring(1, 1) -eq ":") { return $true }
    return $false
}

function Resolve-ProjectId {
    param([string]$ArgValue)
    if (-not (Test-LooksLikePath $ArgValue)) {
        return @{ ExitCode = 0; Value = $ArgValue }
    }
    $encoded = [System.Uri]::EscapeDataString($ArgValue)
    $result = Invoke-Hub "projects/by-path?path=$encoded"
    if ($null -eq $result) {
        Emit-Warning -ErrorKind "hub_unreachable" -Detail "hub unreachable; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return @{ ExitCode = 1 }
    }
    switch ($result.Status) {
        0 {
            Emit-Warning -ErrorKind "hub_unreachable" -Detail "hub.token missing; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return @{ ExitCode = 1 }
        }
        401 {
            Emit-Warning -ErrorKind "hub_unauthorized" -Detail "401 unauthorized on by-path; launcher may have restarted (token rotated). If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return @{ ExitCode = 1 }
        }
        403 {
            # by-path is NOT a per-project-token route (the flip only gates
            # /env + /config), so a 403 here is anomalous. Still label it a
            # hard forbidden refusal rather than mislabeling it
            # hub_unreachable (which would trigger a spurious env-fallback).
            Emit-Warning -ErrorKind "forbidden" -Detail "403 forbidden on by-path lookup for: $ArgValue; body=$($result.Body)"
            return @{ ExitCode = 5 }
        }
        200 {
            try {
                $obj = $result.Body | ConvertFrom-Json
            } catch {
                Emit-Warning -ErrorKind "hub_unreachable" -Detail "by-path 200 but body is not JSON; body=$($result.Body)"
                return @{ ExitCode = 2 }
            }
            if (-not $obj.id) {
                Emit-Warning -ErrorKind "hub_unreachable" -Detail "by-path 200 but no .id field; body=$($result.Body)"
                return @{ ExitCode = 2 }
            }
            return @{ ExitCode = 0; Value = $obj.id }
        }
        404 {
            Emit-Warning -ErrorKind "project_not_registered" -Detail "no project registered at path: $ArgValue"
            return @{ ExitCode = 2 }
        }
        400 {
            Emit-Warning -ErrorKind "project_not_registered" -Detail "hub rejected path query: $($result.Body)"
            return @{ ExitCode = 2 }
        }
        Default {
            Emit-Warning -ErrorKind "hub_unreachable" -Detail "hub returned status $($result.Status) for by-path lookup; body=$($result.Body)"
            return @{ ExitCode = 1 }
        }
    }
}

# ── Fetch config ────────────────────────────────────────────────────────
function Get-Config {
    param([string]$ProjectId, [string]$FieldName)
    $encodedPid = [System.Uri]::EscapeDataString($ProjectId)
    $pathAndQuery = "projects/$encodedPid/config"
    if ($FieldName) {
        $encodedField = [System.Uri]::EscapeDataString($FieldName)
        $pathAndQuery += "?key=$encodedField"
    }
    # Per-project route → pass the resolved project id so Get-HubToken
    # prefers the scoped `hub.token.<id>` (v0.2.76 Part 4).
    $result = Invoke-Hub -PathAndQuery $pathAndQuery -ProjectId $ProjectId
    if ($null -eq $result) {
        Emit-Warning -ErrorKind "hub_unreachable" -Detail "hub unreachable; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return 1
    }
    switch ($result.Status) {
        0 {
            Emit-Warning -ErrorKind "hub_unreachable" -Detail "hub.token missing; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return 1
        }
        401 {
            Emit-Warning -ErrorKind "hub_unauthorized" -Detail "401 unauthorized; launcher may have restarted (token rotated). If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return 1
        }
        403 {
            # Scoped-credential boundary refusal (v0.2.77 flip). Mirrors the
            # bash sibling's 403 arm: the hub ACCEPTED our request and knows
            # the project, but refused this bearer — the coarse global
            # hub.token on a per-project route with the compat window closed,
            # or a per-project token minted for a DIFFERENT project. HARD
            # refusal, NOT transient — do NOT env-fallback.
            Emit-Warning -ErrorKind "forbidden" -Detail "403 forbidden for project ${ProjectId}: the global hub.token is refused on /config (per-project token required) or a token for another project was presented. Present the scoped hub.token.${ProjectId} (this resolver already prefers it; the hub mints one on first request). The legacy VCT_HUB_LEGACY_GLOBAL_ENV escape hatch was removed in v0.2.97. body=$($result.Body)"
            return 5
        }
        200 {
            # Forward-compat check: warn (once, best-effort) if the
            # hub reports a higher schema_version than we understand.
            # Single-field envelopes omit `schema_version`; the helper
            # treats that as "no warning" (defensive degradation).
            try { Test-SchemaVersionWarning -Body $result.Body } catch { }
            if ($FieldName) {
                # Single-field envelope: {"<field>": <value>}. Unwrap.
                try {
                    $obj = $result.Body | ConvertFrom-Json
                } catch {
                    Emit-Warning -ErrorKind "field_decode_failed" -Detail "200 but body is not JSON; body=$($result.Body)"
                    return 4
                }
                $prop = $obj.PSObject.Properties[$FieldName]
                if ($null -eq $prop) {
                    Emit-Warning -ErrorKind "field_not_found" -Detail "field $FieldName not present in hub response; body=$($result.Body)"
                    return 4
                }
                $val = $prop.Value
                if ($null -eq $val) {
                    Emit-Warning -ErrorKind "field_decode_failed" -Detail "field $FieldName decoded null from hub response"
                    return 4
                }
                # v0.2.47 (extras): consumer-friendly render for
                # code_graph_extra_paths — array of {path, enabled,
                # last_indexed_commit?} on the wire, newline-delimited
                # paths of `enabled=true` rows on stdout. Matches the
                # bash sibling's shape so cross-OS callers see identical
                # output (shell consumers want plain paths, not JSON).
                # Empty enabled set → no stdout + exit 0.
                if ($FieldName -eq "code_graph_extra_paths") {
                    if ($val -is [System.Collections.IEnumerable] -and -not ($val -is [string])) {
                        foreach ($row in $val) {
                            if ($null -eq $row) { continue }
                            $rowEnabled = $row.PSObject.Properties["enabled"]
                            $rowPath = $row.PSObject.Properties["path"]
                            if ($null -ne $rowEnabled -and $rowEnabled.Value -eq $true `
                                -and $null -ne $rowPath -and $rowPath.Value) {
                                [Console]::Out.WriteLine([string]$rowPath.Value)
                            }
                        }
                    }
                    return 0
                }
                # v0.2.102 W5-A (M3): the three infrastructure-declaration
                # lists render one value per line (the bash sibling's shape;
                # MUST MATCH vco_lib/project_config.py::INFRA_LIST_FIELDS).
                # Empty list -> no stdout + exit 0.
                if ($FieldName -in @("external_collections", "unmanaged_containers", "ssrf_extra_local_ports")) {
                    if ($val -is [System.Collections.IEnumerable] -and -not ($val -is [string])) {
                        foreach ($item in $val) {
                            if ($null -ne $item) { [Console]::Out.WriteLine([string]$item) }
                        }
                    }
                    return 0
                }
                # Arrays / nested objects → emit compact JSON; scalars → raw.
                if ($val -is [System.Collections.IEnumerable] -and -not ($val -is [string])) {
                    [Console]::Out.Write(($val | ConvertTo-Json -Compress -Depth 8))
                } elseif ($val -is [psobject] -and -not ($val.GetType().IsPrimitive)) {
                    [Console]::Out.Write(($val | ConvertTo-Json -Compress -Depth 8))
                } else {
                    [Console]::Out.Write($val)
                }
                return 0
            } else {
                [Console]::Out.Write($result.Body)
                return 0
            }
        }
        404 {
            try {
                $obj = $result.Body | ConvertFrom-Json
                $code = $obj.error.code
            } catch { $code = "unknown" }
            switch ($code) {
                "project_not_found" {
                    Emit-Warning -ErrorKind "project_not_registered" -Detail "project $ProjectId not registered in launcher.db"
                    return 2
                }
                "field_not_found" {
                    Emit-Warning -ErrorKind "field_not_found" -Detail "field $FieldName not in config for project $ProjectId"
                    return 4
                }
                Default {
                    Emit-Warning -ErrorKind "field_not_found" -Detail "hub 404 with unknown code $code; body=$($result.Body)"
                    return 4
                }
            }
        }
        503 {
            Emit-Warning -ErrorKind "service_misconfigured" -Detail "503 for project $ProjectId (primary KG binding missing — fix in launcher GUI)"
            return 3
        }
        400 {
            Emit-Warning -ErrorKind "field_not_found" -Detail "hub rejected request: $($result.Body)"
            return 4
        }
        Default {
            Emit-Warning -ErrorKind "hub_unreachable" -Detail "hub returned status $($result.Status); body=$($result.Body)"
            return 1
        }
    }
}

# ── Main ────────────────────────────────────────────────────────────────
if ($PSCmdlet.ParameterSetName -eq 'HubPortOnly') {
    [Console]::Out.WriteLine([string](Get-HubPort))
    exit 0
}

if ($PSCmdlet.ParameterSetName -eq 'ResolveOnly') {
    $resolved = Resolve-ProjectId -ArgValue $ResolveProject
    if ($resolved.ExitCode -ne 0) {
        exit $resolved.ExitCode
    }
    [Console]::Out.Write($resolved.Value)
    exit 0
}

$resolved = Resolve-ProjectId -ArgValue $Project
if ($resolved.ExitCode -ne 0) {
    exit $resolved.ExitCode
}
$rc = Get-Config -ProjectId $resolved.Value -FieldName $Field
exit $rc
