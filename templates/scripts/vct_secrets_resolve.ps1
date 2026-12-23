# Parity: kept in step with vct_secrets_resolve.sh - every behaviour must
# match the .sh sibling (an empty-string hub value is a miss, exit 4,
# on both sides).
# vct_secrets_resolve.ps1 — agent-facing secret resolver. PowerShell
# counterpart of `vct_secrets_resolve.sh`.
# v0.2.113: the .sh sibling looks for a real python3 and jq under Git Bash
# (vct_windows_tools.sh); this file parses JSON with PowerShell and needs neither.
#
# ONE RESOLUTION CHAIN (v0.2.73 unification — MUST MATCH the other two
# implementations: `templates/scripts/vct_secrets_resolve.sh` and
# `vco_lib/agent_secrets.py::get`; keep tier order, fall-through rules,
# and the tier-3 parsing rule identical across all three):
#
#   Tier 1  vct-hub  GET /api/v1/projects/{id}/env?key=NAME
#           (OS-keychain values, per-(secret x requester) active-flag
#           gated -- the launcher's permission matrix).
#   Tier 2  file store  $Env:VCT_SECRETS_DIR (default ~\.vct-secrets):
#           projects\<NAME>\<key>  ->  shared\<key>.
#   Tier 3  the project's own `.env` -- READ-ONLY, lowest priority.
#           Only consulted when the first arg is a FOLDER (a bare
#           project id gives no folder to read; tier 3 is skipped and
#           the miss diagnostic says so).
#
# Fall-through: tier 1 -> 2 on hub unreachable / project not registered /
# 401 / key_not_active (undeclared or not granted) / key_paused (v0.2.101:
# the key EXISTS but is paused for this requester -- the file store is an
# independent store, so the chain behaviour is the same) / 403 forbidden /
# 503 keychain_locked | keychain_error | keychain_unavailable (the OS keychain is
# locked/unreadable/temporarily unavailable -- the file store
# never depended on it, so a locked keychain must not strand a file-store
# key); tier 2 -> 3 on file absent/unreadable. All-miss -> non-zero exit
# preserving the tier-1 exit-code contract below (exit 3
# `key_not_active`/`key_paused` only after tiers 2 and 3 also missed).
# Errors name the KEY and the tiers consulted -- NEVER the value.
#
# Tier-3 parsing rule (identical x3): line-oriented; accept `KEY=VALUE`
# and `export KEY=VALUE`; strip one matching pair of single/double
# quotes; NO variable expansion, NO command substitution; first match
# wins. The value is never logged, cached to disk, or re-exported into
# any VCO-written file.
#
# No caching in this script. The hub is the source-of-truth: a pause applies
# to the next call (the active flag is re-read on every request). A value
# rotated or removed in the launcher can still be served for up to 30 s, the
# hub's in-process value cache (VCT_HUB_SECRET_CACHE_SECS, see
# docs/CONFIGURATION.md). Must match the bash sibling's note.
#
# Usage:
#   .\vct_secrets_resolve.ps1 <project_id_or_folder> <secret_key>
#       Print the value of <secret_key> on stdout. Exits with:
#         0  success
#         1  hub unreachable
#         2  project not registered
#         3  key not active for this project
#         4  key not found in hub response
#         5  forbidden (hub refused the token on /env; scoped token required)
#         6  keychain locked/unreadable (hub 503 keychain_locked or
#            keychain_error; on Linux, click Unlock keychain in the launcher
#            or use your desktop's Passwords app; on macOS, use Keychain
#            Access; then retry)
#         7  secret store UNAVAILABLE, retryable (v0.2.102): the hub is
#            running but did not answer in time (timeout, dropped
#            connection, a 5xx) or its keychain is temporarily unavailable
#            (hub 503 keychain_unavailable). The key may well exist -- retry;
#            never add it again. Tier 1 is retried ONCE before this code.
#       Non-zero codes mean the key ALSO missed the file store and the
#       project `.env`.
#
#   .\vct_secrets_resolve.ps1 -SharedOnly <project_id_or_folder> <secret_key>
#     (through `pwsh -File`, whose argument parser binds a leading `-`-
#     token as a parameter — so the flag is a switch there)
#   .\vct_secrets_resolve.ps1 --shared-only <project_id_or_folder> <secret_key>
#     (via -Command / in-shell invocation, byte-matching the .sh sibling)
#       (v0.2.98) Both spellings are ONE mode: the single-key chain MINUS
#       two legs, for VCO's OWN consumers (embeddings, gateway, codegraph,
#       hooks) — they must resolve only VCO's slot and never read a
#       project's key; a project's key is the project's. Tier 1 (hub) is
#       UNCHANGED — same route, same requester project, same exit codes.
#       The pause matrix decides what the HUB answers, not whether the
#       chain stops: a hub refusal (key_not_active) falls through to the
#       file store exactly as it does in the full chain, and exit 3 on an
#       all-miss reports TIER 1's refusal — which the hub itself cannot
#       tell apart from "never declared". Tier 2 reads shared\<key> ONLY
#       (the projects\<NAME>\<key> leg is not consulted); tier 3 (the
#       project's own `.env`) is not consulted at all, even when the
#       first arg is a folder. MUST MATCH read_key_shared_only /
#       `--shared-only` in vct_secrets_resolve.sh.
#
#   .\vct_secrets_resolve.ps1 resolve-project <folder>
#       Print the project_id for <folder>. Same exit codes (0/1/2).
#
#   .\vct_secrets_resolve.ps1 resolve-many <project_id_or_folder> KEY [KEY...]
#       (v0.2.97) Several keys in ONE process, each through the same chain.
#       The project is looked up ONCE; once the hub is unreachable (or the
#       time budget below is spent) it is not asked again for the remaining
#       keys, while tiers 2 and 3 still run for every key. Prints one
#       `KEY=VALUE` line per RESOLVED key, in argument order. Keys must be
#       env-var shaped (else exit 64); a value holding a line break is
#       reported on stderr and treated as unresolved (exit 4). Exit 0 when
#       every key resolved, else the single-key code of the FIRST key that
#       did not. MUST MATCH read_many in vct_secrets_resolve.sh.
#
# Time budget (v0.2.97): $Env:VCT_RESOLVE_MAX_TIME=<seconds> (up to three
#   decimals) bounds the TOTAL time this invocation spends on the hub --
#   connect + read, across every request. Each request is capped at what is
#   left (and at the usual per-request cap); once nothing is left the hub is
#   treated as unreachable. Unset: each request keeps its own cap. A value
#   that is not a number is ignored with one stderr line.
#
# Per-request timeout (v0.2.102, W6-AB): 30 s ($script:SecretReadTimeoutMs).
#   The hub answers a secret read from the OS keychain, whose own per-op wait
#   is 10 s, so a slow-but-working hub can take well over the former 5 s;
#   cutting it off turned a busy keychain into a false "not found". A REFUSED
#   connection (no hub) still fails at once. A hub that does not answer in
#   time (or answers 5xx / 503 keychain_unavailable) is asked ONCE more,
#   then exit 7.
#
# Hub discovery:
#   1. $Env:VCT_HUB_PORT
#   2. ${VCT_STATE_DIR or $HOME\.vct}\hub.port
#   3. Default 7700.
#
# Auth (H5, 2026-05-08):
#   Every request carries `Authorization: Bearer <token>` where
#   <token> is read from:
#     1. $Env:VCT_HUB_TOKEN (tests / dev harnesses)
#     2. ${VCT_STATE_DIR or $HOME\.vct}\hub.token (written by the
#        launcher on startup). Mirrors the .sh helper.
#   If the file is missing → exit 1 ("hub unreachable"). If the hub
#   returns 401 (token rotated by a launcher restart) → also exit 1.
#
#   v0.2.91 — STALE-ENV FALLBACK: the env pin wins on the FIRST attempt,
#   always. On a PROVABLE refusal (401/403), when $Env:VCT_HUB_TOKEN is
#   set AND differs from the on-disk token, the request is retried ONCE
#   with the on-disk token and one definitive stderr line is printed. A
#   failed retry changes nothing — the exit codes are a contract. Set
#   VCT_HUB_TOKEN_STRICT=1 to disable the fallback (harnesses that pin a
#   bad token and assert the 401 path).

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Arg1,

    [Parameter(Mandatory = $true, Position = 1)]
    [string]$Arg2,

    # resolve-many's keys after the first (v0.2.97). Empty for the other forms.
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$MoreArgs = @(),

    # v0.2.98 shared-only mode (owner ruling 2026-09-26: VCO's OWN
    # consumers resolve only VCO's slot — never a project scope, never a
    # project `.env`). TWO spellings, one mode: `pwsh -File` binds a
    # leading `-`-token as a parameter name, so through -File the flag is
    # spelled `-SharedOnly` (native switch binding); the `--shared-only`
    # spelling — first argument, byte-matching the .sh sibling — arrives
    # via -Command / in-shell invocation, where it lands in $Arg1 as a
    # plain string. Both are accepted; both are the same mode.
    [switch]$SharedOnly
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
# byte-identical. Prior text here said the templates/ and .claude/ copies are
# "byte-identical" and "kept in lockstep by the template-drift gate". That
# gate was REMOVED in PR-39 / v0.2.12 and this repo tracks no
# `.claude/scripts/` at all, so neither half of that claim had a mechanism
# behind it.
# VCO-REWIRE-END: orchestrator-root-resolution

