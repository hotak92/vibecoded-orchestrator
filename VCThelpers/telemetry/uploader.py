# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Batch uploader for queued telemetry events.

Design:
    - Pulls up to BATCH_SIZE oldest un-uploaded events from the queue and
      packs as many as fit under MAX_BATCH_BYTES into one POST body
      { "events": [...] }.
    - Each event on the wire is exactly what the user consented to: the
      envelope attached at enqueue (collector.enqueue_event — machine hash,
      orchestrator / OS / Python versions, client timestamp), the event's
      own payload, and the queue's created_at. Nothing else is sent.
    - Retries transient failures (connection errors, 5xx, 429 with a short
      Retry-After) with exponential backoff (1s, 4s, 16s — 3 retries). A 429
      whose Retry-After exceeds that bounded backoff ends the run instead of
      retrying early; its events stay queued for a later Stop hook.
    - On 2xx, marks those ids as uploaded only when the reply is the
      function's JSON and ``accepted + rejected`` equals the batch size. Any
      other 2xx (a captive portal's HTML, a redirected POST) is a WARNING:
      the rows stay pending and the run stops, as on an outage. A verified
      2xx that reports ``rejected > 0`` is a WARNING with the counts; the
      rejected events are still marked uploaded (they cannot succeed on a
      retry).
    - An event that can never be sent is removed from the queue with a
      WARNING instead of blocking the head forever: one larger than a whole
      batch, not serializable as strict JSON (NaN / Infinity), queued
      without the envelope, of no opt-in category, of a withdrawn category,
      queued before its category's current grant, or refused by the server
      on its own (413; 400 other than ``batch_too_large``; a 500 whose
      database refused the row). A batch the server refuses so is halved
      until the event is found (the first half is sent now, the rest waits
      for the next batch); a lone refused 400 also ends the run, so a
      server-side fault removes at most one event per run.
    - On other 4xx (not 400/404/413/429) returns retryable=False and leaves
      the rows in the queue so the user can inspect them.
    - Never spawns background threads. The one caller is the Stop hook
      session-stop-telemetry-upload.sh/.ps1, which runs ``main()`` detached
      via ``python -m VCThelpers.telemetry``.

Gates (defence in depth — both must be on for anything to leave the machine):
    1. ``VCT_TELEMETRY`` (alias ``VIBECODED_TELEMETRY``) — the master
       switch, written to the orchestrator's ``.env``. Checked by the Stop
       hook before any Python starts (an explicit off in its environment or
       the ``.env`` wins), and again by ``_disabled()`` here. Off → nothing
       is uploaded, whatever is queued.
    2. Per-category consent in ``~/.vibecoded/config.json`` (``rl_data`` for
       the RL writer — the launcher's upload toggle). Checked at ENQUEUE:
       only events of a consented category ever enter the queue. Checked
       again here (``collector.EVENT_CATEGORY``): an event of no opt-in
       category, of a withdrawn category, or queued before its category's
       current grant (``consent.category_grant_times``) is removed, never
       sent. Withdrawing a category also discards its queued events at once
       (``consent.set_categories``).

Known limits:
    - A machine suspended mid-run for longer than _LOCK_STALE_SECONDS lets a
      second run break the lock, and both may POST the same rows.
    - Events carry no id the server could deduplicate on: a batch whose
      2xx arrives but whose ``mark_uploaded`` fails is sent again next run.

Endpoint:
    Default https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/telemetry
    (the deployed /telemetry edge function,
    launcher/supabase/functions/telemetry/index.ts).
    Override via VIBECODED_TELEMETRY_URL.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, fields
from pathlib import Path
from typing import List, Optional, Tuple

from .collector import EVENT_CATEGORY, TelemetryEvent, environment_allows
from .consent import OPTIN_CATEGORIES, category_grant_times
from .queue import TelemetryQueue, get_queue

log = logging.getLogger(__name__)

# Default = canonical Supabase project's functions URL. Matches the same
# pattern as licensing.rs (no DNS alias indirection — the project ID is
# already in the public AGPL source via launcher/supabase/config.toml,
# so URL secrecy is theatre per the 2026-05-06 security review).
# Override via VIBECODED_TELEMETRY_URL.
DEFAULT_URL = "https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/telemetry"
# Must stay at or below MAX_EVENTS_PER_BATCH (200) in
# launcher/supabase/functions/telemetry/index.ts (the function answers 400
# above it). Pinned by tests/test_telemetry_upload_e2e.py.
BATCH_SIZE = 100
# Byte budget for one POST body. MUST stay below MAX_BODY_BYTES (5 MiB) in
# launcher/supabase/functions/telemetry/index.ts — the function answers 413
# above it. 4 MiB leaves a 1 MiB margin. Pinned by
# tests/test_telemetry_upload_e2e.py, which reads the server constant.
MAX_BATCH_BYTES = 4 * 1024 * 1024
RETRY_DELAYS = (1.0, 4.0, 16.0)  # len = number of retries after the first try
# A server Retry-After longer than this is not clamped into an early retry:
# the bounded one-shot run stops and leaves the batch queued for a later Stop.
MAX_RETRY_AFTER = RETRY_DELAYS[-1]
REQUEST_TIMEOUT = 10.0
# One-shot run budget (main): no NEW batch starts after this many seconds.
# A batch already in flight finishes its own bounded retries (4 requests of
# at most REQUEST_TIMEOUT each + at most 3 * MAX_RETRY_AFTER of backoff), so
# one run ends within roughly 2.5 minutes in the worst case. The hook runs it
# detached, so this never delays the chat.
MAX_RUN_SECONDS = 60.0

# Where events are parked when the endpoint answers 404 (see upload_pending).
# `vct-cli telemetry pending` reads this same file (its path constants must
# match this one).
_PENDING_FILE = "telemetry_pending.jsonl"
# Single-flight marker for main(): Stop fires after every reply, and two
# overlapping runs would read and POST the same pending rows twice.
_LOCK_FILE = "telemetry_upload.lock"
# A lock older than this is a crashed run's leftover (a live run ends well
# within MAX_RUN_SECONDS + one batch's retries).
_LOCK_STALE_SECONDS = 600.0
# Written by the Stop hook when its environment turns telemetry off while the
# .env turns it on (vco_lib.telemetry_switch.STATUS_FILE_NAME — same name);
# a real run means it no longer holds, so main() removes it.
_STATUS_FILE = "telemetry_upload.status"
# The function's 400 for more events than it takes per batch: halve, never
# remove (no single event causes it).
_BATCH_TOO_LARGE = "batch_too_large"

_BODY_HEAD = b'{"events":['
_BODY_TAIL = b"]}"
# The envelope + payload fields a queued TelemetryEvent carries — the only
# fields of a queued row that are ever sent.
_EVENT_FIELDS = tuple(f.name for f in fields(TelemetryEvent))


@dataclass
class UploadResult:
    uploaded_count: int
    error: Optional[str] = None
    retryable: bool = False
    attempts: int = 0
    status_code: Optional[int] = None
    # Events the server answered 2xx for but did not store (its `rejected`).
    rejected_count: int = 0
    # Events removed from the queue because they can never be sent.
    dropped_count: int = 0
    # Set when the batch went through but not cleanly (rejected events,
    # an event refused as too large). Always logged at WARNING too.
    warning: Optional[str] = None


def _resolve_endpoint(explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    # Treat empty env var as "unset" so callers can clear it explicitly
    # (e.g. tests, or operators wanting the default behavior).
    env_url = os.environ.get("VIBECODED_TELEMETRY_URL", "").strip()
    return env_url or DEFAULT_URL


def _disabled() -> bool:
    """Return True iff telemetry is disabled for this process.

    Default-OFF, defence in depth: even if events were somehow enqueued, the
    uploader ships nothing unless its environment turns telemetry on
    (collector.environment_allows — the master switch rule of
    vco_lib.telemetry_switch: ``VCT_TELEMETRY`` or its alias says on and
    neither says off). The Stop hook resolves the full rule (environment +
    ``.env``) in shell and hands this process the resolved value.
    """
    return not environment_allows()


def _post_json(
    url: str,
    body: bytes,
    timeout: float,
) -> tuple[Optional[int], Optional[bytes], Optional[dict]]:
    """POST JSON. Returns (status_code, body_bytes, headers)."""
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "vibecoded-telemetry/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            hdrs = dict(resp.headers.items()) if resp.headers else {}
            return resp.status, data, hdrs
    except urllib.error.HTTPError as e:
        hdrs = dict(e.headers.items()) if getattr(e, "headers", None) else {}
        try:
            data = e.read()
        except Exception:
            data = b""
        return e.code, data, hdrs
    except urllib.error.URLError as e:
        log.debug("Telemetry upload URLError: %s", e)
        return None, None, None
    except (TimeoutError, OSError) as e:
        log.debug("Telemetry upload network error: %s", e)
        return None, None, None


def _parse_retry_after(headers: Optional[dict]) -> Optional[float]:
    if not headers:
        return None
    val = headers.get("Retry-After") or headers.get("retry-after")
    if not val:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _write_pending_jsonl(events: List[dict]) -> int:
    """Append events to ~/.vibecoded/telemetry_pending.jsonl (one JSON
    object per line). Returns count written.

    The 404 fallback: the endpoint answered "not found" (a mistyped
    VIBECODED_TELEMETRY_URL, or the function was removed). Instead of
    retrying forever, the events are parked on disk in their wire shape so
    the user can inspect exactly what would have been sent. Surfaced via
    `vct-cli telemetry pending`, which reads this same file (its path
    constants must match this one).
    """
    pending_dir = Path.home() / ".vibecoded"
    pending_dir.mkdir(parents=True, exist_ok=True)
    pending_path = pending_dir / _PENDING_FILE
    written = 0
    with pending_path.open("a", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, default=str, separators=(",", ":")) + "\n")
            written += 1
    return written


def _wire_event(row: dict) -> Optional[dict]:
    """The event the function receives for one queued row, or None when the
    row carries no envelope.

    Rows without one were queued before v0.2.111 by the RL writer, which then
    stored the bare payload; the function drops any event without a string
    ``machine_hash``, so sending them would only ship data to be discarded.

    ``created_at`` is the queue's epoch seconds rendered as ISO-8601: the
    function stores it in ``client_created_at timestamptz``, which rejects a
    bare number (and with it the whole batch insert).
    """
    stored = row.get("payload")
    if not isinstance(stored, dict):
        return None
    machine_hash = stored.get("machine_hash")
    if not isinstance(machine_hash, str) or not machine_hash:
        return None
    if not isinstance(stored.get("payload"), dict):
        return None
    wire: dict = {
        "event_type": row["event_type"],
        "created_at": _dt.datetime.fromtimestamp(
            float(row["created_at"]), tz=_dt.timezone.utc
        ).isoformat(),
    }
    for name in _EVENT_FIELDS:
        if name != "event_type" and name in stored:
            wire[name] = stored[name]
    return wire


def _reply_json(resp_body: Optional[bytes]) -> Optional[dict]:
    """The function's JSON reply object, or None when the body is not one."""
    try:
        data = json.loads(resp_body or b"")
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _count(value: object) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _response_counts(resp_body: Optional[bytes]) -> Tuple[Optional[int], Optional[int]]:
    """(accepted, rejected) from a 2xx body; None where the function's
    reply ``{"ok": true, "accepted": N, "rejected": M}`` does not say."""
    data = _reply_json(resp_body)
    if data is None or data.get("ok") is not True:
        return None, None
    return _count(data.get("accepted")), _count(data.get("rejected"))


def _refusal(status: int, resp_body: Optional[bytes]) -> Optional[str]:
    """Why the server refused THIS batch's content, or None when the answer
    is not such a refusal: 413 (too large); a 400 other than
    ``batch_too_large``; a 500 whose database refused the rows
    (``db_insert_failed`` with ``detail`` ``pg_4xx``). The batch is then
    halved until the refused event is found (_send_batch)."""
    data = _reply_json(resp_body) or {}
    error = str(data.get("error") or "")
    if status == 413:
        return "refused as too large (413)"
    if status == 400 and error != _BATCH_TOO_LARGE:
        return f"refused (400 {error or 'no reason given'})"
    if status == 500 and error == "db_insert_failed" and str(data.get("detail") or "").startswith("pg_4"):
        return f"refused at its database (500 {data.get('detail')})"
    return None


def upload_pending(
    endpoint: Optional[str] = None,
    *,
    batch_size: Optional[int] = None,
    queue: Optional[TelemetryQueue] = None,
    max_batch_bytes: Optional[int] = None,
) -> UploadResult:
    """Upload one batch of pending events.

    The batch is the longest run of oldest pending events whose body fits
    ``max_batch_bytes`` (default MAX_BATCH_BYTES) and ``batch_size``
    (default BATCH_SIZE). Events that can never be sent are removed on the
    way (see module docstring). Returns UploadResult regardless of outcome.
    Never raises.
    """
    if _disabled():
        return UploadResult(uploaded_count=0, error="telemetry_disabled", retryable=False)

    url = _resolve_endpoint(endpoint)
    q = queue or get_queue()
    if batch_size is None:
        batch_size = BATCH_SIZE
    if max_batch_bytes is None:
        max_batch_bytes = MAX_BATCH_BYTES

    pending: List[dict] = q.pending_events(limit=batch_size)
    if not pending:
        return UploadResult(uploaded_count=0)

    grants = category_grant_times()
    ids: List[int] = []
    events: List[dict] = []
    encoded: List[bytes] = []
    unsendable: List[int] = []
    frame = len(_BODY_HEAD) + len(_BODY_TAIL)
    size = frame
    for row in pending:
        etype = row["event_type"]
        category = EVENT_CATEGORY.get(etype)
        if category not in OPTIN_CATEGORIES:
            log.warning(
                "telemetry: removing queued event %s: event type %r has no "
                "opt-in consent category (collector.EVENT_CATEGORY), so it is "
                "never uploaded",
                row["id"], etype,
            )
            unsendable.append(row["id"])
            continue
        if category not in grants:
            log.warning(
                "telemetry: removing queued event %s (%s): consent %r was withdrawn",
                row["id"], etype, category,
            )
            unsendable.append(row["id"])
            continue
        if float(row["created_at"]) < grants[category]:
            log.warning(
                "telemetry: removing queued event %s (%s): queued before consent "
                "%r was last granted",
                row["id"], etype, category,
            )
            unsendable.append(row["id"])
            continue
        wire = _wire_event(row)
        if wire is None:
            log.warning(
                "telemetry: removing queued event %s (%s): it has no telemetry "
                "envelope (queued before v0.2.111) and the server would drop it",
                row["id"], row["event_type"],
            )
            unsendable.append(row["id"])
            continue
        try:
            # Strict JSON: the function's req.json() refuses NaN / Infinity
            # with a 400 for the whole batch.
            raw = json.dumps(
                wire, separators=(",", ":"), default=str, allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as e:
            log.warning("telemetry: removing queued event %s: not serializable (%s)", row["id"], e)
            unsendable.append(row["id"])
            continue
        if frame + len(raw) > max_batch_bytes:
            log.warning(
                "telemetry: removing queued event %s (%s): %d bytes is over the "
                "%d-byte upload batch cap, so it could never be sent",
                row["id"], row["event_type"], len(raw), max_batch_bytes,
            )
            unsendable.append(row["id"])
            continue
        extra = len(raw) + (1 if encoded else 0)  # the "," separator
        if size + extra > max_batch_bytes:
            break  # the next batch starts with this event
        ids.append(row["id"])
        events.append(wire)
        encoded.append(raw)
        size += extra

    dropped = q.remove(unsendable) if unsendable else 0
    if not encoded:
        return UploadResult(uploaded_count=0, dropped_count=dropped)
    result = _send_batch(url, q, ids, events, encoded)
    result.dropped_count += dropped
    return result


def _send_batch(
    url: str,
    q: TelemetryQueue,
    ids: List[int],
    events: List[dict],
    encoded: List[bytes],
) -> UploadResult:
    """POST one packed batch with retries; settle the queue rows."""
    body = _BODY_HEAD + b",".join(encoded) + _BODY_TAIL

    attempts = 0
    total_attempts = 1 + len(RETRY_DELAYS)
    last_status: Optional[int] = None
    last_error: Optional[str] = None

    for i in range(total_attempts):
        attempts += 1
        status, resp_body, headers = _post_json(url, body, REQUEST_TIMEOUT)
        last_status = status

        # Network-level failure → retryable.
        if status is None:
            last_error = "network_error"
            if i < total_attempts - 1:
                time.sleep(RETRY_DELAYS[i])
                continue
            return UploadResult(
                uploaded_count=0,
                error=last_error,
                retryable=True,
                attempts=attempts,
                status_code=None,
            )

        # 2xx: a success only when the reply is the function's and its counts
        # cover the batch. Anything else (a captive portal's HTML, a POST a
        # redirect turned into a GET) proves nothing was stored: the rows
        # stay pending and the run stops, as on an outage.
        if 200 <= status < 300:
            accepted, rejected = _response_counts(resp_body)
            if accepted is None or rejected is None or accepted + rejected != len(ids):
                log.warning(
                    "telemetry: the endpoint answered %d but its reply does not "
                    "confirm the %d events (accepted=%s, rejected=%s); they stay "
                    "queued",
                    status, len(ids), accepted, rejected,
                )
                return UploadResult(
                    uploaded_count=0,
                    error="unverified_response",
                    retryable=True,
                    attempts=attempts,
                    status_code=status,
                )
            marked = q.mark_uploaded(ids)
            warning = None
            if rejected > 0:
                warning = f"server_rejected: {rejected} of {len(ids)} events"
                log.warning(
                    "telemetry: the server stored %d and rejected %d of %d events "
                    "(unknown event_type or no machine_hash); rejected events are "
                    "not retried",
                    accepted, rejected, len(ids),
                )
            return UploadResult(
                uploaded_count=marked,
                error=None,
                retryable=False,
                attempts=attempts,
                status_code=status,
                rejected_count=rejected,
                warning=warning,
            )

        # The server refused this batch's CONTENT (_refusal). A lone event is
        # removed with a warning (it can never be sent); a batch is halved and
        # the first half sent now — the rest stays pending for the next batch —
        # so the refused event is found and nothing blocks the head forever.
        # A lone 400 also ends the run (error set): a server-side fault that
        # refuses everything costs at most one event per run.
        refusal = _refusal(status, resp_body)
        if refusal is None and status == 400 and len(ids) > 1:
            refusal = "refused (400 batch_too_large)"  # halve; never a removal
        if refusal is not None and len(ids) > 1:
            half = len(ids) // 2
            log.warning(
                "telemetry: the server %s a %d-event batch (%d bytes); retrying "
                "with %d events",
                refusal, len(ids), len(body), half,
            )
            result = _send_batch(url, q, ids[:half], events[:half], encoded[:half])
            result.attempts += attempts
            return result
        if refusal is not None:
            removed = q.remove(ids)
            log.warning(
                "telemetry: the server %s event %s (%d bytes); removed it from "
                "the queue",
                refusal, ids[0], len(body),
            )
            return UploadResult(
                uploaded_count=0,
                error=f"event_refused_{status}" if status != 413 else None,
                retryable=False,
                attempts=attempts,
                status_code=status,
                dropped_count=removed,
                warning=(
                    "payload_too_large: removed 1 event" if status == 413
                    else f"event_refused_{status}: removed 1 event"
                ),
            )

        # Rate-limited.
        if status == 429:
            last_error = "rate_limited"
            retry_after = _parse_retry_after(headers)
            if retry_after is not None and retry_after > MAX_RETRY_AFTER:
                log.info(
                    "telemetry: server asked for a %.0f-second cooldown; this "
                    "bounded run stops and the batch stays queued",
                    retry_after,
                )
                return UploadResult(
                    uploaded_count=0,
                    error=last_error,
                    retryable=True,
                    attempts=attempts,
                    status_code=status,
                )
            if i < total_attempts - 1:
                delay = retry_after if retry_after is not None else RETRY_DELAYS[i]
                time.sleep(min(max(0.0, delay), MAX_RETRY_AFTER))
                continue
            return UploadResult(
                uploaded_count=0,
                error=last_error,
                retryable=True,
                attempts=attempts,
                status_code=status,
            )

        # Server errors → retryable.
        if 500 <= status < 600:
            last_error = f"server_error_{status}"
            if i < total_attempts - 1:
                time.sleep(RETRY_DELAYS[i])
                continue
            return UploadResult(
                uploaded_count=0,
                error=last_error,
                retryable=True,
                attempts=attempts,
                status_code=status,
            )

        # 404: the URL answers "not found" — a mistyped
        # VIBECODED_TELEMETRY_URL, or the function was removed. Park the
        # events in the pending file (inspectable via `vct-cli telemetry
        # pending`) and mark them uploaded so they don't retry forever.
        # Distinct error code so callers can tell it from a real upload.
        if status == 404:
            try:
                _write_pending_jsonl(events)
                marked = q.mark_uploaded(ids)
                return UploadResult(
                    uploaded_count=marked,
                    error="endpoint_not_found",
                    retryable=False,
                    attempts=attempts,
                    status_code=status,
                )
            except OSError as e:
                log.debug("Telemetry pending-file write failed (404 fallback): %s", e)
                # Fall through to the generic 4xx path below so the queue
                # doesn't lose events silently.

        # Other 4xx (401 / 403 / 405 ..., or a lone batch_too_large): do NOT
        # retry and remove nothing — the refusal is not about one event (an
        # auth wall, a proxy). Leave events in queue so the user can inspect
        # via the dashboard CLI.
        body_snippet = ""
        if resp_body:
            try:
                body_snippet = resp_body.decode("utf-8", errors="replace")[:200]
            except Exception:
                body_snippet = "<unparseable>"
        last_error = f"client_error_{status}: {body_snippet}"
        return UploadResult(
            uploaded_count=0,
            error=last_error,
            retryable=False,
            attempts=attempts,
            status_code=status,
        )

    # Should be unreachable, but keep a defensive return.
    return UploadResult(
        uploaded_count=0,
        error=last_error or "unknown",
        retryable=True,
        attempts=attempts,
        status_code=last_status,
    )


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None


def _acquire_run_lock() -> Tuple[Optional[Path], str]:
    """Create the single-flight marker holding this run's owner token.

    Returns ``(lock, token)`` when this run holds it, else ``(None, why)``:
    ``"busy"`` when another run holds it, or the reason the lock could not
    be created. A lock older than _LOCK_STALE_SECONDS is broken only if it
    is still the same stale lock just before the unlink, and the new lock
    is re-read after creation: a run that finds another's token there backs
    off without touching it.
    """
    lock = Path.home() / ".vibecoded" / _LOCK_FILE
    token = f"{os.getpid()}:{secrets.token_hex(8)}"
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return None, f"cannot create {lock.parent}: {e}"
    for attempt in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if attempt or not _break_stale_lock(lock):
                return None, "busy"
            continue
        except OSError as e:
            return None, f"cannot create {lock}: {e}"
        try:
            os.write(fd, token.encode("ascii"))
        finally:
            os.close(fd)
        if _read_text(lock) != token:
            return None, "busy"  # another run broke this lock and took it
        return lock, token
    return None, "busy"


def _break_stale_lock(lock: Path) -> bool:
    """Remove ``lock`` if it is stale, re-checking it right before the unlink.
    False when it is fresh, or changed under us (another run took it)."""
    try:
        first = lock.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if time.time() - first.st_mtime < _LOCK_STALE_SECONDS:
        return False
    owner = _read_text(lock)
    try:
        again = lock.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if (again.st_mtime_ns, again.st_size) != (first.st_mtime_ns, first.st_size) or _read_text(lock) != owner:
        return False
    try:
        lock.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return False
    log.warning("telemetry: broke a stale upload lock (owner %s)", owner)
    return True


def _release_run_lock(lock: Path, token: str) -> None:
    """Unlink the lock only while it still holds THIS run's token."""
    if _read_text(lock) == token:
        try:
            lock.unlink()
        except OSError:
            pass


def _clear_status_file() -> None:
    """A real run means the hook's "turned off by your shell environment"
    status no longer holds (see _STATUS_FILE)."""
    try:
        (Path.home() / ".vibecoded" / _STATUS_FILE).unlink()
    except OSError:
        pass


def main(max_seconds: float = MAX_RUN_SECONDS) -> int:
    """One-shot upload — the Stop hook's entry point (`python -m VCThelpers.telemetry`).

    Uploads batches until the queue is empty, a batch fails, or
    ``max_seconds`` have passed (see MAX_RUN_SECONDS for the full bound),
    then purges rows uploaded more than a week ago and removes the pending
    marker when nothing is left to send. Single-flight via
    ~/.vibecoded/telemetry_upload.lock. Logs to stderr (the hook sends it to
    .claude/logs/telemetry_upload.log). Always returns 0: a failed upload
    leaves its events queued for the next run.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if _disabled():
        log.info("telemetry upload skipped: VCT_TELEMETRY is not on")
        return 0
    lock, token = _acquire_run_lock()
    if lock is None:
        if token == "busy":
            log.info("telemetry upload skipped: another upload is running")
        else:
            log.warning("telemetry upload skipped: the run lock could not be created (%s)", token)
        return 0
    try:
        _clear_status_file()
        q = get_queue()
        started = time.monotonic()
        sent = rejected = dropped = 0
        while True:
            result = upload_pending(queue=q)
            sent += result.uploaded_count
            rejected += result.rejected_count
            dropped += result.dropped_count
            if result.error:
                log.warning(
                    "telemetry upload stopped: %s (retryable=%s); the rest stays queued",
                    result.error, result.retryable,
                )
                break
            if result.uploaded_count == 0 and result.dropped_count == 0:
                break  # queue empty
            if time.monotonic() - started >= max_seconds:
                log.info("telemetry upload: run budget reached; the rest goes next time")
                break
        q.cleanup_old()
        q.clear_pending_marker_if_empty()
        log.info(
            "telemetry upload done: %d sent, %d of them rejected by the server, "
            "%d removed as unsendable",
            sent, rejected, dropped,
        )
    except Exception as e:  # noqa: BLE001 — a one-shot run never raises
        log.warning("telemetry upload failed: %s", e)
    finally:
        _release_run_lock(lock, token)
    return 0
