#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Query Code Graph

Command-line interface for querying the code graph with semantic and structural search.

Usage:
    # Semantic search
    python query_code_graph.py search "authentication middleware"
    python query_code_graph.py search "file upload" --collection CodeFunction --limit 3
    python query_code_graph.py search "HTTP calls to external API" --collection CodeInteraction

    # Find similar code
    python query_code_graph.py similar "api.auth.validate_token" --limit 5

    # Structural queries
    python query_code_graph.py structure dependencies "api/routes.py"
    python query_code_graph.py structure callers "utils.validate_input"
    python query_code_graph.py structure methods "api.UserManager"
    python query_code_graph.py structure extends "api.BaseHandler"
    python query_code_graph.py structure interactions "api/routes.py"       # all outbound calls from a module
    python query_code_graph.py structure interactions "api.users.create_user"  # calls from a function
"""

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, List

try:
    import weaviate  # noqa: F401 — availability check; connect() goes through vco_lib.weaviate_helpers.connect_v4
    from weaviate.classes.query import Filter, MetadataQuery, QueryReference
except ImportError:
    print("Error: weaviate-client not installed. Install with: pip install weaviate-client", file=sys.stderr)
    sys.exit(1)


def _structure_reference(link_on: str):
    """v0.2.107 CG-1: resolve one link with a bounded field list (shared home:
    ``vco_lib.codegraph_bounded_read``, imported below with the other vco_lib
    helpers)."""
    return _bounded_read.reference(link_on)


def _structure_fetch_objects(coll, call_site: str, **kwargs):
    """``fetch_objects``; an oversized reply logs one line and reads as empty."""
    return _bounded_read.fetch_objects(coll, call_site, **kwargs)


def _structure_identity_rows(coll, prop: str, target: str, call_site: str, **kwargs):
    """``code_identity_rows``; an oversized reply logs one line and reads as []."""
    return _bounded_read.rows_or_empty(
        code_identity_rows, coll, call_site, prop, target, "",
        filter_cls=Filter, **kwargs,
    )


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


# Import the shared rank-tier formatter from the MCP server module so the
# CLI emits results identically to `search_code_graph` MCP. The script
# lives at .claude/scripts/query_code_graph.py and the MCP module at
# <orchestrator>/claude_mcp_servers/weaviate_mcp/server.py.
#
# v0.2.37 (Gap 6c): when this script ships into a 3rd-party project via
# install-bundle, the script-relative guess resolves to the USER PROJECT
# root, which has no `claude_mcp_servers/` directory. v0.2.92: the env-arm
# ladder that fixed that is no longer written out here — it is
# `_resolve_orchestrator_root()` above, the ONE shape every script in this
# directory uses (three copies lived in THIS FILE alone before v0.2.92).
# A1 (v0.2.38): weaviate_mcp is pip-installed as an editable package by
# install.py, so `from weaviate_mcp.server import ...` works without a
# sys.path entry.  _MCP_SERVERS_PATH survives ONLY to name a concrete path in
# the two ImportError messages below (the P1-D block derives its own
# `scripts/` directory from `_ORCHESTRATOR_ROOT`).
#
# _PROJECT_ROOT is the USER PROJECT root (this script's `.claude/scripts/`
# grandparent) and answers a DIFFERENT question than
# `_resolve_orchestrator_root()` — do not collapse the two.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ORCHESTRATOR_ROOT: Optional[Path] = _resolve_orchestrator_root()
# When the root cannot be located, keep the script-relative guess so the
# ImportError message below still names a concrete path.
_MCP_SERVERS_PATH: Optional[Path] = (
    _ORCHESTRATOR_ROOT or _PROJECT_ROOT
) / "claude_mcp_servers"

# v0.2.72 (P1/P2/P4 CLI parity): besides the rank/tier FORMATTERS, import the
# shared pipeline ADAPTER factories (`make_code_collapse_fn` / `make_code_tier_fn`)
# from the SERVER module. Both this CLI and `search_code_graph` (MCP) build their
# `run_code_retrieval_pipeline` collapse_fn/tier_fn from THESE factories, so the
# two surfaces cannot diverge on collapse/tier behaviour (the hard invariant).
# Do NOT reimplement them per-surface.
try:
    from weaviate_mcp.server import (
        _caller_match_terms,
        # v0.2.105 (#512C): the caller-scope helpers — same source root rule +
        # qualified-name preference. Shared, NOT mirrored: the MCP's `callers`
        # branch and this CLI's run the SAME functions, so the two surfaces
        # cannot answer the same question differently.
        _caller_scope_roots,
        _caller_target_rows,
        _caller_scan_limit,
        _caller_page_proves_mixed,
        _callers_answer_truncated,
        _keep_caller_in_scope,
        _order_caller_rows,
        # v0.2.110 INJECT 1b: the comparison forms of one stored
        # `project_source` stamp — the same both-forms rule the caller scope
        # uses, so "own repo vs extra code folder" cannot be judged two ways.
        _source_forms,
        _row_project_source,
        # fix round 1 (review finding 3): the strict source-file identity
        # case-folds on Windows by the same module flag the caller scope
        # reads, so "one root, two spellings" cannot be judged two ways.
        _CASEFOLD_PROJECT_SOURCES,
        # v0.2.92 (B1): the ONE code-graph prefix rule, shared with the MCP.
        # The underscore-PRESERVING `canonical_class_prefix` the ANALYZER
        # writes `<prefix>_Code*` with, with the MCP's runtime posture for a
        # pathological project name (ValueError -> the "vct" sentinel from the
        # dropping rule) so a bad `--project` degrades instead of crashing.
        # This CLI used to compute the prefix a SECOND way with a private
        # regex, which turned every space in a project name into `_`:
        # 'VibeCoded Orchestrator' -> 'VibeCoded_Orchestrator_CodeFunction',
        # a class that does not exist, read silently as zero results.
        _code_sanitize_collection_prefix,
        _dedup_objects_by_full_name,
        _format_code_result_by_rank,
        _format_code_result_by_tier,
        _filter_cross_project_access,
        _format_code_result_ref,
        _row_project_fetcher,
        make_code_collapse_fn,
        make_code_tier_fn,
    )
    # NOT imported: CODE_SIBLINGS_RANK_1 / _2. The sibling budget is decided by
    # the SHARED formatter (`_format_code_result_by_rank`, server.py) which
    # computes `max_total` and passes it INTO the fetcher this CLI supplies.
    # Importing them here would be a second, unenforced copy of a decision the
    # shared code already owns — v0.2.92 removed them as dead.
except ImportError as exc:  # pragma: no cover — surface a clear error
    print(
        f"Error: could not import weaviate_mcp.server rank-tier helper: {exc}\n"
        f"  Expected module at: {_MCP_SERVERS_PATH}/weaviate_mcp/server.py\n"
        "  Ensure install.py has run (pip install -e claude_mcp_servers/) or set\n"
        "  VCT_ORCHESTRATOR_ROOT to the orchestrator clone root.",
        file=sys.stderr,
    )
    sys.exit(1)

# v0.2.92 — the ONE home for reading a Weaviate cross-reference off a fetched
# object. `structure dependencies` / `structure extends` below resolve one, and
# `weaviate_mcp.server.query_code_structure` + the analyzer's
# `create_cross_references` write pass resolve the same shapes; a third inline
# copy here is what CLAUDE.md's modularity rule forbids.
#
# Import discipline: this is NOT a new dependency. The `from
# weaviate_mcp.server import ...` above is already a HARD requirement of this
# script (it exits 1 on failure), and that module imports `vco_lib.log_setup`
# at module scope — so vco_lib is importable wherever this CLI can run at all.
# A failure here therefore means a BROKEN install and must surface loudly
# (traceback + non-zero exit), never degrade to a silent inline copy.
from vco_lib.codegraph_references import (  # noqa: E402 — must follow the
    # weaviate_mcp import above, which is what guarantees vco_lib is importable
    dedup_ref_targets,
    normalize_reference_targets,
    read_cross_reference,
)
from vco_lib.codegraph_guards import occurrence_number, strip_occurrence  # noqa: E402
# v0.2.102 W6-O: hide stored `imports` edges of a language the source module
# cannot import (written by a pre-W6-O, language-blind resolver).
from vco_lib.codegraph_imports import filter_compatible_import_rows  # noqa: E402

# P1-D (2026-05-08): centralized access-matrix helper. `kg_access` lives at
# <orchestrator>/claude_mcp_servers/scripts/kg_access.py; the editable install
# of `weaviate_mcp` only puts <orchestrator>/claude_mcp_servers on sys.path, so
# the directory has to be added explicitly.
#
# v0.2.92 (B2): this site used to hardcode the SCRIPT-RELATIVE guess with no
# env arm at all. On an installed project that guess is the USER PROJECT root,
# which has no `claude_mcp_servers/scripts` — so the import ALWAYS failed there
# and the self-only fallback below silently dropped the launcher's
# cross-project code-graph grants (`VCT_CODE_GRAPH_ACCESS_LIST`). Routed
# through `_resolve_orchestrator_root()` (env arms first, validated in-tree
# last) it resolves on installed projects and on the orchestrator clone alike.
#
# The try/except is RETAINED: the helper is genuinely optional for a project
# whose orchestrator clone is not reachable. What the fallback loses is the
# ACCESS MATRIX (peers), never the prefix rule — the prefix comes from the
# same shared home the MCP uses (imported above).
try:
    # VCO-REWIRE-BEGIN: orchestrator-root-resolution
    # v0.2.92 (R4/R21) — INSTALL-TIME BAKED ROOT. `vco_lib/rewire.py`
    # substitutes the placeholder below when this file is installed into a
    # project, so an installed copy still finds `kg_access` (and therefore the
    # launcher's cross-project code-graph grants) with NOTHING in the
    # environment. In the clone the placeholder stays literal,
    # `Path("{{ORCHESTRATOR_ROOT}}")/"vco_lib"` is not a directory, and this
    # block is inert — the validation IS the placeholder guard. It is used
    # ONLY when NEITHER env pin ($VCT_ORCHESTRATOR_ROOT, $VCT_INSTALL_ROOT)
    # names a real orchestrator root — a VALID pin always wins, a provably
    # stale one is healed.
    #
    # `_ORCHESTRATOR_ROOT` was resolved near the top of the module, BEFORE
    # this region runs, so re-ask the ONE resolver once the env arm can
    # answer — do not re-implement the ladder here. Only `_MCP_SERVERS_PATH`
    # consumed the earlier value, and only to name a path inside an
    # ImportError message.
    _VCO_BAKED_ORCHESTRATOR_ROOT = "{{ORCHESTRATOR_ROOT}}"
    _vco_env_pins = [os.environ.get(_k, "").strip()
                     for _k in ("VCT_ORCHESTRATOR_ROOT", "VCT_INSTALL_ROOT")]
    if (Path(_VCO_BAKED_ORCHESTRATOR_ROOT) / "vco_lib").is_dir() and not any(
        _p and (Path(_p) / "vco_lib").is_dir() for _p in _vco_env_pins
    ):
        os.environ["VCT_ORCHESTRATOR_ROOT"] = _VCO_BAKED_ORCHESTRATOR_ROOT
        _ORCHESTRATOR_ROOT = _resolve_orchestrator_root() or _ORCHESTRATOR_ROOT
    _kg_access_dir = (
        (_ORCHESTRATOR_ROOT or _PROJECT_ROOT) / "claude_mcp_servers" / "scripts"
    )
    # APPEND, not insert(0): nothing else on the path provides `kg_access`, and
    # this directory holds a dozen loose script modules — putting it first
    # would let any of them shadow a same-named import for the whole process.
    # (Same reasoning, same words, as search_knowledge.py's P1-D block.)
    if _kg_access_dir.is_dir() and str(_kg_access_dir) not in sys.path:
        sys.path.append(str(_kg_access_dir))
    # VCO-REWIRE-END: orchestrator-root-resolution
    from kg_access import code_graph_collections_to_query as _code_graph_collections_to_query  # type: ignore[import-not-found]
except Exception:
    def _code_graph_collections_to_query(  # type: ignore[no-redef]
        self_project: str,
        bases=None,
        peers=None,  # noqa: ARG001 — self-only, see below
    ):
        bases_t = tuple(bases) if bases is not None else (
            "CodeFunction", "CodeClass", "CodeModule", "CodeAPI", "CodeInteraction",
        )
        if not self_project:
            return []
        # Self-only fan-out (no access matrix). The PREFIX still comes from the
        # one shared home — no inline copy of the rule lives here.
        prefix = _code_sanitize_collection_prefix(self_project)
        return [(f"{prefix}_{b}", self_project) for b in bases_t]

# Load MCP config.
#
# Routed through `vco_lib.paths.claude_user_dir` (v0.2.92 W-CLAUDE) instead of
# reconstructing `Path.home() / ".claude"` inline, so `$VCT_CLAUDE_DIR` steers
# it. Why that matters here even though this is a READ: this block runs at
# MODULE IMPORT and, when the file exists, replaces the WEAVIATE_URL /
# GRPC_PORT / local model server defaults with whatever the developer's machine has.
# 11 tests across 6 files import this module, so on a box that happens to have
# `~/.claude/workflow/config/mcp-config.json` they exercised the machine's
# values while CI (no such file) exercised the defaults — a test that means
# something different per machine. The import is hard for the same reason the
# `vco_lib.codegraph_references` import above is: this script already requires
# `weaviate_mcp.server`, which imports vco_lib at module scope.
from vco_lib.paths import claude_user_dir  # noqa: E402 — see import discipline above
# v0.2.96: the no-config branch below used to HARDCODE `http://127.0.0.1:8081`,
# reading neither `WEAVIATE_URL` nor `WEAVIATE_PORT`. Every other shipped
# script read at least the former, so on an install whose Weaviate is not on
# the canonical port this CLI was the one that silently queried the wrong
# instance — and `mcp-config.json` does not exist on a stock install, so the
# broken branch was the DEFAULT one. Resolution now goes through the ONE home.
# v0.2.96 (6b): the ENVIRONMENT outranks the config FILE, matching every peer
# resolver (vct-launcher-core/src/config.rs resolves default -> vct-config.toml
# -> VCT_WEAVIATE_URL -> WEAVIATE_URL). The block below used to let
# `mcp-config.json` win over both knobs, inverted relative to all of them. Any
# env statement (WEAVIATE_URL or WEAVIATE_PORT) now wins outright through the
# ONE home; the file is consulted only when the env is silent.
from vco_lib import weaviate_helpers as _wh  # noqa: E402 — see import discipline above
from vco_lib.weaviate_helpers import weaviate_url_default  # noqa: E402 — see import discipline above
from vco_lib.codegraph_lookup import (  # noqa: E402 — the ONE code-graph identity home (v0.2.102 L5)
    code_identity_rows,
    confirmed_entity_rows,
    overload_rows,
    pick_canonical_chunk,
    source_ref_filter,
)
from vco_lib.kg_node_access import access_ask  # noqa: E402
from vco_lib import codegraph_access as _codegraph_access  # noqa: E402 — which code graphs this project may read, shared with the MCP (v0.2.113)
from vco_lib.codegraph_config_query import (  # noqa: E402 — config_users / config_of, shared with the MCP (v0.2.105)
    CONFIG_QUERY_TYPES,
    format_config_result,
    run_config_query,
)
from vco_lib import codegraph_bounded_read as _bounded_read  # noqa: E402 — bounded reads, shared with the MCP (v0.2.107 CG-1)
from vco_lib.inject_intent import language_for_path  # noqa: E402 — the one extension table
from vco_lib import weaviate_exact_match as _exact_match  # noqa: E402 — bounded, confirmed reads
from vco_lib.weaviate_exact_match import names_same_path  # noqa: E402 — the ONE tolerant path-identity home (v0.2.102 L4)

CONFIG_PATH = claude_user_dir() / "workflow" / "config" / "mcp-config.json"

# v0.2.100 WP-18B: GRPC_PORT and the local model server URL used to be the
# literals 50052 / http://127.0.0.1:11435 on every branch, whatever the env
# said, and `connect()` ignored all three values and dialled
# localhost:8081/50052. Each knob now resolves the same way WEAVIATE_URL does:
# the projected env (`GRPC_PORT`; `LOCAL_MODELS_URL` — written from the service_endpoints rows by
# config_projection, read through the ONE reader) -> `mcp-config.json` -> the
# compiled default, which is a last resort only. An empty value is UNSET; a
# non-numeric GRPC_PORT is ignored rather than crashing the import.
from vco_lib.local_model_server.endpoint import DEFAULT_URL as _DEFAULT_OLLAMA_URL  # noqa: E402 — see import discipline above
from vco_lib.local_model_server.endpoint import stated_url as _local_models_stated_url  # noqa: E402 — see import discipline above


def _env_str(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _env_grpc_port() -> Optional[int]:
    raw = _env_str("GRPC_PORT")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


_config: dict = {}
if not (_env_str("WEAVIATE_URL") or _env_str("WEAVIATE_PORT")) and CONFIG_PATH.exists():
    _config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    WEAVIATE_URL = _config["weaviate"]["url"]
else:
    WEAVIATE_URL = weaviate_url_default()
_env_grpc = _env_grpc_port()
if _env_grpc is not None:
    GRPC_PORT = _env_grpc
elif _config:
    GRPC_PORT = int(_config["weaviate"]["grpc_port"])
else:
    GRPC_PORT = _wh.DEFAULT_GRPC_PORT
OLLAMA_URL = (
    _local_models_stated_url()
    or (_config.get("ollama", {}).get("url") if _config else None)
    or _DEFAULT_OLLAMA_URL
)


def _collection_name(base: str, project: str = None) -> str:
    """Return the per-project code-graph collection name for ``base``.

    Routed through ``weaviate_mcp.server._code_sanitize_collection_prefix`` —
    the ONE home for the code-graph prefix rule, shared with the MCP and
    delegating to ``vco_lib.codegraph_naming.canonical_class_prefix``, which
    is what the ANALYZER (``templates/scripts/analyze_code_graph.py``) writes
    ``<prefix>_Code*`` classes with.

    v0.2.92 (B1) — this used to call a PRIVATE `_sanitize_collection_prefix`
    defined in this file: ``re.sub(r'[^a-zA-Z0-9_]', '_', name)`` + upper-first.
    That rule maps WHITESPACE to ``_`` where the canonical rule drops it and
    capitalises the next word, so every project name containing a space
    resolved to a class that has never existed:

        'VibeCoded Orchestrator' -> 'VibeCoded_Orchestrator_CodeFunction'  (0 live classes)
        canonical/analyzer       -> 'VibeCodedOrchestrator_CodeFunction'   (the real one)

    The failure was SILENT — an absent class yields no results, not an error —
    and it drove every CLI mode (search, similar, all `structure` modes).
    The two rules that legitimately coexist in this repo are the
    underscore-DROPPING KG rule and the underscore-PRESERVING code rule; this
    is the CODE family, so it takes the preserving one. Do not "unify" them.
    """
    if not project:
        return base
    return f"{_code_sanitize_collection_prefix(project)}_{base}"


# Code embedding configuration — v0.2.18: centralised via
# EmbeddingService, which reads CODE_EMBED_SERVICE_URL itself. v0.2.102
# W6-B2: this CLI's own copy fed only the raw CodeEmbed query fallback,
# which is gone (owner ruling 2026-10-10 — no other embedding model).

# Import EmbeddingService — graceful fallback for half-installed venvs.
#
# v0.2.92: the `sys.path.insert(0, _PROJECT_ROOT)` that used to guard this
# import is GONE, for two reasons.
#   * It was DEAD. `from vco_lib.codegraph_references import ...` above is
#     unguarded and runs first, so if `vco_lib` were not already importable
#     this module would have died before reaching here. The insert could
#     never be what made the import below work.
#   * It was HARMFUL. Inserting a whole orchestrator root at sys.path[0]
#     re-points `claude_mcp_servers` (and anything else that root ships) for
#     the ENTIRE process, so merely importing this CLI changed which clone a
#     later `import claude_mcp_servers...` resolved to. On a machine with two
#     clones that is a silent cross-repo import.
# The try/except stays: `vco_lib.embedding_service` has optional deps of its
# own, and --detail must degrade rather than crash when they are missing.
try:
    from vco_lib.embedding_service import (
        EmbeddingService,
        NoEmbeddingBackendError,
    )
    HAS_EMBEDDING_SERVICE = True
except Exception:
    HAS_EMBEDDING_SERVICE = False
    EmbeddingService = None  # type: ignore[assignment]
    NoEmbeddingBackendError = Exception  # type: ignore[assignment]


_cached_embedding_service: "EmbeddingService | None" = None
#: The code graph this run queries (set by main()); the service resolves THAT
#: graph's recorded code model (v0.2.102 W6-B2, vco_lib.code_embed_model).
_embedding_codegraph_prefix: "str | None" = None
#: Why the service could not be built (quoted by the loud outage error).
_embedding_construction_error: str = ""


def _get_or_create_embedding_service():
    """Lazy-construct EmbeddingService, cached for the CLI's lifetime."""
    global _cached_embedding_service
    if _cached_embedding_service is not None:
        return _cached_embedding_service
    if not HAS_EMBEDDING_SERVICE:
        return None
    try:
        _cached_embedding_service = EmbeddingService.for_project(
            codegraph_prefix=_embedding_codegraph_prefix)
        return _cached_embedding_service
    except Exception as e:
        global _embedding_construction_error
        _embedding_construction_error = str(e)
        print(f"⚠️  EmbeddingService construction failed: {e}", file=sys.stderr)
        return None


