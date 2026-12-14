#!/usr/bin/env bash
# Parity: kept in step with pre-tool-use.ps1 (its UTF-8 BOM serves Windows
# PowerShell 5.1 only; block-reason messages go to stderr on both sides;
# every behaviour must match the .ps1 sibling).
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.sh; 15 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates).
{ . "${BASH_SOURCE[0]%/*}/_lib/hook-timing.sh" && vco_hook_timing_begin pre-tool-use 15; } 2>/dev/null || true

# v0.2.104: this hook's clock. The harness kills it after the `timeout`
# registered for pre-tool-use (15 s in both settings templates since v0.2.110; 3 s before) and a killed
# PreToolUse hook does NOT block — so the Build Anchor's post-compaction
# check below may only spend what is LEFT of that budget. Microseconds since
# the epoch in _PTU_CLOCK_US: $EPOCHREALTIME (bash 5+; either decimal mark),
# else GNU `date +%s%N`, else whole seconds with _PTU_CLOCK_COARSE=1 (the
# caller then charges one extra second — overestimating is the safe side).
# MUST MATCH pre-tool-use.ps1's $PtuClock.
_ptu_clock_us() {
    _PTU_CLOCK_COARSE=0
    if [ -n "${EPOCHREALTIME:-}" ]; then
        _PTU_CLOCK_US="${EPOCHREALTIME//[.,]/}"
        return
    fi
    _PTU_CLOCK_US="$(date +%s%N 2>/dev/null)"
    case "$_PTU_CLOCK_US" in
        ''|*[!0-9]*)
            _PTU_CLOCK_US=$(( $(date +%s) * 1000000 ))
            _PTU_CLOCK_COARSE=1 ;;
        *) _PTU_CLOCK_US=$(( _PTU_CLOCK_US / 1000 )) ;;
    esac
}
_ptu_clock_us
_PTU_T0_US="$_PTU_CLOCK_US"
_PTU_T0_COARSE="$_PTU_CLOCK_COARSE"

# _ptu_elapsed_ms -> _PTU_ELAPSED_MS: milliseconds since this hook started,
# plus one second when either reading was coarse (the safe side).
_ptu_elapsed_ms() {
    _ptu_clock_us
    _PTU_ELAPSED_MS=$(( (_PTU_CLOCK_US - _PTU_T0_US) / 1000 ))
    if [[ "$_PTU_T0_COARSE" == 1 || "$_PTU_CLOCK_COARSE" == 1 ]]; then
        _PTU_ELAPSED_MS=$(( _PTU_ELAPSED_MS + 1000 ))
    fi
}

