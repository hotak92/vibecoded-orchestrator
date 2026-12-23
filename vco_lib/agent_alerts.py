# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.102 W6-C2 (census F8) — alerts a SUBAGENT hit, delivered to its PARENT.

Harness fact (probe 2026-10-13, Claude Code 2.1.285): a PreToolUse /
PostToolUse ``additionalContext`` reaches only the agent that made the tool
call. So a credential alert raised on a subagent's edit (post-tool-security),
or a SubagentStop finding (the reconciler's kept-worktree notice, a worktree
violation, a credential in a file no tool event saw), never reached the main
chat: the subagent saw it — or nobody did — and the only human channel was a
desktop toast. SubagentStop context is no answer either: it keeps the
subagent running (vendor hooks doc, SubagentStop).

The channel:

* **writers** append one JSON row per alert to
  ``<project>/.claude/state/agent_alerts_<key>.jsonl``, ``<key>`` = the
  per-agent state key (:func:`vco_lib.hook_agent_key.agent_state_key`),
  through :func:`append_alert` — the ONE writer. The shell hooks
  (``subagent-stop-reconcile``, ``post-tool-security``) reach it through
  ``python -m vco_lib.agent_alerts append`` (the row's inputs as JSON on
  stdin; ``_lib/agent-alerts.{sh,ps1}``), so the path, the row format and
  the locking live here only. A row carries ``kind``, ``message`` (the
  human text, path + line + shape, NEVER a secret value), ``session_id``,
  ``agent_id``, ``agent_type`` and a timestamp.
* **the reader** (:func:`deliver_for_payload`, hook
  ``agent-alerts-deliver.{sh,ps1}``) surfaces them to the PARENT as
  ``additionalContext``:

  - on ``PostToolUse`` for ``Agent``/``Task`` naming a subagent — the
    foreground case: ``tool_response.agentId`` names the finished
    subagent, so its rows are delivered the moment its report lands;
  - on any other MAIN-CHAT ``PostToolUse`` (no ``agent_id`` in the
    payload; W6-C2 fix round, review R4c-10) and on ``UserPromptSubmit`` —
    every pending row of the session. This covers a BACKGROUND agent (its
    PostToolUse:Agent fires at LAUNCH) and a row a detached SubagentStop
    job wrote after the foreground delivery ran, without waiting for the
    next prompt in a long autonomous turn. The hook starts no interpreter
    unless an alert file exists.

  The reader selects rows by their ``session_id`` / ``agent_id`` FIELDS, not
  by the file name, so the path convention is a writer-side detail.

One kind of news must outlive its delivery: a subagent that died on a provider
error (v0.2.113). :mod:`vco_lib.agent_stopped` keeps those records beside this
channel (same lock, same row format); this module delivers them — with the
alert that announces one, and again on ``SessionStart`` — and carries their CLI
(``stopped`` / ``finished`` for the hooks, ``done`` for the printed command).

Concurrency (W6-C2 fix round, review R4c-2): every append and every claim
holds ONE per-project lock (``.claude/state/agent_alerts.lock``;
``flock`` on POSIX, the ``kg-update-nudge`` O_EXCL sidecar on Windows —
:func:`vco_lib.atomic.portable_exclusive_lock`). A writer therefore never
holds an open handle on a file a delivery is renaming: the row lands either
before the claim (and is delivered) or after it (in a fresh file). The claim
renames the file to ``<name>.delivering.<pid>``; the claimed file is removed
only AFTER the envelope has been written, and a claim whose delivery died is
appended back to its file by the next delivery (review R4c-6) — an alert can
be delivered twice after a crash, never lost. The deliver hooks' fast path
counts such a claim as pending, so the re-adoption is reachable from the
hook, not only from Python (review R5-1); a live holder's claim is taken
over only when its pid is proven reused (review R5-4).

