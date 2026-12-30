# Copyright (C) 2026 VibeCoded Tools — AGPL-3.0-or-later
"""Canonical rerank-and-emit pipeline for KG retrieval — V52-J (v0.2.52).

Every KG-search entry point (MCP ``hybrid_search``, MCP
``semantic_graph_search``, the CLI scripts ``rl_kg_search.py`` and
``search_knowledge.py``, PreToolUse hooks via those CLIs) shares the
same rerank + cache + emit logic. Pre-v0.2.52 this logic lived inside
``weaviate_mcp.server._rl_cache_and_rerank`` and was reached by ad-hoc
imports from CLI scripts that reached INTO the MCP server module — an
awkward dependency direction that made it hard for new entry points to
participate (`templates/scripts/search_knowledge.py` historically did
not, producing zero telemetry on every kg-search CLI call).

This module exposes one public function, ``rerank_and_emit()``, plus a
small frozen-dataclass request shape ``RerankRequest`` and a response
shape ``RerankResult``. Callers supply already-fetched candidates (so
the pipeline stays orthogonal to whether the search was BM25-hybrid,
pure vector, with graph traversal, or a CLI near_vector); the pipeline
owns:

  1. RL scoring lock (``vco_lib/rl_scoring_lock.toml``) — while locked,
     the rerank-RPC is skipped but telemetry is still emitted.
  2. Per-project enable toggle (hub-resolved
     ``rl_reranker_enabled_for_project``): the user's choice (project, else
     host-wide); with none, the bundled-weights default — on only with a
     trained model bundled for the active profile, none ships today
     (``vco_lib/rl_scoring_default.py``, owner 2026-11-12). Off when it
     cannot be read. (There is no licence gate: the reranker
     ships with the orchestrator since v0.2.106.)
  3. RL rerank RPC via the cached ``RLClient`` (one client per
     (active_embedding, project_id) — keyed so the
     ``X-VCT-Project-ID`` header routes to the right per-project model
     head in vct-rl-reranker v0.2.10+). The container is called only when
     its negotiated verdict is ``compatible`` (feature protocol, matching
     space, and trained weights or the per-project gate); it scores from
     ``query_emb`` + the vectors the candidates carry (``rerank_wire``) —
     or hands the search order back while the project's own model has not
     passed its own check.
  4. Citation-cache population (``_rl_node_content_cache`` in
     server.py) so the answer monitor can compute citations later
     without re-fetching from Weaviate.
  5. Answer-monitor task spawn (``_rl_answer_monitor``) — V52-N
     accumulates Claude's answer until token threshold OR compaction
     OR safety-valve timeout, then emits the citation event.
  6. Retrieval telemetry emit via the canonical ``emit_rl_event``
     (telemetry_emit.py) with the 3-layer session_id resolution + the
     fixed project_id propagation.

Lazy imports of ``weaviate_mcp.server`` symbols at call time keep the
direction defensible: this module is in ``rl_client`` (alongside the
RLClient + writer it orchestrates); server.py owns the MCP-tool-shape
concerns and the module-level globals
(``_rl_node_content_cache``, ``_rl_monitor_tasks``, ``_rl_call_seq``).
Reaching into server.py at call time mirrors the existing
``rl_kg_search.py`` pattern but routes through a single canonical
chokepoint instead of duplicating logic across entry points.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from . import deferred_emit as _deferred_emit
from .deferred_emit import DeferredEmit
from .deferred_emit import emit_now as emit_deferred_now
from .telemetry_emit import (
    EmitValidationError,
    RetrievalEvent,
    emit_rl_event,
    new_task_id,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RerankRequest:
    """Inputs for one rerank-and-emit pass.

    ``candidates`` must be the already-fetched, already-merged list of
    node dicts (the caller did the Weaviate fan-out). Each dict needs at
    minimum ``title`` + ``score``; the pipeline preserves whatever
    enrichment fields the caller attached (``n_emb``, ``linked_embs``,
    ``cos_qn`` / ``cos_ql`` / ``cos_nl``, ``node_type``, ``links``) so
    the v3 retrieval-event payload carries them downstream.
    """

    query: str
    candidates: list[dict[str, Any]]
    limit: int
    # ---- embedding metadata (mandatory for v3 telemetry) ----
    query_emb: Optional[list[float]] = None
    embedding_source: str = ""
    embedding_dim: int = 0
    embedding_model: str = ""
    # ---- tracking ----
    task_id: Optional[str] = None
    task_type: str = "mcp_interactive"
    session_id: Optional[str] = None
    # ---- failure path ----
    failure_mode: Optional[str] = None
    failed_collections: list[str] = field(default_factory=list)
    # ---- behaviour overrides ----
    spawn_answer_monitor: bool = True
    # ---- v0.2.71 Sweep-C: dual-RL-log fan-out (the OTHER embedding slot) ----
    # When ``dual_log`` is True the pipeline emits a SECOND retrieval event tagged
    # with the other slot's embedding triple, on a deterministic ``:slot``-suffixed
    # task_id (so the offline loader's per-source corpus picks it up cleanly and the
    # citation second-event pairs by the same suffixed id). The other-slot per-node
    # vectors are attached upstream as ``emb_other`` / ``cos_qn_other`` on each
    # candidate dict (mirrors the existing ``emb`` / ``cos_qn`` enrichment); the
    # active (bare-task_id) event is byte-unchanged.
    dual_log: bool = False
    other_query_emb: Optional[list[float]] = None
    other_embedding_source: str = ""
    other_embedding_dim: int = 0
    other_embedding_model: str = ""
    # ---- v0.2.100 W5R-07: hook path — build the events, do not send them ----
    # When True the retrieval events (primary + dual-log twin) are BUILT but not
    # POSTed; they come back on ``RerankResult.deferred`` so a short-lived hook
    # producer can print its results first and then hand the sends to a
    # detached child (``deferred_emit.hand_off``). The MCP tools leave it False.
    defer_emit: bool = False


def dual_log_request_fields(dual_inputs: Optional[dict]) -> dict[str, Any]:
    """Map a dual-inputs dict to the ``RerankRequest`` dual fields (v0.2.100 F1).

    ``dual_inputs`` is what ``rl_enrichment.resolve_and_enrich_dual`` (or its
    ``_resolve_dual_rl_log_inputs`` step) returns — ``{other_slot,
    other_source, other_dim, other_model, other_query_emb}`` — or None for the
    single-log path. ONE home for the mapping, so no call site (MCP adapter,
    ``rl_kg_search.py``, ``search_knowledge.py``) can forget one of the five
    fields: ``RerankRequest(..., **dual_log_request_fields(dual))``.
    """
    di = dual_inputs or {}
    return {
        "dual_log": bool(di),
        "other_query_emb": di.get("other_query_emb"),
        "other_embedding_source": di.get("other_source", ""),
        "other_embedding_dim": di.get("other_dim", 0),
        "other_embedding_model": di.get("other_model", ""),
    }


@dataclass(frozen=True)
class RerankResult:
    """Output of one rerank-and-emit pass."""

    ranked: list[dict[str, Any]]      # top-k after rerank (or Weaviate order if RL skipped)
    task_id: str                       # echo of req.task_id (or generated one)
    rl_used: bool                      # diagnostic — did the rerank RPC actually run?
    emit_success: bool                 # diagnostic — did emit_rl_event return True?
    # v0.2.100 W5R-07: the built-but-unsent events when ``req.defer_emit``
    # (primary first, then the twin); empty otherwise. Send with
    # ``deferred_emit.hand_off`` AFTER the caller's output.
    deferred: tuple = ()


async def rerank_and_emit(req: RerankRequest) -> RerankResult:
    """Rerank candidates via RL + emit retrieval telemetry. Canonical.

    Soft-fail throughout — a missing RL container, broken telemetry hub,
    or invalid emit payload never breaks the user-facing KG search.
    The caller's ``candidates`` list is always returned (in some form)
    so the user gets results even when the side-channel observability
    fails.
    """
    # ---- ensure task_id ----
    task_id = req.task_id or new_task_id()

    # ---- scoring lock + per-project enable toggle ----
    rl_enabled = _resolve_rl_enabled()

    # ---- v0.2.73 Concern-A: is there ANY consumer of the citation capture? ----
    # Pre-Concern-A the answer monitor (which embeds every answer chunk via
    # Ollama), the citation-cache populate, and the ``.claude/state/rl_pending``
    # disk write ran on EVERY search even when NOTHING would consume the result
    # (the ``RL_LOCAL_LOGGING_DISABLED`` opt-out was checked only at the final
    # writer boundary, so it embedded + computed + staged, then discarded the
    # log line). Gate the whole CAPTURE — monitor spawn + citation cache +
    # pending-file staging — on "does a consumer exist?". The rerank itself
    # (``_do_rerank``, gated by ``rl_enabled``) is a SEPARATE concern and is NOT
    # gated here: a user with logging off still gets rerank.
    capture_citations = _should_capture_citations(rl_enabled)

    # ---- rerank or pass through ----
    ranked: list[dict[str, Any]]
    rl_used = False
    if rl_enabled and req.candidates:
        reranked = await _do_rerank(
            query=req.query,
            candidates=req.candidates,
            limit=req.limit,
            task_id=task_id,
            session_id=req.session_id,
            query_emb=req.query_emb,
        )
        rl_used = reranked is not None
        ranked = reranked if reranked is not None else list(req.candidates[: req.limit])
    else:
        # Free tier OR empty candidates → return Weaviate order. Free
        # tier still benefits from the telemetry emit below so the
        # historical corpus accumulates.
        ranked = list(req.candidates[: req.limit])

    # ---- spawn answer monitor (citation accumulator) ----
    # V52-N: monitor accumulates Claude prose + tool inputs until ≥25K
    # tokens OR compaction OR safety-valve timeout, then writes the
    # citation event.
    # Concern-A: only spawn when a consumer exists — the monitor is the sole
    # driver of BOTH the (expensive) answer-embedding + citation compute AND the
    # online ``/rl_update`` training POST. When ``capture_citations`` is False
    # (local logging off AND no upload AND online training off/absent) spawning
    # it would embed + compute + train + stage for a result nothing reads.
    # W6-MEM: a search over the concurrent-monitor cap is DEFERRED, never
    # dropped — ``_spawn_answer_monitor`` returns False, no monitor starts, and
    # the citation is computed from the pending file staged just below by the
    # Stop-hook drain (``scripts/rl_drain_citations.drain_session``), the same
    # backstop that serves every monitor that times out. No running monitor is
    # ever cancelled to make room.
    monitor_deferred = False
    if capture_citations and req.spawn_answer_monitor and req.candidates:
        try:
            monitor_deferred = not _spawn_answer_monitor(task_id, req.query)
        except Exception as exc:
            logger.debug("rerank_and_emit: answer monitor spawn failed (%s)", exc)

    # ---- populate citation cache (+ stage deferred-queue pending file) ----
    # The monitor consumes this cache when it eventually fires; storing
    # candidates here saves a Weaviate re-fetch at citation-write time.
    # F-QUEUE (v0.2.70): the populate ALSO persists the staged ctx to a disk
    # pending file so the turn-end Stop-hook drain can recover the citation if
    # the in-process monitor never fires (the hook path has no monitor at all;
    # the MCP path's monitor may be evicted/timed-out). The MCP monitor deletes
    # its own pending file on fire so the drain only processes survivors.
    # Concern-A: skip the citation cache + the ``.claude/state/rl_pending`` disk
    # write when nothing will consume the citation. Both exist ONLY to feed the
    # eventual citation compute (in-process monitor or Stop-hook drain); with no
    # consumer, the cache entry is never read and the pending file never drains.
    if capture_citations:
        try:
            _populate_citation_cache(
                task_id=task_id,
                candidates=req.candidates,
                limit=req.limit,
                query_emb=req.query_emb,
                embedding_source=req.embedding_source,
                embedding_dim=req.embedding_dim,
                embedding_model=req.embedding_model,
                task_type=req.task_type,
                session_id=req.session_id,
                query=req.query,
                stage_pending_file=True,
                # W6-MEM: a deferred search has no in-process monitor to read
                # the in-memory entry; only its pending file is staged.
                cache_in_memory=not monitor_deferred,
                # v0.2.71 Sweep-C: carry the dual-log decision + other-slot triple
                # into the staged ctx so the citation second-event (suffixed task_id)
                # can be emitted at fire time alongside the active citation.
                dual_log=req.dual_log,
                other_embedding_source=req.other_embedding_source,
                other_embedding_dim=req.other_embedding_dim,
                other_embedding_model=req.other_embedding_model,
                other_query_emb=req.other_query_emb,
                # the order the caller is shown (see the docstring)
                ranked=ranked,
            )
        except Exception as exc:
            logger.debug("rerank_and_emit: citation cache populate failed (%s)", exc)

    # ---- emit retrieval telemetry ----
    # Concern-A: the RETRIEVAL event's only consumers are the local hub write
    # (gated ``not _local_logging_disabled()``) and the upload queue (gated
    # ``_upload_consent_granted()``) — the online ``/rl_update`` path consumes the
    # CITATION event, never the retrieval event. So skip the whole build +
    # ``to_thread`` emit hop when neither retrieval consumer exists (the writer
    # would drop it at its boundary anyway; skipping here saves the log-node
    # build, the RetrievalEvent construction, and the worker-thread serialize).
    emit_success = False
    deferred: list = []
    if not _retrieval_emit_has_consumer():
        logger.debug(
            "rerank_and_emit: no retrieval-event consumer (local logging off + "
            "no upload consent); skipping retrieval emit"
        )
        # NEW-2 (v0.2.75): retention is consumer-independent HOUSEKEEPING, not
        # telemetry — a fully-opted-out user never reaches the writer (whose
        # write cadence normally drives the RL-5 prune), so their pre-existing
        # rl_events rows would grow immortal. Drive the same hourly-throttled
        # prune from the skip branch. to_thread: the prune's hub POST is a
        # blocking urllib call (same offload discipline as the emit); the
        # throttled no-op path returns in microseconds.
        try:
            await asyncio.to_thread(_drive_retention_housekeeping)
        except Exception as exc:  # noqa: BLE001 — housekeeping never breaks search
            logger.debug("rerank_and_emit: opted-out retention drive raised (%s)", exc)
    elif req.defer_emit:
        primary = _build_retrieval_event(req, ranked, task_id, rl_used)
        if primary is not None:
            deferred.append(DeferredEmit(primary))
    else:
        emit_success = await _emit_retrieval_event(req, ranked, task_id, rl_used)

    # ---- v0.2.71 Sweep-C: dual-RL-log fan-out (the OTHER embedding slot) ----
    # 1:1 reuse of the collapsed per-node candidate set (the collapse already ran
    # upstream of this pipeline), with the other slot's per-node vectors that the
    # enrichment site attached as ``emb_other`` / ``cos_qn_other``. No second
    # retrieval. Soft-fail throughout — a broken second emit never affects the
    # active event, the rerank, or the user-facing search.
    # Concern-A: the second retrieval event has the SAME two consumers as the
    # primary, so it is also skipped when neither exists.
    if req.dual_log and _retrieval_emit_has_consumer():
        if req.defer_emit:
            try:
                twin = _build_other_slot_event(task_id, req, ranked, rl_used)
            except Exception as exc:  # noqa: BLE001
                logger.debug("rerank_and_emit: dual-log twin build raised (%s)", exc)
                twin = None
            if twin is not None:
                deferred.append(twin)
        else:
            try:
                # Same blocking-POST concern as the primary emit above — the
                # other-slot event is a second ~0.5 MB urllib POST. Offload so the
                # dual-log fan-out never blocks the retrieval coroutine.
                await asyncio.to_thread(_emit_other_slot_event, task_id, req, ranked, rl_used)
            except Exception as exc:
                logger.debug("rerank_and_emit: dual-log second emit raised (%s)", exc)

    return RerankResult(
        ranked=ranked,
        task_id=task_id,
        rl_used=rl_used,
        emit_success=emit_success,
        deferred=tuple(deferred),
    )


async def _emit_retrieval_event(
    req: RerankRequest,
    ranked: list[dict[str, Any]],
    task_id: str,
    rl_used: bool,
) -> bool:
    """Build + emit the primary retrieval telemetry event. Returns emit success.

    Extracted from ``rerank_and_emit`` (v0.2.73 Concern-A) so the caller can
    cheaply SKIP the whole build+emit when neither retrieval consumer exists,
    without an early-return maze in the main flow. Byte-identical event shape to
    the pre-extraction inline path — pure move.
    """
    emit_success = False
    try:
        ev = _build_retrieval_event(req, ranked, task_id, rl_used, raise_errors=True)
        assert ev is not None  # raise_errors=True: a build error raised above
        # v0.2.73 retrieval-I/O: emit_rl_event → log_retrieval → post_rl_event
        # is a BLOCKING urllib POST (hub_writer.py) carrying ~0.5 MB of per-node
        # embeddings. Called bare on the retrieval coroutine it stalls the MCP
        # event loop for the POST (up to the 2 s hub timeout on a slow hub).
        # Offload to a worker thread so the retrieval returns without waiting on
        # the telemetry write. Soft-fail preserved (the except arms still catch).
        emit_success = await asyncio.to_thread(emit_rl_event, ev)
    except EmitValidationError as exc:
        # Surface as DEBUG, not WARN — caller-side missing fields are
        # noisy in degraded-mode emit paths (failure_mode set, query_emb
        # absent). Production paths should never hit this; if they do
        # the validation message names the field for fast triage.
        logger.debug("rerank_and_emit: emit validation failed (%s)", exc)
    except Exception as exc:
        logger.debug("rerank_and_emit: emit raised (%s)", exc)
    return emit_success


def _build_retrieval_event(
    req: RerankRequest,
    ranked: list[dict[str, Any]],
    task_id: str,
    rl_used: bool,
    *,
    raise_errors: bool = False,
) -> Optional[RetrievalEvent]:
    """Build the primary retrieval event (the ONE builder for the sent-now and
    the deferred path). ``None`` on a build error unless ``raise_errors``."""
    try:
        log_nodes = _build_log_nodes(req.candidates, req.limit)
        _stamp_shown_ranks(log_nodes, ranked)
        return RetrievalEvent(
            query=req.query,
            # Pass None through verbatim (do NOT coerce to []) — the
            # writer + offline trainer distinguish "no embedding
            # available" (None) from "zero-length embedding" (bug).
            query_emb=req.query_emb,
            embedding_source=req.embedding_source,
            embedding_dim=req.embedding_dim,
            embedding_model=req.embedding_model,
            nodes=log_nodes,
            task_id=task_id,
            task_type=req.task_type,
            session_id=req.session_id,
            failure_mode=req.failure_mode,
            failed_collections=list(req.failed_collections),
            # v0.2.73 RL-1: True iff the rerank RPC actually ran (structural
            # failures AND container transport fallbacks both report False —
            # see _do_rerank / RLClient.last_call_ok).
            rl_used=rl_used,
        )
    except Exception as exc:  # noqa: BLE001
        if raise_errors:
            raise
        logger.debug("rerank_and_emit: retrieval event build raised (%s)", exc)
        return None


# ---- internal helpers ----------------------------------------------


def _stamp_shown_ranks(log_nodes: list[dict[str, Any]], ranked: list[Any]) -> None:
    """Stamp the post-rerank SHOWN order onto log nodes, in place.

    v0.2.73 RL-1: pre-RL-1 the event carried only the pre-rerank candidate
    order (the ``tier`` field is the pre-rerank index gate) and the ranked list
    was discarded — so citation labels conditioned on an order the user never
    saw whenever the RL rerank actually reordered. ``shown_rank`` = the node's
    0-based position in the list the caller RETURNS; absent for candidates that
    were truncated out of the shown top-k. ONE home since v0.2.100 F2: both the
    active event and the dual-log twin stamp through here, so the twin carries
    the same label.
    """
    shown: dict[str, int] = {}
    for i, n in enumerate(ranked or []):
        if isinstance(n, dict):
            t = n.get("title", "")
            if t and t not in shown:
                shown[t] = i
    for rec in log_nodes:
        sr = shown.get(rec.get("title", ""))
        if sr is not None:
            rec["shown_rank"] = sr


def _drive_retention_housekeeping() -> None:
    """NEW-2 (v0.2.75): drive one throttled rl_events retention pass.

    Used by the opted-out skip branch in ``rerank_and_emit`` — mirrors the
    writer-side ``RLTelemetryWriter._maybe_prune_rl_events`` (same
    ``maybe_run_retention`` single home: same hourly throttle, same
    in-flight-citation floor, same soft-fail). Project scope resolves the
    same way the writer's does (the hub ProjectConfig); resolution failure
    leaves ``project_id`` None, and that pass then takes only the rows nobody
    can answer for (no project, or an unregistered one) — never a registered
    project's rows, which keep their own retention settings. Never raises.
    """
    project_id: Optional[str] = None
    try:
        cfg = _kg_server()._try_resolve_project_config()
        if cfg is not None:
            project_id = getattr(cfg, "project_id", None)
    except Exception:  # noqa: BLE001 — scope resolution is best-effort
        project_id = None
    try:
        from .rl_retention import maybe_run_retention

        maybe_run_retention(project_id=project_id)
    except Exception as exc:  # noqa: BLE001 — retention never breaks the caller
        logger.debug("_drive_retention_housekeeping: raised (%s)", exc)


def _kg_server():
    """The module standing for ``weaviate_mcp.server`` here (v0.2.102 W6-M).

    The server module itself whenever one is loaded (the MCP, the suite —
    identical to the former ``from claude_mcp_servers.weaviate_mcp import
    server``); in the hook KG producer, where none is, the light KG host
    (``kg_query_core``), which serves the config + RL state these call sites
    read without the ~0.7 s server import. See ``weaviate_mcp.kg_host``.
    """
    from claude_mcp_servers.weaviate_mcp.kg_host import host

    return host("claude_mcp_servers.weaviate_mcp")


def _retrieval_emit_has_consumer() -> bool:
    """v0.2.73 Concern-A: True iff SOMETHING will consume the RETRIEVAL event.

    The retrieval event's only two sinks are the local hub write (gated by
    ``not _local_logging_disabled()``) and the upload queue (gated by
    ``_upload_consent_granted()``). The online ``/rl_update`` path consumes the
    CITATION event, never the retrieval event, so it is deliberately NOT a term
    here. When neither sink exists the writer drops the event at its boundary
    anyway — so the caller skips building + offloading it.

    FALL OPEN: any probe import/read failure returns True (capture) so a
    transient error never silently drops a paying user's telemetry.
    """
    try:
        from .telemetry_writer import (
            _local_logging_disabled,
            _upload_consent_granted,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("_retrieval_emit_has_consumer: probe import failed (%s); fall open", exc)
        return True
    try:
        return (not _local_logging_disabled()) or _upload_consent_granted()
    except Exception as exc:  # noqa: BLE001
        logger.debug("_retrieval_emit_has_consumer: probe raised (%s); fall open", exc)
        return True


def _should_capture_citations(rl_enabled: bool) -> bool:
    """v0.2.73 Concern-A/C: True iff SOMETHING will consume the citation capture.

    The answer monitor (which embeds every answer chunk via the local model server), the
    citation cache, and the ``.claude/state/rl_pending`` pending file exist ONLY
    to PRODUCE a citation event that is consumed by exactly one of:

      * the local hub write   → needs ``not _local_logging_disabled()``
      * the upload queue       → needs ``_upload_consent_granted()``
      * the ONLINE ``/rl_update`` training path (``vct-rl-reranker``) →
        needs ``rl_enabled`` (scoring lock + per-project toggle) AND the online
        training opt-out to be OFF (``not _online_training_disabled()``). The
        monitor's fire path calls ``client.rl_update_v3`` off the SAME single
        compute (Concern-D), so an rl-enabled user with local logging off
        still has a live consumer — UNLESS they globally/per-project disabled
        online training for performance.

    Skip the whole capture (monitor spawn + citation cache + pending file +
    answer-embed) only when NONE of the three consumers exists.

    FALL OPEN: any probe import/read failure returns True (capture) so a
    transient error never silently drops the training corpus (logs are
    always collected). The capture is local; whether anything is SENT to the
    container is ``_resolve_rl_enabled``'s call, which falls closed.
    """
    try:
        from .telemetry_writer import (
            _local_logging_disabled,
            _online_training_disabled,
            _upload_consent_granted,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("_should_capture_citations: probe import failed (%s); fall open", exc)
        return True
    try:
        online_consumer = bool(rl_enabled) and not _online_training_disabled()
        return (
            (not _local_logging_disabled())
            or _upload_consent_granted()
            or online_consumer
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("_should_capture_citations: probe raised (%s); fall open", exc)
        return True


def _rl_scoring_lock_reason() -> Optional[str]:
    """The shipped RL scoring lock (``vco_lib/rl_scoring_lock.toml``, the one
    home Rust and the GUI also read). ``None`` = not locked.

    An unreadable table is a broken install; it is logged loudly and treated
    as LOCKED: when "scoring is allowed" cannot be positively confirmed, the
    conservative answer is not to rerank (search itself is unaffected).
    """
    try:
        from vco_lib.rl_scoring_lock import rl_scoring_lock_reason

        return rl_scoring_lock_reason()
    except Exception as exc:  # noqa: BLE001 — broken install: scoring off, loudly
        logger.warning(
            "RL scoring lock table unreadable (%s); treating RL scoring as locked off. "
            "This is a broken install: re-run the orchestrator update.",
            exc,
        )
        return "RL scoring lock table unreadable (broken install)"


def _resolve_rl_enabled() -> bool:
    """Scoring lock + per-project toggle gate. Returns True
    iff the caller should hit the RL container for rerank.

    The RL SCORING LOCK (v0.2.100, W5R-02, owner 2026-10-01: keep RL
    inactive until the network is trained) is checked FIRST and wins over
    everything below: explicit per-project ``true`` rows, a host-wide
    ``true`` row, and the hub-down fall-open. It gates reranking only;
    event logging (``_retrieval_emit_has_consumer`` and the citation
    capture) never consults it.

    Below the lock, ONE gate — the per-project enable toggle,
    ``ProjectConfig.rl_reranker_enabled_for_project``, which the user turns
    on per project in the launcher's Modules panel.

    v0.2.106 (owner rulings 2026-11-12): the hub serves the effective value —
    the project's own choice, else the host-wide one, else the bundled-weights
    default (on only with a trained model bundled for the active embedding
    profile; none ships today, so off: ``vco_lib/rl_scoring_default.py``,
    ``Db::module_effective_enabled``). A toggle this process cannot read —
    hub down, no project config, a probe error — is OFF: the user's choice,
    which wins over any default, cannot be confirmed. (Before v0.2.106 that branch fell open.) Off means
    no call to the container at all: no rerank, no ``/rl_update``. The licence
    gate that sat between lock and toggle is gone (owner 2026-11-11, "the RL
    reranker is no more paid").
    """
    if _rl_scoring_lock_reason() is not None:
        return False
    try:
        cfg = _kg_server()._try_resolve_project_config()
    except Exception as exc:  # noqa: BLE001 — cannot confirm the opt-in: off
        logger.debug("_resolve_rl_enabled: per-project toggle probe raised (%s); off", exc)
        return False
    if cfg is None:
        logger.debug("_resolve_rl_enabled: no project config (hub down?); RL scoring off")
        return False
    return getattr(cfg, "rl_reranker_enabled_for_project", False) is True


# The ONE negotiation verdict that reranks (v0.2.106): the container speaks
# the feature protocol, matches the embedding space AND serves trained
# weights. Every other verdict means the container is not called at all.
_NEGOTIATION_SCORING_STATUS = "compatible"

# Verdicts that REFUSE the live rerank (everything but "compatible"). Kept
# as a module constant so tests, rl-doctor and the enrichment gate pin
# against one home.
_NEGOTIATION_REFUSE_STATUSES = (
    "embedding_space_mismatch",
    "incompatible_new_server",
    "degraded_old_server",
    "not_trained",
    "unreachable",
    "disabled",
)

# Refusals that are a legitimate OFF state, not a fault: no container wired,
# or a container without trained weights. They are not counted as rerank
# fallbacks (pre-v0.2.106 every search of an install without a container
# counted one — 14 794 "fallbacks" on one machine). The others are faults
# (fixable) and are counted with their reason.
_NEGOTIATION_OFF_STATUSES = ("disabled", "not_trained")

# Verdicts that can change while the process lives (weights rotated in, a
# container started) are re-probed after this many seconds; the rest hold
# for the client instance's lifetime.
_NEGOTIATION_REPROBE_STATUSES = ("not_trained", "unreachable", "degraded_old_server")
_NEGOTIATION_REPROBE_S = 120.0

# Attribute names used to memoise the negotiation verdict (and when it was
# taken) on the RLClient instance. Client instances are already cached per
# (active_embedding, project_id) in server._rl_client_instances.
_NEGOTIATION_CACHE_ATTR = "_vct_cached_negotiation"
_NEGOTIATION_CACHE_AT_ATTR = "_vct_cached_negotiation_at"


async def _negotiate_cached(client: Any) -> Optional[Any]:
    """RL-10 completion (v0.2.75): negotiate once per RLClient instance.

    Calls ``client.negotiate()`` (ONE ``/health`` probe) the first time a
    given client instance reaches the rerank path, then memoises the
    ``NegotiationResult`` on the instance — subsequent reranks reuse the
    verdict with zero extra probes. A verdict that can change while the
    process lives (``_NEGOTIATION_REPROBE_STATUSES``: weights rotated in, a
    container started or rebuilt) is re-probed once it is older than
    ``_NEGOTIATION_REPROBE_S``.

    Returns the cached ``NegotiationResult``, or ``None`` when negotiation
    itself raised (``negotiate`` is contractually non-raising, but we stay
    defensive). ``None`` is no verdict: the caller does NOT rerank (it cannot
    positively confirm the container scores). The ``None`` outcome is cached
    too, for the client instance's lifetime.
    """
    import time as _time

    sentinel = object()
    cached = getattr(client, _NEGOTIATION_CACHE_ATTR, sentinel)
    if cached is not sentinel:
        status = getattr(cached, "status", "")
        taken_at = getattr(client, _NEGOTIATION_CACHE_AT_ATTR, None)
        stale = (
            status in _NEGOTIATION_REPROBE_STATUSES
            and isinstance(taken_at, (int, float))
            and _time.monotonic() - taken_at >= _NEGOTIATION_REPROBE_S
        )
        if not stale:
            return cached
    result: Optional[Any]
    try:
        result = await client.negotiate()
    except Exception as exc:  # noqa: BLE001 — negotiation must never block retrieval
        logger.debug("_negotiate_cached: negotiate raised (%s); not reranking", exc)
        result = None
    try:
        setattr(client, _NEGOTIATION_CACHE_ATTR, result)
        setattr(client, _NEGOTIATION_CACHE_AT_ATTR, _time.monotonic())
    except Exception:  # noqa: BLE001 — a slots-only test double can't cache; still works
        pass
    return result


async def _do_rerank(
    *,
    query: str,
    candidates: list[dict[str, Any]],
    limit: int,
    task_id: str,
    session_id: Optional[str],
    query_emb: Optional[list[float]] = None,
) -> Optional[list[dict[str, Any]]]:
    """Rerank through the container. ``None`` = not reranked (the caller
    keeps the search order).

    The container is called ONLY when its negotiated verdict is
    ``compatible`` (feature protocol, matching embedding space, trained
    weights). Every other verdict skips the call; the legitimate off states
    (no container wired, no trained weights) are not counted as fallbacks,
    the faults are (``_record_rl_fallback``, warned once per session).
    """
    try:
        _get_rl_client = _kg_server()._get_rl_client
    except Exception as exc:
        logger.debug("_do_rerank: cannot import _get_rl_client (%s)", exc)
        return None
    client = _get_rl_client()
    if client is None:
        return None
    if not getattr(client, "enabled", True):
        # No container wired (no RL_SERVER_URL / RL_SERVER_PORT / hub port):
        # nothing to call, nothing to count.
        logger.debug("_do_rerank: RL client disabled (no container wired); search order")
        return None
    from .telemetry_emit import resolve_session_id

    # Pre-resolve session_id with the same 3-layer rule we use for
    # telemetry — keeps the X-VCT-Session-ID header on cache_nodes and the
    # once-per-session fallback warning consistent with the telemetry
    # envelope.
    resolved_session = resolve_session_id(session_id)
    neg = await _negotiate_cached(client)
    status = getattr(neg, "status", None) if neg is not None else None
    if status != _NEGOTIATION_SCORING_STATUS:
        if status in _NEGOTIATION_OFF_STATUSES:
            logger.debug("_do_rerank: reranking off (%s); search order", status)
        else:
            _record_rl_fallback(
                f"negotiation refused: {status or 'no verdict'} — "
                f"{getattr(neg, 'detail', '') if neg is not None else 'negotiate raised'}",
                session_id=resolved_session,
            )
        return None
    try:
        ranked = await client.cache_nodes(
            query=query,
            nodes=candidates,
            top_k=limit,
            task_id=task_id,
            query_emb=query_emb,
            session_id=resolved_session,
            include_linked=not bool(getattr(neg, "linked_slots_masked", False)),
        )
    except Exception as exc:
        logger.debug("_do_rerank: cache_nodes raised (%s)", exc)
        _record_rl_fallback(f"cache_nodes raised: {exc}", session_id=resolved_session)
        return None
    # v0.2.73 RL-3 / RL-1 accuracy: cache_nodes swallows transport + 4xx
    # errors internally and returns the INPUT order. Read the client's
    # per-call outcome: not-ok → treat as a fallback (rl_used=False) + count
    # it persistently.
    if not getattr(client, "last_call_ok", True):
        _record_rl_fallback(
            getattr(client, "last_error", None) or "unknown", session_id=resolved_session,
        )
        return None
    # v0.2.106 per-project gate: the container handed the search order back
    # because this project's model has not passed its own check —
    # a healthy answer (not a fallback, not a rerank).
    if getattr(client, "last_served", True) is False:
        logger.debug(
            "_do_rerank: project's model not served (%s); search order",
            getattr(client, "last_not_served_reason", None) or "gate",
        )
        return None
    # NEW-3 sibling (v0.2.75): count SUCCESSES next to the fallbacks so the
    # fallback RATE is computable from disk (rl-doctor reads both fields from
    # the same file — count/(count+success_count)).
    _record_rl_success()
    return ranked


def _record_rl_fallback(reason: str, *, session_id: Optional[str] = None) -> None:
    """v0.2.73 RL-3: persist a rerank-fallback counter + WARN once per session.

    Writes ``<project_root>/.claude/state/rl_fallback_counter.json`` with
    ``{count, success_count, last_reason, last_ts, warned_session}`` so "my
    rerank silently stopped working" is diagnosable from disk (rl-doctor
    material, RL-12). Soft-fail throughout — the counter must never break a
    search.

    The warning fires once per Claude session (v0.2.106): the counter file
    remembers the session it last warned for, so the short-lived hook
    processes — a new process per search — do not repeat it on every call.
    Without a session id (or when the file cannot be written) it fires once
    per process.
    """
    global _WARNED_RL_FALLBACK
    first_in_session = _bump_rl_counter("count", reason=reason, warn_session=session_id or None)
    warn = first_in_session if first_in_session is not None else not _WARNED_RL_FALLBACK
    if warn:
        _WARNED_RL_FALLBACK = True
        logger.warning(
            "RL rerank is ENABLED for this project but fell back to search "
            "order (reason: %s). Subsequent fallbacks are counted in "
            ".claude/state/rl_fallback_counter.json.", reason,
        )


def _record_rl_success() -> None:
    """NEW-3 (v0.2.75): count one genuinely-reranked call in the same file.

    Same disk record as the fallback counter (``success_count`` field) so the
    fallback RATE — count / (count + success_count) — is computable offline
    by rl-doctor without needing the process's logs.
    """
    _bump_rl_counter("success_count")


def rl_counter_root() -> "Optional[str]":
    """Project root of the on-disk rerank outcome counter (one home).

    ``CLAUDE_PROJECT_DIR`` → ``server.KG_BASE_DIR`` → the nearest VCO project
    above the cwd (:func:`vco_lib.project_root.find_vco_project_root`) →
    ``None``. The writer (:func:`_bump_rl_counter`) skips on ``None``;
    rl-doctor's reader calls this same function so both sides name one file.
    Pre-v0.2.102 the last rung was the BARE cwd, which planted
    ``<subfolder>/.claude/state/`` wherever a CLI happened to stand.
    """
    import os as _os

    root = (_os.environ.get("CLAUDE_PROJECT_DIR") or "").strip()
    if root:
        return root
    try:
        root = getattr(_kg_server(), "KG_BASE_DIR", "") or ""
    except Exception:  # noqa: BLE001
        root = ""
    if root:
        return root
    from vco_lib.project_root import find_vco_project_root  # noqa: PLC0415

    found = find_vco_project_root()
    return str(found) if found is not None else None


def _bump_rl_counter(
    field: str,
    reason: "Optional[str]" = None,
    warn_session: "Optional[str]" = None,
) -> "Optional[bool]":
    """Shared writer for the on-disk rerank outcome counter (one home).

    Root resolution: :func:`rl_counter_root` (shared with rl-doctor's
    reader); no resolvable project → no write, one debug line. Atomic
    tmp-write-then-replace. ``reason`` (when given) updates ``last_reason``;
    ``last_ts`` always refreshes. Soft-fail throughout — the counter must
    never break a search.

    ``warn_session`` (when given): returns True when the file had not yet
    recorded a warning for that session (and records it), False when it
    had. Returns None when no session was given or nothing was written.
    """
    try:
        import json as _json
        import os as _os
        import time as _time

        root = rl_counter_root()
        if root is None:
            logger.debug(
                "_bump_rl_counter(%s): no VCO project encloses the cwd and "
                "CLAUDE_PROJECT_DIR/KG_BASE_DIR are unset; counter not written",
                field,
            )
            return None
        state_dir = _os.path.join(root, ".claude", "state")
        _os.makedirs(state_dir, exist_ok=True)
        path = _os.path.join(state_dir, "rl_fallback_counter.json")
        data: dict = {}
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = _json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:  # noqa: BLE001 — missing/corrupt file → fresh
            pass
        data[field] = int(data.get(field, 0) or 0) + 1
        if reason is not None:
            data["last_reason"] = str(reason)[:500]
        data["last_ts"] = _time.strftime("%Y-%m-%dT%H:%M:%S%z", _time.localtime())
        first_in_session: "Optional[bool]" = None
        if warn_session:
            first_in_session = data.get("warned_session") != warn_session
            data["warned_session"] = warn_session
        # v0.2.92: one home for tmp+os.replace (`vco_lib` is a hard
        # dependency of every MCP process; a failure here is the
        # counter's existing debug-logged soft-fail, not a silent copy).
        from vco_lib.atomic import atomic_write_json  # noqa: PLC0415

        from pathlib import Path as _Path  # noqa: PLC0415

        atomic_write_json(_Path(path), data, indent=None, fsync=False)
        return first_in_session
    except Exception as exc:  # noqa: BLE001
        logger.debug("_bump_rl_counter(%s): counter write failed (%s)", field, exc)
        return None


_WARNED_RL_FALLBACK = False


def _spawn_answer_monitor(task_id: str, query: str) -> bool:
    """Schedule the citation answer-monitor as a background task.

    Lazy-imports ``_rl_answer_monitor`` + the module-level
    ``_rl_call_seq`` + ``_rl_monitor_tasks`` set from server.py so this
    module has zero static dependency on the MCP server.

    The monitor accumulates Claude's response until token threshold +
    compaction-sentinel (V52-N) then writes the citation event. We keep
    a strong ref in the module-level set so the GC cannot drop the task
    mid-poll; the done-callback discards on completion.

    W6-MEM: each monitor polls for up to ``_RL_MONITOR_TIMEOUT`` (an hour)
    and pins its staged ctx, so the number running at once is capped
    (``memory_bounds.monitor_max_concurrent``, env
    ``VCO_RL_MONITOR_MAX_CONCURRENT``). At the cap NO running monitor is
    cancelled (slow-but-working work is never killed); the new search is
    deferred instead: no task starts, ``False`` is returned, and the caller
    stages only the durable pending file, which the Stop-hook drain computes.
    The call counter is advanced either way — the pending file records this
    search's ``seq``, and the drain uses it as its position tiebreak.

    Returns True when a monitor was started, False when deferred.
    """
    from claude_mcp_servers.weaviate_mcp import server as srv

    # v0.2.75 P3g: the per-process call counter now lives in ``rl_state`` (one
    # home). It used to be ``srv._rl_call_seq += 1`` — a rebind on the server
    # namespace that only stayed consistent while the counter was DEFINED on
    # server; with the definition moved, route the increment through the
    # ``rl_state`` incrementer so the counter has a single authoritative store.
    from claude_mcp_servers.weaviate_mcp import rl_state as _rl_state

    from .memory_bounds import monitor_max_concurrent

    seq = _rl_state.next_rl_call_seq()
    cap = monitor_max_concurrent()
    live = len(srv._rl_monitor_tasks)  # done-callback discards finished tasks
    if live >= cap:
        logger.info(
            "RL monitor cap reached (%d running, cap %d); citation for %s "
            "deferred to the Stop-hook drain via its pending file",
            live, cap, task_id[:8],
        )
        return False
    monitor = asyncio.create_task(srv._rl_answer_monitor(task_id, seq, query))
    srv._rl_monitor_tasks.add(monitor)
    monitor.add_done_callback(srv._rl_monitor_tasks.discard)
    return True


def _populate_citation_cache(
    *,
    task_id: str,
    candidates: list[dict[str, Any]],
    limit: int,
    query_emb: Optional[list[float]],
    embedding_source: str,
    embedding_dim: int,
    embedding_model: str,
    task_type: str,
    session_id: Optional[str] = None,
    query: str = "",
    stage_pending_file: bool = False,
    cache_in_memory: bool = True,
    dual_log: bool = False,
    other_embedding_source: str = "",
    other_embedding_dim: int = 0,
    other_embedding_model: str = "",
    other_query_emb: Optional[list[float]] = None,
    ranked: Optional[list[Any]] = None,
) -> None:
    """Write the per-task entry the answer monitor reads at citation time.

    ``ranked``: the list the caller RETURNED (post-rerank). Its order is
    stamped onto the cached nodes as ``shown_rank`` (``_stamp_shown_ranks``,
    the one home), so the online ``/rl_update`` the monitor posts tells the
    reranker which candidates the agent actually saw: training labels and the
    serving gate's citations are judged on shown nodes only (owner-approved
    method fix 2026-12-11). ``None`` (a caller without a shown list) stamps
    nothing; the server then falls back to the ``tier`` index gate.

    Same entry shape as the pre-v0.2.52 inline write at
    ``server.py:4763``, stored COMPACTED (W6-MEM): float vectors packed into
    ``array`` buffers by ``ctx_compact.compact_ctx`` (lossless; the monitor
    expands before use). Bounded by ``_RL_NODE_CACHE_MAX`` entries AND by
    ``memory_bounds.node_cache_max_bytes`` estimated bytes; LRU-ish eviction
    via insertion-order pop. Eviction loses no citation: a running monitor
    holds its own reference from its first poll, and the pending file below is
    staged regardless. ``cache_in_memory=False`` (a search whose monitor was
    deferred by the concurrency cap) skips the in-memory entry — nothing would
    read it — and stages only the pending file.

    F-QUEUE (v0.2.70): when ``stage_pending_file`` is True, ALSO persist the
    ctx to ``.claude/state/rl_pending/<session>__<task_id>.json`` so the
    turn-end Stop-hook drain can recover the citation when the in-process
    monitor never fires. Soft-fail — staging failure never breaks search.
    """
    srv = _kg_server()

    # Build the cache-stored node list (same shape as what the monitor
    # later reads). This MAY differ from the rerank output if the RL
    # client returned a re-ordered subset — by storing the full
    # over-fetched list we let the citation computation see candidates
    # the user-facing response truncated.
    cache_nodes = _build_log_nodes(candidates, limit, with_path=True)
    if ranked is not None:
        _stamp_shown_ranks(cache_nodes, ranked)
    ctx_dict: Optional[dict] = None
    try:
        project_id_for_cache: Optional[str] = None
        try:
            _cfg = srv._try_resolve_project_config()
            if _cfg is not None:
                project_id_for_cache = getattr(_cfg, "project_id", None)
        except Exception:
            pass
        # v0.2.73 RL-9: resolve + stage the session_id INSIDE the ctx so the
        # citation write (which happens later, possibly in a different
        # process — the Stop-hook drain) carries it without re-resolving from
        # an env that may no longer be populated.
        try:
            from .telemetry_emit import resolve_session_id as _resolve_sid

            _staged_session = _resolve_sid(session_id or "")
        except Exception:  # noqa: BLE001
            _staged_session = session_id or ""
        ctx_dict = {
            "nodes": cache_nodes,
            "query_emb": list(query_emb) if query_emb else None,
            "active_model": embedding_model,
            "embedding_source": embedding_source,
            "embedding_dim": embedding_dim,
            "project_id": project_id_for_cache,
            "project_name": getattr(srv, "PROJECT_NAME", "") or "",
            "task_type": task_type,
            "session_id": _staged_session,
        }
        # v0.2.71 Sweep-C: stage the dual-log decision + the OTHER slot's triple
        # so the citation second-event (slot-suffixed task_id) can fire at the
        # same time as the active citation. ``other_nodes`` carries each node's
        # other-slot vector under ``n_emb`` so ``compute_citation`` can compute
        # the other-model cosine without re-fetching; suppressed when no node has
        # the other slot (the second citation event is then skipped downstream).
        if dual_log:
            other_nodes = _build_other_slot_log_nodes(candidates, limit, ranked, with_path=True)
            if other_nodes:
                ctx_dict["dual_log"] = True
                ctx_dict["other_embedding_source"] = other_embedding_source
                ctx_dict["other_embedding_dim"] = other_embedding_dim
                ctx_dict["other_embedding_model"] = other_embedding_model
                ctx_dict["other_query_emb"] = (
                    list(other_query_emb) if other_query_emb else None
                )
                ctx_dict["other_nodes"] = other_nodes
    except Exception as exc:
        logger.debug("_populate_citation_cache: write failed (%s)", exc)

    # F-QUEUE: durable pending file (backstop for the deferred-citation drain).
    # S1 (v0.2.70): this is the SINGLE stage point for BOTH paths — the hook
    # path threads its resolved session_id through RerankRequest and relies on
    # this stage exclusively (no separate hook-side re-stage). ``source`` is
    # derived from task_type: only the long-lived MCP path runs an in-process
    # monitor, so only it is tagged
    # "mcp"; hook-path tasks are "hook" (no monitor → drain always processes).
    # The monitor CLAIMS its own file before computing (W6-FIN) and deletes
    # it once the write lands, so monitor and drain never both score it.
    staged_path = None
    if stage_pending_file and ctx_dict is not None:
        try:
            from claude_mcp_servers.rl_client.citation_pending import stage_pending
            from .telemetry_emit import resolve_session_id

            staged_session = resolve_session_id(session_id or "")
            # v0.2.106 (training-readiness survey G5): a pending file is only
            # useful when a CHAT exists that a drain can attribute it to —
            # either an explicit session anchor (the hook paths' VCT_SESSION_ID
            # from the hook payload) or a Claude Code session around this
            # process (``CLAUDE_CODE_SESSION_ID`` — exported to MCP servers and
            # Bash-tool commands, verified v0.2.105), whose transcript a drain
            # can hold the query against. With NEITHER (a human running
            # ``kg-search`` in a plain shell) no answer will ever follow and
            # no transcript can ever be attributed: the file would rot for
            # the 7-day abandoned collector (measured: every kg_search_cli
            # retrieval on the maintainer's install unpaired; the collector
            # removes such files as ``no_transcript``). Stage nothing — the
            # retrieval event still emits (query-distribution signal).
            if staged_session or os.environ.get("CLAUDE_CODE_SESSION_ID"):
                # v0.2.75 P3g: read the counter from its single home
                # (``rl_state``), not the stale re-exported ``srv._rl_call_seq``
                # copy.
                try:
                    from claude_mcp_servers.weaviate_mcp import rl_state as _rl_state
                    staged_seq = getattr(_rl_state, "_rl_call_seq", None)
                except Exception:  # noqa: BLE001 — soft-fail, staging is best-effort
                    staged_seq = getattr(srv, "_rl_call_seq", None)
                source = "mcp" if task_type == "mcp_interactive" else "hook"
                staged_path = stage_pending(
                    session_id=staged_session,
                    task_id=task_id,
                    seq=staged_seq if source == "mcp" else None,
                    query=query,
                    ctx=ctx_dict,
                    source=source,
                )
            else:
                logger.debug(
                    "_populate_citation_cache: no chat anchor (no session id, no "
                    "CLAUDE_CODE_SESSION_ID); pending file not staged for %s",
                    task_id[:8],
                )
        except Exception as exc:
            logger.debug("_populate_citation_cache: stage_pending failed (%s)", exc)

    # The in-memory entry the answer monitor reads. Stored AFTER the stage
    # (v0.2.102 W6-FIN) so it can carry the staged path: the monitor claims
    # that file before it computes — the same claim the Stop-hook drains
    # take — and "staged, now gone" then means a drain already scored it.
    # The key lives only in memory; the pending file's own ctx never has it.
    if cache_in_memory and ctx_dict is not None:
        try:
            from claude_mcp_servers.rl_client.citation_pending import CTX_PENDING_PATH_KEY

            entry = dict(ctx_dict)
            if staged_path is not None:
                entry[CTX_PENDING_PATH_KEY] = str(staged_path)
            _store_compact_ctx(srv, task_id, entry)
        except Exception as exc:
            logger.debug("_populate_citation_cache: write failed (%s)", exc)


def _store_compact_ctx(srv: Any, task_id: str, ctx_dict: dict) -> None:
    """Store ``ctx_dict`` compacted in the citation cache, then enforce bounds.

    W6-MEM: ``rl_state._rl_node_content_cache`` held 256 entries of 5-9 MB of
    float lists each. Entries are now compacted (``ctx_compact``) and the cache
    is bounded by estimated BYTES (``memory_bounds.node_cache_max_bytes``) as
    well as by ``_RL_NODE_CACHE_MAX`` entries. Oldest entries are evicted first;
    the entry just stored is never evicted (a single oversized ctx still serves
    its own monitor).

    The per-key sizes live in ONE home, ``rl_state._rl_node_content_cache_sizes``
    (W6-MEM R3: read there directly, no local fallback). Every writer keeps it
    in step — this function on store and eviction, the monitor on its pop at
    fire time — so a store costs one size estimate (the new entry) plus one
    pass of dict lookups over the at most ``_RL_NODE_CACHE_MAX`` keys to total
    the bytes; nothing already sized is re-estimated. Keys the ledger has never
    seen (an entry stored by another path) are sized once and recorded, and
    ledger keys absent from the cache are pruned only when the ledger is larger
    than the cache, the one state that can leave stale keys behind.
    """
    from claude_mcp_servers.weaviate_mcp import rl_state

    from .ctx_compact import compact_ctx
    from .memory_bounds import approx_heap_bytes, node_cache_max_bytes

    cache = srv._rl_node_content_cache
    sizes = rl_state._rl_node_content_cache_sizes
    compact = compact_ctx(ctx_dict)
    cache[task_id] = compact
    sizes[task_id] = approx_heap_bytes(compact)
    total = 0
    for key, value in cache.items():
        size = sizes.get(key)
        if size is None:
            size = sizes[key] = approx_heap_bytes(value)
        total += size
    if len(sizes) > len(cache):
        for stale in [k for k in sizes if k not in cache]:
            del sizes[stale]
    max_entries = getattr(srv, "_RL_NODE_CACHE_MAX", 256)
    max_bytes = node_cache_max_bytes()
    for key in list(cache):
        if len(cache) <= max_entries and total <= max_bytes:
            break
        if key == task_id:
            continue
        cache.pop(key, None)
        total -= sizes.pop(key, 0)


def _clamp_unit_score(value: Any) -> float:
    """F-E (v0.2.70): clamp a telemetry score into the [0, 1] contract.

    Hybrid-fusion / BM25 paths can emit an UNBOUNDED ``score`` (observed max
    10.37 from the unnormalized ``mcp_interactive`` combiner). Such values
    leaked into ``rl_events`` and then ``compute_unified_targets`` clamped
    >1 → 1.0, silently mis-marking the node as max-cited. Normalizing/clamping
    at the WRITER boundary (here) stops NEW poison at the source rather than
    relying on a downstream clamp the offline trainer may not apply. A
    non-numeric score degrades to 0.0 (soft-fail — telemetry never raises).
    """
    try:
        s = float(value)
    except (TypeError, ValueError):
        return 0.0
    if s != s:  # NaN
        return 0.0
    if s < 0.0:
        return 0.0
    if s > 1.0:
        return 1.0
    return s


def _apply_emb_truncation(rec: "dict[str, Any]", state: Any) -> None:
    """Carry a KNOWABLE truncation state onto a telemetry log record (v4).

    ONE home for the only-when-known rule, used by BOTH log-node builders —
    ``_build_log_nodes`` (the ACTIVE slot's state, v0.2.92 m-R6-1) and
    ``_build_other_slot_log_nodes`` (the dual-log other slot's, v4) — so the
    two cannot drift on it. ``state`` may be True / False (real answers: an
    explicit False is a full-fidelity vector and must survive) or None /
    absent (UNKNOWN — the field stays ABSENT so the event resolves
    ``TRUNCATION_UNKNOWN`` downstream; see
    ``rl_logger.resolve_emb_truncation_state`` — never ``.get(..., False)``).
    """
    if state is not None:
        rec["emb_truncated"] = bool(state)


def _build_log_nodes(
    candidates: list[dict[str, Any]], limit: int, *, with_path: bool = False,
) -> list[dict[str, Any]]:
    """Reduce per-node fields to what telemetry actually needs.

    ``with_path``: keep ``file_path`` too, for the staged citation context only.
    An answer names a note mostly by its path; without it the citation check saw
    nothing but titles (until v0.2.114). No event and no container request
    carries it.

    Mirrors the pre-v0.2.52 reducer at ``server.py:4719``. Drops any
    Weaviate-internal cruft; preserves enrichment fields that the v3
    retrieval-event payload uses (``n_emb`` for unified-target training,
    ``linked_embs`` / ``linked_type_names`` for graph context,
    ``cos_*`` for similarity diagnostics).

    F-E (v0.2.70): the stored ``score`` is clamped to [0, 1] at this writer
    boundary (see ``_clamp_unit_score``) so unbounded hybrid-fusion values
    never reach ``rl_events`` / the training-target formula.
    """
    out: list[dict[str, Any]] = []
    for idx, n in enumerate(candidates):
        if not isinstance(n, dict):
            continue
        rec: dict[str, Any] = {
            "title": n.get("title", ""),
            "score": _clamp_unit_score(n.get("score", 0.0)),
            "tier": "top_k" if idx < limit else "extra_reference",
        }
        if with_path and n.get("file_path"):
            rec["file_path"] = str(n["file_path"])
        if n.get("emb"):
            rec["emb"] = n["emb"]
        if n.get("n_emb"):
            rec["n_emb"] = n["n_emb"]
        # v4 (v0.2.92, m-R6-1): the ACTIVE slot's per-node truncation state,
        # attached by the enrichment site from the chunk's persisted
        # ``truncated_slots`` property — the MAIN event's twin of the dual-log
        # second event's secondary-state carry below. Only-when-known.
        _apply_emb_truncation(rec, n.get("emb_truncated"))
        if n.get("linked_embs"):
            rec["linked_embs"] = n["linked_embs"]
        if n.get("linked_type_names"):
            rec["linked_type_names"] = n["linked_type_names"]
        if n.get("node_type"):
            rec["node_type"] = n["node_type"]
        if n.get("links"):
            rec["links"] = n["links"]
        for cos_field in ("cos_qn", "cos_ql", "cos_nl"):
            val = n.get(cos_field)
            if val is not None:
                rec[cos_field] = val
        # V52-J Edit 3 / V52-Q (2026-06-09): raw cosine score from
        # the source Weaviate distance (= 1.0 - distance), distinct
        # from the fused ``score`` field (which the RL rerank or the
        # hybrid combiner may have rewritten). The offline trainer
        # consumes both: fused score for ranking supervision, raw
        # cosine for embedding-quality drift detection.
        if n.get("score_cosine") is not None:
            # score_cosine = 1 - distance, normally bounded [0,1]; clamp
            # defensively (a negative Weaviate distance would push it >1).
            rec["score_cosine"] = _clamp_unit_score(n["score_cosine"])
        # v0.2.73 RL-7: the multi-chunk collapse stamps `chunks_matched`
        # (+ `best_chunk_number`) on every candidate — a node that matched on
        # N chunks is a stronger semantic signal than a single-chunk match at
        # the same score. Pre-RL-7 this reducer dropped both at the writer
        # boundary; preserve them so the v3 event carries the signal.
        if n.get("chunks_matched") is not None:
            try:
                rec["chunks_matched"] = int(n["chunks_matched"])
            except (TypeError, ValueError):
                pass
        if n.get("best_chunk_number") is not None:
            try:
                rec["best_chunk_number"] = int(n["best_chunk_number"])
            except (TypeError, ValueError):
                pass
        out.append(rec)
    return out


# ---- v0.2.71 Sweep-C: dual-RL-log fan-out helpers ------------------


def slot_suffixed_task_id(task_id: str, embedding_source: str) -> str:
    """Derive the second-slot event's task_id (``<task_id>:<slot>``).

    The hub enforces NO task_id uniqueness and the offline loader pairs the
    retrieval↔citation events by the bare task_id WITHIN an ``embedding_source``
    partition (RL-chat contract, 2026-06-30). Applying a deterministic ``:slot``
    suffix to BOTH the second retrieval event AND the second citation event keeps
    them paired in the OTHER source's corpus while leaving the ACTIVE-slot pair on
    the bare ``task_id`` (so the existing single-log path is byte-unchanged). The
    loader then filters retrievals by ``embedding_source``, so ``<tid>:qwen3`` lands
    cleanly in the qwen3 corpus and never collides with the active arctic event.
    """
    return f"{task_id}:{embedding_source}"


#: Fields of an ACTIVE-slot log record that live in the ACTIVE embedding space
#: (vectors, or cosines computed against active-space vectors). The dual-log
#: twin must never carry them AS THE ACTIVE SPACE WROTE THEM — they would be a
#: qwen3-space feature inside an arctic-space sample. The twin DROPS them and
#: then re-adds the ones it has an OTHER-space source for (``emb``/``n_emb`` ←
#: ``emb_other``, ``cos_qn`` ← ``cos_qn_other``, ``emb_truncated`` ←
#: ``emb_other_truncated``, and since v0.2.106 ``linked_embs`` /
#: ``linked_type_names`` ← ``linked_embs_other`` / ``linked_type_names_other`` —
#: survey G1: the v2 net's linked slots must not be zero for every twin).
#: ``cos_ql`` / ``cos_nl`` stay dropped: they are active-space scalars with no
#: other-space counterpart, and the offline trainer treats them as optional.
#: ``linked_type_names`` is the index-parallel label array of ``linked_embs``
#: and goes with it.
_ACTIVE_SPACE_ONLY_FIELDS = (
    "emb", "n_emb", "cos_qn", "cos_ql", "cos_nl",
    "linked_embs", "linked_type_names", "emb_truncated",
)


def _build_other_slot_log_nodes(
    candidates: list[dict[str, Any]],
    limit: int,
    ranked: Optional[list[Any]] = None,
    *,
    with_path: bool = False,
) -> list[dict[str, Any]]:
    """Reduce candidates to telemetry log-nodes using the OTHER slot's vectors.

    v0.2.100 F2: built FROM ``_build_log_nodes`` output with the vectors
    swapped, so the two builders cannot drift. Pre-F2 this was a separate
    reducer that silently dropped ``shown_rank`` (the RL-1 presented-order
    label), ``chunks_matched`` and ``best_chunk_number`` — the arctic net got
    poorer samples than the qwen3 net from the very same retrieval.

    Per node: every non-space field of the active record is kept verbatim
    (title, score, tier, node_type, links, score_cosine, chunks_matched,
    best_chunk_number, and ``shown_rank`` when ``ranked`` is given); the
    active-space fields (:data:`_ACTIVE_SPACE_ONLY_FIELDS`) are dropped and
    replaced by the other slot's: ``emb`` / ``n_emb`` ← ``emb_other``,
    ``cos_qn`` ← ``cos_qn_other``, ``emb_truncated`` ← ``emb_other_truncated``
    (only-when-known), and — v0.2.106, survey G1 — ``linked_embs`` /
    ``linked_type_names`` ← ``linked_embs_other`` / ``linked_type_names_other``
    (packed by the enrichment from the SAME fetched rows, same order and
    _RL_MAX_LINKED cap, so the twin's linked slots have the active event's
    SHAPE in the other slot's SPACE; a linked row without an other-slot
    vector is absent, never fabricated). Candidates lacking an ``emb_other``
    are SKIPPED (the twin only carries nodes whose other-slot vector
    genuinely exists — never fabricates); ``tier`` keeps the candidate's
    ORIGINAL index, as before.
    """
    base = _build_log_nodes(candidates, limit, with_path=with_path)
    if ranked is not None:
        _stamp_shown_ranks(base, ranked)
    # _build_log_nodes skips non-dict candidates, so re-pair by filtering the
    # same way (order is preserved).
    dict_cands = [n for n in candidates if isinstance(n, dict)]
    out: list[dict[str, Any]] = []
    for n, rec in zip(dict_cands, base):
        emb_other = n.get("emb_other")
        if not emb_other:
            continue
        twin = {k: v for k, v in rec.items() if k not in _ACTIVE_SPACE_ONLY_FIELDS}
        # The other slot's per-node vector serves as BOTH ``emb`` and ``n_emb``
        # (the citation cosine side reads ``n_emb`` first).
        twin["emb"] = emb_other
        twin["n_emb"] = emb_other
        # v4 (2026-09-04): the other slot's per-node truncation state, through
        # the same only-when-known carry helper the MAIN builder uses.
        _apply_emb_truncation(twin, n.get("emb_other_truncated"))
        cos_other = n.get("cos_qn_other")
        if cos_other is not None:
            twin["cos_qn"] = cos_other
        # v0.2.106 (survey G1): the OTHER slot's linked-slot vectors, with the
        # same field names the trainer reads — same packing order and cap as
        # the active record's (the enrichment calls the ONE packer for both).
        linked_other = n.get("linked_embs_other")
        if linked_other:
            twin["linked_embs"] = linked_other
            types_other = n.get("linked_type_names_other")
            if types_other:
                twin["linked_type_names"] = types_other
        out.append(twin)
    return out


def hand_off_deferred(items: "tuple | list") -> str:
    """Send ``RerankResult.deferred`` without holding the caller (W5R-07).

    Call AFTER the caller's output is printed and flushed. See
    ``deferred_emit.hand_off``; this wrapper threads this module's
    ``emit_rl_event`` binding through so the inline fallback uses the same
    emitter as every other send here."""
    return _deferred_emit.hand_off(items, emit=emit_rl_event)


def _record_twin_shortfall(req: "RerankRequest", task_id: str, produced: int) -> None:
    """W5R-08: a twin that was WANTED (``req.dual_log``) but comes out empty or
    partial is a loss of training signal — record it in the ledger instead of
    a DEBUG line. ``produced`` = twin nodes built; the reference is the set of
    nodes the primary event logs (dict candidates, as ``_build_log_nodes``)."""
    try:
        wanted = sum(1 for n in req.candidates if isinstance(n, dict))
        if not wanted or produced >= wanted:
            return
        from vco_lib.rl_telemetry_loss import (
            KIND_DUAL_PARTIAL,
            KIND_DUAL_SKIP,
            record_loss,
        )

        if produced == 0:
            record_loss(
                KIND_DUAL_SKIP, "no_other_slot_vectors",
                task_type=req.task_type, task_id=task_id,
                embedding_source=req.other_embedding_source, nodes=wanted,
            )
        else:
            record_loss(
                KIND_DUAL_PARTIAL, "missing_other_slot_vectors",
                task_type=req.task_type, task_id=task_id,
                embedding_source=req.other_embedding_source,
                missing=wanted - produced, nodes=wanted,
            )
    except Exception as exc:  # noqa: BLE001 — a ledger write never breaks a search
        logger.debug("dual-log: shortfall could not be recorded (%s)", exc)


def _build_other_slot_event(
    task_id: str,
    req: "RerankRequest",
    ranked: Optional[list[Any]] = None,
    rl_used: bool = False,
) -> "Optional[DeferredEmit]":
    """Build the second (other-slot) retrieval event, or ``None`` when no
    candidate carries the other slot.

    Builds the other-slot log-nodes (skipping candidates with no other-slot
    vector). When NO candidate has the other slot, the second event is SUPPRESSED
    (we do not write a node-less happy-path event — that would mis-signal). The
    writer is the OTHER-slot writer, resolved via ``_get_rl_telemetry_writer_for``
    keyed on ``other_embedding_source`` (the per-(project, emb_source) cache
    already isolates the two writers — no new caching code). An empty or partial
    twin is recorded in the loss ledger (W5R-08).
    """
    other_nodes = _build_other_slot_log_nodes(req.candidates, req.limit, ranked)
    _record_twin_shortfall(req, task_id, len(other_nodes))
    if not other_nodes:
        logger.debug(
            "dual-log: no candidate carries the other slot; suppressing second event"
        )
        return None

    other_src = req.other_embedding_source
    other_task_id = slot_suffixed_task_id(task_id, other_src or "other")
    other_ev = RetrievalEvent(
        query=req.query,
        query_emb=req.other_query_emb,
        embedding_source=other_src,
        embedding_dim=req.other_embedding_dim,
        embedding_model=req.other_embedding_model,
        nodes=other_nodes,
        task_id=other_task_id,
        task_type=req.task_type,
        session_id=req.session_id,
        failure_mode=req.failure_mode,
        failed_collections=list(req.failed_collections),
        # F2: the twin describes the SAME presented list as the active event.
        rl_used=rl_used,
    )
    return DeferredEmit(
        other_ev, (other_src, req.other_embedding_dim, req.other_embedding_model)
    )


def _emit_other_slot_event(
    task_id: str,
    req: "RerankRequest",
    ranked: Optional[list[Any]] = None,
    rl_used: bool = False,
) -> None:
    """Build and send the second (other-slot) retrieval event now. Soft-fail,
    no-op when empty (see :func:`_build_other_slot_event`)."""
    try:
        twin = _build_other_slot_event(task_id, req, ranked, rl_used)
        if twin is not None:
            emit_deferred_now([twin], emit=emit_rl_event)
    except Exception as exc:
        logger.debug("dual-log: second emit raised (%s)", exc)
