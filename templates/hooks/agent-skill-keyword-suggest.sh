#!/usr/bin/env bash
# agent-skill-keyword-suggest.sh — UserPromptSubmit hook that scans the user
# prompt for keywords declared in agents'/skills' `keywords:` frontmatter
# and injects a short suggestion as additionalContext.
#
# Filesystem contract: the hook globs `.claude/agents/*.md`,
# `.claude/skills/*/SKILL.md`, and — on main-loop invocations, which do not
# pass --skills-only — `.claude/workflows/*.mjs|*.js`. That is the entire
# source of truth. The
# launcher's "disable agent/skill" toggle moves the file to a SIBLING
# `.claude/agents.disabled/` / `.claude/skills.disabled/` directory, so
# disabled files naturally fall outside this glob — no DB lookup needed.
#
# Always exits 0 (never blocks a prompt). Silent when no keyword matches.

# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# v0.2.110: name this hook in <metrics dir>/hook_timing.jsonl when it runs
# slow or the harness kills it (_lib/hook-timing.sh; 10 = this hook's
# registered timeout in seconds -- MUST MATCH both settings templates).
{ . "${BASH_SOURCE[0]%/*}/_lib/hook-timing.sh" && vco_hook_timing_begin agent-skill-keyword-suggest 10; } 2>/dev/null || true

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Stderr cap so a buggy iteration cannot reproduce the 2026-05-07 GUI freeze.
if [ -f "$SCRIPT_DIR/_lib/stderr-cap.sh" ]; then
    # shellcheck source=_lib/stderr-cap.sh disable=SC1091
    . "$SCRIPT_DIR/_lib/stderr-cap.sh"
fi

# Resolve a Python interpreter portably — bare `python3` is missing on
# Windows (only `python.exe` / `py` exist).
if [ -f "$SCRIPT_DIR/_lib/find-python.sh" ]; then
    # shellcheck source=_lib/find-python.sh disable=SC1091
    . "$SCRIPT_DIR/_lib/find-python.sh"
    HAVE_FIND_PY=1
fi
# Hardening (Wave-1 integration review): if _lib/find-python.sh is missing
# (partial install, manual hook copy without the _lib/ siblings) $PY stays
# unset and the hook would silently no-op even when `python3` is on PATH.
# Fall back to a direct `command -v` probe so we degrade gracefully. Only then:
# when the lib ran and found nothing, what is left on PATH is the Microsoft
# Store stub it rejected.
if [ -z "${PY:-}" ] && [ -z "${HAVE_FIND_PY:-}" ]; then
    PY="$(command -v python3 2>/dev/null || command -v python 2>/dev/null || command -v py 2>/dev/null || true)"
fi
[ -z "${PY:-}" ] && exit 0  # No Python interpreter found anywhere → silent no-op.

# emit-context.sh is preferred (handles 10 KB cap + whitespace gate +
# JSON envelope shape). If missing, we still emit a bare JSON envelope
# inline rather than failing.
if [ -f "$SCRIPT_DIR/_lib/emit-context.sh" ]; then
    # shellcheck source=_lib/emit-context.sh disable=SC1091
    . "$SCRIPT_DIR/_lib/emit-context.sh"
fi

# Project root resolution: CLAUDE_PROJECT_DIR is the canonical signal at
# hook fire time; fall back to PWD for ad-hoc invocations.
# Project root: the ONE shell rule (_lib/project-root.sh, must match
# vco_lib/project_root.py): CLAUDE_PROJECT_DIR, else the nearest marked VCO
# project above the cwd. None -> nothing to do (no state is written).
# shellcheck source=_lib/project-root.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/project-root.sh"
PROJECT_ROOT="$(vco_project_root)" || PROJECT_ROOT=""
[ -n "$PROJECT_ROOT" ] || exit 0

# Locate the matcher. Per the install-bundle layout, hooks live at
# `<project>/.claude/hooks/` and scripts at `<project>/.claude/scripts/`,
# so the matcher is two directories up + scripts/<name>.
MATCHER="$SCRIPT_DIR/../scripts/agent-skill-keyword-match.py"
if [ ! -f "$MATCHER" ]; then
    # Fallback: templates layout (only relevant when running uninstalled
    # against the orchestrator clone for testing).
    if [ -f "$SCRIPT_DIR/../../templates/scripts/agent-skill-keyword-match.py" ]; then
        MATCHER="$SCRIPT_DIR/../../templates/scripts/agent-skill-keyword-match.py"
    else
        exit 0  # Matcher missing → silent no-op.
    fi
fi

# Hook input contract (v2.1.x): JSON payload on stdin. We need the `prompt`
# field. v0.2.29: also extract `session_id` so the matcher can dedup
# already-suggested items across prompts in the same session.
HOOK_STDIN=$(cat 2>/dev/null || echo "")
[ -z "$HOOK_STDIN" ] && exit 0

# v0.2.102 W6-C1 (F14): a background subagent's completion arrives in the
# parent as a SYNTHETIC UserPromptSubmit whose prompt starts with the
# literal "<task-notification>" tag — it is a harness delivery, not user
# prose, and keyword suggestions drawn from the subagent's report body are
# noise. Skip it BEFORE the Python parse below (the pattern probe needs no
# interpreter), exactly like inject_intent.prompt_query does for the
# prompt-time KG retrieval. MUST MATCH the .ps1 sibling and that Python home.
if printf '%s' "$HOOK_STDIN" | grep -Eq '"prompt"[[:space:]]*:[[:space:]]*"<task-notification>'; then
    exit 0
fi

PROMPT_AND_SID=$(printf '%s' "$HOOK_STDIN" | "$PY" -c "
import json, sys
try:
    d = json.loads(sys.stdin.read())
    p = d.get('prompt', '')
    s = d.get('session_id', '') or ''
    # Emit two lines: session_id, then the prompt body. Empty session_id
    # is fine (matcher dedup just no-ops in that case).
    sys.stdout.write(str(s) + '\n')
    if p:
        sys.stdout.write(str(p))
except Exception:
    pass
" 2>/dev/null || printf '\n')

SESSION_ID="$(printf '%s' "$PROMPT_AND_SID" | head -n 1)"
PROMPT="$(printf '%s' "$PROMPT_AND_SID" | tail -n +2)"

[ -z "$PROMPT" ] && exit 0

# Run the matcher. It is pure-stdlib, always exits 0, prints either an
# empty string (no matches) or 1-2 short lines. v0.2.29: pass session_id
# so the matcher can dedup already-suggested items across prompts in
# the same session. Empty session_id → dedup disabled (back-compat).
MSG=$(printf '%s' "$PROMPT" | CLAUDE_PROJECT_DIR="$PROJECT_ROOT" "$PY" "$MATCHER" --session-id "$SESSION_ID" 2>/dev/null || printf '')

[ -z "$MSG" ] && exit 0

# Whitespace-only guard happens inside emit_additional_context too, but
# checking here avoids the subprocess for the common no-match case.
case "$MSG" in
    *[![:space:]]*) ;;
    *) exit 0 ;;
esac

if command -v emit_additional_context >/dev/null 2>&1; then
    emit_additional_context "$MSG" "UserPromptSubmit"
else
    # Inline fallback: emit a minimal JSON envelope so the suggestion still
    # reaches the LLM even when the helper is absent.
    "$PY" -c "
import json, sys
print(json.dumps({
    'hookSpecificOutput': {
        'hookEventName': 'UserPromptSubmit',
        'additionalContext': sys.stdin.read(),
    }
}))
" <<< "$MSG" 2>/dev/null || true
fi

exit 0
