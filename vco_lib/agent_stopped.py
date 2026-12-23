# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 — a subagent that stopped before it finished leaves a record.

A subagent whose turn ends on an API error (quota, expired plan, a provider
outage) fires ``StopFailure``, NOT ``SubagentStop`` (measured on Claude Code
2.1.2xx-2.1.353), so nothing VCO ran at an agent's end saw it. The chat is told
once by the harness; after a compaction, or in a new session, nobody knows that
the lane is unfinished.

This is the part of the subagent-alert channel (:mod:`vco_lib.agent_alerts`)
that STAYS: one row per stopped agent in ``.claude/state/agent_stopped.jsonl``,
same row format, same lock. The one-shot alert row filed beside it brings the
news to the parent at its next tool call or prompt; the SessionStart
registration of ``agent-alerts-deliver`` repeats the open rows after a
compaction, after ``/clear`` and in a new session.

A row is open until one of:

* the agent answered again after it stopped — its transcript's last answer is
  no longer the error (it was resumed). If it dies again, a new row is filed;
* it finished (``SubagentStop``), for a transcript that cannot be read;
* someone ran the printed ``done`` command;
* it is :data:`MAX_AGE_S` old, or :data:`MAX_RECORDS` newer ones exist.

An agent that merely waits fires no ``StopFailure`` and gets no row. The payload's
``error`` says why the turn ended: a stop by the user is nobody's unfinished
business (no row), a known provider error is called one, anything else (a turn
limit, ``unknown``) is given in the harness's own word.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from vco_lib import agent_alerts
from vco_lib.hook_agent_key import sanitize_agent_id
from vco_lib.transcript_context import _read_tail

#: Under ``.claude/state``. Outside the ``agent_alerts_*`` glob on purpose: a
#: file that stays must not make every tool call start an interpreter. MUST
#: MATCH the ``session-start`` check in ``agent-alerts-deliver.{sh,ps1}`` and
#: the one in ``subagent-stop-reconcile.{sh,ps1}``.
STOPPED_FILE_NAME = "agent_stopped.jsonl"
#: ``kind`` of the one-shot alert row that announces a record.
STOPPED_KIND = "agent_stopped"

#: ``error`` classes that ARE the provider's: the harness's API-error names.
PROVIDER_ERRORS = frozenset({
    "rate_limit", "authentication_failed", "oauth_org_not_allowed", "billing_error",
    "server_error", "overloaded", "api_error", "invalid_request", "model_not_found",
})
#: Words in an ``error`` class that mean someone stopped the agent on purpose.
_STOPPED_ON_PURPOSE = frozenset({
    "user", "abort", "aborted", "interrupt", "interrupted", "cancelled", "canceled",
})

MAX_RECORDS = 50
MAX_AGE_S = 7 * 24 * 3600.0
#: Rows listed in one message; the rest are counted.
MAX_SHOWN = 10
MAX_TASK_CHARS = 120
MAX_REASON_CHARS = 240
#: Transcript tails read to find the agent's last answer, smallest first.
_TAIL_STEPS = (256 * 1024, 8 * 1024 * 1024)


def stopped_file(project_root: str) -> Path:
    return Path(project_root) / ".claude" / "state" / STOPPED_FILE_NAME


