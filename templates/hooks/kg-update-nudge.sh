#!/usr/bin/env bash
# Parity-touch 2026-11-11 (v0.2.106): the .ps1 sibling now runs its embedded Python body through _lib/run-python-program.ps1 (Windows PowerShell 5.1 drops embedded double quotes from `python -c` arguments — SyntaxError on every run); no .sh-side behaviour change.
# Parity: kept in step with kg-update-nudge.ps1 (key incident-fix logic on
# both sides is pinned by tests/test_hook_ps1_body_parity.py; every
# behaviour must match the kg-update-nudge.ps1 sibling).
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.sh; 10 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates).
{ . "${BASH_SOURCE[0]%/*}/_lib/hook-timing.sh" && vco_hook_timing_begin kg-update-nudge 10; } 2>/dev/null || true

# VCO-CENTRALIZED-KG: counter-only hook (PR #171 / 0.1.7).
#   Does NOT query Weaviate KG or codegraph collections. Reads the
#   transcript JSONL via claude_token_counter.py (work_units_total) and
#   detects KG-write events by tool_name ('mcp__weaviate-kg__store_knowledge_node',
#   'Write', 'Edit') + file_path matching knowledge/**/*.md. The access
#   matrix (VCT_KG_ACCESS_LIST / VCT_CODE_GRAPH_ACCESS_LIST) is N/A here —
#   no collections are touched. No centralization possible or needed.

# KG-update nudge hook — fires a stderr <system-reminder> when the assistant
# has used substantial tokens since the last knowledge-graph write OR
# store_knowledge_node call.
#
# v3 (2026-04-30): two-event hook (PostToolUse + UserPromptSubmit).
#   - PostToolUse path: detects KG-writes (Write/Edit/store_knowledge_node)
#     and resets the baseline. Background-safe; never prints stderr.
#   - UserPromptSubmit path: reads state, computes delta against the live
#     transcript token total, prints stderr if threshold tripped. Stderr
#     from UserPromptSubmit hooks IS surfaced into the conversation as
#     a system-reminder (unlike background PostToolUse hooks where stderr
#     is detached). This is the v2→v3 fix — v2 fired correctly but the
#     stderr never reached the conversation.
#
# v2 (2026-04-30): rewritten because v1 read tokens from the PostToolUse
#   `usage` field, which Claude Code does not populate on PostToolUse. v2
#   reads cumulative session tokens from the live transcript JSONL passed
#   as `transcript_path` in the hook payload.
#
# Trigger ladder (defaults; both env-overridable):
#   - First nudge: cumulative work units since last KG-write >= KG_NUDGE_FIRST
#     (default 175_000).
#   - Subsequent nudges: every KG_NUDGE_INTERVAL additional work units after
#     the first fire (default 50_000). The cadence is a CONSTANT interval —
#     the fire message says "escalating" only in the sense that a second
#     nudge means you skipped the first; it is NOT a growing/geometric gap.
#
# Counter reset triggers (PostToolUse):
#   - tool_name == "mcp__weaviate-kg__store_knowledge_node"
#   - (Write or Edit) AND file_path matches **/knowledge/**/*.md
#
# Bypass: KG_NUDGE_OFF=1 disables the nudge entirely.
# Threshold tweak:
#   KG_NUDGE_FIRST=<int>     overrides the 175_000 first-fire threshold
#   KG_NUDGE_INTERVAL=<int>  overrides the 50_000 subsequent interval
#   KG_NUDGE_GC_DAYS=<int>   overrides the 14-day stale-session GC window
#
# State: <metrics dir>/kg_update_tokens.jsonl  (v0.2.92 W7: `_lib/metrics-dir.sh`
#   resolves it — `$VCT_STATE_DIR/metrics`, default `~/.vct/metrics`; it used to
#   be `~/.claude/metrics`, which is now a frozen archive we still READ so a
#   counter that predates the move is not silently reset to zero.)
#   {session_id, baseline, last_nudge_at, last_seen_total, fired_once, updated_at}
#   HK-4/D-7 (v0.2.73): the whole read-modify-write is guarded by a flock on
#   a STABLE sidecar lockfile (kg_update_tokens.jsonl.lock) — real mutual
#   exclusion for concurrent sibling agents/chats — then atomically renamed.
#   Stale rows (updated_at older than KG_NUDGE_GC_DAYS) are GC'd on write.
#
# Always exits 0 — never blocks the tool call or prompt — with ONE exception
# (v0.2.102 W6-F): a transcript to count but no importable
# claude_token_counter.py is a BROKEN install, and the pre-W6-F silent
# `session_total = 0` masked exactly that for 639 recorded sessions. That case
# exits 1 with a stderr line (non-blocking for UserPromptSubmit; only exit 2
# blocks a prompt).