# _ptu_budget_s -> _PTU_BUDGET_S: the harness's kill timeout for this hook.
# VCO_PRE_TOOL_USE_TIMEOUT_S (whole seconds) MUST MATCH the `timeout`
# registered for pre-tool-use in .claude/settings.json. MUST MATCH
# pre-tool-use.ps1's Get-PtuBudgetS: digits only, read as DECIMAL (leading
# zeros dropped, so `08` is 8, not a bash octal error), 1..999999; anything
# else -- empty, non-digit, 0, over-range -- reads as 15, silently.
_ptu_budget_s() {
    _PTU_BUDGET_S="${VCO_PRE_TOOL_USE_TIMEOUT_S:-}"
    case "$_PTU_BUDGET_S" in
        ''|*[!0-9]*) _PTU_BUDGET_S=15 ;;
        *)
            _PTU_BUDGET_S="${_PTU_BUDGET_S#"${_PTU_BUDGET_S%%[!0]*}"}"
            if [[ -z "$_PTU_BUDGET_S" || ${#_PTU_BUDGET_S} -gt 6 ]]; then
                _PTU_BUDGET_S=15
            fi
            ;;
    esac
}

# VCO-CENTRALIZED-KG: NOT a KG consumer (v0.2.101 wave-3). The former §5
#   KG-suggestion path was retired (double emission with the pre-edit/pre-
#   write router wrappers — review nit-6); every remaining branch (SSRF
#   guard, shell-injection scan, Build Anchor, file backup, tool logging)
#   is KG/codegraph-free. Marker kept (the centralization audit classifies
#   every hook); classification: no KG access.

# Pre-tool-use hook — Security enforcement (KG suggestion RETIRED, v0.2.101)
# Triggers: Before all tool uses
# Actions:
#   1. SSRF guard (WebFetch / fetch_page to private IPs)
#   2. Shell injection scan (network-fetch-to-shell patterns)
#   3. Build Anchor Protocol: track reads, block unread Write/Edit
#   4. File backup before Write/Edit on existing files
#   5. (retired — the pre-edit/pre-write router wrappers own edit-time KG)
#
# v0.2.77 9-bis: the per-tool-call TOUCAN dataset writer
# (.claude/logs/toucan_dataset.jsonl) was RETIRED here — it was a
# write-only collector with zero consumers (never wired to any RL
# training path; RL training telemetry lives in launcher.db rl_events +
# the citation drain, untouched by this removal). The stdin parse below
# still decodes the full payload for the security + Build-Anchor branches.

. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"
# Every security_events.jsonl value goes through vco_json_escape (review
# R4-L6: a newline, `"` or `\` in a refusal or a command preview broke the
# row). MUST MATCH pre-tool-use.ps1, which writes its rows through
# _lib/json-escape.ps1.
# shellcheck source=_lib/json-escape.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/json-escape.sh"
# Source emit-context.sh ONLY if the file exists. If the helper is
# missing (partial install or just-after-clone before _lib/ is fully
# populated), the hook still runs its other branches (logging,
# security guards). The broken-install notices check
# `command -v emit_additional_context` before calling it.
# We deliberately do NOT trail with `|| true`: a syntax error inside
# an existing helper is a real bug we want surfaced.
if [ -f "$(dirname "${BASH_SOURCE[0]}")/_lib/emit-context.sh" ]; then
    . "$(dirname "${BASH_SOURCE[0]}")/_lib/emit-context.sh"
fi
# Resolve Python portably — bare `python3` is missing on Windows.
# shellcheck source=_lib/find-python.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/find-python.sh"
if [ -z "${PY:-}" ]; then
    # No Python: every branch below needs it to read the payload, so the hook
    # is a silent no-op — EXCEPT for WebFetch (review R18F-08). The SSRF guard
    # is Python (vco_lib.ssrf_url), so without an interpreter it cannot judge
    # any URL, and a security guard that cannot run fails CLOSED: the tool
    # name is read from the payload by pattern (no JSON parser needed) and
    # every WebFetch is blocked with the fix named.
    _NOPY_STDIN="$(cat 2>/dev/null || true)"
    if printf '%s' "$_NOPY_STDIN" | grep -Eq '"tool_name"[[:space:]]*:[[:space:]]*"WebFetch"'; then
        {
            echo "🔒 SSRF guard: no Python interpreter was found, so WebFetch cannot be checked and is blocked."
            echo "   This is a broken VCO install: put Python 3 on PATH (or re-run the orchestrator's install / update,"
            echo "   which provides the VCO venv), then retry."
        } >&2
        exit 2
    fi
    # v0.2.100 WP-17: the Bash security scans (the injection regexes read the
    # parsed command; .claude/scripts/bash_security.py IS Python) cannot run
    # either — say so instead of skipping in silence. stderr every time (for
    # the human); once per session (sentinel under .claude/state) a static
    # additionalContext envelope so the MODEL can tell the user (PreToolUse
    # stderr on exit 0 never reaches it). Non-blocking: blocking every Bash
    # call would make a Python-less machine unusable, and the notice names the
    # fix. MUST MATCH pre-tool-use.ps1's Write-VcoNoPythonNotice.
    if printf '%s' "$_NOPY_STDIN" | grep -Eq '"tool_name"[[:space:]]*:[[:space:]]*"(Bash|PowerShell)"'; then
        _NOPY_MSG="[VCO broken install] The Bash security scans (shell-injection guard + .claude/scripts/bash_security.py) did NOT run: no Python interpreter was found (python3 / python / py on PATH). Put Python 3 on PATH or re-run the orchestrator's install / update (python install.py --update in the orchestrator root, or the launcher's Update), then retry."
        echo "$_NOPY_MSG" >&2
        _NOPY_SID="$(printf '%s' "$_NOPY_STDIN" | grep -Eo '"session_id"[[:space:]]*:[[:space:]]*"[A-Za-z0-9_-]+"' | head -n 1 | sed 's/.*"\([A-Za-z0-9_-]*\)"$/\1/')"
        [ -n "$_NOPY_SID" ] || _NOPY_SID="default"
        _NOPY_ROOT="${CLAUDE_PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
        _NOPY_SENTINEL="$_NOPY_ROOT/.claude/state/no_python_notice_$_NOPY_SID"
        if [ ! -e "$_NOPY_SENTINEL" ]; then
            mkdir -p "$_NOPY_ROOT/.claude/state" 2>/dev/null && : > "$_NOPY_SENTINEL" 2>/dev/null
            # The message is a fixed ASCII literal with no quote or backslash,
            # so it is embedded in the JSON as-is (no encoder available here).
            printf '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "%s"}}\n' "$_NOPY_MSG"
        fi
    fi
    exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# v0.2.70 Streams C+E: shared helpers for canonical session-id and the
# unified seen-store dedup (the reads ledgers written in the Read branch
# below; v0.2.101 §C2/§C6 retired this hook's code-graph INJECTION branches
# — read-context-inject / grep-context-inject are their homes now). Sourced
# only if present (partial-install tolerance).
# shellcheck source=_lib/session-id.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/session-id.sh" ] && . "$SCRIPT_DIR/_lib/session-id.sh"
# shellcheck source=_lib/seen-store.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/seen-store.sh" ] && . "$SCRIPT_DIR/_lib/seen-store.sh"
# (v0.2.101 wave-3: the query-cache.sh sourcing was retired with §5 — its
# last caller. The lib itself was deleted; the router owns caching now.)
# v0.2.29: prefer Claude Code's canonical $CLAUDE_PROJECT_DIR (the active
# workspace the launcher hands us — source of truth for per-project hooks).
# Fall back to SCRIPT_DIR/../.. for ad-hoc invocations (manual runs, tests)
# that don't set the env var. This matches the canonical hook contract
# while staying robust for non-Claude-Code callers.
PROJECT_ROOT="${CLAUDE_PROJECT_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"

# Hook input arrives as JSON on stdin per Claude Code v2.1.x spec.
# Positional args ($1/$2/$3) are EMPTY because $CLAUDE_TOOL_NAME etc.
# don't exist as env vars — the SSRF guard, shell-injection scan, and
# Build-Anchor branches all need the parsed payload, so without this
# every one of them would see empty tool_name / tool_input.
# Verified empirically 2026-05-08 via stdin-capture diagnostic.
HOOK_STDIN=$(cat 2>/dev/null || echo "")
# v0.2.76 P5 (hook-latency): parse the stdin payload with EXACTLY ONE Python
# interpreter (was SIX — tool_name, tool_input, user_message, session_id,
# agent_id, agent_type each re-read + re-decoded the same JSON). This hook
# fires on the `*` matcher — EVERY tool call — so it was the single biggest
# turn-blocking hook (measured ~137ms p50, ~90ms of it redundant interpreter
# cold-starts). Same NUL-delimited single-decode pattern proven in
# post-file-edit.sh (HK-1, v0.2.73): one decoder emits all six fields
# NUL-terminated (a trailing NUL after EACH field, incl. the last), read back
# with a single loop so an embedded newline in any field survives. Malformed
# stdin → all fields default to "" (or "{}" for tool_input), preserving the
# soft-fail contract. This is a PRELUDE consolidation, NOT a retrieval or
# behaviour change: the parsed values are byte-identical to the six-spawn form.
TOOL_NAME=""
TOOL_ARGS="{}"
USER_MESSAGE=""
SESSION_ID_FROM_STDIN=""
# V52-L.2 Fix 1: subagent identity (agent_id + agent_type). Per A5 audit
# (knowledge/research/claude-code-leak-agent-architecture.md + 2026-06-09
# official docs review), PreToolUse hooks DO fire for subagent tool calls;
# the JSON payload carries agent_id + agent_type. These fields are parsed
# as part of the single-decode prelude (v0.2.76 P5) and kept for parity
# with the post-tool-security / post-file-edit siblings that still consume
# them; this hook's own former consumer (the TOUCAN row) was retired in
# v0.2.77 9-bis. Empty string when the field is absent (parent context).
AGENT_ID=""
AGENT_TYPE=""
# WP-E (v0.2.92): transcript_path + prompt_id ride the shared single-decode
# prelude. v0.2.101 wave-3: this hook no longer CONSUMES them (§5 retired —
# the router wrappers resolve both from the payload themselves); the fields
# stay in the decoder so its NUL protocol is byte-identical across siblings.
# transcript_path remains a PATH ONLY everywhere (R31). MUST MATCH the
# sibling hooks' parses.
TRANSCRIPT_PATH=""
PROMPT_ID=""
_PTU_IDX=0
while IFS= read -r -d '' _PTU_VAL; do
    case "$_PTU_IDX" in
        0) TOOL_NAME="$_PTU_VAL" ;;
        1) TOOL_ARGS="$_PTU_VAL" ;;
        2) USER_MESSAGE="$_PTU_VAL" ;;
        3) SESSION_ID_FROM_STDIN="$_PTU_VAL" ;;
        4) AGENT_ID="$_PTU_VAL" ;;
        5) AGENT_TYPE="$_PTU_VAL" ;;
        6) TRANSCRIPT_PATH="$_PTU_VAL" ;;
        7) PROMPT_ID="$_PTU_VAL" ;;
    esac
    _PTU_IDX=$((_PTU_IDX + 1))
