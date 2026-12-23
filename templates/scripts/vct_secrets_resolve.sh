#!/usr/bin/env bash
# Parity: kept in step with vct_secrets_resolve.ps1 (an empty-string hub
# value is a miss - exit 4 - on both sides; every behaviour must match
# the .ps1 sibling).
# vct_secrets_resolve.sh — agent-facing secret resolver.
#
# ONE RESOLUTION CHAIN (v0.2.73 unification — MUST MATCH the other two
# implementations: `templates/scripts/vct_secrets_resolve.ps1` and
# `vco_lib/agent_secrets.py::get`; keep tier order, fall-through rules,
# and the tier-3 parsing rule identical across all three):
#
#   Tier 1  vct-hub  GET /api/v1/projects/{id}/env?key=NAME
#           (OS-keychain values, per-(secret × requester) active-flag
#           gated — the launcher's permission matrix).
#   Tier 2  file store  $VCT_SECRETS_DIR (default ~/.vct-secrets):
#           projects/<NAME>/<key>  →  shared/<key>.
#   Tier 3  the project's own `.env` — READ-ONLY, lowest priority.
#           Only consulted when the first arg is a FOLDER (a bare
#           project id gives no folder to read; tier 3 is skipped and
#           the miss diagnostic says so).
#
# Fall-through: tier 1 → 2 on hub unreachable / project not registered /
# 401 / key_not_active (undeclared or not granted) / key_paused (v0.2.101:
# the key EXISTS but is paused for this requester — the file store is an
# independent store, so the chain behaviour is the same) / 403 forbidden /
# 503 keychain_locked | keychain_error | keychain_unavailable (the OS
# keychain is locked/unreadable/temporarily unavailable — the file store
# never depended on it, so a locked
# keychain must not strand a file-store key); tier 2 → 3 on file
# absent/unreadable. All-miss → non-zero exit preserving the tier-1
# exit-code contract below (exit 3 `key_not_active`/`key_paused` is only
# returned after tiers 2 and 3 also missed). Errors name the KEY and the
# tiers consulted — NEVER the value.
#
# Tier-3 parsing rule (identical ×3): line-oriented; accept `KEY=VALUE`
# and `export KEY=VALUE`; strip one matching pair of single/double
# quotes; NO variable expansion, NO command substitution; first match
# wins. The value is never logged, cached to disk, or re-exported into
# any VCO-written file. The pause model does not apply to tier 3 — the
# user pauses by editing their own file.
#
# Usage:
#   vct_secrets_resolve.sh <project_id_or_folder> <secret_key>
#       Print the value of <secret_key> for the resolved project.
#       Exit codes: 0=ok, 1=hub unreachable, 2=project not registered,
#                   3=key not active for this project, 4=key not found
#                   in the hub's response (treated like 3 for callers),
#                   5=forbidden (hub refused the token on /env — scoped
#                   hub.token.<id> required / wrong project),
#                   6=keychain locked/unreadable (hub 503 keychain_locked
#                   or keychain_error — the OS keychain is locked or a
#                   per-key read failed; on Linux, click Unlock keychain
#                   in the launcher or use your desktop's Passwords app;
#                   on macOS, use Keychain Access; then retry),
#                   7=secret store UNAVAILABLE — retryable (v0.2.102): the
#                   hub is running but did not answer in time (read
#                   timeout, dropped connection, a 5xx) or its keychain
#                   is temporarily unavailable (hub 503
#                   keychain_unavailable). The key may well exist — retry;
#                   never add it again. Tier 1 was retried ONCE before
#                   this code is returned.
#                   Non-zero codes mean the key ALSO missed the file
#                   store and the project `.env`.
#
#   vct_secrets_resolve.sh --shared-only <project_id_or_folder> <secret_key>
#       (v0.2.98) The single-key chain MINUS two legs, for VCO's OWN
#       consumers (embeddings, gateway, codegraph, hooks) — they must
#       resolve only VCO's slot and never read a project's key; a
#       project's key is the project's. Tier 1 (hub) is UNCHANGED — same
#       route, same requester project, same exit codes). The pause
#       matrix decides what the HUB answers, not whether the chain
#       stops: a hub refusal (key_not_active) falls through to the file
#       store exactly as it does in the full chain, and exit 3 on an
#       all-miss reports TIER 1's refusal — which the hub itself cannot
#       tell apart from "never declared". Tier 2 reads shared/<key> ONLY
#       (the projects/<NAME>/<key> leg is not consulted); tier 3 (the
#       project's own `.env`) is not consulted at all, even when the
#       first arg is a folder. All-miss keeps the tier-1 exit code and
#       the miss diagnostic names ONLY the tiers this mode consulted.
#
#   vct_secrets_resolve.sh resolve-project <folder>
#       Print the project_id (UUID) registered for <folder>. Same exit
#       codes (1=hub unreachable, 2=project not registered).
#
#   vct_secrets_resolve.sh resolve-many <project_id_or_folder> KEY [KEY...]
#       (v0.2.97) Resolve several keys in ONE process — each through the
#       same chain as the single-key form. The project is looked up ONCE,
#       and once the hub is unreachable (or the time budget below is spent)
#       it is not asked again for the remaining keys; tiers 2 and 3 still
#       run for every key. Prints one `KEY=VALUE` line per RESOLVED key, in
#       argument order; an unresolved key prints nothing. Keys must be
#       env-var shaped ([A-Za-z_][A-Za-z0-9_]*, else exit 64). A value
#       holding a line break cannot be one line: it is reported on stderr
#       and treated as unresolved (exit 4) — use the single-key form for it.
#       Exit 0 when every key resolved, else the single-key code of the
#       FIRST key that did not.
#       Used by the context-size-check hook (both its settings, one spawn).
#
# Time budget (v0.2.97): VCT_RESOLVE_MAX_TIME=<seconds>, up to three
#   decimals (e.g. `1` or `0.5`), bounds the TOTAL time this invocation
#   spends on the hub — connect + read, across every request it makes. Each
#   request is capped at what is left (and at the usual per-request cap);
#   once nothing is left the hub is treated as unreachable and tiers 2 and 3
#   answer. Unset: every request keeps its own cap. A value that is not a
#   number is ignored with one stderr line.
#
# Per-request timeouts (v0.2.102, W6-AB): connect 2 s (a REFUSED connection
#   — no hub running — fails at once and falls through to tiers 2/3), read
#   30 s (_SECRET_READ_TIMEOUT_S). The hub answers a secret read from the OS
#   keychain, whose own per-op wait is 10 s, so a slow-but-working hub can
#   take well over the former 5 s cap; cutting it off turned a busy keychain
#   into a false "not found". A hub that does not answer in time (or answers
#   5xx / 503 keychain_unavailable) is asked ONCE more, then exit 7.
#
# Hub discovery:
#   1. $VCT_HUB_PORT env var (set by tests / dev launchers)
#   2. ${VCT_STATE_DIR:-$HOME/.vct}/hub.port (written by the launcher
#      on startup; mirrors `launcher/src-tauri/vct-hub/src/server.rs`)
#   3. Default 7700 (matches `DEFAULT_PORT` in server.rs).
#
# Auth (H5, 2026-05-08):
#   Every request carries `Authorization: Bearer <token>` where
#   <token> is read from:
#     1. $VCT_HUB_TOKEN env var (tests / dev harnesses)
#     2. ${VCT_STATE_DIR:-$HOME/.vct}/hub.token (written by the
#        launcher on startup, mode 0o600 on Unix). Mirrors
#        `launcher/src-tauri/vct-hub/src/auth.rs::write_token_file`.
#   If the token file is missing → exit 1 ("hub unreachable" — the
#   launcher hasn't started yet, or it crashed before persisting the
#   token). The hub also returns 401 if the token is wrong (e.g. file
#   stale because the launcher restarted between resolves); we map 401
#   to exit 1 too, so callers see one consistent "talk to the launcher"
#   diagnostic.
#
#   v0.2.91 — STALE-ENV FALLBACK: the env pin above wins on the FIRST
#   attempt, always. On a PROVABLE refusal (401/403), when
#   `$VCT_HUB_TOKEN` is set AND differs from the on-disk token, the
#   request is retried ONCE with the on-disk token (the always-fresh
#   0600 SSOT the hub regenerates on every start) and one definitive
#   line is printed to stderr. A failed retry changes nothing — the
#   exit codes above are a contract. Set `VCT_HUB_TOKEN_STRICT=1` to
#   disable the fallback (harnesses that pin a bad token and assert the
#   401 path).
#
# Project ID resolution (when the first arg looks like a path, not a UUID):
#   GET /api/v1/projects/by-path?path=<folder>  → project_id
#
# Dependencies: curl (always), jq (preferred) OR python3 (fallback).
# Both are available on every supported platform; we never silently
# fail because of a missing parser.
#
# Notes for migrating wrappers:
#   - This script writes ONLY to stdout on success. All diagnostics go
#     to stderr so the caller can `value=$(./vct_secrets_resolve.sh ...)`
#     without inheriting log lines.
#   - No caching in this script. The hub is the source-of-truth: a pause
#     applies to the next call (the active flag is re-read on every
#     request). A value rotated or removed in the launcher can still be
#     served for up to 30 s, the hub's in-process value cache
#     (VCT_HUB_SECRET_CACHE_SECS, see docs/CONFIGURATION.md).