def _one_line(value: Any, cap: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= cap else text[: cap - 3] + "..."


def _epoch(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ── what the harness keeps about the agent ─────────────────────────────────
def _agent_transcript(payload: Dict[str, Any], agent_id: str) -> Optional[Path]:
    """The agent's own transcript. ``StopFailure`` names the CHAT's; the
    agent's sits in ``<chat transcript without .jsonl>/subagents/``."""
    own = payload.get("agent_transcript_path")
    if own:
        return Path(str(own))
    chat = str(payload.get("transcript_path") or "")
    if not chat:
        return None
    if Path(chat).stem == f"agent-{agent_id}":
        return Path(chat)
    return Path(chat).with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"


def _sidecar(transcript: Optional[Path]) -> Dict[str, Any]:
    """The harness's ``agent-<id>.meta.json`` (description, worktree), or ``{}``."""
    if transcript is None:
        return {}
    try:
        data = json.loads(transcript.with_suffix(".meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _last_answer(transcript: str) -> Optional[Dict[str, Any]]:
    """The last assistant row of a transcript, or ``None`` (unreadable, none)."""
    for tail in _TAIL_STEPS:
        for line in reversed(_read_tail(transcript, tail).splitlines()):
            if '"assistant"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "assistant":
                return row
    return None


def _answered_since(row: Dict[str, Any]) -> bool:
    """Did the agent answer again after it stopped? Only on positive evidence:
    a real answer later than the record."""
    last = _last_answer(str(row.get("transcript") or ""))
    if last is None or last.get("isApiErrorMessage"):
        return False
    answered, stopped = _epoch(last.get("timestamp")), row.get("stopped_at")
    return answered is not None and isinstance(stopped, (int, float)) and answered > stopped


# ── the records ────────────────────────────────────────────────────────────
def _load(project_root: str) -> List[Dict[str, Any]]:
    """Well-formed rows young enough to matter, oldest first. A torn line is
    dropped: the row is a reminder, not evidence to preserve."""
    horizon = time.time() - MAX_AGE_S
    return [
        r for r in agent_alerts._read_rows(stopped_file(project_root))
        if r.get("agent_id") and isinstance(r.get("stopped_at"), (int, float))
        and r["stopped_at"] >= horizon
    ]


def _save(project_root: str, rows: List[Dict[str, Any]]) -> None:
    """Replace the file (the caller holds the lock); no rows, no file."""
    path = stopped_file(project_root)
    if rows:
        agent_alerts._rewrite_rows(path, rows[-MAX_RECORDS:])
    else:
        path.unlink(missing_ok=True)


def record(project_root: str, payload: Dict[str, Any]) -> bool:
    """File the record of a subagent whose turn ended on an API error, from
    the ``StopFailure`` payload. ``False`` only when the write failed; a main
    chat's failure (no ``agent_id``) and a stop on purpose are nothing to file."""
    agent_id = sanitize_agent_id(str(payload.get("agent_id") or ""))
    if not project_root or not agent_id:
        return True
    transcript = _agent_transcript(payload, agent_id)
    meta = _sidecar(transcript)
    error = payload.get("error")
    if isinstance(error, dict):  # older clients
        error, detail = error.get("type"), error.get("message")
    else:
        detail = payload.get("error_details") or payload.get("last_assistant_message")
    error = _one_line(error, 60) or "unknown"
    if _STOPPED_ON_PURPOSE & set(re.split(r"[^a-z]+", error.lower())):
        return True
    if error in PROVIDER_ERRORS:
        error = f"provider error {error}"
    elif error == "unknown":
        error = "reason not stated"
    reason = ": ".join(p for p in (error, _one_line(detail, MAX_REASON_CHARS)) if p)
    row = {
        "kind": STOPPED_KIND,
        "session_id": str(payload.get("session_id") or ""),
        "agent_id": agent_id,
        "agent_type": _one_line(payload.get("agent_type") or meta.get("agentType"), 64),
        "task": _one_line(meta.get("description"), MAX_TASK_CHARS),
        "reason": reason,
        "worktree": str(meta.get("worktreePath") or ""),
        "transcript": str(transcript or ""),
        "stopped_at": round(time.time(), 3),
    }
    try:
        stopped_file(project_root).parent.mkdir(parents=True, exist_ok=True)
        with agent_alerts._lock(project_root):
            others = [r for r in _load(project_root) if r["agent_id"] != agent_id]
            _save(project_root, [*others, row])
    except OSError:
        return False
    return agent_alerts.append_alert(
        project_root, row["session_id"], agent_id, row["agent_type"], STOPPED_KIND,
        f"stopped, unfinished: {row['reason']}",
    ) is not None


def _drop(project_root: str, gone: "set[str]") -> List[str]:
    """Remove these agents' rows; returns the ids that had one."""
    if not gone or not stopped_file(project_root).exists():
        return []
    with agent_alerts._lock(project_root):
        rows = _load(project_root)
        _save(project_root, [r for r in rows if r["agent_id"] not in gone])
    return [r["agent_id"] for r in rows if r["agent_id"] in gone]


def finished(project_root: str, payload: Dict[str, Any]) -> None:
    """``SubagentStop``: the agent ended a turn normally, so it is no longer
    stopped — unless its transcript still ends on the error (the hook's
    detached job of an EARLIER stop can run after the agent died)."""
    agent_id = sanitize_agent_id(str(payload.get("agent_id") or ""))
    for row in _load(project_root):
        if row["agent_id"] != agent_id:
            continue
        last = _last_answer(str(row.get("transcript") or ""))
        if last is None or not last.get("isApiErrorMessage"):
            _drop(project_root, {agent_id})


def open_records(project_root: str) -> List[Dict[str, Any]]:
    """The rows still open, oldest first; the closed ones are removed."""
    rows = _load(project_root)
    resumed = {r["agent_id"] for r in rows if _answered_since(r)}
    try:
        _drop(project_root, resumed)
    except OSError:
        pass  # the file is not writable: they are still not shown
    return [r for r in rows if r["agent_id"] not in resumed]


def mark_done(project_root: str, agent_ids: List[str], *, every: bool = False) -> List[str]:
    """The printed command: these agents (or all) are dealt with."""
    wanted = {sanitize_agent_id(a) for a in agent_ids}
    if every:
        wanted = {r["agent_id"] for r in _load(project_root)}
    return _drop(project_root, wanted)


# ── the text ───────────────────────────────────────────────────────────────
def format_records(project_root: str, rows: List[Dict[str, Any]], session_id: str) -> str:
    """The coordinating chat's text ("" for no rows), newest first."""
    if not rows:
        return ""
    from vco_lib.remedy_shell import agent_command_lines

    shown = rows[::-1][:MAX_SHOWN]
    lines = [
        "[Stopped agents] These subagents stopped before they finished, so their work is "
        "UNFINISHED; each line says why. Continue each one (send a message to its id, after "
        "a provider error once the provider answers again) or give its task to another agent; its worktree and transcript "
        "are kept. An agent that answers again leaves this list by itself."
    ]
    for r in shown:
        when = datetime.fromtimestamp(r["stopped_at"]).strftime("%Y-%m-%d %H:%M")
        parts = [f"- {r.get('agent_type') or 'subagent'} {r['agent_id']}"]
        if r.get("task"):
            parts.append(f'"{r["task"]}"')
        parts.append(f"stopped {when}: {r.get('reason')}")
        if r.get("worktree"):
            parts.append(f"[worktree {r['worktree']}]")
        if session_id and r.get("session_id") != session_id:
            parts.append("[started by another chat of this project: leave it alone "
                         "unless you are continuing that work]")
        lines.append(" ".join(parts))
    if len(rows) > len(shown):
        lines.append(f"- ... and {len(rows) - len(shown)} older ones")
    command = agent_command_lines([
        sys.executable, "-m", "vco_lib.agent_alerts", "done", "--project-root",
        str(Path(project_root).absolute()), "--agent", *(r["agent_id"] for r in shown),
    ])
    lines.append("Once they are dealt with, take them off the list "
                 f"(leave out the ids that are still open):\n{command}")
    return "\n".join(lines)


__all__ = [
    "MAX_AGE_S",
    "MAX_RECORDS",
    "MAX_SHOWN",
    "STOPPED_FILE_NAME",
    "STOPPED_KIND",
    "finished",
    "format_records",
    "mark_done",
    "open_records",
    "record",
    "stopped_file",
]