def _active_code_vector_slot() -> str:
    """Return the active code-vector slot (the graph's RECORDED model's).

    v0.2.102 W6-B2: no ``codesage_embed`` default when the service is
    unavailable — it named a slot the graph may not be indexed in. Raises the
    loud ``vco_lib.embed_outage.EmbeddingBackendUnavailable`` instead.
    MUST MATCH ``weaviate_mcp/embeddings.py::_active_code_query_slot``."""
    svc = _get_or_create_embedding_service()
    if svc is None:
        from vco_lib.embed_outage import query_unavailable

        raise query_unavailable("code", None, construction_error=_embedding_construction_error)
    return svc.code_vector_slot


def _single_populated_slot(coll, uuid) -> str:
    """The ONE named-vector slot object ``uuid`` has a stored vector in, or
    ``""`` when there is none or more than one (ambiguous → the caller fails
    loudly instead of picking). Used only by ``find_similar``'s no-service
    ``near_object`` leg, which compares stored vectors and so needs no
    embedding backend — just the slot those vectors live in."""
    try:
        obj = coll.query.fetch_object_by_id(
            uuid, include_vector=True, return_properties=[])
    except Exception:  # noqa: BLE001 — unresolvable → caller fails loudly
        return ""
    vectors = getattr(obj, "vector", None) if obj is not None else None
    if not isinstance(vectors, dict):
        return ""
    populated = [name for name, vec in vectors.items() if vec]
    return populated[0] if len(populated) == 1 else ""


# v0.2.72 T-FLOOR (P1) + integration: the two-stage per-slot floor table,
# resolvers AND the retrieval pipeline live in the SINGLE SHARED home
# ``weaviate_mcp.code_ranking`` so the CLI path and the MCP path
# (server.py::search_code_graph) cannot diverge. This CLI already imports shared
# helpers from weaviate_mcp via the pip-editable install (see the
# ``from weaviate_mcp.server import ...`` block above) — mirror that style here.
#
# ``CODE_FLOOR_BY_SLOT`` (measured CodeSage 0.16/0.22, jina 0.16/0.22, qwen3
# conservative 0.20/0.30) is the (retrieval_floor, post_rerank_floor) contract;
# ``resolve_retrieval_floor`` / ``resolve_post_rerank_floor`` own the env-
# override + empty-string-coercion discipline.
#
# MUST MATCH (3-way mirror): the floor VALUES in code_ranking.py are the
# contract between this CLI, the MCP server
# (claude_mcp_servers/weaviate_mcp/server.py::search_code_graph), and any hook
# that pre-filters code-graph results. v0.2.72 moved the table to the shared
# module so the three surfaces cannot drift; changing a value re-opens the
# cross-scale-floor bug unless every surface + the experiment re-run agree.
#
# Hard-required (no fallback reimplementation): reimplementing the pipeline or
# the floor table per-surface is exactly the divergence this module exists to
# prevent. If `weaviate_mcp.server` imported above, `weaviate_mcp.code_ranking`
# is importable too (server.py imports it at module scope), so this branch can
# only fail alongside the server import — which already sys.exit(1)s with the
# remediation message.
try:
    from weaviate_mcp.code_ranking import (
        CODE_FLOOR_BY_SLOT,  # noqa: F401 — pinned re-export, see below
        resolve_post_rerank_floor,
        resolve_retrieval_floor,
        run_code_retrieval_pipeline,
    )
except ImportError as exc:  # pragma: no cover — surface a clear error
    print(
        f"Error: could not import weaviate_mcp.code_ranking pipeline: {exc}\n"
        f"  Expected module at: {_MCP_SERVERS_PATH}/weaviate_mcp/code_ranking.py\n"
        "  Ensure install.py has run (pip install -e claude_mcp_servers/) or set\n"
        "  VCT_ORCHESTRATOR_ROOT to the orchestrator clone root.",
        file=sys.stderr,
    )
    sys.exit(1)


def generate_code_embedding(text: str) -> Optional[List[float]]:
    """Embed a SEARCH QUERY with the code graph's recorded model.

    v0.2.102 W6-B2 (owner ruling 2026-10-10): through the ONE query-embed
    entry ``vco_lib.embed_outage.embed_query_or_raise`` — the interactive 503
    bound, the restart wait, and NO raw CodeEmbed fallback (that endpoint
    serves CodeSage, whatever the graph is indexed in). A backend that stays
    down raises ``EmbeddingBackendUnavailable`` (the caller prints it loudly).
    MUST MATCH ``weaviate_mcp/embeddings.py::get_code_query_embedding``.
    """
    from vco_lib.embed_outage import embed_query_or_raise

    return embed_query_or_raise(
        "code", _get_or_create_embedding_service(), text,
        construction_error=_embedding_construction_error,
    )


def _reference_code_text(props: dict) -> str:
    """The code/text body of a code-graph entity, for embedding as a QUERY.

    Property names per collection (the code-graph schema): CodeFunction →
    ``function_body``, CodeClass → ``class_body``, CodeModule →
    ``module_summary``, CodeAPI → ``api_description``. Falls back to ``doc`` —
    an entity with no body still has a description worth embedding.
    """
    for key in (
        "function_body",
        "class_body",
        "module_summary",
        "api_description",
        "doc",
    ):
        val = props.get(key)
        if val:
            return str(val)
    return ""


