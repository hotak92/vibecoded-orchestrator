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
#      switch. Checked HERE, before any Python starts, under the rule of
#      vco_lib.telemetry_switch.resolve: three sources -- the process env's
#      VCT_TELEMETRY, its alias, and the VCT_TELEMETRY line of the
#      orchestrator's .env (install.py writes it; the launcher and
#      `vct-cli telemetry on|off` change it). Each says on (true/1/yes/on, any
#      case, blanks ignored), nothing (absent/empty/blank) or off (anything
#      else). An explicit OFF anywhere wins: on only when one source says on
#      and none says off. The child gets the resolved value; uploader._disabled()
#      checks it again.
#   2. Per-category consent in ~/.vibecoded/config.json (rl_data: the
#      launcher's upload toggle). Checked when an event is QUEUED -- only
#      events of a consented category are ever in the queue -- and again by
#      the uploader, which deletes a withdrawn category's events unsent.
#
# The launcher cannot see this process's environment: when it turns telemetry
# off while the .env turns it on, the hook records that in
# ~/.vibecoded/telemetry_upload.status (one line, `environment_off <variable>`)
# so the launcher can say "turned off by your shell environment"; in every
# other case the file is removed. No interpreter is started for it.
#
# Nearly free for everyone who did not opt in: switch 1 off -> exit 0 with no
# interpreter started; nothing pending (no ~/.vibecoded/telemetry.pending
# marker, which the queue touches on every enqueue and the uploader removes
# once the queue is empty) -> the same.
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

# Libs: stderr-cap is optional; resolve-vco-venv is required (missing -> the
# hook does nothing). MUST MATCH the .ps1's lib checks.
# shellcheck source=_lib/stderr-cap.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/stderr-cap.sh" ] && . "$SCRIPT_DIR/_lib/stderr-cap.sh"

# shellcheck source=_lib/resolve-vco-venv.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/resolve-vco-venv.sh" ] && . "$SCRIPT_DIR/_lib/resolve-vco-venv.sh"
command -v resolve_vco_orchestrator_script >/dev/null 2>&1 || exit 0

# One source's say, in TM_VOTE: on | off | "" (nothing). No subshell: this is
# the hot path. MUST MATCH Get-VcoTelemetryVote in the .ps1.
_tm_vote() {
    local v="${1//[[:space:]]/}"
    case "$v" in
        '') TM_VOTE= ;;
        [Tt][Rr][Uu][Ee]|1|[Yy][Ee][Ss]|[Oo][Nn]) TM_VOTE=on ;;
        *) TM_VOTE=off ;;
    esac
}

# The .env source: the LAST VCT_TELEMETRY assignment, an optional `export `
# prefix, blanks around the key, ONE matching pair of quotes stripped (the
# line rule of vco_lib.envfile.env_value). MUST MATCH the .ps1.
FILE_VALUE=
resolve_vco_orchestrator_script "$SCRIPT_DIR" ".env"
if [ -n "${VCO_ORCHESTRATOR_SCRIPT:-}" ]; then
    FILE_VALUE=$(grep -E '^[[:space:]]*(export [[:space:]]*)?VCT_TELEMETRY[[:space:]]*=' "$VCO_ORCHESTRATOR_SCRIPT" 2>/dev/null \
        | tail -n 1 | tr -d '\r' \
        | sed -E -e 's/^[[:space:]]*(export [[:space:]]*)?VCT_TELEMETRY[[:space:]]*=[[:space:]]*//' -e 's/[[:space:]]+$//')
    case "$FILE_VALUE" in
        \"*\"|\'*\') FILE_VALUE="${FILE_VALUE:1:${#FILE_VALUE}-2}" ;;
    esac
fi
_tm_vote "$FILE_VALUE"; FILE_VOTE=$TM_VOTE
_tm_vote "${VCT_TELEMETRY:-}"; ENV_VOTE=$TM_VOTE
_tm_vote "${VIBECODED_TELEMETRY:-}"; ALIAS_VOTE=$TM_VOTE

STATUS_FILE="$HOME/.vibecoded/telemetry_upload.status"
OFF_BY=
[ "$ENV_VOTE" = off ] && OFF_BY=VCT_TELEMETRY
[ -z "$OFF_BY" ] && [ "$ALIAS_VOTE" = off ] && OFF_BY=VIBECODED_TELEMETRY
if [ -n "$OFF_BY" ] && [ "$FILE_VOTE" = on ]; then
    [ -d "$HOME/.vibecoded" ] || mkdir -p "$HOME/.vibecoded" 2>/dev/null
    printf 'environment_off %s\n' "$OFF_BY" 2>/dev/null > "$STATUS_FILE"
elif [ -e "$STATUS_FILE" ]; then
    rm -f "$STATUS_FILE" 2>/dev/null
fi
if [ -n "$OFF_BY" ] || [ "$FILE_VOTE" = off ]; then
    exit 0
fi
case "$ENV_VOTE$ALIAS_VOTE$FILE_VOTE" in
    *on*) ;;
    *) exit 0 ;;
esac

# Nothing pending on this machine -> nothing to upload.
[ -f "$HOME/.vibecoded/telemetry.pending" ] || exit 0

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
# detached) -> nohup+disown -> plain background fallback. The child must
# never hold this hook's stdio, or the hook's caller waits for the upload:
# stdin/stdout/stderr are /dev/null (the snippet then writes the log), and
# every other inherited descriptor is closed first -- stderr-cap.sh's process
# substitution keeps a write end of the hook's original stderr open in this
# shell. Values are shell-quoted so a path with spaces survives the extra
# sh -c layer. The child gets the RESOLVED switch value and only the
# orchestrator root on PYTHONPATH.
_shq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
_spawn_detached() {
    (
        for _fd in /dev/fd/*; do
            _n="${_fd##*/}"
            case "$_n" in ''|*[!0-9]*) continue ;; esac
            [ "$_n" -gt 2 ] && eval "exec ${_n}>&-"
        done
        exec "$@"
    ) >/dev/null 2>&1 < /dev/null &
}
_UPLOAD_SNIP="VCT_TELEMETRY=true PYTHONPATH=$(_shq "$ORCH_ROOT") $(_shq "$VENV") -m VCThelpers.telemetry > $(_shq "$UPLOAD_LOG") 2>&1"
if command -v setsid >/dev/null 2>&1; then
    _spawn_detached setsid sh -c "$_UPLOAD_SNIP"
elif command -v nohup >/dev/null 2>&1; then
    _spawn_detached nohup sh -c "$_UPLOAD_SNIP"
    disown 2>/dev/null || true
else
    _spawn_detached sh -c "$_UPLOAD_SNIP"
fi

exit 0