set -euo pipefail

# The project's folder as the hub stores it. Under Git Bash `pwd` and git say
# `/c/Users/...`, a name only that shell knows; vct_windows_tools.sh replaces this.
native_path() { printf '%s' "$1"; }

# Windows (Git Bash): a real Python and jq without CR (the file says why).
case "$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*)
        # shellcheck source=vct_windows_tools.sh disable=SC1091
        . "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/vct_windows_tools.sh"
        ;;
esac

# VCO-REWIRE-BEGIN: orchestrator-root-resolution
# NOTHING IS BAKED HERE, AND THAT IS THE ANSWER — not an omission.
#
# This script needs no orchestrator root at all: the hub owns every lookup,
# and the hub is found through $VCT_HUB_PORT / $VCT_HUB_TOKEN or through
# ${VCT_STATE_DIR:-$HOME/.vct}/hub.{port,token} — all resolvable at run time
# on any machine. Baking a clone path here would add a variable nothing
# reads. `tests/test_v0292_cli_root_resolution_and_prefix.py::
# TestTheShellPairDecision` pins the absence: adding a VCT_ORCHESTRATOR_ROOT
# ladder to this pair goes red on purpose.
#
# The sentinels stay because they declare the span `vco_lib/rewire.py` owns;
# that module walks this file at install time and, finding no placeholder,
# returns it byte-identical. Prior text here claimed the template-drift gate
# `scripts/check_template_drift.py` "enforces" byte-identity with the
# orchestrator's own `.claude/scripts/` copy. That gate was REMOVED in
# PR-39 / v0.2.12 (see `.github/workflows/hook-parity.yml`) and this repo
# tracks no `.claude/scripts/` at all, so the claim had been false for
# eighteen releases.
# VCO-REWIRE-END: orchestrator-root-resolution

err() { printf '[vct-secrets-resolve] %s\n' "$*" >&2; }

# v0.2.102 (W6-AB): the hub accepted the connection but did not answer in
# time — it is RUNNING and busy (typically a slow OS keychain). Never a
# "not found": the key may well be stored.
_HUB_NOT_RESPONDING_MSG="hub did not answer in time (it is running but busy — typically a slow OS keychain); the key may well be stored — retrying is safe."

# ── Time budget (VCT_RESOLVE_MAX_TIME) ──────────────────────────────────
# Milliseconds since the epoch. $EPOCHREALTIME (bash 5+; its decimal mark
# follows the locale) → GNU `date +%s%3N` → whole seconds (macOS's bash 3.2
# + BSD date: coarser, still a bound). MUST MATCH the budget rule of
# vct_secrets_resolve.ps1 (Get-HubRequestTimeoutMs).
_now_ms() {
    local t="${EPOCHREALTIME:-}"
    if [[ -n "$t" ]]; then
        t="${t/,/.}"
        local whole="${t%%.*}" frac="${t#*.}000"
        printf '%s' "$(( 10#$whole * 1000 + 10#${frac:0:3} ))"
        return 0
    fi
    t=$(date +%s%3N 2>/dev/null || true)
    if [[ "$t" =~ ^[0-9]+$ ]]; then
        printf '%s' "$t"
        return 0
    fi
    printf '%s' "$(( $(date +%s) * 1000 ))"
}