set -uo pipefail

# Bypass switch.
. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"
# Resolve Python portably — bare `python3` is missing on Windows. The .ps1
# sibling does the same via py/python3/python probing inline. (Pre-0.2.11
# the .ps1 referenced a BASH_ENV venv hint from the legacy lean-ctx shim;
# removed in 0.2.11 along with the shim itself. Parity-touch only.)
# shellcheck source=_lib/find-python.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/find-python.sh"
[ -z "${PY:-}" ] && exit 0  # No Python — silent no-op

[ "${KG_NUDGE_OFF:-0}" = "1" ] && exit 0

INPUT="$(cat 2>/dev/null || true)"
[ -z "$INPUT" ] && exit 0

# v0.2.102 W6-C1 (F4): on the PostToolUse path, exit IMMEDIATELY when the
# payload carries a non-empty agent_id — this is a SUBAGENT's tool call.
# The probe (2026-10-13) showed Pre/PostToolUse fire inside subagents with
# agent_id set while session_id/transcript stay the PARENT'S, so before
# this guard: (a) a lane writing a KG node reset the MAIN chat's nudge
# baseline (silencing the nudge for work the main chat did), and (b) every
# subagent tool call paid one Python start plus a contended lock on the
# machine-wide kg_update_tokens.jsonl for a row only the parent should own.
# The UserPromptSubmit counting path NEVER carries agent_id (it fires in
# the parent only) and is unchanged; the pattern probe below needs no JSON
# parser, so the exit costs nothing. MUST MATCH kg-update-nudge.ps1.
if printf '%s' "$INPUT" | grep -Eq '"tool_name"[[:space:]]*:[[:space:]]*"[^"]+"' \
    && printf '%s' "$INPUT" | grep -Eq '"agent_id"[[:space:]]*:[[:space:]]*"[^"]+"'; then
    exit 0
fi

FIRST_THRESHOLD="${KG_NUDGE_FIRST:-175000}"
INTERVAL="${KG_NUDGE_INTERVAL:-50000}"
METRIC_VERSION="v10"

# v0.2.92 W7: ONE shell-side resolver for the metrics home (sibling:
# `_lib/metrics-dir.ps1`). Missing helper => silent no-op, same discipline as
# the missing-Python case above.
_KGN_LIB="$(dirname "${BASH_SOURCE[0]}")/_lib/metrics-dir.sh"
[ -f "$_KGN_LIB" ] || exit 0
# shellcheck source=_lib/metrics-dir.sh disable=SC1091
. "$_KGN_LIB"
METRICS_DIR="$(vco_metrics_dir 2>/dev/null || printf '')"
[ -n "$METRICS_DIR" ] || exit 0
METRICS_FILE="$METRICS_DIR/kg_update_tokens.jsonl"

# Counter continuity across the W7 move: when the new file does not exist yet
# but the frozen archive holds one, seed FROM the archive (a plain read + copy;
# the archive is never written to and never deleted). Without this a machine
# that updates mid-session restarts its work-unit baseline at zero and the
# nudge fires late. This is a per-file convenience on the hot path — the full
# COPY of every stream is `vco_lib.metrics_migration`.
if [ ! -f "$METRICS_FILE" ]; then
    _KGN_LEGACY="$(vco_metrics_read_file "kg_update_tokens.jsonl" 2>/dev/null || printf '')"
    if [ -n "$_KGN_LEGACY" ] && [ "$_KGN_LEGACY" != "$METRICS_FILE" ]; then
        cp "$_KGN_LEGACY" "$METRICS_FILE" 2>/dev/null || true
    fi
