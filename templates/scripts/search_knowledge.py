#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Search knowledge graph via Weaviate

Quick semantic search without loading files into context.
Handles chunked nodes automatically - reassembles all chunks from same source.
"""

import sys
import os
import re
import weaviate
import time
from pathlib import Path
from typing import Dict, Any
from datetime import datetime, timedelta, timezone
from weaviate.classes.query import Filter

# ── MIRROR (category C) — must match `vco_lib/weaviate_helpers.py::
#    weaviate_url_default`, which is the SHARED HOME for this resolution.
#    Precedence: WEAVIATE_URL > WEAVIATE_PORT > the canonical port; an
#    empty/whitespace-only value at either level is UNSET, not a literal.
#
# Why a mirror and not a call: this is a MODULE-LEVEL constant evaluated
# BEFORE this file's `vco_lib` bootstrap (the sys.path insert + import live
# in `_get_embedding_service` far below), and every `vco_lib` use in this
# file is function-local and soft — see the guarded import in
# `_resolve_kg_collections` below, which exists so the module stays
# importable where vco_lib is not on the path.
#
# `tests/test_v0296_weaviate_url_port_precedence.py::TestShippedMirrorParity`
# EXECUTES these lines against the shared home on every case, so the two
# cannot drift.
_WEAVIATE_URL_ENV = (os.getenv("WEAVIATE_URL") or "").strip()
_WEAVIATE_PORT_ENV = (os.getenv("WEAVIATE_PORT") or "").strip()
WEAVIATE_URL = _WEAVIATE_URL_ENV or f"http://127.0.0.1:{_WEAVIATE_PORT_ENV or 8081}"
# v0.2.18: EMBEDDING_MODEL / the local model server URL are resolved by
# EmbeddingService at search time (see `_get_or_create_embedding_service`
# below). v0.2.102 W6-B2: this script's own model-server URL fed only the
# legacy direct-Ollama query leg, removed with it (owner ruling 2026-10-10 —
# no other embedding model).
GRPC_PORT = int(os.getenv("GRPC_PORT", "50052"))

# v0.2.21 Step 18 (caller migration): resolve KG collection names via the
# launcher's vct-hub. Falls back to env vars when the hub is unreachable
# (launcher not running, stale token, project not registered). The
# resolver emits its own rate-limited warning on the fall-through path
# (Step 17), so this caller doesn't need to log anything extra.
def _resolve_kg_collections() -> tuple[str, str]:
    """Return (kg_collection, shared_kg_collection) via hub, env-fallback.

    v0.2.47 RL-6c follow-up: when ``VCT_DISABLE_HUB_RESOLVER=1`` is set,
    short-circuit to env-only resolution so test fixtures get their
    injected env vars instead of whatever the live vct-hub reports. The
    env var is set once per test session via ``tests/conftest.py``;
    production runs leave it unset and keep the hub-first semantics.
    Mirrors the matching guard in
    ``claude_mcp_servers/weaviate_mcp/server.py::_try_resolve_project_config``.
    """
    if os.environ.get("VCT_DISABLE_HUB_RESOLVER"):
        return (
            os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            os.getenv("SHARED_KG_COLLECTION", ""),
        )
    try:
        # Local import keeps the module importable in contexts where
        # vco_lib isn't on the path (e.g. minimal CI installs); the
        # except below still degrades to env.
        from vco_lib.project_config import resolve
        cfg = resolve(Path(__file__).resolve().parent.parent.parent)
        return (
            cfg.kg_collection or os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            cfg.shared_kg_collection or os.getenv("SHARED_KG_COLLECTION", ""),
        )
    except Exception:
        # Resolver unavailable, unreachable, or project not registered →
        # env-fallback preserves pre-v0.2.21 behaviour.
        return (
            os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            os.getenv("SHARED_KG_COLLECTION", ""),
        )


KG_COLLECTION, SHARED_KG_COLLECTION = _resolve_kg_collections()


def _access_filter(objects, coll_name: str) -> list:
    """v0.2.102 W4-G: per-node ``cross_project_access`` on every read here.

    Rows from a collection other than this project's own (shared / peer /
    an explicit ``--project`` / ``--collection`` target) that the launcher's
    per-node editor restricted to other projects are dropped. ONE home:
    ``vco_lib.kg_node_access`` (the same verdict the MCP fan-out and the hook
    router apply). Deliberately unguarded: a vco_lib that cannot be imported
    is a broken install and must fail loudly, never fall back to returning
    restricted rows.
    """
    from vco_lib.kg_node_access import filter_cli_rows

    return filter_cli_rows(
        objects,
        coll_name=coll_name,
        self_collection=KG_COLLECTION,
        project_root=Path(__file__).resolve().parent.parent.parent,
    )
DUAL_EMBEDDING_ENABLED = os.getenv("DUAL_EMBEDDING_ENABLED", "true").lower() == "true"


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

# Query token limit (same as embedding limit).
#
# v0.2.92 (WP-E): this used to be a flat constant, independent of which
# embedding model was actually resolved (see `_ACTIVE_EMBEDDING_MODEL`
# below) — a qwen3 install and a jina/CPU-tier install got the SAME cap
# even though their real budgets differ by up to 5x. `_max_query_tokens()`
# now resolves the cap from the query-budget SSOT
# (`claude_mcp_servers.rl_client.query_chunking.model_max_tokens`, which
# itself reads `chunking.py`'s `MODEL_TOKEN_LIMITS` — the same SSOT
# `query_code_graph.py` and `code_truncation.py` use) and falls back to
# this constant only when the SSOT can't resolve a model (partial
# install without the orchestrator venv on the path).
MAX_QUERY_TOKENS = 2500

# Standalone-only default for the chars-per-token ratio. MUST MATCH
# `claude_mcp_servers/weaviate_mcp/chunking.py::CHARS_PER_TOKEN_TEXT`, which is
# the ONE home; this is only reached when that module is not importable (a
# free-tier / partial install running this script without the orchestrator
# packages). See `_chars_per_token()` below.
CHARS_PER_TOKEN_FALLBACK = 4

def _max_query_tokens() -> int:
    """Resolve the query-token cap for the currently-active text model.

    Falls back to the flat ``MAX_QUERY_TOKENS`` default when the SSOT
    resolver isn't importable (e.g. this script running standalone on a
    free-tier install without the orchestrator venv) — never raises.
    """
    try:
        from claude_mcp_servers.rl_client.query_chunking import model_max_tokens
        resolved = model_max_tokens(_ACTIVE_EMBEDDING_MODEL)
        if resolved:
            return int(resolved)
    except Exception:
        pass
    return MAX_QUERY_TOKENS

# Import shared tier helpers from the MCP server (single source of truth).
# PR-2 portability (2026-05-06): the orchestrator clone is resolved via
# $VCT_ORCHESTRATOR_ROOT (set in .claude/env) with an in-tree fallback.
# The graceful try/except is retained because this script can run on a
# CPU-only host without the venv — in that case --detail is silently
# ignored. Pure utility import (no service runtime); see PR-2 design notes.
try:
    # weaviate_mcp is pip-installed as an editable package by install.py
    # (A1, v0.2.38) — no sys.path manipulation needed for the package itself.
    # The scripts/ subdir (kg_access.py) is added below via the P1-D block.
    from weaviate_mcp.server import (
        _get_result_verbosity_by_score,
        _format_result_by_tier,
        _load_node_formats,
        resolve_tier_thresholds,
        count_discarded,
    )
    HAS_TIER_HELPERS = True
except Exception:
    HAS_TIER_HELPERS = False

# P1-D (2026-05-08): centralized access-matrix helper. Falls back to a
# self-only inline implementation if the helper isn't on sys.path
# (e.g. user hand-edited their venv). The fallback yields the
# pre-P1-D behaviour: just self [+ shared].
#
# v0.2.92: put the helper's directory on sys.path. `kg_access` lives at
# `<orchestrator>/claude_mcp_servers/scripts/kg_access.py`; the editable
# install of `weaviate_mcp` only puts `<orchestrator>/claude_mcp_servers` on
# the path, so a bare `import kg_access` could never resolve from an installed
# project — the except-branch fired on EVERY install and the launcher's
# per-project KG access matrix (`VCT_KG_ACCESS_LIST`, granted through the
# Identity tab) was silently ignored by this CLI. `kg_access`'s own docstring
# already specifies this resolution ("Resolution requires $VCT_ORCHESTRATOR_ROOT
# (set in .claude/env)"); it just was not implemented on the consumer side.
# The try/except is RETAINED: the helper is genuinely optional for a
# project installed without the orchestrator clone reachable.
#
# The root ladder itself is `_resolve_orchestrator_root()` above — the ONE
# shape across templates/scripts/*.py. Taking it here adds the
# `$VCT_INSTALL_ROOT` rung (some launcher spawns set only that alias) and
# validates the env value instead of trusting it.
try:
    _kg_access_dir = (
        (_resolve_orchestrator_root() or Path(__file__).resolve().parent.parent.parent)
        / "claude_mcp_servers" / "scripts"
    )
    # APPEND, not insert(0): nothing else on the path provides `kg_access`, and
    # this directory holds a dozen loose script modules — putting it first
    # would let any of them shadow a same-named import for the whole process.
    if _kg_access_dir.is_dir() and str(_kg_access_dir) not in sys.path:
        sys.path.append(str(_kg_access_dir))
except Exception:
    pass

try:
    from kg_access import (  # type: ignore[import-not-found]
        kg_collections_to_search as _kg_collections_to_search,
        sanitize_collection_prefix as _sanitize_kg_prefix,
    )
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

    _sanitize_kg_prefix = None  # type: ignore[assignment]


# ─── v0.2.92: explicit search scope (`--project` / `--collection` /
# `--shared-only` / `--no-shared`) ──────────────────────────────────────
#
# The requirement is "search both the shared and the project's KG by default,
# UNLESS optionally specified". The default half was already correct; the
# optional half did not exist — `kg-search`'s whole flag surface was
# `--limit/--type/--tags/--content/--files-only/--detail/--days`, with no way
# to name a project or a collection. `code-graph-query` already had
# `--project/-p` and `--collection/-c`, so this reuses that vocabulary rather
# than inventing a third convention.

_KG_SUFFIX = "_KnowledgeGraph"
#: A Weaviate class name usable verbatim (letter, then word chars).
_CLASS_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


class ScopeError(ValueError):
    """An impossible / contradictory combination of scope flags."""


def _project_to_kg_collection(name: str) -> str:
    """Map a project NAME to its canonical ``<Prefix>_KnowledgeGraph`` class.

    Uses the underscore-DROPPING KG sanitizer (`kg_access`, which delegates to
    `vco_lib.codegraph_naming.sanitize_for_weaviate_class`) — the same rule the
    WRITER names KG collections with. It is deliberately NOT the code-graph
    rule: KG names drop underscores (`Acme_Tools` → `AcmeTools`) while
    code-graph class names preserve them (`Acme_Tools` → `Acme_Tools`).
    Mixing the two is the defect family that mislabelled live collections as
    orphans, so this never guesses: when the sanitizer is unavailable, an
    already-canonical name is accepted verbatim and anything else is refused
    with a pointer to `--collection`.
    """
    name = (name or "").strip()
    if not name:
        raise ScopeError("--project needs a non-empty project name")
    if name.endswith(_KG_SUFFIX):
        # Tolerate a full collection name — users copy/paste it from the logs.
        return name
    if _sanitize_kg_prefix is not None:
        return f"{_sanitize_kg_prefix(name)}{_KG_SUFFIX}"
    if _CLASS_TOKEN_RE.match(name):
        return f"{name}{_KG_SUFFIX}"
    raise ScopeError(
        f"cannot derive a collection name for --project {name!r} on this "
        "install (the kg_access sanitizer is not importable and the name is "
        "not already a valid class prefix). Pass the collection explicitly: "
        f"--collection <Prefix>{_KG_SUFFIX}"
    )


def resolve_kg_scope(
    projects=None,
    collections=None,
    shared_only: bool = False,
    no_shared: bool = False,
    self_kg: str = "",
    shared_kg: str = "",
    include_peers: bool = True,
) -> list:
    """Return the ordered, de-duplicated list of KG collections to query.

    Pure function (env is read only through ``_kg_collections_to_search``'s
    access-matrix lookup) so the flag semantics are unit-testable without
    Weaviate. Raises :class:`ScopeError` on a contradictory combination —
    silently picking a winner is how a user ends up searching something other
    than what they asked for.

    Defaults (no flags): self + shared + access-matrix peers — unchanged.
    ``--project`` selects explicitly and therefore SUPPRESSES the implicit
    peer fan-out; ``--collection`` bypasses resolution entirely.
    """
    projects = [p for p in (projects or []) if p and p.strip()]
    collections = [c for c in (collections or []) if c and c.strip()]

    if collections and (projects or shared_only or no_shared):
        raise ScopeError(
            "--collection names the collections to search outright; it cannot "
            "be combined with --project / --shared-only / --no-shared"
        )
    if shared_only and no_shared:
        raise ScopeError("--shared-only and --no-shared are contradictory")
    if shared_only and projects:
        raise ScopeError(
            "--shared-only searches only the shared KG; drop it or drop --project"
        )

    if collections:
        return list(dict.fromkeys(c.strip() for c in collections))

    if shared_only:
        if not shared_kg:
            raise ScopeError(
                "--shared-only requested but no shared KG is configured "
                "(SHARED_KG_COLLECTION is unset for this project)"
            )
        return [shared_kg]

    effective_shared = "" if no_shared else shared_kg

    if projects:
        out = [_project_to_kg_collection(p) for p in projects]
        if effective_shared and effective_shared not in out:
            out.append(effective_shared)
        return list(dict.fromkeys(out))

    if not include_peers:
        out = [self_kg] if self_kg else []
        if effective_shared and effective_shared not in out:
            out.append(effective_shared)
        return out

    return _kg_collections_to_search(
        self_kg=self_kg,
        shared_kg=effective_shared,
        include_dev=False,
    )

# v0.2.18: EmbeddingService is the single source of truth for which
# named-vector slot to target on queries (and which model to embed
# with). Import is graceful — if vco_lib isn't on sys.path (rare; user
# pip-installed an older venv), the legacy `get_embedding()` /
# `target_vector = "ollama_embed"` path still works.
try:
    # v0.2.92: the third copy of the orchestrator-root ladder in this file.
    # Routed through the shared resolver; when it cannot answer, insert
    # NOTHING rather than a directory that has already been shown not to
    # contain `vco_lib/` (the pre-fix arm inserted the user project root).
    _vco_lib_parent = _resolve_orchestrator_root()
    if _vco_lib_parent is not None and str(_vco_lib_parent) not in sys.path:
        sys.path.insert(0, str(_vco_lib_parent))
    from vco_lib.embedding_service import (
        EmbeddingService,
        NoEmbeddingBackendError,
    )
    HAS_EMBEDDING_SERVICE = True
except Exception:
    HAS_EMBEDDING_SERVICE = False
    EmbeddingService = None  # type: ignore[assignment]
    NoEmbeddingBackendError = Exception  # type: ignore[assignment]


# Try to import query logger.
#
# v0.2.81 FN-2: the target is the SHIPPED `weaviate_mcp.query_logger`
# package module — the pre-fix bare `from query_logger import ...` could
# NEVER resolve on a standard install (no `weaviate_mcp/` dir is on
# sys.path here; weaviate_mcp is pip-installed as an editable package), so
# HAS_LOGGER was silently False on EVERY install → total telemetry loss
# for the kg-search CLI + every pre-tool-use hook that shells it. The
# guard is RETAINED because telemetry is optional-by-design at the CLI
# level (a partial / free-tier install without the orchestrator venv
# still needs search to work; a missing logger must degrade the jsonl
# row, never crash the user-facing search). With the package target the
# guard now passes on every HEALTHY install and only trips on a genuinely
# broken one.
try:
    from weaviate_mcp.query_logger import ToolUsageLogger
    HAS_LOGGER = True
except Exception:
    HAS_LOGGER = False


# V52-J (v0.2.52): close the Path D-1 silent hole — search_knowledge()
# historically did its own Weaviate fan-out + dedup + print and never
# wrote a retrieval-event row, so every pre-tool-use hook + every direct
# `kg-search` CLI call produced zero rl_events. Route the candidates
# through the canonical pipeline so we get (a) the same v3 telemetry
# emit every other entry point produces, (b) RL rerank for Pro/MAO tier
# users (free tier passes through unchanged — see search_pipeline._
# resolve_rl_enabled). Import is soft: the pipeline lives in the
# orchestrator's claude_mcp_servers package which may not be on
# PYTHONPATH for projects installed without the orchestrator venv
# active. Free-tier installs hit the except branch and degrade to the
# pre-v0.2.52 silent path — no telemetry, no rerank, but the CLI still
# works.
try:
    from claude_mcp_servers.rl_client.search_pipeline import (  # type: ignore[import-not-found]
        RerankRequest,
        rerank_and_emit,
    )
    HAS_RL_PIPELINE = True
except Exception:
    HAS_RL_PIPELINE = False
    RerankRequest = None  # type: ignore[assignment,misc]
    rerank_and_emit = None  # type: ignore[assignment]

# Embedding metadata for the v3 retrieval-event payload. Mirrors the
# resolution `weaviate_mcp.server` does internally. Soft-import so a
# free-tier install without the orchestrator venv still runs the CLI
# (the values fall back to env vars / sane defaults).
try:
    from weaviate_mcp.server import (  # type: ignore[import-not-found]
        _embedding_dim_for as _embedding_dim_for_imported,
        EMBEDDING_SOURCE as _IMPORTED_EMBEDDING_SOURCE,
        EMBEDDING_MODEL as _IMPORTED_EMBEDDING_MODEL,
    )
    _ACTIVE_EMBEDDING_SOURCE = _IMPORTED_EMBEDDING_SOURCE
    _ACTIVE_EMBEDDING_MODEL = _IMPORTED_EMBEDDING_MODEL
    _embedding_dim_for = _embedding_dim_for_imported
except Exception:
    # Free-tier / partial-install fallback. _embedding_dim_for becomes
    # a tiny inline that mirrors the canonical mapping in server.py —
    # enough to surface a non-zero dim in the (rare) case the pipeline
    # ever gets reached without the orchestrator import.
    _ACTIVE_EMBEDDING_SOURCE = os.getenv("EMBEDDING_SOURCE", "ollama")
    _ACTIVE_EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "qwen3-embedding:0.6b")

    def _embedding_dim_for(model: str) -> int:  # type: ignore[no-redef]
        m = (model or "").lower()
        if "qwen3" in m or "arctic" in m:
            return 1024
        if "codesage" in m:
            return 2048
        if "openai" in m or "text-embedding" in m:
            return 1536
        return 1024

# v0.2.100 F1: the ONE dual-RL-log resolve+enrich home (shared with the MCP
# tools and rl_kg_search.py) and its RerankRequest field mapping. Soft-import
# on the same terms as the pipeline above: without the orchestrator venv the
# CLI still searches, it just emits no telemetry.
try:
    from weaviate_mcp.server import (  # type: ignore[import-not-found]
        resolve_and_enrich_dual as _resolve_and_enrich_dual,
    )
    from claude_mcp_servers.rl_client.search_pipeline import (  # type: ignore[import-not-found]
        dual_log_request_fields as _dual_log_request_fields,
    )
except Exception:
    _resolve_and_enrich_dual = None  # type: ignore[assignment]
    _dual_log_request_fields = None  # type: ignore[assignment]


def get_weaviate_client():
    """Get Weaviate client.

    v0.2.102 W4-E: connects through the ONE shared factory
    (``vco_lib.weaviate_helpers.connect_v4``) when available — it disables
    the weaviate-client PyPI version lookup (a GET to pypi.org on every
    connect this script otherwise made). The hand-rolled call below is the
    documented standalone fallback for a vco_lib-less half-install and MUST
    match the factory's parameters (scheme-derived http_secure, GRPC_PORT;
    not its proxy rule for gRPC, which needs vco_lib).
    """
    try:
        from vco_lib.weaviate_helpers import connect_v4

    except ImportError:
        pass
    else:
        return connect_v4(WEAVIATE_URL, grpc_port=GRPC_PORT, http_secure=False)
    http_host = WEAVIATE_URL.replace("http://", "").replace("https://", "").split(":")[0]
    http_port = int(WEAVIATE_URL.split(":")[-1]) if ":" in WEAVIATE_URL else 8081

    return weaviate.connect_to_custom(
        http_host=http_host,
        http_port=http_port,
        http_secure=False,
        grpc_host=http_host,
        grpc_port=GRPC_PORT,
        grpc_secure=False
    )


# Module-level cache so successive search_knowledge() calls share one
# EmbeddingService instance (and its HTTP session). Initialised lazily
# on first use; reset to None on construction failure so retries don't
# poison subsequent calls. The CLI is one-shot per process so this is
# basically a singleton; the cache exists for tests + the orchestrator
# venv re-entry case.
_cached_embedding_service: "EmbeddingService | None" = None
#: Why the service could not be built (quoted by the loud outage error).
_embedding_construction_error: str = ""


def _get_or_create_embedding_service():
    """Return the active EmbeddingService, or None if unavailable.

    Used by `get_embedding()` to embed the query before `near_vector`.
    v0.2.102 W6-B2: None is a LOUD error at query time (no legacy
    Ollama-direct path — owner ruling 2026-10-10).
    """
    global _cached_embedding_service
    if _cached_embedding_service is not None:
        return _cached_embedding_service
    if not HAS_EMBEDDING_SERVICE:
        return None
    try:
        _cached_embedding_service = EmbeddingService.for_project()
        return _cached_embedding_service
    except NoEmbeddingBackendError as e:
        # The failure JSONL + .md hint were already written by
        # NoEmbeddingBackendError; get_embedding() raises the loud error.
        global _embedding_construction_error
        _embedding_construction_error = str(e)
        print(f"⚠️  EmbeddingService not available: {e}", file=sys.stderr)
        return None
    except Exception as e:
        _embedding_construction_error = str(e)
        print(f"⚠️  EmbeddingService construction failed: {e}", file=sys.stderr)
        return None


#: v0.2.100 F1: cap on the dual-RL-log secondary query embed on this CLI path
#: (it also runs under hooks). Past it the twin is skipped and the skip is
#: recorded in the RL telemetry loss ledger; the primary event is unaffected.
_CLI_DUAL_EMBED_BUDGET_S = 1.0


def _kg_search_unavailable(construction_error: str = ""):
    """The loud error for a KG query that cannot be embedded with the KG's
    model (owner ruling 2026-10-10 — never another embedding model). Built by
    ``vco_lib.embed_outage`` when importable; a vco_lib-less run is a BROKEN
    install and says so."""
    try:
        from vco_lib.embed_outage import query_unavailable
    except Exception as exc:  # noqa: BLE001
        return RuntimeError(
            "KG search unavailable: vco_lib is not importable — a broken install "
            f"({exc}); re-run `python install.py --update`. The KG is never queried "
            "with a different embedding model.")
    return query_unavailable("kg", None, construction_error=construction_error)


def _get_target_vector_slot() -> str:
    """Return the named-vector slot to query for the active model.

    v0.2.94: the slot READ itself is the shared
    ``vco_lib.kg_vector_slot.slot_for_service`` — one home with kg-sync's
    writer, the MCP write path and the duplicate scanner.

    v0.2.102 W6-B2: no ``"ollama_embed"`` default when the service is
    unavailable — that slot holds another model's vectors on every current
    install, so a query aimed at it searched noise. Raises the loud error.
    """
    svc = _get_or_create_embedding_service()
    if svc is None:
        raise _kg_search_unavailable(_embedding_construction_error)
    from vco_lib.kg_vector_slot import slot_for_service

    return slot_for_service(svc, "ollama_embed")


def get_embedding(text: str) -> list:
    """Embed the CLI's retrieval QUERY with the KG's model.

    v0.2.101: routes through ``embed_text_query`` (the active model's
    query-side instruction). v0.2.102 W6-B2 (owner ruling 2026-10-10): through
    the ONE query-embed entry ``vco_lib.embed_outage.embed_query_or_raise`` —
    transient retry, then the LOUD error; the pre-v0.2.102 direct-Ollama leg
    (``EMBEDDING_MODEL`` against the legacy ``ollama_embed`` slot) is gone.
    """
    svc = _get_or_create_embedding_service()
    if svc is None:
        raise _kg_search_unavailable(_embedding_construction_error)
    from vco_lib.embed_outage import embed_query_or_raise

    return embed_query_or_raise("kg", svc, text)


class _CollectionQueries:
    """Per-collection query vectors for one search (v0.2.102 W6-I).

    Each KG collection is searched with the model it is RECORDED as complete
    in (``vco_lib.kg_embed_model``). In the steady state that is the
    service's own model, and the vector is :func:`get_embedding`'s (embedded
    once, lazily) with :func:`_get_target_vector_slot`'s slot — exactly the
    pre-W6-I path. A collection still recorded in another model (a selected
    model whose slot is not complete yet) gets ITS model's query vector, one
    embed per distinct model, through the same loud query-embed entry."""

    def __init__(self, query: str) -> None:
        self.query = query
        self._memo: dict = {}

    @staticmethod
    def _recorded(coll_name: str) -> str:
        from vco_lib.kg_embed_model import recorded_query_model

        return recorded_query_model(coll_name)

    def vector(self, coll_name: str):
        """``(vector, slot)``; slot ``""`` = the service's own (resolved by
        the caller only where it targets a slot)."""
        model = self._recorded(coll_name)
        if not model:
            if "" not in self._memo:
                self._memo[""] = get_embedding(self.query)
            return self._memo[""], ""
        svc = _get_or_create_embedding_service()
        if svc is None:
            raise _kg_search_unavailable(_embedding_construction_error)
        from vco_lib.embed_outage import embed_query_or_raise
        from vco_lib.kg_embed_model import sibling_text_service

        qs = sibling_text_service(svc, model)
        if model not in self._memo:
            self._memo[model] = embed_query_or_raise("kg", qs, self.query)
        return self._memo[model], qs.text_vector_slot

    def model(self, coll_name: str) -> str:
        return self._recorded(coll_name) or _ACTIVE_EMBEDDING_MODEL


def _chars_per_token() -> int:
    """The chars-per-token heuristic, read from its ONE home.

    v0.2.92 (register #50): the value is
    ``claude_mcp_servers.weaviate_mcp.chunking.CHARS_PER_TOKEN_TEXT``. Four
    sites in this file carried a bare ``4`` — ``count_tokens`` plus the three
    truncation slices — so a change to the ratio would have moved the "is this
    query too long?" decision without moving the trim that answers it.

    Read lazily and soft-failed, exactly like ``_max_query_tokens()`` above
    and for the same reason: this script SHIPS into every project's
    ``.claude/scripts/`` and its wrapper only guarantees ``import weaviate``
    (``templates/scripts/kg-search``), not the orchestrator packages. The
    fallback is the single documented default for the
    standalone/partial-install case — a class-C mirror of ONE number, not a
    second policy — and it is the same value the home declares, so a divergence
    can only be introduced deliberately.
    """
    try:
        from claude_mcp_servers.weaviate_mcp.chunking import CHARS_PER_TOKEN_TEXT
        return int(CHARS_PER_TOKEN_TEXT)
    except Exception:
        return CHARS_PER_TOKEN_FALLBACK


def count_tokens(text: str) -> int:
    """Simple token counting (approximate)"""
    return len(text) // _chars_per_token()


def reassemble_chunks(collection, source_node_id: str) -> Dict[str, Any]:
    """
    Fetch all chunks for a source node and reassemble

    Args:
        collection: Collection to query
        source_node_id: ID linking all chunks from same node

    Returns:
        Dictionary with reassembled content and metadata
    """
    # Fetch all chunks with this source_node_id
    where_filter = Filter.by_property("source_node_id").equal(source_node_id)
    chunks = collection.query.fetch_objects(
        filters=where_filter,
        limit=100  # Generous limit for large chunked docs
    )

    if not chunks.objects:
        return None

    # Sort by chunk_num
    sorted_chunks = sorted(chunks.objects, key=lambda obj: obj.properties.get('chunk_num', 1))

    # Reassemble content
    full_content = "\n\n".join(obj.properties['content'] for obj in sorted_chunks)

    # Get metadata from first chunk (shared across all)
    first = sorted_chunks[0].properties

    return {
        'title': first['title'],
        'content': full_content,
        'file_path': first['file_path'],
        'node_type': first['node_type'],
        'tags': first['tags'],
        'links': first['links'],
        'created_at': first['created_at'],
        'updated_at': first['updated_at'],
        'total_chunks': first.get('total_chunks', 1),
        'source_node_id': source_node_id
    }


def search_knowledge(
    query: str,
    limit: int = 5,
    node_type: str = None,
    tags: list = None,
    show_content: bool = False,
    files_only: bool = False,
    detail: str = "auto",
    collections: list = None,
):
    """
    Search knowledge graph using semantic search.

    Automatically handles chunked nodes - returns unique nodes only (not duplicate chunks).
    Truncates queries exceeding MAX_QUERY_TOKENS.

    Args:
        collections: Explicit collection list (from :func:`resolve_kg_scope`).
            ``None`` keeps the default fan-out: self + shared + access-matrix
            peers.
        detail: Verbosity tier per result. "auto" (default) picks per-result tier
            from the relevance score using the same 5-tier system as hybrid_search
            ("discard" / "summary" / "single_chunk" / "three_chunks" / "full").
            Explicit overrides: "titles", "summary", "descriptions", "full".
            Uses the shared `_format_result_by_tier` helper from weaviate-mcp/server.py.
        files_only: Compatibility shim — equivalent to `detail="titles"` (file path only).
        show_content: Compatibility shim — equivalent to `detail="full"` (300-char preview).
    """
    # Map legacy flags onto the new detail tiers (CLI back-compat).
    if files_only:
        detail = "titles"
    elif show_content and detail == "auto":
        detail = "full"
    start_time = time.time()
    result_count = 0
    error_msg = None

    # Truncate query if too long. v0.2.92 (WP-E): both the cap AND the
    # truncation itself are now token-aware — the cap comes from the
    # SSOT (`_max_query_tokens()`, model-derived, not a flat constant),
    # and the truncated text is the SHARED chunker's first chunk (reuses
    # `query_chunking.chunk_query`, the same oversized-query machinery
    # the KG hook path and `query_code_graph.py` use) rather than a raw
    # `text[:n*4]` character slice that could cut mid-token/mid-word.
    query_tokens = count_tokens(query)
    max_query_tokens = _max_query_tokens()
    if query_tokens > max_query_tokens:
        try:
            from claude_mcp_servers.rl_client.query_chunking import chunk_query
            chunks = chunk_query(query, _ACTIVE_EMBEDDING_MODEL)
            query = chunks[0] if chunks else query[
                : max_query_tokens * _chars_per_token()
            ]
        except Exception:
            # Roughly trim to max tokens — last-resort fallback when the
            # shared chunker itself is unavailable. The ratio still comes
            # from `_chars_per_token()`, so this trim and `count_tokens`'
            # estimate above cannot disagree about what a token costs.
            query = query[: max_query_tokens * _chars_per_token()]
        print(f"⚠️  Query truncated from {query_tokens} to {max_query_tokens} tokens", file=sys.stderr)

    client = get_weaviate_client()

    try:
        # Get embedding for query — per collection (W6-I). The project KG's
        # (vector, slot, model) is the triple the RL log records.
        _queries = _CollectionQueries(query)
        query_vector, _query_slot = _queries.vector(KG_COLLECTION)
        _query_model = _queries.model(KG_COLLECTION)

        # Build filters
        filters = []
        filter_dict = {}
        if node_type:
            filters.append(Filter.by_property("node_type").equal(node_type))
            filter_dict["node_type"] = node_type
        if tags:
            for tag in tags:
                filters.append(Filter.by_property("tags").contains_any([tag]))
            filter_dict["tags"] = tags

        # Combine filters
        weaviate_filter = None
        if filters:
            weaviate_filter = filters[0]
            for f in filters[1:]:
                weaviate_filter = weaviate_filter & f

        # P1-D (2026-05-08): determine which collections to query, honouring
        # the launcher's access matrix (VCT_KG_ACCESS_LIST). Pre-P1-D this
        # was just self [+ shared]; now it's self + shared + every peer the
        # access matrix has granted. The helper handles dedupe, empty/missing
        # env vars, and self/shared collisions defensively. include_dev=False
        # because this CLI doesn't currently render development-collection
        # results (mirrors the semantic_graph_search MCP semantics).
        #
        # v0.2.92: an explicit `collections` list (from the new --project /
        # --collection / --shared-only / --no-shared flags) overrides the
        # default fan-out. Passing None keeps the pre-v0.2.92 behaviour
        # byte-for-byte.
        collections_to_query = (
            list(collections)
            if collections
            else _kg_collections_to_search(
                self_kg=KG_COLLECTION,
                shared_kg=SHARED_KG_COLLECTION,
                include_dev=False,
            )
        )

        fetch_limit = limit * 3

        # Query all collections and merge results
        all_results = []
        for coll_name in collections_to_query:
            # Outside the per-collection try: a query that cannot be embedded
            # with this collection's model is LOUD, never "collection missing".
            _coll_vector, _coll_slot = _queries.vector(coll_name)
            try:
                collection = client.collections.get(coll_name)

                nv_kwargs = dict(
                    near_vector=_coll_vector,
                    limit=fetch_limit,
                    return_metadata=['distance'],
                )
                if weaviate_filter:
                    nv_kwargs["filters"] = weaviate_filter
                # v0.2.18: target the slot matching the text model
                # (qwen3_embed / openai_text_embed / arctic2_embed / ...).
                # Pre-v0.2.18 hardcoded "ollama_embed" which only worked for
                # the legacy snowflake-arctic-embed2 install. v0.2.102 W6-I:
                # the slot THIS collection is recorded as complete in.
                if DUAL_EMBEDDING_ENABLED:
                    nv_kwargs["target_vector"] = _coll_slot or _get_target_vector_slot()
                response = collection.query.near_vector(**nv_kwargs)
            except Exception:
                # Collection might not exist, skip silently
                continue

            # Add collection source to each result (restricted non-self
            # rows dropped first — outside the try so a broken install
            # surfaces instead of being skipped as "collection missing").
            for obj in _access_filter(response.objects, coll_name):
                obj._collection_source = coll_name
                all_results.append(obj)

        # Sort all results by distance (lower is better)
        all_results.sort(key=lambda obj: obj.metadata.distance if hasattr(obj, 'metadata') and obj.metadata and hasattr(obj.metadata, 'distance') else 1.0)

        # Deduplicate chunked nodes
        seen_titles = set()
        unique_results = []

        for obj in all_results:
            title = obj.properties['title']
            if title not in seen_titles:
                seen_titles.add(title)
                unique_results.append(obj)
                if len(unique_results) >= limit:
                    break

        result_count = len(unique_results)

        # V52-J (v0.2.52): close the Path D-1 silent hole.
        #
        # Build a candidate-dict list in the shape the canonical pipeline
        # expects (title + score, plus any enrichment fields the v3
        # retrieval-event payload uses) and route through
        # rerank_and_emit. The result's `ranked` list re-orders the
        # candidates for Pro/MAO tier users (free tier passes through);
        # we reorder `unique_results` to match so the print loop below
        # honors the RL rerank. Soft-fail throughout — any failure
        # (import missing, network down, hub unreachable) leaves
        # `unique_results` in its original Weaviate order and the user
        # still sees results.
        if HAS_RL_PIPELINE and unique_results:
            try:
                _candidates: list[dict] = []
                for obj in unique_results:
                    props = obj.properties
                    distance = (
                        obj.metadata.distance
                        if obj.metadata and obj.metadata.distance is not None
                        else 1.0
                    )
                    _candidates.append({
                        "title": props.get("title", ""),
                        "node_type": props.get("node_type", "unknown"),
                        "file_path": props.get("file_path", ""),
                        "tags": list(props.get("tags", []) or []),
                        "links": list(props.get("links", []) or []),
                        "content": props.get("content", "") or "",
                        "distance": distance,
                        "score": max(0.0, min(1.0, 1.0 - distance)),
                        # v0.2.100 F1: the enrich step fetches per-node vectors
                        # (active AND the dual-log other slot) per collection.
                        "collection": getattr(obj, "_collection_source", "") or "",
                    })
                import asyncio as _asyncio
                import uuid as _uuid

                async def _enrich_and_rerank():
                    # v0.2.100 F1: dual-RL-log through the ONE shared home.
                    # CLI-shaped like the hook path: secondary embed capped,
                    # no lazy node backfill. Pre-F1 this path emitted NO node
                    # vectors and never the `<task_id>:<slot>` twin.
                    _dual = None
                    if _resolve_and_enrich_dual is not None and query_vector:
                        try:
                            _dual = await _resolve_and_enrich_dual(
                                _candidates,
                                query=query,
                                query_vector=list(query_vector),
                                active_slot=_query_slot or _get_target_vector_slot(),
                                model_name=_query_model,
                                embed_budget_s=_CLI_DUAL_EMBED_BUDGET_S,
                                backfill_other=False,
                                task_type="kg_search_cli",
                            )
                        except Exception:
                            _dual = None
                    _dual_fields = (
                        _dual_log_request_fields(_dual)
                        if _dual_log_request_fields is not None
                        else {}
                    )
                    _req = RerankRequest(
                        query=query,
                        candidates=_candidates,
                        limit=limit,
                        query_emb=list(query_vector) if query_vector else None,
                        embedding_source=_ACTIVE_EMBEDDING_SOURCE,
                        embedding_dim=_embedding_dim_for(_query_model),
                        embedding_model=_query_model,
                        task_id=f"kg_cli_{_uuid.uuid4().hex[:8]}",
                        task_type="kg_search_cli",
                        **_dual_fields,
                    )
                    return await rerank_and_emit(_req)

                _rerank_result = _asyncio.run(_enrich_and_rerank())
                # Re-order unique_results by ranked titles so the print
                # loop honors the RL output. Titles are unique because
                # we already deduplicated above.
                _title_to_obj = {
                    obj.properties.get("title", ""): obj for obj in unique_results
                }
                _ranked_objs = []
                for _r in _rerank_result.ranked:
                    _title = _r.get("title", "")
                    _obj = _title_to_obj.pop(_title, None)
                    if _obj is not None:
                        _ranked_objs.append(_obj)
                # Append any leftovers (objects the pipeline trimmed
                # below `limit`) so the print loop sees the full set the
                # user expected — the rerank only changes ORDER, not
                # the set the CLI returns.
                if _ranked_objs:
                    _ranked_objs.extend(_title_to_obj.values())
                    unique_results = _ranked_objs
            except Exception:
                # Telemetry/rerank must never break the user-facing CLI.
                # Silent on purpose: any logging here would surface in
                # the user's terminal and be confusing during normal
                # operation. The pipeline's own debug logs capture the
                # cause if the user enables them via logging config.
                pass

        # Print results
        if detail == "titles":
            # Minimal output: just file paths (5-10 tokens) — preserves --files-only semantics
            for obj in unique_results:
                props = obj.properties
                print(props.get('file_path', 'unknown'))
        else:
            # Tier-aware formatting via the shared helpers when available.
            collections_searched = len(collections_to_query)

            # v0.2.110 P1: resolve the per-embedding-model gate (arctic scores
            # lower than qwen3) and count how many hits `auto` will DISCARD, so
            # the header reports what the user actually sees instead of
            # "Found 3 results" over an empty list.
            _tier_thresholds = None
            if HAS_TIER_HELPERS:
                try:
                    _tier_thresholds = resolve_tier_thresholds(_query_model)
                except Exception:
                    _tier_thresholds = None
            if HAS_TIER_HELPERS and detail == "auto" and _tier_thresholds is not None:
                _scores = []
                for _obj in unique_results:
                    _dist = (_obj.metadata.distance
                             if _obj.metadata and _obj.metadata.distance is not None else 1.0)
                    _scores.append(max(0.0, min(1.0, 1.0 - _dist)))
                _shown, _dropped = count_discarded(_scores, _tier_thresholds)
            else:
                _shown, _dropped = len(unique_results), 0
            _dropped_note = (
                f" ({_dropped} dropped below the score gate)" if _dropped else ""
            )

            if collections_searched > 1:
                # v0.2.92: NAME the collections, don't just count them. "which
                # collections am I actually searching" was the question users
                # were (mis)reading the MCP module's import-time INFO line to
                # answer; this answers it from the process that actually ran
                # the query.
                print(
                    f"\n🔍 Found {_shown} results{_dropped_note} for: \"{query}\" "
                    f"(searched {collections_searched} collections: "
                    f"{', '.join(collections_to_query)})\n"
                )
            else:
                print(
                    f"\n🔍 Found {_shown} results{_dropped_note} for: \"{query}\" "
                    f"(searched {collections_to_query[0] if collections_to_query else 'nothing'})\n"
                )
            print("=" * 60)

            sidecar_db = _load_node_formats() if HAS_TIER_HELPERS else {}

            for i, obj in enumerate(unique_results, 1):
                props = obj.properties
                collection_source = getattr(obj, '_collection_source', KG_COLLECTION)
                distance = obj.metadata.distance if obj.metadata and obj.metadata.distance is not None else 1.0
                score = max(0.0, min(1.0, 1.0 - distance))

                # P1-D (2026-05-08): label the source collection. Three
                # buckets: self project, shared cross-project KG, peer
                # project (anything else in collections_to_query that isn't
                # self/shared). Pre-P1-D the only options were self/shared,
                # so peer-collection results were mislabelled "[project]".
                source_label = ""
                if collections_searched > 1:
                    if collection_source == SHARED_KG_COLLECTION:
                        source_label = " [shared]"
                    elif collection_source == KG_COLLECTION:
                        source_label = " [project]"
                    else:
                        # Strip the canonical "_KnowledgeGraph" suffix so the
                        # label is the bare peer-project name.
                        peer = collection_source
                        if peer.endswith("_KnowledgeGraph"):
                            peer = peer[: -len("_KnowledgeGraph")]
                        source_label = f" [peer:{peer}]"

                # Build a result dict in the shape _format_result_by_tier expects
                result_dict = {
                    "title": props.get("title", ""),
                    "node_type": props.get("node_type", "unknown"),
                    "file_path": props.get("file_path", ""),
                    "tags": list(props.get("tags", []) or []),
                    "content": props.get("content", "") or "",
                    "score": score,
                    "distance": distance,
                }

                # Pick the per-result tier
                if HAS_TIER_HELPERS and detail == "auto":
                    tier = _get_result_verbosity_by_score(score, _tier_thresholds)
                    if tier == "discard":
                        # Skip noise tier results when in auto mode
                        continue
                else:
                    # Explicit detail overrides — descriptions is a back-compat alias for summary
                    tier = "summary" if detail == "descriptions" else detail

                if HAS_TIER_HELPERS:
                    formatted = _format_result_by_tier(result_dict, tier, sidecar_db, coll=None)
                else:
                    formatted = result_dict  # fallback when helpers unavailable

                print(f"\n{i}. {formatted.get('title', '?')}{source_label}  (score={score:.2f}, tier={tier})")
                print(f"   Type: {formatted.get('node_type', 'unknown')}")
                if formatted.get("tags"):
                    print(f"   Tags: {', '.join(formatted.get('tags', []))}")
                print(f"   File: {formatted.get('file_path', 'unknown')}")

                # Render whichever tier-rendered text field is present (preferred order)
                for field in ("description", "summary", "content"):
                    text = formatted.get(field)
                    if text:
                        # Indent each line for readability
                        lines = text.splitlines() or [text]
                        print()
                        for ln in lines:
                            print(f"   {ln}")
                        break

            print("\n" + "=" * 60)
            print()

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
            ToolUsageLogger.log_kg_search(
                query=query,
                result_count=result_count,
                duration_ms=duration_ms,
                success=error_msg is None,
                error=error_msg,
                filters=filter_dict if 'filter_dict' in locals() else None,
                project=_project,
            )


def list_all_nodes(collections: list = None):
    """List all nodes in knowledge graph.

    v0.2.46 V46-D: cursor-paginates so collections > 1000 nodes are
    fully listed (previously the display silently truncated past 1000).

    v0.2.92: takes an explicit collection list so the scope flags work here
    too. The DEFAULT is unchanged — self only, no shared, no peers — because
    `list` answers "what is in MY graph"; widening it is opt-in via
    ``--project`` / ``--shared-only`` / ``--collection``.
    """
    collections = list(collections) if collections else [KG_COLLECTION]
    client = get_weaviate_client()

    try:
        # Cursor-paginate to fetch every object, across every scoped collection.
        all_objects = []
        for coll_name in collections:
            try:
                collection = client.collections.get(coll_name)
            except Exception:
                continue
            cursor = None
            PAGE_SIZE = 1000
            while True:
                try:
                    if cursor is not None:
                        response = collection.query.fetch_objects(limit=PAGE_SIZE, after=cursor)
                    else:
                        response = collection.query.fetch_objects(limit=PAGE_SIZE)
                except Exception:
                    break
                if not response.objects:
                    break
                all_objects.extend(_access_filter(response.objects, coll_name))
                if len(response.objects) < PAGE_SIZE:
                    break
                cursor = response.objects[-1].uuid

        # Group by type
        nodes_by_type = {}
        for obj in all_objects:
            node_type = obj.properties.get('node_type', 'unknown')
            if node_type not in nodes_by_type:
                nodes_by_type[node_type] = []
            nodes_by_type[node_type].append(obj.properties['title'])

        print(
            f"\n📚 Knowledge Graph: {len(all_objects)} nodes "
            f"({', '.join(collections)})\n"
        )
        print("=" * 60)

        for node_type in sorted(nodes_by_type.keys()):
            titles = nodes_by_type[node_type]
            print(f"\n{node_type.upper()} ({len(titles)}):")
            for title in sorted(titles):
                print(f"  - {title}")

        print("=" * 60)
        print()

    finally:
        client.close()


def search_recent(days: int = 7, node_type: str = None, collections: list = None):
    """Search for recently updated nodes.

    v0.2.92: honours the scope flags (default unchanged — self only).
    """
    collections = list(collections) if collections else [KG_COLLECTION]
    client = get_weaviate_client()

    try:
        # Calculate cutoff date
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

        # Build filter
        date_filter = Filter.by_property("updated_at").greater_than(cutoff)
        if node_type:
            date_filter = date_filter & Filter.by_property("node_type").equal(node_type)

        objects = []
        for coll_name in collections:
            try:
                response = client.collections.get(coll_name).query.fetch_objects(
                    filters=date_filter,
                    limit=100,
                )
            except Exception:
                continue
            objects.extend(_access_filter(response.objects, coll_name))

        # Sort by updated_at
        sorted_nodes = sorted(
            objects,
            key=lambda obj: obj.properties.get('updated_at', ''),
            reverse=True
        )

        print(f"\n📅 Recently updated (last {days} days): {len(sorted_nodes)} nodes ({', '.join(collections)})\n")
        print("=" * 60)

        for obj in sorted_nodes:
            props = obj.properties
            print(f"\n{props['title']}")
            print(f"  Type: {props.get('node_type', 'unknown')}")
            print(f"  Updated: {props.get('updated_at', 'unknown')}")
            print(f"  File: {props.get('file_path', 'unknown')}")

        print("=" * 60)
        print()

    finally:
        client.close()


def search_created(days: int = 7, node_type: str = None, collections: list = None):
    """Search for recently created nodes.

    v0.2.92: honours the scope flags (default unchanged — self only).
    """
    collections = list(collections) if collections else [KG_COLLECTION]
    client = get_weaviate_client()

    try:
        # Calculate cutoff date
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

        # Build filter
        date_filter = Filter.by_property("created_at").greater_than(cutoff)
        if node_type:
            date_filter = date_filter & Filter.by_property("node_type").equal(node_type)

        objects = []
        for coll_name in collections:
            try:
                response = client.collections.get(coll_name).query.fetch_objects(
                    filters=date_filter,
                    limit=100,
                )
            except Exception:
                continue
            objects.extend(_access_filter(response.objects, coll_name))

        # Sort by created_at
        sorted_nodes = sorted(
            objects,
            key=lambda obj: obj.properties.get('created_at', ''),
            reverse=True
        )

        print(f"\n📅 Recently created (last {days} days): {len(sorted_nodes)} nodes ({', '.join(collections)})\n")
        print("=" * 60)

        for obj in sorted_nodes:
            props = obj.properties
            print(f"\n{props['title']}")
            print(f"  Type: {props.get('node_type', 'unknown')}")
            print(f"  Created: {props.get('created_at', 'unknown')}")
            print(f"  File: {props.get('file_path', 'unknown')}")

        print("=" * 60)
        print()

    finally:
        client.close()


if __name__ == "__main__":
    # v0.2.105: console-safe output on a Windows cp1252/OEM reader - the ONE
    # home is vco_lib.console_text.
    from vco_lib.console_text import harden_stdio
    harden_stdio()
    import argparse

    parser = argparse.ArgumentParser(description="Search knowledge graph")
    parser.add_argument("command", choices=["search", "list", "recent", "created"], help="Command to run")
    parser.add_argument("query", nargs="?", help="Search query (for search command)")
    parser.add_argument("--limit", type=int, default=5, help="Max results")
    parser.add_argument("--type", dest="node_type", help="Filter by node type")
    parser.add_argument("--tags", help="Filter by tags (comma-separated)")
    parser.add_argument("--content", action="store_true", help="(Legacy) Show 300-char content preview — equivalent to --detail full")
    parser.add_argument("--files-only", action="store_true", help="(Legacy) Return only file paths — equivalent to --detail titles")
    parser.add_argument(
        "--detail",
        choices=["auto", "titles", "summary", "descriptions", "full"],
        default="auto",
        help=(
            "Verbosity tier per result. Default 'auto' picks per-result tier from the "
            "relevance score using the same 5-tier system as hybrid_search "
            "(discard / summary / single_chunk / three_chunks / full). "
            "'descriptions' is a back-compat alias for 'summary'."
        ),
    )
    parser.add_argument("--days", type=int, default=7, help="Days to look back")

    # ── Scope flags (v0.2.92) ────────────────────────────────────────
    # Default (no flags) = this project's KG + the shared KG + every peer the
    # launcher's access matrix has granted. These make the "unless optionally
    # specified" half of the requirement real. Flag names/short forms mirror
    # `code-graph-query` so the two CLIs share one vocabulary.
    scope = parser.add_argument_group("scope")
    scope.add_argument(
        "--project", "-p", action="append", default=None, metavar="NAME",
        help=(
            "Search this project's KG instead of the current one. Repeatable. "
            "Naming projects explicitly also suppresses the implicit "
            "access-matrix peer fan-out."
        ),
    )
    scope.add_argument(
        "--collection", "-c", action="append", default=None, metavar="CLASS",
        help=(
            "Search this exact Weaviate collection. Repeatable. Bypasses all "
            "resolution; cannot be combined with the other scope flags."
        ),
    )
    shared_group = scope.add_mutually_exclusive_group()
    shared_group.add_argument(
        "--shared-only", action="store_true",
        help="Search ONLY the shared cross-project KG.",
    )
    shared_group.add_argument(
        "--no-shared", action="store_true",
        help="Exclude the shared cross-project KG.",
    )

    args = parser.parse_args()

    tags_list = args.tags.split(",") if args.tags else None

    # `search` fans out by default (project + shared + granted peers);
    # list/recent/created are self-only by default (they answer "what is in MY
    # graph"). Both keep those defaults byte-for-byte when no flag is given —
    # the resolver only runs when the user actually specified a scope.
    explicit_scope = bool(
        args.project or args.collection or args.shared_only or args.no_shared
    )
    scoped = None
    if explicit_scope:
        try:
            scoped = resolve_kg_scope(
                projects=args.project,
                collections=args.collection,
                shared_only=args.shared_only,
                no_shared=args.no_shared,
                self_kg=KG_COLLECTION,
                shared_kg=SHARED_KG_COLLECTION,
                include_peers=(args.command == "search"),
            )
        except ScopeError as e:
            parser.error(str(e))  # exit 2, argparse-consistent

    # For `search`, None keeps the untouched legacy fan-out path.
    search_scope = scoped
    # For the other three, the default list is self-only.
    listing_scope = scoped if scoped else [KG_COLLECTION]

    try:
        if args.command == "search":
            if not args.query:
                print("Error: search requires a query")
                sys.exit(1)
            files_only = getattr(args, 'files_only', False)
            search_knowledge(
                args.query, args.limit, args.node_type, tags_list,
                args.content, files_only, args.detail,
                collections=search_scope,
            )
        elif args.command == "list":
            list_all_nodes(collections=listing_scope)
        elif args.command == "recent":
            search_recent(args.days, args.node_type, collections=listing_scope)
        elif args.command == "created":
            search_created(args.days, args.node_type, collections=listing_scope)
    except Exception as e:
        print(f"❌ Error: {e}", file=sys.stderr)
        sys.exit(1)
