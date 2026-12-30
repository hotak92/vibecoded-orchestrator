#!/usr/bin/env python3
"""
Quick KG search with RL reranking — uses the same pipeline as the weaviate MCP.

Called by the hook router for context injection with RL-reranked results.
Runs the MCP server's OWN query/format code (same collections fan-out, access
filter, RL pipeline, score-driven verbosity tiers) — since v0.2.102 W6-M
through ``weaviate_mcp.kg_host.host()``: the server module when one is already
loaded, otherwise the light ``weaviate_mcp.kg_query_core`` host, which reads
Weaviate over plain HTTP (``weaviate_mcp.kg_http``) instead of paying ~0.7 s
to import weaviate-client + the MCP SDK on every hook run.

Usage:
    python rl_kg_search.py "query text" [--limit 1]

Output: human-readable text with title | type | score=X.XX | content,
formatted per the score-driven tier system in
claude_mcp_servers/weaviate_mcp/kg_query_core.py (_get_result_verbosity_by_score and
_format_result_by_tier).
"""
import asyncio
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

# Add parent dir so we can import weaviate_mcp, and the orchestrator root so
# `claude_mcp_servers.*` / `vco_lib` import without relying on the caller's cwd.
# v0.2.100 F3: hooks in EVERY project now run THIS file from the orchestrator
# root (located via VCT_ORCHESTRATOR_ROOT / VCT_INSTALL_ROOT), with cwd in the
# calling project — so the cwd can no longer be assumed to be the root.
# Identity is NOT taken from this file's location: the KG host
# (`weaviate_mcp.kg_query_core`, or the server when loaded) resolves the
# project from CLAUDE_PROJECT_DIR (the calling project), and the
# collections/permissions come from that project's hub config and env.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
_ORCH_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
if _ORCH_ROOT not in sys.path:
    sys.path.insert(1, _ORCH_ROOT)

#: v0.2.100 F1: hard cap on the dual-RL-log SECONDARY query embed on this
#: (hook) path. Past it the twin event is skipped and the skip is recorded in
#: the RL telemetry loss ledger; the primary event is unaffected. Sized well
#: inside the hook's 7 s inner timeout (warm secondary embed: ~30-150 ms).
HOOK_DUAL_EMBED_BUDGET_S = 1.0
#: v0.2.100 W5R-07: pre-tool-use runs SYNCHRONOUSLY under a 3 s harness
#: timeout on every Edit/Write (pre-edit has 8 s). Interpreter + imports
#: (~0.9 s) + search (~1.3 s) + a 1 s cap could overrun it and lose the
#: injection, so that hook's twin embed gets a tighter cap. A warm secondary
#: embed takes ~30-150 ms; a cold one is recorded as a timeout, not hidden.
PRE_TOOL_USE_DUAL_EMBED_BUDGET_S = 0.4


def dual_embed_budget_s(task_type: str) -> float:
    """The secondary-embed cap for this hook (see the two constants above)."""
    if task_type == "pre_tool_use_kg_search":
        return min(PRE_TOOL_USE_DUAL_EMBED_BUDGET_S, HOOK_DUAL_EMBED_BUDGET_S)
    return HOOK_DUAL_EMBED_BUDGET_S


#: v0.2.110 INJECT 3 — the recency boost. A KG node CREATED or UPDATED within
#: this many hours outranks an older node whose score is at most
#: :data:`RECENT_NODE_BOOST` higher — a near-tie. Field report: the
#: highest-value injection a long session missed was the same-day node that
#: contradicted the claim being made; plain score order handed every
#: near-tie to an older node a hair above it.
#: The boost lives in the SORT KEY ONLY (:func:`recency_sort_key`): the
#: printed score is the plain cosine score, the surface floor is applied to
#: the plain score, and a below-floor node ranks behind every above-floor
#: one — recent or not — so it can never push an above-floor node out of the
#: row cap. "Recent" = the newest of ``updated_at`` / ``created_at`` within
#: the window; a missing or unparseable stamp is never recent.
RECENT_NODE_WINDOW_H = 48
RECENT_NODE_BOOST = 0.01


def _node_stamp(row: dict) -> "datetime | None":
    """The node's newest ``updated_at`` / ``created_at`` as an aware UTC
    datetime, or None when neither is usable. Weaviate returns a datetime
    for a ``date`` property; a string stamp (frontmatter passthrough, a
    test double) goes through the one ISO-stamp home
    (``vco_lib.kg_sync_recency.parse_stamp`` — `Z` suffix and naive-as-UTC
    included)."""
    newest = None
    for field in ("updated_at", "created_at"):
        raw = (row or {}).get(field)
        when = None
        if isinstance(raw, datetime):
            when = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
            when = when.astimezone(timezone.utc)
        elif isinstance(raw, str):
            from vco_lib.kg_sync_recency import parse_stamp  # noqa: PLC0415

            when = parse_stamp(raw)
        if when is not None and (newest is None or when > newest):
            newest = when
    return newest


def _is_recent_node(row: dict, *, now: "datetime | None" = None) -> bool:
    """Was this node created or updated inside :data:`RECENT_NODE_WINDOW_H`?"""
    stamp = _node_stamp(row)
    if stamp is None:
        return False
    reference = now or datetime.now(timezone.utc)
    age = reference - stamp
    return timedelta(hours=0) <= age <= timedelta(hours=RECENT_NODE_WINDOW_H)


