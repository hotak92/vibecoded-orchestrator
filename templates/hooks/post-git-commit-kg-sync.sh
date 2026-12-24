#!/usr/bin/env bash
# Parity: kept in step with post-git-commit-kg-sync.ps1 (its UTF-8 BOM serves Windows
# PowerShell 5.1 only; every behaviour must match the .ps1 sibling).
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0

# VCO-CENTRALIZED-KG: spawns a background `claude` CLI subprocess (PR #171 / 0.1.7).
#   The reviewer invokes the weaviate-kg MCP tools (hybrid_search,
#   store_knowledge_node) — those go through claude_mcp_servers/weaviate_mcp/
#   server.py which is access-aware via VCT_KG_ACCESS_LIST. Hybrid_search
#   reads from self+shared+peers; store_knowledge_node writes to the
#   project's own collection (writes are not multi-source). This hook
#   itself does NOT query Weaviate. Env propagation: nohup/Start-Process
#   inherits the current process env, so VCT_KG_ACCESS_LIST flows into
#   the spawned `claude` process and from there into the MCP server.

# Post-git-commit hook: spawn the background KG reviewer for the commit.
#
# Triggered by PostToolUse on Bash(git commit *) — only fires on successful
# commits. Non-blocking: the reviewer runs detached.
#
# v0.2.103 (owner rulings 2026-10-15): this is a THIN wrapper. Everything
# else lives in ONE home, .claude/scripts/kg_reviewer_backend.py `run`
# (with vco_lib.kg_reviewer_prompt / _model / _guard): the commit capture
# and research-first prompt, the model choice (one machine-wide setting,
# default Sonnet; non-flash gateway fallback or skip), the knowledge/-only
# tool scope, the post-run validator that reverts forbidden edits, the
# isolated `kg-sync: <hash> <subject>` commit of the reviewer's own files,
# and the recursion guard (a `kg-sync:` commit is never reviewed).
#
# Which commit was made, and in which repository (the project's own or one
# inside its folder), is that script's `commits` answer too
# (vco_lib.kg_reviewer_commit, debounce included): this hook never reads HEAD
# of the project folder, which says nothing about a commit made elsewhere.

# Don't run for orchestrator agent subprocesses
. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"

[ -n "$CLAUDE_CODE_DISABLE_AUTO_MEMORY" ] && exit 0

set -euo pipefail

# No `claude`-on-PATH check here (v0.2.103 R7 F6): whether a reviewer can
# run is the backend's decision, in ONE home. Without the CLI its chain
# logs every claude rung as unavailable and can still reach the
# consent-gated OpenAI rung; an early silent exit here made that rung dead
# and left no log line or ledger row.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The project root is the VCO PROJECT folder (the one that owns .claude/),
# resolved by the ONE hook rule (_lib/project-root.sh, mirror of
# vco_lib.project_root): CLAUDE_PROJECT_DIR, else the nearest folder with
# .claude/settings.json or .claude/env. It is NOT `git rev-parse
# --show-toplevel`: a project may live inside a parent repo (the add flow's
# "use the existing repo" layout), where the toplevel is the PARENT and has
# no .claude/ (v0.2.103 final review M-1). Git commands below run inside the
# project folder, so git itself still finds the enclosing repo. Only a
# folder with no VCO marker at all (never an installed project: the hook is
# registered in its .claude/settings.json) falls back to the repo toplevel,
# then the cwd - the pre-v0.2.103 behaviour.
# shellcheck source=_lib/project-root.sh disable=SC1091
. "$SCRIPT_DIR/_lib/project-root.sh"
# The ONE JSON escaper for the kg-commit-reviews.jsonl row written below
# (v0.2.111 replaced this hook's private `\`/`"` sed chain, which wrote a tab
# or another control character of a commit subject raw). MUST MATCH the .ps1
# sibling, which builds its row with _lib/json-escape.ps1.
# shellcheck source=_lib/json-escape.sh disable=SC1091
. "$SCRIPT_DIR/_lib/json-escape.sh"
PROJECT_ROOT="$(vco_project_root "$PWD" || true)"
if [ -z "$PROJECT_ROOT" ]; then
    PROJECT_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
fi
LOG_DIR="$PROJECT_ROOT/.claude/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/kg-commit-review.log"
HOOK_CWD="$PWD"

# Read hook input from stdin
INPUT=$(cat)

# Check if the commit actually succeeded (look for commit hash in output)
TOOL_RESPONSE=$(echo "$INPUT" | jq -r '.tool_response // ""' 2>/dev/null)
if echo "$TOOL_RESPONSE" | grep -qE '(nothing to commit|no changes added|error:|fatal:)'; then
    exit 0
fi

# v0.2.105 L-KGREV: the session that triggered this review, so the reviewer
# can file its "N files left uncommitted" alert for THIS chat (the shipped
# agent-alerts-deliver hook then shows it on the next prompt / tool call).
# Absent -> no --session-id at all: the session-start / compaction re-inject
# line is then the channel. MUST MATCH the .ps1 sibling.
HOOK_SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // ""' 2>/dev/null)

