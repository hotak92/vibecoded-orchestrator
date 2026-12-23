#!/usr/bin/env bash
# Parity: kept in step with pre-compact-save.ps1 (its UTF-8 BOM serves Windows
# PowerShell 5.1 only; every behaviour must match the .ps1 sibling).
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# pre-compact-save.sh
# Fires BEFORE every context compaction (PreCompact event, matcher: "*" —
# v0.2.102 W6-D widened it from "auto": the vendor hooks doc gives PreCompact
# exactly two matcher values, manual and auto, and a manual /compact under
# matcher "auto" saved NOTHING, so the reinject hook replayed a stale
# snapshot after every manual compaction).
# Saves a snapshot of current working state to disk so compact-context-reinject.sh
# can restore it after compaction. Does NOT write to stdout (not added to context).
#
# v0.2.102 W6-K (owner 2026-10-11): the "Recently Changed Files (last 5 min)"
# section (which actually listed files newer than CONTEXT_STATE.md — a
# mislabelled heuristic) is replaced by "the last N modified files since the
# last compaction (or the chat's start when none)": the boundary comes from
# existing state (.claude/context/last-compact-marker, else the transcript's
# first-entry timestamp), files are listed newest-first, and N is the
# VCO_SNAPSHOT_FILELIST_N knob (default 30). The precompact_prune.py
# invocation was REMOVED the same round (owner-approved removal) — the
# script no longer ships and the bundle update orphan-deletes the installed
# copy; compact-context-reinject no longer emits a pruned-summary section.

. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"

# Project root: the ONE shell rule (_lib/project-root.sh, must match
# vco_lib/project_root.py): CLAUDE_PROJECT_DIR, else the nearest marked VCO
# project above the cwd. None -> every write below (snapshot, marker, force-flush flag) is skipped.
# shellcheck source=_lib/project-root.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/project-root.sh"
PROJECT_DIR="$(vco_project_root)" || PROJECT_DIR=""
if [ -z "$PROJECT_DIR" ]; then
    echo "pre-compact-save: no VCO project encloses $PWD; snapshot not saved" >&2
    exit 0
fi
SNAPSHOT_FILE="$PROJECT_DIR/.claude/context/pre-compact-snapshot.md"

mkdir -p "$PROJECT_DIR/.claude/context"

# Read stdin once, up front: the file list below needs transcript_path (for
# the chat-start boundary) from the SAME payload the later steps parse. The
# hook contract delivers the full payload (including session_id and
# transcript_path) via stdin JSON; CLAUDE_* env vars are NOT populated by
# Claude Code.
HOOK_STDIN=$(cat 2>/dev/null || echo "{}")
[ -z "$HOOK_STDIN" ] && HOOK_STDIN="{}"

# Resolve python interpreter portably via the shared helper (Windows ships
# python.exe / py.exe, not python3 — see audit finding F6, 2026-04-30).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib/find-python.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/find-python.sh" ] && . "$SCRIPT_DIR/_lib/find-python.sh"
# shellcheck source=_lib/resolve-vco-venv.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/resolve-vco-venv.sh" ] && . "$SCRIPT_DIR/_lib/resolve-vco-venv.sh"
if command -v resolve_vco_venv_python >/dev/null 2>&1; then
    resolve_vco_venv_python "$SCRIPT_DIR" || true
fi

# v0.2.102 W6-C2: a SUBAGENT's compaction must not touch the MAIN chat's
# snapshot or its last-compact marker. Whether PreCompact fires for a
# subagent's auto-compaction is UNVERIFIED (census, probe 2026-10-13); if it
# does, its payload carries agent_id like every other subagent event, and
# the snapshot below (re-injected by the main chat's SessionStart(compact),
# which never fires for a subagent) would overwrite the parent's with no
# reader for it. So: agent_id present -> nothing to save. Correct whether or
# not the harness fires the event. MUST MATCH pre-compact-save.ps1.
if [ -n "${PY:-}" ] && printf '%s' "$HOOK_STDIN" | "$PY" -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
except Exception:
    sys.exit(1)