Orphans (review R5-5): an alert file untouched for 7 days is never going to
be delivered (its session ended, or its rows carry no session id). Every
delivery moves such a file's rows to ``.claude/logs/agent-alerts-undelivered.jsonl``
and removes it, so the no-pending fast path stays an interpreter-free glob.
A delivery claim nobody re-adopted for 7 days (its pid alive but its reuse
unprovable) is swept the same way (review R6-1).

Tagged rows in the undelivered log (owner ruling on review R7-2): a move can
fail part-way (the log written but the claim's unlink refused, or the log
write cut short), and the next sweep then moves the same rows again.
Duplicates are acceptable there, untagged ones are not: before it writes the
log, a move JOURNALS the attempt by marking the rows in the claim
(:data:`SWEEP_ATTEMPT_KEY`, :func:`_move_rows_to_log`), so a row moved again
later is written with ``possibly_duplicate: true``. A line that cannot be read
as a JSON object (unparseable, truncated at end of file, not UTF-8, not an
object) is never dropped: :func:`_read_rows` carries it as a
``possibly_broken: true`` row holding its raw text, which a delivery moves to
the log (``unreadable_alert_row``) and a sweep logs with the rest.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from vco_lib.atomic import (
    atomic_write_bytes,
    claim_by_rename,
    claim_owner_gone,
    portable_exclusive_lock,
)
from vco_lib.console_text import read_stdin_utf8
from vco_lib.hook_agent_key import agent_state_key, sanitize_agent_id

#: File prefix/suffix of a pending alert file under ``.claude/state``.
#: The only path builder is :func:`alert_file` below; shell writers reach it
#: through ``python -m vco_lib.agent_alerts append``
#: (``_lib/agent-alerts.{sh,ps1}``). The deliver hooks' fast path globs
#: ``agent_alerts_*.jsonl`` and ``agent_alerts_*.jsonl.delivering.*`` — keep
#: these names in step with ``agent-alerts-deliver.{sh,ps1}``.
ALERT_FILE_PREFIX = "agent_alerts_"
ALERT_FILE_SUFFIX = ".jsonl"

#: The per-project lock every append and claim holds. Its name does not
#: match the ``agent_alerts_*.jsonl`` glob.
LOCK_FILE_NAME = "agent_alerts.lock"
#: Marker of a claimed (being-delivered) file: ``<name>.delivering.<pid>``.
DELIVERING_MARK = ".delivering."
#: A claim older than this is re-adopted while its pid is alive only when
#: that pid is proven REUSED (its process started after the claim; review
#: R5-4, :func:`vco_lib.atomic.claim_owner_gone`). A delivery takes
#: milliseconds, so a dead pid or a reused one is the realistic orphan.
DELIVERING_STALE_SECONDS = 60.0

#: An alert file untouched for this long is an ORPHAN: its session ended
#: before any main-chat tool call or prompt delivered it, or its rows carry
#: no session id (``nosession__``) and no agent-scoped delivery came. Its
#: rows move to :data:`UNDELIVERED_LOG_REL` and the file is removed, so it
#: stops costing every later tool call an interpreter start (review R5-5).
ORPHAN_AFTER_SECONDS = 7 * 24 * 3600.0
#: Where an orphan's rows are kept for a human (relative to the project).
UNDELIVERED_LOG_REL = Path(".claude") / "logs" / "agent-alerts-undelivered.jsonl"

#: Undelivered-log row tags (owner ruling on review R7-2). A reader of the
#: log treats a row carrying either as potentially broken:
#: ``possibly_duplicate`` — moved by a RETRY after an earlier attempt on the
#: same rows (the earlier copy may be in the log already, whole or partial);
#: ``possibly_broken`` — the line could not be read as a JSON object; the row
#: carries ``broken_reason``, the raw text (``raw``, at most
#: :data:`MAX_BROKEN_RAW_CHARS`), ``raw_chars`` and ``raw_cut``.
POSSIBLY_DUPLICATE_KEY = "possibly_duplicate"
POSSIBLY_BROKEN_KEY = "possibly_broken"
#: Internal journal mark written into a claim's rows BEFORE they are appended
#: to the undelivered log (:func:`_move_rows_to_log`). Never written to the
#: log itself; its presence on a row being moved means an earlier attempt
#: may already have logged it.
SWEEP_ATTEMPT_KEY = "_undelivered_move_attempted"
#: Bound on the raw text a ``possibly_broken`` row carries.
MAX_BROKEN_RAW_CHARS = 4096
#: Temp file of the journal rewrite. The leading dot keeps it out of every
#: ``agent_alerts_*`` glob (the deliver hooks' fast path, the claim globs),
#: so a crash mid-rewrite never leaves something that looks pending.
_REWRITE_TMP_PREFIX = ".agent_alerts_rewrite."