done < <(printf '%s' "$HOOK_STDIN" | "$PY" -c "
import json, sys
try:
    d = json.loads(sys.stdin.read())
    fields = [
        d.get('tool_name', '') or '',
        json.dumps(d.get('tool_input', {}) or {}),
        d.get('user_message', '') or '',
        d.get('session_id', '') or '',
        d.get('agent_id', '') or '',
        d.get('agent_type', '') or '',
        d.get('transcript_path', '') or '',
        d.get('prompt_id', '') or '',
    ]
except Exception:
    fields = ['', '{}', '', '', '', '', '', '']
# Trailing NUL after EACH field so the reader loop terminates cleanly.
sys.stdout.write(''.join(str(f) + '\0' for f in fields))
" 2>/dev/null)
# Defensive: a truncated decode (0 iterations) leaves the defaults above,
# but re-coerce an emptied tool_input to a valid JSON object.
[ -z "$TOOL_ARGS" ] && TOOL_ARGS="{}"

# v0.2.70 Stream E: unify session-id resolution with the other hooks via
# vco_hook_session_id (parse + path-safety sanitise). SESSION_ID_RAW preserves
# the trustworthy-vs-untrustworthy distinction for the unified reads ledger the
# injectors consult ("" / "default" → no shared reads store). SESSION_ID keeps
# the legacy date fallback so the Build Anchor protocol's own reads_*.txt still
# has a stable per-hour key even without a clean session_id.
if command -v vco_hook_session_id >/dev/null 2>&1; then
    SESSION_ID_RAW="$(vco_hook_session_id "$HOOK_STDIN")"
else
    SESSION_ID_RAW="$(printf '%s' "$SESSION_ID_FROM_STDIN" | tr -cd 'A-Za-z0-9_-')"
fi
SESSION_ID="${SESSION_ID_FROM_STDIN:-${CLAUDE_SESSION_ID:-$(date +%Y%m%d_%H)}}"
# v0.2.102 W6-C1 (F11): the Build-Anchor reads ledger is per AGENT. The
# payload's AGENT_ID (parsed above) is set exactly when this tool call
# belongs to a SUBAGENT — whose context never saw the parent's Reads (and
# vice versa), so sharing reads_<sid>.txt let a subagent overwrite with
# Write a file only the parent Read (the gate failed open across agents).
# The composite key comes from the ONE session-id helper; the main agent's
# key is byte-identical to the pre-W6-C1 name (this branch only adds the
# __<agent_id> component when AGENT_ID is non-empty).
ANCHOR_SESSION_KEY="$SESSION_ID"
if [ -n "$AGENT_ID" ] && command -v vco_hook_agent_key_from_ids >/dev/null 2>&1; then
    ANCHOR_SESSION_KEY="$(vco_hook_agent_key_from_ids "$SESSION_ID" "$AGENT_ID")"
fi
# Per-session dedup state lives under the project's .claude/state/ rather
# than $TMPDIR so it survives reboots + launcher restarts (Claude Code
# persists session_id across restarts via the resume feature). $TMPDIR may
# be cleared on reboot, breaking dedup mid-session. .claude/state/ is
# gitignored and wiped only by PostCompact (correct semantic — context
# truly resets at compaction).
SESSION_STATE_DIR="$PROJECT_ROOT/.claude/state"
SESSION_READS_FILE="$SESSION_STATE_DIR/reads_${ANCHOR_SESSION_KEY}.txt"
# v0.2.104: written by post-compact (same key as the reads ledger it wipes)
# when THIS session/agent has compacted. Its absence means nothing was
# re-attached, so a Write miss blocks without asking compact_reattach.
# MUST MATCH post-compact.{sh,ps1} + pre-tool-use.ps1.
SESSION_COMPACTED_MARKER="$SESSION_STATE_DIR/compacted_${ANCHOR_SESSION_KEY}.txt"
BACKUP_DIR="$SESSION_STATE_DIR/tool_backups"
SECURITY_LOG="$PROJECT_ROOT/.claude/logs/security_events.jsonl"

mkdir -p "$PROJECT_ROOT/.claude/logs"
mkdir -p "$SESSION_STATE_DIR" 2>/dev/null || true
mkdir -p "$BACKUP_DIR" 2>/dev/null || true

# === 0. INCOMPLETE-RUN WARNING (v0.2.104) ===================================
# A PreToolUse hook the harness kills on its `timeout` (or that crashes) does
# NOT block: the tool call proceeds and this hook's output is discarded, so
# the Build Anchor, SSRF guard and shell-injection scan silently did not
# apply to that call. Owner ruling 2026-10-18: no `onFailure: "block"` —
# tell the model instead. A killed hook cannot speak, so the NEXT run does:
#   * every run leaves an in-progress marker
#       ptu_inflight_<key>.<pid>.<start-epoch-ms>
#     keyed like the Build-Anchor reads ledger (session + agent), holding
#     only tool names (never command text — it may carry secrets);
#   * `_ptu_exit` removes it on every normal exit (allow AND block), unless
#     the run ended past the harness timeout (its answer was discarded) or
#     with an exit code the harness treats as a hook error;
#   * a marker of the same key left by a PREVIOUS run is stale when its
#     owner is gone (pid + start-time check, _lib/pid-live.sh) or it is older
#     than the timeout plus a margin — never while a concurrent sibling run
#     (parallel tool calls) is still working. A stale marker is claimed by
#     an atomic delete (one reporter even under concurrency), logged to the
#     security log, and reported through this run's answer: the
#     additionalContext envelope on an allow, stderr on a block (the two
#     channels Claude Code shows the model). Its tool names are copied into
#     this run's own marker first, so a report lost to THIS run being killed
#     is carried to the next one.
# The marker is written once the payload is decoded (the key needs it); the
# harness kills at the timeout, so only a decode slower than the whole
# budget goes unreported.
# "In time" (see _ptu_finished_late) errs toward CLEARING: a run that
# completed normally keeps its marker only when its own clock says it ran
# past the budget. What holds exactly: a run whose own clock reads under
# the budget always clears its marker, and a run the harness killed never
# gets to clear it. Grey zone, a few ms wide on both sides of the budget:
# the harness counts from the spawn while this hook counts from its first
# clock reading (after bash start-up), and the harness's kill timer can
# also fire late (event-loop latency). So a run finishing just under the
# budget by its own clock may have been killed yet clears its marker (left
# unreported), and a run finishing just over it may have had its answer
# accepted yet keeps its marker (a warning for a call whose checks did
# apply). Outside that band the marker is exact.
# A marker of ANOTHER key older than a day belongs to a session or subagent
# that never made another call (a kill on its last call): the GC below logs
# it as `session_ended` before deleting it, so the audit line still exists.
# MUST MATCH pre-tool-use.ps1's section 0.
PTU_STALE_MARGIN_MS=2000
PTU_GC_AGE_MS=86400000
PTU_CARRY_MAX=20
_ptu_budget_s
_PTU_MARKER=""
_PTU_PRIOR_MSG=""
case "$ANCHOR_SESSION_KEY" in
    ''|*[!A-Za-z0-9_-]*) _PTU_KEY="default" ;;
    *) _PTU_KEY="$ANCHOR_SESSION_KEY" ;;