fi

# Pass INPUT (untrusted JSON payload) via a temp file whose PATH rides the
# env var. The payload must never be interpolated into the Python source
# (quotes/backslashes/metacharacters would break the parser — audit fix
# 2026-05-07, which moved it INTO an env var), but an env var is itself
# size-capped: ONE string passed at exec is limited to MAX_ARG_STRLEN
# (128 KB on Linux), so a large PostToolUse payload made the exec fail with
# E2BIG — bash printed "<hook>: line N: <python>: Argument list too long",
# `|| true` swallowed the failure, and the harness recorded that stderr as
# an async_hook_response transcript attachment (271 records measured on one
# machine: driver (a) of the v0.2.101 transcript-bloat fix). The temp file
# keeps the 2026-05-07 property (Python reads the payload as DATA, never as
# source) without the size ceiling. mktemp creates it 0600; TMPDIR is
# honoured by mktemp itself. Sibling: kg-update-nudge.ps1 does the same
# (Windows caps an env var at 32,767 chars). Other substitutions
# (FIRST_THRESHOLD/INTERVAL/etc.) are under our control and stay direct for
# readability.
_KGN_INPUT_FILE="$(mktemp 2>/dev/null)" || exit 0
printf '%s' "$INPUT" >"$_KGN_INPUT_FILE" || { rm -f "$_KGN_INPUT_FILE"; exit 0; }
# v0.2.110: this trap replaces the one _lib/hook-timing.sh set, so it also
# ends the hook's timing record.
trap 'rm -f "$_KGN_INPUT_FILE"; command -v vco_hook_timing_end >/dev/null 2>&1 && vco_hook_timing_end' EXIT
# v0.2.102 W6-F: the counter module resolves from the HOOK'S OWN bundle
# (../scripts) or $CLAUDE_PROJECT_DIR/.claude/scripts — never from cwd (a
# session whose cwd is another checkout used to import nothing and silently
# count 0; research report 2026-10-10 item 9, cause 2).
_KGN_HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KG_NUDGE_INPUT_FILE="$_KGN_INPUT_FILE" _KGN_HOOK_DIR="$_KGN_HOOK_DIR" _KGN_METRICS_FILE="$METRICS_FILE" "$PY" <<PYTHON_EOF
import json
import os
import sys
import fcntl
import tempfile
from datetime import datetime, timezone

# v0.2.101 E2BIG fix: the payload rides a temp FILE (path via env), not the
# env var itself — a single env string caps at MAX_ARG_STRLEN (128 KB) and a
# fat PostToolUse payload used to fail the exec ("Argument list too long").
INPUT = ""
_kgn_in = os.environ.get("KG_NUDGE_INPUT_FILE", "")
if _kgn_in:
    try:
        with open(_kgn_in, "r", encoding="utf-8", errors="replace") as _kgn_f:
            INPUT = _kgn_f.read()
    except OSError:
        INPUT = ""
FIRST_THRESHOLD = $FIRST_THRESHOLD
INTERVAL = $INTERVAL
METRICS_FILE = os.environ["_KGN_METRICS_FILE"]
METRIC_VERSION = "$METRIC_VERSION"
# HK-4 / D-7 (v0.2.73): the whole read-modify-write of the shared
# multi-session JSONL is guarded by a flock on a STABLE sidecar lockfile
# (below) — previously fcntl.flock was taken on a fresh mkstemp fd that no
# other process ever opened, so it provided ZERO mutual exclusion and
# concurrent invocations (parallel chats, subagents, tool bursts) did
# classic lost-update: a KG-write baseline reset could be clobbered by a
# concurrently-scanned stale state, re-firing the nudge right after a node
# was written, or wiping sibling sessions' rows wholesale.
LOCKFILE = METRICS_FILE + ".lock"
# Stale-session GC threshold: drop rows whose updated_at is older than this
# many days so the file doesn't grow one row per session_id forever
# (re-read + rewritten on every tool call).
GC_MAX_AGE_DAYS = int(os.environ.get("KG_NUDGE_GC_DAYS", "14"))