function Write-Err {
    param([string]$Message)
    [Console]::Error.WriteLine("[vct-secrets-resolve] $Message")
}

# The HTTP client (v0.2.97): System.Net.Http.HttpClient, whose Timeout takes
# MILLISECONDS -- Invoke-WebRequest's -TimeoutSec is whole seconds, which
# cannot honour a sub-second budget. Windows PowerShell 5.1 does not load the
# assembly by default; pwsh 7 already has it.
try { Add-Type -AssemblyName System.Net.Http -ErrorAction Stop } catch { }

# ── Time budget ($Env:VCT_RESOLVE_MAX_TIME) ────────────────────────────
# MUST MATCH _hub_request_max_time in vct_secrets_resolve.sh.
$script:BudgetClock = [System.Diagnostics.Stopwatch]::StartNew()
$script:BudgetMs = $null
if ($env:VCT_RESOLVE_MAX_TIME) {
    if ($env:VCT_RESOLVE_MAX_TIME -match '^([0-9]+)(\.([0-9]{1,3}))?$') {
        $fraction = ("$($Matches[3])" + "000").Substring(0, 3)
        $script:BudgetMs = [long]$Matches[1] * 1000 + [long]$fraction
    } else {
        Write-Err "VCT_RESOLVE_MAX_TIME is not a number of seconds; ignored"
    }
}

# v0.2.102 (W6-AB) per-request read cap. MUST MATCH
# `vco_lib/project_config.py::SECRET_READ_TIMEOUT_SECONDS` and
# `_SECRET_READ_TIMEOUT_S` in vct_secrets_resolve.sh (pinned by
# tests/test_secret_read_timeout_parity.py).
$script:SecretReadTimeoutMs = 30000
# Wait before the ONE retry after a 503 keychain_unavailable: the hub's own
# Retry-After (`KEYCHAIN_UNAVAILABLE_RETRY_AFTER_SECS` in modules_api.rs)
# when the header is numeric, clamped to [0, cap]; the hub default below when
# the header is absent or unparseable. MUST MATCH
# `agent_secrets.HUB_RETRY_AFTER_CAP_SECONDS` / `_HUB_RETRY_AFTER_DEFAULT_SECONDS`
# (via `_retry_wait_seconds`), `_HUB_RETRY_AFTER_CAP_S` / `_HUB_RETRY_WAIT_S` in
# vct_secrets_resolve.sh and `_VCT_HUB_RETRY_AFTER_CAP_S` /
# `_VCT_HUB_RETRY_WAIT_S` in tools/vct-secrets/vct -- pinned for every
# language by tests/test_secret_read_timeout_parity.py.
$script:HubRetryWaitMs = 2000
$script:HubRetryAfterCapMs = 5000
$script:HubRetryWait = 0
# The hub accepted the connection but did not answer in time: it is RUNNING
# and busy (typically a slow OS keychain). Never a "not found".
$script:HubNotRespondingMsg = "hub did not answer in time (it is running but busy -- typically a slow OS keychain); the key may well be stored -- retrying is safe."

function Get-HubRequestTimeoutMs {
    # $script:SecretReadTimeoutMs, or what is left of the budget when that is
    # less; 0 when the budget is spent (the caller then treats the hub as
    # unreachable).
    if ($null -eq $script:BudgetMs) { return $script:SecretReadTimeoutMs }
    $left = $script:BudgetMs - $script:BudgetClock.ElapsedMilliseconds
    if ($left -le 0) { return 0 }
    if ($left -ge $script:SecretReadTimeoutMs) { return $script:SecretReadTimeoutMs }
    return [int]$left
}