class CodeGraphQuery:
    """Query interface for code graph."""

    def __init__(self, project: Optional[str] = None,
                 peers: Optional[List[str]] = None):
        """``project`` is the graph every single-project read uses. ``peers``
        are the granted projects ``search`` adds to it; ``None`` reads
        ``VCT_CODE_GRAPH_ACCESS_LIST``."""
        self.project = project
        self.peers = peers
        self.client: Any = None  # set by connect()

    def _coll(self, base: str) -> str:
        """Get per-project collection name."""
        return _collection_name(base, self.project)

    def connect(self):
        """Connect to Weaviate."""
        try:
            # v0.2.100 WP-18B: the resolved WEAVIATE_URL / GRPC_PORT, through
            # the one connect factory — never the literals 8081 / 50052.
            self.client = _wh.connect_v4(
                WEAVIATE_URL, grpc_port=GRPC_PORT, skip_init_checks=False,
            )
            return True
        except Exception as e:
            # v0.2.105: one classifier — only a transport failure reads as
            # "Failed to connect" (vco_lib.weaviate_helpers).
            print(f"❌ {_wh.describe_connect_failure(e, WEAVIATE_URL)}", file=sys.stderr)
            return False

    def _resolve_anchor_props(self, anchor: str) -> Optional[dict]:
        """Resolve an ``--anchor`` value (edited file path OR symbol full_name)
        to the anchor entity's Weaviate props.

        The anchor is the edit/grep seed the hook path passes so the shared
        pipeline's relationship rerank (call-linked / same-module /
        shared-type — code_ranking.rerank_score) fires relative to it. Queries
        CodeFunction + CodeClass in the SELF project only (peers are search
        targets, not anchors), attempting in priority order:
          1. full_name == anchor          (exact symbol)
          2. file_path == anchor          (exact path, as passed)
          3. file_path LIKE *<tail>       (path-shaped anchor — an absolute
             editor path still hits the analyzer's repo-relative file_path)
          4. full_name LIKE *.<anchor>    (bare symbol — qualified leaf)
        Among matches, the lowest chunk_num wins (entity-level props like
        call_names / type_uses are replicated per chunk row).

        Failure-soft by contract: empty anchor / no client / no match / any
        Weaviate error → None (pure semantic ordering, byte-identical to a
        direct MCP call). Never raises into the search path.
        """
        if not anchor or self.client is None:
            return None
        try:
            anchor = str(anchor).strip()
            if not anchor:
                return None
            # v0.2.102 L5: the first two attempts are IDENTITY reads and are
            # now EXACT-confirmed through the ONE shared home — `full_name` /
            # `file_path` are word-TOKENIZED, so the old `Equal + limit=4`
            # could anchor the rerank on a token-superset sibling
            # (`a.run` → `a.run_all`). The tolerant LIKE ladder below keeps
            # serving path-shaped / bare-symbol anchors exactly as before.
            for _prop, _kw in (
                ("full_name", {"full_name": anchor}),
                ("file_path", {"file_path": anchor}),
            ):
                best: Optional[dict] = None
                best_chunk = 0
                for base in ("CodeFunction", "CodeClass"):
                    try:
                        coll_obj = self.client.collections.get(self._coll(base))
                        # CONFIRMED-only identity read (the ONE shared home):
                        # a token-superset sibling (`a.run` → `a.run_all`) can
                        # no longer anchor the rerank, and the read budget the
                        # F10 tests pin (ONE fetch per attempt) is kept — the
                        # tolerant LIKE ladder below is this path's tolerance,
                        # exactly as before.
                        rows = confirmed_entity_rows(
                            coll_obj, filter_cls=Filter,
                            project=self.project or "", max_matches=4,
                            return_properties=_bounded_read.anchor_properties(base),
                            **_kw,
                        )
                    except Exception:
                        continue
                    for obj in rows:
                        p = obj.properties or {}
                        try:
                            cn = int(p.get("chunk_num") or 0)
                        except (TypeError, ValueError):
                            cn = 0
                        if best is None or cn < best_chunk:
                            best, best_chunk = p, cn
                if best is not None:
                    return best

            # Tolerant LIKE ladder (unchanged): path-shaped anchors and bare
            # symbols the exact pass could not resolve.
            attempts = []
            norm = anchor.replace("\\", "/")
            if "/" in norm:
                parts = [p for p in norm.split("/") if p]
                tail = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else "")
                if tail:
                    attempts.append(Filter.by_property("file_path").like(f"*{tail}"))
            elif all(ch.isalnum() or ch in "_.:" for ch in anchor):
                # Bare / qualified symbol: also match full_names ending in the
                # anchor's LEAF (e.g. anchor "validate_token" hits
                # "api.auth.validate_token"; Rust "mod::my_fn" leaf-matches on
                # "my_fn" — split on `.` OR `::`, F10 pre-gate audit).
                #
                # F10 tightening: SKIP the bare-leaf LIKE fallback for
                # over-generic leaves (len < 4 or a ubiquitous name like
                # "run"/"main") — `LIKE *.run` matches half the codebase and
                # anchors the rerank to an arbitrary entity. All failure
                # paths still resolve to None (pure semantic ordering).
                leaf = re.split(r"::|\.", strip_occurrence(anchor))[-1]
                _generic = {"run", "main", "init", "new", "get", "set"}
                if len(leaf) >= 4 and leaf.lower() not in _generic:
                    attempts.append(Filter.by_property("full_name").like(f"*.{leaf}"))
                    if "::" in anchor:
                        # Rust-style storage may qualify with `::` too.
                        attempts.append(Filter.by_property("full_name").like(f"*::{leaf}"))

            for flt in attempts:
                best: Optional[dict] = None
                best_chunk = 0
                for base in ("CodeFunction", "CodeClass"):
                    try:
                        coll_obj = self.client.collections.get(self._coll(base))
                        q = flt
                        if self.project:
                            q = flt & Filter.by_property("project").equal(self.project)
                        resp = coll_obj.query.fetch_objects(
                            filters=q, limit=4,
                            return_properties=_bounded_read.anchor_properties(base),
                        )
                    except Exception:
                        continue
                    for obj in resp.objects:
                        p = obj.properties or {}
                        try:
                            cn = int(p.get("chunk_num") or 0)
                        except (TypeError, ValueError):
                            cn = 0
                        if best is None or cn < best_chunk:
                            best, best_chunk = p, cn
                if best is not None:
                    return best
            return None
        except Exception:
            return None

    def search_by_concept(self, query: str, collection: str = "CodeFunction", limit: int = 5, detail: str = "auto", hook_format: bool = False, anchor: str = None, exclude_file: str = None, transcript: str = None):
        """Semantic search for code by concept.

        P1-D (2026-05-08): fan out across ``self.project`` + every granted
        peer (``self.peers``). Each
        per-collection query over-fetches ``2*limit`` candidates (the
        shared-pipeline pool, matching the MCP); results are merged and
        ranked by the shared pipeline before truncation.

        v0.2.72 (P1/P2/P4 CLI parity): ranking runs through the SHARED
        ``run_code_retrieval_pipeline`` (weaviate_mcp.code_ranking) with the
        SAME adapter factories (`make_code_collapse_fn` / `make_code_tier_fn`
        from weaviate_mcp.server) and the SAME per-slot floor resolution the
        MCP uses — two-stage floor + relationship rerank + multi-chunk
        collapse + score-tier allocation. Rendering matches the MCP loop:
        pipeline-tiered candidates go through `_format_code_result_by_tier`
        (1/3/7-chunk assembly); explicit detail goes through the rank-based
        `_format_code_result_by_rank`.

        detail:
          "auto"   — score-tier verbosity from the shared pipeline's tier_fn
                     (summary / single_chunk / three_chunks / full per score)
          "titles" — metadata refs for every result
          "full"   — full untruncated for every result

        anchor: edited file path OR symbol full_name (the hook path passes
          this). Resolved to the anchor entity's Weaviate props and passed as
          ``anchor_props`` so the pipeline's relationship boost (call-linked /
          same-module / shared-type — code_ranking.rerank_score) fires
          relative to it. None / unresolvable → anchor_props=None → pure
          semantic ordering, byte-identical to a direct MCP call. That is
          data, not behaviour — the pipeline code is identical either way.

        exclude_file (B2, design audit): drop candidates whose source file IS
          this path BEFORE the pipeline trims to `limit`. The Read/Edit hook
          passes the edited file as BOTH anchor and exclude — the anchor's
          +0.03 same-file boost used to promote the edited file's own entities
          into the top-2, and the hook's old line-wise `grep -v` then stripped
          only their header lines, leaving orphaned body lines. Filtering here
          (pre-trim, on the normalized candidates — the pipeline itself stays
          pure) keeps the trimmed top-K full of OTHER files' context. The MCP
          body has no exclude concept (no edited-file context on a direct
          tool call) — documented there as deliberately N/A, not drift.

        hook_format: when True, emit a stable per-result header line
          'CODE: <full_name> | <collection> | distance=<d>' (with optional
          ' | source=<peer>' suffix for cross-tenant fan-out) and skip the
          human banner. The pre-edit hook uses this header to dedup repeat
          injections by entity name across a session via the regex
          ``^(KG|CODE):\\ (.+)$``. Body lines follow as ordinary indented
          content; blank lines separate blocks.

        transcript (WP-E, v0.2.92): optional path to the live JSONL
          transcript. Only the EMBEDDED vector is affected — the raw
          ``query`` string keeps flowing to the banner, the no-results line,
          and the retrieval telemetry unchanged (never persist enriched or
          thinking text). See ``vco_lib.query_enrichment.build_query`` for
          the shared enrich-or-cap decision (one home, also used by the KG
          hook leg in ``rl_kg_search.py``).
        """
        # WP-E query-budget SSOT: enrich a SHORT query by walking backwards
        # through the agent's own prior output (never tool payloads), or cap
        # an OVERSIZED one via the EXISTING query_chunking machinery — never
        # both (build_query's own budget gate picks one). The embedding-model
        # list is THIS CLI's own resolved code model — never invented — so
        # the budget matches the vector actually generated below.
        effective_query = query
        try:
            _svc = _get_or_create_embedding_service()
            if _svc is not None:
                _code_model = _svc.code_model_id
            else:
                # No service: lean install, or no embedding backend reachable
                # (the case NoEmbeddingBackendError names). Fall back to the
                # SHARED default so the budget still matches the model the
                # embed path will use — never a literal invented here.
                from vco_lib.embedding_service import (
                    DEFAULT_CODE_MODEL as _code_model,
                )
            from vco_lib.query_enrichment import build_query as _build_query

            effective_query = _build_query(
                query, transcript_path=transcript, embedding_models=[_code_model]
            ).text

            from claude_mcp_servers.rl_client import query_chunking as _qc

            if _qc.is_oversized(effective_query, _code_model):
                # Oversized even unenriched (or enrichment made no
                # difference — build_query never enriches when there is no
                # budget room): cap via the shared chunker's FIRST chunk.
                # This CLI has no multi-chunk-retrieve/union wiring for code
                # graph — that path (query_chunking.combine_codegraph_results)
                # is deliberately reserved scaffolding until a real
                # oversized-codegraph-query surface needs it; a single-chunk
                # cap mirrors search_knowledge.py's existing truncation shape
                # instead of half-wiring the reserved union path.
                _chunks = _qc.chunk_query(effective_query, _code_model)
                if _chunks:
                    effective_query = _chunks[0]
                    print(
                        f"⚠️  Query truncated to fit {_code_model}'s budget",
                        file=sys.stderr,
                    )
        except Exception as _exc:  # noqa: BLE001 — enrichment is best-effort
            print(f"⚠️  Query enrichment skipped: {_exc}", file=sys.stderr)
            effective_query = query

        from vco_lib.embed_outage import EmbeddingBackendUnavailable, hook_unavailable_line

        try:
            query_embedding = generate_code_embedding(effective_query)
        except EmbeddingBackendUnavailable as exc:
            # Loud (owner ruling 2026-10-10): one visible line for a hook,
            # the full text + a non-zero exit for the CLI.
            if hook_format:
                print(hook_unavailable_line("code"))
                return
            print(f"❌ {exc}", file=sys.stderr)
            raise SystemExit(1) from exc

        try:

            # Build per-(collection_name, project_filter_value) fan-out
            # list. Self comes first; peers in grant order, deduplicated.
            pairs = _code_graph_collections_to_query(
                self_project=self.project or "",
                bases=(collection,),
                peers=self.peers,
            )

            # Header emit MOVED to AFTER `top` is built — see below.
            # v0.2.21 (audit fix, 2026-05-20): emitting the banner BEFORE
            # the query means a zero-result run still prints the
            # "🔍 Semantic search... Project filter: X" header, which the
            # pre-edit hook captures into $CODE_RESULT and treats as a
            # non-empty result (HAS_CODE=1), bypassing its own 0-result
            # short-circuit and injecting useless context every Edit.
            # See docs/HOOK_TOKEN_AUDIT_2026-05-20.md §3 and the
            # query_code_graph.py side of the fix.

            # Fan-out: query each (collection, filter) pair, merge into one
            # candidate pool. v0.2.72 (P1/P2): over-fetch 2N per collection so
            # the shared `run_code_retrieval_pipeline` has a pool to floor-cull
            # + rerank + collapse before trimming to `limit`. Matches the MCP
            # over-fetch (server.py::search_code_graph).
            _fetch_limit = max(1, 2 * limit)
            merged: list[tuple[float, str, object]] = []  # (distance, source_label, obj)
            for coll_name, project_filter in pairs:
                try:
                    coll = self.client.collections.get(coll_name)
                except Exception:
                    # Peer never indexed this base — skip silently.
                    continue
                # R2-6: request the stored node vector for the active code slot
                # (include_vector). This lets the retrieval-telemetry emitter's
                # fast-path carry each node's ``n_emb`` for FREE — so the
                # code_hook/code_cli events are trainable WITHOUT the emitter
                # having to re-embed each vector-less node one-by-one on this
                # synchronous hook path (the "lock on retrieval" hazard). The
                # emitter's re-embed recovery is now the rare residual it was
                # designed to be (cold-fetch races), bounded by a per-emit budget.
                _code_slot = _active_code_vector_slot()
                nv_kwargs = dict(
                    near_vector=query_embedding,
                    limit=_fetch_limit,
                    return_metadata=MetadataQuery(distance=True),
                    target_vector=_code_slot,
                    include_vector=[_code_slot],
                )
                if project_filter:
                    nv_kwargs["filters"] = Filter.by_property("project").equal(project_filter)
                try:
                    response = coll.query.near_vector(**nv_kwargs)
                except Exception:
                    # Collection exists but query failed (e.g. wrong
                    # vector dim from a stale schema). Skip and keep
                    # going so peer issues don't break self queries.
                    continue
                for obj in response.objects:
                    distance = obj.metadata.distance if obj.metadata.distance is not None else 1.0
                    merged.append((distance, project_filter or "", obj))

            # v0.2.72 (P1/P2/P3/P4 CLI parity): normalise the fan-out into the
            # shared candidate shape and run the SAME
            # `run_code_retrieval_pipeline` the MCP calls
            # (server.py::search_code_graph) with the SAME adapter factories —
            # two-stage per-slot floor (retrieval 0.16 / post-rerank 0.22 for
            # CodeSage) + relationship rerank + multi-chunk collapse +
            # score-tier allocation — then trim to `limit`. This replaced the
            # v0.2.21/v0.2.70 single-stage floor break-loop; floor history
            # lives in weaviate_mcp/code_ranking.py. The ONLY per-surface
            # difference is `anchor_props`: the hook path passes a resolved
            # anchor entity (edited file / grep symbol) so the P2 relationship
            # boost fires; a direct MCP call passes None. That is data, not
            # behaviour — the pipeline code is identical (the hard
            # non-divergence invariant).
            candidates: list[dict] = []
            for distance, source, obj in merged:
                cand = {
                    "_c": collection,
                    "_s": max(0.0, 1.0 - distance),
                    "_d": distance,
                    "_p": obj.properties,
                    "_src": source,
                }
                # R2-6: attach the stored node vector (fetched via include_vector
                # above) as ``n_emb`` so the telemetry emitter's fast-path uses it
                # directly instead of re-embedding. ``obj.vector`` is a
                # dict[slot -> vector] for named-vector collections; pull the
                # active code slot only. Soft-fail: a missing/oddly-shaped vector
                # just leaves the candidate without ``n_emb`` (the emitter's
                # bounded recovery then handles the rare residual).
                try:
                    _v = getattr(obj, "vector", None)
                    if isinstance(_v, dict):
                        _slot_vec = _v.get(_code_slot)
                    elif isinstance(_v, list):
                        _slot_vec = _v
                    else:
                        _slot_vec = None
                    if _slot_vec:
                        cand["n_emb"] = list(_slot_vec)
                except Exception:
                    pass
                candidates.append(cand)

            # B2 (design audit): cull the excluded file's own entities BEFORE
            # the pipeline (pre-trim), so the +0.03 same-file anchor boost
            # cannot fill the top-K with the file being edited. Pipeline stays
            # pure — this is caller-side candidate normalisation. Matching is
            # separator-normalised and boundary-aware so an absolute editor
            # path still culls the analyzer's repo-relative file_path.
            if exclude_file:
                _ex = str(exclude_file).replace("\\", "/").strip()

                def _is_excluded(props: dict) -> bool:
                    fp = (props.get("file_path") or props.get("path") or "")
                    fp = str(fp).replace("\\", "/")
                    if not fp or not _ex:
                        return False
                    return (
                        fp == _ex
                        or _ex.endswith("/" + fp)
                        or fp.endswith("/" + _ex)
                    )

                candidates = [
                    c for c in candidates if not _is_excluded(c.get("_p") or {})
                ]

            try:
                _slot = _active_code_vector_slot()
            except Exception:
                _slot = "codesage_embed"

            anchor_props = self._resolve_anchor_props(anchor) if anchor else None

            # Score-tier allocation only runs in "auto" mode; explicit detail
            # values want uniform output, so we skip the budget allocator and
            # let the format loop honour `detail` directly (tier_fn=None → no
            # `_tier` set). Same rule as the MCP. F4 (pre-gate audit): the
            # tier `min` gate DERIVES from the resolved post-rerank floor so a
            # GUI/env floor override changes what renders in auto mode —
            # identical wiring in the MCP (the hard invariant).
            _post_floor = resolve_post_rerank_floor(_slot)
            _tier_fn = make_code_tier_fn(min_gate=_post_floor) if detail == "auto" else None
            survivors = run_code_retrieval_pipeline(
                candidates,
                retrieval_floor=resolve_retrieval_floor(_slot),
                post_rerank_floor=_post_floor,
                anchor_props=anchor_props,
                limit=limit,
                collapse_fn=make_code_collapse_fn(),
                tier_fn=_tier_fn,
                key_fields=("file_path", "full_name"),
            )

            # v0.2.73 RL-2: the CLI (and the pre-edit hooks routing through
            # it) now emits code retrieval telemetry via the SAME shared
            # server helper the MCP uses — one emit home, no divergence.
            # Soft-fail: telemetry never breaks the search.
            try:
                from weaviate_mcp.server import _emit_code_retrieval_telemetry

                _emit_code_retrieval_telemetry(
                    query=query,
                    query_emb=query_embedding,
                    survivors=survivors,
                    limit=limit,
                    slot=_slot,
                    task_type="code_hook" if hook_format else "code_cli",
                    retrieval_floor=resolve_retrieval_floor(_slot),
                    post_rerank_floor=_post_floor,
                    anchor_present=anchor_props is not None,
                    scope=collection,
                )
            except Exception:
                pass

            # Rebuild `top` in the (distance, source, candidate) shape the
            # downstream banner + format loop consume. `_src` / `_d` were
            # preserved through the pipeline (it never strips caller keys).
            top = [(c.get("_d", 1.0), c.get("_src", ""), c) for c in survivors]

            # What another project's rows must also be asked for, and the rows
            # it lets this one see (raises when that cannot be known: the
            # fetchers below then show no neighbour).
            def _access_ask(coll_obj, project: str) -> list:
                return [] if project == (self.project or "") else access_ask(coll_obj)

            def _neighbours(rows, project: str) -> list:
                return _filter_cross_project_access(
                    list(rows), is_self=project == (self.project or ""))

            # Sibling fetcher: closes over self.client so the shared helper
            # stays Weaviate-agnostic. Only invoked for top-2 ranks in auto
            # mode by `_format_code_result_by_rank`. `project` is the one the
            # hit comes from, as in the MCP.
            def _sibling_fetcher(file_path: str, hit_start_line: int, max_total: int, exclude_full_name: str, *, project: str) -> list[dict]:
                if not file_path or max_total <= 1:
                    return []
                try:
                    fn_coll = self.client.collections.get(_collection_name("CodeFunction", project))
                    cls_coll = self.client.collections.get(_collection_name("CodeClass", project))
                except Exception:
                    return []
                collected = []  # (start_line, c_name, properties)
                for coll_obj, c_name in ((fn_coll, "CodeFunction"), (cls_coll, "CodeClass")):
                    try:
                        # v0.2.102 L5: EXACT-path-confirmed rows through the ONE
                        # shared home — `file_path` is word-TOKENIZED, so the
                        # old `Equal` also returned other files' token-superset
                        # rows (a/b.py → a/b/c.py) into the sibling window.
                        # v0.2.46 V46-D: limit=64 is an intentional top-N cap
                        # (siblings are sorted by proximity AFTER the fetch).
                        # We don't emit a per-call truncation signal here
                        # because the caller (`_format_code_result_by_rank`)
                        # already only uses up to `max_total - 1` results.
                        SIBLING_FETCH_LIMIT = 64
                        sib_rows = confirmed_entity_rows(
                            coll_obj, filter_cls=Filter, project=project,
                            file_path=file_path,
                            max_matches=SIBLING_FETCH_LIMIT,
                            return_properties=[*_bounded_read.SIBLING_PROPERTIES,
                                               *_access_ask(coll_obj, project)],
                        )
                        for obj in _neighbours(sib_rows, project):
                            sp = obj.properties or {}
                            if sp.get("full_name") == exclude_full_name:
                                continue
                            sl = sp.get("start_line")
                            try:
                                sl_int = int(sl) if sl is not None else 0
                            except (TypeError, ValueError):
                                sl_int = 0
                            collected.append((sl_int, c_name, sp))
                    except Exception:
                        continue
                if not collected:
                    return []
                collected.sort(key=lambda t: abs(t[0] - hit_start_line))
                picked = collected[: max_total - 1]
                picked.sort(key=lambda t: t[0])
                siblings = []
                for sl_int, c_name, sp in picked:
                    ref = _format_code_result_ref(c_name, sp)
                    ref["sibling"] = True
                    ref["start_line"] = sl_int
                    ref["collection"] = c_name
                    siblings.append(ref)
                return siblings

            # v0.2.21 audit fix: emit the per-result banner ONLY when there
            # is at least one result. The pre-fix code emitted the
            # "🔍 Semantic search... Project filter: X / Found 0 results:"
            # block BEFORE the query ran, so even zero-result runs produced
            # non-empty stdout — the pre-edit hook's HAS_CODE=0 guard then
            # never fired and every Edit injected ~300 bytes of useless
            # "Found 0 results" context.
            #
            # For zero-result runs we now emit a SHORT identifying line
            # (one for hook-format, one human-readable). This is deliberate
            # over emitting nothing: per user direction 2026-05-20,
            # "multiple empty might be worse than multiple short texts to
            # let [the model] understand where it's coming from". The
            # model sees the hook fired AND knows the search scope, so it
            # can judge whether the absence of results is meaningful for
            # the task at hand. Cost: ~50-80 bytes per Edit vs ~300 bytes
            # for the pre-fix banner-on-empty, vs 0 bytes for full
            # suppression that would leave the model wondering.
            if not hook_format:
                if top:
                    print(f"\n🔍 Semantic search in {collection}: '{query}'  (detail={detail})")
                    if self.project:
                        peer_count = len(pairs) - 1
                        if peer_count > 0:
                            peer_names = ", ".join(p_filter for _, p_filter in pairs[1:] if p_filter)
                            print(f"   Project filter: {self.project} (+ {peer_count} peer(s): {peer_names})")
                        else:
                            print(f"   Project filter: {self.project}")
                    print(f"   Found {len(top)} results:\n")
                else:
                    # One short line, no banner block, so caller (human or
                    # hook) sees the search WAS attempted and its scope.
                    proj_part = f" project={self.project}" if self.project else ""
                    print(f"   No matches in {collection} for '{query}'{proj_part}")
            else:
                # --hook-format path. On empty, emit a single stable-format
                # line the pre-edit hook can capture; its in-session dedup
                # keyed by "title" treats this as a normal entry and so
                # rate-limits identical (collection, project, query) tuples.
                # Distinct (collection, project, query) → distinct dedup
                # keys → unique short lines reach the model.
                if not top:
                    proj_part = f" | project={self.project}" if self.project else ""
                    print(f"CODE: no-results | collection={collection}{proj_part} | query='{query}'")

            # Code-chunk fetcher: closes over self.client so the shared tier formatter stays Weaviate-agnostic. Mirrors the MCP's
            # `_fetch_code_chunks` closure (keys on full_name — code's node
            # identity; CodeFunction + CodeClass are the only chunked code
            # collections). Returns [] on any failure or for a single-chunk
            # entity; only invoked for the three_chunks / full tiers.
            def _code_chunk_fetcher(full_name: str, hit_chunk: int, total: int, max_chunks: int, file_path: str = "", *, project: str) -> list[dict]:
                # C-8 (v0.2.75 P2b): `file_path` scopes the fetch to the winning
                # row's source file — two same-`full_name` entities in different
                # files cannot interleave chunk bodies. Empty preserves the
                # pre-fix full_name+project filter. MUST MATCH the MCP's
                # `_fetch_code_chunks` (server.py) — CLI≡MCP parity.
                if not full_name or total <= 1 or max_chunks <= 1:
                    return []
                collected_chunks: list[tuple[int, dict]] = []
                for base in ("CodeFunction", "CodeClass"):
                    try:
                        coll_obj = self.client.collections.get(_collection_name(base, project))
                        # v0.2.102 L5: EXACT-confirmed rows through the ONE
                        # shared home (`confirmed_entity_rows`) — MUST MATCH
                        # the MCP's `_fetch_code_chunks`, which calls the same
                        # helper (CLI≡MCP parity; a token-superset sibling can
                        # interleave chunk bodies on neither surface).
                        resp_rows = confirmed_entity_rows(
                            coll_obj, filter_cls=Filter, project=project,
                            full_name=full_name, file_path=file_path,
                            max_matches=max(total, max_chunks) + 4,
                            return_properties=[*_bounded_read.chunk_properties(base),
                                               *_access_ask(coll_obj, project)],
                        )
                        for obj in _neighbours(resp_rows, project):
                            cp = obj.properties or {}
                            cn = cp.get("chunk_num", 0) or 0
                            try:
                                collected_chunks.append((int(cn), cp))
                            except (TypeError, ValueError):
                                collected_chunks.append((0, cp))
                    except Exception:
                        continue
                if not collected_chunks:
                    return []
                # Centre a window of max_chunks around the hit, ordered by chunk_num.
                collected_chunks.sort(key=lambda t: abs(t[0] - (hit_chunk or 0)))
                picked = collected_chunks[:max_chunks]
                picked.sort(key=lambda t: t[0])
                return [cp for _, cp in picked]

            # Render each survivor through the shared helpers — SAME split as
            # the MCP loop: in "auto" mode every candidate carries a `_tier`
            # (from the shared pipeline's tier_fn) → score-tier renderer
            # (`_format_code_result_by_tier`, 1/3/7-chunk assembly); explicit
            # "titles"/"full" (tier_fn was None → no `_tier`) → the rank-based
            # formatter honours `detail` uniformly. i is 0-based for the
            # helper; human output uses 1-based numbering.
            for i, (distance, source, cand) in enumerate(top):
                props = cand.get("_p") or {}
                score = cand.get("_s", 0.0)
                tier = cand.get("_tier")
                if tier is not None:
                    rendered = _format_code_result_by_tier(
                        props,
                        cand.get("_c", collection),
                        tier,
                        score=score,
                        distance=distance,
                        chunk_fetcher=_row_project_fetcher(
                            cand, self.project, _code_chunk_fetcher,
                        ),
                    )
                else:
                    rendered = _format_code_result_by_rank(
                        props,
                        cand.get("_c", collection),
                        rank=i,
                        detail=detail,
                        score=score,
                        distance=distance,
                        sibling_fetcher=_row_project_fetcher(
                            cand, self.project, _sibling_fetcher,
                        ),
                    )
                # Source-project annotation for fan-out clarity. Empty
                # for self-only queries (the pre-P1-D shape).
                src_label = ""
                src_suffix = ""
                if self.project and source and source != self.project:
                    src_label = f"  [peer:{source}]"
                    src_suffix = f" | source={source}"
                self._print_code_result(
                    rendered, rank=i, hook_format=hook_format,
                    src_label=src_label, src_suffix=src_suffix,
                )

        except Exception as e:
            print(f"❌ Search error: {e}", file=sys.stderr)
            if hook_format:
                raise  # HR-1: an errored lookup is not an empty answer

    @staticmethod
    def _print_code_result(rendered: dict, rank: int, hook_format: bool,
                           src_label: str = "", src_suffix: str = "") -> None:
        """Print one rank-tier-formatted code-graph result.

        Both surfaces (hook + human) walk the same rendered dict so the
        body content is identical; only the per-block header differs.

        Hook format: ``CODE: <full_name> | <collection> | distance=<d>``
        first line (with optional ``| source=<peer>`` suffix), body lines
        indented two spaces, terminating blank line. The pre-edit hook
        regex ``^(KG|CODE):\\ (.+)$`` matches the header; indented body
        lines fall through to the block-content accumulator.

        Human format: ``<rank>. <full_name>`` with optional ``[peer:<src>]``
        and similarity / tier annotation, body lines indented three
        spaces, terminating blank line.
        """
        collection = rendered.get("collection", "")
        tier = rendered.get("tier", "ref")
        score_str = rendered.get("score", "")
        distance_str = rendered.get("distance", "")

        # Identifier for the dedup key: full_name when present, else the
        # closest substitute per collection. Mirrors the MCP _format_ref
        # priorities so the dedup key is stable across surfaces.
        full_name = rendered.get("full_name", "")
        if not full_name:
            if collection == "CodeModule":
                full_name = rendered.get("path", "Unknown")
            elif collection in ("CodeAPI", "CodeInteraction"):
                ep = rendered.get("endpoint", "")
                method = rendered.get("method", "")
                full_name = f"{method} {ep}".strip() or rendered.get("interaction_type", "Unknown")
            else:
                full_name = "Unknown"

        if hook_format:
            # v0.2.70 Stream E: append a "| src=<file_path>" trailer (LAST
            # field) so the shared seen-store can suppress a CODE block whose
            # source the model already Read explicitly (reads-ledger match). The
            # seen-store extracts the src via the last "| src=" occurrence, so it
            # MUST be last. Empty file_path -> no src trailer (key-only dedup).
            _fp = rendered.get("file_path", "") or ""
            _src_trailer = f" | src={_fp}" if _fp else ""
            print(f"CODE: {full_name} | {collection} | distance={distance_str}{src_suffix}{_src_trailer}")
            CodeGraphQuery._print_body(rendered, indent="  ", hook_format=True)
            # Blank line terminates the block (matches the KG block
            # contract that pre-edit-context-inject.sh _filter_seen
            # parses).
            print()
        else:
            similarity = 0.0
            try:
                similarity = 1.0 - float(distance_str) if distance_str else 0.0
            except (TypeError, ValueError):
                similarity = 0.0
            tier_suffix = f"  [tier={tier}]"
            print(f"{rank + 1}. {full_name}{src_label}{tier_suffix}")
            print(f"   Distance: {distance_str} (similarity: {similarity:.3f}, score: {score_str})")
            if tier == "ref":
                print()
                return
            CodeGraphQuery._print_body(rendered, indent="   ", hook_format=False)
            print()

    @staticmethod
    def _print_identity_extras(rendered: dict, indent: str) -> None:
        """v0.2.73 M2/M4: print the sidecar one-liner + analyzer fan-in count.

        The shared formatter (weaviate_mcp.server ``_format_code_result_by_*``)
        already populated the fields; the CLI only prints them — no logic here
        (the CLI/MCP non-divergence invariant). Absent fields → no lines
        (older rows / missing sidecar keep the pre-M2 output). Shared by the
        CodeFunction and CodeClass branches of ``_print_body``.
        """
        one_liner = rendered.get("one_liner", "")
        if one_liner:
            print(f"{indent}One-liner: {one_liner}")
        n_callers = rendered.get("n_callers")
        if n_callers is not None:
            print(f"{indent}Callers: {n_callers}")

    @staticmethod
    def _print_body(rendered: dict, indent: str, hook_format: bool) -> None:
        """Render the per-collection body section of a code-graph result.

        Uses the same fields the shared helper populates so the output
        is byte-identical between MCP JSON consumers and CLI human
        consumers (after stripping the prefix). Sibling rows render
        underneath the seed for top-2 ranks.
        """
        collection = rendered.get("collection", "")
        if collection == "CodeFunction":
            sig = rendered.get("signature", "")
            if sig:
                print(f"{indent}Signature: {sig}")
            CodeGraphQuery._print_identity_extras(rendered, indent)
            doc = rendered.get("doc", "")
            if doc:
                if hook_format:
                    print(f"{indent}Doc: {doc}")
                else:
                    snippet = doc[:200] + ("..." if len(doc) > 200 else "")
                    print(f"{indent}Doc: {snippet}")
            # B1 (design audit): the summary tier carries its content under
            # `summary` — previously only the CodeModule branch printed it,
            # so summary-tier functions rendered as a bare header (content
            # silently dropped on the CLI while the MCP JSON carried it).
            # Skip when identical to the doc already printed above (R1 makes
            # the summary tier prefer doc — avoid the duplicate line).
            summary = rendered.get("summary", "")
            if summary and summary != doc:
                if hook_format:
                    print(f"{indent}Summary: {summary}")
                else:
                    snippet = summary[:400] + ("..." if len(summary) > 400 else "")
                    print(f"{indent}Summary: {snippet}")
            loc = rendered.get("location", "")
            if loc:
                print(f"{indent}Location: {loc}")
            body = rendered.get("function_body", "")
            if body and hook_format:
                print(f"{indent}Body:")
                for body_line in body.splitlines():
                    print(f"{indent}  {body_line}")
        elif collection == "CodeClass":
            sig = rendered.get("signature", "")
            if sig:
                print(f"{indent}Signature: {sig}")
            CodeGraphQuery._print_identity_extras(rendered, indent)
            doc = rendered.get("doc", "")
            if doc:
                if hook_format:
                    print(f"{indent}Doc: {doc}")
                else:
                    snippet = doc[:200] + ("..." if len(doc) > 200 else "")
                    print(f"{indent}Doc: {snippet}")
            # B1: same summary-tier rendering as the CodeFunction branch.
            summary = rendered.get("summary", "")
            if summary and summary != doc:
                if hook_format:
                    print(f"{indent}Summary: {summary}")
                else:
                    snippet = summary[:400] + ("..." if len(summary) > 400 else "")
                    print(f"{indent}Summary: {snippet}")
            method_count = rendered.get("method_count")
            if method_count is not None:
                print(f"{indent}Methods: {method_count} methods")
            loc = rendered.get("location", "")
            if loc:
                print(f"{indent}Location: {loc}")
            body = rendered.get("class_body", "")
            if body and hook_format:
                print(f"{indent}Body:")
                for body_line in body.splitlines():
                    print(f"{indent}  {body_line}")
        elif collection == "CodeModule":
            path = rendered.get("path", "")
            if path:
                print(f"{indent}Path: {path}")
            lang = rendered.get("language", "")
            loc = rendered.get("loc", 0)
            if lang or loc:
                print(f"{indent}Language: {lang}, LOC: {loc}")
            summary = rendered.get("summary", "")
            if summary:
                if hook_format:
                    print(f"{indent}Summary: {summary}")
                else:
                    snippet = summary[:200] + ("..." if len(summary) > 200 else "")
                    print(f"{indent}Summary: {snippet}")
        elif collection == "CodeAPI":
            ep = rendered.get("endpoint", "")
            method = rendered.get("method", "")
            if ep or method:
                print(f"{indent}Endpoint: {method} {ep}".rstrip())
            desc = rendered.get("description", "")
            if desc:
                if hook_format:
                    print(f"{indent}Description: {desc}")
                else:
                    snippet = desc[:200] + ("..." if len(desc) > 200 else "")
                    print(f"{indent}Description: {snippet}")
        elif collection == "CodeInteraction":
            itype = rendered.get("interaction_type", "")
            direction = rendered.get("direction", "")
            if itype or direction:
                print(f"{indent}Type: {itype} | {direction}")
            proto = rendered.get("protocol", "")
            ep = rendered.get("endpoint", "")
            if proto or ep:
                print(f"{indent}{proto} -> {ep}")
            confidence = rendered.get("confidence", "")
            if confidence:
                print(f"{indent}Confidence: {confidence}")
            desc = rendered.get("description", "")
            if desc:
                if hook_format:
                    print(f"{indent}Description: {desc}")
                else:
                    snippet = desc[:200] + ("..." if len(desc) > 200 else "")
                    print(f"{indent}Description: {snippet}")

        # Sibling rows: only present for top-2 ranks in auto mode. Render
        # as one indented line each so the pre-edit hook treats them as
        # body content of the parent CODE: block.
        siblings = rendered.get("siblings") or []
        if siblings:
            print(f"{indent}Siblings ({len(siblings)}):")
            for sib in siblings:
                sib_coll = sib.get("collection", "")
                sib_name = (
                    sib.get("full_name")
                    or sib.get("path")
                    or sib.get("endpoint", "")
                )
                start_line = sib.get("start_line", "?")
                print(f"{indent}  - [{sib_coll}] {sib_name} (line {start_line})")

    def find_similar(self, reference_name: str, collection: str = "CodeFunction", limit: int = 5):
        """Find code similar to reference."""
        try:
            coll = self.client.collections.get(self._coll(collection))

            # Get reference object — v0.2.102 L5: exact-then-tolerant
            # identity (ONE shared home); a token-superset sibling
            # (`foo.bar` → `foo.bar_baz`) can no longer seed the similarity.
            ref_query = SimpleNamespace(objects=code_identity_rows(
                coll, "full_name", reference_name, "",
                filter_cls=Filter, tolerant_limit=1,
                return_properties=_bounded_read.similarity_reference_properties(collection),
            ))

            if not ref_query.objects:
                print(f"❌ Reference '{reference_name}' not found in {collection}")
                return

            ref_obj = ref_query.objects[0]

            # Find similar.
            #
            # v0.2.101: this is a code→code similarity search, so embed the
            # reference entity's CODE as a QUERY in the code space with the
            # code_similarity task wording, then search by vector. Falls back
            # to Weaviate's ``near_object`` (the object's own stored vector, no
            # query embed) whenever no embedding backend is available, the
            # entity carries no body, or the vector search cannot run — so the
            # command keeps working on a half-migrated install.
            #
            # v0.2.102 W6-Z3: weaviate v4 ONLY. ``coll.query.near_vector`` /
            # ``near_object`` EXECUTE on call and return a ``QueryReturn``
            # (``.objects``); the project filter is the ``filters=`` kwarg and
            # the distance needs ``return_metadata`` — exactly the working
            # ``search`` path above. The pre-v0.2.102 body chained the v3
            # builder (``.where()`` / ``.do()``), which a ``QueryReturn`` does
            # not have, so every call failed. ``base_kwargs`` is the ONE place
            # the shared kwargs are built, for BOTH legs. Every code collection
            # carries several named vectors, so Weaviate refuses a vector query
            # without ``target_vector`` — both legs name the slot.
            base_kwargs: dict = dict(
                limit=limit + 1,
                return_metadata=MetadataQuery(distance=True),
            )
            if self.project:
                base_kwargs["filters"] = Filter.by_property("project").equal(self.project)

            response = None
            slot = ""
            svc = _get_or_create_embedding_service()
            if svc is not None:
                slot = _active_code_vector_slot()
                ref_text = _reference_code_text(dict(ref_obj.properties or {}))
                if ref_text:
                    try:
                        from weaviate_mcp.chunking import QUERY_TASK_CODE_SIMILARITY

                        vec = svc.embed_code_query(
                            ref_text, task=QUERY_TASK_CODE_SIMILARITY
                        )
                        if vec:
                            # Called INSIDE the try: ``near_vector`` can fail
                            # at EXECUTION time (a dimension/slot mismatch
                            # against the collection's named vector), and that
                            # must fall back to ``near_object`` rather than
                            # fail a call that used to succeed (v0.2.101 SF-2).
                            response = coll.query.near_vector(
                                near_vector=vec, target_vector=slot, **base_kwargs
                            )
                    except Exception as e:
                        print(
                            f"⚠️  query-vector similarity unavailable ({e}); "
                            f"falling back to near_object",
                            file=sys.stderr,
                        )
                        response = None
            if response is None:
                if not slot:
                    # No embedding service → the active slot is unknown. Use
                    # the slot the REFERENCE itself is stored in, but only when
                    # that is unambiguous (exactly one populated slot): a
                    # stored-vector comparison inside one slot never mixes
                    # models. Anything else fails loudly — never a guess.
                    slot = _single_populated_slot(coll, ref_obj.uuid)
                    if not slot:
                        from vco_lib.embed_outage import query_unavailable

                        raise query_unavailable(
                            "code", None,
                            construction_error=_embedding_construction_error,
                        )
                response = coll.query.near_object(
                    near_object=ref_obj.uuid, target_vector=slot, **base_kwargs
                )

            # Format and print results (the reference itself is excluded).
            others = [o for o in response.objects if o.uuid != ref_obj.uuid]
            print(f"\n🔍 Finding code similar to: '{reference_name}'")
            print(f"   Found {len(others)} similar items:\n")

            for i, obj in enumerate(others, 1):
                props = obj.properties
                distance = obj.metadata.distance if obj.metadata.distance is not None else -1.0
                similarity = 1.0 - distance if distance >= 0 else 0.0

                print(f"{i}. {props.get('full_name')}")
                print(f"   Similarity: {similarity:.3f} (distance: {distance:.3f})")
                print(f"   Signature: {props.get('signature')}")
                if props.get('doc'):
                    print(f"   Doc: {props.get('doc')[:100]}...")
                print()

        except Exception as e:
            print(f"❌ Error finding similar code: {e}", file=sys.stderr)

    def query_structure(self, query_type: str, target: str,
                        hook_format: bool = False,
                        indexed_revision: bool = False,
                        source_file: Optional[str] = None):
        """Structural query (dependencies, callers, etc.).

        v0.2.101 WP-B2: ``hook_format`` emits the compact CODE:-row block
        for injection surfaces (symbol + file:line ONLY, never bodies; ≤5
        rows; ≤5 items per row, honest (+N) truncation). ``indexed_revision``
        prepends the ``CODE-REV:`` stamp so the router can stay SILENT when
        the ref being read (``git show <rev>``) does not match the graph's
        revision (wave-4 caveat (a)). ``source_file`` enables the
        same-language identity check (cross-language only on an exact
        full_name equality — kills the WP-03b wrong-language hit class).
        All three default off: interactive CLI behaviour is unchanged.
        ``callers`` in hook format is not here: :meth:`hook_callers`.
        """
        stamp = None
        if hook_format and indexed_revision:
            stamp = compute_indexed_revision(str(_calling_project_root()))
        try:
            if query_type == "dependencies":
                # Module imports
                coll = self.client.collections.get(self._coll("CodeModule"))
                # v0.2.102 L5: exact-then-tolerant module-path identity (the
                # ONE shared home) — a tokenized `Equal + limit=1` could
                # answer for `src/a_b.py` when asked for `src/a.py`.
                dep_rows = _structure_identity_rows(
                    coll, "path", target, "query_structure.dependencies",
                    tolerant_limit=1,
                    return_properties=["path", "language"],
                    return_references=_structure_reference("imports"),
                )
                response = SimpleNamespace(objects=dep_rows)

                if not response.objects:
                    if hook_format:
                        return
                    print(f"❌ Module '{target}' not found")
                    return

                # Two DIFFERENT guards, both required — v0.2.70 C1c added only
                # the first, which is why this branch stayed broken on the
                # SUCCESS path until v0.2.92:
                #   1. `references` is None when the object carries no linked
                #      refs — guard before .get to avoid 'NoneType' has no
                #      attribute 'get'. Soft-fall to an empty dict.
                #   2. when a link DOES resolve, `.get()` hands back a
                #      `_CrossReference`, NOT a list. Verified on
                #      weaviate-client 4.21.0: `len()` and `iter()` both raise
                #      TypeError (and `bool()` is always True, so an `if refs:`
                #      guard looks fine while doing nothing), so the
                #      `len(imports)` line below crashed BEFORE the loop was
                #      ever reached. The targets live on `.objects`;
                #      normalize_reference_targets is the shared home for that.
                # The dedup matches the MCP: the analyzer stored one beacon per
                # discovered edge per analyze, so a re-analyzed repo carries
                # duplicate beacons for one edge (live data: 1518 `imports`
                # beacons on a single module). Printing them raw answers "what
                # does X import?" with N copies of the same path.
                _refs = response.objects[0].references or {}
                imports = filter_compatible_import_rows(
                    response.objects[0].properties,
                    dedup_ref_targets(
                        normalize_reference_targets(_refs.get("imports")), ("path",)
                    ),
                )

                if hook_format:
                    entities = [{
                        "full_name": target, "kind": "module", "rel": "imports",
                        "items": [str(i.properties.get("path") or "") for i in imports],
                    }]
                    block = format_structure_hook_block(
                        query_type, target,
                        filter_same_language(entities, target, source_file),
                        revision_stamp=stamp)
                    if block:
                        print(block, end="")
                    return

                print(f"\n🔗 Dependencies of module '{target}':")
                print(f"   Imports {len(imports)} modules:\n")

                for imp in imports:
                    print(f"   - {imp.properties.get('path')}")

            elif query_type == "callers":
                # Find callers of function.
                #
                # v0.2.92 — this branch answered "Found 0 callers" for EVERY
                # input, silently, always. TWO independent defects, and fixing
                # only the first still answers 0:
                #
                #   1. the candidate fetch requested no `return_references`, so
                #      `obj.references` was ALWAYS None -> `(… or {}).get(
                #      "calls", [])` -> `[]` -> the `any(...)` test could never
                #      be True. (The `or {}` guard from v0.2.70 C1c was doing
                #      its job; there was simply nothing to read.)
                #   2. the candidate pool was `fetch_objects(limit=50)` with NO
                #      filter — an ARBITRARY 50 rows out of the collection
                #      (25 837 on the maintainer machine, i.e. 0.19%). Even
                #      with the references resolved, a caller outside that
                #      arbitrary slice can never be found.
                #
                # The fix filters SERVER-SIDE on `call_names`, exactly as the
                # working `query_code_structure("callers", …)` MCP branch does
                # (same `_caller_match_terms` / `_dedup_objects_by_full_name`
                # helpers, imported — not re-implemented). The limit now caps
                # MATCHING rows rather than candidates, which is also what
                # makes the truncation signal below meaningful.
                coll = self.client.collections.get(self._coll("CodeFunction"))
                # The target's own row(s). `full_name` is NOT unique: a chunked
                # function is N rows, and (live data) the same qualified name
                # legitimately exists in several files. Collect every uuid —
                # the call edge below is confirmed against the whole set.
                TARGET_ROWS_LIMIT = 32
                # v0.2.102 L5: exact-then-tolerant identity through the ONE
                # shared home — a token-superset sibling (`foo.bar` →
                # `foo.bar_baz`) can no longer stand in for the target.
                # v0.2.105 (#512C): the shared wrapper also carries the
                # callee's `project_source`, which scopes the caller list to
                # the callee's own source root.
                response = SimpleNamespace(objects=_caller_target_rows(
                    coll, target, "", filter_cls=Filter,
                    base_props=["full_name", "file_path", "start_line", "chunk_num"],
                    tolerant_limit=TARGET_ROWS_LIMIT,
                ))

                if not response.objects:
                    print(f"❌ Function '{target}' not found")
                    return

                target_uuids = {str(obj.uuid) for obj in response.objects}
                # v0.2.105 (#512C): the roots the callee lives in. Empty (no
                # stamp anywhere → legacy rows / no extra folders) leaves the
                # caller list exactly as it was.
                target_roots = _caller_scope_roots(response.objects)

                # Pattern B (intentional top-N cap, with a truncation signal so
                # the user knows when the list is capped — v0.2.46 V46-D).
                # v0.2.105 (#512C + fix round M5): fetch at the ANSWER cap and
                # over-fetch candidates only when the page itself proves the
                # collection mixed (mirror rows are dropped below, and a cap
                # filled with them must not hide the real callers) — a
                # single-root graph keeps the exact pre-scope fetch size.
                CALLERS_FETCH_LIMIT = 50
                scan_limit = _caller_scan_limit(CALLERS_FETCH_LIMIT, False)
                caller_response = _structure_fetch_objects(
                    coll, "query_structure.callers",
                    filters=Filter.by_property("call_names").contains_any(
                        _caller_match_terms(target)
                    ),
                    limit=scan_limit,
                    return_properties=[
                        "full_name", "signature", "file_path", "start_line",
                        "chunk_num", "project_source",
                    ],
                    return_references=_structure_reference("calls"),
                )
                if _caller_page_proves_mixed(
                        caller_response.objects, target_roots,
                        CALLERS_FETCH_LIMIT):
                    scan_limit = _caller_scan_limit(CALLERS_FETCH_LIMIT, True)
                    caller_response = _structure_fetch_objects(
                        coll, "query_structure.callers.mixed",
                        filters=Filter.by_property("call_names").contains_any(
                            _caller_match_terms(target)
                        ),
                        limit=scan_limit,
                        return_properties=[
                            "full_name", "signature", "file_path", "start_line",
                            "chunk_num", "project_source",
                        ],
                        return_references=_structure_reference("calls"),
                    )

                # `call_names` holds BARE leaf names, so a name match alone can
                # point at a same-named function elsewhere. A resolved `calls`
                # EDGE is uuid-precise and settles it — where one exists. It is
                # a CORROBORATION, never a gate: the analyzer resolves an
                # ambiguous short name to a single candidate and its whole
                # cross-reference pass soft-fails, so a missing edge is not
                # evidence that the call is not there, and filtering on it
                # would drop real callers (live check: 11/11 confirmed for one
                # target, 0/50 for another whose leaf name is shared).
                # read_cross_reference is the shared home for the two shape
                # guards — `references is None` (v0.2.70 C1c) AND the
                # `_CrossReference` that `.get()` returns once a link actually
                # resolves (`bool()` of it is True even when empty, so a
                # hand-rolled `if refs:` looks right while doing nothing).
                confirmed_names = set()
                for obj in caller_response.objects:
                    for ref in read_cross_reference(obj, "calls"):
                        if str(getattr(ref, "uuid", "")) in target_uuids:
                            confirmed_names.add(
                                (obj.properties or {}).get("full_name") or ""
                            )
                            break

                # `call_names` is replicated on every chunk row of a chunked
                # caller — collapse to one row per full_name (same as the MCP),
                # drop rows from another source root (v0.2.105 #512C), list
                # qualified matches first, and re-cap the ANSWER at
                # CALLERS_FETCH_LIMIT (fix round M5: the cap applies to the
                # filtered list, never to the raw scan width).
                ordered_callers = _order_caller_rows(
                    [
                        row for row in _dedup_objects_by_full_name(
                            caller_response.objects)
                        if _keep_caller_in_scope(row, target_roots)
                    ],
                    target, confirmed_names,
                )
                callers = ordered_callers[:CALLERS_FETCH_LIMIT]
                # v0.2.105 fix round (review NIT): ONE truncation rule, both
                # surfaces — computed on the UNSLICED in-scope list with a
                # strict `>` against the cap (an exactly-full answer whose
                # scan saw every row is COMPLETE; pre-fix this ran `>=` on
                # the already-capped list and disagreed with the MCP).
                truncated = _callers_answer_truncated(
                    ordered_callers, len(caller_response.objects),
                    scan_limit, CALLERS_FETCH_LIMIT)

                overloads = overload_rows(response.objects)
                if len(overloads) > 1 and strip_occurrence(target) == target:
                    print(f"\n🔗 '{target}' names {len(overloads)} functions; the code "
                          "graph does not record which one a call picks:")
                    for row in overloads:
                        p = row.properties or {}
                        print(f"   - {p.get('full_name')}  "
                              f"({p.get('file_path')}:{p.get('start_line')})")

                print(f"\n🔗 Callers of function '{target}':")
                print(f"   Found {len(callers)} callers:\n")

                for caller in callers:
                    full_name = caller.properties.get('full_name')
                    mark = "  [call edge]" if full_name in confirmed_names else ""
                    print(f"   - {full_name}{mark}")
                    print(f"     {caller.properties.get('signature')}")

                if callers and len(confirmed_names) < len(callers):
                    print(
                        "\nℹ️  Rows without [call edge] matched the call NAME "
                        "only — a same-named function elsewhere may be the "
                        "actual callee."
                    )

                if truncated:
                    print(
                        f"\n⚠️  Capped at the first {CALLERS_FETCH_LIMIT} "
                        f"matching rows. Some callers may be missing."
                    )
                    print(
                        "   For a thorough scan, use the MCP "
                        "`query_code_structure(\"callers\", ...)` tool or "
                        "raise the limit in this script."
                    )

            elif query_type == "methods":
                # List class methods
                coll = self.client.collections.get(self._coll("CodeClass"))
                # v0.2.102 L5: exact-then-tolerant identity + the canonical
                # chunk (the MCP's own selection) — the methods list lives on
                # chunk 0, and a tokenized `limit=1` could hand back a
                # sibling class or a non-canonical chunk.
                overloads = overload_rows(_structure_identity_rows(
                    coll, "full_name", target, "query_structure.methods",
                    tolerant_limit=8,
                    return_properties=[
                        "full_name", "file_path", "start_line", "language",
                        "methods", "chunk_num",
                    ],
                ))

                if not overloads:
                    if hook_format:
                        return
                    print(f"❌ Class '{target}' not found")
                    return

                classes = [(row.properties or {},
                            (row.properties or {}).get("methods") or [])
                           for row in overloads]

                if hook_format:
                    entities = [{
                        "full_name": p.get("full_name") or target, "kind": "class",
                        "language": p.get("language") or "",
                        "file": p.get("file_path") or "",
                        "line": p.get("start_line"), "rel": "methods",
                        "items": [str(m) for m in methods],
                    } for p, methods in classes]
                    block = format_structure_hook_block(
                        query_type, target,
                        filter_same_language(entities, target, source_file),
                        revision_stamp=stamp)
                    if block:
                        print(block, end="")
                    return

                for p, methods in classes:
                    name = p.get("full_name") if len(classes) > 1 else target
                    print(f"\n🔗 Methods in class '{name}':")
                    print(f"   {len(methods)} methods:\n")

                    for method in methods:
                        print(f"   - {method}")

            elif query_type == "extends":
                # Find base classes
                coll = self.client.collections.get(self._coll("CodeClass"))
                # v0.2.102 L5: exact-then-tolerant identity + canonical chunk
                # (the `extends` references live on chunk 0).
                overloads = overload_rows(_structure_identity_rows(
                    coll, "full_name", target, "query_structure.extends",
                    tolerant_limit=8,
                    return_properties=[
                        "full_name", "file_path", "start_line", "language", "chunk_num",
                    ],
                    return_references=_structure_reference("extends"),
                ))

                if not overloads:
                    if hook_format:
                        return
                    print(f"❌ Class '{target}' not found")
                    return

                # v0.2.70 C1c guards the None `references`; v0.2.92
                # normalize_reference_targets guards the `_CrossReference`
                # shape `.get()` returns once a link actually resolves
                # (`len()`/`iter()` on it raise TypeError — same defect as the
                # dependencies branch above, same shared home). The dedup
                # collapses the analyzer's duplicate beacons (live data: 506
                # `extends` beacons for one base class).
                classes = [(row.properties or {}, dedup_ref_targets(
                    normalize_reference_targets((row.references or {}).get("extends")),
                    ("full_name", "name"),
                )) for row in overloads]

                if hook_format:
                    entities = [{
                        "full_name": p.get("full_name") or target, "kind": "class",
                        "language": p.get("language") or "",
                        "file": p.get("file_path") or "",
                        "line": p.get("start_line"), "rel": "extends",
                        "items": [str(b.properties.get("full_name") or "") for b in extends],
                    } for p, extends in classes]
                    block = format_structure_hook_block(
                        query_type, target,
                        filter_same_language(entities, target, source_file),
                        revision_stamp=stamp)
                    if block:
                        print(block, end="")
                    return

                for p, extends in classes:
                    name = p.get("full_name") if len(classes) > 1 else target
                    print(f"\n🔗 Base classes of '{name}':")
                    print(f"   Extends {len(extends)} classes:\n")

                    for base in extends:
                        print(f"   - {base.properties.get('full_name')}")

            elif query_type == "interactions":
                # Find outbound cross-service interactions for a function or module
                interactions_coll = self.client.collections.get(self._coll("CodeInteraction"))
                func_coll = self.client.collections.get(self._coll("CodeFunction"))
                # v0.2.102 L5: exact-then-tolerant identity (ONE shared home).
                overloads = overload_rows(_structure_identity_rows(
                    func_coll, "full_name", target, "query_structure.interactions.function",
                    tolerant_limit=1,
                    return_properties=["full_name", "file_path", "chunk_num"],
                ))
                # v0.2.46 V46-D: emit truncation signal (Pattern B). The
                # `limit=50` is an intentional top-N cap, but previously
                # the user had no way to know when the cap was hit.
                INTERACTIONS_FETCH_LIMIT = 50
                if overloads:
                    ix_resp = _structure_fetch_objects(
                        interactions_coll, "query_structure.interactions.function_rows",
                        filters=source_ref_filter(Filter, "source_function", overloads),
                        limit=INTERACTIONS_FETCH_LIMIT,
                        return_properties=[
                            "interaction_type", "direction", "protocol", "endpoint",
                            "confidence", "raw_target", "description",
                        ],
                    )
                else:
                    mod_coll = self.client.collections.get(self._coll("CodeModule"))
                    mod_resp = SimpleNamespace(objects=_structure_identity_rows(
                        mod_coll, "path", target, "query_structure.interactions.module",
                        tolerant_limit=1, return_properties=["path"],
                    ))
                    if not mod_resp.objects:
                        if hook_format:
                            return
                        print(f"❌ Function or module '{target}' not found")
                        return
                    source_uuid = str(mod_resp.objects[0].uuid)
                    ix_resp = _structure_fetch_objects(
                        interactions_coll, "query_structure.interactions.module_rows",
                        filters=Filter.by_ref("source_module").by_id().equal(source_uuid),
                        limit=INTERACTIONS_FETCH_LIMIT,
                        return_properties=[
                            "interaction_type", "direction", "protocol", "endpoint",
                            "confidence", "raw_target", "description",
                        ],
                    )

                truncated = len(ix_resp.objects) >= INTERACTIONS_FETCH_LIMIT

                if hook_format:
                    items = [
                        f"{(o.properties or {}).get('interaction_type', '')} "
                        f"{(o.properties or {}).get('protocol', '')} -> "
                        f"{(o.properties or {}).get('endpoint', '')}".strip()
                        for o in ix_resp.objects
                    ]
                    entities = [{
                        "full_name": target, "kind": "interaction",
                        "rel": "interactions", "items": items,
                    }]
                    block = format_structure_hook_block(
                        query_type, target,
                        filter_same_language(entities, target, source_file),
                        revision_stamp=stamp)
                    if block:
                        print(block, end="")
                    return

                print(f"\n🔗 Cross-service interactions from '{target}':")
                print(f"   Found {len(ix_resp.objects)} interactions:\n")
                for obj in ix_resp.objects:
                    p = obj.properties
                    print(f"   [{p.get('confidence','?')}] {p.get('interaction_type','')} {p.get('protocol','')} → {p.get('endpoint','')}")
                    print(f"     Direction: {p.get('direction','')} | Raw: {p.get('raw_target','')}")
                    if p.get('description'):
                        print(f"     {p.get('description','')}")
                    print()

                if truncated:
                    print(
                        f"⚠️  Result list capped at {INTERACTIONS_FETCH_LIMIT}. "
                        f"Some interactions from '{target}' may be missing."
                    )

            elif query_type in CONFIG_QUERY_TYPES:
                # v0.2.105: config values <-> the code that reads them — the
                # ONE implementation the MCP's query_code_structure calls too.
                # Project "" like the branches above: the collection is
                # already this project's.
                result = run_config_query(
                    query_type, lambda base: self.client.collections.get(self._coll(base)),
                    target, "", filter_cls=Filter, ref_cls=QueryReference,
                )
                print(format_config_result(result))

            else:
                print(f"❌ Unknown query type: {query_type}")
                print("   Supported: dependencies, callers, methods, extends, interactions, "
                      "config_users, config_of")

        except Exception as e:
            print(f"❌ Structure query error: {e}", file=sys.stderr)
            if hook_format:
                # HR-1: a failed lookup must reach main() as an error so the
                # injection router never caches it as "no callers".
                raise

    def hook_callers(self, symbols: List[str], *, source_file: Optional[str] = None,
                     exclude_file: Optional[str] = None,
                     stamp: Optional[str] = None) -> "dict[str, str]":
        """The ``CODE:`` block ("" = nothing to inject) of each of *symbols*,
        from as few reads as possible (v0.2.113 A-034): one for the
        definitions, one for the callers of all of them.

        Every read is bounded by :data:`HOOK_MAX_PAGES`. A failed read raises
        (HR-1: the router must not cache it as "no callers").
        """
        coll = self.client.collections.get(self._coll("CodeFunction"))
        own_forms = own_source_forms(_calling_project_root())
        # A name with no letter or digit (`_`) is no search term.
        wanted = {sym: leaf for sym in symbols
                  if _exact_match.word_tokens(leaf := _caller_match_terms(sym)[-1])}
        targets: "dict[str, list]" = {sym: [] for sym in symbols}

        def resolve(rows, complete: bool, in_file: bool) -> None:
            for sym, leaf in wanted.items():
                if not targets[sym]:
                    targets[sym] = hook_target_rows(
                        rows, sym, leaf, source_file, own_forms,
                        only_in_file=in_file, complete=complete)

        # The file the surface is about names the definition exactly, so it is
        # asked first: a common name then costs the rows of one file, not of
        # every file (A-035).
        file_name = posixpath.basename(str(source_file or "").replace("\\", "/"))
        if wanted and language_for_path(file_name):
            resolve(*self._hook_definitions(coll, wanted.values(), file_name), in_file=True)
        missing = [leaf for sym, leaf in wanted.items() if not targets[sym]]
        if missing:
            resolve(*self._hook_definitions(coll, missing), in_file=False)

        # One entry per distinct function, never one caller list shared by
        # several (v0.2.102 W6-K): chunk rows of one function collapse.
        entities: "dict[str, dict[str, list]]" = {}
        left_out: "dict[str, set]" = {sym: set() for sym in symbols}
        for sym, rows in targets.items():
            groups = entities.setdefault(sym, {})
            rows = sorted(rows, key=lambda r: occurrence_number(
                str((r.properties or {}).get("full_name") or "")))
            for row in rank_target_rows_by_root(rows, own_forms):
                # The cap counts functions: the chunk rows of one overload
                # must not push the next one out.
                name = (row.properties or {}).get("full_name") or sym
                if name in groups or len(groups) < HOOK_FORMAT_MAX_ROWS:
                    groups.setdefault(name, []).append(row)
                else:
                    left_out[sym].add(name)
        functions = {fn: rows for groups in entities.values() for fn, rows in groups.items()}
        callers = self._hook_callers_of(coll, functions) if functions else {}

        blocks = {}
        for sym, groups in entities.items():
            found = []
            for fn, rows in groups.items():
                canonical = pick_canonical_chunk(rows)
                p = (canonical.properties or {}) if canonical is not None else {}
                found.append({
                    "full_name": fn, "kind": "function",
                    "language": p.get("language") or "",
                    "file": p.get("file_path") or "", "line": p.get("start_line"),
                    "rel": "callers",
                    # §2.1 Edit row: self-file callers are context the model
                    # already has (it is editing that file).
                    "callers": [c for c in callers.get(fn, []) if not (
                        exclude_file and _same_source_file(c["file"], exclude_file))],
                })
            blocks[sym] = format_structure_hook_block(
                "callers", sym, filter_same_language(found, sym, source_file),
                revision_stamp=stamp if found else None,
                left_out=len(left_out[sym]))
        return blocks

    @staticmethod
    def _hook_definitions(coll, leaves, file_name: str = "") -> "tuple[list, bool]":
        """``(rows, complete)``: the functions NAMED one of *leaves*, in files
        called *file_name* when given. The filter is tokenized, so the exact
        name is confirmed here; ``complete`` is False when the page bound cut
        the read short."""
        leaves = sorted(set(leaves))
        flt = Filter.by_property("name").contains_any(leaves)
        if file_name:
            flt = flt & Filter.by_property("file_path").equal(file_name)
        seen = 0

        def named(row) -> bool:
            nonlocal seen
            seen += 1
            return _row_leaf(row) in leaves

        page = _exact_match.PAGE_SIZE
        rows = _bounded_read.rows_or_empty(
            _exact_match.fetch_matching_rows, coll, "query_structure.hook_definitions",
            flt, named, accept_object=True, page_size=page, max_pages=HOOK_MAX_PAGES,
            return_properties=["full_name", "name", "file_path", "start_line",
                               "language", "chunk_num", "project_source"],
        )
        return rows, seen < page * HOOK_MAX_PAGES

    @staticmethod
    def _hook_callers_of(coll, functions: "dict[str, list]") -> "dict[str, list]":
        """``{full_name: [{full_name, file, line}, …]}`` for *functions*
        (``{full_name: its rows}``), edge-confirmed callers first and only from
        the function's own source root (v0.2.105 #512C)."""
        CALLERS_LIMIT = 50
        roots = {fn: _caller_scope_roots(rows) for fn, rows in functions.items()}
        all_roots = set().union(*roots.values()) if all(roots.values()) else set()

        def read(names: List[str]) -> "tuple[list, bool]":
            """Callers of any of *names*. A further page is read only while a
            full page also held rows of another root (a mirror's rows must not
            hide the real callers)."""
            terms = sorted({t for fn in names for t in _caller_match_terms(fn)})
            leaves = {_caller_match_terms(fn)[-1] for fn in names}
            limit = _caller_scan_limit(CALLERS_LIMIT, False) * min(len(leaves), 5)
            rows: list = []
            for page in range(HOOK_MAX_PAGES):
                got = _structure_fetch_objects(
                    coll, "query_structure.callers.hook",
                    filters=Filter.by_property("call_names").contains_any(terms),
                    limit=limit, **({"offset": page * limit} if page else {}),
                    return_properties=["full_name", "signature", "file_path",
                                       "start_line", "chunk_num", "project_source",
                                       "call_names"],
                    return_references=_structure_reference("calls"),
                ).objects
                rows.extend(got)
                if not _caller_page_proves_mixed(got, all_roots, limit):
                    return rows, len(got) < limit
            return rows, False

        def of(fn: str, rows: list) -> list:
            leaf = _caller_match_terms(fn)[-1]
            # An edge names one overload, whichever the name resolved to: it
            # confirms the caller for all of them.
            uuids = {str(r.uuid) for other, rs in functions.items() for r in rs
                     if strip_occurrence(other) == strip_occurrence(fn)}
            mine = [r for r in rows if any(
                _caller_match_terms(str(n))[-1] == leaf
                for n in (r.properties or {}).get("call_names") or ())]
            confirmed = {
                (r.properties or {}).get("full_name") or "" for r in mine
                if any(str(getattr(ref, "uuid", "")) in uuids
                       for ref in read_cross_reference(r, "calls"))}
            ordered = _order_caller_rows(
                [r for r in _dedup_objects_by_full_name(mine)
                 if _keep_caller_in_scope(r, roots[fn])], fn, confirmed)
            return [{"full_name": (r.properties or {}).get("full_name") or "",
                     "file": (r.properties or {}).get("file_path") or "",
                     "line": (r.properties or {}).get("start_line")} for r in ordered]

        rows, complete = read(list(functions))
        out = {fn: of(fn, rows) for fn in functions}
        if not complete and len(functions) > 1:
            # A much-called name filled the shared read: a function left with
            # no caller is asked about alone before "none" is claimed.
            out.update({fn: of(fn, read([fn])[0]) for fn, got in out.items() if not got})
        return out

    def close(self):
        """Close Weaviate connection."""
        if self.client:
            self.client.close()