try:
    payload = json.loads(INPUT)
except (json.JSONDecodeError, TypeError):
    sys.exit(0)

session_id = payload.get("session_id") or "unknown"
tool_name = payload.get("tool_name") or ""
tool_input = payload.get("tool_input") or {}
transcript_path = payload.get("transcript_path") or ""

# Branch by event type:
#   PostToolUse → has tool_name + tool_input. Mission: detect KG-write,
#                 reset baseline. NEVER print stderr (background ⇒ detached).
#   UserPromptSubmit → has prompt + (no tool_name). Mission: compute
#                      cumulative tokens, fire nudge to stderr if threshold.
is_post_tool = bool(tool_name)
is_user_prompt = (not tool_name) and ("prompt" in payload)
# v5 (2026-04-30): SessionStart hook with source=compact resets the
# nudge state for this session. Post-compact context is sparse and
# hallucination risk is high — forcing the first post-compact nudge
# to wait a fresh 175k tokens prevents agents from writing speculative
# KG nodes based on whatever the compactor preserved. source=startup
# and source=resume don't reset (they reattach to existing state).
is_session_compact = (
    payload.get("hook_event_name") == "SessionStart"
    and payload.get("source") == "compact"
)

# --- Detect KG-write (counter reset) — only relevant on PostToolUse ---
def is_knowledge_path(path: str) -> bool:
    if not path:
        return False
    p = path.replace("\\\\", "/")
    return "/knowledge/" in p and p.endswith(".md")

is_knowledge_update = False
if is_post_tool:
    if tool_name == "mcp__weaviate-kg__store_knowledge_node":
        is_knowledge_update = True
    elif tool_name in ("Write", "Edit"):
        for k in ("file_path", "path", "filePath"):
            v = tool_input.get(k) or ""
            if is_knowledge_path(v):
                is_knowledge_update = True
                break

# --- Read cumulative session tokens from live transcript ---
# v4 (2026-04-30): always scan when a transcript is available. v3 tried
# to skip the scan on KG-write events (assuming we'd just reset
# baseline), but that left baseline at 0 because last_seen_total
# wasn't kept fresh between events. Result: KG-writes appeared not to
# reset the counter at all in long sessions. Scanning unconditionally
# (~0.65s on 168 MB transcripts) is cheap; baseline now reflects the
# real cumulative-tokens-at-write-time.
#
# v6 (2026-04-30): also scan for an opt-out marker. If the assistant
# wrote literal "[No KG update needed]" in the most recent assistant
# message, treat that turn as if it were a KG write (reset baseline +
# fired_once). Cheap, transcript-based escape hatch — agent doesn't
# have to actually edit a knowledge file just to silence the nudge
# when the session genuinely had nothing worth recording.
session_total = 0
escape_marker_token_total = 0  # session_total at the time the marker was last seen; 0 if never
_new_scan_offset = None  # W6-F: resume point to persist (None = no scan ran; 0 IS a valid offset — a scan that consumed nothing, e.g. a transcript rotated to empty, must persist 0 so the next run does not skip regrown content)
seen_request_ids = set()
# v9 (2026-05-01): counter is cache_creation_input_tokens summed
# over requestId-deduped entries. Web research + live transcript
# verification (16,349 raw entries -> 6,950 deduped, 57.5% redundant):
#   - input_tokens is a streaming placeholder, 75% are 0 or 1 — UNRELIABLE
#   - output_tokens undercounted ~10-17x vs statusbar — UNRELIABLE
#   - cache_creation_input_tokens matches statusbar 1x — RELIABLE
# v8's output-tokens-only counter still over-fired because Claude Code
# emits ~3 JSONL entries per actual API request during streaming;
# without requestId dedup, totals are ~3x inflated. v9 dedups by
# requestId and uses cache_creation as the genuine "new context the
# model had to digest" signal. NOTE (D-15, v0.2.73): v9 originally set
# 500k/200k thresholds against the cache_creation scale; v10.1 switched
# the counter to work_units_total (production + intake), which is a
# smaller scale, so the CURRENT defaults are KG_NUDGE_FIRST=175_000 /
# KG_NUDGE_INTERVAL=50_000 (see the header + the shell vars above). This
# comment is kept for history; the live values are the env defaults, not
# the 500k/200k numbers named here.
#
# v7 (2026-04-30): the escape marker now requires a non-empty reason — the
# bare "No KG update needed" string is no longer accepted. Pattern requires
# the marker bracket plus a colon plus at least one non-whitespace char.
# This forces the agent to articulate WHY the work was orthogonal instead
# of treating the escape hatch as a default. The regex below allows any
# character except a closing bracket and requires at least one non-whitespace char.
import re
NO_KG_UPDATE_MARKER_RE = re.compile(r"\[No KG update needed:\s*\S[^\]]*\]")

