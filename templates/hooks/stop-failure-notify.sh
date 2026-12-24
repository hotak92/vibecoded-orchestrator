#!/usr/bin/env bash
# Parity-touch 2026-11-11 (v0.2.106): the .ps1 sibling now runs its embedded Python body through _lib/run-python-program.ps1 (Windows PowerShell 5.1 drops embedded double quotes from `python -c` arguments — SyntaxError on every run); no .sh-side behaviour change.
# Parity: kept in step with stop-failure-notify.ps1 (its UTF-8 BOM serves Windows
# PowerShell 5.1 only; every behaviour must match the .ps1 sibling).
# Scrub sensitive env vars before any subprocess spawning
# Canonical list: _lib/scrub-env.sh; the inline unset is the fallback for a missing lib.
{ . "${BASH_SOURCE[0]%/*}/_lib/scrub-env.sh" && vct_scrub_secret_env; } 2>/dev/null ||
unset SUPABASE_KEY SUPABASE_URL GITHUB_TOKEN GH_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID TELEGRAM_BOT_TOKEN POSTGRES_PASSWORD VERCEL_TOKEN CLAUDE_API_KEY 2>/dev/null
[ -n "${VCT_DISABLE_HOOKS:-}" ] && exit 0
# stop-failure-notify.sh
# Fires on StopFailure event — when a turn ends due to API error (rate limit, auth failure, etc).
# Sends urgent desktop notification and logs the failure.
#
# Payload available via stdin (Claude Code, measured):
#   {"session_id":"...", "error":"rate_limit", "error_details":"...",
#    "last_assistant_message":"API Error: ...", "agent_type":"...", ...}
# (older clients sent "error": {"type":"...", "message":"..."}; both parse)
#
# v0.2.96 WP-8 (register issue 14 — the 2026-09-20 304-toast storm):
#   * dedup — at most ONE desktop notification per 5 minutes per
#     (project, error class). Events inside the window are counted and the
#     next notification after the window carries "(N suppressed)". The
#     LEDGER line is still written for EVERY event — suppression is of the
#     toast, not the record.
#   * hardened extraction — payloads that lack the expected shape log a
#     TRUNCATED raw payload (<=500 chars) instead of "unknown: No details".
#   * individual kill switch — VCO_STOP_FAILURE_NOTIFY=0 suppresses the
#     desktop notification only (the ledger keeps recording); distinct from
#     VCT_DISABLE_HOOKS, which exits before any work.
#
# v0.2.100 WP-17: the ledger promise above is now true on EVERY path, not just
# the happy one. The real payload's string `error` + `last_assistant_message`
# are parsed (F1); a core that cannot run (no Python, or it crashed) no longer
# drops the event — the shell writes a pure-ASCII fallback line itself; and a
# line that cannot be written at all is reported on stderr, never swallowed.

. "$(dirname "${BASH_SOURCE[0]}")/_lib/stderr-cap.sh"

# Project root: the ONE shell rule (_lib/project-root.sh, must match
# vco_lib/project_root.py). It only labels the ledger row and locates
# notify.py; the ledger (metrics dir) is written either way. None -> the
# label falls back to the cwd's name and no notification is sent.
# shellcheck source=_lib/project-root.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/_lib/project-root.sh"
PROJECT_DIR="$(vco_project_root)" || PROJECT_DIR=""
PROJECT_NAME=$(basename "${PROJECT_DIR:-$PWD}")

# Resolve a Python interpreter portably (python3 → python → py).
# See audit finding F6, 2026-04-30. _lib/find-python.sh sets $PY.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib/find-python.sh disable=SC1091
[ -f "$SCRIPT_DIR/_lib/find-python.sh" ] && . "$SCRIPT_DIR/_lib/find-python.sh"

