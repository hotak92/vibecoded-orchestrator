#!/usr/bin/env bash
# Parity: kept in step with diff-context-inject.ps1 (the SessionId
# resolution cascade must stay symmetrical on both sides; every behaviour
# must match the .ps1 sibling).
# Diff-based context injection — only inject CHANGED sections of CONTEXT_STATE.md
# First prompt: create baseline snapshot. The FULL injection the baseline
# defers is real: compact-context-reinject.sh (SessionStart matchers
# startup/resume/compact, since v0.2.102 W6-F) injects CONTEXT_STATE.md in
# full at session start, inside its per-section budgets and the shared
# hook-output cap (_lib/reinject-budgets.txt + _lib/emit-context.sh).
# Subsequent prompts: output only changed sections (or nothing if unchanged)
# After /compact: reset baseline (detected via compact flag)

# Scrub sensitive env vars (this hook doesn't need credentials)
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.sh; 10 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates).
{ . "${BASH_SOURCE[0]%/*}/_lib/hook-timing.sh" && vco_hook_timing_begin diff-context-inject 10; } 2>/dev/null || true

. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"
# Resolve Python portably — bare `python3` is missing on Windows
# (only `python.exe`/`py` exist there); fallback chain: python3 → python → py.
# shellcheck source=_lib/find-python.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/find-python.sh"
# Shared session_id parse + path-safety sanitise (vco_hook_session_id). One
# implementation for all four context hooks; see _lib/session-id.sh.
# shellcheck source=_lib/session-id.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/session-id.sh"

# Hook input contract (v2.1.x): session_id arrives as JSON on stdin, not as
# the $CLAUDE_SESSION_ID env var (which Claude Code does NOT populate —
# confirmed empirically 2026-05-08). Reading the env var meant every session
# in this project shared the same `default` snapshot file, so two concurrent
# sessions silently stomped on each other's diff baseline.
#
# Defense-in-depth (review C-1): session_id is interpolated into file paths
# below (.claude/state/ctx_snapshot_* and .claude/context/CONTEXT_STATE_*.md).
# vco_hook_session_id parses AND sanitises it ([A-Za-z0-9_-] only; a hostile
# id with `/` or `..` becomes the safe sentinel "default"). Must match the
# .ps1 sibling's Get-VcoHookSessionId. This hook always wants a key, so an
# empty parse (no session_id / no Python) collapses to "default" too.
HOOK_STDIN=$(cat 2>/dev/null || echo "")
SESSION_ID=$(vco_hook_session_id "$HOOK_STDIN")
[ -z "$SESSION_ID" ] && SESSION_ID="default"

# V52-J Edit 4 (2026-06-09): export VCT_SESSION_ID so child processes
# inherit the session_id. The canonical telemetry emit path
# (claude_mcp_servers/rl_client/telemetry_emit.py::resolve_session_id)
# reads VCT_SESSION_ID as layer-2 of its 3-layer chain. Skip the
# "default" sentinel — we'd rather have empty than fake-key. This hook
# itself does not spawn telemetry-emitting subprocesses, but it fires
# on UserPromptSubmit (early in every turn) so exporting here primes
# the env for any later in-turn shell-pipeline call (search_knowledge
# CLI from a snippet, etc.).
if [ -n "$SESSION_ID" ] && [ "$SESSION_ID" != "default" ]; then
    export VCT_SESSION_ID="$SESSION_ID"
fi