# The deadline of this invocation, in epoch ms; empty = no budget.
_RESOLVE_DEADLINE_MS=""
if [[ -n "${VCT_RESOLVE_MAX_TIME:-}" ]]; then
    if [[ "$VCT_RESOLVE_MAX_TIME" =~ ^([0-9]+)(\.([0-9]{1,3}))?$ ]]; then
        _budget_frac="${BASH_REMATCH[3]}000"
        _RESOLVE_DEADLINE_MS=$(( $(_now_ms) + 10#${BASH_REMATCH[1]} * 1000 + 10#${_budget_frac:0:3} ))
        unset _budget_frac
    else
        err "VCT_RESOLVE_MAX_TIME is not a number of seconds; ignored"
    fi
fi

# v0.2.102 (W6-AB) per-request caps, seconds. MUST MATCH
# `vco_lib/project_config.py::SECRET_READ_TIMEOUT_SECONDS` /
# `_CONNECT_TIMEOUT_SECONDS` and `$script:SecretReadTimeoutMs` in
# vct_secrets_resolve.ps1 (pinned by tests/test_secret_read_timeout_parity.py).
_SECRET_READ_TIMEOUT_S=30
_HUB_CONNECT_TIMEOUT_S=2
# Windows needs about 2 s to say that nothing listens on a port. With the 2 s
# above curl gave up first, and a hub that is not running read as a busy one.
case "${OSTYPE:-}" in msys*|cygwin*) _HUB_CONNECT_TIMEOUT_S=6 ;; esac
# Wait before the ONE retry after a 503 keychain_unavailable: the hub's own
# Retry-After (`KEYCHAIN_UNAVAILABLE_RETRY_AFTER_SECS` in modules_api.rs)
# when the header is numeric, clamped to [0, cap]; the hub default below when
# the header is absent or unparseable. MUST MATCH
# `agent_secrets.HUB_RETRY_AFTER_CAP_SECONDS` /
# `_HUB_RETRY_AFTER_DEFAULT_SECONDS` (via `_retry_wait_seconds`),
# `$script:HubRetryAfterCapMs` / `$script:HubRetryWaitMs` in
# vct_secrets_resolve.ps1 and `_VCT_HUB_RETRY_AFTER_CAP_S` /
# `_VCT_HUB_RETRY_WAIT_S` in tools/vct-secrets/vct — pinned for every
# language by tests/test_secret_read_timeout_parity.py.
_HUB_RETRY_WAIT_S=2
_HUB_RETRY_AFTER_CAP_S=5

# Response headers of the MOST RECENT hub request, captured so the retry
# above can honour Retry-After. `--dump-header` works on every curl we ship
# against (unlike the newer `%header{}` / `%{retry_after}` write-out
# variables, which older macOS curls reject — a rejected write-out FAILS the
# whole curl call). One private file per resolver process, removed on exit;
# when it cannot be created the header is simply unread (fallback wait).
_HUB_HEADER_FILE=""
if _HUB_HEADER_FILE=$(mktemp "${TMPDIR:-/tmp}/vct_resolve_headers.XXXXXX" 2>/dev/null); then
    trap '_HUB_HEADER_FILE="${_HUB_HEADER_FILE:-}"; [ -n "$_HUB_HEADER_FILE" ] && rm -f "$_HUB_HEADER_FILE"' EXIT
else
    _HUB_HEADER_FILE=""
fi

# The wait before the one retry, from the LAST response's Retry-After
# header: numeric → clamped to [0, _HUB_RETRY_AFTER_CAP_S]; absent or not a
# plain number → _HUB_RETRY_WAIT_S. MUST MATCH
# `agent_secrets._retry_wait_seconds` and `Get-HubRetryWaitMs` in the .ps1.
_hub_retry_wait_seconds() {
    local raw=""
    if [[ -n "${_HUB_HEADER_FILE:-}" && -r "$_HUB_HEADER_FILE" ]]; then
        raw=$(sed -n 's/^[Rr]etry-[Aa]fter:[[:space:]]*//p' "$_HUB_HEADER_FILE" \
              2>/dev/null | tr -d '\r' | tail -n 1)
    fi
    if [[ "$raw" =~ ^-?[0-9]+([.][0-9]+)?$ ]]; then
        awk -v v="$raw" -v cap="$_HUB_RETRY_AFTER_CAP_S" \
            'BEGIN { if (v < 0) v = 0; if (v > cap) v = cap; printf "%.3f", v }'
    else
        printf '%s' "$_HUB_RETRY_WAIT_S"
    fi
}

# The --max-time for the next hub request: _SECRET_READ_TIMEOUT_S, or what
# is left of the budget when that is less. Returns 1 (nothing printed) when
# the budget is spent — the caller treats that exactly like an unreachable
# hub.
_hub_request_max_time() {
    if [[ -z "$_RESOLVE_DEADLINE_MS" ]]; then
        printf '%s' "$_SECRET_READ_TIMEOUT_S"
        return 0
    fi
    local left=$(( _RESOLVE_DEADLINE_MS - $(_now_ms) ))
    (( left > 0 )) || return 1
    if (( left >= _SECRET_READ_TIMEOUT_S * 1000 )); then
        printf '%s' "$_SECRET_READ_TIMEOUT_S"
    else
        printf '%d.%03d' $(( left / 1000 )) $(( left % 1000 ))
    fi
}

# The --connect-timeout for a request whose --max-time is $1: the
# connect cap, or $1 when that is smaller (a nearly-spent budget).
_hub_connect_timeout() {
    local whole="${1%%.*}"
    if (( 10#$whole >= _HUB_CONNECT_TIMEOUT_S )); then
        printf '%s' "$_HUB_CONNECT_TIMEOUT_S"
    else
        printf '%s' "$1"
    fi
}

# ── Hub port discovery ──────────────────────────────────────────────────
# A valid hub port is an integer in 1..65535; an invalid VCT_HUB_PORT falls
# through to hub.port, then 7700 (v0.2.97 owner ruling). MUST MATCH
# `vct_project_config.sh::_hub_port_value` / `hub_port` (which also warns)
# and `vco_lib/hub_ensure.py::resolve_hub_port`. Pinned for every client by
# `tests/test_v0297_hub_port_clients.py`.
_hub_port_value() {
    # THE value rule (R7b F9) — MUST MATCH `vco_lib.hub_ensure.parse_hub_port`
    # and every other hub-port reader (tests/fixtures/hub_port_cases.json):
    # trim C-locale whitespace at the ends, then ASCII [0-9]{1,5} in 1..65535.
    # A sign, `_`, a non-ASCII numeral or INTERNAL whitespace is invalid. The
    # numeral class is spelled out: `[0-9]` follows the collation locale.
    local v="$1" pad=$' \t\n\v\f\r'
    v="${v#"${v%%[!$pad]*}"}"
    v="${v%"${v##*[!$pad]}"}"
    [[ "$v" =~ ^[0123456789]{1,5}$ ]] || return 1
    (( 10#$v >= 1 && 10#$v <= 65535 )) || return 1
    printf '%s\n' "$((10#$v))"
}

hub_port() {
    if [[ -n "${VCT_HUB_PORT:-}" ]]; then
        _hub_port_value "$VCT_HUB_PORT" && return 0
    fi
    local state_dir="${VCT_STATE_DIR:-$HOME/.vct}"
    local port_file="$state_dir/hub.port"
    if [[ -f "$port_file" ]]; then
        local p
        p=$(cat -- "$port_file" 2>/dev/null)
        _hub_port_value "$p" && return 0
    fi
    # Default — matches launcher's server.rs::DEFAULT_PORT.
    printf '7700\n'
}

# ── Hub auth-token discovery ────────────────────────────────────────────
#
# Returns the token on stdout, or empty string if no token file exists.
# Caller treats empty as "hub not running" (callers can't authenticate
# without it; the hub will return 401).
#
# v0.2.76 Part 4 — PER-PROJECT TOKEN PREFERENCE (MUST MATCH
# `vct_project_config.sh::hub_token`, `vct_project_config.ps1` /
# `vct_secrets_resolve.ps1::Get-HubToken`, and
# `vco_lib/project_config.py::_project_token`): hub_token accepts an
# OPTIONAL project id. When given AND a readable `hub.token.<project_id>`
# exists, that scoped token is returned in preference to the global
# `hub.token`. `VCT_HUB_TOKEN` still wins over both. Falls back to the
# global token when no per-project file exists (compat window). The
# `by-path` lookup passes NO project id (global token); only the `/env`
# call passes the resolved id.
hub_token() {
    local project_id="${1:-}"
    if [[ -n "${VCT_HUB_TOKEN:-}" ]]; then
        printf '%s' "$VCT_HUB_TOKEN"
        return 0
    fi
    local state_dir="${VCT_STATE_DIR:-$HOME/.vct}"
    if [[ -n "$project_id" ]]; then
        local proj_file="$state_dir/hub.token.$project_id"
        if [[ -f "$proj_file" && -r "$proj_file" ]]; then
            tr -d '[:space:]' < "$proj_file"
            return 0
        fi
    fi
    local token_file="$state_dir/hub.token"
    if [[ -f "$token_file" ]]; then
        # Strip ALL whitespace including stray trailing newline.
        # Same pattern as hub_port — robust against editor-saved files.
        tr -d '[:space:]' < "$token_file"
        return 0
    fi
    # No token file → emit empty. Caller maps that to exit 1.
    printf ''
}

# ── Stale-env hub-token fallback (v0.2.91, WP-D item 4) ─────────────────
#
# MUST MATCH the SSOT `vco_lib/project_config.py::_stale_env_token_fallback`
# and the mirrors in `vct_project_config.sh`, both `.ps1` siblings,
# `claude_mcp_servers/wrappers/_base.py`,
# `launcher/tools/vct-cli/src/main.rs` and `tools/vct-secrets/vct`.
# Locked by tests/test_stale_env_token_parity_v0291.py (the F-8
# quadruplet + the Python SSOT driven through the same fixtures).
#
# WHY: `$VCT_HUB_TOKEN` wins over the file on every FIRST attempt (that is
# the tests/dev pin contract). But the hub regenerates `hub.token` on each
# start, so a shell that exported the token before an update presents a
# value the hub refuses — every resolve then 401s until that shell dies.
# After a PROVABLE refusal (401/403) we retry ONCE with the on-disk token
# (the always-fresh 0600 SSOT) and print one definitive line. Nothing
# loops, respawns, or restarts; a failed retry keeps today's error path.

# The ONE definitive line. Byte-identical across every mirror.
_VCT_STALE_ENV_TOKEN_MESSAGE="stale VCT_HUB_TOKEN in env overridden by on-disk hub.token — run \`unset VCT_HUB_TOKEN\` or open a new shell"
_VCT_STALE_ENV_WARNED=0

_warn_stale_env_token() {
    # Once per process — a chain that calls hub_get twice must not print
    # the same fix twice.
    if (( _VCT_STALE_ENV_WARNED == 0 )); then
        _VCT_STALE_ENV_WARNED=1
        err "$_VCT_STALE_ENV_TOKEN_MESSAGE"
    fi
}

hub_token_on_disk() {
    # $1 = optional project id. Prints the ON-DISK token, IGNORING
    # $VCT_HUB_TOKEN, preserving this call-site's scoped-vs-global
    # semantics (scoped `hub.token.<id>` preferred when an id is given).
    # Prints empty when nothing readable exists.
    local project_id="${1:-}"
    local state_dir="${VCT_STATE_DIR:-$HOME/.vct}"
    if [[ -n "$project_id" ]]; then
        local proj_file="$state_dir/hub.token.$project_id"
        if [[ -f "$proj_file" && -r "$proj_file" ]]; then
            local scoped
            scoped=$(tr -d '[:space:]' < "$proj_file" 2>/dev/null) || scoped=""
            if [[ -n "$scoped" ]]; then
                printf '%s' "$scoped"
                return 0
            fi
        fi
    fi
    local token_file="$state_dir/hub.token"
    if [[ -f "$token_file" && -r "$token_file" ]]; then
        tr -d '[:space:]' < "$token_file" 2>/dev/null || printf ''
        return 0
    fi
    printf ''
}

hub_stale_env_fallback_token() {
    # $1 = optional project id. Prints the on-disk token to retry with
    # and returns 0, or returns 1 (no output) to leave today's path
    # alone. Rules, in order (identical in every mirror):
    #   1. VCT_HUB_TOKEN_STRICT=1        → 1 (the pin is authoritative)
    #   2. VCT_HUB_TOKEN unset/empty     → 1 (nothing was pinned)
    #   3. no readable on-disk token     → 1 (nothing better to try)
    #   4. on-disk == env (whitespace-normalised) → 1 (pin is not stale)
    local project_id="${1:-}"
    # Trimmed comparison to the literal 1 — the SSOT's spelling, so a
    # `VCT_HUB_TOKEN_STRICT=1` written with a trailing newline/CR means the
    # same thing in bash, PowerShell, Rust and Python.
    [[ "$(printf '%s' "${VCT_HUB_TOKEN_STRICT:-}" | tr -d '[:space:]')" == "1" ]] \
        && return 1
    local env_tok="${VCT_HUB_TOKEN:-}"
    env_tok=$(printf '%s' "$env_tok" | tr -d '[:space:]')
    [[ -n "$env_tok" ]] || return 1
    local disk_tok
    disk_tok=$(hub_token_on_disk "$project_id")
    [[ -n "$disk_tok" ]] || return 1
    [[ "$disk_tok" == "$env_tok" ]] && return 1
    printf '%s' "$disk_tok"
    return 0
}

# ── HTTP helpers ────────────────────────────────────────────────────────
#
# We use curl directly so we can capture the HTTP status separately from
# the body. `--fail` would conflate 404 (project not found) and connection
# refused (hub unreachable) into the same exit code, which is exactly the
# distinction the contract needs to preserve.
#
# Auth: every call carries `Authorization: Bearer <token>`. The token
# is passed via `--header @-` so it's NEVER visible in `ps`/process
# listings (curl reads the header from stdin via the `@-` form).
# Without this, `--header "Authorization: Bearer abc..."` would put the
# secret on argv where any process on the box could read it via
# /proc/<pid>/cmdline.
_hub_curl() {
    # $1 = full url, $2 = bearer token.
    # echoes "<status>\t<body>"; returns 1 when curl itself fails because
    # nothing answered the connection (refused / budget spent), 3 when the
    # hub was reached but did not answer in time (v0.2.102: curl 28
    # timeout, 52 empty reply, 55/56 send/recv failure after connect).
    #
    # `--header @-` reads the header line from stdin. We feed exactly
    # one line: "Authorization: Bearer <token>". This keeps the token
    # off argv. The `<<<` here-string gives us a single-line stdin
    # without an extra subshell.
    local url="$1" token="$2"
    local body status max_time crc=0
    max_time=$(_hub_request_max_time) || return 1
    local curl_args=(--silent --show-error --noproxy '*' --max-time "$max_time" \
                     --connect-timeout "$(_hub_connect_timeout "$max_time")")
    if [[ -n "${_HUB_HEADER_FILE:-}" ]]; then
        # Truncate first so a FAILED request never leaves the PREVIOUS
        # answer's Retry-After behind (the file outlives each curl).
        : >"$_HUB_HEADER_FILE" 2>/dev/null || true
        curl_args+=(--dump-header "$_HUB_HEADER_FILE")
    fi
    body=$(curl "${curl_args[@]}" \
                --header @- \
                --output - --write-out '\n%{http_code}' "$url" \
                <<<"Authorization: Bearer ${token}" 2>&1) || crc=$?
    if (( crc != 0 )); then
        case "$crc" in
            28|52|55|56) return 3 ;;
            *) return 1 ;;
        esac
    fi
    # Last line is the status; everything before is the body.
    status="${body##*$'\n'}"
    body="${body%$'\n'*}"
    printf '%s\t%s\n' "$status" "$body"
}

hub_get() {
    # $1 = path-with-query (no leading slash)
    # echoes "<status>\t<body>" on stdout; exit non-zero only when curl
    # itself fails (1 = connection refused / budget spent, 3 = the hub did
    # not answer in time — v0.2.102), not on 4xx. Returns exit 2
    # specifically when no token file exists (so caller can map it
    # to "hub unreachable" without trying the request).
    local path="$1"
    # v0.2.76 Part 4: optional 2nd arg = project id for a per-project
    # route (`/env`). When set, hub_token prefers the scoped
    # `hub.token.<id>`. The `by-path` lookup passes no id → global token.
    local project_id="${2:-}"
    local port token
    port=$(hub_port)
    token=$(hub_token "$project_id")
    if [[ -z "$token" ]]; then
        return 2
    fi
    local url="http://127.0.0.1:${port}/api/v1/${path}"
    local result status
    result=$(_hub_curl "$url" "$token") || return $?
    status="${result%%$'\t'*}"
    # v0.2.91 (WP-D item 4): a PROVABLE credential refusal is the ONLY
    # trigger for the one-shot on-disk-token retry. Every other status —
    # and a strict pin, an absent env token, an identical on-disk token,
    # or a retry that is ALSO refused — falls through to the original
    # result, so the exit-code contract above is byte-identical.
    case "$status" in
        401|403)
            local fallback retry retry_status
            if fallback=$(hub_stale_env_fallback_token "$project_id"); then
                if retry=$(_hub_curl "$url" "$fallback"); then
                    retry_status="${retry%%$'\t'*}"
                    # ADOPT only an answer that PROVES the fallback
                    # credential was accepted: 2xx, or 404 (the hub
                    # answers "no row" only AFTER its auth middleware
                    # accepted the bearer — a post-auth answer like a
                    # 200). Anything else — 5xx included — proves
                    # nothing, so the ORIGINAL 401/403 stands and no
                    # definitive line is printed (v0.2.91 wave-3,
                    # MINOR-1).
                    case "$retry_status" in
                        2??|404)
                            _warn_stale_env_token
                            printf '%s\n' "$retry"
                            return 0
                            ;;
                        *) : ;;   # not proof — keep the original refusal
                    esac
                fi
            fi
            ;;
    esac
    printf '%s\n' "$result"
}

# ── JSON extraction ─────────────────────────────────────────────────────
#
# Try jq first (faster, ubiquitous). Fall back to a one-shot python3
# extractor when jq isn't on PATH — Python 3 is installed on every
# platform we ship the orchestrator on.
json_extract() {
    # $1 = json body, $2 = jq-style path (e.g. ".id" or ".error.code"
    #                                       or '."GITHUB_TOKEN"')
    local body="$1" path="$2"
    if command -v jq >/dev/null 2>&1; then
        printf '%s' "$body" | jq -r "$path // empty"
        return 0
    fi
    if command -v python3 >/dev/null 2>&1; then
        # Pipe the body via stdin so we don't have to escape it; pass
        # the path as argv. Python's split-on-quoted-segments handles
        # both `.id` and `."GITHUB_TOKEN"` correctly.
        printf '%s' "$body" | VCT_JSON_PATH="$path" python3 -c '
import json, os, sys

raw = sys.stdin.read()
try:
    data = json.loads(raw)
except Exception:
    sys.exit(0)

path = os.environ.get("VCT_JSON_PATH", "")
keys = []
i = 0
n = len(path)
while i < n:
    if path[i] == ".":
        i += 1
        if i < n and path[i] == "\"":
            j = path.find("\"", i + 1)
            if j == -1:
                sys.exit(0)
            keys.append(path[i + 1:j])
            i = j + 1
        else:
            j = i
            while j < n and path[j] not in (".",):
                j += 1
            if j > i:
                keys.append(path[i:j])
            i = j
    else:
        sys.exit(0)

out = data
for k in keys:
    if isinstance(out, dict) and k in out:
        out = out[k]
    else:
        sys.exit(0)
if isinstance(out, str):
    sys.stdout.write(out)
else:
    sys.stdout.write(json.dumps(out))
'
        return 0
    fi
    err "neither jq nor python3 found on PATH; cannot parse hub response"
    return 1
}

# ── Project ID resolution ───────────────────────────────────────────────
#
# Heuristic: if the arg starts with `/` or `./` or `../` or contains a
# path separator → treat as a folder. Otherwise → treat as a project_id
# (UUID hex). Cheap to be wrong here: a misclassified path will 404 the
# UUID lookup; a misclassified id (rare) will 404 the by-path lookup.
looks_like_path() {
    # Cross-OS note (must match vct_secrets_resolve.ps1::Test-LooksLikePath):
    # this `case`/glob form has no operator-precedence pitfall, so the v0.2.73
    # PowerShell fix (parenthesising the `-and` drive-letter clause) has no
    # analog here — the two stay behaviourally identical.
    case "$1" in
        /*|./*|../*) return 0 ;;
        [A-Za-z]:[\\/]*) return 0 ;;  # C:\Users\... under Git Bash
        *) [[ "$1" == */* ]] && return 0 ;;
    esac
    return 1
}