# v0.2.92 W7: the metrics home moved out of ~/.claude; `_lib/metrics-dir.sh`
# is the ONE shell-side resolver (sibling: `_lib/metrics-dir.ps1`). A missing
# helper leaves LOG_DIR empty — the dedup state cannot be persisted, so the
# core below fails OPEN (every event notifies) rather than silently
# suppressing on a state it cannot read.
LOG_DIR=""
_SF_LIB="$SCRIPT_DIR/_lib/metrics-dir.sh"
if [ -f "$_SF_LIB" ]; then
    # shellcheck source=_lib/metrics-dir.sh disable=SC1091
    . "$_SF_LIB"
    LOG_DIR="$(vco_metrics_dir 2>/dev/null || printf '')"
fi

# v0.2.96 WP-8 core — MUST MATCH the block between the same
# VCO_STOP_FAILURE_CORE markers in stop-failure-notify.ps1 byte-for-byte
# (pinned by tests/test_v0296_stop_failure_dedup.py::test_ps1_core_matches_sh_core).
_VCO_SF_CORE=$(cat <<'VCO_STOP_FAILURE_CORE'
# v0.2.96 WP-8 (register issue 14): ONE python core shared byte-for-byte
# between stop-failure-notify.sh and stop-failure-notify.ps1. argv:
#   [1] metrics dir ("" = no ledger / no dedup state; the notification must
#       still go out)
#   [2] project name
# stdin: the raw StopFailure payload. Prints two lines on stdout:
#   line 1: "1" (notify) or "0" (suppressed by the dedup window)
#   line 2: "<error class>: <message>" for the desktop notification
# A ledger line that could NOT be written is reported on stderr (never
# silently): the ledger promise is "every event", toast or no toast.
#
# v0.2.100 WP-17 (F1): Claude Code's StopFailure payload carries `error` as
# a STRING class ("rate_limit", "authentication_failed", "unknown", ...) and
# the human text in `error_details` / `last_assistant_message` -- measured on
# this machine's ledger, 14/14 real events. The parser read only a dict-shaped
# `error`, so every real event became "unknown: raw payload ...". Both shapes
# are read; the dict shape stays for older clients.
import json
import os
import re
import sys
import time

WINDOW_SECS = 300  # dedup: at most one notification per (project, class)
RAW_CAP = 500      # truncated raw payload length for unexpected shapes
MSG_CAP = 200      # one-line message length (notification + ledger)


def _one_line(s):
    return " ".join(s.split())


def _trunc(s, cap):
    s = _one_line(s)
    if len(s) > cap:
        s = s[: cap - 3] + "..."
    return s


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def main():
    metrics_dir = (sys.argv[1] if len(sys.argv) > 1 else "") or ""
    project = (sys.argv[2] if len(sys.argv) > 2 else "") or "?"
    raw = sys.stdin.read()

    etype = "unknown"
    emsg = ""
    sid = ""
    agent_type = ""
    try:
        d = json.loads(raw)
        if not isinstance(d, dict):
            raise ValueError("payload is not a JSON object")
    except Exception:
        d = None
    if d is not None:
        err = d.get("error")
        if isinstance(err, dict):
            t = err.get("type")
            m = err.get("message")
            if isinstance(t, str) and t.strip():
                etype = _one_line(t)
            if isinstance(m, str) and m.strip():
                emsg = _one_line(m)[:MSG_CAP]
        elif isinstance(err, str) and err.strip():
            etype = _one_line(err)
        if not emsg:
            for key in ("error_details", "last_assistant_message"):
                m = d.get(key)
                if isinstance(m, str) and m.strip():
                    emsg = _one_line(m)[:MSG_CAP]
                    break
        v = d.get("session_id")
        if isinstance(v, str):
            sid = v[:8]
        v = d.get("agent_type")
        if isinstance(v, str):
            agent_type = _one_line(v)[:64]
    if not emsg:
        # 2026-09-20 storm: 304 identical "unknown: No details" toasts
        # because the trust-failure payload has NO `error` key and the old
        # parser had no fallback. Log the truncated RAW payload instead --
        # a payload we cannot parse is the evidence, not noise.
        emsg = "raw payload: " + _trunc(raw, RAW_CAP)

    notify = True
    suppressed_note = 0
    if metrics_dir:
        # Dedup key = (project, error class). The window authority is THIS
        # pair, not session_id: the 2026-09-20 storm generated a FRESH
        # session_id on every event, so a per-session key would have let
        # all 304 through. The payload's session_id (read from stdin, never
        # env -- env is untrusted context here) is still recorded in the
        # state file for diagnosis.
        def _safe(x):
            x = re.sub(r"[^A-Za-z0-9_.-]", "_", x or "x")
            return x[:64]

        state_path = os.path.join(
            metrics_dir,
            "stop_failure_dedup_%s@%s.json" % (_safe(project), _safe(etype)),
        )
        now = int(time.time())
        state = {}
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}
        last_ts = state.get("ts", 0)
        prev_suppressed = state.get("suppressed", 0)
        if not _is_int(last_ts) or not _is_int(prev_suppressed):
            last_ts = 0
            prev_suppressed = 0
        notify = (now - last_ts) >= WINDOW_SECS
        if notify:
            # The first notification after a quiet stretch reports how many
            # events were swallowed by the window (they are ALL still in the
            # ledger -- suppression is of the toast, not the record).
            suppressed_note = prev_suppressed
            new_state = {"ts": now, "suppressed": 0, "session_id": sid}
        else:
            new_state = {
                "ts": last_ts,
                "suppressed": prev_suppressed + 1,
                "session_id": sid,
            }
        try:
            tmp = state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(new_state, fh)
            os.replace(tmp, state_path)
        except Exception:
            # Fail OPEN: if the state cannot be persisted we cannot dedup,
            # and a silent hook is worse than a repeated toast.
            notify = True

    row = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "project": project,
        "session_id": sid,
        "error_type": etype,
        "error_message": emsg,
    }
    if agent_type:
        row["agent_type"] = agent_type
    if not metrics_dir:
        sys.stderr.write(
            "stop-failure-notify: ledger line NOT written -- the metrics "
            "directory could not be resolved (hooks/_lib/metrics-dir missing "
            "or no HOME/VCT_STATE_DIR). Event: %s: %s\n" % (etype, emsg)
        )
    else:
        try:
            with open(
                os.path.join(metrics_dir, "failures.jsonl"), "a", encoding="utf-8"
            ) as fh:
                fh.write(json.dumps(row) + "\n")
        except Exception as exc:
            sys.stderr.write(
                "stop-failure-notify: ledger line NOT written to %s (%s). "
                "Event: %s: %s\n"
                % (os.path.join(metrics_dir, "failures.jsonl"), exc, etype, emsg)
            )

    msg = etype + ": " + emsg
    if notify and suppressed_note > 0:
        msg += " (%d suppressed)" % suppressed_note
    sys.stdout.write(("1" if notify else "0") + "\n" + msg + "\n")