sys.exit(0 if isinstance(d, dict) and d.get("agent_id") else 1)
' 2>/dev/null; then
    exit 0
fi

{
    echo "# Pre-Compaction Snapshot"
    echo "Saved: $(date -Iseconds)"
    echo ""

    echo "## Modified Files (git status, top 30)"
    git -C "$PROJECT_DIR" status --short 2>/dev/null | head -30 || true
    echo ""

    echo "## Recently Modified Files (newest first, since the last compaction)"
    # The ONE listing (v0.2.113): vco_lib/recent_files.py decides the boundary
    # (.claude/context/last-compact-marker, else the chat's start), the count
    # (VCO_SNAPSHOT_FILELIST_N) and which directories are never entered.
    # Without the VCO venv, or when it fails, say so: a heading that promised a
    # file list must not stand over an empty section. MUST MATCH the .ps1.
    _LIST_WHY=""
    if [ -z "${VCO_VENV_PYTHON:-}" ]; then
        _LIST_WHY="no Python interpreter resolved for vco_lib"
    elif ! printf '%s' "$HOOK_STDIN" | "$VCO_VENV_PYTHON" -m vco_lib.recent_files \
            --project "$PROJECT_DIR" 2>/dev/null; then
        _LIST_WHY="vco_lib.recent_files failed"
    fi
    if [ -n "$_LIST_WHY" ]; then
        echo "(file list unavailable: $_LIST_WHY; the git status above is unaffected)"
        echo "pre-compact-save: $_LIST_WHY; the Recently Modified Files listing was skipped" >&2
    fi
    echo ""
} > "$SNAPSHOT_FILE"

# Update the last-compact marker (plain epoch seconds) — written BEFORE the
# next invocation's file list reads it, i.e. exactly after this compact.
MARKER="$PROJECT_DIR/.claude/context/last-compact-marker"
date +%s > "$MARKER" 2>/dev/null || true

# Set compact flag for diff-context-inject.sh to reset its baseline.
# session_id from stdin JSON is the canonical per-conversation key — see
# diff-context-inject.sh for the same pattern. Falls back to "default"
# only if the payload is malformed.
if [ -n "${PY:-}" ]; then
    SESSION_ID=$(echo "$HOOK_STDIN" | "$PY" -c "
import json, sys
try:
    print(json.loads(sys.stdin.read()).get('session_id', ''))
except Exception:
    print('')
" 2>/dev/null || echo "")
else
    SESSION_ID=""
fi
[ -z "$SESSION_ID" ] && SESSION_ID="default"
# Project-local .claude/state/ — see diff-context-inject.sh for the
# rationale (resume-across-reboot, $TMPDIR wipe immunity). Filename is
# `ctx_compact_flag_*` to namespace within the shared dir and to stay
# in lockstep with diff-context-inject.sh's reader.
SNAPSHOT_DIR="$PROJECT_DIR/.claude/state"
mkdir -p "$SNAPSHOT_DIR"
touch "$SNAPSHOT_DIR/ctx_compact_flag_${SESSION_ID}"

# V52-N (2026-06-09): signal running RL citation monitors to flush their
# accumulated answer window before the context goes away. The MCP's
# _rl_answer_monitor polls every 2 s for this sentinel and, when present,
# fires with whatever's accumulated regardless of the natural 25k-token
# threshold. Without this, every PreCompact event silently drops in-flight
# citation events (the transcript-window-based extractor can't recover
# from a compacted-away mid-answer state).
SENTINEL="$PROJECT_DIR/.claude/state/rl_monitors_force_flush.flag"
mkdir -p "$(dirname "$SENTINEL")"
# Unix epoch seconds, UTC (`date +%s` is UTC everywhere) — must match the .ps1
# sibling, which uses DateTimeOffset because PS 5.1 `Get-Date -UFormat %s` is local time.
date +%s > "$SENTINEL"
