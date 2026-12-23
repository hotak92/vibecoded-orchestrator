#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Get detailed info about a knowledge node (minimal context)

Returns structured info without full content
"""

import sys
import os
import weaviate
import time
from pathlib import Path
from weaviate.classes.query import Filter

# ── MIRROR (category C) — must match `vco_lib/weaviate_helpers.py::
#    weaviate_url_default`, which is the SHARED HOME for this resolution.
#    Precedence: WEAVIATE_URL > WEAVIATE_PORT > the canonical port; an
#    empty/whitespace-only value at either level is UNSET, not a literal.
#
# Why a mirror and not a call: this is a MODULE-LEVEL constant evaluated
# before anything puts `vco_lib` on `sys.path` (this file's only vco_lib use
# is the function-local, guarded `vco_lib.paths` import far below), so a call
# here would make the whole module unimportable without vco_lib.
#
# `tests/test_v0296_weaviate_url_port_precedence.py::TestShippedMirrorParity`
# EXECUTES these lines against the shared home on every case, so the two
# cannot drift.
_WEAVIATE_URL_ENV = (os.getenv("WEAVIATE_URL") or "").strip()
_WEAVIATE_PORT_ENV = (os.getenv("WEAVIATE_PORT") or "").strip()
WEAVIATE_URL = _WEAVIATE_URL_ENV or f"http://127.0.0.1:{_WEAVIATE_PORT_ENV or 8081}"
GRPC_PORT = int(os.getenv("GRPC_PORT", "50052"))


# VCO-SHARED-BEGIN: _resolve_orchestrator_root (verbatim across templates/scripts/*.py)
def _resolve_orchestrator_root() -> "Path | None":
    """Return the orchestrator clone root — the directory that CONTAINS
    ``claude_mcp_servers/`` — or ``None`` when it cannot be located.

    THE one shape for this question across ``templates/scripts/*.py``. It is
    copied VERBATIM into every shipped script that asks it and pinned
    byte-identical by
    ``tests/test_v0292_cli_root_resolution_and_prefix.py::test_root_resolver_bodies_identical``
    — a DOCUMENTED class-C mirror with an enforcing test rather than a silent
    copy, because these scripts must answer "where is the orchestrator?"
    BEFORE they can import anything from it (importing ``vco_lib`` to find
    ``vco_lib`` is circular).

    Candidate order — the first candidate that actually CONTAINS
    ``claude_mcp_servers/`` wins; a candidate that does not is SKIPPED, never
    returned:

      1. ``$VCT_ORCHESTRATOR_ROOT`` — canonical; written into ``.claude/env``
         and ``.claude/settings.json`` by the bundle installer
         (``vco_lib/config_projection.py``).
      2. ``$VCT_INSTALL_ROOT`` — legacy alias carrying the same value; some
         launcher subprocess spawns set only this one.
      3. ``<script>/../..`` — the in-tree layout, correct ONLY when the script
         sits in the orchestrator clone's own ``.claude/scripts/`` (or in
         ``templates/scripts/`` in the clone). On an INSTALLED project this
         resolves to the USER project root, which has no
         ``claude_mcp_servers/`` — which is exactly why every rung is
         validated and why this rung is LAST.

    Never raises. Path joins go through ``pathlib`` so no separator is
    assumed (a Windows ``\\``-separator bug shipped once already, v0.2.81).
    """
    for _candidate in (
        os.environ.get("VCT_ORCHESTRATOR_ROOT", "").strip(),
        os.environ.get("VCT_INSTALL_ROOT", "").strip(),
        str(Path(__file__).resolve().parent.parent.parent),
    ):
        if not _candidate:
            continue
        try:
            _root = Path(_candidate)
            if (_root / "claude_mcp_servers").is_dir():
                return _root
        except (OSError, ValueError):
            continue
    return None
# VCO-SHARED-END: _resolve_orchestrator_root


# v0.2.21 Step 18 (caller migration): resolve KG collection names via the
# launcher's vct-hub. Falls back to env vars when the hub is unreachable.
# Pre-v0.2.21 the hardcoded "ClaudeKnowledgeGraph" only worked on the
# orchestrator-self path; user projects ship with a different
# KG_COLLECTION. The hub is now the single source of truth.
def _resolve_kg_collections() -> tuple[str, str]:
    # v0.2.47 RL-6c follow-up: VCT_DISABLE_HUB_RESOLVER short-circuit for
    # the test session. See server.py::_try_resolve_project_config for
    # the matching guard + tests/conftest.py for the autouse fixture.
    if os.environ.get("VCT_DISABLE_HUB_RESOLVER"):
        return (
            os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            os.getenv("SHARED_KG_COLLECTION", ""),
        )
    try:
        from vco_lib.project_config import resolve  # type: ignore[import-not-found]
        cfg = resolve(Path(__file__).resolve().parent.parent.parent)
        return (
            cfg.kg_collection or os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            cfg.shared_kg_collection or os.getenv("SHARED_KG_COLLECTION", ""),
        )
    except Exception:
        return (
            os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            os.getenv("SHARED_KG_COLLECTION", ""),
        )


KG_COLLECTION, SHARED_KG_COLLECTION = _resolve_kg_collections()


def _access_filter(objects, coll_name: str) -> list:
    """v0.2.102 W4-G: per-node ``cross_project_access`` on every read here.

    Rows from a collection other than this project's own (shared / peer)
    that the launcher's per-node editor restricted to other projects are
    dropped — from ``info`` lookups, ``connections`` target lookups and the
    inbound-link scan alike. ONE home: ``vco_lib.kg_node_access`` (the same
    verdict the MCP fan-out and the hook router apply). The import is
    function-local, keeping this module importable without vco_lib, and
    deliberately unguarded: a vco_lib that cannot be imported when a row
    must be judged is a broken install and fails loudly, never by returning
    restricted rows.
    """
    from vco_lib.kg_node_access import filter_cli_rows  # type: ignore[import-not-found]

    return filter_cli_rows(
        objects,
        coll_name=coll_name,
        self_collection=KG_COLLECTION,
        project_root=Path(__file__).resolve().parent.parent.parent,
    )

# P1-D (2026-05-08): centralized access-matrix helper. `kg_access` lives at
# <orchestrator>/claude_mcp_servers/scripts/kg_access.py. Self-only fallback
# keeps the CLI functional even on a hand-edited venv that doesn't ship the
# helper — what it loses is the ACCESS MATRIX, never correctness of the
# self collection.
#
# v0.2.92: the root ladder is `_resolve_orchestrator_root()` above (the ONE
# shape across templates/scripts/*.py) — it adds the `$VCT_INSTALL_ROOT`
# rung this site was missing (some launcher spawns set only that alias) and
# validates every rung instead of falling through to an unchecked
# script-relative guess.
try:
    # VCO-REWIRE-BEGIN: orchestrator-root-resolution
    # v0.2.92 (R4/R21) — INSTALL-TIME BAKED ROOT. `vco_lib/rewire.py`
    # substitutes the placeholder below when this file is installed into a
    # project, so an installed copy still finds `kg_access` (and therefore the
    # launcher's cross-project ACCESS MATRIX) with NOTHING in the environment.
    # In the clone the placeholder stays literal, `Path("{{ORCHESTRATOR_ROOT}}")
    # / "vco_lib"` is not a directory, and this block is inert — the validation
    # IS the placeholder guard. It is used ONLY when NEITHER env pin
    # ($VCT_ORCHESTRATOR_ROOT, $VCT_INSTALL_ROOT) names a real orchestrator
    # root — a VALID pin always wins, a provably stale one is healed — and it
    # runs BEFORE the `_resolve_orchestrator_root()` call below so the env
    # rung can see it. The shared resolver block itself is byte-pinned across
    # scripts and is deliberately NOT edited.
    _VCO_BAKED_ORCHESTRATOR_ROOT = "{{ORCHESTRATOR_ROOT}}"
    _vco_env_pins = [os.environ.get(_k, "").strip()
                     for _k in ("VCT_ORCHESTRATOR_ROOT", "VCT_INSTALL_ROOT")]
    if (Path(_VCO_BAKED_ORCHESTRATOR_ROOT) / "vco_lib").is_dir() and not any(
        _p and (Path(_p) / "vco_lib").is_dir() for _p in _vco_env_pins
    ):
        os.environ["VCT_ORCHESTRATOR_ROOT"] = _VCO_BAKED_ORCHESTRATOR_ROOT
    _kg_access_dir = (
        (_resolve_orchestrator_root() or Path(__file__).resolve().parent.parent.parent)
        / "claude_mcp_servers" / "scripts"
    )
    # APPEND, not insert(0): nothing else on the path provides `kg_access`, and
    # this directory holds a dozen loose script modules — putting it first
    # would let any of them shadow a same-named import for the whole process.
    # (Same reasoning, same words, as search_knowledge.py's P1-D block.)
    if _kg_access_dir.is_dir() and str(_kg_access_dir) not in sys.path:
        sys.path.append(str(_kg_access_dir))
    # VCO-REWIRE-END: orchestrator-root-resolution
    from kg_access import kg_collections_to_search as _kg_collections_to_search  # type: ignore[import-not-found]
except Exception:
    def _kg_collections_to_search(  # type: ignore[no-redef]
        self_kg: str,
        shared_kg: str = "",
        development: str = "",
        include_dev: bool = False,
    ) -> list[str]:
        out = [self_kg]
        if shared_kg and shared_kg != self_kg:
            out.append(shared_kg)
        return out

# Try to import query logger.
#
# v0.2.81 FN-2: target the SHIPPED `weaviate_mcp.query_logger` package
# module. The pre-fix bare `from query_logger import ...` could never
# resolve on a standard install (no `weaviate_mcp/` dir on sys.path;
# weaviate_mcp is pip-installed editable) → HAS_LOGGER silently False on
# every install → kg-info telemetry lost. The guard is retained because
# telemetry is optional-by-design (a partial install must still answer
# `info`/`connections`); with the package target it passes on every
# healthy install and only trips on a broken one.
try:
    from weaviate_mcp.query_logger import ToolUsageLogger
    HAS_LOGGER = True
except Exception:
    HAS_LOGGER = False

def get_weaviate_client():
    """Get Weaviate client"""
    # v0.2.102 W4-E: no PyPI version lookup on connect. Function-local and
    # guarded like the rest of this file's vco_lib use — the module must
    # stay importable without vco_lib (see the MIRROR note above).
    try:
        from vco_lib.weaviate_helpers import disable_weaviate_client_pypi_check
        disable_weaviate_client_pypi_check()
    except Exception:
        pass
    http_host = WEAVIATE_URL.replace("http://", "").replace("https://", "").split(":")[0]
    http_port = int(WEAVIATE_URL.split(":")[-1]) if ":" in WEAVIATE_URL else 8081
    grpc_host = http_host
    additional_config = None
    try:
        from vco_lib.loopback_address import connect_host
        from vco_lib.weaviate_helpers import direct_grpc_config
        grpc_host = connect_host(http_host, http_port)
        additional_config = direct_grpc_config(http_host)
    except ImportError:
        pass

    return weaviate.connect_to_custom(
        http_host=http_host,
        http_port=http_port,
        http_secure=False,
        grpc_host=grpc_host,
        grpc_port=GRPC_PORT,
        grpc_secure=False,
        additional_config=additional_config,
    )

def _collections_to_search() -> list[str]:
    """Compute KG collections to fan out across.

    Single source of truth: ``kg_access.kg_collections_to_search`` (P1-D
    centralization, 2026-05-08). Self → shared → peers from
    ``VCT_KG_ACCESS_LIST``. Pre-P1-D this CLI hardcoded
    ``ClaudeKnowledgeGraph`` and ignored both shared + access matrix.
    """
    return _kg_collections_to_search(
        self_kg=KG_COLLECTION,
        shared_kg=SHARED_KG_COLLECTION,
        include_dev=False,
    )


def _collection_label(coll_name: str) -> str:
    """Render a short ``[self|shared|peer:Name]`` tag for a collection
    when fan-out covers >1 collection. Empty string when there's only
    one collection (the pre-P1-D cosmetic shape).
    """
    if coll_name == KG_COLLECTION:
        return "[self]"
    if coll_name == SHARED_KG_COLLECTION:
        return "[shared]"
    if coll_name.endswith("_KnowledgeGraph"):
        return f"[peer:{coll_name[:-len('_KnowledgeGraph')]}]"
    return f"[{coll_name}]"


def get_node_info(title: str):
    """Get node info from Weaviate.

    P1-D (2026-05-08): fan out across the access matrix. If the title
    exists in multiple collections (e.g. self + a peer that copied a
    shared concept), all are listed in order: self → shared → peers.
    Pre-P1-D this CLI hardcoded ``ClaudeKnowledgeGraph`` and missed
    nodes in shared / peer KGs entirely.
    """
    start_time = time.time()
    error_msg = None
    client = get_weaviate_client()

    try:
        collections = _collections_to_search()
        hits: list[tuple[str, dict]] = []  # (collection_name, props)

        for coll_name in collections:
            try:
                collection = client.collections.get(coll_name)
                results = collection.query.fetch_objects(
                    filters=Filter.by_property("title").equal(title),
                    limit=1,
                )
            except Exception:
                # Peer collection may not exist (peer never indexed) —
                # skip silently, don't fail the whole CLI.
                continue
            visible = _access_filter(results.objects, coll_name)
            if visible:
                hits.append((coll_name, visible[0].properties))

        if not hits:
            print(f"❌ Node not found: {title}")
            error_msg = "Node not found"
            return None

        # Render each hit; with multi-collection fan-out the user gets
        # the per-collection breakdown they need to disambiguate.
        for idx, (coll_name, props) in enumerate(hits):
            label = _collection_label(coll_name) if len(collections) > 1 else ""
            sep = " " if label else ""
            if idx > 0:
                print()
            print(f"\n📝 {props['title']}{sep}{label}")
            print(f"{'='*60}")
            print(f"Type: {props.get('node_type', 'unknown')}")
            print(f"File: {props.get('file_path', 'unknown')}")
            print(f"Tags: {', '.join(props.get('tags', []))}")
            print(f"Links: {len(props.get('links', []))}")
            if props.get('links'):
                print("  Connections:")
                for link in props['links'][:10]:
                    print(f"    - {link}")
                if len(props['links']) > 10:
                    print(f"    ... and {len(props['links']) - 10} more")
            print(f"Created: {props.get('created_at', 'unknown')}")
            print(f"Updated: {props.get('updated_at', 'unknown')}")
            print(f"\nContent length: {len(props.get('content', ''))} chars")
            print(f"Content preview: {props.get('content', '')[:200]}...")

        print()
        # Back-compat return shape: callers historically got the props
        # dict for the single-collection lookup. With fan-out we
        # return the FIRST hit (self / shared / first peer) so existing
        # callers keep working; multi-collection hits are still
        # rendered to stdout above.
        return hits[0][1]

    except Exception as e:
        error_msg = str(e)
        raise

    finally:
        client.close()

        # Log usage
        if HAS_LOGGER:
            duration_ms = (time.time() - start_time) * 1000
            # v0.2.40 H1: stamp the resolved project name on the
            # tool_usage.jsonl row so per-event metadata matches the
            # KG / code-graph project identifier. Pre-fix the entry's
            # ``project`` field always fell back to the logger's
            # ``"claude-orchestrator"`` default, regardless of which
            # workspace the script ran in. Resolution is best-effort
            # via the canonical helper in ``vco_lib.paths`` — None
            # preserves the historic default downstream.
            try:
                from vco_lib.paths import resolve_project_name as _resolve_project_name
                _project = _resolve_project_name()
            except Exception:
                _project = None
            ToolUsageLogger.log_kg_info(
                node_title=title,
                duration_ms=duration_ms,
                success=error_msg is None,
                error=error_msg,
                project=_project,
            )

def find_connections(title: str):
    """Find nodes connected to this one.

    P1-D (2026-05-08): fan out across self + shared + peer KGs from the
    access matrix. Outbound connections are read from each collection
    where the target node exists; inbound connections (nodes that link
    TO this one) are scanned in every collection.
    """
    client = get_weaviate_client()

    try:
        collections = _collections_to_search()
        # Per-collection target lookup: build a list of (coll_name,
        # outbound_links) pairs for collections where the target exists.
        target_hits: list[tuple[str, list]] = []

        for coll_name in collections:
            try:
                collection = client.collections.get(coll_name)
                results = collection.query.fetch_objects(
                    filters=Filter.by_property("title").equal(title),
                    limit=1,
                )
            except Exception:
                continue
            visible = _access_filter(results.objects, coll_name)
            if visible:
                outbound = visible[0].properties.get('links', []) or []
                target_hits.append((coll_name, list(outbound)))

        if not target_hits:
            print(f"❌ Node not found: {title}")
            return

        # Find connected nodes
        print(f"\n🔗 Connections for: {title}")
        print(f"{'='*60}\n")

        # Outbound: render once per collection that has the node, with
        # a [self|shared|peer:X] label when fan-out is >1.
        multi = len(collections) > 1
        all_outbound_count = 0
        for coll_name, outbound in target_hits:
            label = f" {_collection_label(coll_name)}" if multi else ""
            print(f"OUTBOUND ({len(outbound)}){label}:")
            for link in outbound:
                print(f"  → {link}")
            all_outbound_count += len(outbound)
            print()
        target_links = [link for _, links in target_hits for link in links]

        # Find inbound links (nodes that link to this one) — scan every
        # collection in the access matrix. Pre-P1-D this scanned only
        # ClaudeKnowledgeGraph, missing peer-project inbound references.
        # v0.2.46 V46-D: previously capped at limit=200 (silently missed
        # links from nodes 201+ in any one collection). Now cursor-
        # paginates per collection so every linking node is inspected,
        # and emits a per-collection truncation signal in the rare case
        # the per-collection hard ceiling (10000) is exceeded.
        inbound: list[tuple[str, str]] = []  # (collection, source_title)
        seen_keys: set[tuple[str, str]] = set()  # (collection, source_node_id)
        truncated_collections: list[str] = []
        PAGE_SIZE = 500
        # Defense-in-depth cap: if a collection has > 10000 objects we
        # stop scanning that one and flag truncation; for an inbound-link
        # scan, 10000 is already comically large and the user should know.
        MAX_OBJECTS_PER_COLLECTION = 10000

        for coll_name in collections:
            try:
                collection = client.collections.get(coll_name)
            except Exception:
                continue

            scanned = 0
            cursor = None
            hit_cap = False
            while True:
                try:
                    if cursor is not None:
                        page = collection.query.fetch_objects(limit=PAGE_SIZE, after=cursor)
                    else:
                        page = collection.query.fetch_objects(limit=PAGE_SIZE)
                except Exception:
                    break
                if not page.objects:
                    break
                for obj in _access_filter(page.objects, coll_name):
                    if title in (obj.properties.get('links', []) or []):
                        source_id = obj.properties.get('source_node_id')
                        key = (coll_name, source_id)
                        # Dedupe per-collection by source_node_id (chunked
                        # nodes share an id across chunks).
                        if key not in seen_keys:
                            inbound.append((coll_name, obj.properties.get('title', '')))
                            seen_keys.add(key)
                scanned += len(page.objects)
                if scanned >= MAX_OBJECTS_PER_COLLECTION:
                    hit_cap = True
                    break
                if len(page.objects) < PAGE_SIZE:
                    break
                cursor = page.objects[-1].uuid

            if hit_cap:
                truncated_collections.append(coll_name)

        print(f"INBOUND ({len(inbound)}):")
        for coll_name, link_title in inbound:
            label = f" {_collection_label(coll_name)}" if multi else ""
            print(f"  ← {link_title}{label}")

        if truncated_collections:
            print()
            print(
                f"⚠️  Inbound-link scan capped at {MAX_OBJECTS_PER_COLLECTION} "
                f"objects in: {', '.join(truncated_collections)}."
            )
            print("   Some inbound references may be missing from the list above.")

        # Show exploration hint
        total_connections = len(target_links) + len(inbound)
        if total_connections > 0:
            print(f"\n💡 Tip: Found {total_connections} connections.")
            print("   Use 'kg-info info \"<title>\"' to explore any connected node")
            if total_connections > 5:
                print("   Consider asking: \"Which of these connections are most relevant for [your task]?\"")
        print()

    finally:
        client.close()

if __name__ == "__main__":
    # v0.2.105: console-safe output on a Windows cp1252/OEM reader - the ONE
    # home is vco_lib.console_text.
    from vco_lib.console_text import harden_stdio
    harden_stdio()
    if len(sys.argv) < 3:
        print("Usage:")
        print("  get_node_info.py info <title>")
        print("  get_node_info.py connections <title>")
        sys.exit(1)

    command = sys.argv[1]
    title = sys.argv[2]

    if command == "info":
        get_node_info(title)
    elif command == "connections":
        find_connections(title)