#: ``None`` = pick the lock protocol by platform; tests set ``False`` to
#: drive the Windows (O_EXCL sidecar) protocol on POSIX.
_USE_FLOCK: Optional[bool] = None

#: Bound on what one delivery puts into the parent's context.
MAX_DELIVERED_ROWS = 20
MAX_MESSAGE_CHARS = 600

_HEADER = (
    "[Subagent alerts] Your subagents hit the following. Hook context "
    "reaches only the agent that made the call, so they (not you) saw "
    "these when they happened:"
)


def _state_dir(project_root: str) -> Path:
    return Path(project_root) / ".claude" / "state"


def _lock(project_root: str):
    return portable_exclusive_lock(_state_dir(project_root) / LOCK_FILE_NAME,
                                   use_flock=_USE_FLOCK)


def _sanitize_sid(session_id: str) -> str:
    # The ONE session-id rule (lazy import: inject_intent is heavier than
    # this module needs on its import path).
    from vco_lib.inject_intent import sanitize_session_id

    return sanitize_session_id(session_id or "")


def alert_file(project_root: str, session_id: str, agent_id: str) -> Optional[Path]:
    """Pending-alert file for one (session, subagent). ``None`` for the main
    chat (no agent id): the main chat already receives its own hook context.

    An untrustworthy session id cannot form a composite key
    (:func:`agent_state_key` returns it unchanged), so such an alert files
    under ``nosession__<agent>`` — still found by an agent-scoped delivery."""
    agent = sanitize_agent_id(agent_id or "")
    if not project_root or not agent:
        return None
    key = agent_state_key(_sanitize_sid(session_id), agent)
    if not key.endswith("__" + agent):
        key = f"nosession__{agent}"
    return _state_dir(project_root) / f"{ALERT_FILE_PREFIX}{key}{ALERT_FILE_SUFFIX}"


def append_alert(project_root: str, session_id: str, agent_id: str,
                 agent_type: str, kind: str, message: str,
                 extra: Optional[Dict[str, Any]] = None) -> Optional[Path]:
    """Append one alert row; returns the file, or ``None`` when there is
    nothing to file (main chat) or the write failed. Never raises."""
    path = alert_file(project_root, session_id, agent_id)
    if path is None or not message:
        return None
    row: Dict[str, Any] = dict(extra or {})
    row.update({
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kind": kind or "alert",
        "message": message,
        "session_id": session_id or "",
        "agent_id": sanitize_agent_id(agent_id or ""),
        "agent_type": agent_type or "",
    })
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock(project_root):
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return path
    except OSError:
        return None


def _broken_row(text: str, reason: str) -> Dict[str, Any]:
    """A line that is not a readable row, carried as a ``possibly_broken``
    row: the raw text travels in a JSON string (escaped on write, so it can
    never break the JSONL around it), bounded at :data:`MAX_BROKEN_RAW_CHARS`."""
    row: Dict[str, Any] = {
        POSSIBLY_BROKEN_KEY: True,
        "broken_reason": reason,
        "raw": text[:MAX_BROKEN_RAW_CHARS],
        "raw_chars": len(text),
    }
    if len(text) > MAX_BROKEN_RAW_CHARS:
        row["raw_cut"] = True
    return row