# --- v0.2.101 WP-B2: hook-format structural output ---------------------------
# Pure helpers (no Weaviate) so the block shape, the caps, the language
# identity rule and the revision stamp are hermetically testable —
# tests/test_v02101_structure_hook_format.py.

#: Row / item caps for the injection block (PLAN-V02101 §3 WP-B2: ≤5 rows,
#: callers ≤5 each, symbol+file:line ONLY — never bodies, orchestrator
#: answer 5). The router's own CgPolicy caps mirror these values; the
#: formatter caps are the last line of defence, not the only one.
HOOK_FORMAT_MAX_ROWS = 5
HOOK_FORMAT_MAX_ITEMS = 5
#: Pages one injection read may take (v0.2.113 A-034). A tokenized filter on a
#: common name matches a large part of a big graph; a hook reads 3 pages and
#: injects nothing it could not settle.
HOOK_MAX_PAGES = 3

#: v0.2.110 INJECT 1b — the sort rank of a matched entity row that comes
#: from an EXTRA CODE FOLDER (its ``project_source`` shares no form with the
#: project's own repo root). Own-repo rows rank 0, so a stable sort lists
#: every own-repo entity ahead of every mirror entity BEFORE the
#: ``HOOK_FORMAT_MAX_ROWS`` cut; unstamped legacy rows rank 0 too (an absent
#: stamp is not evidence of another root — the convention
#: ``_keep_caller_in_scope`` already applies). Field report: about half of
#: the pre-Bash CODE hits came from a secondary indexed root, because the
#: rows were cut in Weaviate's return order and nothing ranked by root.
#: Ordering only — a mirror row is demoted, never dropped.
EXTRA_ROOT_ROW_RANK = 1


