#!/usr/bin/env bash
# Parity: kept in step with post-compact.ps1 (its UTF-8 BOM serves Windows
# PowerShell 5.1 only; every behaviour must match the .ps1 sibling).
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# post-compact.sh
# Fires on PostCompact event — after context compaction completes (manual or auto).
# Paired with pre-compact-save.sh (PreCompact) and compact-context-reinject.sh (SessionStart/compact).
#
# NOTE: PostCompact hooks fire BEFORE the next SessionStart/compact event.
# The reinject hook already handles re-injecting CONTEXT_STATE.md + snapshot.
# This hook handles side effects: KG sync, notification, logging.
#
# Payload available via stdin:
#   {"trigger": "manual|auto", "compact_summary": "...", "session_id": "..."}

. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"

# Project root: the ONE shell rule (_lib/project-root.sh, must match
# vco_lib/project_root.py). None -> the compaction log (metrics dir) is still
# written, labelled with the cwd's name; the per-session state resets and the
# notification (both under the project) are skipped.
# shellcheck source=_lib/project-root.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/project-root.sh"
PROJECT_DIR="$(vco_project_root)" || PROJECT_DIR=""
PROJECT_NAME=$(basename "${PROJECT_DIR:-$PWD}")

# Resolve a Python interpreter portably (python3 → python → py).
# See audit finding F6, 2026-04-30. _lib/find-python.sh sets $PY.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib/find-python.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/find-python.sh" ] && . "$SCRIPT_DIR/_lib/find-python.sh"
# Shared session_id parse + path-safety sanitise (vco_hook_session_id). One
# implementation for all four context hooks; see _lib/session-id.sh.
# shellcheck source=_lib/session-id.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/session-id.sh" ] && . "$SCRIPT_DIR/_lib/session-id.sh"
# One escaper for the compaction JSONL row. A missing helper skips that row,
# never the state resets above or the notification below.
# shellcheck source=_lib/json-escape.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/json-escape.sh" ] && . "$SCRIPT_DIR/_lib/json-escape.sh"