# v9: delegate transcript scanning to shared module
# (.claude/scripts/claude_token_counter.py). The module dedups by
# requestId and sums cache_creation_input_tokens — see its module
# docstring for field-reliability rationale.
# v0.2.102 W6-F: resolve the counter from the HOOK'S OWN bundle
# (../scripts next to this hook) or \$CLAUDE_PROJECT_DIR/.claude/scripts —
# NEVER from os.getcwd() (the pre-W6-F resolution): hooks fire with the
# caller's cwd, and a session working in another checkout imported nothing
# and silently counted 0. A transcript to count with no importable counter
# is a broken install: loud stderr + exit 1 (the shell propagates it;
# non-blocking for UserPromptSubmit), never a silent zero.
_have_scanner = False
_counter_candidates = []
_hook_dir = os.environ.get("_KGN_HOOK_DIR", "")
if _hook_dir:
    _counter_candidates.append(
        os.path.normpath(os.path.join(_hook_dir, os.pardir, "scripts")))
_project_dir = os.environ.get("CLAUDE_PROJECT_DIR", "")
if _project_dir:
    _counter_candidates.append(
        os.path.join(_project_dir, ".claude", "scripts"))
for _d in _counter_candidates:
    _f = os.path.join(_d, "claude_token_counter.py")
    if os.path.isfile(_f):
        sys.path.insert(0, _d)
        try:
            from claude_token_counter import TranscriptScanner, iter_assistant_text
            _have_scanner = True
        except ImportError:
            pass
        break

_want_scan = bool(transcript_path) and os.path.exists(transcript_path)
if not _have_scanner and _want_scan:
    print(
        "[kg-update-nudge] BROKEN INSTALL: .claude/scripts/"
        "claude_token_counter.py is missing or unimportable (looked next to "
        "the hook and under \$CLAUDE_PROJECT_DIR); the work-unit counter "
        "cannot run and the KG-update nudge would silently never fire. "
        "Re-run the VCO bundle update to restore it.",
        file=sys.stderr,
    )
    sys.exit(1)

# W6-F incremental scanning: recover this session's resume point BEFORE the
# scan (best-effort, unlocked read — the authoritative read-modify-write is
# the locked one below). Rows written before W6-F carry no scan_offset and
# simply get one last full (or bounded-tail) scan.
_prev_scan_offset = 0
_prev_cumulative = 0
if _want_scan and os.path.exists(METRICS_FILE):
    try:
        with open(METRICS_FILE, "r") as _pf:
            for _pl in _pf:
                _pl = _pl.strip()
                if not _pl:
                    continue
                try:
                    _pe = json.loads(_pl)
                except json.JSONDecodeError:
                    continue
                if _pe.get("session_id") == session_id:
                    if _pe.get("metric_version") == METRIC_VERSION:
                        _prev_scan_offset = int(_pe.get("scan_offset") or 0)
                        _prev_cumulative = int(_pe.get("cumulative_total") or 0)
                    break
    except (OSError, ValueError):
        pass