def recency_sort_key(row: dict, *, floor: "float | None" = None,
                     now: "datetime | None" = None) -> tuple:
    """The KG leg's descending sort key for one candidate row.

    ``(above_floor, score + boost)``. The first arm is 1 for a row at or
    above the surface floor (every row when no floor applies, i.e. the
    interactive CLI), 0 below it — so recency reorders near-ties inside the
    admitted set and nothing crosses the floor because of the boost. The
    second arm is the plain ``score`` plus :data:`RECENT_NODE_BOOST` for a
    recent node; the row's own ``score`` is never modified."""
    score = float((row or {}).get("score") or 0.0)
    above = 1 if floor is None or score >= floor else 0
    return (above, score + (RECENT_NODE_BOOST if _is_recent_node(row, now=now) else 0.0))

#: v0.2.100 W5R-14: each caller says which search this is, so pre-edit,
#: pre-bash, pre-tool-use and subagent-start events (and their loss-ledger
#: lines) stay distinguishable. ``--task-type`` wins; else the hook's
#: ``VCO_RL_TASK_TYPE``; else an interactive CLI run.
#: v0.2.101 WP-B1: the injection-redesign surfaces partition the corpus by
#: surface — the four new types MUST exist before any wrapper sets them
#: (PLAN-V02101 risk table: "RL corpus gap during the transition").
#: ``pre_search_kg_search`` is registered even though the SEARCH/Grep
#: profiles run no KG leg today (vco_lib/inject_intent.py §2.1 table): an
#: unknown value must never leak free text into the partition key, and the
#: type is correct the day a KG leg is enabled there.
TASK_TYPE_ENV = "VCO_RL_TASK_TYPE"
DEFAULT_TASK_TYPE = "cli_kg_search"
KNOWN_TASK_TYPES = (
    "pre_edit_kg_search",
    "pre_bash_kg_search",
    "pre_tool_use_kg_search",
    "subagent_kg_search",
    "cli_kg_search",
    "pre_read_kg_search",
    "pre_write_kg_search",
    "pre_search_kg_search",
    "agent_brief_kg_search",
    # v0.2.102 W6-F: the UserPromptSubmit surface (the router's `prompt`
    # profile) — its own partition, never free text in the corpus key.
    "prompt_kg_search",
)


def resolve_task_type(arg: "str | None") -> str:
    """The task_type for this run: ``--task-type`` > ``$VCO_RL_TASK_TYPE`` >
    ``cli_kg_search``. Unknown values fall back to the default rather than
    writing free text into the training corpus's partition key."""
    for cand in (arg, os.environ.get(TASK_TYPE_ENV)):
        val = (cand or "").strip()
        if val in KNOWN_TASK_TYPES:
            return val
    return DEFAULT_TASK_TYPE


#: How much further a search looks when excluded notes filled its first page.
_EXCLUDE_REFILL = 4


def stage_no_results_event(
    args,
    task_type: str,
    vector,
    deferred_events: tuple,
    *,
    embedding_source: str,
    embedding_model: str,
    embedding_dim: int,
    failure_mode: str = "no_results",
) -> tuple:
    """Build the degraded retrieval event for a ZERO-RESULT search (W3R-6,
    v0.2.102).

    Pre-fix the hook-KG path returned early on empty results with NO event,
    so "no event" was indistinguishable from "no search" — censoring the
    query-distribution + failure-rate signal (the MCP ``hybrid_search`` path
    has always emitted a degraded ``failure_mode`` event on total failure).
    ``failure_mode`` is ``"all_excluded"`` when notes were found but every one
    sits in a folder left out of automatic notes: not a failed search.
    The event (``nodes=[]``, ``failure_mode="no_results"``) goes through the
    same consumer gate (``_retrieval_emit_has_consumer`` — local logging off
    AND no upload consent ⇒ no event) and the same emit machinery as a
    populated search; ``emit_rl_event`` treats that shape as the SKIPPED
    validation tier and writes it.

    Hook path: returns ``deferred_events`` with the event appended — the
    caller's ``finally`` hands it off AFTER stdout is flushed, so the hook
    never waits on the POST. CLI path: emits inline (interactive; the
    populated path emits inline there too). Returns the input unchanged on
    any error — telemetry never breaks a search that found nothing.
    """
    try:
        from claude_mcp_servers.rl_client.search_pipeline import (
            _retrieval_emit_has_consumer,
        )

        if not _retrieval_emit_has_consumer():
            return deferred_events
        import uuid as _uuid

        from claude_mcp_servers.rl_client.deferred_emit import DeferredEmit
        from claude_mcp_servers.rl_client.telemetry_emit import (
            RetrievalEvent,
            emit_rl_event,
            resolve_session_id,
        )

        ev = RetrievalEvent(
            query=args.query,
            query_emb=list(vector) if vector else None,
            embedding_source=embedding_source,
            embedding_dim=embedding_dim,
            embedding_model=embedding_model,
            nodes=[],
            task_id=f"{task_type.removesuffix('_kg_search')}_{_uuid.uuid4().hex[:8]}",
            task_type=task_type,
            session_id=resolve_session_id(""),
            failure_mode=failure_mode,
        )
        if getattr(args, "hook_format", False):
            return tuple(deferred_events) + (DeferredEmit(ev),)
        emit_rl_event(ev)
        return deferred_events
    except Exception as exc:  # noqa: BLE001 — telemetry never breaks a search
        print(f"rl_kg_search: no-results event not emitted ({exc})", file=sys.stderr)
        return deferred_events