function Get-HubRetryWaitMs {
    # The wait before the ONE retry, from the response's Retry-After header:
    # numeric -> clamped to [0, $script:HubRetryAfterCapMs]; absent or not a
    # plain number -> $script:HubRetryWaitMs (the hub default). MUST MATCH
    # `agent_secrets._retry_wait_seconds` and `_hub_retry_wait_seconds` in the
    # .sh sibling (pinned by tests/test_secret_read_timeout_parity.py).
    param($RetryAfter)
    if ($null -ne $RetryAfter -and "$RetryAfter" -match '^(-?[0-9]+(\.[0-9]+)?)$') {
        $waitMs = [double]::Parse($Matches[1], [System.Globalization.CultureInfo]::InvariantCulture) * 1000.0
        if ($waitMs -lt 0) { $waitMs = 0 }
        if ($waitMs -gt $script:HubRetryAfterCapMs) { $waitMs = $script:HubRetryAfterCapMs }
        return [int]$waitMs
    }
    return [int]$script:HubRetryWaitMs
}

function Test-ConnectionRefused {
    # v0.2.102 (W6-AB): did this HttpClient failure happen because nothing is
    # LISTENING (connection refused -- no hub running), as opposed to a hub
    # that accepted the connection and then did not answer (timeout / reset)?
    # Walks the InnerException chain for a SocketException whose code is
    # ConnectionRefused. Conservative: anything not positively a refusal is
    # "not responding". MUST MATCH `_is_connection_refused` in
    # vco_lib/project_config.py.
    param($Err)
    $ex = $Err
    while ($null -ne $ex) {
        if ($ex -is [System.Net.Sockets.SocketException]) {
            if ($ex.SocketErrorCode -eq [System.Net.Sockets.SocketError]::ConnectionRefused) {
                return $true
            }
        }
        if ("$($ex.Message)" -match '(?i)connection refused|actively refused') { return $true }
        $ex = $ex.InnerException
    }
    return $false
}

# A valid hub port is an integer in 1..65535; an invalid VCT_HUB_PORT falls
# through to hub.port, then 7700 (v0.2.97 owner ruling). MUST MATCH
# `vct_project_config.ps1::ConvertTo-HubPort` / `Get-HubPort` (which also
# warns) and `vco_lib/hub_ensure.py::resolve_hub_port`. Pinned for every
# client by `tests/test_v0297_hub_port_clients.py`.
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

function Get-HubPort {
    if ($Env:VCT_HUB_PORT) {
        $fromEnv = ConvertTo-HubPort $Env:VCT_HUB_PORT
        if ($null -ne $fromEnv) { return $fromEnv }
    }
    $stateDir = if ($Env:VCT_STATE_DIR) { $Env:VCT_STATE_DIR } else { Join-Path $HOME ".vct" }
    $portFile = Join-Path $stateDir "hub.port"
    if (Test-Path $portFile) {
        $raw = $null
        try { $raw = Get-Content -Raw -Path $portFile -ErrorAction Stop } catch { }
        $fromFile = ConvertTo-HubPort $raw
        if ($null -ne $fromFile) { return $fromFile }
    }
    return 7700
}

function Get-HubToken {
    # Returns the auth token string, or $null if no token can be
    # resolved. Caller treats $null as "hub unreachable" (the launcher
    # hasn't written hub.token yet — it isn't running).
    #
    # v0.2.76 Part 4 — PER-PROJECT TOKEN PREFERENCE (MUST MATCH the bash
    # sibling `vct_secrets_resolve.sh::hub_token`,
    # `vct_project_config.ps1::Get-HubToken`, and
    # `vco_lib/project_config.py::_project_token`): accepts an OPTIONAL
    # -ProjectId. When given AND a readable `hub.token.<ProjectId>`
    # exists, that scoped token is returned in preference to the global
    # `hub.token`. `VCT_HUB_TOKEN` still wins over both. Falls back to the
    # global token when no per-project file exists (compat window). The
    # `by-path` lookup passes no id → global token; only the `/env` call
    # passes the resolved id.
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
                # Unreadable per-project file → fall through to global.
            }
        }
    }
    $tokenFile = Join-Path $stateDir "hub.token"
    if (Test-Path $tokenFile) {
        $raw = (Get-Content -Raw -Path $tokenFile).Trim()
        if ($raw.Length -gt 0) { return $raw }
    }
    return $null
}

# ── Stale-env hub-token fallback (v0.2.91, WP-D item 4) ─────────────────
#
# MUST MATCH the SSOT `vco_lib/project_config.py::_stale_env_token_fallback`
# and the mirrors in `vct_secrets_resolve.sh`, `vct_project_config.sh`,
# `vct_project_config.ps1`, `claude_mcp_servers/wrappers/_base.py`,
# `launcher/tools/vct-cli/src/main.rs` and `tools/vct-secrets/vct`.
# Locked by tests/test_stale_env_token_parity_v0291.py (the F-8
# quadruplet + the Python SSOT driven through the same fixtures).
#
# WHY: `$Env:VCT_HUB_TOKEN` wins over the file on every FIRST attempt
# (the tests/dev pin contract). But the hub regenerates `hub.token` on
# each start, so a shell that exported the token before an update
# presents a value the hub refuses — every resolve then 401s until that
# shell dies. After a PROVABLE refusal (401/403) we retry ONCE with the
# on-disk token and print one definitive line. Nothing loops, respawns,
# or restarts; a failed retry keeps today's error path (and exit codes).

# The ONE definitive line. Byte-identical across every mirror.
$script:StaleEnvTokenMessage = 'stale VCT_HUB_TOKEN in env overridden by on-disk hub.token — run `unset VCT_HUB_TOKEN` or open a new shell'
$script:StaleEnvTokenWarned = $false

function Write-StaleEnvTokenWarning {
    # Once per process — a chain that calls Invoke-Hub twice must not
    # print the same fix twice.
    if (-not $script:StaleEnvTokenWarned) {
        $script:StaleEnvTokenWarned = $true
        Write-Err $script:StaleEnvTokenMessage
    }
}