if _have_scanner and _want_scan:
    # v10.1: import the marker-scan helper that strips hook-body fingerprints
    # before regex match (B13 self-suppression fix). Falls back gracefully
    # if old version of the module is loaded.
    try:
        from claude_token_counter import iter_assistant_text_for_marker_scan
        _iter_for_marker = iter_assistant_text_for_marker_scan
    except ImportError:
        _iter_for_marker = iter_assistant_text  # legacy fallback (v10)

    _escape_holder = [0]
    def _on_msg(entry, msg, running_units):
        # Escape-hatch detection: only top-level assistant text, with
        # nudge-body fingerprint stripping. Capture work_units_total at
        # the time of the LATEST marker so the baseline-reset logic can
        # compare against current baseline. With incremental scanning the
        # callback only sees NEWLY consumed bytes — a marker in
        # already-consumed bytes was acted on by the scan that consumed
        # them.
        for t in _iter_for_marker(msg):
            if NO_KG_UPDATE_MARKER_RE.search(t):
                _escape_holder[0] = running_units
                break
    scan_result = TranscriptScanner().scan(
        transcript_path, on_assistant_message=_on_msg,
        start_offset=_prev_scan_offset)
    # v10.1 (B1 fix): use work_units_total (production+intake) instead of
    # cache_creation_total (a cache-size signal, not a work signal).
    # cache_creation grew with hook-injected
    # context per turn, not with what the model actually produced or
    # processed — wrong signal for "work done since last KG save".
    # W6-F: the scan's totals are the DELTA over the byte range it scanned;
    # accumulate them onto the persisted cumulative. A scan that did NOT
    # start at the persisted offset (rotated transcript restart, or the
    # bounded tail window of a first scan over an oversized transcript) is
    # a FRESH BASIS — its total replaces the cumulative, it cannot add to
    # it.
    _scan_base = (
        _prev_cumulative
        if scan_result.start_offset_used == _prev_scan_offset
        else 0
    )
    session_total = _scan_base + scan_result.work_units_total
    escape_marker_token_total = (
        _scan_base + _escape_holder[0] if _escape_holder[0] else 0
    )
    _new_scan_offset = scan_result.end_offset