esac
_PTU_TOOL_SAFE="${TOOL_NAME//[!A-Za-z0-9_.:-]/}"
_PTU_TOOL_SAFE="${_PTU_TOOL_SAFE:0:100}"
[ -n "$_PTU_TOOL_SAFE" ] || _PTU_TOOL_SAFE="unknown"
_PTU_T0_MS=$(( _PTU_T0_US / 1000 ))
if [ -d "$SESSION_STATE_DIR" ]; then
    _PTU_MARKER="$SESSION_STATE_DIR/ptu_inflight_${_PTU_KEY}.$$.${_PTU_T0_MS}"
    printf '%s\n' "$_PTU_TOOL_SAFE" > "$_PTU_MARKER" 2>/dev/null || _PTU_MARKER=""
fi
if [ -n "$_PTU_MARKER" ]; then
    # shellcheck source=_lib/pid-live.sh disable=SC1091
    [ -f "$SCRIPT_DIR/_lib/pid-live.sh" ] && . "$SCRIPT_DIR/_lib/pid-live.sh"
    _PTU_PRIOR_TOOLS=""
    _PTU_PRIOR_N=0
    for _ptu_m in "$SESSION_STATE_DIR/ptu_inflight_${_PTU_KEY}."*; do
        [ -f "$_ptu_m" ] || continue
        [ "$_ptu_m" = "$_PTU_MARKER" ] && continue
        _ptu_rest="${_ptu_m##*/ptu_inflight_"${_PTU_KEY}".}"
        _ptu_mpid="${_ptu_rest%%.*}"
        _ptu_mms="${_ptu_rest#*.}"
        case "$_ptu_mpid" in ''|*[!0-9]*) continue ;; esac
        case "$_ptu_mms" in ''|*[!0-9]*) continue ;; esac
        _ptu_age_ms=$(( _PTU_T0_MS - _ptu_mms ))
        _ptu_why=""
        if (( _ptu_age_ms > _PTU_BUDGET_S * 1000 + PTU_STALE_MARGIN_MS )); then
            _ptu_why="overdue"
        elif command -v vco_pid_live >/dev/null 2>&1 \
                && ! vco_pid_live "$_ptu_mpid" "$(( _ptu_mms / 1000 ))"; then
            _ptu_why="owner_gone"
        fi
        [ -n "$_ptu_why" ] || continue   # a sibling still at work: leave it
        _ptu_tools=()
        while IFS= read -r _ptu_t || [ -n "$_ptu_t" ]; do
            _ptu_t="${_ptu_t//[!A-Za-z0-9_.:-]/}"
            [ -n "$_ptu_t" ] && _ptu_tools+=("${_ptu_t:0:100}")
        done < "$_ptu_m" 2>/dev/null
        # The delete IS the claim: of two concurrent runs, one reports.
        rm "$_ptu_m" 2>/dev/null || continue
        [ "${#_ptu_tools[@]}" -gt 0 ] || _ptu_tools=("unknown")
        for _ptu_t in "${_ptu_tools[@]}"; do
            # Bounded: at most PTU_CARRY_MAX names are reported and carried,
            # so a run of killed hooks cannot grow a marker without limit.
            (( _PTU_PRIOR_N < PTU_CARRY_MAX )) || break
            _PTU_PRIOR_N=$(( _PTU_PRIOR_N + 1 ))
            _PTU_PRIOR_TOOLS="${_PTU_PRIOR_TOOLS:+$_PTU_PRIOR_TOOLS, }$_ptu_t"
            printf '%s\n' "$_ptu_t" >> "$_PTU_MARKER" 2>/dev/null || true
        done
        echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"pre_tool_use_incomplete\",\"tools\":\"$(vco_json_escape "${_ptu_tools[*]}")\",\"session_key\":\"$(vco_json_escape "$_PTU_KEY")\",\"age_ms\":$_ptu_age_ms,\"reason\":\"$(vco_json_escape "$_ptu_why")\"}" >> "$SECURITY_LOG" 2>/dev/null || true
    done
    if [ "$_PTU_PRIOR_N" -gt 0 ]; then
        # Fixed ASCII text; tool names are [A-Za-z0-9_.:-] only, so the
        # message embeds in JSON as-is. MUST MATCH pre-tool-use.ps1.
        _PTU_PRIOR_MSG="[VCO safety check incomplete] VCO's pre-tool-use safety check did not finish for $_PTU_PRIOR_N earlier tool call(s) in this session ($_PTU_PRIOR_TOOLS): it timed out or crashed, so its checks (Build Anchor, SSRF guard, shell-injection scan) did not apply to those calls. If one of them wrote or ran something risky, review it."
    fi
fi

# _ptu_finished_late: true only when this run's own clock proves it ended
# past the harness timeout (its answer was then discarded). Uses the RAW
# clock difference — the +1 s coarse inflation of _ptu_elapsed_ms is the
# safe side for a deadline but the unsafe side here (R13 MEDIUM-1: on macOS
# bash 3.2 + BSD date a successful 2 s reading kept the marker and the next
# call warned falsely). A coarse difference of d whole seconds means a real
# elapsed anywhere between d-1 and d+1 s, so only d > budget proves it.
# MUST MATCH pre-tool-use.ps1's Exit-PtuHook test.
_ptu_finished_late() {
    _ptu_clock_us
    if [[ "$_PTU_T0_COARSE" == 1 || "$_PTU_CLOCK_COARSE" == 1 ]]; then
        (( (_PTU_CLOCK_US - _PTU_T0_US) / 1000000 > _PTU_BUDGET_S ))
    else
        (( (_PTU_CLOCK_US - _PTU_T0_US) / 1000 >= _PTU_BUDGET_S * 1000 ))
    fi
}

# _ptu_exit <code>: every exit of this hook from here on. Removes this run's
# marker when the run completed in time with an answer the harness acts on
# (0 allow, 2 block), and delivers a pending stale-marker report on that
# answer's channel. MUST MATCH pre-tool-use.ps1's Exit-PtuHook.
_ptu_exit() {
    local rc="$1"
    if [ -n "$_PTU_MARKER" ] && { [ "$rc" = 0 ] || [ "$rc" = 2 ]; }; then
        if ! _ptu_finished_late; then
            rm -f "$_PTU_MARKER" 2>/dev/null
            if [ -n "$_PTU_PRIOR_MSG" ]; then
                if [ "$rc" = 0 ]; then
                    printf '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "%s"}}\n' "$_PTU_PRIOR_MSG"
                else
                    printf '%s\n' "$_PTU_PRIOR_MSG" >&2
                fi
            fi
        fi
    fi
    exit "$rc"
}

