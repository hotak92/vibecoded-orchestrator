#!/usr/bin/env bash
# Parity: kept in step with session-stop-telemetry-upload.ps1 (its
# PowerShell-only detached spawn, Start-VcoDetachedProcess, is the Windows twin
# of the setsid / nohup detach below; every other behaviour must match the .ps1
# sibling).
# Stop-hook telemetry upload (v0.2.111)
# Fires at turn-end (Stop). When the user opted in, uploads the consented
# telemetry events queued in ~/.vibecoded/telemetry.db to the /telemetry
# edge function, by spawning `python -m VCThelpers.telemetry` DETACHED (the
# one-shot VCThelpers/telemetry/uploader.py::main).
#
# Two switches, both required (defence in depth; docs/TELEMETRY.md):
#   1. VCT_TELEMETRY (alias VIBECODED_TELEMETRY) -- the telemetry master
#      switch. Checked HERE, before any Python starts: the process env wins
#      (an explicit value, on or off), else the VCT_TELEMETRY line of the
#      orchestrator's .env, which install.py writes and the launcher /
#      `vct-cli telemetry on|off` change (vco_lib.telemetry_switch). Only true/1/yes/on
#      (any case) is on -- the same rule as uploader._disabled(), which
#      checks it again: the resolved value is handed to the child.
#   2. Per-category consent in ~/.vibecoded/config.json (rl_data: the
#      launcher's upload toggle). Checked when an event is QUEUED -- only
#      events of a consented category are ever in the queue -- and again by
#      the uploader, which deletes a withdrawn category's events unsent.
#
# Nearly free for everyone who did not opt in: switch 1 off -> exit 0 with no
# interpreter started; no queue file -> the same.
#
# Constraints:
#   - Always exit 0; never blocks or delays the turn end. The upload runs
#     detached: no new batch after 60 s, worst case ~2.5 min including one
#     batch's bounded retries (uploader.MAX_RUN_SECONDS), single-flight via
#     ~/.vibecoded/telemetry_upload.lock. Failed events stay queued for the
#     next Stop; no retries here.
#   - Runs via the VCO venv (resolve-vco-venv.sh) with PYTHONPATH set to the
#     orchestrator root, where VCThelpers ships (it is not in the wheel).
#   - Its output goes to .claude/logs/telemetry_upload.log (overwritten each
#     run, so bounded).

# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${CLAUDE_PROJECT_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"

# shellcheck source=_lib/stderr-cap.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/stderr-cap.sh" ] && . "$SCRIPT_DIR/_lib/stderr-cap.sh"

# shellcheck source=_lib/resolve-vco-venv.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/resolve-vco-venv.sh" ] && . "$SCRIPT_DIR/_lib/resolve-vco-venv.sh"
command -v resolve_vco_orchestrator_script >/dev/null 2>&1 || exit 0

# Switch 1: the process env first (VCT_TELEMETRY, else the alias -- an empty
# value counts as unset, as in uploader._disabled()) ...
TELEMETRY="${VCT_TELEMETRY:-${VIBECODED_TELEMETRY:-}}"
if [ -z "$TELEMETRY" ]; then
    # ... else the orchestrator's .env. The rule is the resolver's,
    # `vco_lib.telemetry_switch.resolve` (its line rule
    # `vco_lib.envfile.env_value(..., last_wins=True)`): an optional `export `
    # prefix, blanks around the key, LAST match wins, one matching pair of
    # quotes stripped. Locked to it, and to the .ps1, by the shared case table
    # tests/fixtures/telemetry_master_switch_cases.json.
    # MUST MATCH session-stop-telemetry-upload.ps1.
    resolve_vco_orchestrator_script "$SCRIPT_DIR" ".env"
    if [ -n "${VCO_ORCHESTRATOR_SCRIPT:-}" ]; then
        TELEMETRY=$(grep -E '^[[:space:]]*(export [[:space:]]*)?VCT_TELEMETRY[[:space:]]*=' "$VCO_ORCHESTRATOR_SCRIPT" 2>/dev/null \
            | tail -n 1 | tr -d '\r' \
            | sed -E -e 's/^[[:space:]]*(export [[:space:]]*)?VCT_TELEMETRY[[:space:]]*=[[:space:]]*//' -e 's/[[:space:]]+$//')
        # ONE matching pair of quotes, never a second one inside it.
        case "$TELEMETRY" in
            \"*\"|\'*\') TELEMETRY="${TELEMETRY:1:${#TELEMETRY}-2}" ;;
        esac
    fi
fi
TELEMETRY=$(printf '%s' "$TELEMETRY" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
case "$TELEMETRY" in
    true|1|yes|on) ;;
    *) exit 0 ;;
esac

# Nothing was ever queued on this machine -> nothing to upload.
[ -f "$HOME/.vibecoded/telemetry.db" ] || exit 0

UPLOAD_LOG="$PROJECT_ROOT/.claude/logs/telemetry_upload.log"
mkdir -p "$PROJECT_ROOT/.claude/logs" 2>/dev/null || UPLOAD_LOG="/dev/null"

# The uploader ships only in the orchestrator root; locate it there (the same
# roots as the venv). A missing piece of the install is logged, not silent.
resolve_vco_orchestrator_script "$SCRIPT_DIR" "VCThelpers/telemetry/__main__.py"
UPLOADER="${VCO_ORCHESTRATOR_SCRIPT:-}"
resolve_vco_venv_python "$SCRIPT_DIR"
VENV="${VCO_VENV_PYTHON:-}"
if [ -z "$UPLOADER" ] || [ ! -f "$UPLOADER" ] || [ -z "$VENV" ] || [ ! -x "$VENV" ]; then
    printf 'session-stop-telemetry-upload: telemetry upload skipped: %s not found\n' \
        "$([ -z "$VENV" ] && echo "the VCO venv" || echo "VCThelpers/telemetry in the orchestrator root")" \
        > "$UPLOAD_LOG" 2>/dev/null
    exit 0
fi
ORCH_ROOT="${UPLOADER%/VCThelpers/telemetry/__main__.py}"

# DETACH (mirrors stop-drain-citations.sh): setsid (new session, fully
# detached) -> nohup+disown -> in-process `( ... ) &` fallback. Values are
# shell-quoted so a path with spaces survives the extra sh -c layer. The child
# gets the RESOLVED switch value and only the orchestrator root on PYTHONPATH.
_shq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
_UPLOAD_SNIP="VCT_TELEMETRY=$(_shq "$TELEMETRY") PYTHONPATH=$(_shq "$ORCH_ROOT") $(_shq "$VENV") -m VCThelpers.telemetry > $(_shq "$UPLOAD_LOG") 2>&1"
if command -v setsid >/dev/null 2>&1; then
    setsid sh -c "$_UPLOAD_SNIP" >/dev/null 2>&1 < /dev/null &
elif command -v nohup >/dev/null 2>&1; then
    nohup sh -c "$_UPLOAD_SNIP" >/dev/null 2>&1 < /dev/null &
    disown 2>/dev/null || true
else
    ( sh -c "$_UPLOAD_SNIP" ) >/dev/null 2>&1 < /dev/null &
fi

exit 0