def _read_rows(path: Path) -> List[Dict[str, Any]]:
    """Every row of ``path``. A line that is not a JSON object is NOT dropped
    (owner ruling on review R7-2): it comes back as a :func:`_broken_row` —
    ``unparseable``, ``truncated`` (the last line, no newline: a write cut
    short), ``not_an_object`` or ``invalid_utf8``. Blank lines are skipped.
    ``[]`` when the file cannot be read."""
    try:
        data = path.read_bytes()
    except OSError:
        return []
    rows: List[Dict[str, Any]] = []
    lines = data.split(b"\n")
    last = len(lines) - 1  # ``b""`` when the file ends with a newline
    for i, raw in enumerate(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            rows.append(_broken_row(raw.decode("utf-8", errors="replace"), "invalid_utf8"))
            continue
        try:
            row = json.loads(text)
        except ValueError:
            rows.append(_broken_row(text, "truncated" if i == last else "unparseable"))
            continue
        rows.append(row if isinstance(row, dict) else _broken_row(text, "not_an_object"))
    return rows


def _rewrite_rows(path: Path, rows: List[Dict[str, Any]]) -> None:
    """Replace ``path``'s content with ``rows`` atomically through the one
    atomic-write home (:func:`vco_lib.atomic.atomic_write_bytes`: same-dir
    temp file, fsync, ``os.replace``). Its DEFAULT temp name is
    ``<name>.<rand>.tmp``, which for a claim matches the ``*.delivering.*``
    glob — a crash would leave a fake claim — so the temp file is named with
    :data:`_REWRITE_TMP_PREFIX`, which no ``agent_alerts_*`` glob matches.
    The caller holds the lock. Raises ``OSError`` (the temp file is
    removed)."""
    body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    atomic_write_bytes(path, body.encode("utf-8"), tmp_prefix=_REWRITE_TMP_PREFIX)


def _move_rows_to_log(claim: Path, all_rows: List[Dict[str, Any]],
                      to_log: List[Dict[str, Any]], log: Path, reason: str) -> None:
    """Move ``to_log`` (a subset of ``claim``'s ``all_rows``, same dict
    objects) to the undelivered log, journalled (owner ruling on review R7-2).

    1. Remember which rows already carry :data:`SWEEP_ATTEMPT_KEY` — an
       earlier attempt may have logged them.
    2. Mark ``to_log`` and rewrite the claim with the marks, so whatever
       happens next (a log write cut short, a refused unlink, a crash), a
       later move of these rows knows it is a retry.
    3. Append them to the log; the retried ones carry
       ``possibly_duplicate: true``.

    The rows are marked IN PLACE, so a caller that hands them back to the
    alert file after a failed log write hands back the marks too. When the
    journal itself fails nothing was logged: the marks are taken off again
    and ``OSError`` is raised. The caller holds the lock. Raises ``OSError``."""
    retried = [r.get(SWEEP_ATTEMPT_KEY) is True for r in to_log]
    for r in to_log:
        r[SWEEP_ATTEMPT_KEY] = True
    try:
        _rewrite_rows(claim, all_rows)
    except OSError:
        for r, was in zip(to_log, retried):
            if not was:
                r.pop(SWEEP_ATTEMPT_KEY, None)
        raise
    _log_undelivered(log, to_log, reason, retried)


def _claim(project_root: str, path: Path) -> Optional[Path]:
    """Take ``path`` under the lock (rename to ``<name>.delivering.<pid>``,
    mtime = now). ``None`` when another delivery took it first."""
    with _lock(project_root):
        return claim_by_rename(path, DELIVERING_MARK)


def _append_back(project_root: str, path: Path, rows: List[Dict[str, Any]]) -> bool:
    if not rows:
        return True
    try:
        with _lock(project_root):
            with open(path, "a", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def readopt_stale_deliveries(project_root: str,
                             stale_after_s: float = DELIVERING_STALE_SECONDS) -> int:
    """Append every abandoned ``*.delivering.<pid>`` claim (dead pid, or older
    than ``stale_after_s``) back to its alert file, so a delivery killed
    between its claim and its envelope loses nothing. Returns the count
    re-adopted. Never raises."""
    if not project_root:
        return 0
    state = _state_dir(project_root)
    try:
        claims = sorted(state.glob(f"{ALERT_FILE_PREFIX}*{ALERT_FILE_SUFFIX}{DELIVERING_MARK}*"))
    except OSError:
        return 0
    import time  # noqa: PLC0415

    adopted = 0
    for c in claims:
        base_name, _, pid_txt = c.name.rpartition(DELIVERING_MARK)
        try:
            pid = int(pid_txt)
        except ValueError:
            pid = -1
        try:
            age = time.time() - c.stat().st_mtime
        except OSError:
            continue
        if not claim_owner_gone(pid, age, stale_after_s=stale_after_s):
            continue
        if _append_back(project_root, c.with_name(base_name), _read_rows(c)):
            try:
                c.unlink()
            except OSError:
                pass
            adopted += 1
    return adopted


def sweep_orphan_alerts(project_root: str,
                        older_than_s: float = ORPHAN_AFTER_SECONDS) -> int:
    """Move the rows of every alert file untouched for ``older_than_s``
    (:data:`ORPHAN_AFTER_SECONDS`, 7 days) to :data:`UNDELIVERED_LOG_REL`
    and remove the file (review R5-5). Such a file is an orphan: no
    delivery for its session or agent is coming, and while it exists every
    main-chat tool call starts an interpreter only to deliver nothing. The
    rows are kept for a human, tagged ``undelivered_reason``; a file
    younger than the age (another session's, still deliverable) is left
    alone. The file is claimed first, so a delivery racing the sweep never
    sees it half-moved; when the log cannot be written the rows go back to
    the alert file (never lost).

    v0.2.102 W6-R6FIX (review R6-1): an abandoned delivery CLAIM
    (``<name>.delivering.<pid>``) older than ``older_than_s`` is swept the
    same way. :func:`readopt_stale_deliveries` keeps a claim whose pid is
    alive when it cannot prove the pid reused (start time unknown); after
    seven days such a claim is an orphan too, and while it exists the
    deliver hooks' fast path counts it as pending. A claim is fresh-stamped
    when taken (:func:`vco_lib.atomic.claim_by_rename`), so a live delivery
    never holds one this old. Its rows go to the log tagged
    ``orphaned_delivery_claim`` under the lock; an unwritable log leaves the
    claim in place (never lost). Returns the count swept (files + claims).
    Never raises."""
    if not project_root:
        return 0
    state = _state_dir(project_root)
    try:
        files = sorted(state.glob(f"{ALERT_FILE_PREFIX}*{ALERT_FILE_SUFFIX}"))
        claims = sorted(state.glob(
            f"{ALERT_FILE_PREFIX}*{ALERT_FILE_SUFFIX}{DELIVERING_MARK}*"))
    except OSError:
        return 0
    import time  # noqa: PLC0415

    now = time.time()
    log = Path(project_root) / UNDELIVERED_LOG_REL
    swept = 0
    for path in files:
        try:
            if now - path.stat().st_mtime < older_than_s:
                continue
        except OSError:
            continue
        claimed = _claim(project_root, path)
        if claimed is None:
            continue
        rows = _read_rows(claimed)
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with _lock(project_root):
                _move_rows_to_log(claimed, rows, rows, log, "orphaned_alert_file")
        except OSError:
            # The log is unwritable (or was cut short): hand the rows back,
            # journal marks included, so a later move tags them (R7-2). If
            # even that fails, the claim stays on disk and is re-adopted later.
            if _append_back(project_root, path, rows):
                _finish([claimed])
            continue
        _finish([claimed])
        swept += 1
    for claim in claims:
        # Review R6-1: a delivery claim nobody re-adopted in seven days.
        try:
            if now - claim.stat().st_mtime < older_than_s:
                continue
        except OSError:
            continue
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with _lock(project_root):
                if not claim.exists():
                    continue  # re-adopted or swept meanwhile
                rows = _read_rows(claim)
                _move_rows_to_log(claim, rows, rows, log, "orphaned_delivery_claim")
                claim.unlink()
        except OSError:
            # Log unwritable (or unlink refused): the claim stays, never lost;
            # its rows carry the journal mark, so the retry is tagged (R7-2).
            continue
        swept += 1
    return swept


def _log_undelivered(log: Path, rows: List[Dict[str, Any]], reason: str,
                     retried: Optional[List[bool]] = None) -> None:
    """Append ``rows`` to the undelivered log, each tagged with ``reason`` and
    the sweep time; ``retried[i]`` adds ``possibly_duplicate: true`` (R7-2).
    The journal mark is not written. The caller holds the lock. Raises
    ``OSError``."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(log, "a", encoding="utf-8") as fh:
        for i, r in enumerate(rows):
            out = dict(r, undelivered_reason=reason, swept_at=stamp)
            out.pop(SWEEP_ATTEMPT_KEY, None)
            if retried is not None and retried[i]:
                out[POSSIBLY_DUPLICATE_KEY] = True
            fh.write(json.dumps(out, ensure_ascii=False) + "\n")


def _row_matches(row: Dict[str, Any], session_id: str, agent_id: str) -> bool:
    if agent_id:
        return sanitize_agent_id(str(row.get("agent_id") or "")) == agent_id
    return bool(session_id) and str(row.get("session_id") or "") == session_id


def _collect(project_root: str, session_id: str,
             agent_id: str = "") -> Tuple[List[Dict[str, Any]], List[Path]]:
    """Claim and read every pending row for ``agent_id`` (any session) or,
    with no agent id, for ``session_id``. Returns ``(rows, claims)``; the
    caller removes the claims (:func:`_finish`) only once the rows have
    been handed over. Rows of a claimed file that belong to someone else
    are written back (the claim is per file, the match per row). Never
    raises."""
    agent = sanitize_agent_id(agent_id or "")
    if not project_root:
        return [], []
    readopt_stale_deliveries(project_root)
    sweep_orphan_alerts(project_root)
    if not agent and not session_id:
        return [], []
    state = _state_dir(project_root)
    try:
        if agent:
            candidates = sorted(state.glob(f"{ALERT_FILE_PREFIX}*__{agent}{ALERT_FILE_SUFFIX}"))
        else:
            candidates = sorted(state.glob(f"{ALERT_FILE_PREFIX}*{ALERT_FILE_SUFFIX}"))
    except OSError:
        return [], []
    taken: List[Dict[str, Any]] = []
    claims: List[Path] = []
    for path in candidates:
        if not agent:
            # Session sweep: read-only peek first, so another session's
            # file is never claimed (and rewritten) by this one.
            if not _file_has_session(path, session_id):
                continue
        claimed = _claim(project_root, path)
        if claimed is None:
            continue
        rows = _read_rows(claimed)
        # A line that is not a readable row is no one's to deliver; it goes
        # to the undelivered log, tagged possibly_broken (owner ruling on
        # review R7-2) — it used to be dropped here without a trace.
        broken = [r for r in rows if r.get(POSSIBLY_BROKEN_KEY) is True]
        good = [r for r in rows if r.get(POSSIBLY_BROKEN_KEY) is not True]
        mine = [r for r in good if _row_matches(r, session_id, agent)]
        others = [r for r in good if not _row_matches(r, session_id, agent)]
        if broken and not _log_broken(project_root, claimed, rows, broken):
            others.extend(broken)  # log unwritable: keep them in the file
        if not _append_back(project_root, path, others):
            # Could not hand the others back: keep the WHOLE claim on disk
            # (re-adopted later) rather than lose them; deliver nothing from
            # it now, so nothing is delivered twice either.
            continue
        taken.extend(mine)
        claims.append(claimed)
    return taken, claims


def _log_broken(project_root: str, claim: Path, all_rows: List[Dict[str, Any]],
                broken: List[Dict[str, Any]]) -> bool:
    """Move a claim's ``possibly_broken`` rows to the undelivered log
    (journalled, so a retry is tagged). ``False`` when the log could not be
    written — the caller then keeps them. Never raises."""
    log = Path(project_root) / UNDELIVERED_LOG_REL
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with _lock(project_root):
            _move_rows_to_log(claim, all_rows, broken, log, "unreadable_alert_row")
        return True
    except OSError:
        return False


def _finish(claims: List[Path]) -> None:
    for c in claims:
        try:
            c.unlink()
        except OSError:
            pass


def collect(project_root: str, session_id: str, agent_id: str = "") -> List[Dict[str, Any]]:
    """Take (and remove) every pending row for ``agent_id`` (any session) or,
    with no agent id, for ``session_id``. Never raises."""
    rows, claims = _collect(project_root, session_id, agent_id)
    _finish(claims)
    return rows


def _file_has_session(path: Path, session_id: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and str(row.get("session_id") or "") == session_id:
                    return True
    except OSError:
        return False
    return False


def format_alerts(rows: List[Dict[str, Any]]) -> str:
    """The parent-facing text ("" when there is nothing)."""
    if not rows:
        return ""
    lines = [_HEADER]
    for row in rows[:MAX_DELIVERED_ROWS]:
        msg = str(row.get("message") or "").strip().replace("\n", " ")
        if len(msg) > MAX_MESSAGE_CHARS:
            msg = msg[:MAX_MESSAGE_CHARS] + "..."
        who = str(row.get("agent_type") or "subagent")
        aid = str(row.get("agent_id") or "")
        lines.append(f"- [{who} {aid}] {msg}" if aid else f"- [{who}] {msg}")
    if len(rows) > MAX_DELIVERED_ROWS:
        lines.append(f"- ... and {len(rows) - MAX_DELIVERED_ROWS} more "
                     "(see .claude/logs/credential_alerts.jsonl and "
                     ".claude/logs/worktree-guard.jsonl)")
    return "\n".join(lines)


def _target(payload: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """``(event, session_id, agent_id)`` to deliver for, or ``None``.

    * a SUBAGENT's own event (``agent_id`` in the payload) — never: its
      context reaches only the subagent, the very gap this channel closes;
    * PostToolUse for Agent/Task naming the agent (``tool_response.agentId``)
      — that agent's rows;
    * any other main-chat PostToolUse, and UserPromptSubmit — the session's
      rows (review R4c-10: no waiting for the next prompt);
    * SessionStart — the stopped agents' standing records (v0.2.113)."""
    event = str(payload.get("hook_event_name") or "")
    if event not in ("PostToolUse", "UserPromptSubmit", "SessionStart"):
        return None
    if str(payload.get("agent_id") or ""):
        return None
    session_id = str(payload.get("session_id") or "")
    agent_id = ""
    if event == "PostToolUse" and str(payload.get("tool_name") or "") in ("Agent", "Task"):
        resp = payload.get("tool_response")
        if isinstance(resp, dict):
            agent_id = str(resp.get("agentId") or resp.get("agent_id") or "")
    return event, session_id, agent_id


def _envelope(event: str, text: str) -> str:
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": text,
        }
    })