# Best-effort 14-day GC of stale per-session reads files. Sessions that
# haven't been touched in two weeks are almost certainly abandoned;
# keeping them around just wastes inodes. Errors suppressed: this is a
# housekeeping pass, not a correctness step.
# HK-4 (v0.2.75) accepted-scatter: one of 4 per-hook GC sweeps (uniform 14d);
# a shared sweeper is optional and deliberately SKIPPED to keep hooks
# single-file. See pre-edit-context-inject.sh for the full rationale.
# v0.2.102 W6-C1 (F1/F11): the per-agent names reads_<sid>__<agent>.txt and
# seen_reads_<sid>__<agent>.txt are already covered by these two globs (the
# '*' spans the '__<agent_id>' component), so the GC needs no new pattern.
find "$SESSION_STATE_DIR" -maxdepth 1 -name 'reads_*.txt' -mtime +14 -delete 2>/dev/null || true
# v0.2.70 Stream E (SF-1): same 14-day GC for the INJECTOR reads store
# (seen_reads_*.txt — distinct from the Build-Anchor reads_*.txt above).
find "$SESSION_STATE_DIR" -maxdepth 1 -name 'seen_reads_*.txt' -mtime +14 -delete 2>/dev/null || true
# v0.2.104: in-progress markers (ptu_inflight_*, section 0) of any key whose
# start stamp is over a day old: no later run of that session/subagent came
# to claim it, so it is LOGGED (reason session_ended, tools from the file)
# and deleted — R13 LOW-1, a killed hook on a session's last call must
# still leave its audit line. Pure-bash glob; age from the file name's
# start stamp, so no stat spawn. MUST MATCH pre-tool-use.ps1's GC.
for _ptu_g in "$SESSION_STATE_DIR"/ptu_inflight_*; do
    [ -f "$_ptu_g" ] || continue
    _ptu_gn="${_ptu_g##*/ptu_inflight_}"
    _ptu_gkey="${_ptu_gn%%.*}"
    _ptu_gpid="${_ptu_gn#*.}"
    _ptu_gpid="${_ptu_gpid%%.*}"
    _ptu_gms="${_ptu_gn##*.}"
    # Exactly <key>.<pid>.<start-ms> (MUST MATCH the ps1 regex): anything
    # else is left to the 2-day find backstop below.
    [ "$_ptu_gn" = "$_ptu_gkey.$_ptu_gpid.$_ptu_gms" ] || continue
    case "$_ptu_gpid" in ''|*[!0-9]*) continue ;; esac
    case "$_ptu_gms" in ''|*[!0-9]*) continue ;; esac
    case "$_ptu_gkey" in ''|*[!A-Za-z0-9_-]*) continue ;; esac
    (( _PTU_T0_MS - _ptu_gms > PTU_GC_AGE_MS )) || continue
    _ptu_gtools=""
    while IFS= read -r _ptu_t || [ -n "$_ptu_t" ]; do
        _ptu_t="${_ptu_t//[!A-Za-z0-9_.:-]/}"
        [ -n "$_ptu_t" ] && _ptu_gtools="${_ptu_gtools:+$_ptu_gtools }${_ptu_t:0:100}"
    done < "$_ptu_g" 2>/dev/null
    rm "$_ptu_g" 2>/dev/null || continue   # the delete is the claim
    echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"pre_tool_use_incomplete\",\"tools\":\"$(vco_json_escape "${_ptu_gtools:-unknown}")\",\"session_key\":\"$(vco_json_escape "$_ptu_gkey")\",\"age_ms\":$(( _PTU_T0_MS - _ptu_gms )),\"reason\":\"session_ended\"}" >> "$SECURITY_LOG" 2>/dev/null || true
done
# v0.2.104: same 14-day GC for the post-compact markers (compacted_*.txt).
# The same find backstops the marker loop above (it runs AFTER it): a
# ptu_inflight_* file untouched for two days that the loop could not parse
# (a malformed name) is removed silently — every well-formed one was
# already logged and deleted by the loop.
find "$SESSION_STATE_DIR" -maxdepth 1 \( -name 'compacted_*.txt' -mtime +14 \
    -o -name 'ptu_inflight_*' -mmin +2880 \) -delete 2>/dev/null || true

# === HELPER: safe JSON field extraction ===
_get_field() {
    "$PY" -c "
import sys, json
try:
    d = json.loads(sys.stdin.read())
    print(d.get('$1', ''))
except Exception:
    print('')
" <<< "$TOOL_ARGS" 2>/dev/null || echo ""
}

# === 1. SSRF GUARD ===
if [[ "$TOOL_NAME" == "WebFetch" ]]; then
    URL=$(_get_field "url")
    if [[ -z "$URL" ]]; then
        # v0.2.102 NB-H1 (FRR:64): an empty URL here means the payload's url
        # field could not be extracted (malformed tool_input, a parser
        # error) — a WebFetch the guard cannot judge went out UNGUARDED
        # before this arm. A security guard that cannot read its input fails
        # CLOSED, the same contract as the no-Python arm above. Non-WebFetch
        # tools are unaffected (this branch is WebFetch-only).
        {
            echo "🔒 SSRF guard: the WebFetch payload's 'url' field could not be extracted (malformed payload or a parser error), so the call cannot be checked and is blocked."
            echo "   Retry; if it persists this is a broken VCO install — re-run the orchestrator's update (\`python install.py --update\` in the orchestrator root, or the launcher's Update)."
        } >&2
        echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"ssrf_blocked\",\"url\":\"\",\"reason\":\"url_extraction_failed\"}" >> "$SECURITY_LOG" 2>/dev/null || true
        _ptu_exit 2
    fi
    if [[ -n "$URL" ]]; then
        # Allowed local services (Weaviate, Ollama, code-embed, vct-hub, :8082,
        # Gradio). SearXNG (:8888) and the mcp__search__fetch_page tool both
        # removed in v0.2.11 (see PR-14a); the search MCP itself was deleted
        # in v0.2.101, so nothing else reaches the network outside WebFetch.
        # v0.2.100: the decision is `python -m vco_lib.ssrf_url` (one
        # implementation for every OS; its docstring is the contract), run
        # once through _lib/ssrf-allowlist.sh. The allowed pairs are DERIVED
        # from the projected env, so a moved service_endpoints port is
        # allowed and nothing asks the user to hand-edit this hook.
        # FAIL CLOSED: only the exact words `allow` / `pass` let the call
        # through. The lib missing (partial install), no interpreter, vco_lib
        # not importable, or any other output blocks, and says why.
        _SSRF_VERDICT=""
        _SSRF_PAIRS=""
        _SSRF_WHY="hooks/_lib/ssrf-allowlist.sh is missing — run the bundle update to restore it"
        _SSRF_LIB="$SCRIPT_DIR/_lib/ssrf-allowlist.sh"
        if [[ -f "$_SSRF_LIB" ]]; then
            # shellcheck source=_lib/ssrf-allowlist.sh disable=SC1091
            . "$_SSRF_LIB"
            vco_ssrf_run "$URL" "$SCRIPT_DIR"
            _SSRF_VERDICT="$_vco_ssrf_verdict"
            _SSRF_PAIRS="$_vco_ssrf_pairs"
            _SSRF_WHY="the guard could not run (${_vco_ssrf_err:-unrecognised answer '$_vco_ssrf_verdict'}) — a broken VCO install: re-run the orchestrator's update (\`python install.py --update\` in the orchestrator root, or the launcher's Update), which reinstalls vco_lib into the VCO venv"
        fi
        if [[ "$_SSRF_VERDICT" != allow && "$_SSRF_VERDICT" != pass ]]; then
            # Block messages route to stderr — see comment in bash-
            # security branch below for why (Claude Code drops plain
            # stdout from PreToolUse hooks).
            {
                if [[ "$_SSRF_VERDICT" == block ]]; then
                    echo "🔒 SSRF guard: '$URL' targets a private/internal network address (or one the guard cannot read)."
                    echo "   Allowed local services on this machine: ${_SSRF_PAIRS:-none}"
                    echo "   They follow WEAVIATE_URL / LOCAL_MODELS_URL / CODE_EMBED_SERVICE_URL and the hub port — a moved service is"
                    echo "   changed with the launcher's Services page or \`python -m vco_lib.service_endpoints move\`, never by editing this hook."
                else
                    echo "🔒 SSRF guard: '$URL' was blocked because $_SSRF_WHY."
                fi
            } >&2
            # The backslash URLs above are exactly what this line logs.
            echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"ssrf_blocked\",\"url\":\"$(vco_json_escape "$URL")\"}" >> "$SECURITY_LOG" 2>/dev/null || true
            _ptu_exit 2
        fi
    fi