resolve_project_id() {
    # $1 = arg (path or id). Echoes the project_id on success.
    local arg="$1"
    if ! looks_like_path "$arg"; then
        # Already a project_id; trust it. (The hub will 404 on the env
        # call if it's bogus — same exit-code mapping.)
        printf '%s' "$arg"
        return 0
    fi
    # Folder lookup via /projects/by-path?path=<arg>.
    local result status body rc
    set +e
    result=$(hub_get "projects/by-path?path=$(url_encode "$(native_path "$arg")")")
    rc=$?
    set -e
    if [[ $rc -eq 2 ]]; then
        err "hub.token missing; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return 1
    fi
    if [[ $rc -eq 3 ]]; then
        err "$_HUB_NOT_RESPONDING_MSG"
        return 7
    fi
    if [[ $rc -ne 0 ]]; then
        err "hub unreachable; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return 1
    fi
    status="${result%%$'\t'*}"
    body="${result#*$'\t'}"
    case "$status" in
        200)
            local id
            id=$(json_extract "$body" '.id')
            if [[ -z "$id" ]]; then
                err "hub returned 200 but no .id field; body=$body"
                return 2
            fi
            printf '%s' "$id"
            ;;
        401)
            # Stale token (launcher restarted between resolves) or the
            # token file we read doesn't match what the hub generated.
            # Treat as "hub unreachable" so callers see one consistent
            # diagnostic. The user fix is the same: restart resolver
            # / re-source env.
            err "hub returned 401 unauthorized; the launcher may have restarted (token rotated). Try again. If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return 1
            ;;
        404)
            err "no project registered at path: $arg"
            return 2
            ;;
        400)
            err "hub rejected path query: $body"
            return 2
            ;;
        5??)
            # v0.2.102: the hub is running but failed to answer — retryable.
            err "hub returned status $status for by-path lookup (the hub is running but could not answer — retrying is safe); body=$body"
            return 7
            ;;
        *)
            err "hub returned status $status for by-path lookup; body=$body"
            return 1
            ;;
    esac
}