def own_source_forms(project_root: "Optional[str | Path]") -> Optional[frozenset]:
    """The comparison forms of the project's OWN repo root, or None.

    ``None`` (no root, or none resolvable) means "own vs extra cannot be
    judged" and every consumer leaves the row order exactly as it was."""
    if not project_root:
        return None
    try:
        return _source_forms(str(project_root))
    except Exception:  # noqa: BLE001 — defensive: an unresolvable root is "unknown"
        return None


def _row_is_own_repo(row, own_forms: Optional[frozenset]) -> bool:
    """Does this row belong to the project's own repo?

    Unknown own root → True for every row (nothing can be demoted). An
    EMPTY stamp → True (unstamped legacy row). Otherwise the row's stamp
    must share a comparison form with the own root."""
    if own_forms is None:
        return True
    src = _row_project_source(row)
    if not src:
        return True
    return bool(_source_forms(src) & own_forms)


def rank_target_rows_by_root(rows: List, own_forms: Optional[frozenset]) -> List:
    """Stable sort: own-repo rows first, extra-code-folder rows after
    (v0.2.110 INJECT 1b — see :data:`EXTRA_ROOT_ROW_RANK`). Never reorders
    inside a rank, so Weaviate's relevance order survives within each."""
    return sorted(
        rows,
        key=lambda row: 0 if _row_is_own_repo(row, own_forms) else EXTRA_ROOT_ROW_RANK,
    )


