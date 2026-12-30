# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE emitter home for UPDATE_DEFERRED read-modify-write cycles (v0.2.83).

``UPDATE_DEFERRED.{md,json}`` has many writer families: ``install.py`` (via
:class:`vco_lib.install_deferral_flow.InstallDeferralFlow`), ``project_init``,
several Rust emitters, and detached background children (the P7 code-graph
resync driver, the embedding-failure path). Before v0.2.83 every non-install
writer hand-rolled the same triplet::

    from vco_lib.deferral_report import DeferralEntry, DeferralReport
    report = DeferralReport.read(folder)
    report.add_entry(DeferralEntry(...))     # or report.mark_resolved(cid)
    report.write(folder)

Two problems the user directed us to fix (INVESTIGATION Track B, B-F1):

1. **One-home modularity** — the triplet was duplicated across
   ``hard_cut``, ``embedding_service``, ``codegraph_resync``, and ~20 sites
   in ``project_init``. A change to the read/write contract had to be made in
   every copy.

2. **Concurrent-writer atomicity** — ``DeferralReport`` has NO locking. A
   detached child that read-modify-writes the file while ``install.py``'s
   ``finalize()`` does its own late-merge + single write can interleave and
   drop entries (the real race; the "sequential clobber" claim was wrong —
   see the investigation's correction #3). The fix is one exclusive file
   lock, held around the read → mutate → write, shared by EVERY writer.

This module is that shared home. :func:`locked_report` acquires the process-
shared file lock on ``<folder>/.claude/context/.update-deferred.lock`` (via
:func:`vco_lib.atomic.exclusive_file_lock` — real ``flock`` on POSIX,
best-effort no-lock on Windows), reads the current report, yields it for
mutation, and writes it back BEFORE releasing the lock. Callers must keep
their locked-report use FLAT — never enter :func:`locked_report` while already
inside one (the lock is not re-entrant across the same file; a nested acquire
would block forever on POSIX).

``vco_lib`` is part of every healthy install, so imports here are module-top
and LOUD-FAIL (an ``ImportError`` means a broken install — it must reach the
user, never a silent inline-copy degrade). The only local imports are inside
``record_auto_resolution`` for the stdlib logging bits, which are always
present.

B-F9: every auto-resolution (a VCO update deciding a deferred condition is now
provably safe to fix) MUST leave a visible trail —
:func:`record_auto_resolution` writes a loud log line AND appends a parseable
JSONL row to ``<folder>/.claude/logs/auto-resolutions.jsonl`` (``.claude/logs``
is git-ignored / user-owned — safe to write). No silent mutations.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from vco_lib.atomic import exclusive_file_lock
from vco_lib.deferral_report import DeferralEntry, DeferralReport

logger = logging.getLogger(__name__)

#: The shared lock token for the deferral read-modify-write cycle, relative to
#: a managed project folder. Sits beside ``UPDATE_DEFERRED.{md,json}`` under
#: ``.claude/context/`` — which is git-ignored (matching UPDATE_DEFERRED.md's
#: posture), so the lockfile never enters version control.
LOCK_REL = Path(".claude") / "context" / ".update-deferred.lock"

#: Where auto-resolution records land, relative to a managed project folder.
#: ``.claude/logs`` is in the USER_OWNED_PATHS set and git-ignored, so the
#: JSONL trail is safe to write and survives bundle updates.
_AUTO_RESOLUTIONS_REL = Path(".claude") / "logs" / "auto-resolutions.jsonl"


def _log(log: Any, level: str, msg: str) -> None:
    """Emit ``msg`` at ``level`` via the caller's logger (if given) else ours.

    ``log`` may be a stdlib ``logging.Logger`` (has the level methods) — the
    common case — OR a PLAIN CALLABLE (e.g. ``project_init._log_auto``, which
    all 8 producer call-sites pass). A plain function has no ``.info`` attribute,
    so the historical ``getattr(target, level, target.info)`` evaluated its
    ``target.info`` DEFAULT eagerly and raised ``AttributeError`` before
    ``getattr`` ran — silently dropping the loud line to the handler-less module
    logger. The callable-first branch fixes that: a plain callable is invoked
    directly with the message; only a real Logger (or falsy → module logger)
    takes the ``getattr(..., level)`` path. A logging failure is swallowed: a
    deferral write must never break on a log line.
    """
    if callable(log) and not isinstance(log, logging.Logger):
        # Plain callable (e.g. a one-arg log function). Call it with the message.
        try:
            log(msg)
        except Exception:  # noqa: BLE001 — logging must never raise into the caller
            try:
                logger.info(msg)
            except Exception:  # noqa: BLE001
                pass
        return
    target = log if log is not None else logger
    try:
        _level_method = getattr(target, level, None)
        if _level_method is not None:
            _level_method(msg)
        else:
            target.info(msg)
    except Exception:  # noqa: BLE001 — logging must never raise into the caller
        try:
            logger.info(msg)
        except Exception:  # noqa: BLE001
            pass


@contextmanager
def locked_report(folder: Path, *, lock_timeout_s: Optional[float] = None,
                  gate: Optional["WriteGate"] = None) -> Iterator[DeferralReport]:
    """Read → yield → write the deferral report under the shared file lock.

    The whole cycle runs inside the exclusive lock on
    ``<folder>/.claude/context/.update-deferred.lock`` so a concurrent writer
    (detached child vs install run) cannot interleave a read/write pair and
    drop entries. The report is READ after the lock is held (so it reflects
    any prior writer's committed state) and WRITTEN before the lock releases.

    Usage::

        with locked_report(folder) as report:
            report.add_entry(DeferralEntry(...))
            # or report.mark_resolved("some_cid")
        # write + lock-release happen here, automatically.

    The report's :meth:`DeferralReport.write` decides file presence: entries
    present ⇒ ``UPDATE_DEFERRED.{md,json}`` written + CLAUDE.md reminder
    injected when at least one entry is actionable (an existing reminder is
    stripped when none is); no entries ⇒ both files deleted + reminder stripped.

    NOT re-entrant: never call :func:`locked_report` (or any function here
    that uses it — :func:`emit`, :func:`emit_entries`,
    :func:`resolve_conditions`) from inside another ``locked_report`` block on
    the SAME folder; on POSIX the nested ``flock(LOCK_EX)`` would deadlock the
    process against itself. Keep call-sites flat.

    Args:
        folder: The managed project folder (contains ``.claude/``).
        lock_timeout_s: ``None`` waits for the lock; a number bounds the wait
            (:class:`vco_lib.atomic.LockTimeout` past it, nothing read or
            written) — R9 H7, for callers that must never stall.
        gate: a caller that may change nothing passes a :class:`WriteGate`
            and clears ``gate.write`` — the report is then not rewritten
            (its render carries a fresh ``generated_at``, R10 J4).

    Yields:
        A :class:`DeferralReport` seeded from the on-disk state, ready to
        mutate. The write is performed on exit.
    """
    from vco_lib import probe_bound

    folder = Path(folder)
    with exclusive_file_lock(folder / LOCK_REL, timeout_s=lock_timeout_s):
        report = DeferralReport.read(folder)
        yield report
        # v0.2.106 review C-M3: a doctor probe the doctor has given up on
        # (its per-check bound ran out) never writes the ledger afterwards.
        if (gate is None or gate.write) and not probe_bound.cancelled():
            report.write(folder)
            if gate is not None:
                gate.wrote = True


class WriteGate:
    """:func:`locked_report`'s ``gate``: clear ``write`` inside the block when
    nothing changed, and the report is not rewritten."""

    __slots__ = ("write", "wrote")

    def __init__(self) -> None:
        self.write = True
        #: set by :func:`locked_report` once the report WAS written (a
        #: cancelled doctor probe's block writes nothing — review L10)
        self.wrote = False


def _first_detected(prior: Optional[DeferralEntry], entry: DeferralEntry) -> DeferralEntry:
    """``entry`` carrying ``prior``'s ``detected_at`` when ``prior`` is the SAME
    condition (same ``condition_id`` and the same ``dismiss_fields`` — the
    registry's "what makes it the same state" values). A re-emission then
    says since when the condition holds, not when it was last noticed.

    The on-disk re-probe annotation (``probe_status``) is carried over too when
    the caller-built ``entry`` leaves it unset: the re-probe pass stamps that
    field on disk, but a caller rebuilding an entry from scratch knows nothing
    about it. Without the carry-over a genuinely-unchanged re-emission compares
    UNEQUAL to the on-disk entry (``prior == entry`` fails), so the ledger is
    rewritten — dropping the annotation and churning the top-level
    ``generated_at`` — and the next probe pass restores the same value: a pure
    no-op write. The probe pass still refreshes the value later, so it can
    never go stale."""
    if prior is None or prior.condition_id != entry.condition_id:
        return entry
    if dict(prior.dismiss_fields or {}) != dict(entry.dismiss_fields or {}):
        return entry
    if entry.probe_status is None and prior.probe_status is not None:
        entry = replace(entry, probe_status=prior.probe_status)
    return replace(entry, detected_at=prior.detected_at)


def emit_entries(
    folder: Path,
    entries: Sequence[DeferralEntry],
    *,
    log: Any = None,
    lock_timeout_s: Optional[float] = None,
    keep_first_detected: bool = False,
) -> bool:
    """Add ``entries`` to the on-disk report under the shared lock.

    Pre-existing FOREIGN entries (any condition the caller did not just add)
    are PRESERVED — this reads the current report and only adds/overwrites the
    given entries' condition IDs (``DeferralReport.add_entry`` is last-write-
    wins per condition_id). Batch-safe: all entries land in one locked cycle
    (one read, one write).

    Args:
        folder: The managed project folder.
        entries: The entries to add. Empty ⇒ a no-op read/write (the report is
            rewritten unchanged; still returns whether it holds any entries).
        log: Optional logger for the soft-fail path.
        lock_timeout_s: bound on the lock wait (see :func:`locked_report`);
            past it nothing is written and ``False`` is returned (logged).
        keep_first_detected: for a condition RE-EMITTED on every run (a
            session hook's refusal): an entry already in the ledger for the
            same condition (same ``dismiss_fields``) keeps its ``detected_at``,
            and when nothing else changed either the ledger is not rewritten
            at all (v0.2.97 R10 J4 — it would otherwise say "detected a minute
            ago" forever and change on every session).

    Returns:
        ``True`` when the report holds at least one entry after the write
        (i.e. the file was written), ``False`` when it is now empty (files
        deleted). Mirrors :meth:`DeferralReport.write`'s return.
    """
    try:
        written: list[DeferralEntry] = []
        gate = WriteGate()
        with locked_report(folder, lock_timeout_s=lock_timeout_s, gate=gate) as report:
            for entry in entries:
                if keep_first_detected:
                    prior = report.entry_for(entry.condition_id)
                    entry = _first_detected(prior, entry)
                    if prior == entry:
                        continue
                report.add_entry(entry)
                written.append(entry)
            if keep_first_detected and not written:
                gate.write = False
            wrote = bool(report)
        # v0.2.91 WP-B: mirror record-class entries into the auto-resolutions
        # trail. Runs AFTER the locked cycle (different file, no lock needed)
        # so a jsonl hiccup can never hold the deferral lock.
        _mirror_record_entries_to_trail(folder, written, log=log)
        return wrote
    except Exception as exc:  # noqa: BLE001 — deferral I/O is best-effort
        cids = ", ".join(e.condition_id for e in entries) or "(none)"
        _log(log, "warning", f"[vct] deferral emit_entries failed ({cids}): {exc}")
        return False


def _mirror_record_entries_to_trail(
    folder: Path,
    entries: Sequence[DeferralEntry],
    *,
    log: Any = None,
) -> None:
    """Append an ``auto-resolutions.jsonl`` row for each record-class entry.

    v0.2.91 WP-B, DATA-DRIVEN: an entry is mirrored iff its condition declares
    ``auto_resolutions_jsonl`` in the registry's ``emit_surfaces``. Declaring
    the surface is therefore what turns it on — the list is a contract, not
    documentation.

    Why only those: the surface is declared exclusively on conditions that
    record an action that JUST HAPPENED and are not re-detected per run
    (a repaired binding, an averted clobber, a completed hard cut). That yields
    ONE row per real event. A recurring nudge like ``template_review_pending``
    deliberately does NOT declare it — mirroring a per-update re-emission would
    turn the trail into a log of nothing happening.

    Best-effort throughout (``record_auto_resolution`` is itself soft-fail):
    observability must never fail an emit that already landed.
    """
    try:
        from vco_lib.deferral_registry import emit_surfaces_for
    except Exception:  # noqa: BLE001 — registry unreadable ⇒ skip the mirror
        return
    for entry in entries:
        try:
            if "auto_resolutions_jsonl" not in emit_surfaces_for(entry.condition_id):
                continue
            record_auto_resolution(
                folder,
                entry.condition_id,
                "recorded_informational_deferral",
                entry.title or entry.condition_id,
                log=log,
            )
        except Exception:  # noqa: BLE001 — per-entry soft-fail
            continue


def emit(folder: Path, entry: DeferralEntry, *, log: Any = None,
         lock_timeout_s: Optional[float] = None, keep_first_detected: bool = False) -> bool:
    """Single-entry sugar over :func:`emit_entries`."""
    return emit_entries(folder, (entry,), log=log, lock_timeout_s=lock_timeout_s,
                        keep_first_detected=keep_first_detected)


def resolve_conditions(
    folder: Path,
    condition_ids: Sequence[str],
    *,
    log: Any = None,
) -> int:
    """Mark ``condition_ids`` resolved on the on-disk report under the lock.

    Each ID is passed to :meth:`DeferralReport.mark_resolved` (drops the entry
    if present AND tombstones the ID for this instance's run so a within-cycle
    merge cannot resurrect it). The single write at the end of the locked cycle
    deletes ``UPDATE_DEFERRED.{md,json}`` when no entries remain.

    Args:
        folder: The managed project folder.
        condition_ids: The condition IDs to resolve. Resolving an ID that is
            not present is a safe no-op (counts 0).
        log: Optional logger for the soft-fail path.

    Returns:
        The number of condition IDs that were actually PRESENT (and therefore
        removed) — computed before mutation. IDs absent from the report count
        0. Returns 0 on any I/O error (soft-fail) and when the write was
        skipped (a cancelled doctor probe — nothing was resolved).
    """
    try:
        present: list[str] = []
        gate = WriteGate()
        with locked_report(folder, gate=gate) as report:
            for cid in condition_ids:
                if report.has_condition(cid):
                    present.append(cid)
                report.mark_resolved(cid)
        if not gate.wrote:
            # Review L10: `locked_report` skipped the write (a cancelled
            # doctor probe writes nothing), so nothing was resolved — a
            # caller must not log a "resolved" trail for an unchanged ledger.
            return 0
        _end_retry_episodes(folder, present, log=log)
        return len(present)
    except Exception as exc:  # noqa: BLE001 — deferral I/O is best-effort
        ids = ", ".join(condition_ids) or "(none)"
        _log(log, "warning", f"[vct] deferral resolve_conditions failed ({ids}): {exc}")
        return 0


def _end_retry_episodes(folder: Path, condition_ids: Sequence[str], *, log: Any = None) -> None:
    """Close the retry episode of every cleared condition the retry
    dispatcher owns (``vco_lib.deferral_retry.record_episode_end``), so a
    later occurrence of the same condition starts with a fresh attempt
    budget. Runs AFTER the locked cycle (another file); best-effort."""
    if not condition_ids:
        return
    try:
        from vco_lib.deferral_retry import record_episode_end

        for cid in condition_ids:
            record_episode_end(Path(folder), cid, "ledger entry cleared")
    except Exception as exc:  # noqa: BLE001 — bookkeeping never fails the clear
        _log(log, "warning", f"[vct] could not close the retry episode: {exc}")


def record_auto_resolution(
    folder: Path,
    condition_id: str,
    action: str,
    detail: str,
    *,
    log: Any = None,
) -> None:
    """Record that a deferred condition was AUTO-RESOLVED by a VCO update.

    B-F9 (no silent mutations): whenever an update-flow automation decides a
    previously-deferred condition is now provably safe to fix on the user's
    behalf, it MUST call this so the decision leaves a visible trail. Two
    surfaces:

    1. A loud log line — ``[vct] auto-resolved: <condition_id> — <action>:
       <detail>`` — at INFO on the caller's logger (or this module's).
    2. A parseable JSONL row appended to
       ``<folder>/.claude/logs/auto-resolutions.jsonl`` (``.claude/logs`` is
       git-ignored / user-owned — safe to write). Row shape::

           {"ts": "<ISO-8601 UTC>", "condition_id": "...",
            "action": "...", "detail": "..."}

    Best-effort throughout: this is observability, never a gate — a failure to
    write the JSONL (unwritable dir, disk full) is logged and swallowed so it
    can never crash the automation that already did the real work.

    Args:
        folder: The managed project folder the resolution applies to.
        condition_id: The deferral condition that was auto-resolved.
        action: A short verb phrase for WHAT was done (e.g.
            ``"re-mirrored legacy compose override"``, ``"removed searxng dir"``).
        detail: Any extra context (paths, counts, reasons).
        log: Optional logger for the loud line + soft-fail path.
    """
    line = f"[vct] auto-resolved: {condition_id} — {action}: {detail}"
    _log(log, "info", line)

    row = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "condition_id": condition_id,
        "action": action,
        "detail": detail,
    }
    try:
        target = Path(folder) / _AUTO_RESOLUTIONS_REL
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 — the JSONL trail is best-effort
        _log(
            log,
            "warning",
            f"[vct] could not append auto-resolution record for {condition_id}: {exc}",
        )


# DeferralEntry is re-exported so a migrated call-site can build entries and
# emit them with a single ``from vco_lib.deferral_emit import ...`` import.
__all__ = [
    "LOCK_REL",
    "DeferralEntry",
    "emit",
    "emit_entries",
    "locked_report",
    "record_auto_resolution",
    "resolve_conditions",
]