fi

# === 2. SHELL INJECTION SCAN (Bash tool, and the PowerShell tool — v0.2.102
# W5-D: the only shell tool on Windows without Git Bash; the scanner's
# `--shell powershell` rule set reads its syntax) ===
if [[ "$TOOL_NAME" == "Bash" || "$TOOL_NAME" == "PowerShell" ]]; then
    CMD=$(_get_field "command")
    SECURITY_SCRIPT="$PROJECT_ROOT/.claude/scripts/bash_security.py"

    # v0.2.104 R6: every Python call below is time-bounded. The harness
    # kills this hook after its registered timeout (15 s since v0.2.110) and a killed PreToolUse
    # hook does NOT block, so a slow scan must end as "no verdict" while
    # there is still time to exit. `timeout`/`gtimeout` when present; without
    # either the call runs unbounded (the pre-v0.2.104 behaviour) — the raw
    # patterns below have already run by then. MUST MATCH pre-tool-use.ps1's
    # Invoke-PtuBoundedPython (3 s classifier, 8 s scanner; whole seconds,
    # which every `timeout` implementation accepts).
    _ptu_bounded() {
        local secs="$1"; shift
        if command -v timeout >/dev/null 2>&1; then
            timeout "$secs" "$@"
        elif command -v gtimeout >/dev/null 2>&1; then
            gtimeout "$secs" "$@"
        else
            "$@"
        fi
    }

    # The three raw-text patterns ALWAYS read the whole command (the v0.2.103
    # guarantee) and run first. Sets INJECTION_FOUND.
    _ptu_raw_injection() {
        INJECTION_FOUND=""
        # Pattern A: network fetch piped directly to a shell interpreter
        if echo "$1" | grep -qiE "(curl|wget)\s[^|]+\|\s*(ba)?sh\b" 2>/dev/null; then
            INJECTION_FOUND="network fetch piped to shell"
        # Pattern B: eval + network fetch (remote code execution)
        elif echo "$1" | grep -qiE "eval\s+[\"\$\(]*(curl|wget)" 2>/dev/null; then
            INJECTION_FOUND="eval + network fetch"
        # Pattern C: base64-decoded pipe to shell
        elif echo "$1" | grep -qiE "base64\s+-d.*\|\s*(ba)?sh\b" 2>/dev/null; then
            INJECTION_FOUND="base64-decoded pipe to shell"
        fi
    }
    _ptu_raw_injection "$CMD"

    # v0.2.104 E-3: the ONE exception. A Bash command that bash_security.py
    # positively recognises as a pure DATA here-doc write (`cat > f <<'EOF'`,
    # `tee f <<'EOF'`, a plain `python3 - <<'EOF'` edit script — the strict
    # allowlist is documented at data_heredoc_raw_text) has its BODY skipped:
    # the patterns re-read only the opener line it hands back, and only when
    # that line is exactly the command's first line. No interpreter, a
    # timeout, any error or any doubt keeps the whole-text verdict. Asked only
    # when a pattern matched, so an ordinary command pays nothing.
    if [[ -n "$INJECTION_FOUND" && "$TOOL_NAME" == "Bash" && -f "$SECURITY_SCRIPT" && -n "${PY:-}" ]]; then
        _DATA_OPENER=$(printf '%s' "$CMD" | _ptu_bounded 3 "$PY" "$SECURITY_SCRIPT" --data-heredoc 2>/dev/null) \
            || _DATA_OPENER=""
        if [[ -n "$_DATA_OPENER" && "$CMD" == "$_DATA_OPENER"$'\n'* ]]; then
            _ptu_raw_injection "$_DATA_OPENER"
        fi
    fi

    if [[ -n "$INJECTION_FOUND" ]]; then
        # Block messages route to stderr — see bash-security branch.
        # MUST MATCH pre-tool-use.ps1's message.
        {
            echo "🚨 Shell injection guard: detected '$INJECTION_FOUND' in $TOOL_NAME command."
            echo "   Blocked command preview: ${CMD:0:120}"
            echo "   This check reads the whole command text. Only a plain heredoc file write (cat > file <<'EOF', tee file <<'EOF') or a plain python edit script (python3 - <<'EOF'), with a quoted delimiter and nothing else in the command, has its body exempted."
            echo "   To write a file whose content mentions this text, use the Write tool or such a heredoc. If the command is intentional, run it manually in a terminal."
        } >&2
        echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"shell_injection_blocked\",\"pattern\":\"$(vco_json_escape "$INJECTION_FOUND")\",\"cmd_preview\":\"$(vco_json_escape "${CMD:0:80}")\"}" >> "$SECURITY_LOG" 2>/dev/null || true
        _ptu_exit 2
    fi

    # Extended security scan via bash_security.py (bounded: only exit 2 is a
    # block; any other exit is no verdict — a timeout is 124 under coreutils
    # `timeout`, 143 under busybox, 137 after a KILL — and a small command
    # proceeds, the raw patterns above having already run on it).
    #
    # v0.2.104 R10 F1: a command over PTU_SCAN_SIZE_CEILING_BYTES that the
    # scanner could not finish in time is BLOCKED instead (fail-closed for
    # that size class only): before the 2 s bound, an unbounded scan of a
    # ~1.9-2.7 MB command still delivered its verdict inside the 3 s hook
    # registration. MUST MATCH pre-tool-use.ps1's $PtuScanSizeCeilingBytes.
    PTU_SCAN_SIZE_CEILING_BYTES=1048576
    if [[ -f "$SECURITY_SCRIPT" ]]; then
        _SEC_SHELL="bash"
        [[ "$TOOL_NAME" == "PowerShell" ]] && _SEC_SHELL="powershell"
        # v0.2.105 rm guard: the scanner remembers a "retry to confirm" rm
        # per chat session + subagent under .claude/state/rm-confirm/, so it
        # gets the payload's ids and the state dir (always set here, so an
        # inherited value never leaks in). MUST MATCH pre-tool-use.ps1.
        SECURITY_RESULT=$(echo "$CMD" | VCO_GUARD_SESSION_ID="$SESSION_ID_FROM_STDIN" \
            VCO_GUARD_AGENT_ID="$AGENT_ID" VCO_GUARD_STATE_DIR="$SESSION_STATE_DIR" \
            _ptu_bounded 8 "$PY" "$SECURITY_SCRIPT" --shell "$_SEC_SHELL" 2>&1)
        SECURITY_EXIT=$?
        if [[ -n "${PY:-}" ]] && [[ "$SECURITY_EXIT" -eq 124 || "$SECURITY_EXIT" -eq 137 || "$SECURITY_EXIT" -eq 143 ]]; then
            _CMD_BYTES=$(printf '%s' "$CMD" | LC_ALL=C wc -c)
            _CMD_BYTES=$((_CMD_BYTES + 0))
            if (( _CMD_BYTES > PTU_SCAN_SIZE_CEILING_BYTES )); then
                # MUST MATCH pre-tool-use.ps1's message.
                {
                    echo "🚨 $TOOL_NAME security check: this command is $_CMD_BYTES bytes, over the 1 MiB limit, and was too large to check in time."
                    echo "   Write large content with the Write tool, or split the command into smaller ones."
                } >&2
                echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"bash_security_too_large_unchecked\",\"bytes\":$_CMD_BYTES}" >> "$SECURITY_LOG" 2>/dev/null || true
                _ptu_exit 2
            fi
        fi
        if [[ "$SECURITY_EXIT" -eq 2 ]]; then
            # Emit the block message to STDERR (not stdout). Claude
            # Code's PreToolUse hook runner discards plain stdout —
            # only JSON-shaped stdout under `hookSpecificOutput.
            # additionalContext` is surfaced (see PR #168, the same
            # fix class applied to the KG-suggestion branch below).
            # An exit-2 hook with no stderr renders as "hook error:
            # No stderr output" on the user side, which is what the
            # 2026-05-20 hook-spam report described. Route the human-
            # readable message to stderr so the harness displays it.
            {
                echo "🚨 $TOOL_NAME security scanner blocked this command:"
                echo "   $SECURITY_RESULT"
            } >&2
            echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"bash_security_blocked\",\"detail\":\"$(vco_json_escape "${SECURITY_RESULT:0:200}")\",\"cmd_preview\":\"$(vco_json_escape "${CMD:0:80}")\"}" >> "$SECURITY_LOG" 2>/dev/null || true
            _ptu_exit 2
        fi
    fi