# Snapshot state lives under the project (gitignored .claude/state/) so it
# survives reboots and launcher restarts — Claude Code's `resume` feature
# can reuse a session_id across these boundaries, and a $TMPDIR-based path
# would lose the diff baseline mid-session when /tmp is wiped on boot.
# The `ctx_` filename prefix namespaces these files within the shared
# .claude/state/ dir (which also holds seen_kg_titles_*, reads_*, etc.).
# Project root: the ONE shell rule (_lib/project-root.sh, must match
# vco_lib/project_root.py): CLAUDE_PROJECT_DIR, else the nearest marked VCO
# project above the cwd. None -> nothing to diff and no snapshot written.
# shellcheck source=_lib/project-root.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/project-root.sh"
PROJECT_DIR="$(vco_project_root)" || PROJECT_DIR=""
[ -n "$PROJECT_DIR" ] || exit 0
# The live file is the PROJECT's, like every other path here (it was
# cwd-relative, so a run whose cwd was not the project root diffed nothing).
CONTEXT_FILE="$PROJECT_DIR/.claude/CONTEXT_STATE.md"
SNAPSHOT_DIR="$PROJECT_DIR/.claude/state"
SNAPSHOT_FILE="$SNAPSHOT_DIR/ctx_snapshot_${SESSION_ID}"
COMPACT_FLAG="$SNAPSHOT_DIR/ctx_compact_flag_${SESSION_ID}"

# Track C (v0.2.65): per-session CONTEXT_STATE file. Concurrent long-lived
# chats against the same project (e.g. a main chat + an RL chat) each keep
# their own session_id and would otherwise clobber one shared
# CONTEXT_STATE.md (last-writer-wins). If a session writes its own
# .claude/context/CONTEXT_STATE_<session_id>.md, we diff it independently
# using a SECOND snapshot baseline keyed on `ctx_snapshot_session_`. The
# shared CONTEXT_STATE.md rollup is untouched. Zero cost when the
# per-session file is absent (single-session projects never create it).
SESSION_CONTEXT_FILE="$PROJECT_DIR/.claude/context/CONTEXT_STATE_${SESSION_ID}.md"
SESSION_SNAPSHOT_FILE="$SNAPSHOT_DIR/ctx_snapshot_session_${SESSION_ID}"

mkdir -p "$SNAPSHOT_DIR"

# 14-day GC for stale ctx_snapshot_* files — sessions that haven't fired
# in two weeks are stale enough that their baseline is no longer useful.
# Best-effort (no error if find misses files). Doesn't touch the compact
# flags (those are short-lived sentinels, cleaned by post-compact.sh).
# The `ctx_snapshot_*` glob also matches the Track C per-session baseline
# `ctx_snapshot_session_*`; both are throwaway diff baselines, so the same
# 14-day sweep applies. It NEVER touches the per-session CONTEXT_STATE
# content files under .claude/context/ — those may be user-curated.
# HK-4 (v0.2.75) accepted-scatter: this GC is one of 4 per-hook sweeps
# (uniform 14d threshold); consolidation into a shared sweeper is optional and
# deliberately SKIPPED to keep hooks single-file. See pre-edit-context-inject.sh.
find "$SNAPSHOT_DIR" -maxdepth 1 -type f -name "ctx_snapshot_*" -mtime +14 -delete 2>/dev/null || true

# If compact flag exists, reset baseline. Also reset the Track C per-session
# baseline so the post-compact view recomputes from the current file rather
# than emitting an incoherent diff against the pre-compact baseline.
if [ -f "$COMPACT_FLAG" ]; then
    rm -f "$COMPACT_FLAG" "$SNAPSHOT_FILE" "$SESSION_SNAPSHOT_FILE"
fi