async def embed_hook_query(text: str, collection: str | None = None):
    """Embed the hook's retrieval query through the MCP QUERY-side method.

    v0.2.101: every search path must embed its QUERY through
    ``weaviate_mcp.server._get_search_vector`` (which applies the active
    model's query prefix) — never the document-side ``embed_text``. The
    hook-injection context query is a distinct use, so it carries its own
    ``task`` wording (``hook_injection``).

    Kept as a named helper so the hook↔query-method wiring is asserted
    BEHAVIOURALLY (mutate this task or the wiring and the test goes red),
    rather than by a source scan.

    ``collection`` (v0.2.102 W6-I; default: the project's own KG): embed with
    the model that KG collection is RECORDED as complete in — the selected
    model once its slot is complete (``weaviate_mcp.server._kg_search_vector``,
    which IS ``_get_search_vector`` in the steady state).
    """
    kg = _kg_host()
    return await kg._kg_search_vector(
        text, kg.KG_COLLECTION if collection is None else collection, task="hook_injection",
        steady=kg._get_search_vector)


def _kg_host():
    """The module the KG search reads its query/format code from (v0.2.102 W6-M).

    ``weaviate_mcp.server`` whenever a server module is already loaded in this
    process (a code-graph leg that imported it, the test suite — so every
    ``patch("weaviate_mcp.server.X")`` still applies here); otherwise the light
    ``weaviate_mcp.kg_query_core``, the SAME code moved out of the server, whose
    Weaviate client is the plain-HTTP read adapter. One resolver, one home:
    ``weaviate_mcp.kg_host.host``.
    """
    from weaviate_mcp.kg_host import host

    return host("weaviate_mcp")


def _rl_model_name(collection: str, default: str) -> str:
    """The model the RL log records for ``collection``'s query (W6-I): the
    recorded model while a newly selected one fills, else ``default`` (the
    pre-W6-I label, unchanged in the steady state)."""
    try:
        from vco_lib.kg_embed_model import recorded_query_model

        return recorded_query_model(collection) or default
    except Exception:  # noqa: BLE001 — a label, never a search failure
        return default