# ── URL-encode (POSIX-y, no Python dep here) ────────────────────────────
url_encode() {
    local s="$1" out="" c
    local i len=${#s}
    for ((i = 0; i < len; i++)); do
        c="${s:i:1}"
        case "$c" in
            [a-zA-Z0-9._~/-]) out+="$c" ;;
            *) out+=$(printf '%%%02X' "'$c") ;;
        esac
    done
    printf '%s' "$out"
}

# ── Tier 1: hub (keychain) ──────────────────────────────────────────────
read_key_hub() {
    # $1 = project_id_or_folder, $2 = key. Prints the value on success.
    # Return codes preserve the historical contract (1=hub unreachable,
    # 2=project not registered, 3=key_not_active, 4=key missing from a
    # 200 body) — the chain caller remembers this code and reuses it as
    # the final exit when tiers 2 and 3 also miss.
    #
    # v0.2.102 (W6-AB): code 7 (the hub is running but did not answer in
    # time / answered 5xx / its keychain is temporarily unavailable) gets
    # exactly ONE retry of the whole tier-1 attempt — a slow keychain op
    # keeps running on the hub and its value lands in the hub's cache, so
    # the retry is usually answered at once. MUST MATCH
    # `agent_secrets._hub_get` and `Read-KeyHub` in the .ps1.
    local pid_arg="$1" key="$2" rc
    _read_key_hub_attempt "$pid_arg" "$key" && return 0
    rc=$?
    [[ $rc -eq 7 ]] || return $rc
    # No budget left for a retry: report what the first attempt proved.
    _hub_request_max_time >/dev/null || return 7
    sleep "${_HUB_RETRY_WAIT:-0}"
    _read_key_hub_attempt "$pid_arg" "$key" && return 0
    rc=$?
    # A retry that could not even connect (the budget ran out, or the hub
    # went away between attempts) does not erase what the first attempt
    # proved: a running hub that could not answer yet.
    [[ $rc -eq 1 ]] && rc=7
    return $rc
}