main()
VCO_STOP_FAILURE_CORE
)

PAYLOAD=$(cat)

# Parse + dedup + ledger in ONE interpreter run. The old hook spent three
# separate `$PY -c` calls re-parsing the payload and built the ledger line by
# string interpolation -- any quote in a message corrupted the JSON.
# The core's stderr is NOT discarded: it reports a ledger line it could not
# write (stderr-cap.sh bounds the volume).
SF_OUT=""
if [ -n "${PY:-}" ]; then
    SF_OUT="$(printf '%s' "$PAYLOAD" | "$PY" -c "$_VCO_SF_CORE" "$LOG_DIR" "$PROJECT_NAME")" || SF_OUT=""
fi
NOTIFY_FLAG="$(printf '%s\n' "$SF_OUT" | head -n 1)"
NOTIFY_MSG="$(printf '%s\n' "$SF_OUT" | tail -n +2)"

# v0.2.100 WP-17 — the ledger promise when the core did not run (no
# interpreter) or produced nothing (crashed before its ledger write): the
# event is still recorded, by the shell, without any parser. The line is
# pure ASCII (control bytes -> space, non-ASCII -> '?') so it is valid JSON
# whatever the payload held. MUST MATCH the fallback in
# stop-failure-notify.ps1 (same keys, same `ledger_writer` marker).
_sf_json_str() {
    printf '%s' "$1" | LC_ALL=C tr '\000-\037' ' ' | LC_ALL=C tr '\200-\377' '?' \
        | LC_ALL=C sed 's/\\/\\\\/g; s/"/\\"/g'
}
if [ -z "$SF_OUT" ]; then
    _sf_why="core unavailable"
    [ -n "${PY:-}" ] || _sf_why="no Python interpreter"
    if [ -n "$LOG_DIR" ]; then
        _sf_raw="$(printf '%s' "$PAYLOAD" | LC_ALL=C head -c 500)"
        _sf_ts="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || printf 'unknown')"
        if ! printf '{"timestamp": "%s", "project": "%s", "session_id": "", "error_type": "unknown", "error_message": "raw payload (%s): %s", "ledger_writer": "shell-fallback"}\n' \
            "$_sf_ts" "$(_sf_json_str "$PROJECT_NAME")" "$_sf_why" "$(_sf_json_str "$_sf_raw")" \
            >> "$LOG_DIR/failures.jsonl" 2>/dev/null; then
            echo "stop-failure-notify: ledger line NOT written to $LOG_DIR/failures.jsonl ($_sf_why; append failed)." >&2
        fi
    else
        echo "stop-failure-notify: ledger line NOT written -- $_sf_why and the metrics directory could not be resolved (hooks/_lib/metrics-dir.sh missing?)." >&2
    fi