function Get-HubTokenOnDisk {
    # Returns the ON-DISK token, IGNORING $Env:VCT_HUB_TOKEN, preserving
    # this call-site's scoped-vs-global semantics (scoped
    # `hub.token.<ProjectId>` preferred when an id is given). Returns
    # $null when nothing readable exists.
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

function Invoke-Hub {
    # v0.2.76 Part 4: optional -ProjectId for a per-project route
    # (`/env`). When set, Get-HubToken prefers the scoped
    # `hub.token.<id>`. The `by-path` lookup passes no id → global token.
    param([string]$PathAndQuery, [string]$ProjectId = '')
    $port = Get-HubPort
    $token = Get-HubToken -ProjectId $ProjectId
    if ($null -eq $token) {
        # Sentinel result the caller can detect alongside the
        # connection-refused $null. We use a distinct shape (Status=0)
        # so error-message wiring can give a more useful message
        # ("token missing" vs "connection refused").
        return @{ Status = 0; Body = "hub.token missing" }
    }
    $result = Invoke-HubWithToken -PathAndQuery $PathAndQuery -Port $port -Token $token
    # v0.2.91 (WP-D item 4): a PROVABLE credential refusal is the ONLY
    # trigger for the one-shot on-disk-token retry. Every other status —
    # and a strict pin, an absent env token, an identical on-disk token,
    # a retry that is ALSO refused, or a retry that cannot complete —
    # falls through to the original result, so the exit-code contract is
    # byte-identical.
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
    # ONE request with an explicit bearer. Returns @{Status;Body}, $null on
    # a connection that could not be made (refused / DNS) or when the time
    # budget is spent, and -- v0.2.102 -- @{Status=-1} when the hub was
    # reached but did not answer in time (timeout / dropped connection).
    #
    # HttpClient answers every HTTP status as a response (no exception), so
    # the 403 / 404 / 503 bodies reach their switch arms directly -- the
    # pre-v0.2.97 Invoke-WebRequest path had to dig the body out of
    # $_.ErrorDetails because pwsh 7 disposes the failed response. The hub
    # is always 127.0.0.1, so no proxy is consulted.
    param([string]$PathAndQuery, [int]$Port, [string]$Token)
    $timeoutMs = Get-HubRequestTimeoutMs
    if ($timeoutMs -le 0) { return $null }
    $url = "http://127.0.0.1:$Port/api/v1/$PathAndQuery"
    $handler = $null
    $client = $null
    $request = $null
    $response = $null
    try {
        $handler = New-Object System.Net.Http.HttpClientHandler
        $handler.UseProxy = $false
        $client = New-Object System.Net.Http.HttpClient($handler)
        $client.Timeout = [TimeSpan]::FromMilliseconds($timeoutMs)
        $request = New-Object System.Net.Http.HttpRequestMessage([System.Net.Http.HttpMethod]::Get, $url)
        [void]$request.Headers.TryAddWithoutValidation("Authorization", "Bearer $Token")
        $response = $client.SendAsync($request).GetAwaiter().GetResult()
        # .NET Framework (Windows PowerShell 5.1) may hand back a response
        # with no Content object at all; treat that as an empty body.
        $body = ""
        if ($null -ne $response.Content) {
            $body = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
            if ($null -eq $body) { $body = "" }
        }
        # v0.2.102 fix round: carry the raw Retry-After header so the ONE
        # retry honours the hub's own wait (Get-HubRetryWaitMs). Read raw --
        # HttpResponseMessage.Headers stores unknown headers verbatim, no
        # date parsing -- so an HTTP-date value stays a string and falls
        # back to the default wait rather than being guessed at.
        $retryAfter = $null
        $retryValues = $null
        if ($response.Headers.TryGetValues("Retry-After", [ref]$retryValues)) {
            $retryAfter = @($retryValues)[0]
        }
        return @{
            Status     = [int]$response.StatusCode
            Body       = $body
            RetryAfter = $retryAfter
        }
    } catch {
        # v0.2.102 (W6-AB): a refusal (no hub) stays $null -> exit 1 and
        # falls through at once; anything else -- a timeout (the HttpClient
        # cancels the task), a reset after connect -- is a RUNNING hub that
        # could not answer yet: the Status=-1 sentinel -> exit 7 (retry).
        if (Test-ConnectionRefused $_.Exception) { return $null }
        return @{ Status = -1; Body = "hub did not answer in time" }
    } finally {
        if ($null -ne $response) { $response.Dispose() }
        if ($null -ne $request) { $request.Dispose() }
        if ($null -ne $client) { $client.Dispose() }
        elseif ($null -ne $handler) { $handler.Dispose() }
    }
}

function Test-LooksLikePath {
    param([string]$Value)
    # NOTE: the Windows-drive clause MUST be parenthesized. PowerShell's `-and`
    # binds tighter than `-or`, but a bare trailing `... -or A -ge 2 -and B`
    # across a line-continuation still mis-evaluates the whole expression to
    # $false even when an earlier `-or` term is $true (verified live 2026-07-04:
    # a "/tmp/…"-prefixed folder returned $false, so tier-3 `.env` resolution was
    # silently skipped). Wrap the `-and` sub-clause so the `-or` chain is honored.
    return ($Value.StartsWith("/") -or $Value.StartsWith("./") -or
            $Value.StartsWith("../") -or $Value.Contains("/") -or
            $Value.Contains("\") -or ($Value.Length -ge 2 -and $Value.Substring(1, 1) -eq ":"))
}

function Resolve-ProjectId {
    param([string]$ArgValue)
    if (-not (Test-LooksLikePath $ArgValue)) {
        return @{ ExitCode = 0; Value = $ArgValue }
    }
    $encoded = [System.Uri]::EscapeDataString($ArgValue)
    $result = Invoke-Hub "projects/by-path?path=$encoded"
    if ($null -eq $result) {
        Write-Err "hub unreachable; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return @{ ExitCode = 1 }
    }
    if ($result.Status -eq -1) {
        Write-Err $script:HubNotRespondingMsg
        return @{ ExitCode = 7 }
    }
    if ($result.Status -ge 500 -and $result.Status -le 599) {
        # v0.2.102: the hub is running but failed to answer -- retryable.
        Write-Err "hub returned status $($result.Status) for by-path lookup (the hub is running but could not answer -- retrying is safe); body=$($result.Body)"
        return @{ ExitCode = 7 }
    }
    switch ($result.Status) {
        0 {
            # Status=0 is our internal sentinel from Get-HubToken
            # returning $null. Surface as exit 1 with the token-missing
            # diagnostic — same family as "hub unreachable" because
            # both mean "launcher isn't fully up".
            Write-Err "hub.token missing; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return @{ ExitCode = 1 }
        }
        401 {
            Write-Err "hub returned 401 unauthorized; the launcher may have restarted (token rotated). Try again. If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return @{ ExitCode = 1 }
        }
        200 {
            try {
                $obj = $result.Body | ConvertFrom-Json
            } catch {
                Write-Err "hub returned 200 but body is not JSON; body=$($result.Body)"
                return @{ ExitCode = 2 }
            }
            if (-not $obj.id) {
                Write-Err "hub returned 200 but no .id field; body=$($result.Body)"
                return @{ ExitCode = 2 }
            }
            return @{ ExitCode = 0; Value = $obj.id }
        }
        404 {
            Write-Err "no project registered at path: $ArgValue"
            return @{ ExitCode = 2 }
        }
        400 {
            Write-Err "hub rejected path query: $($result.Body)"
            return @{ ExitCode = 2 }
        }
        Default {
            Write-Err "hub returned status $($result.Status) for by-path lookup; body=$($result.Body)"
            return @{ ExitCode = 1 }
        }
    }
}

function Read-KeyHub {
    # Tier 1: hub (keychain). Returns @{ ExitCode; Value } — exit codes
    # preserve the historical contract (1=hub unreachable, 2=project
    # not registered, 3=key_not_active, 4=key missing from a 200 body).
    # The chain caller remembers this code and reuses it as the final
    # exit when tiers 2 and 3 also miss.
    #
    # v0.2.102 (W6-AB): code 7 (the hub is running but did not answer in
    # time / answered 5xx / its keychain is temporarily unavailable) gets
    # exactly ONE retry of the whole tier-1 attempt. MUST MATCH read_key_hub
    # in vct_secrets_resolve.sh and agent_secrets._hub_get.
    param([string]$ProjectArg, [string]$Key)
    $first = Read-KeyHubAttempt -ProjectArg $ProjectArg -Key $Key
    if ($first.ExitCode -ne 7) { return $first }
    # No budget left for a retry: report what the first attempt proved.
    if ((Get-HubRequestTimeoutMs) -le 0) { return $first }
    if ($script:HubRetryWait -gt 0) { Start-Sleep -Milliseconds $script:HubRetryWait }
    $second = Read-KeyHubAttempt -ProjectArg $ProjectArg -Key $Key
    if ($second.ExitCode -eq 1) { return @{ ExitCode = 7 } }
    return $second
}

function Read-KeyHubAttempt {
    param([string]$ProjectArg, [string]$Key)
    $script:HubRetryWait = 0
    $resolved = Resolve-ProjectId -ArgValue $ProjectArg
    if ($resolved.ExitCode -ne 0) {
        return @{ ExitCode = $resolved.ExitCode }
    }
    return Read-KeyHubEnv -ProjectId $resolved.Value -Key $Key
}

function Read-KeyHubEnvRetrying {
    # Read-KeyHubEnv with Read-KeyHub's ONE retry on code 7 (resolve-many's
    # per-key tier 1). MUST MATCH read_key_hub_env_retrying in the .sh.
    param([string]$ProjectId, [string]$Key)
    $script:HubRetryWait = 0
    $first = Read-KeyHubEnv -ProjectId $ProjectId -Key $Key
    if ($first.ExitCode -ne 7) { return $first }
    if ((Get-HubRequestTimeoutMs) -le 0) { return $first }
    if ($script:HubRetryWait -gt 0) { Start-Sleep -Milliseconds $script:HubRetryWait }
    $second = Read-KeyHubEnv -ProjectId $ProjectId -Key $Key
    if ($second.ExitCode -eq 1) { return @{ ExitCode = 7 } }
    return $second
}

function Read-KeyHubEnv {
    # Tier 1 for an ALREADY-RESOLVED project id (resolve-many looks the
    # project up once and calls this per key). Same codes as Read-KeyHub.
    param([string]$ProjectId, [string]$Key)
    $pid_ = $ProjectId
    $encodedPid = [System.Uri]::EscapeDataString($pid_)
    $encodedKey = [System.Uri]::EscapeDataString($Key)
    # Per-project route → pass the resolved project id so Get-HubToken
    # prefers the scoped `hub.token.<id>` (v0.2.76 Part 4).
    $result = Invoke-Hub -PathAndQuery "projects/$encodedPid/env?key=$encodedKey" -ProjectId $pid_
    if ($null -eq $result) {
        Write-Err "hub unreachable; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return @{ ExitCode = 1 }
    }
    if ($result.Status -eq -1) {
        Write-Err $script:HubNotRespondingMsg
        return @{ ExitCode = 7 }
    }
    if ($result.Status -ge 500 -and $result.Status -le 599 -and $result.Status -ne 503) {
        # v0.2.102: the hub is running but failed to answer -- retryable.
        # (503 has its own arm below: keychain_locked/keychain_error = 6.)
        Write-Err "hub returned status $($result.Status) (the hub is running but could not answer -- retrying is safe); body=$($result.Body)"
        return @{ ExitCode = 7 }
    }
    switch ($result.Status) {
        0 {
            Write-Err "hub.token missing; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return @{ ExitCode = 1 }
        }
        401 {
            Write-Err "hub returned 401 unauthorized; the launcher may have restarted (token rotated). Try again. If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return @{ ExitCode = 1 }
        }
        200 {
            try {
                $obj = $result.Body | ConvertFrom-Json
            } catch {
                Write-Err "hub returned 200 but body is not JSON; body=$($result.Body)"
                return @{ ExitCode = 4 }
            }
            $val = $obj.PSObject.Properties[$Key]
            # Treat BOTH an absent field AND a present-but-empty-string
            # value as a miss (exit 4 → fall through to file-store / .env
            # tiers). This matches vct_secrets_resolve.sh's `[[ -z "$val" ]]`
            # 200-handler, where bash cannot distinguish "field absent"
            # from "field is empty string" — both yield empty $val and
            # both fall through. Windows previously returned the empty
            # string as a resolved SUCCESS, diverging from Linux.
            if ($null -eq $val -or [string]::IsNullOrEmpty($val.Value)) {
                Write-Err "hub returned 200 but no $Key field; body=$($result.Body)"
                return @{ ExitCode = 4 }
            }
            return @{ ExitCode = 0; Value = $val.Value }
        }
        404 {
            try {
                $obj = $result.Body | ConvertFrom-Json
                $code = $obj.error.code
            } catch { $code = "unknown" }
            switch ($code) {
                "project_not_found" {
                    Write-Err "project $pid_ not found in launcher.db"
                    return @{ ExitCode = 2 }
                }
                "key_not_active" {
                    Write-Err "key $Key not active for project $pid_ (not declared by any installed module, or not granted to this project; a paused key answers the distinct key_paused code)"
                    return @{ ExitCode = 3 }
                }
                "key_paused" {
                    # v0.2.101 (Q7 / audit P3-1): the key EXISTS but its
                    # per-(scope, key, requester) active flag is off. Same
                    # tier-1 exit as key_not_active (3) and the same chain
                    # semantics — the outer chain still consults the file
                    # store + project .env (independent stores) — but the
                    # message names the pause so a full-chain miss is honest
                    # about WHY. Mirrors the .sh sibling's key_paused arm.
                    Write-Err "key $Key exists but is paused for project $pid_ (resume it in the launcher's Secrets panel; the value is not served while paused)"
                    return @{ ExitCode = 3 }
                }
                Default {
                    Write-Err "hub 404 with unknown code $code; body=$($result.Body)"
                    return @{ ExitCode = 4 }
                }
            }
        }
        403 {
            # v0.2.77 L3-F3: 403 is a scoped-credential boundary REFUSAL on
            # the gated /env route (flip default-denies the global hub.token,
            # or a token for another project was presented). Classify it
            # distinctly (exit 5) with an HONEST message — NOT the misleading
            # "hub unreachable" the Default arm used to emit. The outer chain
            # still consults the file store + project .env (legitimate secrets
            # tiers), so exit 5 only surfaces if those also miss.
            Write-Err "hub returned 403 forbidden for $Key (project $pid_): the global hub.token is refused on /env (per-project token required) or a token for another project was presented. Present the scoped hub.token.$pid_ (this resolver already prefers it; the hub mints one on first request). The legacy VCT_HUB_LEGACY_GLOBAL_ENV escape hatch was removed in v0.2.97."
            return @{ ExitCode = 5 }
        }
        503 {
            # v0.2.82 WP-4a: the hub reached its keychain but could NOT read
            # it. `keychain_locked` — the whole OS keychain is locked (refused
            # for both the full-env and ?key= forms before any Entry is
            # built); `keychain_error` — a per-key non-lock keychain read
            # failed on this ?key= lookup. Both are UNAVAILABILITY of tier 1's
            # backing store, NOT an authorization decision (unlike the 404
            # key_not_active arm above), so they classify distinctly as exit 6
            # with an HONEST message naming the lock/error state — NOT the
            # misleading "hub unreachable" the Default arm would emit. The
            # outer chain still consults the file store + project .env
            # (INDEPENDENT sanctioned stores that never depended on the
            # keychain), so exit 6 only surfaces if those also miss. Any OTHER
            # 503 keeps the Default arm's exit 1. Mirrors the .sh `503)` arm
            # and agent_secrets.py's 503 branch.
            try {
                $obj = $result.Body | ConvertFrom-Json
                $code503 = $obj.error.code
            } catch { $code503 = "unknown" }
            switch ($code503) {
                "keychain_locked" {
                    Write-Err "hub could not read the OS keychain for $Key (project $pid_): the login keychain is locked — on Linux, click Unlock keychain in the launcher or unlock it from your desktop's Passwords app; on macOS, unlock it in Keychain Access; then retry."
                    return @{ ExitCode = 6 }
                }
                "keychain_error" {
                    Write-Err "hub could not read the OS keychain for $Key (project $pid_): a per-key keychain read failed (the key may exist but is currently unreadable) — on Linux, click Unlock keychain in the launcher or unlock it from your desktop's Passwords app; on macOS, unlock it in Keychain Access; then retry."
                    return @{ ExitCode = 6 }
                }
                "keychain_unavailable" {
                    # v0.2.102: TEMPORARY -- a keychain op timed out / the hub's
                    # keychain worker is stuck. Nothing to unlock: Read-KeyHub
                    # retries ONCE after the hub's Retry-After, then exit 7 (the
                    # retryable "store unavailable" code, distinct from 6 =
                    # locked). Mirrors the .sh `keychain_unavailable)` arm.
                    Write-Err "hub could not read the OS keychain for $Key (project $pid_): the keychain is temporarily unavailable (a keychain operation timed out) -- retry in a few seconds."
                    $script:HubRetryWait = Get-HubRetryWaitMs -RetryAfter $result.RetryAfter
                    return @{ ExitCode = 7 }
                }
                Default {
                    # v0.2.102: any other 503 -- the hub is running but could
                    # not answer. Retryable (exit 7), never a "not found".
                    Write-Err "hub returned status 503 (code $code503; the hub is running but could not answer -- retrying is safe); body=$($result.Body)"
                    return @{ ExitCode = 7 }
                }
            }
        }
        400 {
            Write-Err "hub rejected request: $($result.Body)"
            return @{ ExitCode = 4 }
        }
        Default {
            Write-Err "hub returned status $($result.Status); body=$($result.Body)"
            return @{ ExitCode = 1 }
        }
    }
}

# ── Tier 2: file store ($Env:VCT_SECRETS_DIR, default ~\.vct-secrets) ───
#
# Mirrors `vco_lib/agent_secrets.py::_file_store_get` and the .sh
# `file_store_get` (must match): projects\<NAME>\<key> first (when a
# project NAME applies), then shared\<key>. Strips exactly ONE trailing
# newline (vct-exec semantics). A simple first arg (no path separators)
# is used verbatim as the file-store project name; a path walks up for
# a `.vct-project` marker file.
function Get-SecretsRoot {
    if ($Env:VCT_SECRETS_DIR -and $Env:VCT_SECRETS_DIR.Trim().Length -gt 0) {
        return $Env:VCT_SECRETS_DIR
    }
    return (Join-Path $HOME ".vct-secrets")
}

function Get-FileProjectName {
    param([string]$ArgValue)
    if ($ArgValue -and -not (Test-LooksLikePath $ArgValue)) {
        return $ArgValue
    }
    try {
        $cur = (Resolve-Path -LiteralPath $ArgValue -ErrorAction Stop).Path
    } catch {
        return $null
    }
    if (Test-Path -LiteralPath $cur -PathType Leaf) {
        $cur = Split-Path -Parent $cur
    }
    while ($cur) {
        $marker = Join-Path $cur ".vct-project"
        if (Test-Path -LiteralPath $marker -PathType Leaf) {
            try {
                $line = (Get-Content -LiteralPath $marker -TotalCount 1 -ErrorAction Stop)
            } catch {
                return $null
            }
            if ($null -ne $line) {
                $name = ($line -replace '\s', '')
                if ($name.Length -gt 0) { return $name }
            }
            return $null
        }
        $parent = Split-Path -Parent $cur
        if ($parent -eq $cur) { break }
        $cur = $parent
    }
    return $null
}

function Read-FileStripOneNewline {
    param([string]$FilePath)
    try {
        $raw = Get-Content -Raw -LiteralPath $FilePath -ErrorAction Stop
    } catch {
        return $null
    }
    if ($null -eq $raw) { return "" }
    if ($raw.EndsWith("`n")) {
        $raw = $raw.Substring(0, $raw.Length - 1)
    }
    return $raw
}

# Per-project opt-out marker for the tier-2 SHARED fallback. MIRRORED,
# byte-for-byte, in vco_lib/agent_secrets.py (NO_SHARED_FALLBACK_MARKER),
# templates/scripts/vct_secrets_resolve.sh (VCT_NO_SHARED_FALLBACK_MARKER)
# and tools/vct-secrets/vct — and WRITTEN by the launcher's shared-secrets
# toggle in launcher/src-tauri/src/commands/secrets_cmd.rs. The five
# spellings are locked by tests/test_no_shared_fallback_marker_parity.py;
# the BEHAVIOUR is pinned by tests/test_vct_secrets_resolve_ps1.py.
$VctNoSharedFallbackMarker = ".no-shared-fallback"

function Test-SharedFallbackDisabled {
    # $Name = file-store project NAME (may be empty), $Root = store root.
    # True when that project has opted out of shared\.
    #
    # An empty name means the caller has no project identity, so there is
    # nothing to opt out of. The literal name "shared" is excluded too:
    # opting the shared scope out of itself is meaningless, and honouring a
    # stray projects\shared\ orphan there would silently kill every shared
    # read. Must match agent_secrets._shared_fallback_disabled,
    # shared_fallback_disabled (.sh) and vct::shared_fallback_disabled.
    #
    # `-ceq`, not `-eq`: PowerShell's `-eq` is case-INSENSITIVE on strings,
    # so `-eq "shared"` would also swallow a project genuinely NAMED
    # "Shared", which the bash/Python siblings (case-sensitive `=`/`==`)
    # would happily gate. That divergence would make the opt-out silently
    # inert for that project on Windows only. Parity is achieved by
    # matching the strict siblings, never by loosening them (R42).
    param([string]$Name, [string]$Root)
    if (-not $Name -or $Name -ceq "shared") { return $false }
    $marker = Join-Path (Join-Path (Join-Path $Root "projects") $Name) $VctNoSharedFallbackMarker
    return (Test-Path -LiteralPath $marker)
}

function Get-FileStoreValue {
    # Returns @{ Found = $true/$false; Value = ... }
    param([string]$ProjectArg, [string]$Key)
    $root = Get-SecretsRoot
    $name = Get-FileProjectName -ArgValue $ProjectArg
    if ($name) {
        $f = Join-Path (Join-Path (Join-Path $root "projects") $name) $Key
        if (Test-Path -LiteralPath $f -PathType Leaf) {
            $v = Read-FileStripOneNewline -FilePath $f
            if ($null -ne $v) { return @{ Found = $true; Value = $v } }
        }
    }
    # Tier-2 half of the launcher's per-project "Disable shared secrets"
    # gate. Without it the toggle silenced tier 1 while tier 2 kept serving
    # the very values the user opted out of.
    if (Test-SharedFallbackDisabled -Name $name -Root $root) {
        return @{ Found = $false }
    }
    $f = Join-Path (Join-Path $root "shared") $Key
    if (Test-Path -LiteralPath $f -PathType Leaf) {
        $v = Read-FileStripOneNewline -FilePath $f
        if ($null -ne $v) { return @{ Found = $true; Value = $v } }
    }
    return @{ Found = $false }
}

# ── Tier 3: the project's own .env (READ-ONLY, lowest priority) ─────────
#
# Parsing rule (must match vct_secrets_resolve.sh::dotenv_get and
# agent_secrets.py::_parse_dotenv_value): line-oriented; accept
# `KEY=VALUE` and `export KEY=VALUE`; strip one matching pair of
# single/double quotes; NO variable expansion, NO command substitution;
# first match wins. Never writes, never caches, never re-exports.
function Get-DotenvValue {
    # Returns @{ Found = $true/$false; Value = ... }
    param([string]$Folder, [string]$Key)
    $f = Join-Path $Folder ".env"
    if (-not (Test-Path -LiteralPath $f -PathType Leaf)) {
        return @{ Found = $false }
    }
    try {
        $lines = Get-Content -LiteralPath $f -ErrorAction Stop
    } catch {
        return @{ Found = $false }
    }
    foreach ($line in @($lines)) {
        $s = "$line".Trim()
        if ($s.StartsWith("export ")) {
            $s = $s.Substring(7).TrimStart()
        }
        if ($s.Length -eq 0 -or $s.StartsWith("#")) { continue }
        $eq = $s.IndexOf("=")
        if ($eq -lt 0) { continue }
        $k = $s.Substring(0, $eq).TrimEnd()
        if ($k -cne $Key) { continue }
        $v = $s.Substring($eq + 1).Trim()
        if ($v.Length -ge 2) {
            $first = $v[0]
            $last = $v[$v.Length - 1]
            if (($first -eq $last) -and (($first -eq '"') -or ($first -eq "'"))) {
                $v = $v.Substring(1, $v.Length - 2)
            }
        }
        return @{ Found = $true; Value = $v }
    }
    return @{ Found = $false }
}

function Get-SharedFileStoreValue {
    # v0.2.98 --shared-only tier 2 (owner ruling 2026-09-26: VCO's OWN
    # consumers resolve only VCO's slot — never a project scope, never a
    # project `.env`): shared\<key> ONLY, the projects\<NAME>\<key> leg is
    # NOT consulted. $ProjectArg is used ONLY for the .no-shared-fallback
    # opt-out marker, never for a projects\<NAME>\<key> read. MUST MATCH
    # file_store_get_shared_only in vct_secrets_resolve.sh.
    # Returns @{ Found = $true/$false; Value = ... }.
    param([string]$ProjectArg, [string]$Key)
    $root = Get-SecretsRoot
    $name = Get-FileProjectName -ArgValue $ProjectArg
    if (Test-SharedFallbackDisabled -Name $name -Root $root) {
        return @{ Found = $false }
    }
    $f = Join-Path (Join-Path $root "shared") $Key
    if (Test-Path -LiteralPath $f -PathType Leaf) {
        $v = Read-FileStripOneNewline -FilePath $f
        if ($null -ne $v) { return @{ Found = $true; Value = $v } }
    }
    return @{ Found = $false }
}

function Get-LocalValue {
    # Tiers 2 + 3 for one key (shared by Read-Key and Read-Many). Returns
    # @{ Found = $true/$false; Value = ... }.
    param([string]$ProjectArg, [string]$Key)
    $tier2 = Get-FileStoreValue -ProjectArg $ProjectArg -Key $Key
    if ($tier2.Found) { return $tier2 }
    # Tier 3: project .env — only when the first arg names a folder.
    if (Test-LooksLikePath $ProjectArg) {
        $envDir = $ProjectArg
        if (Test-Path -LiteralPath $envDir -PathType Leaf) {
            $envDir = Split-Path -Parent $envDir
        }
        $tier3 = Get-DotenvValue -Folder $envDir -Key $Key
        if ($tier3.Found) { return $tier3 }
    } else {
        Write-Err "tier 3 (.env) skipped: first arg is a project id, not a folder — re-invoke with the project folder to consult its .env"
    }
    return @{ Found = $false }
}

function Read-Key {
    # Chain: hub (tier 1) -> file store (tier 2) -> project .env
    # (tier 3). The final exit code on all-miss is TIER 1's code,
    # preserving the historical contract (exit 3 = key_not_active only
    # after tiers 2 and 3 also missed).
    #
    # -SharedOnly (v0.2.98): the chain minus two legs — tier 1 UNCHANGED
    # (same route, same requester project, same exit codes; the matrix
    # gates what the HUB answers, and a hub refusal still falls through to
    # the file store rather than stopping the chain), tier 2 reads
    # shared\<key> only, tier 3 never.
    # MUST MATCH read_key_shared_only in vct_secrets_resolve.sh.
    param([string]$ProjectArg, [string]$Key, [switch]$SharedOnly)
    $tier1 = Read-KeyHub -ProjectArg $ProjectArg -Key $Key
    if ($tier1.ExitCode -eq 0) {
        [Console]::Out.Write($tier1.Value)
        return 0
    }
    if ($SharedOnly) {
        $shared = Get-SharedFileStoreValue -ProjectArg $ProjectArg -Key $Key
        if ($shared.Found) {
            [Console]::Out.Write($shared.Value)
            return 0
        }
        # Honest miss diagnostic: names ONLY the tiers this mode consulted.
        Write-Err ("key $Key unresolved after hub (tier 1) and the shared file store (tier 2, --shared-only; the projects/ leg and the project .env (tier 3) are not consulted in this mode)" + (Get-StoreUnavailableNote $tier1.ExitCode))
        return $tier1.ExitCode
    }
    $local = Get-LocalValue -ProjectArg $ProjectArg -Key $Key
    if ($local.Found) {
        [Console]::Out.Write($local.Value)
        return 0
    }
    Write-Err ("key $Key unresolved after hub (tier 1), file store (tier 2), and project .env (tier 3)" + (Get-StoreUnavailableNote $tier1.ExitCode))
    return $tier1.ExitCode
}

function Get-StoreUnavailableNote {
    # Suffix for an all-miss line when tier 1 could not be ASKED (exit 7): the
    # miss proves nothing. MUST MATCH _store_unavailable_note in the .sh.
    param([int]$Code)
    if ($Code -ne 7) { return "" }
    return " -- but the hub could not be asked (secret store busy), so the key may well exist; retrying is safe"
}

function Read-Many {
    # resolve-many (see Usage). MUST MATCH read_many in vct_secrets_resolve.sh.
    param([string]$ProjectArg, [string[]]$Keys)
    foreach ($key in $Keys) {
        if (-not ("$key" -cmatch '^[A-Za-z_][A-Za-z0-9_]*$')) {
            Write-Err "resolve-many: not an env-var-shaped key name: $key"
            return 64
        }
    }
    # The project is looked up ONCE; its code stands for tier 1 of every key
    # until a key's own tier-1 answer says otherwise.
    $resolved = Resolve-ProjectId -ArgValue $ProjectArg
    $hubRc = $resolved.ExitCode
    if ($hubRc -eq 7 -and (Get-HubRequestTimeoutMs) -gt 0) {
        # v0.2.102: the ONE retry (see Read-KeyHub).
        $resolved = Resolve-ProjectId -ArgValue $ProjectArg
        $hubRc = $resolved.ExitCode
        if ($hubRc -eq 1) { $hubRc = 7 }
    }
    $firstMiss = 0
    foreach ($key in $Keys) {
        $rc = $hubRc
        $value = $null
        if ($hubRc -eq 0) {
            $tier1 = Read-KeyHubEnvRetrying -ProjectId $resolved.Value -Key $key
            $rc = $tier1.ExitCode
            $value = $tier1.Value
            # The hub stopped answering (or the budget is spent), or it is
            # running but could not answer even after its one retry
            # (v0.2.102: 7): do not wait on it again for the remaining keys.
            if ($rc -eq 1 -or $rc -eq 7) { $hubRc = $rc }
        }
        if ($rc -ne 0) {
            $local = Get-LocalValue -ProjectArg $ProjectArg -Key $key
            if ($local.Found) {
                $rc = 0
                $value = $local.Value
            } else {
                Write-Err ("key $key unresolved after hub (tier 1), file store (tier 2), and project .env (tier 3)" + (Get-StoreUnavailableNote $rc))
            }
        }
        if ($rc -eq 0 -and ("$value".Contains("`n") -or "$value".Contains("`r"))) {
            Write-Err "resolve-many: the value of $key holds a line break and cannot be printed as one KEY=VALUE line — resolve it with the single-key form"
            $rc = 4
        }
        if ($rc -eq 0) {
            [Console]::Out.Write("$key=$value`n")
        } elseif ($firstMiss -eq 0) {
            $firstMiss = $rc
        }
    }
    return $firstMiss
}

# ── Main ────────────────────────────────────────────────────────────────
$ErrorActionPreference = "Stop"

if ($Arg1 -eq "resolve-many") {
    if ($MoreArgs.Count -eq 0) {
        Write-Err "usage: vct_secrets_resolve.ps1 resolve-many <project_id_or_folder> KEY [KEY...]"
        exit 64
    }
    $rcMany = Read-Many -ProjectArg $Arg2 -Keys @($MoreArgs)
    exit $rcMany
}

if ($SharedOnly.IsPresent) {
    # v0.2.98, the `pwsh -File` spelling (see the param block): the two
    # positionals keep their ordinary meaning. MUST MATCH the .sh case arm.
    if ($MoreArgs.Count -ne 0) {
        Write-Err "usage: vct_secrets_resolve.ps1 -SharedOnly <project_id_or_folder> <secret_key>"
        exit 64
    }
    $rcShared = Read-Key -ProjectArg $Arg1 -Key $Arg2 -SharedOnly
    exit $rcShared
}

if ($Arg1 -eq "--shared-only") {
    # v0.2.98, the .sh-sibling spelling (see the param block): delivered
    # through -Command / in-shell invocation, never through -File.
    if ($MoreArgs.Count -ne 1) {
        Write-Err "usage: vct_secrets_resolve.ps1 --shared-only <project_id_or_folder> <secret_key>"
        exit 64
    }
    $rcShared = Read-Key -ProjectArg $Arg2 -Key $MoreArgs[0] -SharedOnly
    exit $rcShared
}

if ($MoreArgs.Count -gt 0) {
    Write-Err "usage: vct_secrets_resolve.ps1 <project_id_or_folder> <secret_key> | resolve-project <folder> | resolve-many <project_id_or_folder> KEY [KEY...]"
    exit 64
}

if ($Arg1 -eq "resolve-project") {
    $resolved = Resolve-ProjectId -ArgValue $Arg2
    if ($resolved.ExitCode -ne 0) {
        exit $resolved.ExitCode
    }
    [Console]::Out.Write($resolved.Value)
    exit 0
}

$rc = Read-Key -ProjectArg $Arg1 -Key $Arg2
exit $rc