_read_key_hub_attempt() {
    local pid_arg="$1" key="$2"
    local pid rc
    _HUB_RETRY_WAIT=0
    set +e
    pid=$(resolve_project_id "$pid_arg")
    rc=$?
    set -e
    if [[ $rc -ne 0 ]]; then
        # resolve_project_id already printed the diagnostic (1, 2 or 7).
        return $rc
    fi
    read_key_hub_env "$pid" "$key"
}

# read_key_hub_env with read_key_hub's ONE retry on code 7 (resolve-many's
# per-key tier 1). MUST MATCH read_key_hub's retry rule.
read_key_hub_env_retrying() {
    local rc
    _HUB_RETRY_WAIT=0
    read_key_hub_env "$1" "$2" && return 0
    rc=$?
    [[ $rc -eq 7 ]] || return $rc
    _hub_request_max_time >/dev/null || return 7
    sleep "${_HUB_RETRY_WAIT:-0}"
    read_key_hub_env "$1" "$2" && return 0
    rc=$?
    [[ $rc -eq 1 ]] && rc=7
    return $rc
}

# Tier 1 for an ALREADY-RESOLVED project id (resolve-many looks the project
# up once and calls this per key). Same return codes as read_key_hub.
read_key_hub_env() {
    local pid="$1" key="$2" rc
    local result status body
    set +e
    # Per-project route → pass the resolved project id so hub_token
    # prefers the scoped `hub.token.<id>` (v0.2.76 Part 4).
    result=$(hub_get "projects/$(url_encode "$pid")/env?key=$(url_encode "$key")" "$pid")
    rc=$?
    set -e
    if [[ $rc -eq 2 ]]; then
        err "hub.token missing; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return 1
    fi
    if [[ $rc -eq 3 ]]; then
        err "$_HUB_NOT_RESPONDING_MSG"
        return 7
    fi
    if [[ $rc -ne 0 ]]; then
        err "hub unreachable; is the launcher running? If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
        return 1
    fi
    status="${result%%$'\t'*}"
    body="${result#*$'\t'}"
    case "$status" in
        200)
            local val
            val=$(json_extract "$body" ".\"$key\"")
            if [[ -z "$val" ]]; then
                err "hub returned 200 but no $key field; body=$body"
                return 4
            fi
            printf '%s' "$val"
            ;;
        401)
            # See note in resolve_project_id: stale token → exit 1 to
            # match the "hub unreachable" semantics callers already
            # know how to surface.
            err "hub returned 401 unauthorized; the launcher may have restarted (token rotated). Try again. If VCO was just updated, restart the launcher and reload the editor window (a pre-update session may hold a stale VCT_HUB_TOKEN)."
            return 1
            ;;
        404)
            local code
            code=$(json_extract "$body" '.error.code')
            case "$code" in
                project_not_found)
                    err "project $pid not found in launcher.db"
                    return 2
                    ;;
                key_not_active)
                    err "key $key not active for project $pid (not declared by any installed module, or not granted to this project; a paused key answers the distinct key_paused code)"
                    return 3
                    ;;
                key_paused)
                    # v0.2.101 (Q7 / audit P3-1): the key EXISTS but its
                    # per-(scope, key, requester) active flag is off. Same
                    # tier-1 exit as key_not_active (3) and the same chain
                    # semantics — the outer read_key still consults the file
                    # store + project .env (independent stores) — but the
                    # message names the pause so a full-chain miss is honest
                    # about WHY. Writers that must not shadow a pause
                    # (openai_key's .env migration) branch on the hub code,
                    # not on this exit.
                    err "key $key exists but is paused for project $pid (resume it in the launcher's Secrets panel; the value is not served while paused)"
                    return 3
                    ;;
                *)
                    err "hub 404 with unknown code $code; body=$body"
                    return 4
                    ;;
            esac
            ;;
        403)
            # v0.2.77 L3-F3: a 403 is a scoped-credential boundary REFUSAL on
            # the gated /env route (flip default-denies the global hub.token,
            # or a token for another project was presented). Classify it
            # distinctly (exit 5) with an HONEST message — NOT the misleading
            # "hub unreachable; is the launcher running?" the catch-all used
            # to emit. The outer read_key chain still consults the file store
            # (tier 2) + project .env (tier 3) — legitimate secrets tiers — so
            # a keychain-route refusal does not strand a file-store key; exit 5
            # only surfaces if those also miss.
            err "hub returned 403 forbidden for $key (project $pid): the global hub.token is refused on /env (per-project token required) or a token for another project was presented. Present the scoped hub.token.$pid (this resolver already prefers it; the hub mints one on first request). The legacy VCT_HUB_LEGACY_GLOBAL_ENV escape hatch was removed in v0.2.97."
            return 5
            ;;
        503)
            # v0.2.82 WP-4a: the hub reached its keychain but could NOT read
            # it. `keychain_locked` — the whole OS keychain is locked (refused
            # for both the full-env and ?key= forms before any Entry is
            # built); `keychain_error` — a per-key non-lock keychain read
            # failed on this ?key= lookup. Both are UNAVAILABILITY of tier 1's
            # backing store, NOT an authorization decision (unlike the 404
            # key_not_active arm above), so they classify distinctly as exit 6
            # with an HONEST message naming the lock/error state — NOT the
            # misleading "hub unreachable" the catch-all would emit. The outer
            # read_key chain still consults the file store (tier 2) + project
            # .env (tier 3) — INDEPENDENT sanctioned stores that never
            # depended on the keychain — so a locked keychain does not strand
            # a file-store key; exit 6 only surfaces if those also miss. Any
            # OTHER 503 (e.g. a future service_misconfigured) keeps the
            # catch-all exit 1. Mirrors `agent_secrets.py`'s 503 branch and
            # `vct_secrets_resolve.ps1`'s `503 {` arm.
            local code503
            code503=$(json_extract "$body" '.error.code')
            case "$code503" in
                keychain_locked)
                    err "hub could not read the OS keychain for $key (project $pid): the login keychain is locked — on Linux, click Unlock keychain in the launcher or unlock it from your desktop's Passwords app; on macOS, unlock it in Keychain Access; then retry."
                    return 6
                    ;;
                keychain_error)
                    err "hub could not read the OS keychain for $key (project $pid): a per-key keychain read failed (the key may exist but is currently unreadable) — on Linux, click Unlock keychain in the launcher or unlock it from your desktop's Passwords app; on macOS, unlock it in Keychain Access; then retry."
                    return 6
                    ;;
                keychain_unavailable)
                    # v0.2.102: TEMPORARY — a keychain op timed out / the hub's
                    # keychain worker is stuck. Nothing to unlock: the caller
                    # (read_key_hub) retries ONCE after the hub's Retry-After,
                    # then exit 7 — the retryable "store unavailable" code,
                    # distinct from exit 6 (locked/unreadable: unlock it).
                    err "hub could not read the OS keychain for $key (project $pid): the keychain is temporarily unavailable (a keychain operation timed out) — retry in a few seconds."
                    _HUB_RETRY_WAIT=$(_hub_retry_wait_seconds)
                    return 7
                    ;;
                *)
                    # v0.2.102: any other 503 — the hub is running but could
                    # not answer. Retryable (exit 7), never a "not found".
                    err "hub returned status 503 (code $code503; the hub is running but could not answer — retrying is safe); body=$body"
                    return 7
                    ;;
            esac
            ;;
        400)
            err "hub rejected request: $body"
            return 4
            ;;
        5??)
            # v0.2.102: the hub is running but failed to answer — retryable.
            err "hub returned status $status (the hub is running but could not answer — retrying is safe); body=$body"
            return 7
            ;;
        *)
            err "hub returned status $status; body=$body"
            return 1
            ;;
    esac
}