# HK-4 / D-7: acquire the stable-sidecar lock for the ENTIRE
# read-modify-write. The expensive transcript scan already ran ABOVE
# (unlocked) so we hold the lock only for the fast state mutation. The
# lock fd is a persistent lockfile every invocation opens by the same
# path — real mutual exclusion, unlike the pre-v0.2.73 mkstemp-fd flock.
_lock_fd = None
try:
    _lock_fd = os.open(LOCKFILE, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(_lock_fd, fcntl.LOCK_EX)
except OSError:
    # Can't take the lock (e.g. read-only HOME) — proceed best-effort
    # unlocked rather than dropping the nudge entirely.
    _lock_fd = None

# --- Read existing state (inside the lock) ---
state = {}
if os.path.exists(METRICS_FILE):
    try:
        with open(METRICS_FILE, "r") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    sid = entry.get("session_id")
                    if sid:
                        state[sid] = entry
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass

# v10.1 (B14): drop pre-v10.1 entries on metric-version mismatch.
# Earlier versions stored cache_creation-scale baselines (~10× larger
# than v10.1's work_units_total). Without this migration, baseline can
# move backwards on first KG-write reset under v10.1, suppressing
# nudges indefinitely. Dropping the entry triggers a fresh baseline
# from current scan, which is correct.
existing = state.get(session_id)
if existing and existing.get("metric_version") != METRIC_VERSION:
    existing = None
current = existing if existing else {
    "session_id": session_id,
    "baseline": 0,
    "last_nudge_at": 0,
    "last_seen_total": 0,
    "fired_once": False,
    "metric_version": METRIC_VERSION,
}

# --- Escape-hatch: "[No KG update needed]" marker in latest assistant turn ---
# v6 (2026-04-30): if the assistant explicitly declared no-KG-needed for
# this batch of work, treat it like a KG write. The marker must appear
# AFTER the current baseline (otherwise it's stale from a previous
# escape that already reset). Cheap to honor — saves the agent from
# having to write a placeholder KG file just to silence the nudge.
escape_hatch_active = (
    escape_marker_token_total > 0
    and escape_marker_token_total > int(current.get("baseline", 0))
)

# --- Branch logic ---
if is_session_compact:
    # /compact (manual) and auto-compaction both fire SessionStart with
    # source=compact. Reset state to "fresh session" — baseline at
    # post-compact session_total, fired_once cleared, so the next nudge
    # waits the full FIRST_THRESHOLD (175k) instead of 50k. Rationale:
    # compaction throws away most context, so agents have low-quality
    # signal for what's worth saving. Forcing them to do real work
    # before the next nudge prevents hallucinated/speculative KG nodes.
    current["baseline"] = session_total
    current["last_nudge_at"] = 0
    current["fired_once"] = False
elif is_post_tool and is_knowledge_update:
    # Reset baseline. Use last_seen_total as the new baseline if we
    # didn't recompute (we skipped the transcript scan above).
    base = session_total if session_total else int(current.get("last_seen_total", 0))
    current["baseline"] = base
    current["last_nudge_at"] = 0
    current["fired_once"] = False
elif escape_hatch_active:
    # Treat the most recent escape-marker assistant turn as a baseline
    # reset point. The marker's session_total IS the new baseline so
    # subsequent work counts from there.
    current["baseline"] = escape_marker_token_total
    current["last_nudge_at"] = 0
    current["fired_once"] = False
elif is_user_prompt:
    # Threshold check + stderr fire.
    delta = session_total - int(current.get("baseline", 0))
    fired_once = bool(current.get("fired_once", False))
    last_nudge_at = int(current.get("last_nudge_at", 0))

    should_fire = False
    if not fired_once and delta >= FIRST_THRESHOLD:
        should_fire = True
    elif fired_once and (session_total - last_nudge_at) >= INTERVAL:
        should_fire = True

    if should_fire:
        kilo = round(delta / 1000)
        if not fired_once:
            preamble = (
                f"📚 KG-update nudge: ~{kilo}k work units accumulated since the last "
                f"knowledge-graph update (cumulative session work, not live context size — "
                f"work units = output tokens + intake from Read/Web/Agent/Bash + file edits authored)."
            )
        else:
            since_last = round((session_total - last_nudge_at) / 1000)
            preamble = (
                f"📚 KG-update nudge ({kilo}k work units since last KG-write, "
                f"{since_last}k since last nudge — escalating because no KG node was written between nudges)."
            )
        msg = preamble + """ Counter resets on Write or Edit to knowledge/**/*.md OR store_knowledge_node calls.

DEFAULT IS TO RUN THE SEARCH. Most sessions of this size produce at least one durable lesson — non-obvious gotcha, post-incident finding, design decision rationale, or discovery that rewrites an old assumption. Treat "nothing to record" as the surprising case, not the default.

Workflow (do these in order — don't skip):
  1. SEARCH: list 2-5 candidate lessons from this session (forensic findings, design decisions, gotchas, anything that future-you would thank you for). For each, run hybrid_search('<topic phrase>') against the KG to find nodes that should ABSORB the new info. If your initial list is empty, look harder — what failed and got fixed? What surprised you?
  2. UPDATE: for each match, Edit the existing node — extend content, set 'valid_until' if old content was superseded. Re-grouping into existing nodes prevents duplicate-KG drift.
  3. CREATE only if no existing node fits. Two near-duplicate nodes hurt future-grep more than the missing node would.

ONE TOPIC PER NODE — a pattern, mechanism, decision, or gotcha; never release/cycle chronicle nodes (those belong in memory/handoffs/CHANGELOG). Over-general "what happened in vX.Y.Z" nodes match everything and focus nothing — capture the specific lesson, not the event.

If — after running step 1's hybrid_search calls — you've genuinely learned nothing worth recording, write [No KG update needed: <one-line reason naming what you searched for>] in your reply (top-level text, not in a tool call). The reason must name the topic(s) you searched and why it didn't yield candidates — bare reasons like "nothing new" or "orthogonal work" are insufficient signal that the search was actually done. Example of acceptable: [No KG update needed: searched 'PR merge order' and 'CI re-trigger flow' — both already covered in workflow-discipline.md].

The escape hatch is for the truly orthogonal turn (deploys, status reports, scrub-only). Default is to write the node."""
        # UserPromptSubmit hooks surface STDOUT as <system-reminder>
        # context, not stderr. v2/v3 used stderr — the message was
        # generated correctly but never reached the conversation.
        # PostToolUse-background never surfaces either channel.
        print(msg)
        current["last_nudge_at"] = session_total
        current["fired_once"] = True
else:
    # PostToolUse non-KG-write: just bookkeeping the session_total.
    pass

# Update last_seen_total whenever we computed it.
if session_total:
    current["last_seen_total"] = session_total
# W6-F: persist the incremental-scan resume point + cumulative basis. Only
# when a scan actually ran (a non-zero end_offset) — a run without a
# transcript must not wipe a sibling writer's resume state... note the
# per-session row is keyed by session_id and the transcript path is stable
# per session, so the offset stays meaningful.
if _new_scan_offset is not None:
    current["scan_offset"] = _new_scan_offset
    current["cumulative_total"] = session_total
current["updated_at"] = datetime.now(timezone.utc).isoformat()
current["metric_version"] = METRIC_VERSION
state[session_id] = current

# --- HK-4 / D-7: stale-session GC ---
# Drop rows whose updated_at is older than GC_MAX_AGE_DAYS so the file
# doesn't accumulate one row per session forever. The current session's
# row (just refreshed above) is always kept. Malformed/absent updated_at
# is treated as "keep" (conservative — never GC a row we can't date).
if GC_MAX_AGE_DAYS > 0:
    from datetime import timedelta
    _now = datetime.now(timezone.utc)
    _cutoff = _now - timedelta(days=GC_MAX_AGE_DAYS)
    _kept = {}
    for sid, entry in state.items():
        if sid == session_id:
            _kept[sid] = entry
            continue
        _ua = entry.get("updated_at")
        try:
            _dt = datetime.fromisoformat(str(_ua))
            if _dt.tzinfo is None:
                _dt = _dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            _kept[sid] = entry  # undateable → keep
            continue
        if _dt >= _cutoff:
            _kept[sid] = entry
    state = _kept

# --- Atomic write (inside the lock) ---
# The fcntl.flock on the mkstemp fd was removed — it locked a private temp
# file nobody else opened. The stable LOCKFILE (held for this whole
# critical section) is the real mutual-exclusion primitive now.
try:
    dir_ = os.path.dirname(METRICS_FILE)
    fd, tmppath = tempfile.mkstemp(prefix=".kg_update_tokens.", dir=dir_)
    try:
        with os.fdopen(fd, "w") as f:
            for entry in state.values():
                f.write(json.dumps(entry) + "\\n")
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmppath, METRICS_FILE)
    except OSError:
        try:
            os.unlink(tmppath)
        except OSError:
            pass
except (OSError, ValueError):
    pass
finally:
    # Release the stable lock (fd close drops the flock).
    if _lock_fd is not None:
        try:
            fcntl.flock(_lock_fd, fcntl.LOCK_UN)
            os.close(_lock_fd)
        except OSError:
            pass

sys.exit(0)
PYTHON_EOF
_KGN_PY_RC=$?
[ "$_KGN_PY_RC" -eq 0 ] || exit 1  # broken install (see the header note)

exit 0