fi

# === v0.2.70 Stream C — RETIRED (v0.2.101 §C2/§C6) ============================
# The shared code-graph injection helper and its two call
# surfaces — Read(code) and Grep(symbol) — were REMOVED. Their home is the
# router-backed hooks read-context-inject.{sh,ps1} (PostToolUse Read) and
# grep-context-inject.{sh,ps1} (PreToolUse Grep): exact-symbol lookups,
# §2.1 gates, seen-store dedupe and the per-turn budget all live in
# claude_mcp_servers/scripts/hook_context_router.py + vco_lib/inject_intent.
# This hook keeps ONLY the PreToolUse concerns that must stay here: the
# security guards, the Build-Anchor reads ledger and the unified
# seen_reads ledger (both written above), and file backup. (The §5
# Edit/Write KG suggestion was retired in wave-3 — review nit-6.)


# === 3. BUILD ANCHOR PROTOCOL: Track reads (the Read(code) code-graph inject
# moved to read-context-inject.sh, v0.2.101 §C2) ===
if [[ "$TOOL_NAME" == "Read" ]]; then
    FILE_PATH=$(_get_field "file_path")
    if [[ -n "$FILE_PATH" ]]; then
        # Build Anchor ledger (unchanged path/shape for back-compat — the
        # harness exact-match gate at section 4 compares against this).
        echo "$FILE_PATH" >> "$SESSION_READS_FILE" 2>/dev/null || true
        # v0.2.70 Stream E (SF-1 fix): record into the INJECTOR reads store
        # (seen_reads_<sid>.txt — DISTINCT from the Build-Anchor reads_<sid>.txt)
        # so a source the model Read explicitly isn't re-injected. The producers
        # emit a REPO-RELATIVE `| src=<path>` trailer (KG entry.file_path =
        # "knowledge/..."; CODE file_path = repo-relative POSIX), so the ledger
        # MUST store the same repo-relative shape or the exact `grep -Fxq`
        # suppression in vco_filter_seen_blocks NEVER matches. The abs->relative
        # conversion is the ONE shared vco_to_repo_relative helper (no inline
        # copy). Skipped when the session id is untrustworthy (helper returns "").
        _REL_FP="$FILE_PATH"
        if command -v vco_to_repo_relative >/dev/null 2>&1; then
            _REL_FP="$(vco_to_repo_relative "$FILE_PATH" "$PROJECT_ROOT")"
        fi
        if command -v vco_seen_store_path >/dev/null 2>&1; then
            # v0.2.102 W6-C1 (F1): the injector reads-ledger is per AGENT —
            # a subagent's Read must not mark sources "already in context"
            # for the parent (whose window never saw them), nor be silenced
            # by the parent's Reads. Same composite key as the router's.
            _STORE_SID="$SESSION_ID_RAW"
            if [ -n "$AGENT_ID" ] && command -v vco_hook_agent_key_from_ids >/dev/null 2>&1; then
                _STORE_SID="$(vco_hook_agent_key_from_ids "$SESSION_ID_RAW" "$AGENT_ID")"
            fi
            _UNIFIED_READS="$(vco_seen_store_path reads "$_STORE_SID" "$PROJECT_ROOT")"
            if [ -n "$_UNIFIED_READS" ]; then
                printf '%s\n' "$_REL_FP" >> "$_UNIFIED_READS" 2>/dev/null || true
            fi
        fi

        # v0.2.101 injection redesign (§C2): the Read(code) code-graph
        # injection branch that used to live here was REMOVED — its home is
        # now the PostToolUse(Read) hook read-context-inject.sh (one
        # concern, one home; the kickoff probe measured the old branch as
        # always-killed by its 3 s settings timeout, so it never injected).
        # The ledger writes ABOVE stay: they must happen PreToolUse so
        # same-turn Write-anchor checks and seen-store suppression see them.
    fi
    _ptu_exit 0
fi

# === v0.2.70 Stream C Surface 4 (Grep) — RETIRED (v0.2.101 §C6) ============
# The Grep(symbol) code-graph injection branch was REMOVED: grep-context-
# inject.{sh,ps1} (PreToolUse(Grep), router surface `grep`) is its one home
# now — identifier gating in vco_lib.inject_intent, EXACT structure def+
# callers lookup, no KG leg. A Grep call falls through to the Write/Edit
# gate below (no-op for Grep) and exits 0 at the end of the hook.