# ── Tier 2: file store ($VCT_SECRETS_DIR, default ~/.vct-secrets) ───────
#
# Mirrors `vco_lib/agent_secrets.py::_file_store_get` (must match):
# projects/<NAME>/<key> first (when a project NAME applies), then
# shared/<key>. Strips exactly ONE trailing newline (vct-exec
# semantics). A simple first arg (no path separators) is used verbatim
# as the file-store project name; a path walks up for a `.vct-project`
# marker file.
secrets_root() {
    printf '%s' "${VCT_SECRETS_DIR:-$HOME/.vct-secrets}"
}

detect_file_project_name() {
    # $1 = the original project arg (path or simple name). Prints the
    # file-store project NAME, or nothing when none applies.
    local arg="$1"
    if [[ -n "$arg" ]] && ! looks_like_path "$arg"; then
        printf '%s' "$arg"
        return 0
    fi
    local cur
    cur=$(cd "$(dirname "$arg" 2>/dev/null || printf '.')" 2>/dev/null && pwd) || return 0
    if [[ -d "$arg" ]]; then
        cur=$(cd "$arg" && pwd) || return 0
    fi
    while [[ -n "$cur" && "$cur" != "/" ]]; do
        if [[ -f "$cur/.vct-project" ]]; then
            local name
            name=$(head -n 1 "$cur/.vct-project" 2>/dev/null | tr -d '[:space:]')
            [[ -n "$name" ]] && printf '%s' "$name"
            return 0
        fi
        cur=$(dirname "$cur")
    done
    return 0
}

read_file_strip_one_newline() {
    # $1 = file. Prints contents with exactly ONE trailing newline
    # stripped (command substitution would strip ALL — we preserve any
    # additional ones to match the Python helper byte-for-byte).
    local f="$1" raw
    raw=$(cat "$f" 2>/dev/null; printf x) || return 1
    raw="${raw%x}"
    raw="${raw%$'\n'}"
    printf '%s' "$raw"
}

# Per-project opt-out marker for the tier-2 SHARED fallback. MIRRORED,
# byte-for-byte, in vco_lib/agent_secrets.py (NO_SHARED_FALLBACK_MARKER),
# templates/scripts/vct_secrets_resolve.ps1 ($VctNoSharedFallbackMarker) and
# tools/vct-secrets/vct — and WRITTEN by the launcher's shared-secrets toggle
# in launcher/src-tauri/src/commands/secrets_cmd.rs. The five spellings are
# locked by tests/test_no_shared_fallback_marker_parity.py; the BEHAVIOUR is
# pinned by tests/test_vct_secrets_resolve.sh. Change one, change all five.
# Deliberately NOT `VCT_`-prefixed: this is a literal that must match four
# sibling files, not a knob. A VCT_-shaped global reads as configuration and
# would invite someone to override it, which would disable the gate.
NO_SHARED_FALLBACK_MARKER=".no-shared-fallback"

shared_fallback_disabled() {
    # $1 = file-store project NAME (may be empty), $2 = store root.
    # Return 0 (true) when that project has opted out of shared/.
    #
    # An empty name means the caller has no project identity, so there is
    # nothing to opt out of. The literal name "shared" is excluded too:
    # opting the shared scope out of itself is meaningless, and honouring a
    # stray projects/shared/ orphan there would silently kill every shared
    # read. Must match agent_secrets._shared_fallback_disabled,
    # Test-SharedFallbackDisabled (.ps1) and vct::shared_fallback_disabled.
    local name="$1" root="$2"
    [[ -n "$name" && "$name" != "shared" ]] || return 1
    [[ -e "$root/projects/$name/$NO_SHARED_FALLBACK_MARKER" ]]
}

file_store_get() {
    # $1 = project arg, $2 = key. Prints the value; return 1 on miss.
    local proj_arg="$1" key="$2"
    local root name f
    root=$(secrets_root)
    name=$(detect_file_project_name "$proj_arg")
    if [[ -n "$name" && -f "$root/projects/$name/$key" ]]; then
        read_file_strip_one_newline "$root/projects/$name/$key"
        return 0
    fi
    # Tier-2 half of the launcher's per-project "Disable shared secrets"
    # gate. Without it the toggle silenced tier 1 while tier 2 kept serving
    # the very values the user opted out of.
    if shared_fallback_disabled "$name" "$root"; then
        return 1
    fi
    f="$root/shared/$key"
    if [[ -f "$f" ]]; then
        read_file_strip_one_newline "$f"
        return 0
    fi
    return 1
}