PAYLOAD=$(cat)
# `trigger` is a label only (logged + shown in the notification) and never
# reaches a file path, so it keeps its own lightweight parse. session_id DOES
# reach file paths below (.claude/state/*_${SESSION_ID}), so it goes through
# the shared vco_hook_session_id, which parses AND sanitises it to
# [A-Za-z0-9_-] (review C-1 defense-in-depth — a hostile `/`/`..` collapses to
# the safe sentinel "default"). Must match the .ps1 sibling's
# Get-VcoHookSessionId. Empty when absent/malformed → the per-session wipes
# below are skipped (each gated on `[ -n "$SESSION_ID" ]`).
TRIGGER="unknown"
if [ -n "${PY:-}" ]; then
    TRIGGER=$(printf '%s' "$PAYLOAD" | "$PY" -c "
import sys, json
try:
    d = json.load(sys.stdin)
    print(d.get('trigger', 'unknown') or 'unknown')
except Exception:
    print('unknown')
" 2>/dev/null || printf 'unknown')
fi
[ -z "$TRIGGER" ] && TRIGGER="unknown"
# Guard the call: if the helper failed to source (file absent), degrade to an
# empty session_id rather than emitting a "command not found" — empty just
# skips the per-session wipes below.
if command -v vco_hook_session_id >/dev/null 2>&1; then
    SESSION_ID=$(vco_hook_session_id "$PAYLOAD")
else
    SESSION_ID=""
fi
# v0.2.102 W6-C1 (F17): if PostCompact fires for a SUBAGENT's own
# auto-compaction (harness behaviour UNVERIFIED by the probe, but the
# payload would carry agent_id exactly like every other tool event), the
# reset must touch ONLY that agent's stores — the parent's context did NOT
# reset, so wiping its dedupe/read state would re-suppress or double-inject
# for the main chat. vco_hook_agent_key yields the per-agent composite key;
# a main-chat compaction (no agent_id) keeps the plain session id, so every
# wipe below is byte-identical to the pre-W6-C1 names for the main agent.
# MUST MATCH post-compact.ps1.
if command -v vco_hook_agent_key >/dev/null 2>&1; then
    SESSION_ID=$(vco_hook_agent_key "$PAYLOAD")
fi

# A missing helper above is a BROKEN INSTALL: the hook still does what it can
# and exits 0, but says so through the shared missing-helper path
# (_lib/emit-context.sh vco_report_missing_hook_lib: stderr, once per session
# per file), never by skipping in silence. MUST MATCH post-compact.ps1.
# shellcheck source=_lib/emit-context.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/emit-context.sh" ] && . "$SCRIPT_DIR/_lib/emit-context.sh"
for _pc_lib in session-id.sh json-escape.sh metrics-dir.sh; do
    [ -f "$SCRIPT_DIR/_lib/$_pc_lib" ] && continue
    if command -v vco_report_missing_hook_lib >/dev/null 2>&1; then
        vco_report_missing_hook_lib "$SCRIPT_DIR" "$PROJECT_DIR" "$SESSION_ID" "$_pc_lib"
    else
        printf '[VCO broken install] .claude/hooks/_lib/%s is MISSING (and so is _lib/emit-context.sh); post-compact skipped what needs it. Update this project'"'"'s bundle.\n' "$_pc_lib" >&2
    fi
done

# Wipe the KG/codegraph injection dedup state for this session — the LLM
# just lost the context that included those previously-injected nodes, so
# re-injecting them on subsequent edits is now correct (and helpful).
# v0.2.70 Stream E: the unified store is .claude/state/seen_inject_<id>.txt
# (renamed from the pre-v0.2.70 seen_kg_titles_<id>.txt; both are wiped here so
# a session straddling the upgrade still gets a clean reset). MUST MATCH the
# seen_inject name in _lib/seen-store.sh and post-compact.ps1.
if [ -n "$SESSION_ID" ] && [ -n "$PROJECT_DIR" ]; then
    SEEN_INJECT_FILE="$PROJECT_DIR/.claude/state/seen_inject_${SESSION_ID}.txt"
    [ -f "$SEEN_INJECT_FILE" ] && rm -f "$SEEN_INJECT_FILE"
    # Legacy name (pre-v0.2.70) — wipe too for upgrade-straddling sessions.
    SEEN_FILE_LEGACY="$PROJECT_DIR/.claude/state/seen_kg_titles_${SESSION_ID}.txt"
    [ -f "$SEEN_FILE_LEGACY" ] && rm -f "$SEEN_FILE_LEGACY"
    # v0.2.72 P6: the codegraph inject VOLUME cap counter + its one-shot
    # cap-note sentinel. Compaction dropped the injected blocks the cap was
    # counting, so a fresh (still-bounded) budget is correct post-compact —
    # same reasoning as the seen_inject wipe above. MUST MATCH the
    # seen_cginject_* names in _lib/seen-store.sh + post-compact.ps1.
    CG_INJECT_COUNT="$PROJECT_DIR/.claude/state/seen_cginject_count_${SESSION_ID}.txt"
    [ -f "$CG_INJECT_COUNT" ] && rm -f "$CG_INJECT_COUNT"
    CG_INJECT_CAPNOTE="$PROJECT_DIR/.claude/state/seen_cginject_capnote_${SESSION_ID}.txt"
    [ -f "$CG_INJECT_CAPNOTE" ] && rm -f "$CG_INJECT_CAPNOTE"
    # v0.2.72 P6: the per-turn edit-reminder accumulator. Normally drained by
    # the Stop hook each turn, but wipe any straggler on compact so a
    # partial-turn list doesn't carry a pre-compaction file into the reset
    # session. MUST MATCH edit_reminder_ in post-file-edit.{sh,ps1} +
    # stop-codegraph-reminder.{sh,ps1} + post-compact.ps1.
    EDIT_REMINDER_ACCUM="$PROJECT_DIR/.claude/state/edit_reminder_${SESSION_ID}.txt"
    [ -f "$EDIT_REMINDER_ACCUM" ] && rm -f "$EDIT_REMINDER_ACCUM"
fi

# Same reasoning for pre-tool-use.sh's per-session reads file (Build Anchor
# Protocol dedup). After compaction the LLM has lost its memory of which
# files it Read pre-compaction, so the reads list is no longer meaningful
# — Build Anchor should re-require a fresh Read before the next Write/Edit.
# v0.2.104: the files Claude Code itself re-attaches right after the
# compaction are NOT re-seeded here (their set is only flushed to the
# transcript around this moment); Build Anchor recognises them lazily, on
# a Write miss, through vco_lib/compact_reattach.py.
# Note: we do NOT wipe $PROJECT_DIR/.claude/state/tool_backups/ — those
# have a different lifecycle (tool-call rollback, not dedup), and the
# pre-tool-use hook runs its own 24h GC there.
if [ -n "$SESSION_ID" ] && [ -n "$PROJECT_DIR" ]; then
    READS_FILE="$PROJECT_DIR/.claude/state/reads_${SESSION_ID}.txt"
    [ -f "$READS_FILE" ] && rm -f "$READS_FILE" 2>/dev/null || true
    # v0.2.104: mark that THIS session/agent compacted (same key as the
    # ledger just wiped). pre-tool-use asks vco_lib/compact_reattach.py only
    # when this marker exists, so a session that never compacted never pays
    # for a transcript scan. MUST MATCH pre-tool-use.{sh,ps1} + post-compact.ps1.
    mkdir -p "$PROJECT_DIR/.claude/state" 2>/dev/null || true
    : > "$PROJECT_DIR/.claude/state/compacted_${SESSION_ID}.txt" 2>/dev/null || true
    # v0.2.70 Stream E (SF-1): also wipe the INJECTOR reads store
    # (seen_reads_<id>.txt) the context-injection hooks consult for src dedup —
    # DISTINCT from the Build-Anchor reads_<id>.txt above. MUST MATCH the
    # seen_reads name in _lib/seen-store.sh + post-compact.ps1.
    SEEN_READS_FILE="$PROJECT_DIR/.claude/state/seen_reads_${SESSION_ID}.txt"
    [ -f "$SEEN_READS_FILE" ] && rm -f "$SEEN_READS_FILE" 2>/dev/null || true
fi

# v0.2.29: same reset for the agent-skill-keyword-suggest hook's
# per-session dedup file. Without this, a "you might want to use skill X"
# suggestion that was emitted before compaction would NEVER fire again
# in the session — but post-compaction the user is plausibly starting a
# fresh logical task and the suggestion may once again be relevant.
# Path: $PROJECT_DIR/.claude/state/keyword_suggest_<session_id>.txt.
# Matches what `agent-skill-keyword-match.py::_dedup_file` writes to
# (moved from $TMPDIR/claude_keyword_suggest/ to project-local state for
# the same resume-across-reboot reasoning as the ctx_snapshot block below).
if [ -n "$SESSION_ID" ] && [ -n "$PROJECT_DIR" ]; then
    KW_SEEN="$PROJECT_DIR/.claude/state/keyword_suggest_${SESSION_ID}.txt"
    [ -f "$KW_SEEN" ] && rm -f "$KW_SEEN"
fi

# Wipe diff-context-inject's per-session snapshot + compact flag. The
# CONTEXT_STATE.md diff baseline should reset whenever the LLM's context
# resets — PostCompact is the canonical reset point. Without this, the
# first prompt after a /compact would emit a "changed sections" diff
# anchored to the pre-compact baseline, which is incoherent (the LLM no
# longer has the pre-compact view of CONTEXT_STATE.md). pre-compact-save.sh
# touches the compact flag as the cross-hook signal; this is the actual wipe.
if [ -n "$SESSION_ID" ] && [ -n "$PROJECT_DIR" ]; then
    CTX_SNAPSHOT="$PROJECT_DIR/.claude/state/ctx_snapshot_${SESSION_ID}"
    CTX_COMPACT_FLAG="$PROJECT_DIR/.claude/state/ctx_compact_flag_${SESSION_ID}"
    [ -f "$CTX_SNAPSHOT" ] && rm -f "$CTX_SNAPSHOT"
    [ -f "$CTX_COMPACT_FLAG" ] && rm -f "$CTX_COMPACT_FLAG"
    # Track C (v0.2.65): same reset for the per-session CONTEXT_STATE diff
    # baseline. diff-context-inject.sh diffs .claude/context/CONTEXT_STATE_<id>.md
    # against this `ctx_snapshot_session_<id>` baseline; after compaction the
    # LLM lost the pre-compact view, so the baseline must reset too (else the
    # first post-compact prompt emits an incoherent diff). We reset ONLY the
    # throwaway snapshot baseline — never the per-session CONTEXT_STATE content
    # file (it may be user-curated). Sibling: post-compact.ps1.
    CTX_SNAPSHOT_SESSION="$PROJECT_DIR/.claude/state/ctx_snapshot_session_${SESSION_ID}"
    [ -f "$CTX_SNAPSHOT_SESSION" ] && rm -f "$CTX_SNAPSHOT_SESSION"
fi

# Log the compaction event. v0.2.92 W7: the metrics home moved out of
# ~/.claude; `_lib/metrics-dir.sh` is the ONE shell-side resolver (sibling:
# `_lib/metrics-dir.ps1`). A missing helper skips the log line rather than
# guessing a path — the notification below still fires.
_PC_LIB="$(dirname "${BASH_SOURCE[0]}")/_lib/metrics-dir.sh"
if [ -f "$_PC_LIB" ]; then
    # shellcheck source=_lib/metrics-dir.sh disable=SC1091
    . "$_PC_LIB"
    LOG_DIR="$(vco_metrics_dir 2>/dev/null || printf '')"
    if [ -n "$LOG_DIR" ] && command -v vco_json_escape >/dev/null 2>&1; then
        printf '{"timestamp":"%s","project":"%s","trigger":"%s"}\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            "$(vco_json_escape "$PROJECT_NAME")" \
            "$(vco_json_escape "$TRIGGER")" >> "$LOG_DIR/compactions.jsonl"
    fi
fi

# Cross-platform desktop notification (Linux/macOS/Windows). See audit F2.
if [ -n "${PY:-}" ] && [ -n "$PROJECT_DIR" ] && [ -f "$PROJECT_DIR/.claude/scripts/notify.py" ]; then
    "$PY" "$PROJECT_DIR/.claude/scripts/notify.py" \
        "Context compacted — $PROJECT_NAME" "Trigger: $TRIGGER. Context re-injected." \
        --urgency low --icon dialog-information --expire-time 5000 \
        2>/dev/null || true
fi
