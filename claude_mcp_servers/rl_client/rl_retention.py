# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""RL-5 (v0.2.73) — bounded retention / GC for the ``rl_events`` store.

Background
----------
Pre-v0.2.47 the RL corpus lived in a flat JSONL file
(``~/.claude/retrieval_rl_data/rl_events.jsonl``) that hit **700 MB** in
practice — every retrieval event carries per-node 1024-dim embeddings and the
v0.2.71 dual-log fan-out *doubles* the row rate (a second slot-suffixed event
per retrieval). v0.2.47 moved the corpus into launcher.db's ``rl_events`` table
(queryable, indexed) but the table is **append-only**: ``insert_rl_event`` only
ever appends, and there is no prune path. So the same unbounded-growth hazard
migrated from a JSONL file to a SQLite table (worse in one respect — SQLite
never returns freed pages to the OS without a VACUUM).

This module is the **Python-side retention DRIVER**. The actual row-deletion is
performed hub-side (single-writer rule: Python never opens launcher.db
directly), so the driver:

  1. Decides *whether* a prune is due (cadence throttle — we do not prune on
     every event, that would hammer the hub) and *what* the cutoff should be
     (age-based OR row-count-based, whichever bound is configured, both applied
     when both are set).
  2. Computes the **in-flight-citation protection floor** so a retrieval event
     whose citation has not yet been drained is NEVER pruned out from under an
     in-flight citation-drain (RL-4's terminal-session floor keeps pending
     files alive for up to an hour; a retention pass that deleted the paired
     retrieval event would orphan the citation and corrupt the (retrieval,
     citation) training pair).
  3. Calls the hub prune route (``hub_writer.post_rl_prune``) with the resolved
     cutoff. Soft-fail throughout: a down hub, a missing prune route (older
     hub binary), or any transport error leaves the corpus untouched and the
     search path unaffected.

Boundary note (v0.2.73 RL-5)
----------------------------
The hub-side DELETE route (``POST /api/v1/rl/events/prune``) + the launcher-core
``Db::prune_rl_events`` DB method are Rust and landed TOGETHER with this module in
v0.2.73 (RL-5 / SPEC-1). This module talks to the route through
``hub_writer.post_rl_prune`` and still degrades gracefully (returns a skipped
result) when the route is absent — which now only happens against an OLDER hub
binary (pre-v0.2.73), not a same-release sequencing gap.

Archive-then-delete (R1, v0.2.91)
--------------------------------
The hub-side prune is no longer a bare DELETE. Every row it removes is first
written to a compressed, loader-readable sidecar (gzip JSONL in hub-row shape),
fsynced and read back for verification — the row count AND the SHA-256 of the
bytes must match what was written (v0.2.107) — BEFORE the DELETE runs, which
then removes exactly the ids that were archived; a failed archive ABORTS the
batch, leaving its rows untouched. Retrieval↔citation
pairs are kept together (the victim set is completed by ``task_id`` group), so a
prune can never split a training pair across the boundary.

Nothing about that changes THIS driver's contract: it still only decides *when*
to prune and *what* cutoff to send. The archive is enforced by the deletion
authority itself (``Db::prune_rl_events``), so no caller — this driver, a manual
curl, rl-doctor, or a future driver edit — can reach a DELETE without one.
Read the archives back with ``vco_lib.rl_archive`` (library or
``python -m vco_lib.rl_archive``).

Config (env, all optional — sane defaults when unset)
----------------------------------------------------
  * ``RL_EVENTS_RETENTION_MAX_AGE_DAYS``  — delete events older than N days.
    Default ``90``. ``0`` / negative disables the age bound. This is the knob to
    raise (or zero out) when you want to keep a longer corpus on disk; it is read
    fresh on every pass, so setting it in the project's ``.claude/env`` /
    ``.claude/settings.json`` ``env`` takes effect without a restart of anything
    but the MCP subprocess that hosts the writer.
  * ``RL_EVENTS_RETENTION_MAX_ROWS``      — keep at most N most-recent rows.
    Default ``0`` (row-count bound disabled; age is the primary bound). When
    set, the hub keeps the newest N and deletes the rest.
  * ``RL_EVENTS_RETENTION_DISABLED``      — truthy → never prune (opt-out for
    users who want the full corpus, e.g. offline-training operators).
  * ``RL_EVENTS_RETENTION_MIN_INTERVAL_S`` — minimum seconds between prune
    passes for one process. Default ``3600`` (hourly). Throttle only; a fresh
    process always allows the first pass.
  * ``RL_EVENTS_ARCHIVE_DIR``             — where the prune writes its archive
    sidecars. Read HUB-SIDE (the process that owns launcher.db), not here.
    Default ``<VCT_STATE_DIR or ~/.vct>/rl_archive``.
  * ``RL_EVENTS_PRUNE_MAX_TASKS_PER_PASS`` — how many task GROUPS one archive
    BATCH may move (default 500, oldest-first). Also HUB-SIDE. It bounds the
    archive's in-memory row set, so a long-neglected corpus is never
    materialized at once.
  * ``RL_EVENTS_PRUNE_MAX_BATCHES_PER_PASS`` — how many such batches one prune
    request runs (default 20, so one pass moves up to 10,000 groups; v0.2.107).
    Also HUB-SIDE. With one batch per hourly pass the prune moved fewer rows a
    day than a busy install writes; 20 keeps up with tens of thousands of rows
    a day. After a pass that deleted rows the hub hands the freed pages back
    to the file system when the DB was created with incremental auto-vacuum
    (every launcher.db created since v0.2.107; an older one keeps its size and
    reuses the pages until one full ``VACUUM``).