def deliver_for_payload(project_root: str, payload: Dict[str, Any],
                        emit: Optional[Callable[[str], None]] = None) -> str:
    """The hook entry: the JSON envelope for ``payload`` ("" when there is
    nothing to deliver). ``emit`` (the CLI passes a stdout writer) is called
    with the envelope BEFORE the claimed files are removed, so a delivery
    that dies before its envelope is out loses nothing (review R4c-6)."""
    target = _target(payload)
    if target is None:
        return ""
    event, session_id, agent_id = target
    from vco_lib import agent_stopped  # noqa: PLC0415 — it imports this module
    from vco_lib.rl_citation_env import session_keeps_no_transcript  # noqa: PLC0415

    if event == "SessionStart":
        if session_keeps_no_transcript():
            return ""  # VCO's own headless reviewer: no chat to tell
        rows, claims = [], []
        stopped = agent_stopped.open_records(project_root)
    else:
        rows, claims = _collect(project_root, session_id, agent_id)
        # An announcement is worded from its record; no open record left
        # (resumed, or marked done meanwhile) means there is nothing to say.
        news = {r.get("agent_id") for r in rows if r.get("kind") == agent_stopped.STOPPED_KIND}
        rows = [r for r in rows if r.get("kind") != agent_stopped.STOPPED_KIND]
        stopped = [r for r in agent_stopped.open_records(project_root)
                   if r["agent_id"] in news] if news else []
    text = "\n\n".join(t for t in (
        format_alerts(rows),
        agent_stopped.format_records(project_root, stopped, session_id),
    ) if t)
    out = _envelope(event, text) if text else ""
    if out and emit is not None:
        emit(out)
    _finish(claims)
    return out


