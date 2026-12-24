# shellcheck shell=bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# _lib/hook-timing.sh -- a log line that NAMES a slow or killed hook.
#
# v0.2.110 (lane HOOKS). On a measured Windows machine the harness cancelled
# thousands of hook runs ("didn't answer in time") and nothing on the machine
# said which hook, how long it ran, or what else was running. This helper
# writes that record into the metrics stream
#   <metrics dir>/hook_timing.jsonl          (_lib/metrics-dir.sh decides where)
#
# A hook the harness KILLS cannot log its own death, so every instrumented run
# leaves a start marker
#   <metrics dir>/hook_runs/<hook>.<budget-s>.<pid>.<start-ms>.run
# and removes it when it ends. Two kinds of line:
#   * "hook_slow"   -- the run ENDED after the threshold: half its budget (the
#     `timeout` it is registered with), or VCO_HOOK_TIMING_LOG_MS when set
#     (0 = log every run, for a measurement). Written by the run itself.
#   * "hook_no_end" -- a marker older than its budget plus 2 s: that run was
#     killed by the harness (or crashed) before it could end. Written by the
#     NEXT instrumented hook run on the machine, which claims the marker
#     first (one line even when several runs sweep at once).
# Both carry the hook name, the OS, the running count (instrumented hook runs
# alive at that moment, this one included) and, on Linux, the free RAM
# (MemAvailable; null where reading it would cost a process start).
# A run that outlives its budget without being killed (a user raised the
# hook's timeout in settings.json but not here) is logged "hook_no_end" by
# a sweeper and then "hook_slow" by itself; the pair reads as "slow, not killed".
#
# This is the GENERAL form of pre-tool-use's own in-progress marker
# (ptu_inflight_*, v0.2.104): that one stays, because it carries the tool names
# and tells the MODEL that a safety check did not apply; this one is the
# machine-wide timing record every instrumented hook shares.
#
# Usage (first thing after the kill switches, before any slow work):
#   . "$SCRIPT_DIR/_lib/hook-timing.sh" && vco_hook_timing_begin <hook-stem> <timeout-s>
# <timeout-s> MUST MATCH the hook's registered timeout in both settings
# templates (tests/test_v02110_hook_timing.py pins it). The EXIT trap ends the
# run; a hook that sets its own EXIT trap afterwards must call
# vco_hook_timing_end from it.
# Never fails the caller: every error path is silent and leaves the hook alone.
# MUST MATCH _lib/hook-timing.ps1.

_vht_now_ms() {
    if [ -n "${EPOCHREALTIME:-}" ]; then
        local t="${EPOCHREALTIME/,/.}"
        local s="${t%%.*}" f="${t#*.}000"
        _VHT_NOW=$(( s * 1000 + 10#${f:0:3} ))
        return
    fi
    _VHT_NOW="$(date +%s%3N 2>/dev/null)"
    case "$_VHT_NOW" in
        ''|*[!0-9]*) _VHT_NOW=$(( $(date +%s 2>/dev/null || echo 0) * 1000 )) ;;
    esac
}

_vht_os() {
    case "${OSTYPE:-}" in
        linux*) printf 'linux' ;;
        darwin*) printf 'macos' ;;
        msys*|cygwin*|win*) printf 'windows' ;;
        *) printf 'other' ;;
    esac
}

# Free RAM in MiB from /proc/meminfo (a builtin read, no process start), else null.
_vht_free_mb() {
    local k v _
    if [ -r /proc/meminfo ]; then
        while read -r k v _; do
            if [ "$k" = "MemAvailable:" ]; then
                printf '%s' "$(( v / 1024 ))"
                return
            fi
        done < /proc/meminfo
    fi
    printf 'null'
}

# Bound hook_timing.jsonl with one backup (.1); total disk <= ~2x cap.
# MUST MATCH $script:VhtLogMaxBytes in _lib/hook-timing.ps1.
_VHT_LOG_MAX_BYTES=5242880

_vht_rotate_if_needed() {
    [ -f "$_VHT_LOG" ] || return 0
    local size
    size="$(wc -c < "$_VHT_LOG" 2>/dev/null || printf '0')"
    size="${size//[[:space:]]/}"
    case "$size" in ''|*[!0-9]*) return 0 ;; esac
    if (( size >= _VHT_LOG_MAX_BYTES )); then
        mv -f "$_VHT_LOG" "${_VHT_LOG}.1" 2>/dev/null || true
    fi
}

_vht_log() {
    _vht_rotate_if_needed
    printf '%s\n' "$1" >> "$_VHT_LOG" 2>/dev/null || true
}

_vht_ts() {
    local ts
    ts="$(TZ=UTC printf '%(%Y-%m-%dT%H:%M:%SZ)T' -1 2>/dev/null)"
    case "$ts" in
        20*) printf '%s' "$ts" ;;
        *) date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null ;;
    esac
}