# ── Tier 3: the project's own .env (READ-ONLY, lowest priority) ─────────
#
# Parsing rule (must match vct_secrets_resolve.ps1 and
# agent_secrets.py::_parse_dotenv_value): line-oriented; accept
# `KEY=VALUE` and `export KEY=VALUE`; strip one matching pair of
# single/double quotes; NO variable expansion, NO command substitution;
# first match wins. Never writes, never caches, never re-exports.
dotenv_get() {
    # $1 = project folder, $2 = key. Prints the value; return 1 on miss.
    local folder="$1" key="$2"
    local f="$folder/.env"
    [[ -f "$f" ]] || return 1
    local line s k v
    while IFS= read -r line || [[ -n "$line" ]]; do
        # ltrim
        s="${line#"${line%%[![:space:]]*}"}"
        case "$s" in
            "export "*)
                s="${s#export }"
                s="${s#"${s%%[![:space:]]*}"}"
                ;;
        esac
        [[ -z "$s" || "$s" == \#* ]] && continue
        [[ "$s" == *=* ]] || continue
        k="${s%%=*}"
        k="${k%"${k##*[![:space:]]}"}"
        [[ "$k" == "$key" ]] || continue
        v="${s#*=}"
        # trim surrounding whitespace (also strips a CR from CRLF lines)
        v="${v#"${v%%[![:space:]]*}"}"
        v="${v%"${v##*[![:space:]]}"}"
        # strip ONE matching pair of quotes
        if [[ ${#v} -ge 2 ]]; then
            local first="${v:0:1}" last="${v: -1}"
            if [[ "$first" == "$last" && ( "$first" == '"' || "$first" == "'" ) ]]; then
                v="${v:1:${#v}-2}"
            fi
        fi
        printf '%s' "$v"
        return 0
    done < "$f"
    return 1
}

# ── Tiers 2 + 3 for one key (shared by read_key and read_many) ──────────
read_key_local() {
    # $1 = project_id_or_folder, $2 = key. Prints the value; return 1 on miss.
    local pid_arg="$1" key="$2"
    local val
    # Tier 2: file store.
    set +e
    val=$(file_store_get "$pid_arg" "$key")
    local rc2=$?
    set -e
    if [[ $rc2 -eq 0 ]]; then
        printf '%s' "$val"
        return 0
    fi
    # Tier 3: project .env — only when the first arg names a folder (a
    # bare project id gives no folder to read; if the hub is up the key
    # already had its tier-1 chance).
    if looks_like_path "$pid_arg"; then
        local env_dir="$pid_arg"
        [[ -f "$env_dir" ]] && env_dir=$(dirname "$env_dir")
        set +e
        val=$(dotenv_get "$env_dir" "$key")
        local rc3=$?
        set -e
        if [[ $rc3 -eq 0 ]]; then
            printf '%s' "$val"
            return 0
        fi
    else
        err "tier 3 (.env) skipped: first arg is a project id, not a folder — re-invoke with the project folder to consult its .env"
    fi
    return 1
}

# ── Main subcommand: read a single key through the full chain ───────────
read_key() {
    # $1 = project_id_or_folder, $2 = key.
    # Chain: hub (tier 1) → file store (tier 2) → project .env (tier 3).
    # The final exit code on all-miss is TIER 1's code, preserving the
    # historical contract (exit 3 = key_not_active only after tiers 2
    # and 3 also missed).
    local pid_arg="$1" key="$2"
    local val tier1_rc
    set +e
    val=$(read_key_hub "$pid_arg" "$key")
    tier1_rc=$?
    set -e
    if [[ $tier1_rc -eq 0 ]]; then
        printf '%s' "$val"
        return 0
    fi
    set +e
    val=$(read_key_local "$pid_arg" "$key")
    local rc_local=$?
    set -e
    if [[ $rc_local -eq 0 ]]; then
        printf '%s' "$val"
        return 0
    fi
    err "key $key unresolved after hub (tier 1), file store (tier 2), and project .env (tier 3)$(_store_unavailable_note "$tier1_rc")"
    return $tier1_rc
}

# Suffix for an all-miss line when tier 1 could not be ASKED (exit 7): the
# miss proves nothing, so the line must not read as "the key is absent".
_store_unavailable_note() {
    [[ "$1" -eq 7 ]] || return 0
    printf '%s' " — but the hub could not be asked (secret store busy), so the key may well exist; retrying is safe"
}

# ── Shared-only mode (v0.2.98) ──────────────────────────────────────────
#
# Owner ruling 2026-09-26: VCO's OWN consumers (embeddings, gateway,
# codegraph, hooks) resolve ONLY VCO's slot — the shared `openai_api_key`.
# Never a project scope, never a project `.env`, never the generic env
# var. MUST MATCH `Read-Key -SharedOnly` in vct_secrets_resolve.ps1.
file_store_get_shared_only() {
    # $1 = project arg (used ONLY for the .no-shared-fallback opt-out
    # marker — NEVER for a projects/<NAME>/<key> read), $2 = key.
    # Prints the value; return 1 on miss.
    local proj_arg="$1" key="$2"
    local root name
    root=$(secrets_root)
    name=$(detect_file_project_name "$proj_arg")
    if shared_fallback_disabled "$name" "$root"; then
        return 1
    fi
    local f="$root/shared/$key"
    if [[ -f "$f" ]]; then
        read_file_strip_one_newline "$f"
        return 0
    fi
    return 1
}

read_key_shared_only() {
    # $1 = project_id_or_folder, $2 = key. See the Usage header: tier 1
    # UNCHANGED (same route, same requester project, same exit-code
    # contract; the matrix gates what the HUB answers, and a hub refusal
    # still falls through to the file store rather than stopping the
    # chain), tier 2 = shared/<key> only, tier 3 never. The all-miss
    # diagnostic names ONLY the tiers this mode actually consulted.
    local pid_arg="$1" key="$2"
    local val tier1_rc rc2
    set +e
    val=$(read_key_hub "$pid_arg" "$key")
    tier1_rc=$?
    set -e
    if [[ $tier1_rc -eq 0 ]]; then
        printf '%s' "$val"
        return 0
    fi
    set +e
    val=$(file_store_get_shared_only "$pid_arg" "$key")
    rc2=$?
    set -e
    if [[ $rc2 -eq 0 ]]; then
        printf '%s' "$val"
        return 0
    fi
    err "key $key unresolved after hub (tier 1) and the shared file store (tier 2, --shared-only; the projects/ leg and the project .env (tier 3) are not consulted in this mode)$(_store_unavailable_note "$tier1_rc")"
    return $tier1_rc
}

# ── resolve-many: several keys, one process (see Usage) ─────────────────
# MUST MATCH Read-Many in vct_secrets_resolve.ps1.
read_many() {
    local pid_arg="$1"
    shift
    local key
    for key in "$@"; do
        if ! [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            err "resolve-many: not an env-var-shaped key name: $key"
            return 64
        fi
    done
    # The project is looked up ONCE; its code stands for tier 1 of every key
    # until a key's own tier-1 answer says otherwise.
    local pid hub_rc
    set +e
    pid=$(resolve_project_id "$pid_arg")
    hub_rc=$?
    if [[ $hub_rc -eq 7 ]] && _hub_request_max_time >/dev/null; then
        # v0.2.102: the ONE retry (see read_key_hub).
        pid=$(resolve_project_id "$pid_arg")
        hub_rc=$?
        [[ $hub_rc -eq 1 ]] && hub_rc=7
    fi
    set -e
    local first_miss=0 val rc
    for key in "$@"; do
        rc=$hub_rc
        val=""
        if [[ $hub_rc -eq 0 ]]; then
            set +e
            val=$(read_key_hub_env_retrying "$pid" "$key")
            rc=$?
            set -e
            # The hub stopped answering (or the budget is spent), or it is
            # running but could not answer even after its one retry
            # (v0.2.102: 7): do not wait on it again for the remaining keys.
            [[ $rc -eq 1 || $rc -eq 7 ]] && hub_rc=$rc
        fi
        if [[ $rc -ne 0 ]]; then
            set +e
            val=$(read_key_local "$pid_arg" "$key")
            local rc_local=$?
            set -e
            if [[ $rc_local -eq 0 ]]; then
                rc=0
            else
                err "key $key unresolved after hub (tier 1), file store (tier 2), and project .env (tier 3)$(_store_unavailable_note "$rc")"
            fi
        fi
        if [[ $rc -eq 0 && ( "$val" == *$'\n'* || "$val" == *$'\r'* ) ]]; then
            err "resolve-many: the value of $key holds a line break and cannot be printed as one KEY=VALUE line — resolve it with the single-key form"
            rc=4
        fi
        if [[ $rc -eq 0 ]]; then
            printf '%s=%s\n' "$key" "$val"
        elif [[ $first_miss -eq 0 ]]; then
            first_miss=$rc
        fi
    done
    return $first_miss
}

# ── Entry point ─────────────────────────────────────────────────────────
main() {
    if [[ $# -lt 2 || ( "$1" == "resolve-many" && $# -lt 3 ) || ( "$1" == "--shared-only" && $# -ne 3 ) ]]; then
        cat >&2 <<EOF
Usage:
  $0 <project_id_or_folder> <secret_key>
  $0 --shared-only <project_id_or_folder> <secret_key>
      (tier 1 unchanged; tier 2 reads shared/<key> only — the projects/
       leg and the project .env (tier 3) are not consulted)
  $0 resolve-project <folder>
  $0 resolve-many <project_id_or_folder> KEY [KEY...]
      (one KEY=VALUE line per resolved key)

VCT_RESOLVE_MAX_TIME=<seconds> bounds the total time spent on the hub.

Resolution chain: hub (keychain) -> file store (~/.vct-secrets) ->
project .env (read-only; folder arg only).

Exit codes (non-zero = key ALSO missed the file store + project .env):
  0  success
  1  hub unreachable
  2  project not registered
  3  key not active for this project
  4  key not found in hub response
  5  forbidden (hub refused the token on /env; scoped token required)
  6  keychain locked/unreadable (Linux: Unlock keychain in launcher; macOS: Keychain Access)
  7  secret store unavailable, retryable (the hub is running but did not answer
     in time, answered 5xx, or its keychain is temporarily unavailable; the
     key may exist — retry, do not add it again)
EOF
        exit 64
    fi
    case "$1" in
        resolve-project)
            resolve_project_id "$2"
            ;;
        resolve-many)
            shift
            read_many "$@"
            ;;
        --shared-only)
            read_key_shared_only "$2" "$3"
            ;;
        *)
            read_key "$1" "$2"
            ;;
    esac
}

main "$@"