def hook_target_rows(rows: List, symbol: str, leaf: str,
                     source_file: Optional[str], own_forms: Optional[frozenset],
                     *, only_in_file: bool, complete: bool) -> List:
    """The rows that ARE the function *symbol* names on an injection surface
    (v0.2.113 A-035), or ``[]``.

    A qualified symbol is itself, in either separator spelling
    (:func:`strict_identity_rows`), or the one function whose qualified name
    ends with it (``Client.send``). A bare one must be specific
    (:func:`strict_bare_name_rows`): in the file the surface is about, or the
    only function of that name in the project's own repo. ``only_in_file``
    asks just the first; ``complete=False`` (the read was cut short) means
    "the only one" cannot be known.
    """
    exact = strict_identity_rows(rows, symbol)
    if exact and not only_in_file:
        return exact
    key = _full_name_key(symbol)
    if "." in key:
        rows = [r for r in rows if any(
            ("." + name).endswith("." + key) for name in _row_name_keys(r))]
    if only_in_file:
        rows = [r for r in rows if _same_named_source_file(r, source_file or "")]
    elif not complete:
        return []
    return strict_bare_name_rows(rows, source_file, own_forms, leaf=leaf)


def strict_bare_name_rows(rows: List, source_file: Optional[str],
                          own_forms: Optional[frozenset],
                          leaf: str = "") -> List:
    """The rows a BARE leaf-name match may emit on an injection surface
    (v0.2.110 INJECT 2 on pre-Bash, every surface since v0.2.113).

    Injection surfaces extract bare leaf names, from a command word or from a
    file's own definitions, and a leaf is often generic (``run``, ``say``,
    ``fin``): matched by name alone it is a crowd of same-named functions from
    every root.
    A bare match must therefore be SPECIFIC:

    * a row in the ``--source-file`` the surface named — the file the model
      is reading or searching holds that def, an exact identity in context
      (when the own root is known and an own-repo row is among them, a
      mirror row with the same repo-relative path is not);
    * else the leaf resolves to exactly ONE entity (one distinct
      ``full_name``) in the project's own repo — then the bare name is
      unambiguous and only those rows are kept (a mirror's same-named
      stranger is not listed under it).

    Anything else yields ``[]``: nothing is injected rather than a crowd.
    An exact ``full_name`` hit never reaches this filter — it is a
    qualified match. With no own root known, the entity count falls back to
    every row (stamped or not).

    ``leaf`` (fix round 1): the bare ``name`` asked for. The ``name`` read is
    a tokenized Weaviate read, so its rows can carry a longer leaf (``run``
    answered by ``run_all``); a row whose own ``name`` is not ``leaf`` is not
    the named entity and is dropped first. Empty keeps every row (direct
    callers)."""
    if not rows:
        return []
    if leaf:
        rows = [row for row in rows if _row_leaf(row) == leaf]
        if not rows:
            return []
    if source_file:
        in_file = [
            row for row in rows
            if _same_named_source_file(row, source_file)
        ]
        if in_file:
            if own_forms is not None:
                own_in_file = [r for r in in_file if _row_is_own_repo(r, own_forms)]
                if own_in_file:
                    return own_in_file
            return in_file
    pool = rows if own_forms is None else [r for r in rows if _row_is_own_repo(r, own_forms)]
    # Overloads (`x`, `x#2`) are one name to the reader, not a crowd.
    distinct = {
        strip_occurrence(str((row.properties or {}).get("full_name") or ""))
        for row in pool
    }
    return list(pool) if len(distinct) == 1 else []