# _vht_claim <marker> -- 0 for the one run that may log this stale marker (it
# is gone then), 1 for every other. Creating a file that must not exist decides:
# under Git Bash two runs can delete the same file and both are told it worked.
_vht_claim() {
    local claim="$1.claim" won=1
    if ! ( set -C; : > "$claim" ) 2>/dev/null; then
        # A run killed between its claim and its end must not block it for good.
        [ -z "$(find "$claim" -mmin +10 2>/dev/null)" ] || rm -f "$claim" 2>/dev/null
        return 1
    fi
    # Gone: another run was done with it before this one claimed it.
    [ -f "$1" ] && rm "$1" 2>/dev/null && won=0
    rm -f "$claim" 2>/dev/null
    return "$won"
}

# vco_hook_timing_begin <hook-stem> <budget-seconds>
vco_hook_timing_begin() {
    _VHT_MARKER=""
    _VHT_HOOK="${1//[!A-Za-z0-9_-]/}"
    _VHT_BUDGET="${2//[!0-9]/}"
    [ -n "$_VHT_HOOK" ] && [ -n "$_VHT_BUDGET" ] || return 0
    _VHT_BUDGET=$(( 10#$_VHT_BUDGET ))
    _vht_now_ms
    _VHT_T0="$_VHT_NOW"
    if ! command -v vco_resolve_metrics_dirs >/dev/null 2>&1; then
        # shellcheck source=_lib/metrics-dir.sh disable=SC1091
        . "${BASH_SOURCE[0]%/*}/metrics-dir.sh" 2>/dev/null || return 0
    fi
    [ -n "${VCO_METRICS_DIR:-}" ] || vco_resolve_metrics_dirs
    [ -n "${VCO_METRICS_DIR:-}" ] || return 0
    _VHT_DIR="$VCO_METRICS_DIR/hook_runs"
    _VHT_LOG="$VCO_METRICS_DIR/hook_timing.jsonl"
    [ -d "$_VHT_DIR" ] || mkdir -p "$_VHT_DIR" 2>/dev/null || return 0
    local m n h b p ms age running=1
    for m in "$_VHT_DIR"/*.run; do
        [ -f "$m" ] || continue
        n="${m##*/}"; n="${n%.run}"
        h="${n%%.*}"; n="${n#*.}"
        b="${n%%.*}"; n="${n#*.}"
        p="${n%%.*}"; ms="${n#*.}"
        case "$b$p$ms" in ''|*[!0-9]*) continue ;; esac
        age=$(( _VHT_T0 - ms ))
        if (( age > 10#$b * 1000 + 2000 )); then
            _vht_claim "$m" || continue
            _vht_log "{\"ts\":\"$(_vht_ts)\",\"event\":\"hook_no_end\",\"hook\":\"$h\",\"os\":\"$(_vht_os)\",\"age_ms\":$age,\"budget_s\":$(( 10#$b )),\"pid\":$(( 10#$p )),\"free_mb\":$(_vht_free_mb),\"running\":$running}"
        else
            running=$(( running + 1 ))
        fi
    done
    _VHT_RUNNING="$running"
    _VHT_MARKER="$_VHT_DIR/$_VHT_HOOK.$_VHT_BUDGET.$$.$_VHT_T0.run"
    : > "$_VHT_MARKER" 2>/dev/null || { _VHT_MARKER=""; return 0; }
    trap 'vco_hook_timing_end' EXIT
    return 0
}

# vco_hook_timing_end -- remove this run's marker; log it when it was slow.
# Idempotent (the EXIT trap and an explicit call may both reach it).
vco_hook_timing_end() {
    [ -n "${_VHT_MARKER:-}" ] || return 0
    local marker="$_VHT_MARKER" threshold elapsed
    _VHT_MARKER=""
    # `|| true`: this runs in the EXIT trap, where under a hook's `set -e` a
    # failing command replaces the hook's own exit code.
    rm -f "$marker" 2>/dev/null || true
    _vht_now_ms
    elapsed=$(( _VHT_NOW - _VHT_T0 ))
    threshold="${VCO_HOOK_TIMING_LOG_MS:-}"
    case "$threshold" in
        ''|*[!0-9]*) threshold=$(( _VHT_BUDGET * 500 )) ;;
        *) threshold=$(( 10#$threshold )) ;;
    esac
    (( elapsed >= threshold )) || return 0
    _vht_log "{\"ts\":\"$(_vht_ts)\",\"event\":\"hook_slow\",\"hook\":\"$_VHT_HOOK\",\"os\":\"$(_vht_os)\",\"elapsed_ms\":$elapsed,\"budget_s\":$_VHT_BUDGET,\"pid\":$$,\"free_mb\":$(_vht_free_mb),\"running\":${_VHT_RUNNING:-1}}"
    return 0
}