async def main():
    parser = argparse.ArgumentParser(description="KG search with RL reranking")
    parser.add_argument("query", help="Search query")
    parser.add_argument("--limit", type=int, default=3, help="Max results (default: 3)")
    parser.add_argument(
        "--hook-format",
        action="store_true",
        help="Prefix each result header with 'KG: ' so the pre-edit hook can dedup by title",
    )
    # WP-E (v0.2.92): a PATH, never text — the shared query_enrichment module
    # reads the transcript tail in-process and composes the enriched query
    # here. Passing text through argv would put conversation content (incl.
    # thinking) into `ps`/hook command logs, which the WP-E privacy rule
    # forbids. Absent/unreadable/empty transcript degrades to "no enrichment
    # available", never an error.
    parser.add_argument(
        "--transcript",
        default=None,
        help="Path to the live Claude Code JSONL transcript (for query enrichment)",
    )
    parser.add_argument(
        "--task-type",
        default=None,
        choices=KNOWN_TASK_TYPES,
        help=f"RL task_type of this search (default: ${TASK_TYPE_ENV}, else {DEFAULT_TASK_TYPE})",
    )
    # v0.2.101 WP-B1: injection-profile mode. The §2.1 noise-gate table
    # (vco_lib/inject_intent.py — the ONE home) replaces the interactive
    # score tiers for hook-injection surfaces: a per-surface floor, a
    # titles-only tier below 0.85, a per-surface ceiling tier at/above 0.85,
    # row and char caps. `_get_result_verbosity_by_score` and the KG_TIER_*
    # tunables stay the default for explicit searches and the MCP — this flag
    # does NOT touch interactive tiers.
    from vco_lib.inject_intent import KG_PROFILES

    parser.add_argument(
        "--injection-profile",
        default=None,
        choices=list(KG_PROFILES),
        help=("apply the §2.1 injection noise-gate table for this surface "
              "profile instead of the interactive score tiers"),
    )
    args = parser.parse_args()
    task_type = resolve_task_type(args.task_type)
    header_prefix = "KG: " if args.hook_format else ""

    from vco_lib.inject_intent import (
        inject_exclude_folders,
        inject_path_excluded,
        kg_gate,
    )

    gate = kg_gate(args.injection_profile) if args.injection_profile else None
    excluded_folders = (
        inject_exclude_folders()
        if gate is not None and gate.exclude_folders else ()
    )
    emptied_by_exclusion: list[str] = []
    if args.injection_profile and gate is None:
        # A profile with NO KG leg (§2.1: bash_search / grep) must never
        # reach this script from the router; if it does, stay silent rather
        # than fall back to interactive tiers (which would inject BELOW the
        # surface's floor). Exit before paying any weaviate import.
        return

    # Import the MCP server's internals
    # V52-J (v0.2.52): rerank+emit is now routed through the canonical
    # ``rl_client.search_pipeline.rerank_and_emit`` so every KG-search
    # entry point shares one chokepoint for telemetry + RL rerank.
    # Pre-v0.2.52 this script reached into ``server._rl_cache_and_rerank``
    # directly; the new pipeline owns the license-tier gate, the RL RPC
    # cache, the citation-cache populate, the answer-monitor spawn, and
    # the v3 retrieval-event emit (with the 3-layer session_id resolution
    # + project_id propagation fixes). Caller still owns Weaviate fan-out
    # because the pipeline is intentionally orthogonal to retrieval
    # strategy.
    # v0.2.102 W6-M: the same names, read off the KG host — the server module
    # when one is loaded (identical to the former `from weaviate_mcp.server
    # import …`), else the light `kg_query_core` (plain-HTTP Weaviate client).
    kg = _kg_host()
    get_weaviate_client = kg.get_weaviate_client
    _format_obj = kg._format_obj
    _enrich_with_adjacent_chunks = kg._enrich_with_adjacent_chunks
    _get_result_verbosity_by_score = kg._get_result_verbosity_by_score
    _format_result_by_tier = kg._format_result_by_tier
    _kg_collections_to_search = kg._kg_collections_to_search
    _filter_cross_project_access = kg._filter_cross_project_access
    _embedding_dim_for = kg._embedding_dim_for
    _collapse_to_one_per_node = kg._collapse_to_one_per_node
    resolve_and_enrich_dual = kg.resolve_and_enrich_dual
    KG_COLLECTION = kg.KG_COLLECTION
    EMBEDDING_SOURCE = kg.EMBEDDING_SOURCE
    EMBEDDING_MODEL = kg.EMBEDDING_MODEL
    _RL_OVERFETCH = kg._RL_OVERFETCH
    from claude_mcp_servers.rl_client.search_pipeline import (
        RerankRequest,
        dual_log_request_fields,
        hand_off_deferred,
        rerank_and_emit,
    )
    import uuid

    deferred_events: tuple = ()
    client = get_weaviate_client()
    try:
        # P1-D (2026-05-08): fan out across self + shared + peer KGs from
        # the launcher's access matrix (VCT_KG_ACCESS_LIST). Pre-fix this
        # script queried only KG_COLLECTION, so the pre-edit hook missed
        # peer-project context that the launcher GUI had granted —
        # turning the access matrix into a UI-only feature with no
        # runtime effect.
        collections_to_search = _kg_collections_to_search(include_dev=False)

        fetch_limit = args.limit * _RL_OVERFETCH

        # WP-E (v0.2.92): when the trigger is SHORT relative to the embedding
        # model's capacity, enrich it with recent conversation text (walking
        # backwards through the transcript) before it becomes the retrieval
        # query. When the trigger is already long/oversized, build_query
        # leaves it unchanged and the existing is_oversized/chunk_query flow
        # below takes over — "over -> chunk; do not enrich" per the user's
        # spec (DECISIONS-2026-09-03 R30). `args.query` (the raw trigger) is
        # kept for the --hook-format identifier lines and the RL telemetry
        # query field (§6 Q2 default: raw trigger, never enriched text).
        from vco_lib.query_enrichment import build_query as _build_query
        _enriched = _build_query(
            args.query,
            transcript_path=args.transcript,
            embedding_models=[EMBEDDING_MODEL],
        )
        effective_query = _enriched.text

        # Run the search across each collection and merge candidates by
        # title-keyed best score. The MCP server's hybrid_search /
        # semantic_graph_search already do this — we replicate the
        # minimum: per-collection over-fetch, then sort + take top-k for
        # the RL rerank.
        if EMBEDDING_SOURCE == "weaviate":
            vector = None
            target_name = None
        else:
            from vco_lib.embed_outage import (
                EmbeddingBackendUnavailable,
                hook_unavailable_line,
            )

            try:
                vector, target_name = await embed_hook_query(effective_query)
            except EmbeddingBackendUnavailable as exc:
                # v0.2.102 W6-B2 (owner ruling 2026-10-10): the embedder that
                # serves the KG's model stayed down past the transient retry.
                # A hook shows ONE visible line (never a silent empty result,
                # never another model's vector); the CLI fails loudly.
                if args.hook_format:
                    print(hook_unavailable_line("kg"))
                    return
                print(f"❌ {exc}", file=sys.stderr)
                raise SystemExit(1) from exc
        # F-G (v0.2.70): the active named-vector slot (e.g. "qwen3_embed"). The
        # hook path historically attached NO node vector at all, so EVERY
        # hook-driven retrieval (≈72% of all events) carried no n_emb → cosine
        # citations were structurally impossible. We now request include_vector
        # and run the same emb-enrichment the MCP path uses.
        query_target = target_name or ""

        # Per-(query-text, vector) KG fan-out across all granted collections.
        # Extracted as a reusable closure so the single-query path AND the
        # oversized-query per-chunk path share ONE fan-out (no duplication).
        # W6-I: a collection still recorded in another model (a selected one
        # whose slot is not complete yet) is searched with ITS model's vector
        # — one embed per (query text, slot); the given vector serves every
        # collection recorded in the project KG's model (the steady state).
        _per_slot: dict = {}

        # v0.2.107 HR-1: collections whose query FAILED (not "returned
        # nothing"). The router caches an empty answer for 300 s only when
        # the lookup FINISHED; a search that failed on a collection which
        # could have contributed is an ERROR, never "nothing above the floor".
        # A collection Weaviate positively reports as absent (a peer that was
        # never indexed) is not a failure: it can contribute nothing.
        failed_collections: set[str] = set()

        def _note_query_failure(coll_name: str) -> None:
            exists = getattr(client.collections, "exists", None)
            if exists is not None:
                try:
                    if exists(coll_name) is False:
                        return
                except Exception:  # noqa: BLE001 — unconfirmed → a failure
                    pass
            failed_collections.add(coll_name)

        async def _vector_for(coll_name: str, q_text: str, q_vector):
            if EMBEDDING_SOURCE == "weaviate" or q_vector is None:
                return q_vector, query_target
            from vco_lib.kg_embed_model import recorded_query_slot, target_text_model, text_model_slot

            slot = recorded_query_slot(coll_name) or text_model_slot(target_text_model())[0]
            if not query_target or slot == query_target:
                return q_vector, query_target
            key = (q_text, slot)
            if key not in _per_slot:
                _per_slot[key] = await embed_hook_query(q_text, coll_name)
            return _per_slot[key]

        async def _retrieve_for_vector(q_text: str, q_vector, q_limit: int) -> list[dict]:
            out: list[dict] = []
            for coll_name in collections_to_search:
                try:
                    coll = client.collections.get(coll_name)
                except Exception:
                    # Collection may not exist (peer never indexed yet) — skip;
                    # anything else is a failed query (HR-1).
                    _note_query_failure(coll_name)
                    continue
                c_vector, c_target = await _vector_for(coll_name, q_text, q_vector)
                def _query(n: int) -> list:
                    if EMBEDDING_SOURCE == "weaviate":
                        found = coll.query.near_text(
                            query=q_text,
                            limit=n,
                            return_metadata=["distance"],
                        )
                    else:
                        nv_kwargs: dict[str, Any] = dict(
                            near_vector=c_vector,
                            limit=n,
                            return_metadata=["distance"],
                            # F-G: ask Weaviate to return the per-object vector so
                            # we can attach `emb` (and thus n_emb) on the hook path.
                            include_vector=True,
                        )
                        if q_target := c_target:
                            nv_kwargs["target_vector"] = q_target
                        found = coll.query.near_vector(**nv_kwargs)
                    return list(found.objects or [])

                def _allowed(objects: list) -> list:
                    """The (object, formatted row) pairs this search may use."""
                    # v0.2.102 W4-G: per-node `cross_project_access` — a row
                    # from a NON-SELF collection (shared / peer) restricted to
                    # another project never reaches an injection. One home:
                    # `vco_lib.kg_node_access` via the server wrapper, the same
                    # filter the MCP fan-out applies.
                    rows = [
                        (obj, _format_obj(obj, coll_name, obj.metadata.distance))
                        for obj in _filter_cross_project_access(
                            objects, is_self=(coll_name == KG_COLLECTION))
                    ]
                    if not excluded_folders:
                        return rows
                    # Folders left out of automatic notes. Object and row go
                    # together: the vector attached below belongs to the object.
                    return [
                        (obj, row) for obj, row in rows
                        if not inject_path_excluded(
                            row.get("file_path", "") or "", excluded_folders,
                            project_root=os.environ.get("CLAUDE_PROJECT_DIR", ""))
                    ]

                try:
                    found = _query(q_limit)
                except Exception:
                    _note_query_failure(coll_name)
                    continue
                kept = _allowed(found)
                if excluded_folders and len(kept) < len(found) >= q_limit:
                    # Results are chunks: one long excluded note can fill the
                    # whole page. Look further, keep the page's size.
                    try:
                        kept = _allowed(_query(q_limit * _EXCLUDE_REFILL))[:q_limit]
                    except Exception:
                        _note_query_failure(coll_name)
                if not kept:
                    if excluded_folders and found:
                        emptied_by_exclusion.append(coll_name)
                    continue
                primary_objects = [obj for obj, _row in kept]
                coll_formatted = [row for _obj, row in kept]
                # F-G: attach the matched node's active-slot vector (mirrors the
                # MCP emb-enrichment block). Soft-fail per result.
                if q_vector is not None:
                    _extract_obj_vector = kg._extract_obj_vector
                    for r, obj in zip(coll_formatted, primary_objects):
                        try:
                            node_emb = _extract_obj_vector(obj, c_target)
                            if node_emb:
                                r["emb"] = node_emb
                        except Exception:
                            pass
                if gate is not None:
                    coll_formatted = _enrich_with_adjacent_chunks(
                        coll, coll_formatted, coll_name,
                        min_score=gate.strong_threshold)
                else:
                    coll_formatted = _enrich_with_adjacent_chunks(
                        coll, coll_formatted, coll_name)
                out.extend(coll_formatted)
            return out

        # NEW REQUIREMENT (v0.2.70, HOOK path only): if the QUERY itself exceeds
        # the embedding model's max chunk size, chunk the query and retrieve per
        # chunk, then combine via max-over-(node × query-chunk). MCP calls do
        # NOT do this — they let Weaviate handle oversize. Shared logic lives in
        # rl_client.query_chunking (one home, reuses chunking.py + _cosine).
        from claude_mcp_servers.rl_client import query_chunking as _qc

        oversized = EMBEDDING_SOURCE != "weaviate" and _qc.is_oversized(
            effective_query, EMBEDDING_MODEL
        )
        if oversized:
            query_chunks = _qc.chunk_query(effective_query, EMBEDDING_MODEL)
            per_chunk_limit = _qc.kg_results_per_chunk(args.limit) * _RL_OVERFETCH
            pooled_per_chunk: list[list[dict]] = []
            query_chunk_embs: list[list[float]] = []
            for qc_text in query_chunks:
                qc_vec, _qc_target = await embed_hook_query(qc_text)
                if qc_vec:
                    query_chunk_embs.append(qc_vec)
                pooled_per_chunk.append(
                    await _retrieve_for_vector(qc_text, qc_vec, per_chunk_limit)
                )
            # Pool + dedup + max-over-pairs rerank + top-(limit*overfetch) so the
            # downstream collapse/enrich/rerank still has a healthy candidate set.
            all_formatted = _qc.combine_kg_results(
                pooled_per_chunk, query_chunk_embs, args.limit * _RL_OVERFETCH
            )
        else:
            all_formatted = await _retrieve_for_vector(effective_query, vector, fetch_limit)

        if not all_formatted and args.injection_profile and failed_collections:
            # HR-1: empty because a query FAILED — an error, not an answer.
            # A non-zero exit makes the router record the leg as errored:
            # nothing is cached and the warmer may re-run it. (The `finally`
            # still closes the client and hands off any events.)
            print(f"[rl_kg_search] query failed on {sorted(failed_collections)}",
                  file=sys.stderr)
            raise SystemExit(1)

        if not all_formatted:
            # v0.2.21 audit fix: under --hook-format, emit a single short
            # identifying line so the pre-edit hook (which captures our
            # stdout) and the model both see WHAT was searched. Per user
            # direction 2026-05-20: empty stdout is fine when it doesn't
            # reach the model at all (hook's HAS_KG=0 short-circuit), but
            # if it WILL be captured into context it's better to give it a
            # name. Non-hook callers (CLI) get nothing on empty — they're
            # interactive and the silence is informative on its own.
            # v0.2.101 WP-B1: injection-profile mode stays SILENT on empty
            # (the router reads silence as "nothing above the floor"; a
            # no-results line would be injected noise).
            # W3R-6 (v0.2.102): the USER-FACING silence stays — but a degraded
            # retrieval event (failure_mode="no_results") is now emitted so
            # "no event" is no longer indistinguishable from "no search".
            deferred_events = stage_no_results_event(
                args, task_type, vector, deferred_events,
                embedding_source=EMBEDDING_SOURCE,
                embedding_model=EMBEDDING_MODEL,
                embedding_dim=_embedding_dim_for(EMBEDDING_MODEL),
                failure_mode="all_excluded" if emptied_by_exclusion else "no_results",
            )
            if args.hook_format and gate is None:
                print(f"KG: no-results | query='{args.query}' | limit={args.limit}")
            return

        # Use the primary KG collection handle for the tier helper's
        # sidecar lookups. This matches the hybrid_search behaviour —
        # the formatter only needs A handle for chunk fetches; results
        # carry their own source-collection info.
        coll = client.collections.get(KG_COLLECTION)

        # Preserve a normalised score (1 - distance) for the tier helper.
        for r in all_formatted:
            if "score" not in r:
                d = r.get("distance")
                r["score"] = (1.0 - d) if isinstance(d, (int, float)) else 0.0

        # Multi-collection merge: sort by score so the RL server sees a
        # clean top-k regardless of which collection each result came
        # from. Without this, peer-collection results would be appended
        # below self-collection results even when their score is higher.
        all_formatted.sort(key=lambda x: x.get("score", 0.0), reverse=True)

        # F-G (v0.2.70): collapse to one entry per node (matching the MCP
        # path, which keys the RL server on title) and run the shared
        # emb-enrichment so each candidate carries its active-slot n_emb.
        # The enrich helper re-pulls any node still missing `emb` from its
        # own include_vector fetch (see _rl_refetch_node_vector), so even
        # keyword-only / adjacent-chunk survivors get a comparable vector.
        # Without this the hook path emitted retrieval events with ZERO
        # node vectors → cosine citations were impossible for ~72% of all
        # retrievals (the pre_edit_kg_search cohort).
        all_formatted = _collapse_to_one_per_node(all_formatted, score_field="score")
        # v0.2.110 INJECT 3: the KG leg's final candidate order is the
        # recency-aware key — the plain score plus a small boost for a node
        # created/updated in the last RECENT_NODE_WINDOW_H, with below-floor
        # rows ranked last when a surface floor applies. Applied HERE, after
        # the collapse (which re-sorts by plain score) and before the
        # pipeline truncates to `--limit`, so the boost decides which rows
        # reach the cap. Scores are not modified: the printed score and the
        # floor test below read the plain value.
        all_formatted.sort(
            key=lambda x: recency_sort_key(
                x, floor=gate.floor if gate is not None else None),
            reverse=True,
        )
        # v0.2.100 F1: dual-RL-log resolve + enrich through the ONE shared home
        # the MCP tools use. Pre-F1 this path (~99% of all retrievals) called
        # the bare enrich and never produced the other slot's `<task_id>:<slot>`
        # twin. Hook-shaped: the secondary query embed is capped at
        # HOOK_DUAL_EMBED_BUDGET_S and the lazy node backfill is OFF. An
        # oversized query (chunked above) embeds per chunk, which the twin
        # cannot mirror without duplicating the chunk logic — it goes out
        # single-slot and the skip is recorded, never silent.
        dual_inputs = None
        if vector is not None:
            if oversized:
                if kg._dual_rl_log_expected():
                    from vco_lib.rl_telemetry_loss import KIND_DUAL_SKIP, record_loss

                    record_loss(KIND_DUAL_SKIP, "oversized_query", task_type=task_type)
            try:
                if not oversized:
                    dual_inputs = await resolve_and_enrich_dual(
                        all_formatted,
                        query=effective_query,
                        query_vector=vector,
                        active_slot=query_target,
                        model_name=_rl_model_name(KG_COLLECTION, EMBEDDING_MODEL),
                        embed_budget_s=dual_embed_budget_s(task_type),
                        backfill_other=False,
                        task_type=task_type,
                        # v0.2.101: the twin query must be embedded with the
                        # SAME task wording the retrieval vector used here
                        # (embed_hook_query → _get_search_vector(task=hook_injection)),
                        # so the logged twin equals a real retrieval vector.
                        query_task="hook_injection",
                    )
                else:
                    kg._rl_enrich_nodes_with_linked_embs(
                        all_formatted, query_emb=vector, active_slot=query_target,
                        model_name=_rl_model_name(KG_COLLECTION, EMBEDDING_MODEL),
                    )
            except Exception:
                # Soft-fail: enrichment is best-effort telemetry; never break
                # the user-facing context injection.
                dual_inputs = None

        # RL rerank + telemetry emit via the V52-J canonical pipeline.
        # NEW-8 (2026-05-28): query embedding is carried into the
        # retrieval-event payload for offline training. Pre-NEW-8, every
        # retrieval event from this script was written without query_emb;
        # the v0.2.52 refactor keeps that contract intact (vector flows
        # through RerankRequest.query_emb) while moving the call-site to
        # a single canonical chokepoint shared with the MCP server +
        # search_knowledge.py CLI.
        #
        # task_type (W5R-14: pre_edit / pre_bash / pre_tool_use / subagent /
        # cli ``_kg_search``) so offline analysis can tell the hook-triggered
        # context-injection events apart from each other and from interactive
        # MCP `hybrid_search` calls. The rl_events schema accepts arbitrary
        # task_type strings (varchar column, no enum constraint — see
        # launcher/src-tauri/migrations/*.sql).
        task_id = f"{task_type.removesuffix('_kg_search')}_{uuid.uuid4().hex[:8]}"
        # F-A (v0.2.70): do NOT spawn the in-process answer monitor on the
        # CLI/hook path. ``asyncio.run(main())`` tears the event loop down the
        # instant ``main()`` returns (and ``client.close()`` runs in the
        # ``finally``), so a monitor task spawned here is cancelled at birth —
        # long before Claude has written any answer to poll. Pre-F-A this made
        # EVERY hook-driven retrieval (≈72% of all events) structurally unable
        # to cite. The citation is instead RECOVERED by the deferred queue:
        # the staged ctx is persisted below and a Stop-hook drain computes the
        # citation at turn-end (see citation_pending.py + rl_drain_citations.py).
        # S1 (v0.2.70): pass session_id INTO the RerankRequest so the single
        # internal stage in ``_populate_citation_cache(stage_pending_file=True)``
        # owns the pending file. Pre-S1 the hook omitted session_id (the
        # internal stage used resolve_session_id("")) AND re-staged here with a
        # reversed env priority — if the two env vars differed, two files were
        # written, one orphaned-until-TTL. Resolving once via the canonical
        # resolve_session_id and threading it through removes the double-stage.
        from claude_mcp_servers.rl_client.telemetry_emit import resolve_session_id
        resolved_session = resolve_session_id("")
        req = RerankRequest(
            query=args.query,
            candidates=all_formatted,
            limit=args.limit,
            query_emb=vector,
            embedding_source=EMBEDDING_SOURCE,
            embedding_dim=_embedding_dim_for(EMBEDDING_MODEL),
            embedding_model=EMBEDDING_MODEL,
            task_id=task_id,
            task_type=task_type,
            session_id=resolved_session,
            spawn_answer_monitor=False,
            # v0.2.100 F1: the twin's inputs; empty → single-log (unchanged).
            **dual_log_request_fields(dual_inputs),
            # v0.2.100 W5R-07: a hook is WAITING for this process's stdout, so
            # the hub POSTs (primary + twin, up to 2 s each on a slow hub) must
            # not sit in front of it. Build them now, send after printing.
            defer_emit=bool(args.hook_format),
        )
        # F-A (v0.2.70): no in-process monitor on the hook path; the staged
        # pending file (written inside rerank_and_emit → _populate_citation_cache
        # with stage_pending_file=True) is the SINGLE source the Stop-hook drain
        # consumes at turn-end. No separate hook-side re-stage (S1).
        rerank_result = await rerank_and_emit(req)
        deferred_events = rerank_result.deferred
        results = rerank_result.ranked
        for r in results:
            if "score" not in r:
                d = r.get("distance")
                r["score"] = (1.0 - d) if isinstance(d, (int, float)) else 0.0

        # Render per-result tier through the shared helper. Output format mirrors
        # the legacy "title | type | score=X.XX | <body>" contract that the
        # pre-edit hook expects so the hook stays compatible after the refactor.
        # v0.2.101 WP-B1: in --injection-profile mode the §2.1 gate REPLACES
        # the interactive tier: floor → discard, [floor, 0.85) → a TITLES
        # header-only line, ≥0.85 → the profile's ceiling tier; row and char
        # caps bound the whole block. The three print branches below were
        # folded into ONE block builder (byte-identical stdout on the legacy
        # path — each old print pair ended in the same "\n" the builder adds).
        label_map = {
            "summary":      "SUMMARY",
            "single_chunk": "1 CHUNK",
            "three_chunks": "3 CHUNKS",
            "full":         "FULL NODE",
            "titles":       "TITLES",
        }

        def _titles_line(entry: dict, score: float) -> str:
            title = entry.get("title", "")
            node_type = entry.get("node_type", "")
            fp = entry.get("file_path", "") or ""
            src = f" | src={fp}" if (args.hook_format and fp) else ""
            return f"{header_prefix}{title} | {node_type} | score={score:.2f} | TITLES{src}\n"

        printed_count = 0
        emitted_chars = 0
        for r in results:
            score = float(r.get("score") or 0.0)
            if gate is not None:
                # §2.1 profile gating — floors/tiers/caps from the ONE home
                # (vco_lib/inject_intent.py), NOT the interactive KG_TIER_*.
                if score < gate.floor:
                    continue
                if gate.max_rows and printed_count >= gate.max_rows:
                    break
                tier = (
                    "titles"
                    if score < gate.strong_threshold
                    else gate.tier_above
                )
            else:
                tier = _get_result_verbosity_by_score(score)
                if tier == "discard":
                    continue

            if tier == "titles":
                # Header-only: identity + score + the src trailer (the
                # seen-store dedup key and the reads-ledger suppression both
                # read the header). The summary tier is the cheapest render
                # that carries the needed fields; its body is dropped.
                # (coll=None: the body is dropped, so none is fetched.)
                entry = _format_result_by_tier(r, "summary", sidecar_db=None, coll=None)
                if entry is None:
                    continue
                line = _titles_line(entry, score)
                if gate is not None and gate.max_chars and emitted_chars + len(line) > gate.max_chars:
                    break
                print(line, end="")
                emitted_chars += len(line)
                printed_count += 1
                continue

            entry = _format_result_by_tier(r, tier, sidecar_db=None, coll=coll)
            if entry is None:
                continue

            title = entry.get("title", "")
            node_type = entry.get("node_type", "")
            # v0.2.70 Stream D-2: surface file_path in the --hook-format header so
            # the injected block is directly openable AND the shared seen-store
            # (_lib/seen-store.sh) can suppress a block whose source the model
            # already Read explicitly (reads-ledger match). The "| src=<path>"
            # trailer must be LAST (the seen-store extracts the last "| src="
            # occurrence). Only emitted in --hook-format mode + when a path
            # exists, so interactive CLI output is unchanged.
            file_path = entry.get("file_path", "") or ""
            src_trailer = f" | src={file_path}" if (args.hook_format and file_path) else ""
            label = label_map.get(tier, tier.upper())
            chunks_shown = entry.get("chunks_shown")
            chunks_total = entry.get("chunks_total")

            # For multi-chunk renderings, append a (shown/total) marker like the
            # original output did. For summary, body is description/summary/content.
            if tier == "summary":
                body = (
                    entry.get("description")
                    or entry.get("summary")
                    or entry.get("content", "")
                )
                block = f"{header_prefix}{title} | {node_type} | score={score:.2f} | {body}{src_trailer}\n"
            elif chunks_shown and chunks_total and chunks_total > 1:
                body = entry.get("content", "")
                block = (
                    f"{header_prefix}{title} | {node_type} | score={score:.2f} | "
                    f"{label} ({chunks_shown}/{chunks_total} chunks):{src_trailer}\n"
                    f"{body}\n"
                )
            else:
                body = entry.get("content", "")
                block = (
                    f"{header_prefix}{title} | {node_type} | score={score:.2f} | "
                    f"{label}:{src_trailer}\n"
                    f"{body}\n"
                )

            if gate is not None and gate.max_chars:
                # The char budget (the agent brief's 1 500) is a HARD bound:
                # a block that does not fit degrades to its titles line, and
                # if even that does not fit the emission stops.
                if emitted_chars + len(block) > gate.max_chars:
                    line = _titles_line(entry, score)
                    if emitted_chars + len(line) > gate.max_chars:
                        break
                    print(line, end="")
                    emitted_chars += len(line)
                    printed_count += 1
                    continue

            print(block, end="")
            emitted_chars += len(block)
            printed_count += 1

        # v0.2.21 audit fix: if EVERY result was filtered out (tier=discard
        # because score below KG_TIER_MIN, OR _format_result_by_tier returned
        # None for all of them), the loop above produced no stdout. Mirror
        # the all_formatted=[] branch: under --hook-format, emit one short
        # identifying line so the model sees what was searched.
        # v0.2.101 WP-B1: NOT in injection-profile mode — the router treats
        # silence as "nothing above the floor" and the no-results line would
        # be injected noise (the survey's precision complaint).
        if printed_count == 0 and args.hook_format and gate is None:
            print(f"KG: no-results | query='{args.query}' | limit={args.limit}")
        if args.injection_profile and failed_collections:
            # HR-1 partial failure: what the answering collections returned is
            # printed above and shown, but a failed collection could have
            # contributed a better row — so this is not the COMPLETE answer.
            # Exit non-zero: the router shows the text, caches nothing and
            # lets the warmer re-run the whole lookup.
            print(f"[rl_kg_search] query failed on {sorted(failed_collections)}",
                  file=sys.stderr)
            raise SystemExit(1)
    finally:
        client.close()
        # W5R-07: the results are out; NOW send the training events, off the
        # hook's critical path (a detached child; inline if none can start).
        # In `finally` so a rendering error never costs the events.
        if deferred_events:
            try:
                sys.stdout.flush()
            except Exception:  # noqa: BLE001
                pass
            try:
                hand_off_deferred(deferred_events)
            except Exception:  # noqa: BLE001 — telemetry never breaks the hook
                pass


if __name__ == "__main__":
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    asyncio.run(main())