# diff_context_section: emit the changed ## sections of $1 (the live file)
# relative to $2 (its snapshot baseline), then refresh the baseline. $3 is a
# short label used only in the emitted header. Reused for both the shared
# CONTEXT_STATE.md and the Track C per-session file — one diff implementation,
# two invocations (no duplicated diff code; see CLAUDE.md "one concern, one
# home"). Returns 0 always; soft-fails on any read error.
diff_context_section() {
    local live_file="$1"
    local snap_file="$2"
    local label="$3"

    # If the live file doesn't exist, nothing to do.
    [ -f "$live_file" ] || return 0

    # If no snapshot exists, create baseline (first prompt — the full
    # injection is compact-context-reinject.sh's at SessionStart, see the
    # header comment).
    if [ ! -f "$snap_file" ]; then
        cp "$live_file" "$snap_file"
        return 0
    fi

    # Quick check: if files are identical, nothing to do.
    if cmp -s "$live_file" "$snap_file"; then
        return 0
    fi

    # Files differ — find which ## sections changed using diff.
    # Get line numbers from the NEW file. We MUST also suppress old-side line
    # content (default --old-line-format is "%l\n"), otherwise content of
    # removed lines leaks into $changed_lines and the integer test below
    # floods stderr with "integer expression expected". Captured uncapped into
    # JSONL hook attachments, that produced 14-23 MB stderr blobs and
    # triggered the 2026-05-07 GUI freeze (Bug B / main-thread streaming stall).
    local changed_lines
    changed_lines=$(diff --unchanged-line-format='' --old-line-format='' --new-line-format='%dn ' "$snap_file" "$live_file" 2>/dev/null || true)

    if [ -z "$changed_lines" ]; then
        # diff found differences but no new lines — file got shorter.
        # Output a note and update snapshot.
        echo "[${label} updated — sections removed]"
        cp "$live_file" "$snap_file"
        return 0
    fi

    # Find which ## sections contain the changed lines.
    local changed_sections=""
    local current_section=""
    local line_num=0
    local line cl
    while IFS= read -r line; do
        line_num=$((line_num + 1))
        if [[ "$line" =~ ^##\  ]]; then
            current_section="$line"
        fi
        # Check if this line number is in our changed set.
        for cl in $changed_lines; do
            if [ "$line_num" -eq "$cl" ] && [ -n "$current_section" ]; then
                # Add to changed sections (dedup later).
                if [[ "$changed_sections" != *"$current_section"* ]]; then
                    changed_sections="${changed_sections}${current_section}"$'\n'
                fi
                break
            fi
        done
    done < "$live_file"

    # Output changed sections.
    if [ -n "$changed_sections" ]; then
        echo "[${label} update — changed sections:]"
        echo ""
        local section_header
        while IFS= read -r section_header; do
            [ -z "$section_header" ] && continue
            # Extract this section from current file (header to next ## or EOF).
            awk -v header="$section_header" '
                $0 == header { found=1 }
                found && /^## / && $0 != header { exit }
                found { print }
            ' "$live_file"
            echo ""
        done <<< "$changed_sections"
    fi

    # Update snapshot.
    cp "$live_file" "$snap_file"
    return 0
}

# v0.2.100 WP-17: the changed sections go through the shared injection cap
# (_lib/emit-context.sh vco_cap_context_stream). Claude Code shows the model
# only a file path + a 2 000-character preview of hook output past 10 000
# characters; this hook was over on 374 of 707 measured prompts. The cut ends
# with a marker naming the file to Read. A missing helper (broken install)
# injects uncapped rather than nothing. MUST MATCH diff-context-inject.ps1.
# shellcheck source=_lib/emit-context.sh disable=SC1091
[ -f "$(dirname "${BASH_SOURCE[0]}")/_lib/emit-context.sh" ] && . "$(dirname "${BASH_SOURCE[0]}")/_lib/emit-context.sh"
_diff_cap() {
    if command -v vco_cap_context_stream >/dev/null 2>&1; then
        vco_cap_context_stream "Read .claude/CONTEXT_STATE.md for the full changed sections."
    else
        cat
    fi
}

{
# 1. The shared CONTEXT_STATE.md rollup (the original, unchanged behaviour).
diff_context_section "$CONTEXT_FILE" "$SNAPSHOT_FILE" "Context"

# 2. Track C: the per-session CONTEXT_STATE file, IF it exists. A second
# invocation against the `_session_` baseline — gated entirely on file
# existence, so projects that never write a per-session file are unaffected.
if [ -f "$SESSION_CONTEXT_FILE" ]; then
    diff_context_section "$SESSION_CONTEXT_FILE" "$SESSION_SNAPSHOT_FILE" "Session context"
fi
} | _diff_cap

exit 0