cd "$PROJECT_ROOT"
REVIEWER_CHAIN="$PROJECT_ROOT/.claude/scripts/kg_reviewer_backend.py"
# shellcheck source=_lib/find-python.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/find-python.sh" ] && . "$SCRIPT_DIR/_lib/find-python.sh"
# Loud-fail rule: a missing python or a missing shipped reviewer script is a
# BROKEN install. It is named on stderr, in kg-commit-review.log and in this
# commit's kg-commit-reviews.jsonl row (`broken_install`) — this hook runs
# async, so the log/ledger lines are the ones a user can find. v0.2.103: the
# commit is then NOT reviewed. The guard that keeps the reviewer inside
# knowledge/ and reverts forbidden edits is Python, so an unguarded spawn
# would bypass the very boundaries the owner requires; the pre-v0.2.103
# direct `claude` spawn (and its turn-budget mirror) is retired for that
# reason, superseded by the guarded run.
BROKEN_INSTALL=""
if [ -z "${PY:-}" ]; then
    if [ -f "$SCRIPT_DIR/_lib/find-python.sh" ]; then
        BROKEN_INSTALL="no Python interpreter found (_lib/find-python.sh resolved none)"
    else
        BROKEN_INSTALL="$SCRIPT_DIR/_lib/find-python.sh is missing, so no Python interpreter was resolved"
    fi
fi
if [ ! -f "$REVIEWER_CHAIN" ]; then
    BROKEN_INSTALL="${BROKEN_INSTALL:+$BROKEN_INSTALL; }$REVIEWER_CHAIN is missing"
fi

COMMIT_REPO=""
COMMIT_SHA=""
COMMIT_HASH=""
COMMIT_MSG=""
if [ -z "$BROKEN_INSTALL" ]; then
    # One line, fields separated by 0x1f: repo, full sha, short sha, subject.
    COMMIT_RC=0
    COMMIT_LINE=$(printf '%s' "$INPUT" | "$PY" "$REVIEWER_CHAIN" commits \
        --project-root "$PROJECT_ROOT" --log "$LOG_FILE" --cwd "$HOOK_CWD" \
        2>>"$LOG_FILE") || COMMIT_RC=$?
    if [ "$COMMIT_RC" -ne 0 ]; then
        BROKEN_INSTALL="$REVIEWER_CHAIN could not say which commit was made (exit $COMMIT_RC; its error is in $LOG_FILE)"
    elif [ -z "$COMMIT_LINE" ]; then
        exit 0  # already reviewed, or not reviewable (said so in the log)
    else
        IFS=$'\x1f' read -r COMMIT_REPO COMMIT_SHA COMMIT_HASH COMMIT_MSG <<<"$COMMIT_LINE"
    fi
fi
if [ -n "$BROKEN_INSTALL" ]; then
    # Nothing can say which commit it was: name the project's own HEAD.
    COMMIT_HASH=$(git rev-parse --verify --short HEAD 2>/dev/null || true)
    COMMIT_MSG=$(git log -1 --format="%s" 2>/dev/null || true)
fi

REVIEWER_PID=null
if [ -n "$BROKEN_INSTALL" ]; then
    BROKEN_LINE="post-git-commit-kg-sync: broken install: $BROKEN_INSTALL - the KG reviewer did NOT review this commit (its guarded run needs both); repair it with the project's bundle update (launcher: project Settings -> Update bundle)"
    printf '%s\n' "$BROKEN_LINE" >&2
    printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BROKEN_LINE" \
        >> "$LOG_FILE" 2>/dev/null || true
else
    # No --max-turns / --model here: each is ONE knob owned by the chain
    # (VCO_KG_REVIEW_MAX_TURNS; VCO_KG_REVIEW_MODEL / launcher Preferences).
    SESSION_ARGS=()
    if [ -n "$HOOK_SESSION_ID" ]; then SESSION_ARGS=(--session-id "$HOOK_SESSION_ID"); fi
    REPO_ARGS=()
    if [ -n "$COMMIT_REPO" ]; then REPO_ARGS=(--repo "$COMMIT_REPO"); fi
    nohup "$PY" "$REVIEWER_CHAIN" run \
        --project-root "$PROJECT_ROOT" \
        --commit "$COMMIT_SHA" \
        --log "$LOG_FILE" \
        ${REPO_ARGS[@]+"${REPO_ARGS[@]}"} \
        ${SESSION_ARGS[@]+"${SESSION_ARGS[@]}"} \
        >> "$LOG_FILE" 2>&1 &
    REVIEWER_PID=$!
fi

# Log the event. Every string value goes through vco_json_escape (paths may
# carry `\` or `"`; a subject may carry a tab); no python here. A commit that
# could not be named gets no row.
[ -n "$COMMIT_HASH" ] || exit 0
REPO_FIELD=""
if [ -n "$COMMIT_REPO" ]; then
    REPO_FIELD=",\"repo\":\"$(vco_json_escape "$COMMIT_REPO")\""
fi
BROKEN_FIELD=""
if [ -n "$BROKEN_INSTALL" ]; then
    BROKEN_FIELD=",\"broken_install\":\"$(vco_json_escape "$BROKEN_INSTALL")\""
fi
echo "{\"timestamp\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"commit\":\"${COMMIT_HASH}\",\"message\":\"$(vco_json_escape "$COMMIT_MSG")\"${REPO_FIELD},\"pid\":${REVIEWER_PID}${BROKEN_FIELD}}" \
    >> "$LOG_DIR/kg-commit-reviews.jsonl" 2>/dev/null || true

# No stdout: PostToolUse plain stdout is dropped per the v2.1.x
# contract, AND this hook runs `async: true` (fire-and-forget). Any
# emit here would be doubly discarded — leave it silent so future
# audits do not flag it as a candidate for envelope routing.