def _row_file_path(row) -> str:
    try:
        return str((row.properties or {}).get("file_path") or "")
    except Exception:  # noqa: BLE001 — defensive on mocked objects
        return ""


def _full_name_key(full_name: str) -> str:
    """A ``full_name`` with its qualifier separators unified: Rust's ``::``
    and Python's ``.`` spell the same qualified name (``mod::run`` is
    ``mod.run``), exactly as :func:`weaviate_mcp.server._caller_match_terms`
    splits on either."""
    return str(full_name or "").replace("::", ".")


def _row_name_keys(row) -> "tuple[str, str]":
    """The names a row answers to: its own, and without the overload number."""
    key = _full_name_key((row.properties or {}).get("full_name"))
    return key, strip_occurrence(key)


def strict_identity_rows(rows: List, target: str) -> List:
    """Of the rows a tokenized read returned, those that ARE ``target``
    (v0.2.110 INJECT 2, fix round 1, review finding 2).

    Weaviate's word tokenization answers with every row whose
    tokens are a SUPERSET of the target's — ``run`` gets ``mod.run_all``,
    ``mod.run`` gets ``a.mod.run``. Those are other entities. A strict
    caller keeps a row only when its ``full_name`` is the target itself, in
    either qualifier spelling, or a same-named twin of it (`mod.run#2`).
    Order is preserved; the input is not touched."""
    wanted = _full_name_key(target)
    if not wanted:
        return []
    return [row for row in rows if wanted in _row_name_keys(row)]


def _row_leaf(row) -> str:
    try:
        return str((row.properties or {}).get("name") or "")
    except Exception:  # noqa: BLE001 — defensive on mocked objects
        return ""


def _same_named_source_file(row, source_file: str) -> bool:
    """STRICT path identity for the pre-Bash bare-name match (fix round 1,
    review finding 3): is this row defined in the ``--source-file`` the
    surface named?

    The tolerant home (:func:`_same_source_file` → ``names_same_path``)
    accepts a whole-segment SUFFIX on purpose, and that is right for the
    ``--exclude-file`` filter and the reverse-imports lookup. It is wrong
    for an identity decision: a root-level ``ingest.py`` row must not pass
    as ``/proj/app/tools/ingest.py``. So the two paths are compared
    EXACTLY after normalisation — POSIX separators, ``.`` / ``..`` /
    duplicate slashes folded, case-folded on Windows (the same rule the
    caller scope applies to ``project_source``, its module flag):

    * a repo-relative ``--source-file`` is compared with the row's
      repo-relative ``file_path``;
    * an ABSOLUTE ``--source-file`` is compared with the row RESOLVED as
      ``<project_source>/<file_path>`` — the root the row was walked from,
      in each of its comparison forms (raw and realpath-resolved: a
      symlinked root must not hide the row). A row with no stamp cannot be
      resolved and is not in the file.

    Pure + hermetically testable."""
    file_path = _norm_source_path(_row_file_path(row))
    if not file_path or file_path in (".", ".."):
        return False
    wanted = _norm_source_path(source_file)
    if not wanted or wanted in (".", ".."):
        return False
    if not _is_abs_source_path(wanted):
        return file_path == wanted
    root = _row_project_source(row)
    if not root:
        return False
    roots = set(_source_forms(root)) | {_norm_source_path(root)}
    for form in roots:
        if posixpath.normpath(posixpath.join(_norm_source_path(form), file_path)) == wanted:
            return True
    return False


def _norm_source_path(path: str) -> str:
    """A path in the strict comparison form: POSIX separators, normalised,
    lower-cased on Windows (:data:`weaviate_mcp.server._CASEFOLD_PROJECT_SOURCES`)."""
    norm = posixpath.normpath(str(path or "").replace("\\", "/"))
    return norm.lower() if _CASEFOLD_PROJECT_SOURCES else norm


def _is_abs_source_path(norm: str) -> bool:
    """A normalised POSIX path that is absolute: a leading slash, or a
    Windows drive letter (``C:/…``)."""
    return norm.startswith("/") or bool(re.match(r"^[A-Za-z]:/", norm))


def format_structure_hook_block(
    query_type: str,
    target: str,
    entities: List[dict],
    revision_stamp: Optional[str] = None,
    max_rows: int = HOOK_FORMAT_MAX_ROWS,
    max_items: int = HOOK_FORMAT_MAX_ITEMS,
    left_out: int = 0,
) -> str:
    """Render the ``--hook-format`` structure block.

    One ``CODE:`` row per matched entity::

        CODE: <full_name> | <kind> | def <file>:<line> | <rel>: <items> | src=<file>

    ``def`` is emitted only when file AND line are known; ``items`` are
    ``<full_name>@<file>:<line>`` for dict entries (callers) or bare strings
    (imports/methods/extends). Truncation is HONEST: a capped list carries a
    ``(+N)`` marker (Pattern B), and the last row says how many same-named
    entities the row cap dropped (``left_out``: those the caller already cut). An optional first line ``CODE-REV: <stamp>``
    carries the indexed-revision stamp — the router compares it to the ref
    being read (``git show <rev>``) and stays SILENT on mismatch.
    """
    lines: List[str] = []
    if revision_stamp:
        lines.append(f"CODE-REV: {revision_stamp}")
    shown = entities[:max_rows]
    left_out += len(entities) - len(shown)
    for ent in shown:
        full_name = ent.get("full_name") or target
        kind = ent.get("kind") or "entity"
        parts = [f"CODE: {full_name}", kind]
        file_ = ent.get("file") or ""
        line_no = ent.get("line")
        if file_ and line_no is not None:
            parts.append(f"def {file_}:{line_no}")
        rel = ent.get("rel") or ("callers" if query_type == "callers" else query_type)
        items = ent.get("callers") or ent.get("items") or []
        rendered: List[str] = []
        for it in items[:max_items]:
            if isinstance(it, dict):
                rendered.append(
                    f"{it.get('full_name') or '?'}@{it.get('file') or '?'}:{it.get('line') or 0}"
                )
            else:
                rendered.append(str(it))
        more = len(items) - len(rendered)
        items_str = ", ".join(rendered) if rendered else "none found"
        if more > 0:
            items_str += f" (+{more})"
        parts.append(f"{rel}: {items_str}")
        if left_out and ent is shown[-1]:
            parts.append(f"+{left_out} more of this name")
        if file_:
            parts.append(f"src={file_}")
        lines.append(" | ".join(parts))
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _same_source_file(a: str, b: str) -> bool:
    """Path identity for the --exclude-file filter: graph rows hold
    repo-relative POSIX paths while the hook passes whatever the Edit
    tool_input carried (often absolute). Delegates to the ONE home
    (``vco_lib.weaviate_exact_match.names_same_path``) — the same rule the
    MCP's reverse-imports lookup confirms with (v0.2.102 L4). Pure +
    hermetically testable. TOLERANT by design (a whole-segment suffix is
    the same file); the one place that must not tolerate a suffix — the
    pre-Bash bare-name identity — has its own strict variant
    (:func:`_same_named_source_file`)."""
    return names_same_path(a, b)