def _emit_stdout(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m vco_lib.agent_alerts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    dv = sub.add_parser("deliver", help="hook: read the payload on stdin, print the envelope")
    dv.add_argument("--project-root", required=True)
    ap_ = sub.add_parser(
        "append",
        help="file one alert: the row's inputs as JSON on stdin (session_id, "
             "agent_id, agent_type, kind, message, optional extra keys). Exit 0 "
             "filed (or nothing to file: main chat), 1 the write failed, 2 bad input")
    ap_.add_argument("--project-root", required=True)
    for name, text in (
        ("stopped", "hook: the StopFailure payload on stdin; records a subagent that "
                    "died on a provider error. Exit 1 when it could not be written"),
        ("finished", "hook: the SubagentStop payload on stdin; closes its record"),
    ):
        sub.add_parser(name, help=text).add_argument("--project-root", required=True)
    dn = sub.add_parser("done", help="take stopped agents off the list")
    dn.add_argument("--project-root", required=True)
    who = dn.add_mutually_exclusive_group(required=True)
    who.add_argument("--agent", nargs="+", metavar="ID", default=[])
    who.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "done":
        from vco_lib import agent_stopped  # noqa: PLC0415 — it imports this module

        gone = agent_stopped.mark_done(args.project_root, args.agent, every=args.all)
        print(f"taken off the list: {', '.join(gone)}" if gone
              else "nothing to do: no such stopped agent is listed")
        return 0
    raw = read_stdin_utf8()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = None
    if not isinstance(data, dict):
        if args.cmd == "deliver":
            return 0
        sys.stderr.write(f"agent_alerts {args.cmd}: stdin is not a JSON object - NOT filed\n")
        return 2
    if args.cmd == "deliver":
        deliver_for_payload(args.project_root, data, emit=_emit_stdout)
        return 0
    if args.cmd in ("stopped", "finished"):
        from vco_lib import agent_stopped  # noqa: PLC0415 — it imports this module

        if args.cmd == "finished":
            agent_stopped.finished(args.project_root, data)
        elif not agent_stopped.record(args.project_root, data):
            sys.stderr.write(
                "agent_alerts stopped: could not write the record of a stopped "
                f"subagent under {_state_dir(args.project_root)}\n")
            return 1
        return 0
    agent = sanitize_agent_id(str(data.get("agent_id") or ""))
    message = str(data.get("message") or "")
    if not agent or not message:
        return 0  # main chat / nothing to say: nothing to file, by contract
    extra = {k: v for k, v in data.items()
             if k not in ("session_id", "agent_id", "agent_type", "kind", "message")}
    path = append_alert(args.project_root, str(data.get("session_id") or ""),
                        agent, str(data.get("agent_type") or ""),
                        str(data.get("kind") or ""), message, extra)
    if path is None:
        sys.stderr.write(
            f"agent_alerts append: could not write the alert under "
            f"{_state_dir(args.project_root)} - it was NOT filed for the parent\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
