# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Idempotent enrichment migration for embed-slot changes (v0.2.18, Commit 9).

When the active embedding model changes (v0.2.18: a project's GUI dropdown;
since v0.2.102: the one global Preferences embedding profile), the
schema-migration step has already added the new named-vector slot to the live
collection — but every existing object in that collection still has the OLD
slot populated and the new slot empty.

This module bridges the gap. It walks one Weaviate collection and, for each
object whose target slot is empty, computes a vector via ``EmbeddingService``
and writes JUST that slot (preserving every other slot's data verbatim). The
operation is idempotent (re-running on an already-enriched collection is a
zero-write no-op), soft-fail per object (one bad embed doesn't abort the
batch), and bounded in memory (batches of 100 objects, never reads the whole
collection at once).

It explicitly does NOT:
  * Delete any slot, object, or property.
  * Change any object's UUID.
  * Modify the schema (that's Commit 4's job — enrichment assumes the slot
    already exists; if it doesn't, we surface a clear error pointing the user
    at ``migrate-collections``).
  * Touch collections other than the one named.
  * Dedup — enrichment is UPDATE-only on existing UUIDs (no INSERTs), so
    duplicates are impossible by construction.

Locked design decisions (from the v0.2.18 plan):
  * **Batch size = 100**: Ollama-friendly throughput; CodeEmbed handles its
    own queueing internally; OpenAI chunks at 100 inside its adapter. One
    batch = one inner HTTP round-trip per backend.
  * **Per-object failure → continue**: enrichment is best-effort. A
    single embed/write failure increments the ``failed`` counter and adds
    a redacted entry to ``failures`` (capped at 20). The whole run does
    not abort.
  * **Pre-flight all errors**: collection-not-found, slot-not-in-catalog,
    slot-not-in-live-schema, and no-backend-reachable all raise BEFORE
    any walk happens. The caller gets a structured exception with a
    helpful next-step hint; no half-written state.
  * **No-op fast path**: if the requested ``new_slot`` is already the
    project's active text/code slot per ``EmbeddingService``, the run
    skips the walk entirely. No wasted embed calls.
  * **Dry-run via flag, not separate function**: ``dry_run=True`` counts
    what WOULD be enriched + skipped without making any writes. Failures
    are still raised during pre-flight (so the user gets a real signal
    rather than "well, it would have failed").
  * **Progress streaming via callback**: ``--stream-progress`` prints one
    JSON progress line per batch to stdout before the final report. The
    Python side stays pure and testable; the streaming logic is just a
    stdout printer. (Historically the v0.2.18 Tauri wrapper parsed these
    lines into ``vct-enrichment-progress`` events for a Svelte progress
    modal; that wrapper, that event and that modal were retired in
    v0.2.102 W6-J — the lines are now a plain operator affordance with no
    in-repo consumer.)

CLI entry::

    python -m vco_lib.embedding_enrichment enrich \\
        --collection MyProject_KnowledgeGraph \\
        --new-slot arctic2_embed \\
        [--project-root /path/to/project] \\
        [--dry-run] \\
        [--stream-progress] \\
        [--json]

Supported backfill (v0.2.106) — fill only the objects that LACK the
collection's own named-vector slot, with the model that owns that slot::

    python -m vco_lib.embedding_enrichment backfill \\
        --collection MyProject_KnowledgeGraph \\
        [--slot arctic2_embed]   # must be the selected model's slot \\
        [--project-root /path/to/project] [--dry-run] [--json]

Output (``--json``):

    {
      "collection": "MyProject_KnowledgeGraph",
      "new_slot": "arctic2_embed",
      "total": 1234,
      "enriched": 1199,
      "skipped": 30,
      "failed": 5,
      "failures": [
        {"uuid": "...", "error": "llama-server /v1/embeddings network error: ..."},
        ...
      ]
    }

With ``--stream-progress``, additional JSON lines on stdout precede the final
report::

    {"progress": 0.08, "message": "Enriched 100/1234 (5 skipped, 0 failed)"}
    {"progress": 0.16, "message": "..."}
    ...

The ``--stream-progress`` lines are a generic operator affordance; nothing
in this repo parses them anymore. The v0.2.18 Rust Tauri wrapper
(``launcher/src-tauri/src/commands/embedding_enrichment.rs``) that
re-emitted them as ``vct-enrichment-progress`` events for the Svelte
progress modal was retired in v0.2.102 W6-J together with the model-switch
modal. Enrichment is now triggered headless, superseded by the W6-I
automatic additive fill (``vco_lib/kg_embed_model.py`` /
``vco_lib/embed_slot_fill.py``) and install.py's CI-10 leg
(:func:`enrich_collections_for_slot_change` below), which call this module
without ``--stream-progress``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import logging
import os
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

# Worktree-safe sys.path bootstrap: enrichment is also invoked directly via
# `python -m vco_lib.embedding_enrichment` from the Tauri shell-out, where
# the parent directory of `vco_lib/` must be on sys.path before any import
# of sibling vco_lib modules. Same pattern as analyze_code_graph.py.
_VCO_LIB_PARENT = Path(__file__).resolve().parent.parent
if str(_VCO_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(_VCO_LIB_PARENT))

from vco_lib.child_process import last_json_object  # noqa: E402
from vco_lib.service_probe_http import open_url  # noqa: E402
from vco_lib.embedding_service import (  # noqa: E402
    EmbeddingService,
    NoEmbeddingBackendError,
)
# W3 (v0.2.92 wiring audit): the truncation-tag merge for single-slot
# patches — ONE shared merger (vco_lib home), so enrichment and the
# dual-log backfill cannot drift on the merge rule.
from vco_lib.kg_truncation_tags import (  # noqa: E402
    merge_slot_truncation,
)
from vco_lib.weaviate_schema import (  # noqa: E402
    CODE_NAMED_VECTORS,
    KG_NAMED_VECTORS,
    NamedVectorSlot,
    is_code_collection,
)

logger = logging.getLogger(__name__)

__all__ = [
    # Core API
    "enrich_collection_vectors",
    "EnrichmentReport",
    # Exceptions
    "CollectionNotFoundError",
    "UnknownSlotError",
    "SlotNotInSchemaError",
    "SchemaDimMismatchError",
    # Profile -> slot resolution (the forward direction install.py needs)
    "active_slot_for_profile",
    "enrich_collections_for_slot_change",
    # Internals exposed for tests
    "BATCH_SIZE",
    "MAX_FAILURE_DETAILS",
]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Default batch size for the enrich loop. Locked at 100 per the plan; the
#: rationale is in the module docstring. Tests can monkey-patch this.
BATCH_SIZE = 100

#: Maximum number of detailed failure entries kept on the EnrichmentReport.
#: Beyond this we still increment ``failed`` but don't store the per-uuid
#: error string. Prevents memory blow-up on a catastrophic backend
#: regression (every object failing).
MAX_FAILURE_DETAILS = 20

#: Maximum chars of a row's content this backfill embeds. Keeps Ollama from
#: choking on multi-megabyte legacy bodies. Since v0.2.106 (owner rulings
#: "split on refusal" / "extra rows in both places") a longer row is NOT cut
#: to a leading window any more: it is left unfilled (counted failed, with
#: the reason) and its writer — kg-sync's active-slot gate, the code-graph
#: walk's vector check — re-embeds the node, splitting a chunk the model
#: refuses into rows. A row within the cap is embedded whole; one the model
#: refuses gets no vector and takes the same writer path.
EMBED_INPUT_CHAR_CAP = 16000


# ---------------------------------------------------------------------------
# Content-kind classification
# ---------------------------------------------------------------------------

#: Property name carrying the embed input on KG-shaped collections. Same as
#: ``sync_knowledge_graph.py``'s ``content`` write.
KG_CONTENT_PROPERTY = "content"

#: Map of code-collection suffix → property name carrying the embed input.
#: Matches what ``analyze_code_graph.py`` uses for each Code* class when it
#: computes the original embedding. Drift between this map and analyze's
#: insert payloads means enrichment computes vectors from different text
#: than the original — preserving the map alongside the analyzer is
#: deliberate (see test ``test_kg_uses_content_property_for_embed_input``
#: + friends).
CODE_CONTENT_PROPERTY_BY_SUFFIX: dict[str, str] = {
    "CodeFunction": "function_body",
    "CodeClass": "class_body",
    "CodeModule": "module_summary",
    "CodeAPI": "api_description",
    "CodeInteraction": "endpoint",
}


def _resolve_content_property(collection_name: str) -> str:
    """Return the property name carrying embed input for ``collection_name``.

    KG-shaped collections use ``content``. Code-shaped collections use the
    suffix-specific property listed in :data:`CODE_CONTENT_PROPERTY_BY_SUFFIX`.

    Unknown shapes (caller passed e.g. a generic class that ends with a
    code suffix but isn't a canonical Code* class) fall back to ``content``
    — which gracefully degrades to ``skipped`` for any object that doesn't
    have the property set.
    """
    if not is_code_collection(collection_name):
        return KG_CONTENT_PROPERTY
    for suffix, prop in CODE_CONTENT_PROPERTY_BY_SUFFIX.items():
        if collection_name.endswith(suffix):
            return prop
    return KG_CONTENT_PROPERTY


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class CollectionNotFoundError(RuntimeError):
    """The named Weaviate collection does not exist on the server.

    The migration helper (``vco_lib.project_init.migrate_collections`` or
    ``vco_lib.weaviate_schema.migrate_collections_to_v0218_schema``)
    creates collections; enrichment never does. If you see this, the
    project's KG/code graph hasn't been seeded yet — run install.py's
    seed step or the project page's "Re-sync KG" action first.
    """


class UnknownSlotError(RuntimeError):
    """The requested ``new_slot`` is not in the orchestrator's slot catalog.

    The catalog is the union of ``vco_lib.weaviate_schema.KG_NAMED_VECTORS``
    and ``CODE_NAMED_VECTORS``. Adding a new slot requires registering it
    in those lists first (which auto-flows into schema migration).
    """


class SlotNotInSchemaError(RuntimeError):
    """The requested slot is in the catalog but not in the live collection.

    Means the collection hasn't yet been migrated to the v0.2.18+ schema.
    The launcher's "Migrate collections" action (or the CLI command
    ``python -m vco_lib.project_init migrate-collections``) adds missing
    slots without destroying existing data. After that completes, re-run
    enrichment.
    """


class SchemaDimMismatchError(RuntimeError):
    """The slot exists in the schema but at a different dim than expected.

    This is a paranoid defense — AGENT-SCHEMA's slot catalog is supposed
    to make dim mismatches impossible. If you see this, something
    upstream (a manually-edited schema, a stale collection from a pre-
    v0.2.18 install with a custom slot name reused for a different model)
    has put the collection in an inconsistent state. Run
    ``migrate-collections`` to walk the project's schema back into the
    canonical shape.
    """


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EnrichmentReport:
    """Outcome of an :func:`enrich_collection_vectors` invocation.

    Attributes:
        collection: The Weaviate class name that was enriched.
        new_slot: The named-vector slot that was filled in.
        total: Total objects walked (post-filter, pre-action). May equal
            zero when the collection is empty.
        enriched: Objects that gained a new-slot vector this run.
        skipped: Objects that already had the slot populated (the
            idempotency counter).
        failed: Objects where embed or write failed. Details (capped at
            :data:`MAX_FAILURE_DETAILS`) live in ``failures``. The
            integer count is the FULL failure total — a value larger
            than ``len(failures)`` indicates the cap kicked in.
        failures: Per-object failure rows. Capped at
            :data:`MAX_FAILURE_DETAILS` to bound memory. Each row is a
            JSON-serialisable dict carrying at least ``uuid`` and
            ``error``. The dry-run path injects a single sentinel row
            (``{"dry_run_count": <int>}``) carrying the number of objects
            that WOULD have been enriched.

    Frozen + dataclass so callers can ``asdict`` for JSON output without
    accidental mutation.
    """

    collection: str
    new_slot: str
    total: int
    enriched: int
    skipped: int
    failed: int
    failures: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Weaviate connection helpers
# ---------------------------------------------------------------------------


def _weaviate_url() -> str:
    """Default Weaviate URL, trailing slash trimmed for ``f"{url}/v1/..."``.

    The RESOLUTION is not implemented here — it delegates to
    :func:`vco_lib.weaviate_helpers.weaviate_url_default`, which owns the
    precedence ``WEAVIATE_URL`` > ``WEAVIATE_PORT`` > the canonical port.
    Until v0.2.96 this was a hand-written copy that read ``WEAVIATE_URL``
    alone AND re-spelled the port as a literal ``8081``, so it could drift
    from the constant on both axes. Only the ``rstrip`` is local: the shared
    helper deliberately returns the URL unnormalized so a caller that wants
    it verbatim gets it verbatim.
    """
    from vco_lib.weaviate_helpers import weaviate_url_default
    return weaviate_url_default().rstrip("/")


def _grpc_port() -> int:
    """Default Weaviate gRPC port from env (any int; garbage -> 50052)."""
    from vco_lib.env_values import env_int  # noqa: PLC0415 — the one env-int reader

    return env_int("GRPC_PORT", 50052)


def _http_get_schema(collection: str, base_url: str) -> Optional[dict]:
    """``GET /v1/schema/<collection>``. Returns ``None`` on 404, dict on 200.

    Raises ``RuntimeError`` on other transport failures so the caller can
    distinguish "collection doesn't exist" from "Weaviate is down".
    """
    url = f"{base_url}/v1/schema/{collection}"
    try:
        with open_url(url, timeout=10.0) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
            return None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(
            f"GET /v1/schema/{collection} -> HTTP {e.code}: {e.reason}"
        ) from e
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(
            f"GET /v1/schema/{collection} transport error: {e}"
        ) from e


def _connect_weaviate(base_url: str) -> Any:
    """Open a v4 Weaviate client for collection iteration + per-uuid update.

    Pure HTTP/gRPC; works against podman OR docker (the constraint comes
    from the running Weaviate container's endpoint config, not the
    client). Late import of ``weaviate`` so the module imports on a half-
    installed venv without choking.
    """
    import weaviate  # type: ignore[import-untyped]

    from vco_lib.loopback_address import connect_host
    from vco_lib.weaviate_helpers import direct_grpc_config

    host = base_url.replace("http://", "").replace("https://", "").split(":")[0]
    try:
        port = int(base_url.rsplit(":", 1)[-1].split("/")[0])
    except ValueError:
        port = 8081
    return weaviate.connect_to_custom(
        http_host=host,
        http_port=port,
        http_secure=base_url.startswith("https://"),
        grpc_host=connect_host(host, port),
        grpc_port=_grpc_port(),
        grpc_secure=False,
        skip_init_checks=True,
        additional_config=direct_grpc_config(host),
    )


# ---------------------------------------------------------------------------
# Slot catalog lookup
# ---------------------------------------------------------------------------


def _slot_catalog_for(collection_name: str) -> list[NamedVectorSlot]:
    """Pick the canonical slot list (KG vs Code) for the given class name."""
    if is_code_collection(collection_name):
        return CODE_NAMED_VECTORS
    return KG_NAMED_VECTORS


def _find_catalog_slot(
    catalog: list[NamedVectorSlot], slot_name: str,
) -> Optional[NamedVectorSlot]:
    """Linear scan — catalogs are tiny (≤6 entries each)."""
    for s in catalog:
        if s.name == slot_name:
            return s
    return None


# ---------------------------------------------------------------------------
# Core API
# ---------------------------------------------------------------------------


def enrich_collection_vectors(
    collection_name: str,
    new_slot: str,
    project_root: Optional[Path] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    dry_run: bool = False,
    *,
    embedding_service: Optional[EmbeddingService] = None,
    weaviate_client_factory: Optional[Callable[[], Any]] = None,
) -> EnrichmentReport:
    """Populate ``new_slot`` on every object in ``collection_name`` that
    lacks it.

    Pre-flight checks (raise BEFORE any walk happens):

    1. ``new_slot`` must appear in the canonical slot catalog
       (``KG_NAMED_VECTORS`` for KG-shaped collections,
       ``CODE_NAMED_VECTORS`` for code-shaped). Otherwise
       :class:`UnknownSlotError`.
    2. The collection must exist on the live Weaviate server. Otherwise
       :class:`CollectionNotFoundError`.
    3. The slot must be present in the LIVE schema (added by
       ``migrate-collections``). Otherwise :class:`SlotNotInSchemaError`.
    4. The relevant embedding backend (text for KG-shaped, code for code-
       shaped) must be reachable. Otherwise
       :class:`NoEmbeddingBackendError` from EmbeddingService.

    Fast paths (return early without doing real work):

    * Collection is empty → ``EnrichmentReport(total=0, enriched=0, ...)``.
    * Requested ``new_slot`` already matches the project's active text /
      code slot per EmbeddingService → no-op. Still walks the collection
      but the active-slot match means every object is either already-
      populated (skipped) or pending (enriched with vectors that the
      caller WOULD have computed anyway via the normal seed pipeline).
      Caller is the GUI dropdown flow — see the Svelte side.

    Main loop:

    * Page the collection in batches of :data:`BATCH_SIZE`.
    * For each batch, identify objects whose ``vector[new_slot]`` is
      empty AND whose content property is non-empty.
    * Embed the batch in one call to ``svc.embed_text_batch`` /
      ``svc.embed_code_batch``.
    * Write the resulting vector to the new slot ONLY (single-slot
      update — Weaviate's ``coll.data.update(uuid=..., vector={new_slot:
      v})`` preserves every other slot's data), and — when the item's
      verdict is provable AND the row already carries a complete
      ``truncated_slots`` record — merge that verdict into the record via
      the shared ``vco_lib.kg_truncation_tags.merge_slot_truncation`` (W3).
      Rows predating the record, and items whose verdict is not provable,
      get NO property patch: the slot stays out of the row's measured set
      and reads as UNKNOWN, never a guessed False. Since v0.2.106 nothing
      is cut or averaged here: a row is embedded WHOLE, and one over
      :data:`EMBED_INPUT_CHAR_CAP` or refused by the model is left unfilled
      (``failed``, with the reason) for its writer to re-lay as split rows.
    * Soft-fail per object: an exception during embed OR write
      increments ``failed`` and appends a redacted detail row to
      ``failures`` (up to :data:`MAX_FAILURE_DETAILS`). The remaining
      objects in the batch still get processed.
    * After each batch, invoke ``progress_callback(pct, message)`` if
      provided.

    Args:
        collection_name: Weaviate class name (e.g.
            ``"MyProject_KnowledgeGraph"``, ``"MyProject_CodeFunction"``).
        new_slot: Target named-vector slot (e.g. ``"arctic2_embed"``,
            ``"openai_text_embed"``, ``"openai_code_embed"``,
            ``"jina_embed"``).
        project_root: Forwarded to ``EmbeddingService.for_project()`` so
            the per-project env (KG_COLLECTION etc.) is picked up.
        progress_callback: Called with ``(pct, message)`` after each
            batch. ``pct`` in ``[0.0, 1.0]``. Used by the CLI's
            ``--stream-progress`` flag to print one JSON progress line
            per batch. No in-repo caller passes it anymore (the Tauri
            shell-out was retired in v0.2.102 W6-J; the W6-I additive
            fill and install.py's CI-10 leg run headless) — it stays as
            the CLI's streaming hook.
        dry_run: When True, no writes happen. Counts what WOULD be
            enriched and skipped. The would-have-enriched count is
            returned via ``failures[0]["dry_run_count"]``.

    Keyword Args (testing only):
        embedding_service: Pre-constructed EmbeddingService. Tests inject
            a mocked instance; production callers leave ``None`` so the
            function constructs via ``for_project()``.
        weaviate_client_factory: Zero-arg callable returning an open v4
            Weaviate client. Tests inject a mocked client; production
            callers leave ``None`` so the function opens its own.

    Returns:
        An :class:`EnrichmentReport`. Always returned — exceptions are
        only raised by pre-flight checks. The main loop's per-object
        errors land in ``failures`` instead.

    Raises:
        CollectionNotFoundError: Collection absent on the live server.
        UnknownSlotError: ``new_slot`` not in the canonical catalog.
        SlotNotInSchemaError: ``new_slot`` valid but not in live schema.
        SchemaDimMismatchError: Live schema has the slot at a different
            dim than the catalog claims. (Paranoid defense.)
        NoEmbeddingBackendError: No relevant embedding backend reachable.
    """
    if progress_callback is None:
        progress_callback = _null_progress

    # ── Pre-flight 1: slot must be in the canonical catalog ─────────────
    catalog = _slot_catalog_for(collection_name)
    slot_def = _find_catalog_slot(catalog, new_slot)
    if slot_def is None:
        catalog_names = sorted(s.name for s in catalog)
        kind = "code" if is_code_collection(collection_name) else "kg"
        raise UnknownSlotError(
            f"Slot {new_slot!r} is not in the {kind} catalog. "
            f"Known {kind} slots: {catalog_names}. "
            f"To register a new slot, add it to "
            f"vco_lib/weaviate_schema.py "
            f"({'CODE_NAMED_VECTORS' if kind == 'code' else 'KG_NAMED_VECTORS'})."
        )

    # ── Pre-flight 2: collection must exist on the live server ──────────
    base_url = _weaviate_url()
    schema = _http_get_schema(collection_name, base_url)
    if schema is None:
        raise CollectionNotFoundError(
            f"Collection {collection_name!r} not found on Weaviate at "
            f"{base_url}. The KG/code graph hasn't been seeded yet — run "
            f"the project page's 'Re-sync KG' or 'Re-build code graph' "
            f"action, or `.claude/scripts/kg-sync --all` / "
            f"`.claude/scripts/code-graph-analyze .` in the project, before "
            f"enriching."
        )

    # ── Pre-flight 3: slot must be in the LIVE schema ───────────────────
    live_vc = schema.get("vectorConfig") or {}
    if new_slot not in live_vc:
        present = sorted(live_vc.keys())
        # v0.2.102 W6-B2: migrate-collections only plans CODE collections for
        # an index-type change, so for them the remedy that actually adds the
        # slot (additively) and fills it is the analyzer's explicit apply.
        remedy = (
            "Select the model in launcher Preferences → Code Graph Embeddings "
            "(or the project's Codegraph tab) and re-run `.claude/scripts/"
            f"code-graph-analyze . --project {collection_name.rpartition('_')[0]}` "
            "— the analyzer adds the slot non-destructively and embeds only the "
            "rows without it."
            if is_code_collection(collection_name) else
            "Run `python -m vco_lib.project_init migrate-collections "
            "--name <project>` first to add the slot non-destructively."
        )
        raise SlotNotInSchemaError(
            f"Slot {new_slot!r} is in the catalog but not in the live "
            f"schema of {collection_name!r}. Live slots: {present}. {remedy}"
        )

    # ── Pre-flight 4: EmbeddingService + backend reachability ───────────
    owns_service = embedding_service is None
    if embedding_service is None:
        # for_project() raises NoEmbeddingBackendError when no backend
        # is reachable AND captures the failure into the JSONL log +
        # EMBEDDING_FAILURES.md hint. We don't catch — that's the
        # signal the user is supposed to see.
        # v0.2.102 W6-B2: a code collection is filled with ITS graph's TARGET
        # model (the one resolver, write role); the walk below refuses a
        # new_slot that is not that model's slot (it used to fill any slot
        # with whatever model the env resolved).
        prefix, _sep, _base = collection_name.rpartition("_")
        embedding_service = EmbeddingService.for_project(
            project_root=project_root,
            codegraph_prefix=prefix if is_code_collection(collection_name) and _sep else None,
            code_model_role="write",
        )

    try:
        kind = "code" if is_code_collection(collection_name) else "text"
        ready = (
            embedding_service.code_backend_ready()
            if kind == "code"
            else embedding_service.text_backend_ready()
        )
        if not ready:
            # Convert to NoEmbeddingBackendError so the caller sees the
            # same exception type for "service constructible but
            # unreachable" as for "service unconstructible". The
            # failure-capture side-effects don't double-fire because
            # capture=False is set.
            raise NoEmbeddingBackendError(
                f"{kind} backend not reachable for enrichment of "
                f"{collection_name!r}. Check that the corresponding "
                f"service (the local model server / CodeEmbed / OpenAI) is running.",
                attempted_backends=[kind],
                error_per_backend={kind: f"{kind}_backend_ready() returned False"},
                install_root=embedding_service.project_root,
                capture=False,
            )

        # ── No-op fast path: requested slot already active ──────────
        # If the user "changed" the model to what's already active for
        # this project, enrichment is a no-op semantically. Walk anyway
        # to count + report — the user wants to see "everything's
        # already there".
        active_slot = (
            embedding_service.code_vector_slot
            if kind == "code"
            else embedding_service.text_vector_slot
        )
        same_active = active_slot == new_slot
        if not same_active:
            # v0.2.106 review C-L6: the TEXT leg too. The walk embeds with the
            # service's own model and writes the vector under ``new_slot``; a
            # slot of another (same-dimension) model would be filled with the
            # wrong model's vectors and only a dimension mismatch stopped it.
            # Every real caller (the install-time slot change, the KG model
            # fill, the backfill verb) passes its service's own slot.
            model = getattr(embedding_service,
                            "code_model_id" if kind == "code" else "text_model_id", "?")
            raise SlotNotInSchemaError(
                f"{collection_name!r}: slot {new_slot!r} is not the slot of this "
                f"project's selected {kind} model ({model} → {active_slot!r}); a "
                "slot is only ever filled with its own model's vectors. Select "
                "that model first."
            )

        # ── Open Weaviate client ────────────────────────────────────
        if weaviate_client_factory is not None:
            client = weaviate_client_factory()
        else:
            client = _connect_weaviate(base_url)

        try:
            return _run_enrichment_loop(
                client=client,
                collection_name=collection_name,
                new_slot=new_slot,
                kind=kind,
                slot_def=slot_def,
                embedding_service=embedding_service,
                progress_callback=progress_callback,
                dry_run=dry_run,
                same_active=same_active,
            )
        finally:
            try:
                client.close()
            except Exception:
                pass
    finally:
        if owns_service:
            try:
                embedding_service.close()
            except Exception:
                pass


def _null_progress(_pct: float, _msg: str) -> None:
    """Default no-op progress callback. Module-level for cheap reuse."""
    return None


def _run_enrichment_loop(
    *,
    client: Any,
    collection_name: str,
    new_slot: str,
    kind: str,
    slot_def: NamedVectorSlot,
    embedding_service: EmbeddingService,
    progress_callback: Callable[[float, str], None],
    dry_run: bool,
    same_active: bool,
) -> EnrichmentReport:
    """Walk + batch + embed + write. Returns the final report.

    Split from :func:`enrich_collection_vectors` so the pre-flight phase
    can ``raise`` while the inner walk has a clean control-flow shape:
    no nested ``try`` chains for the report-emit path.
    """
    content_prop = _resolve_content_property(collection_name)

    try:
        col = client.collections.get(collection_name)
    except Exception as e:
        # Collection vanished between the schema GET and the v4 client
        # open (very rare but possible across process boundaries). Re-
        # raise as the canonical pre-flight error.
        raise CollectionNotFoundError(
            f"Collection {collection_name!r} not retrievable via the "
            f"v4 client: {e}"
        ) from e

    # First pass: collect (uuid, content) pairs for objects missing the
    # target slot. This is bounded by BATCH_SIZE — once we have a batch's
    # worth, we embed + write, then continue iterating. Streaming saves
    # memory on huge collections (1M+ objects).
    total = 0
    enriched = 0
    skipped = 0
    failed = 0
    failures: list[dict] = []
    dry_run_pending = 0

    pending_uuids: list[Any] = []
    pending_texts: list[str] = []
    # W3: per-pending-item context for the truncation-tag merge — the row's
    # EXISTING complete ``truncated_slots`` record (None when the row predates
    # it — those rows legitimately get NO merge; see merge_slot_truncation).
    # Every pending text is the row's WHOLE content (v0.2.106: a row over
    # EMBED_INPUT_CHAR_CAP is never cut — it is left to its writer below).
    pending_existing_props: list["Optional[dict]"] = []

    # We need a total estimate for the progress %. v4's iterator doesn't
    # expose a length without consuming. Use Weaviate's aggregate count
    # via the REST endpoint — soft-fail to "0" (which renders progress
    # as just "Enriched X..." with no percentage).
    estimated_total = _estimate_object_count(collection_name)

    def _clear_pending() -> None:
        pending_uuids.clear()
        pending_texts.clear()
        pending_existing_props.clear()

    def _item_truncation_verdict(idx: int, model_id: str) -> "Optional[bool]":
        """W3: was THIS batch item's vector embedded from a leading window?

        Never ``True`` since v0.2.106: the row's whole content is handed in
        (a row over ``EMBED_INPUT_CHAR_CAP`` is not embedded here at all).

        * ``False`` on the Ollama and CodeEmbed batch legs (v0.2.106): they
          embed every input WHOLE (``EmbeddingService._embed_batch_whole``) —
          an input the model refuses gets no vector at all (the empty-vector
          sentinel, counted failed below, re-laid as split rows by its
          writer), never a cut or averaged one — so every item that got a
          vector covers every character it was handed, by construction.
        * ``None`` (UNKNOWN, never ``False``) on the OpenAI batch leg, whose
          adapter handles its own windows and reports nothing back.

        ``idx`` / ``model_id`` are kept for the call shape; the verdict no
        longer depends on the item (the retired char cap and
        ``_bounded_for_model`` pre-bound were what used to make it ``True``).
        """
        del idx, model_id
        try:
            slot = (
                embedding_service.code_vector_slot
                if kind == "code"
                else embedding_service.text_vector_slot
            )
        except Exception:  # noqa: BLE001 — verdict must never break the write
            return None
        if not isinstance(slot, str) or "openai" in slot:
            return None
        return False

    def _flush_batch() -> None:
        nonlocal enriched, failed, dry_run_pending
        if not pending_uuids:
            return
        if dry_run:
            dry_run_pending += len(pending_uuids)
            _clear_pending()
            return

        # Embed the whole batch in one call.
        try:
            vectors = (
                embedding_service.embed_code_batch(pending_texts)
                if kind == "code"
                else embedding_service.embed_text_batch(pending_texts)
            )
        except Exception as e:
            # Whole-batch embed failure — mark every uuid in this batch
            # as failed. We don't abort; the next batch gets its own
            # chance.
            msg = f"batch embed failed: {type(e).__name__}: {e}"
            logger.warning(
                "Enrichment batch embed failed (%d objects, slot=%r): %s",
                len(pending_uuids), new_slot, e,
            )
            for uid in pending_uuids:
                failed += 1
                _append_failure(failures, str(uid), msg)
            _clear_pending()
            return

        # Defensive: vector count should match input count exactly.
        if len(vectors) != len(pending_uuids):
            logger.warning(
                "Embed returned %d vectors for %d inputs; marking "
                "shortage as failed and writing what we have.",
                len(vectors), len(pending_uuids),
            )

        # W3: the active model the batch embed bounds against — the SAME id
        # ``embed_text_batch`` / ``embed_code_batch`` resolve internally, so
        # the pre-bound verdict below matches what the batch actually sent.
        try:
            _model_id = (
                embedding_service.code_model_id
                if kind == "code"
                else embedding_service.text_model_id
            )
        except Exception:  # noqa: BLE001 — never break the write
            _model_id = ""
        try:
            _active_text_slot = str(embedding_service.text_vector_slot) or ""
        except Exception:  # noqa: BLE001 — no slot name → no merge (honest)
            _active_text_slot = ""

        for idx, uid in enumerate(pending_uuids):
            if idx >= len(vectors):
                failed += 1
                _append_failure(
                    failures, str(uid),
                    f"embed returned no vector at batch index {idx}",
                )
                continue
            vec = vectors[idx]
            if not vec:
                # v0.2.106 ("extra rows in both places"): the batch legs embed
                # every input whole — a row the model refuses is NOT split and
                # averaged here (this fill cannot add rows); its writer re-lays
                # it: kg-sync's active-slot gate / the code-graph walk's vector
                # check re-embed that node and split the refused chunk.
                failed += 1
                _append_failure(
                    failures, str(uid),
                    "no vector: the model refused this row whole or the embed "
                    "failed; its writer (kg-sync / the code-graph walk) re-embeds "
                    "the node and splits a refused chunk into rows",
                )
                continue
            # W3: merge this item's truncation verdict into the row's stored
            # record (shared merger). ``None`` = no honest merge (row has no
            # complete record, or the active slot name is unavailable) →
            # write the vector ONLY, leaving the row's state UNKNOWN.
            _trunc_patch = merge_slot_truncation(
                pending_existing_props[idx],
                new_slot,
                _item_truncation_verdict(idx, _model_id),
                _active_text_slot,
            )
            try:
                if _trunc_patch is not None:
                    col.data.update(
                        uuid=uid, vector={new_slot: vec}, properties=_trunc_patch
                    )
                else:
                    col.data.update(uuid=uid, vector={new_slot: vec})
                enriched += 1
            except Exception as e:
                msg = f"update failed: {type(e).__name__}: {e}"
                logger.warning(
                    "Enrichment write failed for uuid=%s slot=%r: %s",
                    uid, new_slot, e,
                )
                failed += 1
                _append_failure(failures, str(uid), msg)

        _clear_pending()

    # ── Iterate ─────────────────────────────────────────────────────
    try:
        from vco_lib.codegraph_cursor import iter_class

        # v0.2.107 (CG-2): the shared cursor (whole rows: the enrichment
        # re-embeds from the stored properties).
        iterator = iter_class(
            col, "embedding_enrichment.enrich_collection",
            return_properties=None, include_vector=True,
        )
    except Exception as e:
        raise CollectionNotFoundError(
            f"Could not iterate collection {collection_name!r}: {e}"
        ) from e

    for obj in iterator:
        total += 1

        # Inspect the object's named-vector dict. v4 client returns
        # ``obj.vector`` as ``dict[str, list[float]]`` for multi-named-
        # vector collections.
        existing_vec = obj.vector if isinstance(obj.vector, dict) else {}
        if new_slot in existing_vec and existing_vec[new_slot]:
            # Idempotent skip — vector already present.
            skipped += 1
        else:
            content = ""
            try:
                content = str(obj.properties.get(content_prop, "") or "")
            except Exception:
                # Property bag malformed — count as failure rather than
                # silent skip so the user notices.
                failed += 1
                _append_failure(
                    failures, str(obj.uuid),
                    f"object has no readable {content_prop!r} property",
                )
                content = ""

            if not content.strip():
                # Empty content — nothing to embed. Count as skipped
                # (not failure): some KG nodes legitimately have empty
                # content (e.g. placeholder index pages).
                skipped += 1
            elif len(content) > EMBED_INPUT_CHAR_CAP:
                # v0.2.106: never a leading-window vector — the row is left
                # for its writer to re-embed (and split into rows if refused).
                failed += 1
                _append_failure(
                    failures, str(obj.uuid),
                    f"content is {len(content)} chars, over the "
                    f"{EMBED_INPUT_CHAR_CAP}-char backfill cap: not cut to a "
                    "leading window; its writer (kg-sync / the code-graph walk) "
                    "re-embeds the node and splits a refused chunk into rows",
                )
            else:
                pending_uuids.append(obj.uuid)
                pending_texts.append(content)
                # W3: remember the row's existing truncation record for the
                # merge at flush time.
                _props = obj.properties if isinstance(obj.properties, dict) else None
                pending_existing_props.append(_props)

        if len(pending_uuids) >= BATCH_SIZE:
            _flush_batch()
            _emit_progress(
                progress_callback,
                total, estimated_total,
                enriched, skipped, failed,
            )

    # Drain the tail.
    _flush_batch()
    if total > 0:
        _emit_progress(
            progress_callback,
            total, estimated_total,
            enriched, skipped, failed,
        )

    # ── Wrap-up ─────────────────────────────────────────────────────
    if dry_run:
        # Inject the sentinel row carrying the would-have-enriched count.
        # We keep ``enriched == 0`` to make the dry-run vs real-run
        # difference obvious in the report.
        failures = [{"dry_run_count": dry_run_pending}] + failures

    if total == 0 and not same_active:
        progress_callback(1.0, "Collection is empty — nothing to enrich.")
    elif same_active and enriched == 0 and skipped == total and total > 0:
        progress_callback(
            1.0,
            f"No-op: slot {new_slot!r} is already the active slot for this project.",
        )

    return EnrichmentReport(
        collection=collection_name,
        new_slot=new_slot,
        total=total,
        enriched=enriched,
        skipped=skipped,
        failed=failed,
        failures=failures,
    )


def _append_failure(failures: list[dict], uuid: str, error: str) -> None:
    """Append a failure row to ``failures`` respecting MAX_FAILURE_DETAILS.

    Once the cap is hit, subsequent failures are silently dropped from
    the detail list (the count on EnrichmentReport.failed still
    increments — that's done by the caller).
    """
    if len(failures) >= MAX_FAILURE_DETAILS:
        return
    failures.append({"uuid": uuid, "error": error})


def _emit_progress(
    cb: Callable[[float, str], None],
    total: int,
    estimated_total: int,
    enriched: int,
    skipped: int,
    failed: int,
) -> None:
    """Compute pct + message and call ``cb``. Soft-fail if cb raises."""
    if estimated_total > 0:
        pct = min(1.0, total / estimated_total)
    else:
        # Unknown total — emit a monotonic-but-fake progress that
        # ramps toward 1.0 as ``total`` grows. Not great UX but it's
        # the best we can do without iterating the collection twice.
        # The Tauri side prefers numeric pct over string.
        pct = min(0.95, 0.01 * (total / max(BATCH_SIZE, 1)))
    msg = (
        f"Enriched {enriched}/{total} (skipped={skipped}, failed={failed})"
    )
    try:
        cb(pct, msg)
    except Exception as e:
        logger.debug("progress_callback raised %s — continuing", e)


def _estimate_object_count(collection: str) -> int:
    """Best-effort object count for the progress %. Returns 0 on failure.

    Reads the ONE count helper
    (:func:`vco_lib.weaviate_helpers.http_count_objects`). The 0-on-failure
    here is a DISPLAY fallback only - the progress callback degrades to
    monotonic-fake mode. Never gate a delete on this function.
    """
    from vco_lib.weaviate_helpers import http_count_objects

    return http_count_objects(collection, _weaviate_url()) or 0


# ---------------------------------------------------------------------------
# Per-slot populated counts (the read-only `slot-counts` CLI; its historical
# GUI consumer, the "keep previous model" modal option, was retired in
# v0.2.102 W6-J)
# ---------------------------------------------------------------------------

# Canonical text-slot -> embedding profile map.
#
# MUST STAY CONSISTENT WITH `TEXT_SLOT_MAP` in `vco_lib/embedding_service.py`
# (the `(model-substr, slot_name, dim)` tuple list, ~line 117): every text
# slot_name that TEXT_SLOT_MAP can produce must have an entry here mapping it
# to its user-selectable profile id, and the profile ids must match the
# ACTIVE_EMBEDDING profiles `active_profile_for_model` yields
# (qwen3 / arctic / openai). TEXT_SLOT_MAP is model-substr -> slot -> dim;
# THIS map is the inverse-ish slot -> profile projection the `slot-counts`
# CLI needs (we only have a raw slot name from the Weaviate object, not a
# model id). Keep them in sync — diverging them would mis-label the
# profile a populated slot belongs to in the `slot-counts` report. (Its
# historical writers — the model-switch modal's "keep previous model"
# default and `set_project_active_embedding` — were retired in v0.2.102
# W6-J; nothing writes a profile from this map anymore, superseded by the
# W6-I automatic additive fill. An earlier version of this comment named
# `_text_partition_tag`, which does not exist — corrected v0.2.71.)
_TEXT_SLOT_TO_PROFILE: dict[str, str] = {
    "qwen3_embed": "qwen3",
    "arctic2_embed": "arctic",
    "openai_text_embed": "openai",
    # Legacy 1024-dim arctic bucket — surfaced as "arctic" so a project that
    # was embedded before the arctic2_embed slot existed still maps to a
    # selectable profile rather than the opaque "legacy" partition.
    "ollama_embed": "arctic",
    # Legacy OpenAI slot (pre openai_text_embed split).
    "openai_embed": "openai",
}


def _text_slot_to_profile(slot_name: str) -> Optional[str]:
    """Map a KG named-vector slot to its embedding profile id, or None.

    None means the slot is not a user-selectable text profile (e.g. a code
    slot, or an unknown future slot). The caller drops such slots from the
    `slot-counts` report.
    """
    return _TEXT_SLOT_TO_PROFILE.get(slot_name)


# Profile -> CURRENT target slot, derived from the canonical `TEXT_SLOT_MAP`
# in `vco_lib/embedding_service.py` so it can never drift from it. For each
# selectable profile we take the model id `_model_id_for_active` yields, then
# resolve that model's slot via `text_slot_for_model` (the same resolver the
# enrichment/embed path uses). This is the FORWARD direction
# `slot-counts --for-profile` reports: given the profile being switched TO,
# which slot must be enriched into. (The `_TEXT_SLOT_TO_PROFILE` map above is
# the reverse projection; its historical "keep previous" chooser and the
# model-switch "Regenerate now" button were retired in v0.2.102 W6-J.)
def _profile_to_active_slot(profile: str) -> Optional[str]:
    """Return the CURRENT text named-vector slot a profile embeds into.

    Single-sourced from `embedding_service.TEXT_SLOT_MAP` via the canonical
    profile->model (`_model_id_for_active`) then model->slot
    (`_resolve_text_slot`) resolvers, so adding a new profile/slot to the map
    automatically flows here. Returns None only when `embedding_service` is
    unimportable (half-installed venv) — a soft-fail the caller treats as "no
    slot to enrich".
    """
    try:
        from vco_lib.embedding_service import (  # local import: keep module import cheap
            _model_id_for_active,
            _resolve_text_slot,
        )
    except Exception:
        return None
    # `_model_id_for_active` always yields a model id (qwen3 default for an
    # unknown profile); `_resolve_text_slot` always yields (slot, dim)
    # (DEFAULT_TEXT_SLOT fallback). So a known profile always resolves.
    model_id = _model_id_for_active(profile)
    slot, _dim = _resolve_text_slot(model_id)
    return slot


def active_slot_for_profile(profile: str) -> Optional[str]:
    """PUBLIC name for "which text slot does this profile embed into?".

    v0.2.95 WP-6. ``install.py`` has to answer this before it can decide what
    an embedding-model change actually OWES: filling a new named-vector slot
    (enrichment: per object, UPDATE-only, idempotent) is a different and far
    cheaper job than re-embedding a renamed collection from nothing, and until
    now install.py could not tell them apart, so it did the expensive one for
    both.

    Thin by design — the resolution itself stays single-sourced in
    :func:`_profile_to_active_slot`, which derives it from
    ``embedding_service.TEXT_SLOT_MAP``. This exists so a second consumer does
    not have to reach for a private name (or, worse, re-derive the map).

    Returns None only when ``embedding_service`` is unimportable, which every
    caller must treat as "no slot could be named" — never as a default slot.
    """
    return _profile_to_active_slot(profile)


def count_populated_slots(
    collection: str,
    *,
    weaviate_client_factory: Optional[Callable[[], Any]] = None,
) -> dict[str, Any]:
    """Count objects whose named-vector slot is POPULATED, per slot.

    Composes the two existing primitives:

      * the v4 ``include_vector`` iteration pattern from
        ``weaviate_schema._existing_slot_dim`` (a non-empty
        ``obj.vector[slot]`` means that slot is populated for that object);
      * ``_estimate_object_count`` for the collection total (the aggregate
        denominator the modal renders as "X of N embedded").

    Returns a JSON-serialisable dict::

        {
          "collection": "MyProject_KnowledgeGraph",
          "total": 1234,
          "slots": [
            {"slot": "qwen3_embed",  "profile": "qwen3",  "populated": 1234},
            {"slot": "arctic2_embed","profile": "arctic", "populated": 200},
            ...
          ],
          "most_populated_profile": "qwen3"
        }

    Only slots that map to a user-selectable text profile (see
    ``_text_slot_to_profile``) are reported, so the report never proposes
    a code-only or legacy-opaque slot.

    Soft-fail: on any transport/connection failure returns the same shape
    with ``total=0``, ``slots=[]`` and ``most_populated_profile=None``
    rather than erroring — counting is a read-only operator view and must
    never block anything. (Historically this fed the retired model-switch
    modal's smart default; v0.2.102 W6-J kept the CLI and dropped the
    modal, superseded by the W6-I automatic additive fill.)
    """
    total = _estimate_object_count(collection)

    # Per-slot populated tally. We only track slots that map to a text
    # profile — code slots and unknown slots are irrelevant to the
    # active-text-embedding revert choice.
    tally: dict[str, int] = {}
    catalog = _slot_catalog_for(collection)
    candidate_slots = [
        s.name for s in catalog if _text_slot_to_profile(s.name) is not None
    ]
    if not candidate_slots:
        return {
            "collection": collection,
            "total": total,
            "slots": [],
            "most_populated_profile": None,
        }

    factory = weaviate_client_factory or (lambda: _connect_weaviate(_weaviate_url()))
    client = None
    try:
        client = factory()
        from vco_lib.codegraph_cursor import iter_class

        col = client.collections.get(collection)
        for obj in iter_class(  # v0.2.107 (CG-2): the shared cursor, no properties
            col, "embedding_enrichment.slot_population",
            return_properties=[], include_vector=True,
        ):
            vec = obj.vector
            if not isinstance(vec, dict):
                # Legacy single-vector format has no named slots — nothing
                # to attribute to a per-slot count.
                continue
            for slot in candidate_slots:
                v = vec.get(slot)
                if v:
                    tally[slot] = tally.get(slot, 0) + 1
    except Exception as e:  # noqa: BLE001 — soft-fail by contract
        logger.warning(
            "count_populated_slots(%r) soft-failed: %s: %s",
            collection, type(e).__name__, e,
        )
        return {
            "collection": collection,
            "total": total,
            "slots": [],
            "most_populated_profile": None,
        }
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    slots_out: list[dict[str, Any]] = []
    for slot in candidate_slots:
        populated = tally.get(slot, 0)
        if populated == 0:
            # Don't surface empty slots — they're not a "previous model" the
            # user could meaningfully revert to.
            continue
        slots_out.append(
            {
                "slot": slot,
                "profile": _text_slot_to_profile(slot),
                "populated": populated,
            }
        )
    # Most-populated profile — the "keep previous model" smart default the
    # retired modal used; still reported for operator visibility. Ties resolve
    # to the catalog order (stable) since `slots_out` preserves it.
    most_populated_profile: Optional[str] = None
    if slots_out:
        best = max(slots_out, key=lambda r: r["populated"])
        most_populated_profile = best["profile"]

    return {
        "collection": collection,
        "total": total,
        "slots": slots_out,
        "most_populated_profile": most_populated_profile,
    }


# ---------------------------------------------------------------------------
# CLI entry point (invoked as a subprocess by
# `enrich_collections_for_slot_change` / install.py's CI-10 leg, and
# directly by operators; the Tauri shell-out consumer was retired in
# v0.2.102 W6-J)
# ---------------------------------------------------------------------------


def enrich_collections_for_slot_change(
    *,
    venv_python: "Path | str",
    profile: str,
    kg_collection: str,
    shared_kg_collection: str = "",
    dev_collection: str = "",
    project_root: Optional[Path] = None,
    env: "Optional[dict]" = None,
    log: Callable[[str], None] = print,
    audit: Optional[Callable[[dict], None]] = None,
) -> bool:
    """Fill the new vector slot in place instead of re-embedding the tree.

    v0.2.95 WP-6. install.py's leg (b) fires when ANY of the context triple
    changed, and it answered all of them the same way: a full `--all`
    delete-and-re-embed. For a COLLECTION RENAME that is right — the new class
    has no rows. For an EMBEDDING-MODEL change it is not, and the cost of
    conflating them fell on the user who did the recommended thing:

        switch the model in the launcher → the Identity tab's enrichment
        (`vco_lib.embedding_enrichment`, per object, UPDATE-only, idempotent)
        fills the new slot → the collection is fully valid → the next
        `install.py --update` still sees
        `last_installed_active_embedding != current` (enrichment never writes
        that key; its writers are install.py and, since v0.2.101, the root
        tree's clean `--all` seed run via `vco_lib.kg_context_triple`) and re-embeds every node from
        scratch.

    So: on a pure slot change, run the SAME enrichment the GUI runs, and on a
    complete pass treat the context change as resolved — the run then
    continues into the ordinary per-file content-hash diff, which is what picks
    up genuinely changed nodes.

    WHERE THE SAVING IS, AND WHERE IT IS NOT (v0.2.95 ship-gate MINOR-6).
    This is not "a fraction of the embed cost" in general, and stating it that
    way would misdescribe what a reader is choosing between.
    :func:`enrich_collection_vectors` EMBEDS every object whose target slot is
    empty — one vector per object, batched — so against a collection nobody has
    enriched, the embed volume is the same as a re-embed's. What differs, unconditionally: no delete and
    recreate, no re-chunking, no re-reading the tree from disk, no INSERTs
    (UPDATE-only on existing UUIDs), and idempotence — an interrupted pass
    resumes instead of restarting. What differs DRAMATICALLY, and is the
    motivating path this exists for: a row whose slot is already populated is
    skipped outright (``skipped … already current``), so the user who switched
    the model in the launcher and let the Identity tab fill the slot pays ZERO
    embeds here, where before v0.2.95 the next ``install.py --update`` charged
    them a full-tree re-embed for having done the recommended thing.

    Returns True only when every collection enriched with ZERO failures. Any
    other outcome returns False and the caller falls back to the full sync:
    a partially-enriched collection must not be recorded as current (the same
    rule WP-4 applies to an incomplete leg-(b) sync).

    No wall-clock timeout, deliberately — identical reasoning to the seed
    subprocess below: a legitimate slow pass over a large tree on a cold CPU
    can exceed any cap, and the per-request guard inside EmbeddingService is
    the right granularity for catching a wedged backend.
    """
    target_slot = active_slot_for_profile(profile)
    if not target_slot:
        # "No slot could be named" is never a default slot — see the
        # resolver's docstring. Fall back to the path that needs no name.
        log(
            f"  CI-10: no vector slot resolves for embedding profile "
            f"{profile!r} → falling back to a full re-embed"
        )
        return False

    # Every collection the seed writes, so none is left holding the previous
    # model's vectors. Shared writes honour the same gate the shared seed does.
    shared_write_disabled = (
        os.environ.get("SHARED_KG_WRITE_DISABLED")
        or os.environ.get("SHARED_KG_OPT_OUT", "")
    ).lower() in ("1", "true", "yes")
    targets: list[str] = [kg_collection]
    if (
        shared_kg_collection
        and shared_kg_collection not in targets
        and not shared_write_disabled
    ):
        targets.append(shared_kg_collection)
    if dev_collection and dev_collection not in targets:
        targets.append(dev_collection)

    root = Path(project_root) if project_root else Path.cwd()
    log(
        f"  CI-10: embedding profile changed to {profile!r} and NO collection "
        f"was renamed → filling slot {target_slot!r} in place on "
        f"{len(targets)} collection(s) instead of re-embedding the tree"
    )
    for collection in targets:
        # ONE soft-fail boundary for the whole pass. Every failure shape —
        # spawn error, non-zero exit, unreadable report, any unexpected
        # exception — means the same thing here: the slot was not provably
        # filled, so the caller must fall back to the full re-embed rather
        # than let a partially-enriched collection be recorded as current.
        try:
            proc = subprocess.run(
                [
                    str(venv_python), "-m", "vco_lib.embedding_enrichment",
                    "enrich",
                    "--collection", collection,
                    "--new-slot", target_slot,
                    "--project-root", str(root),
                    "--json",
                ],
                cwd=str(root),
                env=env,
                capture_output=True,
                **_text_kwargs(),
            )
            returncode = getattr(proc, "returncode", 1)
            stdout = getattr(proc, "stdout", "") or ""
            if returncode != 0:
                log(
                    f"    ! enrichment exited {returncode} for {collection} "
                    f"({(stdout or getattr(proc, 'stderr', '') or '').strip()[:200]})"
                )
                return False
            report = last_json_object(stdout)
            if report is None:
                log(f"    ! enrichment produced no report for {collection}")
                return False
            failed = int(report.get("failed") or 0)
            if failed:
                log(
                    f"    ! enrichment left {failed} object(s) unfilled in "
                    f"{collection}"
                )
                return False
        except Exception as exc:  # noqa: BLE001 — see the note above
            log(f"    ! enrichment did not complete for {collection}: {exc}")
            return False
        log(
            f"    ✓ {collection}: {report.get('enriched', 0)} enriched, "
            f"{report.get('skipped', 0)} already current"
        )
    if audit is not None:
        audit({"slot": target_slot, "collections": targets})
    return True


def _build_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.embedding_enrichment",
        description=(
            "Enrich a Weaviate collection by computing + writing vectors "
            "into a named-vector slot that's currently empty. Idempotent: "
            "re-running on an enriched collection is a zero-write no-op."
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    enrich = sub.add_parser(
        "enrich",
        help="Enrich one collection's named-vector slot",
    )
    enrich.add_argument(
        "--collection", required=True,
        help="Weaviate class name to enrich (e.g. MyProject_KnowledgeGraph)",
    )
    enrich.add_argument(
        "--new-slot", required=True,
        help="Named-vector slot to populate (e.g. arctic2_embed)",
    )
    enrich.add_argument(
        "--project-root", default=None,
        help=(
            "Project root to forward to EmbeddingService.for_project(). "
            "Defaults to KG_BASE_DIR / cwd / None resolution inside "
            "EmbeddingService."
        ),
    )
    enrich.add_argument(
        "--dry-run", action="store_true", default=False,
        help="Count what would be enriched without writing.",
    )
    enrich.add_argument(
        "--stream-progress", action="store_true", default=False,
        help=(
            "Emit one JSON progress line per batch on stdout. The final "
            "report is also a JSON line at end of stream. Operator "
            "affordance: no in-repo consumer parses the progress lines "
            "(the Tauri wrapper was retired in v0.2.102)."
        ),
    )
    enrich.add_argument(
        "--json", action="store_true", default=False,
        help="Output the final report as JSON (default is JSON too).",
    )

    # `backfill` — the supported "some objects lack the named vector"
    # remedy (v0.2.106 field report: 60 shared-KG objects lacked
    # arctic2_embed and nothing shipped could fill just those). It reuses
    # `enrich` (UPDATE-only, skips objects that already hold the slot) and
    # resolves the slot from the project's SELECTED model, never an
    # arbitrary one.
    backfill = sub.add_parser(
        "backfill",
        help=(
            "Populate one collection's OWN named-vector slot on the objects "
            "that lack it (re-embeds only those, never another model)"
        ),
    )
    backfill.add_argument(
        "--collection", required=True,
        help="Weaviate class name to backfill (e.g. MyProject_KnowledgeGraph)",
    )
    backfill.add_argument(
        "--slot", default=None,
        help=(
            "Optional named-vector slot. It must be the slot the selected "
            "model writes; select that model first (launcher → Preferences "
            "→ Embedding profile). Default: the selected model's slot."
        ),
    )
    backfill.add_argument(
        "--project-root", default=None,
        help="Project root forwarded to EmbeddingService.for_project().",
    )
    backfill.add_argument(
        "--dry-run", action="store_true", default=False,
        help="Count what would be backfilled without writing.",
    )
    backfill.add_argument(
        "--json", action="store_true", default=False,
        help="Output the report as JSON (it always is).",
    )

    # `slot-counts` — read-only per-slot populated counts for one collection.
    # An operator CLI since v0.2.102 W6-J retired its last GUI consumer (the
    # model-switch modal's "keep previous model" smart default), superseded
    # by the W6-I automatic additive fill.
    counts = sub.add_parser(
        "slot-counts",
        help="Per-slot populated-vector counts for one collection (read-only)",
    )
    counts.add_argument(
        "--collection", required=True,
        help="Weaviate class name to count (e.g. MyProject_KnowledgeGraph)",
    )
    counts.add_argument(
        "--for-profile", default=None,
        help=(
            "Optional: the profile being switched TO. When given, the "
            "output also carries `target_slot` — the named-vector slot "
            "that profile embeds into — so a caller enriching into that "
            "profile (an operator; historically the retired model-switch "
            "modal's 'Regenerate now') doesn't re-derive the "
            "profile->slot map."
        ),
    )
    return parser


def _cli_slot_counts(args: argparse.Namespace) -> int:
    """Implement ``python -m vco_lib.embedding_enrichment slot-counts ...``.

    Always returns 0 and emits a JSON object — counting is soft-fail by
    contract (a Weaviate outage yields ``total=0, slots=[]`` rather than a
    non-zero exit), so the caller's update flow is never blocked.
    """
    result = count_populated_slots(args.collection)
    # When the caller names the profile they're switching TO, resolve its
    # current target slot (single-sourced from TEXT_SLOT_MAP) so the caller
    # can enrich into it without re-deriving the profile->slot map. Soft:
    # None on an unresolvable profile (unimportable embedding_service) —
    # the report then simply omits `target_slot`.
    if getattr(args, "for_profile", None):
        result["target_slot"] = _profile_to_active_slot(args.for_profile)
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


def _cli_enrich(args: argparse.Namespace) -> int:
    """Implement ``python -m vco_lib.embedding_enrichment enrich ...``.

    Returns 0 on success (report produced, regardless of per-object
    failures), 1 on a pre-flight error (caller should NOT proceed),
    2 on unexpected exception.
    """
    project_root: Optional[Path] = (
        Path(args.project_root).resolve() if args.project_root else None
    )

    def _stream_cb(pct: float, message: str) -> None:
        if not args.stream_progress:
            return
        line = json.dumps(
            {"progress": pct, "message": message}
        )
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    try:
        report = enrich_collection_vectors(
            collection_name=args.collection,
            new_slot=args.new_slot,
            project_root=project_root,
            progress_callback=_stream_cb,
            dry_run=args.dry_run,
        )
    except (
        CollectionNotFoundError,
        UnknownSlotError,
        SlotNotInSchemaError,
        SchemaDimMismatchError,
        NoEmbeddingBackendError,
    ) as exc:
        # Pre-flight failure. Emit a structured error so the Tauri side
        # can switch the modal into error-state with a usable message.
        payload = {
            "error": type(exc).__name__,
            "message": str(exc),
        }
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()
        return 1
    except Exception as exc:  # noqa: BLE001
        # Unexpected failure — surface it cleanly. The Rust wrapper logs
        # this verbatim.
        payload = {
            "error": type(exc).__name__,
            "message": str(exc),
            "unexpected": True,
        }
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()
        return 2

    sys.stdout.write(json.dumps(asdict(report)) + "\n")
    sys.stdout.flush()
    return 0


def _cli_backfill(args: argparse.Namespace) -> int:
    """``python -m vco_lib.embedding_enrichment backfill ...`` (v0.2.106).

    The supported remedy for a collection holding objects that lack the
    named vector searches target (the duplicate scan used to abort on them).
    It reuses :func:`enrich_collection_vectors` — UPDATE-only, idempotent,
    only the rows that lack the slot — and it resolves the slot from the
    project's SELECTED model (the embedding profile for text, the graph's
    code-model selection for code). A ``--slot`` that is not that model's
    slot is REFUSED: filling it would embed one model's vectors into another
    model's space, which never happens here.
    """
    project_root: Optional[Path] = (
        Path(args.project_root).resolve() if args.project_root else None
    )
    kind = "code" if is_code_collection(args.collection) else "text"
    prefix, sep, _base = args.collection.rpartition("_")
    try:
        svc = EmbeddingService.for_project(
            project_root=project_root,
            codegraph_prefix=prefix if kind == "code" and sep else None,
            code_model_role="write",
        )
    except Exception as exc:  # noqa: BLE001 — pre-flight, reported as JSON
        sys.stdout.write(json.dumps(
            {"error": type(exc).__name__, "message": str(exc)}) + "\n")
        sys.stdout.flush()
        return 1

    try:
        active_slot = (
            svc.code_vector_slot if kind == "code" else svc.text_vector_slot
        )
        requested = (args.slot or "").strip() or active_slot
        if requested != active_slot:
            sys.stdout.write(json.dumps({
                "error": "SlotNotInSchemaError",
                "message": (
                    f"{args.collection!r}: slot {requested!r} is not the slot of "
                    f"this project's selected {kind} model "
                    f"({getattr(svc, 'code_model_id' if kind == 'code' else 'text_model_id', '?')}"
                    f" -> {active_slot!r}). A slot is only ever filled with its "
                    "own model's vectors: select that model first (launcher -> "
                    "Preferences -> Embedding profile), then re-run backfill."
                ),
            }) + "\n")
            sys.stdout.flush()
            return 1
        report = enrich_collection_vectors(
            collection_name=args.collection,
            new_slot=requested,
            project_root=project_root,
            dry_run=args.dry_run,
            embedding_service=svc,
        )
    except (
        CollectionNotFoundError,
        UnknownSlotError,
        SlotNotInSchemaError,
        SchemaDimMismatchError,
        NoEmbeddingBackendError,
    ) as exc:
        sys.stdout.write(json.dumps(
            {"error": type(exc).__name__, "message": str(exc)}) + "\n")
        sys.stdout.flush()
        return 1
    except Exception as exc:  # noqa: BLE001 — unexpected, surfaced cleanly
        sys.stdout.write(json.dumps(
            {"error": type(exc).__name__, "message": str(exc), "unexpected": True}) + "\n")
        sys.stdout.flush()
        return 2
    finally:
        try:
            svc.close()
        except Exception:  # noqa: BLE001 — teardown only
            pass

    payload = asdict(report)
    payload["slot"] = requested
    payload["kind"] = kind
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_argparser()
    args = parser.parse_args(argv)
    if args.cmd == "enrich":
        return _cli_enrich(args)
    if args.cmd == "backfill":
        return _cli_backfill(args)
    if args.cmd == "slot-counts":
        return _cli_slot_counts(args)
    parser.error(f"Unknown command: {args.cmd}")
    return 2  # unreachable; parser.error exits


if __name__ == "__main__":  # pragma: no cover
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    sys.exit(main())