def filter_same_language(
    entities: List[dict], target: str, source_file: Optional[str]
) -> List[dict]:
    """Language/file identity check (WP-B2, kills the WP-03b wrong-language
    hit class): an exact-symbol match must be SAME-LANGUAGE as the file the
    symbol was extracted from; a cross-language entity survives ONLY on an
    exact ``full_name`` equality (a deliberately shared name across the
    A>B>C language boundary). No source_file (or an unknown extension)
    disables the filter — a bare CLI run keeps today's behaviour."""
    if not source_file:
        return list(entities)
    want = language_for_path(source_file)
    if not want:
        return list(entities)
    out: List[dict] = []
    for ent in entities:
        lang = str(ent.get("language") or "").strip().lower()
        name = str(ent.get("full_name") or "")
        if lang == want or target in (name, strip_occurrence(name)):
            out.append(ent)
    return out


@lru_cache(maxsize=16)
def compute_indexed_revision(project_root: str) -> str:
    """The code graph's revision stamp for the router's pinned-ref check.

    Memoized per root for the process lifetime (GLM review nit-2): the Read
    surface runs up to 5 structure calls in one router process and each
    would otherwise shell out to `git rev-parse` — one call per process is
    enough (the CLI/hook process is per-turn; HEAD moving mid-turn is inside
    the stamp's documented approximation anyway).

    HONEST APPROXIMATION (v0.2.101, recorded in the wave-1 report): the
    analyzer does not record the commit it indexed, so the stamp is the
    project's HEAD AT QUERY TIME. Incremental analysis drains on the stop
    hook, so the graph tracks HEAD closely; the wave-4 failure mode this
    protects against — injecting HEAD-derived callers while the model reads
    ``git show <old-rev>:file`` — is caught exactly (rev != HEAD → the
    router stays silent). The residual gap (graph stale vs a HEAD that
    moved since the last drain) is bounded by the drain cadence, and
    closes fully when the analyzer grows a recorded revision (a follow-up
    the coordinator owns; NOT silently pretended away here).
    """
    if not project_root:
        return "unknown"
    try:
        # timeout 5 s: a local git metadata call (milliseconds when healthy),
        # sized with headroom for slow storage per the 2026-10-06 owner
        # ruling on shipped timeouts.
        r = subprocess.run(
            ["git", "-C", project_root, "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    sha = (r.stdout or "").strip()
    if r.returncode == 0 and re.fullmatch(r"[0-9a-f]{7,64}", sha):
        return sha
    return "unknown"


def _calling_project_root():
    """The project whose code-graph identity this run must use (v0.2.100 F3).

    The workspace Claude Code says we serve (``CLAUDE_PROJECT_DIR``), else the
    nearest VCO project above the cwd — the SAME ladder the MCP uses
    (``weaviate_mcp.server._resolution_context``, the one home). Its last-resort
    rung (wherever ``server.py`` is installed, i.e. the ORCHESTRATOR) is NOT
    taken here: a run that cannot name its project falls back to the cwd, as it
    always did, rather than borrowing the orchestrator root's code graph and
    grants. Pre-F3 this was ``Path.cwd()`` alone, so a hook firing while the
    session's cwd sat in another checkout resolved THAT directory's identity
    instead of the calling project's.
    """
    from pathlib import Path as _Path

    try:
        from weaviate_mcp.server import (  # type: ignore[import-not-found]
            _CTX_MODULE,
            _resolution_context,
        )

        root, kind = _resolution_context()
        if kind != _CTX_MODULE:
            return root
    except Exception:
        pass
    return _Path.cwd()


def _readable_scope(requested: Optional[str], command: str = "search") -> "tuple[str, List[str]]":
    """``(project, peers)`` this run may read for its ``--project`` argument.

    Without one: the calling project plus the peers that granted it access
    (used by ``search``). With one: that project alone, if it is the calling
    project or such a peer; else ``CodeGraphNotGranted``. The rule is shared
    with the MCP (``vco_lib.codegraph_access``).

    The calling project comes from vct-hub (v0.2.21 Step 18), then the
    projected env, then what the project's own settings / binding say (a plain
    terminal has no projected env, and the hub may be down).
    """
    root = Path(_calling_project_root())
    config = None
    own = ""
    try:
        from vco_lib.project_config import resolve as _vco_resolve  # type: ignore[import-not-found]

        config = _vco_resolve(root)
        # v0.2.70 Bug C1a: use the canonical binding-row prefix
        # (code_graph_collection_prefix), NOT the slug alias
        # code_graph_project. The slug sanitises to a nonexistent
        # `<Slug>_CodeFunction` (e.g. Orchestrator_root_CodeFunction) so the
        # CLI returned no-results / crashed `structure` since v0.2.21.
        # Mirrors server.py:2293-2294 (W3) and post-file-edit.sh:445; keep
        # code_graph_project as a secondary fallback for legacy resolver
        # shapes that populate only the slug. MUST MATCH those siblings.
        own = config.code_graph_collection_prefix or config.code_graph_project or ""
    except Exception:  # noqa: BLE001 — hub down / unregistered folder
        config = None
    if not own:
        own = os.getenv("CODE_GRAPH_PROJECT") or os.getenv("PROJECT_NAME") or ""
    if not own:
        from vco_lib.codegraph_project_prefix import resolve_codegraph_prefix

        own = resolve_codegraph_prefix(root)
    readable = _codegraph_access.readable_projects(
        own, _codegraph_access.granted_peer_names(config, settings_folder=root),
        _code_sanitize_collection_prefix,
    )
    chosen = _codegraph_access.select_projects(
        requested, readable, _code_sanitize_collection_prefix)
    if len(chosen) == 1 and chosen[0].is_self:
        chosen = readable
    own_missing = _codegraph_access.own_project_missing(
        requested, chosen,
        first_only="" if command == "search" else "This command reads")
    if own_missing:
        print(f"⚠️  {own_missing}", file=sys.stderr)
    return chosen[0].name, [p.name for p in chosen[1:]]


def build_parser() -> argparse.ArgumentParser:
    """The CLI parser (extracted from main() in v0.2.101 so the argv
    contract is testable without a Weaviate connection; main() below is its
    only production caller and hook_dual_search's argv-pinning shim keeps
    working — it replaces this module's `argparse` attribute, which
    build_parser resolves at call time)."""
    parser = argparse.ArgumentParser(
        description="Query code graph with semantic and structural search",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(dest='command', help='Query type')

    # Semantic search
    search_parser = subparsers.add_parser('search', help='Semantic search for code')
    search_parser.add_argument('query', type=str, help='Search query')
    search_parser.add_argument('--collection', '-c', type=str, default="CodeFunction",
                              choices=["CodeFunction", "CodeClass", "CodeModule", "CodeAPI", "CodeInteraction"],
                              help='Collection to search (default: CodeFunction)')
    search_parser.add_argument('--limit', '-l', type=int, default=5,
                              help='Maximum results (default: 5)')
    search_parser.add_argument('--project', '-p', type=str,
                              help='Code graph to read: this project (default) or one '
                                    'that granted it access')
    search_parser.add_argument('--detail', type=str, default='auto',
                              choices=['auto', 'titles', 'full'],
                              help=("Verbosity per result. 'auto' (default) = score-tiered "
                                    "per result (summary / single_chunk / three_chunks / "
                                    "full as score rises; the min gate derives from the "
                                    "post-rerank floor — matches search_code_graph MCP). "
                                    "'titles' = name+score only. 'full' = full details for all."))
    search_parser.add_argument('--hook-format', action='store_true',
                              help=("Emit one-line 'CODE: <full_name> | <collection> | "
                                    "distance=<d>' header per result so the pre-edit hook "
                                    "can dedup by entity name. Suppresses banner lines."))
    search_parser.add_argument('--anchor', type=str, default=None,
                              help=('Edited file path or symbol full_name — biases rerank '
                                    'toward call-linked / same-module / shared-type code'))
    search_parser.add_argument('--exclude-file', type=str, default=None,
                              help=('Drop candidates whose source file is this path BEFORE '
                                    'trimming to --limit (the Read/Edit hook passes the '
                                    'edited file here to avoid self-injection)'))
    search_parser.add_argument('--transcript', type=str, default=None,
                              help=('WP-E (v0.2.92): path to the live JSONL transcript — a '
                                    'PATH, never text. When the query is short relative to '
                                    "the code-embedding model's budget, the shared "
                                    'vco_lib.query_enrichment component walks backwards '
                                    "through the agent's own output (never tool payloads) "
                                    'to enrich it. Omitted/absent reproduces the unenriched '
                                    'query byte-for-byte.'))

    # Similar code
    similar_parser = subparsers.add_parser('similar', help='Find similar code')
    similar_parser.add_argument('reference', type=str, help='Reference code full name')
    similar_parser.add_argument('--collection', '-c', type=str, default="CodeFunction",
                               choices=["CodeFunction", "CodeClass"],
                               help='Collection type (default: CodeFunction)')
    similar_parser.add_argument('--limit', '-l', type=int, default=5,
                               help='Maximum results (default: 5)')
    similar_parser.add_argument('--project', '-p', type=str,
                               help='Code graph to read: this project (default) or one '
                                    'that granted it access')

    # Structural queries
    structure_parser = subparsers.add_parser('structure', help='Structural queries')
    structure_parser.add_argument('query_type', type=str,
                                 choices=['dependencies', 'callers', 'methods', 'extends', 'interactions',
                                          'config_users', 'config_of'],
                                 help='Query type')
    structure_parser.add_argument('target', type=str, help='Target entity')
    structure_parser.add_argument('--project', '-p', type=str,
                                 help='Code graph to read: this project (default) or one '
                                    'that granted it access')
    # v0.2.101 WP-B2 — the injection surface's exact-symbol lookup:
    structure_parser.add_argument('--hook-format', action='store_true',
                                 help=("Emit the compact CODE:-row block for injection "
                                       "hooks: '<full_name> | <kind> | def <file>:<line> | "
                                       "<rel>: [...]' — <=5 rows, <=5 items per row, "
                                       "symbol+file:line only (never bodies)."))
    structure_parser.add_argument('--indexed-revision', action='store_true',
                                 help=("Prepend a 'CODE-REV: <sha|unknown>' stamp line "
                                       "(with --hook-format) so the router can stay "
                                       "SILENT when the ref being read (git show <rev>) "
                                       "does not match the code graph's revision."))
    structure_parser.add_argument('--source-file', type=str, default=None,
                                 help=("The file the target symbol was extracted from: "
                                       "enables the same-language identity check (a "
                                       "cross-language match survives only on an exact "
                                       "full_name equality)."))
    structure_parser.add_argument('--exclude-file', type=str, default=None,
                                 help=("(--hook-format) drop caller rows whose source "
                                       "file is this path — the Edit surface passes the "
                                       "edited file so self-file callers are not "
                                       "re-injected (§2.1 'self-file excluded')."))
    # v0.2.113 (A-034): the router looks up each symbol of one hook call in its
    # own leg; the first leg reads for all of them.
    structure_parser.add_argument('--with-symbols', type=str, default='',
                                 help=("(--hook-format, callers) comma-separated symbols "
                                       "of the same hook call, target included: one read "
                                       "answers all, later runs in this process reuse it."))
    return parser


#: ``{(symbols, source_file, exclude_file, stamped): blocks}`` of the hook
#: batches this process has read; ``None`` when that read failed.
_HOOK_BATCHES: "dict[tuple, Optional[dict]]" = {}


def _hook_batch_of(args) -> tuple:
    symbols = [s for s in args.with_symbols.split(",") if s]
    if args.target not in symbols:
        symbols = [args.target]
    return (tuple(dict.fromkeys(symbols)), args.source_file, args.exclude_file,
            args.indexed_revision)


def _print_hook_block(batch: tuple, target: str) -> int:
    blocks = _HOOK_BATCHES[batch]
    if blocks is None:
        return 1  # HR-1: never "no callers" for a read that failed
    print(blocks.get(target, ""), end="")
    return 0


def main(argv=None):
    parser = build_parser()

    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 1

    batch = (_hook_batch_of(args) if args.command == 'structure' and args.hook_format
             and args.query_type == 'callers' else None)
    if batch in _HOOK_BATCHES:
        return _print_hook_block(batch, args.target)

    try:
        effective_project, peers = _readable_scope(
            getattr(args, 'project', None), args.command)
    except _codegraph_access.CodeGraphNotGranted as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    # The query embedding must be in the space THIS graph is indexed in.
    global _embedding_codegraph_prefix, _cached_embedding_service
    if effective_project != _embedding_codegraph_prefix:
        if _cached_embedding_service is not None:
            _cached_embedding_service.close()
        _embedding_codegraph_prefix, _cached_embedding_service = effective_project, None

    # Create query interface
    querier = CodeGraphQuery(project=effective_project, peers=peers)

    # Connect to Weaviate
    if not querier.connect():
        if batch is not None:
            _HOOK_BATCHES[batch] = None
        return 1

    try:
        if batch is not None:
            _HOOK_BATCHES[batch] = None  # a failure answers the whole batch
            symbols, source_file, exclude_file, stamped = batch
            _HOOK_BATCHES[batch] = querier.hook_callers(
                list(symbols), source_file=source_file, exclude_file=exclude_file,
                stamp=compute_indexed_revision(str(_calling_project_root())) if stamped else None)
            return _print_hook_block(batch, args.target)

        # Execute command
        if args.command == 'search':
            querier.search_by_concept(args.query, args.collection, args.limit, args.detail,
                                       hook_format=getattr(args, 'hook_format', False),
                                       anchor=getattr(args, 'anchor', None),
                                       exclude_file=getattr(args, 'exclude_file', None),
                                       transcript=getattr(args, 'transcript', None))
        elif args.command == 'similar':
            querier.find_similar(args.reference, args.collection, args.limit)
        elif args.command == 'structure':
            querier.query_structure(
                args.query_type, args.target,
                hook_format=getattr(args, 'hook_format', False),
                indexed_revision=getattr(args, 'indexed_revision', False),
                source_file=getattr(args, 'source_file', None),
            )

        return 0

    except KeyboardInterrupt:
        print("\n\n⚠️  Interrupted by user")
        return 1
    except Exception as e:
        print(f"\n❌ Error: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1
    finally:
        querier.close()


if __name__ == "__main__":
    # v0.2.105: console-safe output on a Windows cp1252/OEM reader - the ONE
    # home is vco_lib.console_text.
    from vco_lib.console_text import harden_stdio
    harden_stdio()
    sys.exit(main())
