#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
#
# merged-worktree-reminder.sh — SessionStart (startup) hook: remind the
# assistant about git worktrees whose work is already merged but that still
# sit on disk (v0.2.114). MUST MATCH merged-worktree-reminder.ps1.
#
# The decision lives in ONE place, vco_lib/merged_worktrees.py; this wrapper
# only scrubs the environment, finds the project root and the interpreter and
# hands the module's text to the model as additionalContext. It NEVER deletes
# anything, never uses the network, prints nothing when there is nothing to
# say, and always exits 0.

# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib/stderr-cap.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/stderr-cap.sh" ] && . "$SCRIPT_DIR/_lib/stderr-cap.sh"
# shellcheck source=_lib/find-python.sh disable=SC1091
. "$SCRIPT_DIR/_lib/find-python.sh" 2>/dev/null || true
[ -n "${PY:-}" ] || exit 0
# Project root: the ONE shell rule (_lib/project-root.sh).
# shellcheck source=_lib/project-root.sh disable=SC1091
. "$SCRIPT_DIR/_lib/project-root.sh" 2>/dev/null || exit 0
PROJECT_ROOT="$(vco_project_root)" || PROJECT_ROOT=""
[ -n "$PROJECT_ROOT" ] || exit 0

HOOK_STDIN="$(cat 2>/dev/null || true)"
PARSED="$(printf '%s' "$HOOK_STDIN" | "$PY" -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
except Exception:
    sys.exit(0)
if not isinstance(d, dict):
    sys.exit(0)
for k in ("hook_event_name", "source", "cwd"):
    v = d.get(k)
    sys.stdout.write((v if isinstance(v, str) else "").replace("\n", " ") + "\n")
' 2>/dev/null || true)"
EVENT="$(printf '%s\n' "$PARSED" | sed -n '1p')"
SOURCE="$(printf '%s\n' "$PARSED" | sed -n '2p')"
SESSION_CWD="$(printf '%s\n' "$PARSED" | sed -n '3p')"
if [ -n "$EVENT" ] && [ "$EVENT" != "SessionStart" ]; then exit 0; fi
if [ -n "$SOURCE" ] && [ "$SOURCE" != "startup" ]; then exit 0; fi

ARGS=(report --project "$PROJECT_ROOT")
[ -n "$SESSION_CWD" ] && ARGS+=(--cwd "$SESSION_CWD")
REMINDER="$("$PY" -m vco_lib.merged_worktrees "${ARGS[@]}" 2>/dev/null || true)"
[ -n "$REMINDER" ] || exit 0

# shellcheck source=_lib/emit-context.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/emit-context.sh" ] && . "$SCRIPT_DIR/_lib/emit-context.sh"
command -v emit_additional_context >/dev/null 2>&1 && \
    emit_additional_context "$REMINDER" "SessionStart"
exit 0