fi
# Core CRASHED (interpreter present): fail OPEN (notify) with an honest
# message -- an unparseable payload must never silence the urgent signal.
# (WP-8 review MINOR-2: the interpreter-ABSENT arm cannot notify at all --
# the notifier itself needs $PY. Since v0.2.100 it is still RECORDED: the
# shell fallback above writes the ledger row, marked "shell-fallback".)
if [ -z "$NOTIFY_FLAG" ] || [ -z "$NOTIFY_MSG" ]; then
    NOTIFY_FLAG=1
    [ -z "$NOTIFY_MSG" ] && NOTIFY_MSG="unknown: (core unavailable; see metrics ledger)"
fi

# v0.2.113: a SUBAGENT that dies on a provider error fires this event and never
# SubagentStop, so this is the one place its unfinished work can be recorded
# (vco_lib/agent_stopped.py; the main chat's own failure has no agent_id).
case "$PAYLOAD" in
    *'"agent_id"'*)
        if [ -n "$PROJECT_DIR" ] && [ -f "$SCRIPT_DIR/_lib/agent-alerts.sh" ]; then
            # shellcheck source=_lib/agent-alerts.sh disable=SC1091
            . "$SCRIPT_DIR/_lib/agent-alerts.sh"
            printf '%s' "$PAYLOAD" | vco_agent_alerts_payload "$SCRIPT_DIR" "$PROJECT_DIR" stopped || true
        fi ;;
esac

# Individual kill switch (v0.2.96 WP-8): VCO_STOP_FAILURE_NOTIFY=0 suppresses
# ONLY the desktop notification -- the ledger above still records every event
# (it is the diagnostic the 2026-09-20 storm diagnosis depended on). Distinct
# from VCT_DISABLE_HOOKS, which exits before any work.
if [ "${VCO_STOP_FAILURE_NOTIFY:-1}" = "0" ]; then
    exit 0
fi

# Cross-platform urgent desktop notification (Linux/macOS/Windows). See audit F2.
if [ "$NOTIFY_FLAG" = "1" ] && [ -n "${PY:-}" ] && [ -n "$PROJECT_DIR" ] && [ -f "$PROJECT_DIR/.claude/scripts/notify.py" ]; then
    "$PY" "$PROJECT_DIR/.claude/scripts/notify.py" \
        "Claude API Error — $PROJECT_NAME" "$NOTIFY_MSG" \
        --urgency critical --icon dialog-error --expire-time 15000 \
        2>/dev/null || true
fi