# === 4. BUILD ANCHOR PROTOCOL + FILE BACKUP: Write/Edit checks ===
if [[ "$TOOL_NAME" == "Write" ]] || [[ "$TOOL_NAME" == "Edit" ]]; then
    FILE_PATH=$(_get_field "file_path")

    if [[ -n "$FILE_PATH" ]]; then
        if [[ -f "$FILE_PATH" ]]; then
            # Existing file: check Build Anchor — WRITE ONLY.
            #
            # The anchor gate (block a modification of an existing file that
            # wasn't Read this session) is enforced for `Write` but NOT for
            # `Edit`. Rationale:
            #   * `Write` blind-overwrites the whole file and can be issued
            #     without ever reading it — the genuinely dangerous case the
            #     anchor protects against (clobbering an unseen file).
            #   * `Edit` is already gated by Claude Code's built-in
            #     read-before-edit rule (an Edit needs an exact old_string
            #     match, unobtainable without reading). Re-enforcing it here
            #     was redundant AND a false-positive source: this hook's own
            #     session-reads ledger (exact path match) can diverge from the
            #     harness's internal file-state tracking and spuriously block a
            #     legitimate Edit. So we defer Edit's read-before-edit to the
            #     harness and only anchor `Write`.
            if [[ "$TOOL_NAME" == "Write" ]]; then
                ALREADY_READ=0
                if [[ -f "$SESSION_READS_FILE" ]]; then
                    grep -qxF "$FILE_PATH" "$SESSION_READS_FILE" 2>/dev/null && ALREADY_READ=1 || true
                fi

                # v0.2.104: a miss right after a compaction may be a file
                # Claude Code itself re-attached (post-compact wiped the
                # ledger). Ask the ONE home, vco_lib/compact_reattach.py,
                # which reads the exact set from the transcript; only the
                # exact answer `reattached` allows — no interpreter, a broken
                # vco_lib, any error or doubt keeps the block (fail closed).
                # The allowed path is appended to the ledger below, so later
                # Writes do not rescan. MUST MATCH pre-tool-use.ps1.
                # Asked ONLY when post-compact left this session's marker: a
                # session that never compacted has nothing re-attached, and
                # this hook's registration timeout must not be spent on a
                # transcript scan — a hook killed on timeout does not block,
                # so it would turn this block into an allow. The module
                # answers `no` past the deadline this hook hands it.
                if [[ "$ALREADY_READ" -eq 0 ]] && [[ -n "$TRANSCRIPT_PATH" ]] \
                        && [[ -f "$SESSION_COMPACTED_MARKER" ]]; then
                    # shellcheck source=_lib/resolve-vco-venv.sh disable=SC1091
                    [[ -f "$SCRIPT_DIR/_lib/resolve-vco-venv.sh" ]] && . "$SCRIPT_DIR/_lib/resolve-vco-venv.sh"
                    VCO_VENV_PYTHON=""
                    if command -v resolve_vco_venv_python >/dev/null 2>&1; then
                        resolve_vco_venv_python "$SCRIPT_DIR" 2>/dev/null || true
                    fi
                    _PTU_RA_PY="${VCO_VENV_PYTHON:-${PY:-}}"
                    # The check gets only what is left of the registration
                    # timeout: budget − elapsed since this hook started −
                    # a margin for the interpreter's start and this hook's
                    # exit. Under the floor there is no time for an answer:
                    # skip the spawn and block. The module caps the value
                    # at its own 1 s default. VCO_PRE_TOOL_USE_TIMEOUT_S
                    # (whole seconds) MUST MATCH the `timeout` registered for
                    # pre-tool-use in .claude/settings.json — set it when you
                    # change that registration (parsed by _ptu_budget_s).
                    _ptu_budget_s
                    _ptu_elapsed_ms
                    _PTU_LEFT_MS=$(( _PTU_BUDGET_S * 1000 - _PTU_ELAPSED_MS - 700 ))
                    if [[ -n "$_PTU_RA_PY" ]] && (( _PTU_LEFT_MS >= 200 )); then
                        _PTU_DEADLINE="$(( _PTU_LEFT_MS / 1000 )).$(printf '%03d' $(( _PTU_LEFT_MS % 1000 )))"
                        _PTU_RA=$("$_PTU_RA_PY" -m vco_lib.compact_reattach check \
                            "--transcript=$TRANSCRIPT_PATH" "--path=$FILE_PATH" \
                            "--agent-id=$AGENT_ID" "--deadline=$_PTU_DEADLINE" \
                            2>/dev/null) || _PTU_RA=""
                        [[ "$_PTU_RA" == "reattached" ]] && ALREADY_READ=1
                    fi
                fi

                if [[ "$ALREADY_READ" -eq 0 ]]; then
                    BASENAME=$(basename "$FILE_PATH")
                    # Block messages route to stderr — see bash-security
                    # branch comment.
                    {
                        echo "⚠️  Build Anchor Protocol: '$BASENAME' has not been Read this session."
                        echo "    Use the Read tool on this file before overwriting it with Write."
                    } >&2
                    echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"event\":\"anchor_blocked\",\"file\":\"$(vco_json_escape "$FILE_PATH")\",\"tool\":\"Write\"}" >> "$SECURITY_LOG" 2>/dev/null || true
                    _ptu_exit 2
                fi
            fi

            # Backup existing file before modification
            mkdir -p "$BACKUP_DIR"
            TIMESTAMP=$(date +%Y%m%d_%H%M%S)
            ENCODED=$(echo "$FILE_PATH" | tr '/' '__' | tr ' ' '_')
            cp "$FILE_PATH" "$BACKUP_DIR/${TIMESTAMP}__${ENCODED}" 2>/dev/null || true
            # Cleanup backups older than 24h
            find "$BACKUP_DIR" -maxdepth 1 -type f -mmin +1440 -delete 2>/dev/null || true
        fi

        # Track this file so subsequent writes don't need another Read
        echo "$FILE_PATH" >> "$SESSION_READS_FILE" 2>/dev/null || true
    fi
fi

# === 5. KG SEARCH SUGGESTION — RETIRED (v0.2.101 wave-3, review nit-6) =====
# This branch emitted a "💡 Found N related patterns" KG suggestion on every
# Edit/Write — the SAME tool calls pre-edit-context-inject /
# pre-write-context-inject inject gated, deduped, budgeted KG + code-graph
# context for: two context emissions per edit, and the suggestion path had
# no score floor at all (the survey's precision complaint). The injection
# redesign made those wrappers (via hook_context_router.py) the ONE home for
# edit-time KG context — PLAN-V02101 §2.1 Edit/Write rows: floor 0.70,
# titles-only below 0.85, exact def+callers on the code-graph leg, seen-store
# dedupe + per-turn budget. Retiring this branch also retired the last shell
# caller of _lib/query-cache.sh, deleted with it (the router keeps its own
# Python cache in the same state dir under the disjoint kgi/cgi namespaces;
# the §9 never-cache-empty contract lives there and is pinned by
# tests/test_v02101_query_cache_poison_fix.py). The pre_tool_use_kg_search
# task type stays registered in rl_kg_search's KNOWN_TASK_TYPES — the
# historical RL corpus keeps its partition label.
_ptu_exit 0