"""
from __future__ import annotations

import logging
import os
import time
from typing import Optional

from vco_lib.env_values import env_float, env_int

logger = logging.getLogger(__name__)

# ── defaults ────────────────────────────────────────────────────────────
_DEFAULT_MAX_AGE_DAYS = 90
_DEFAULT_MAX_ROWS = 0  # 0 = disabled (age is the primary bound)
_DEFAULT_MIN_INTERVAL_S = 3600.0  # hourly cadence throttle

# The in-flight-citation protection window. A retrieval event younger than this
# may still have an un-drained citation. The age bound is clamped so the cutoff
# is NEVER more recent than (now - the floor), regardless of how small
# MAX_AGE_DAYS is set. v0.2.102 W6-RL2: pending citations no longer expire
# after an hour — they wait for their chat's end, and the citation collector
# removes an abandoned one only after ``RL_CITATION_ABANDONED_DAYS`` without a
# transcript write — so the floor is that bound plus a day of headroom
# (:func:`_inflight_protect_seconds`). This constant is only its lower limit.
# (A chat that keeps writing for longer than that bound can still hold a
# citation older than the floor; under the default 90-day age bound that never
# matters.)
_INFLIGHT_PROTECT_SECONDS = 6 * 3600.0
_INFLIGHT_HEADROOM_SECONDS = 86400.0


def _inflight_protect_seconds() -> float:
    """The in-flight floor: the citation collector's abandoned-file bound
    (one home: ``citation_pending.abandoned_after_seconds``) plus a day,
    never below :data:`_INFLIGHT_PROTECT_SECONDS`."""
    from .citation_pending import abandoned_after_seconds  # noqa: PLC0415

    return max(_INFLIGHT_PROTECT_SECONDS,
               abandoned_after_seconds() + _INFLIGHT_HEADROOM_SECONDS)

_ENV_MAX_AGE_DAYS = "RL_EVENTS_RETENTION_MAX_AGE_DAYS"
_ENV_MAX_ROWS = "RL_EVENTS_RETENTION_MAX_ROWS"
_ENV_DISABLED = "RL_EVENTS_RETENTION_DISABLED"
_ENV_MIN_INTERVAL_S = "RL_EVENTS_RETENTION_MIN_INTERVAL_S"

# Per-process throttle state. Module-level so a long-lived MCP subprocess only
# prunes on the configured cadence, not on every event write.
_last_prune_ts: float = 0.0


def _truthy(v: Optional[str]) -> bool:
    return (v or "").strip().lower() in ("true", "1", "yes", "on")


def retention_disabled() -> bool:
    """True iff the user opted out of retention entirely."""
    return _truthy(os.environ.get(_ENV_DISABLED))


class RetentionPlan:
    """Resolved prune parameters for one pass. Pure data — no I/O."""

    __slots__ = ("cutoff_ms", "max_rows", "reason")

    def __init__(self, cutoff_ms: Optional[int], max_rows: Optional[int], reason: str) -> None:
        # Delete events with ts_ms < cutoff_ms (age bound). None → no age bound.
        self.cutoff_ms = cutoff_ms
        # Keep at most this many most-recent rows (row-count bound). None/0 →
        # no row-count bound.
        self.max_rows = max_rows
        # Human-readable why (for logs / rl-doctor). Never carries user data.
        self.reason = reason

    def is_noop(self) -> bool:
        return self.cutoff_ms is None and not self.max_rows


def compute_retention_plan(now_ms: Optional[int] = None) -> RetentionPlan:
    """Resolve the age + row-count cutoffs from env, applying the in-flight floor.

    The age cutoff is CLAMPED so it is never more recent than
    ``now - _inflight_protect_seconds()`` — even if the user sets
    ``RL_EVENTS_RETENTION_MAX_AGE_DAYS=0.001`` the retention pass will not delete
    an event that could still have an un-drained citation. ``now_ms`` is
    injectable for tests.
    """
    now = now_ms if now_ms is not None else int(time.time() * 1000)

    # Any int: 0 / negative is the documented "bound disabled" setting.
    max_age_days = env_int(_ENV_MAX_AGE_DAYS, _DEFAULT_MAX_AGE_DAYS)
    max_rows = env_int(_ENV_MAX_ROWS, _DEFAULT_MAX_ROWS)

    cutoff_ms: Optional[int] = None
    reasons = []
    if max_age_days > 0:
        cutoff_ms = now - max_age_days * 86_400_000
        reasons.append(f"age>{max_age_days}d")

    # In-flight protection floor: never let the cutoff cross into the window
    # where a citation might still be pending. This bounds the age cutoff from
    # ABOVE (more recent) — a too-aggressive age setting is silently made safe.
    inflight_floor_ms = now - int(_inflight_protect_seconds() * 1000)
    if cutoff_ms is not None and cutoff_ms > inflight_floor_ms:
        cutoff_ms = inflight_floor_ms
        reasons.append("clamped-to-inflight-floor")

    row_bound: Optional[int] = max_rows if max_rows and max_rows > 0 else None
    if row_bound is not None:
        reasons.append(f"rows>{row_bound}")

    return RetentionPlan(
        cutoff_ms=cutoff_ms,
        max_rows=row_bound,
        reason=",".join(reasons) or "noop",
    )


def _throttle_ready(min_interval_s: float, now: float) -> bool:
    """True iff enough time has passed since the last prune in this process."""
    global _last_prune_ts
    if _last_prune_ts <= 0.0:
        return True  # first pass in this process always allowed
    return (now - _last_prune_ts) >= min_interval_s


def maybe_run_retention(
    *,
    project_id: Optional[str] = None,
    force: bool = False,
    now_ms: Optional[int] = None,
    prune_fn=None,
    scope: Optional[str] = None,
) -> dict:
    """Run one retention pass if due. Soft-fail. Returns a small status dict.

    The status dict is JSON-safe and carries NO user data (only counts +
    tags): ``{"ran": bool, "skipped": str|None, "deleted": int|None,
    "reason": str}`` — consumed by rl-doctor (RL-12) so a Pro user can see the
    corpus is being bounded.

    Args:
        project_id: The session's project; when set the hub prunes only that
            project's rows. None (the project is unknown) → only the rows
            nobody can answer for are pruned: no project, or one no longer
            registered. Every registered project keeps its own settings.
        scope: Overrides the scope the request names (``"all"`` for the manual
            ``rl_doctor.py --prune``: the whole machine).
        force: Bypass the cadence throttle (rl-doctor / manual invocation).
        now_ms: Injectable clock for tests.
        prune_fn: Override the hub prune callable (tests). Defaults to
            ``hub_writer.post_rl_prune``.
    """
    global _last_prune_ts

    if retention_disabled():
        return {"ran": False, "skipped": "disabled", "deleted": None, "reason": "opt-out"}

    now_s = (now_ms / 1000.0) if now_ms is not None else time.time()
    min_interval_s = env_float(_ENV_MIN_INTERVAL_S, _DEFAULT_MIN_INTERVAL_S)
    if not force and not _throttle_ready(min_interval_s, now_s):
        return {"ran": False, "skipped": "throttled", "deleted": None, "reason": "cadence"}

    plan = compute_retention_plan(now_ms=now_ms)
    if plan.is_noop():
        # Even a no-op consumes the throttle so we don't recompute every event.
        _last_prune_ts = now_s
        return {"ran": False, "skipped": "noop", "deleted": None, "reason": plan.reason}

    if prune_fn is None:
        try:
            from .hub_writer import post_rl_prune as prune_fn  # type: ignore
        except Exception as exc:  # noqa: BLE001
            logger.debug("maybe_run_retention: hub prune import failed (%s)", exc)
            return {"ran": False, "skipped": "no_prune_route", "deleted": None, "reason": plan.reason}

    # Mark the throttle BEFORE the call so a slow/failing hub can't cause a
    # tight retry loop across successive events.
    _last_prune_ts = now_s
    try:
        result = prune_fn(
            cutoff_ms=plan.cutoff_ms,
            max_rows=plan.max_rows,
            project_id=project_id,
            scope=scope or ("project" if project_id else "unowned"),
        )
    except Exception as exc:  # noqa: BLE001 — retention never breaks the caller
        logger.debug("maybe_run_retention: prune call raised (%s)", exc)
        return {"ran": False, "skipped": "prune_error", "deleted": None, "reason": plan.reason}

    if result is None:
        # Route absent on this hub binary (older hub) → graceful skip.
        return {"ran": False, "skipped": "route_unsupported", "deleted": None, "reason": plan.reason}

    deleted = None
    if isinstance(result, dict):
        deleted = result.get("deleted")
    logger.debug("maybe_run_retention: pruned %s rows (%s)", deleted, plan.reason)
    return {"ran": True, "skipped": None, "deleted": deleted, "reason": plan.reason}


def _reset_throttle_for_test() -> None:
    """Test hook — reset the per-process throttle state."""
    global _last_prune_ts
    _last_prune_ts = 0.0


__all__ = [
    "RetentionPlan",
    "compute_retention_plan",
    "maybe_run_retention",
    "retention_disabled",
]
