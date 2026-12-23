#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Knowledge Graph Weaviate Sync Script

Syncs knowledge graph markdown files to Weaviate collection.
Called by Claude hooks after file edits in knowledge/ directory.

Handles chunking for large files (>6k tokens) to stay within embedding model limits.

Usage:
    python .claude/scripts/sync_knowledge_graph.py <file_path>
    python .claude/scripts/sync_knowledge_graph.py --all  # Sync all knowledge files
    python .claude/scripts/sync_knowledge_graph.py --project-root <path> --all
        # v0.2.89: pin the TARGET project root explicitly (outranks every
        # env channel — the supported way to run a manual cross-project sync)

v0.2.92 WP-B1 — the COMPLETE flag vocabulary (any other `-`-prefixed argv
token is a hard usage error, exit 2, BEFORE any backend connection):

    --all            sync knowledge/ + docs/ trees, then refresh summaries
    --all-docs       sync docs/ only
    --check-drift    read-only drift scan (detect, never repairs)
    --rechunk        force the chunk-plan comparison for this run even when
                     NO chunker-revision crossing is pending in the deferral
                     ledger — the by-hand remedy for a re-cloned /
                     manifest-deleted project, which the revision gate
                     classifies as fresh and therefore never arms via the
                     ledger (MAJOR-R5-4). Entries whose stored plan already
                     matches still skip; only stale plans re-embed.
    --prune-missing  with a file list: a knowledge/ target that no longer
                     exists has its Weaviate rows deleted (by exact
                     file_path) instead of failing as "file not found" —
                     the post-commit KG reviewer's guard passes it when it
                     reverts a NEW node, so the embedding the project's
                     own edit-time sync minted does not outlive the file.
                     When the KG collection is the shared one (the
                     orchestrator root) only rows whose content_hash equals
                     the target's --prune-hash are deleted; with no hash
                     there, nothing is deleted. A non-root project with a
                     distinct shared collection also deletes the vanished
                     node's rows there — always hash-scoped the same way,
                     skipped with a reason when SHARED_KG_WRITE_DISABLED is
                     set or no hash names the path. Every pruned target
                     prints one `KG_PRUNE_RESULT {json}` line saying what
                     happened (vco_lib.kg_prune_result), with a
                     per-collection breakdown when the shared arm ran.
    --prune-hash <knowledge/rel.md>=<sha256>   (with --prune-missing,
                     repeatable) the content_hash of the bytes the vanished
                     node last had — scopes the shared-collection delete to
                     rows that carry exactly those bytes
    --project-root <path> | --project-root=<path>   pin the target root
                     (consumed at import; at most once)
    -h | --help      print usage

Exit codes: 0 = clean (skips are fine) · 1 = per-node/per-doc sync
failures · 2 = usage error or refused project root. Positional args are
sync targets (file list). The `.sh`/`.ps1` wrappers are dumb forwarders —
flags are validated HERE, in ONE home, so the vocabulary cannot drift
between the three entry points.
"""

import sys

# Console-safe stdout/stderr (v0.2.49 Bug L): see the `_harden_stdio()` call
# right after the vco_lib path bootstrap below — it is the first point at
# which the ONE home for that decision is importable.

import os
import re
import time
import yaml
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Mapping
import uuid

# VCO-REWIRE-BEGIN: orchestrator-root-resolution
# v0.2.92 (R4/R21) — INSTALL-TIME BAKED ROOT. `vco_lib/rewire.py` substitutes
# the placeholder below when this file is installed into a project, so the
# installed script can reach its orchestrator clone with NOTHING in the
# environment (the `_PROJECT_HOME` fallback below is the USER project root on
# an install, which has no vco_lib/). In the clone the placeholder stays
# literal, `Path("{{ORCHESTRATOR_ROOT}}")/"vco_lib"` is not a directory, and
# this block is inert — the validation IS the placeholder guard.
# It is used ONLY when NEITHER env pin ($VCT_ORCHESTRATOR_ROOT,
# $VCT_INSTALL_ROOT) names a real orchestrator root — a VALID pin always
# wins, a provably stale one is healed — and the ladder below is unchanged.
_VCO_BAKED_ORCHESTRATOR_ROOT = "{{ORCHESTRATOR_ROOT}}"
_vco_env_pins = [os.environ.get(_k, "").strip()
                 for _k in ("VCT_ORCHESTRATOR_ROOT", "VCT_INSTALL_ROOT")]
if (Path(_VCO_BAKED_ORCHESTRATOR_ROOT) / "vco_lib").is_dir() and not any(
    _p and (Path(_p) / "vco_lib").is_dir() for _p in _vco_env_pins
):
    os.environ["VCT_ORCHESTRATOR_ROOT"] = _VCO_BAKED_ORCHESTRATOR_ROOT

# Resolve vco_lib (lives next to claude_mcp_servers/ in the orchestrator clone).
# EmbeddingService is the v0.2.18 central dispatcher for embedding calls.
#
# weaviate_mcp is pip-installed as an editable package by install.py
# (A1, v0.2.38), so `from weaviate_mcp.chunking import TokenCounter` works
# without a sys.path entry.  vco_lib IS pip-installable too (pyproject
# `packages = ["vco_lib"]`), so this arm is the fallback for a Python that
# is NOT the install's venv — a bare `python3 .claude/scripts/...`.
# Resolution order for vco_lib:
#   1. $VCT_ORCHESTRATOR_ROOT               (set by .claude/env)
#   2. <project_home> in-tree fallback      (orchestrator clone)
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_HOME = _SCRIPT_DIR.parent.parent  # .claude/scripts/X → .claude → project

_env_root = os.environ.get("VCT_ORCHESTRATOR_ROOT", "").strip()
if _env_root and Path(_env_root).is_dir():
    _VCO_LIB_PARENT = Path(_env_root)
else:
    _VCO_LIB_PARENT = _PROJECT_HOME
if str(_VCO_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(_VCO_LIB_PARENT))
# VCO-REWIRE-END: orchestrator-root-resolution

# v0.2.49 Bug L, re-homed v0.2.105: emoji and non-ASCII messages must not
# crash on a Windows cp1252 console or pipe. The decision lives in ONE home,
# `vco_lib.console_text.harden_stdio` (the code-graph analyzer, the KG CLIs
# and install.py call the same function); it runs here, before the first
# print, now that vco_lib is importable. A real console keeps its encoding
# (the console API renders Unicode), a reader that declared UTF-8 gets
# UTF-8, any other pipe gets ASCII with readable stand-ins.
from vco_lib.console_text import harden_stdio as _harden_stdio  # noqa: E402

_harden_stdio()


# ──────────────────────────────────────────────────────────────────────
# v0.2.89 BUG 3 (Windows field audit): explicit project-root resolution.
#
# Pre-fix, the target root came from the inherited `KG_BASE_DIR` env with a
# script-location fallback. Every Claude Code session exports `KG_BASE_DIR`
# (via `.claude/settings.json env`), so a wrapper run from a session whose
# env belongs to ANOTHER project inherited the foreign root — and because
# `_resolve_collections()` keyed the hub resolver off the same value, the
# sync misrouted BOTH the walked tree AND the target collections coherently:
# it "succeeded" against the wrong project with zero diagnostics.
#
# Two legitimate callers disagree about who knows the true root:
#   * The LAUNCHER already sets the root env correctly — and relies on it
#     for the v0.2.77 orchestrator-copy wrapper fallback (when the
#     project-local wrapper is missing, the ORCHESTRATOR's wrapper runs,
#     whose location-derived root would be the orchestrator clone — wrong).
#   * A DIRECT CLI run from a foreign session has a POISONED env; the
#     wrapper's own location is correct.
#
# A single channel cannot serve both, so the fix is layered precedence with
# a NEW, non-leaking env name (set ONLY by the launcher and the kg-sync
# wrappers, never exported by Claude sessions → "set ⇒ deliberate"):
#
#   1. --project-root <path>   argv   (explicit human/tooling intent)
#   2. KG_SYNC_PROJECT_ROOT    env    (launcher + wrappers only — non-leaking)
#   3. KG_BASE_DIR             env    (LEGACY; still honored, logged as such)
#   4. script location                (_PROJECT_HOME)
#
# `main()` prints an unconditional resolution banner naming the root AND the
# channel it came from, and refuses (`exit 2`) to run a tree sync against a
# root that has neither `knowledge/` nor a docs root — converting silent
# wrong-tree runs into diagnosable failures.
# ──────────────────────────────────────────────────────────────────────


def _extract_cli_project_root(argv: "List[str]") -> "Optional[Path]":
    """Extract and REMOVE ``--project-root <path>`` / ``--project-root=<path>``
    from *argv* (mutates the list in place). Returns the path or None.

    Runs at module import — BEFORE ``_resolve_collections()`` and the
    ``PROJECT_ROOT`` assignment — so ``main()``'s manual positional dispatch
    (``--all`` / ``--all-docs`` / explicit file list) never sees the flag and
    stays untouched. A missing/empty value is a hard usage error (exit 2):
    an explicit flag pointing at nothing is always a caller mistake.
    """
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--project-root":
            if i + 1 >= len(argv) or not argv[i + 1].strip():
                print("❌ --project-root requires a path argument", file=sys.stderr)
                sys.exit(2)
            value = argv[i + 1]
            del argv[i:i + 2]
            return Path(os.path.abspath(value))
        if tok.startswith("--project-root="):
            value = tok.split("=", 1)[1]
            if not value.strip():
                print("❌ --project-root= requires a non-empty path", file=sys.stderr)
                sys.exit(2)
            del argv[i]
            return Path(os.path.abspath(value))
        i += 1
    return None


_CLI_PROJECT_ROOT: "Optional[Path]" = _extract_cli_project_root(sys.argv)


def _extract_rechunk_flag(argv: "List[str]") -> bool:
    """Extract and REMOVE every ``--rechunk`` token from *argv* (mutates
    the list in place). Returns True when the flag was present.

    Why the flag exists: the plan comparison that re-chunks stale-boundary
    entries is armed by :func:`_chunker_resync_pending`, which reads the
    deferral ledger — and a re-cloned / manifest-deleted project is
    classified FRESH by the revision gate, never receives that entry, and
    so was told by an old KNOWN_ISSUES remedy (``kg-sync --all``) to run a
    repair that hash-skipped everything. ``--rechunk`` makes the remedy
    TRUE for every population: the comparison runs for THIS run; entries
    whose stored plan already matches the current chunker still skip (no
    blind re-embed), everything else re-chunks under the current revision.

    Runs at module import — same pattern as ``--project-root`` — so the
    token is gone before ``_validate_argv_flags`` and ``main()``'s manual
    dispatch. Repeat occurrences are idempotent (all removed, one boolean).

    The ``tok == "--flag"`` comparison below is deliberate, not incidental:
    this script has no argparse, so the emitted-remediation gate
    (``tests/test_deferral_command_argparse_sweep.py``) recovers its accepted
    flags by SOURCE-MATCHING that exact idiom on the pre-scanners. Written any
    other way the flag is real at runtime but invisible to the gate, and the
    gate then reports every doc that names it as an invalid remediation — which
    is exactly what happened when this function first landed. Keep the shape
    aligned with :func:`_extract_cli_project_root`.
    """
    saw = False
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--rechunk":
            del argv[i]
            saw = True
            continue
        i += 1
    return saw


#: True when this run was invoked with ``--rechunk`` (MAJOR-R5-4): forces
#: the chunk-plan comparison even with no revision crossing pending in the
#: deferral ledger. Set ONCE at import by :func:`_extract_rechunk_flag`,
#: which also removes the token from ``sys.argv`` so ``main()``'s dispatch
#: and flag validation never see it.
_RECHUNK_FORCED = _extract_rechunk_flag(sys.argv)


def _extract_prune_missing_flag(argv: "List[str]") -> bool:
    """Extract and REMOVE every ``--prune-missing`` token from *argv*
    (mutates the list in place). Returns True when the flag was present.

    Why the flag exists (v0.2.103 R30 M3): the post-commit KG reviewer's
    guard deletes a NEW node it reverts and then re-syncs the path — but a
    missing file used to fail here as "file not found", so the rows the
    project's edit-time sync had already embedded for the reviewer's write
    stayed in the collection with no file behind them. With this flag a
    missing ``knowledge/`` target is removed through the ONE delete-by-
    file_path home (:func:`_delete_node_by_file_path`). Without it a
    missing target still fails, exactly as before — a typo'd path never
    deletes anything by accident.

    Same import-time ``tok == "--flag"`` idiom as :func:`_extract_rechunk_flag`
    (the emitted-remediation gate source-matches it).
    """
    saw = False
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--prune-missing":
            del argv[i]
            saw = True
            continue
        i += 1
    return saw


#: True when this run was invoked with ``--prune-missing`` (v0.2.103 R30
#: M3); see :func:`_extract_prune_missing_flag`.
_PRUNE_MISSING = _extract_prune_missing_flag(sys.argv)


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _extract_prune_hashes(argv: "List[str]") -> "Dict[str, str]":
    """Extract and REMOVE every ``--prune-hash <rel>=<sha256>`` pair from
    *argv* (mutates the list in place). Returns ``{rel: sha256}``.

    Why (v0.2.103 R33 N1): on the orchestrator root the KG collection IS the
    shared collection, and ``file_path`` is not project-qualified there — a
    sibling project's ``scope: shared`` row can carry the same relative path,
    so a bare delete-by-file_path is refused. The post-commit KG reviewer's
    guard knows the exact bytes of the node it reverted and passes their
    ``content_hash`` (``vco_lib.knowledge_residue.content_signature_of_file_bytes``,
    the one signature home the sync stores); the prune then deletes only the
    rows carrying THAT hash. A malformed value, or the flag without
    ``--prune-missing``, is a usage error (exit 2) — same import-time
    ``tok == "--flag"`` idiom as :func:`_extract_prune_missing_flag`.
    """
    out: "Dict[str, str]" = {}
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--prune-hash":
            value = argv[i + 1] if i + 1 < len(argv) else ""
            rel, sep, digest = value.rpartition("=")
            digest = digest.strip().lower()
            if not sep or not rel.strip() or not _SHA256_HEX.fullmatch(digest):
                print("❌ --prune-hash requires <knowledge/rel.md>=<sha256 hex>"
                      f" (got: {value!r})", file=sys.stderr)
                sys.exit(2)
            # POSIX spelling, like every stored file_path (to_posix_rel is
            # imported further down, after this import-time pre-scan).
            out[rel.strip().replace("\\", "/").removeprefix("./")] = digest
            del argv[i:i + 2]
            continue
        i += 1
    if out and not _PRUNE_MISSING:
        print("❌ --prune-hash is only meaningful with --prune-missing",
              file=sys.stderr)
        sys.exit(2)
    return out


#: ``{rel: content_hash}`` from ``--prune-hash`` (v0.2.103 R33 N1); see
#: :func:`_extract_prune_hashes`.
_PRUNE_HASHES = _extract_prune_hashes(sys.argv)


def _resolve_project_root() -> "Tuple[Path, str]":
    """Resolve the target project root with the v0.2.89 layered precedence.

    Returns ``(root, source)`` where *source* names the channel that won —
    printed by ``main()``'s resolution banner so a misrouted run is
    diagnosable from its output. Empty/whitespace-only env values are
    treated as unset (skip to the next channel).
    """
    if _CLI_PROJECT_ROOT is not None:
        return _CLI_PROJECT_ROOT, "--project-root"
    new_env = os.environ.get("KG_SYNC_PROJECT_ROOT", "").strip()
    if new_env:
        return Path(new_env), "KG_SYNC_PROJECT_ROOT"
    legacy = os.environ.get("KG_BASE_DIR", "").strip()
    if legacy:
        return Path(legacy), "KG_BASE_DIR (legacy env — consider --project-root)"
    return _PROJECT_HOME, "script location"


# Resolved ONCE at module top so `_resolve_collections()` below keys the hub
# resolver off the SAME root the sync walks (the pre-fix asymmetry between
# the walked tree and the collection names is what made BUG 3 silent).
PROJECT_ROOT, _PROJECT_ROOT_SOURCE = _resolve_project_root()

# v0.2.52 (Known Issue 6, Sub-issue A): silence
# ``AuthlibDeprecationWarning: authlib.jose module is deprecated`` from
# ``weaviate-client``'s transitive ``authlib`` dep during module import.
# Without this filter the warning lands in the user's terminal on every
# fresh ``install.py`` KG-seed run, which is alarming (and is the warning
# user-reported as Known Issue 6).  MUST run BEFORE ``import weaviate``.
# See ``claude_mcp_servers/weaviate_mcp/server.py`` for the matching
# filter at the MCP-server level.
import warnings as _kg_warnings  # noqa: E402 - must follow the sys.path bootstrap above; this line OPENS the AuthlibDeprecationWarning filter block that must itself run before `import weaviate`
try:
    from authlib.deprecate import AuthlibDeprecationWarning as _AuthlibDeprecationWarning  # type: ignore
    _kg_warnings.filterwarnings("ignore", category=_AuthlibDeprecationWarning)
except ImportError:
    _kg_warnings.filterwarnings(
        "ignore",
        message=r".*authlib.*deprecated.*",
        category=DeprecationWarning,
    )

# NOTE: this bare `import weaviate` is a DELIBERATE, load-bearing side-effect
# import — NOT dead code (do not "clean it up"). It must appear AFTER the
# AuthlibDeprecationWarning filter block above and BEFORE any other weaviate
# submodule import, because importing weaviate transitively imports authlib,
# which force-installs `simplefilter('always', AuthlibDeprecationWarning)` at
# import time. Pinned by tests/test_no_authlib_deprecation_warning.py
# (::test_sync_knowledge_graph_filter_block_present). The v0.2.77 Part 7a
# connect-helper convergence removed the only *runtime* `weaviate.` reference,
# so ruff now flags F401 — suppressed here because the import's value is the
# import-time side effect, not the bound name.
import weaviate  # noqa: F401,E402 - the value is the import-time side effect (authlib force-installs its own warning filter), not the bound name; and it must follow the filter block above
from weaviate.classes.query import Filter  # noqa: E402 - must follow the AuthlibDeprecationWarning filter block above, which MUST run before `import weaviate`
# W8 (v0.2.92): `Chunker` is no longer imported here — this script does not
# construct one any more. The plan (gate + boundaries) comes from
# `kg_chunk_plan.plan_node_chunks`, which binds its OWN sibling `Chunker`;
# a second binding here could resolve to a different checkout's chunking
# module and re-open the very divergence W8 closed.
from weaviate_mcp.chunking import TokenCounter  # noqa: E402 - must follow the AuthlibDeprecationWarning filter block above, which MUST run before `import weaviate`

# v0.2.18: central embedding dispatcher. Replaces the inline Ollama call
# that was hardcoded to qwen3-embedding (and threw RuntimeError when
# ACTIVE_EMBEDDING was anything else — audit finding KG-W1, 2026-04-30).
# EmbeddingService.for_project() picks the right backend (ollama / openai)
# AND the right named-vector slot (qwen3_embed / openai_text_embed /
# arctic2_embed / ...) from the environment, so this script no longer
# cares about ACTIVE_EMBEDDING or EMBEDDING_MODEL directly.
from vco_lib.embedding_service import (  # noqa: E402 - must follow the AuthlibDeprecationWarning filter block above, which MUST run before `import weaviate`
    EmbeddingService,
    NoEmbeddingBackendError,
)
# W3 (v0.2.92 wiring audit): the truncation-tag properties are derived by the
# ONE shared stamper (vco_lib home — importable from every writer layer), so
# kg-sync, the MCP store, and the single-slot patch writers cannot drift.
from vco_lib.kg_truncation_tags import truncation_tag_properties  # noqa: E402 - must follow the AuthlibDeprecationWarning filter block above, which MUST run before `import weaviate`
from vco_lib.embed_split import embed_rows as _embed_rows, stored_rows_cover_plan as _stored_rows_cover_plan  # noqa: E402 - v0.2.106 split on refusal; same import-order constraint as the group above
# v0.2.94: the named-vector slot has ONE home. The WRITER (this script) and
# every READER (detect_duplicates.py, search_knowledge.py, the MCP write path)
# resolve it through the same helper, so a scan cannot target a slot the sync
# never populated — the divergence that left the duplicate scanner querying no
# slot at all on multi-vector collections.
from vco_lib.kg_vector_slot import active_text_vector_slot, collection_vector_slots  # noqa: E402 — must follow the AuthlibDeprecationWarning filter block above, like every import in this group
# v0.2.102 W6-I: which model each KG collection is searched/written with
# (recorded vs selected target, the additive fill) — one home.
from vco_lib import kg_embed_model as _kg_embed_model  # noqa: E402 - must follow the AuthlibDeprecationWarning filter block above, like every import in this group
# v0.2.92 WP-B1 (D13): the canonical file_path shape helper. `to_posix_rel`
# is pure + dependency-free (see its docstring); importing it loudly here
# (never an inline copy) because every Weaviate write below must store ONE
# shape so delete-by-file_path upserts stay idempotent across OSes.
from vco_lib.paths import to_posix_rel  # noqa: E402 - must follow the AuthlibDeprecationWarning filter block above, which MUST run before `import weaviate`
# v0.2.95: the embed-skip path's METADATA repair. The decision (which stored
# properties are stale, and may they be judged at all) is pure and lives in
# vco_lib next to the code graph's SKIP/STAMP/EMBED classifier whose
# vocabulary it reuses; only the `data.update` call stays here.
from vco_lib.kg_metadata_repair import (  # noqa: E402 — same import-order constraint as the group above
    REPAIRABLE_PROPERTIES,
    RowAction as _MetadataRowAction,
    apply_metadata_repair,
    plan_metadata_repair,
)
# v0.2.96 (D-1): the `[VCO-EVENT]` line GRAMMAR + env gate + soft-fail. One
# Python home, shared with install.py's mirror and locked against the Rust
# consumer (`update_pipeline.rs`) by a parity test — this script used to
# format the line itself.
from vco_lib import progress_event as _progress_event  # noqa: E402 — same import-order constraint as the group above
# v0.2.96: the Weaviate base-URL precedence (WEAVIATE_URL > WEAVIATE_PORT >
# the canonical port) has ONE home. A CALL, not a mirror — every import in
# this group is unguarded, so vco_lib is importable wherever this script runs
# at all; `WeaviateWrapper.__init__` already reaches this same module lazily
# for `connect_v4`.
from vco_lib.weaviate_helpers import weaviate_url_default  # noqa: E402 — same import-order constraint as the group above
from vco_lib.local_model_server.endpoint import base_url as _local_models_base_url  # noqa: E402 — same import-order constraint as the group above
# v0.2.106: no create while a delete of a case-variant of the name is still replayable.
from vco_lib.weaviate_case_history import guard_create as _no_case_twin  # noqa: E402 — same import-order constraint as the group above
from vco_lib.containers import runtime_command_hint as _runtime_command_hint  # noqa: E402 — same import-order constraint as the group above
# v0.2.101 (item 3): the archived-node predicate has ONE home. The seed's
# change check (vco_lib.install_weaviate) must skip exactly what this script
# skips — otherwise archived nodes (which never get a stored content_hash) are
# re-listed as "changed" on every update. Import, not a second copy.
from vco_lib import kg_node_access as _kg_node_access  # noqa: E402 — same import-order constraint as the group above
from vco_lib.kg_node_status import is_archived_node as _is_archived_node_shared  # noqa: E402 — same import-order constraint as the group above
# v0.2.111 (context-index lane): WHICH files the Development collection
# indexes (docs/ + documents/ + .claude/context/, their doc_kind, the PDF
# text) has ONE home, and the removed/moved/archived rows leave through the
# ONE orphan core (`vco_lib.codegraph_path_reconcile.reconcile_core`).
from vco_lib import dev_doc_index as _dev_docs  # noqa: E402 — same import-order constraint as the group above
from vco_lib import doc_row_reconcile as _doc_rows  # noqa: E402 — same import-order constraint as the group above
# The STORAGE-LAYER content signature (the ``content_hash`` every row
# carries): sha256 of the node minus its frontmatter ``updated:`` line, so a
# timestamp-only edit hashes identically (v0.2.14) and an unchanged file is
# embed-skipped. Its one home is ``vco_lib.knowledge_residue`` (v0.2.103 R33
# N1 collapsed the former mirror): the post-commit KG reviewer's guard hashes
# a node it reverts with the same function and hands that hash to
# ``--prune-hash``, so the two can never disagree. Intentionally distinct from
# the RETRIEVAL content-identity hash (rl_client/content_dedup.content_sha) —
# the v0.2.70 dedup triage keeps them separate on purpose; do NOT converge.
from vco_lib.knowledge_residue import (  # noqa: E402 — same import-order constraint as the group above
    content_signature_excluding_updated as _content_signature_excluding_updated,
)
# v0.2.101 B3: `file_path` / `title` are word-TOKENIZED, so a Weaviate `Equal`
# returns token-superset rows of OTHER nodes. Every read here that deletes,
# judges, or picks rows narrows with the filter and confirms in Python through
# this one home (shared with the MCP `store_knowledge_node`).
from vco_lib.weaviate_exact_match import (  # noqa: E402 — same import-order constraint as the group above
    fetch_exact_path_rows as _fetch_exact_path_rows,
    fetch_matching_rows as _fetch_matching_rows,
    is_same_title as _is_same_title,
    path_narrowing_filter as _path_narrowing_filter,
)

# Try to import query logger.
#
# v0.2.81 FN-2: target the SHIPPED `weaviate_mcp.query_logger` package
# module and DROP the dead `.claude/logs` sys.path insert — that dir holds
# no query_logger.py, so the pre-fix bare `from query_logger import ...`
# could never resolve → HAS_LOGGER silently False on every install → every
# kg-sync (the hook that fires on knowledge/ edits) lost its telemetry
# row. The guard is retained because telemetry is optional-by-design (a
# partial install must still sync the node); with the package target it
# passes on every healthy install and only trips on a broken one.
try:
    from weaviate_mcp.query_logger import ToolUsageLogger
    HAS_LOGGER = True
except Exception:
    HAS_LOGGER = False

# Configuration - Read from environment variables (set by MCP servers or project settings)
# Note (v0.2.18 + v0.2.52 V52-AJ): EMBEDDING_MODEL / ACTIVE_EMBEDDING are NOT
# read here directly. They are resolved by `EmbeddingService.for_project()`
# which consults (in order):
#   1. `os.environ[ACTIVE_EMBEDDING / EMBEDDING_MODEL]` — explicit caller env.
#   2. `launcher.db app_state[embedding.active_profile]` — what the
#      launcher's Identity tab + install.py preset chooser stored.
#   3. `"qwen3"` final fallback (free-tier install, no launcher).
# Install.py threads the resolved env into this script's subprocess on
# fresh / --update runs (via `_subprocess_env_with_embedding` in install.py),
# so this script sees a non-empty ACTIVE_EMBEDDING even when the user
# shell has no such env set — this is the fix for the Windows + CPU-only
# stuck-at-40-with-qwen3 install bug (v0.2.52 V52-AJ, 2026-06-09).
# Keeping the env names in `_redacted_env_snapshot()` failure log helps
# diagnose drift.
WEAVIATE_URL = weaviate_url_default()
# The local model server through the ONE reader (LOCAL_MODELS_URL, else
# localhost:11435).
OLLAMA_URL = _local_models_base_url()
GRPC_PORT = int(os.getenv("GRPC_PORT", "50052"))


def _shared_kg_from_launcher_db(project_root: Path) -> str:
    """The hub-less middle tier for the SHARED collection name (v0.2.96 WP-2(b)).

    Completes the chain hub (authoritative, v0.2.21 contract) → launcher.db
    READ-ONLY (this tier) → env default. Called ONLY from the hub-failure
    branch of :func:`_resolve_collections` — when the hub can answer it
    stays the single source of truth and this tier never runs.

    Implementation discipline (review m-2): this CALLS ``vco_lib`` and
    contains no DB-reading code of its own — the read-only surface
    (``get_kg_binding`` / ``get_orchestrator_root_bindings``) plus, since
    v0.2.96, ``module_gated_delivery.resolve_project_id_for_folder`` for the
    folder→project-id step.

    v0.2.96 (ship-gate D-4): that last delegation is the fix for a second
    implementation this function shipped with. It used to walk
    ``list_registered_projects()`` and compare
    ``str(Path(folder).resolve())`` itself, while the folder→UUID resolver
    extracted THIS SAME CYCLE (``resolve_project_id_for_folder``, WP-10,
    which its own module header calls "ONE home for the pattern") compares
    through ``_canonical_path_eq``. The two are not equivalent: the shared
    one is case-INSENSITIVE on Windows, because NTFS is, so a launcher.db
    row spelled ``C:\\Users\\Foo\\Proj`` against a resolved root
    ``C:\\users\\foo\\proj`` matched there and MISSED here — and a miss here
    silently drops to the env tier, i.e. back to the stale default class
    this whole tier exists to displace.

    Relationship to install.py's V44-G1 hybrid chain
    (install.py:15100-15480, which reads ``get_orchestrator_root_bindings``
    at install.py:15414): that chain resolves the canonical root name from
    env-vs-DB with Weaviate existence checks, then REBINDS the DB binding
    rows and threads ``KG_COLLECTION`` — its explicit overlay (install.py's
    step-5 env threading) never sets ``SHARED_KG_COLLECTION``; the child still sees one
    only because `_subprocess_env_with_embedding` (~:14253) copies
    os.environ wholesale — into this child. This tier reads the SAME rows,
    read-only, AFTER that decision, so it can only ever surface a name
    V44-G1 has already recorded as canonical; neither side writes here and
    both read one row source, so the two middle tiers cannot diverge.
    Where env and DB disagree on a subsequent update V44-G1 lets the DB
    win — this tier mirrors that by preferring the DB row over the env
    default (the 2026-09-20 update hang, register issue 2: the env default
    named a stale pre-0.2.74 old-schema class while the DB held canonical).

    Lookup order:

    1. The registered project whose ``folder_path`` IS this sync's root —
       the same by-folder answer the hub's ``/projects/by-path`` route
       gives when it is up — via ``resolve_project_id_for_folder`` then
       ``get_kg_binding(pid, "shared")``.
    2. The orchestrator-root row (host-keyed, so a moved-not-yet-
       re-registered root still resolves) via
       ``get_orchestrator_root_bindings()`` — also the machine's canonical
       shared class, which is what the DEFAULT env value names on a
       default install.

    Soft-fail by construction on absent / busy / locked / foreign-schema
    launcher.db (every reader helper returns ``None``; the outer
    ``except`` covers import failures too): the env tier answers next and
    nothing is printed. The update window's real DB state is "launcher
    closed, file on disk" — the normal case, not an error.
    """
    return _kg_binding_from_launcher_db(project_root, "shared")


def _kg_binding_from_launcher_db(project_root: Path, role: str) -> str:
    """The ONE hub-less launcher.db tier for a KG binding name (v0.2.106).

    Both roles go through this lookup: by the registered project folder
    (``resolve_project_id_for_folder`` → ``get_kg_binding(pid, role)``). Only
    the SHARED role then falls back to the orchestrator-root row (host-keyed):
    the shared class is machine-wide, so the root's shared binding is every
    project's. The root's PRIMARY class is the root's own private KG — an
    unregistered folder (CLI-added, mid-move, symlinked path) answers ``""``
    for primary so the env ``KG_COLLECTION`` decides, never the root's class
    (v0.2.106 review C-H1: the fallback would have upserted a foreign
    project's notes into the root's KG). ``""`` on any failure.

    The PRIMARY role joined in v0.2.106 for the field defect where a project's
    ``kg-sync --all`` read the env ``KG_COLLECTION`` on a hub-down run (an
    update window) while the doctor read the launcher BINDING: the sync found
    the notes in the shared class, reported "already current", and the doctor
    reported the same notes disk-only. One rule (the binding is the project's
    collection) now answers both surfaces when the hub cannot.
    """
    try:
        from vco_lib.launcher_db_reader import (
            get_kg_binding,
            get_orchestrator_root_bindings,
        )
        from vco_lib.module_gated_delivery import resolve_project_id_for_folder

        pid = resolve_project_id_for_folder(Path(project_root))
        if pid:
            name = get_kg_binding(pid, role)
            return (name or "").strip()
        if role != "shared":
            return ""
        _db_primary, db_shared = get_orchestrator_root_bindings()
        return (db_shared or "").strip()
    except Exception:  # noqa: BLE001 — the tier must never raise
        return ""


# v0.2.21 Step 18 (caller migration): resolve project-scoped collection
# names via the launcher's vct-hub. Falls back to env vars when the hub
# is unreachable (launcher not running, project not registered). The
# resolver emits its own rate-limited warning so callers don't need to
# log anything extra. See `.claude/context/plans/v0.2.21-resolver-design.md`.
# v0.2.96 WP-2(b): the fallback is now a CHAIN — hub → launcher.db
# (read-only, `_shared_kg_from_launcher_db`) → env — for the SHARED name.
def _resolve_collections() -> tuple[str, str, str, bool]:
    """Return (kg_collection, development_collection, shared_kg_collection,
    kg_positively_resolved) via hub, launcher.db, env-fallback.

    The hub resolver is authoritative when reachable (v0.2.21 contract: the
    launcher's per-project resolution wins over ambient env, so a stale env
    var can't misroute the normal in-project sync). The resolver is queried
    against the TARGET PROJECT ROOT — the SAME ``PROJECT_ROOT`` the sync
    walks, resolved at module top with the v0.2.89 layered precedence
    (``--project-root`` argv > ``KG_SYNC_PROJECT_ROOT`` env > legacy
    ``KG_BASE_DIR`` env > script location):

      * Normal in-project run: no explicit channel is set, so we resolve
        from the script's location → the project's own config.
      * Manual cross-project seed: run the script by hand against a
        DIFFERENT project with ``--project-root <path>`` (the supported
        channel since v0.2.89; the legacy ``KG_BASE_DIR`` env export still
        works but is outranked by the explicit flag and by the launcher's
        ``KG_SYNC_PROJECT_ROOT``). The hub is resolved against that root so
        the collection names match the project whose tree is actually being
        walked — keying the resolver off the target root preserves the
        file-root vs collection-name symmetry without inverting hub
        precedence.

    v0.2.89 BUG 6: the third element is the shared-KG collection name
    (``cfg.shared_kg_collection``, env fallback ``SHARED_KG_COLLECTION``,
    empty allowed) — consumed by the ``scope: shared`` frontmatter routing
    in ``sync_node``.

    VCT_DISABLE_HUB_RESOLVER short-circuit for the test session. See
    ``server.py::_try_resolve_project_config`` for the matching guard +
    ``tests/conftest.py`` for the autouse fixture.

    The FOURTH element (v0.2.95 round-6 ship-gate MINOR-1) is whether the KG
    name came from somewhere that POSITIVELY named it — the hub, or a
    non-empty ``KG_COLLECTION`` — as opposed to the literal ``"KnowledgeGraph"``
    default this function falls back to when nothing is configured. Only this
    function can tell those apart: every caller downstream sees one string and
    a real collection genuinely CAN be called ``KnowledgeGraph``. The one
    consumer is :func:`_record_metadata_repair_pass`, which must not record a
    whole-tree pass performed against a collection the user does not read;
    `--check-drift` answers the same question its own way (it passes the RAW
    env var to ``check_kg_binding``) and is deliberately left alone.
    """
    if os.environ.get("VCT_DISABLE_HUB_RESOLVER"):
        return (
            os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            os.getenv("DEVELOPMENT_COLLECTION", ""),
            os.getenv("SHARED_KG_COLLECTION", ""),
            bool(os.getenv("KG_COLLECTION", "").strip()),
        )
    try:
        from vco_lib.project_config import resolve  # type: ignore[import-not-found]
        # Resolve against the TARGET project root (v0.2.89 BUG 3: the same
        # module-top resolution the sync walks — argv/env/location layered).
        cfg = resolve(PROJECT_ROOT)
        return (
            cfg.kg_collection or os.getenv("KG_COLLECTION", "KnowledgeGraph"),
            cfg.development_collection or os.getenv("DEVELOPMENT_COLLECTION", ""),
            cfg.shared_kg_collection or os.getenv("SHARED_KG_COLLECTION", ""),
            bool(
                (cfg.kg_collection or os.getenv("KG_COLLECTION", "") or "").strip()
            ),
        )
    except Exception:
        # v0.2.96 WP-2(b): the hub-less middle tier (review m-2). Before
        # falling to env, ask launcher.db READ-ONLY for the shared binding.
        # install.py's EXPLICIT overlay threads KG_COLLECTION into the sync
        # children but never SHARED_KG_COLLECTION (the overlay is part of
        # install.py's step-5 env threading; the later `_subprocess_env_with_embedding`
        # around :14253 copies os.environ wholesale, which is why a
        # SHARED_KG_COLLECTION inherited from the spawning shell still
        # reaches the child — review MINOR-3 wording), so on a hub-down
        # update window the env tier for the SHARED name is whatever
        # default the spawning process carried — on machines with a
        # pre-0.2.74 history that default names a stale old-schema class
        # (register issue 2, the 2026-09-20 update hang). See
        # `_shared_kg_from_launcher_db` for the V44-G1 reconciliation and
        # the soft-fail contract.
        # v0.2.106: the PRIMARY name joins the shared one in this tier. On a
        # hub-down run the env KG_COLLECTION used to win, so a stale/foreign
        # value made the sync read a different class than the doctor's
        # binding-based census (the "already current" vs "disk-only"
        # disagreement); the binding is the one rule both surfaces use.
        _db_primary = _kg_binding_from_launcher_db(PROJECT_ROOT, "primary")
        _db_shared = _shared_kg_from_launcher_db(PROJECT_ROOT)
        _env_kg = os.getenv("KG_COLLECTION", "KnowledgeGraph")
        if _db_primary or _db_shared:
            # WP-2 review MINOR-1: one stderr line so the tier's engagement
            # is observable — a silent middle tier that fixes the 2026-09-20
            # hang is indistinguishable from one that never ran. stderr,
            # never stdout (the JSON-contract rule).
            print(
                "[kg-sync] hub unreachable; collection binding resolved "
                f"from launcher.db (read-only): primary="
                f"{_db_primary or '(env)'} shared={_db_shared or '(env)'}",
                file=sys.stderr,
            )
            return (
                _db_primary or _env_kg,
                os.getenv("DEVELOPMENT_COLLECTION", ""),
                _db_shared or os.getenv("SHARED_KG_COLLECTION", ""),
                bool((_db_primary or os.getenv("KG_COLLECTION", "")).strip()),
            )
        return (
            _env_kg,
            os.getenv("DEVELOPMENT_COLLECTION", ""),
            os.getenv("SHARED_KG_COLLECTION", ""),
            bool(os.getenv("KG_COLLECTION", "").strip()),
        )


#: ``_KG_COLLECTION_RESOLVED`` is False exactly when ``COLLECTION_NAME`` is the
#: literal fallback default rather than a name anything configured — see the
#: resolver's docstring for why only it can tell those apart.
(
    COLLECTION_NAME,
    _RESOLVED_DEV_COLLECTION,
    SHARED_COLLECTION_NAME,
    _KG_COLLECTION_RESOLVED,
) = _resolve_collections()
DUAL_EMBEDDING_ENABLED = os.getenv("DUAL_EMBEDDING_ENABLED", "true").lower() == "true"

# Chunking configuration for embedding limits.
#
# v0.2.28 (2026-05-23): every embedding model gets a chunk size tuned to its
# context window instead of the pre-v0.2.28 hardcoded `max_tokens=2500`
# (correct for qwen3-embedding:0.6b, but over-chunking a 512-token model ~5x
# and under-using a 32k one).
#
# W8 (v0.2.92 wiring audit): the plan itself — the single-vs-multi gate AND
# the boundaries — is `_plan_for(server, content)` below, one call into
# `weaviate_mcp.kg_chunk_plan.plan_node_chunks`, shared with the MCP
# `store_knowledge_node` write, the `--rechunk` plan comparison and the
# shipped-sidecar generator. The old module-level `MAX_EMBEDDING_TOKENS = 2500`
# fallback lives there now as `LEGACY_FALLBACK_MAX_TOKENS`: two writers with
# two *different* no-model fallbacks (2 500 here vs 2 000 in the MCP) is
# exactly the divergence W8 removed, so there is one number and it is not
# here.


def _active_model_id(server) -> str:
    """The ACTIVE text model id this sync embeds with, or ``""``.

    ONE resolution home for every plan helper below. The channel is
    ``server.embedding_service.text_model_id`` — the id the service will
    actually embed with, which ``EmbeddingService.for_project()`` sets from
    ``resolve_active_text_model_id()``, the SAME resolver the MCP store's
    ``_active_chunk_model_id()`` uses. So both W8 writers plan for the
    model that embeds, and for the same one. ``""`` (no server / no
    service — test harnesses that construct chunks directly) selects the
    shared module's legacy fallback preset.
    """
    try:
        return server.embedding_service.text_model_id  # type: ignore[attr-defined]
    except Exception:
        return ""


def _plan_for(server, content: str, *, source_id: str = "",
              metadata: "Optional[dict]" = None):
    """The chunk plan for ``content`` — W8's ONE computation.

    Both KG WRITE paths in this script (``sync_node``, ``sync_doc``) call
    THIS, and so does the MCP ``store_knowledge_node`` and the
    ``--rechunk`` plan comparison (``_stored_plan_matches_current``), via
    ``weaviate_mcp.kg_chunk_plan.plan_node_chunks``. Deriving the gate and
    the boundaries from two separate calls is what let the two writers
    drift in the first place; there is now one call and one answer.
    """
    from weaviate_mcp.kg_chunk_plan import plan_node_chunks as _shared_plan
    return _shared_plan(
        content, _active_model_id(server),
        source_id=source_id, metadata=metadata or {},
    )


# ──────────────────────────────────────────────────────────────────────
# v0.2.92 — chunk-plan transition repair (revision-crossing re-chunk).
#
# `_CHUNKER_REVISION` (weaviate_mcp/chunking.py) moved from v0.2.88 to
# v0.2.92 with the qwen3 chunk budget clamped 13 500 → 8 192 counter-units.
# Rows written under the old budget keep their old boundaries (for content
# between the two budgets: silently Ollama-truncated vectors). The embed-skip
# gate above cannot see this: `chunk_count_ok` compares the stored rows
# against THEMSELVES, so a boundary change is invisible and every entry is
# skipped forever. While the project's deferral ledger carries
# `chunker_preset_overhaul_pending` — emitted by the revision gate
# (`vco_lib.chunker_revision.gate` / the launcher's R2-4 boot flow) exactly
# when the sentinel crossed — the skip additionally requires the stored
# plan to match what the CURRENT chunker would produce for this content.
# Entries whose plan is unchanged still skip (the overwhelming majority:
# measured 17 of 998 across templates/knowledge + the maintainer's private
# knowledge/ + repo docs/ for this transition); only changed plans pay an
# embed. The per-run plan CPU for all 998 files measured 11 ms total.
# ──────────────────────────────────────────────────────────────────────

#: The deferral condition the revision gate emits on a `_CHUNKER_REVISION`
#: crossing. Its presence in the project ledger is the ONE durable signal
#: that a boundary change is pending repair — no new app_state key or
#: kg_syncs column is needed: the ledger already carries exactly this
#: "crossing detected, remedy owed" state, and it is what the user is told
#: to act on. v0.2.95 F1: that lifecycle now EXISTS — the entry's own
#: promise ("self-resolves on the next bundle update") was unimplemented, so
#: this comparison was in fact paid forever. Both halves of the remedy stamp
#: `.claude/state/chunker-resync.json` (`_record_chunker_resync_kg_half` here;
#: `analyze_code_graph.py` for the code graph) and the registry probe
#: `chunker_resync_still_owed` retires the row once both name the current
#: revision — at which point the comparison stops being paid, as intended.
_CHUNKER_RESYNC_CID = "chunker_preset_overhaul_pending"

#: Lazily-filled per-process cache of the ledger probe (the ledger does not
#: change during one sync run; a fresh process re-probes).
_resync_pending_cache: "Optional[bool]" = None

#: Run-level count of entries re-embedded ONLY because their stored chunk
#: plan predates the current chunker revision (mirrors _SHARED_ROUTED_COUNT).
_RECHUNKED_COUNT = 0

#: v0.2.95: run-level count of NODES whose stored metadata was patched on the
#: embed-skip path (text unchanged, properties stale — see
#: `_repair_stale_metadata`). Zero embeds are attributable to these.
_METADATA_REPAIRED_COUNT = 0

#: v0.2.95: run-level count of nodes whose metadata repair could NOT complete.
#: Separate from the success counter on purpose — a repair that failed is owed
#: work, and a soft-fail that never reaches the run report is a silent one.
_METADATA_REPAIR_FAILED_COUNT = 0


def _chunker_resync_pending() -> bool:
    """True while a chunker-revision crossing is pending repair for THIS
    project's KG (the deferral ledger carries `chunker_preset_overhaul_pending`
    AND the KG half is not yet recorded at the current revision in
    `.claude/state/chunker-resync.json`), OR this run passed ``--rechunk``
    (MAJOR-R5-4).

    Scoped to the transition by design (brief constraint): an install
    already at the current revision has no such entry — the revision gate
    emits it only on a crossing — so the plan comparison is never paid
    there. An UNREADABLE ledger is "cannot determine whether a repair is
    owed", and the conservative direction is to run the comparison (pure
    CPU, milliseconds; it can only repair, never damage) rather than skip
    it and freeze stale boundaries.

    ``--rechunk`` overrides the ledger signal for ONE run: a re-cloned /
    manifest-deleted project never receives the entry (the revision gate
    classifies it fresh), so the by-hand remedy must be able to arm the
    comparison without it. The comparison is still a comparison — entries
    whose stored plan matches the current chunker keep skipping.
    """
    global _resync_pending_cache
    if _RECHUNK_FORCED:
        # Checked BEFORE the cache: the cache is only ever written on the
        # ledger path, and --rechunk must arm the comparison even when the
        # cached ledger answer is False.
        return True
    if _resync_pending_cache is not None:
        return _resync_pending_cache
    try:
        from vco_lib.deferral_report import DeferralReport

        pending = DeferralReport.read(PROJECT_ROOT).has_condition(
            _CHUNKER_RESYNC_CID
        )
    except Exception:  # noqa: BLE001 — cannot determine → compare (cheap)
        pending = True
    if pending:
        # v0.2.107: the entry stays until the CODE-GRAPH half is recorded too,
        # but this script's half is over once a clean `--all` stamped it — and
        # the split-rows heal (`_split_rows_heal_reason`, arm 2) keeps no
        # per-row record, so without this every later pass re-embedded the
        # same nodes. Only a positive "recorded at the current revision"
        # disarms; an unreadable stamp or revision keeps the comparison armed.
        try:
            from vco_lib.chunker_revision import kg_half_recorded

            if kg_half_recorded(PROJECT_ROOT) is True:
                pending = False
        except Exception:  # noqa: BLE001 — cannot determine → stay armed
            pass
    _resync_pending_cache = pending
    return pending


def _stored_plan_matches_current(
    server: "WeaviateMCPServer",
    collection,
    canonical_fp: str,
    content: str,
    stored_row_count: int,
) -> bool:
    """True only when the STORED chunk rows are provably identical to what
    the CURRENT chunker would produce for ``content``.

    Compares the chunk DECISION (single vs multi, via the same
    ``_plan_for`` gate the write path uses) and, for multi-chunk
    plans, the boundaries themselves (stored chunk contents vs the current
    chunker's chunk contents, chunk_num by chunk_num) — a budget change can
    move boundaries WITHOUT changing the count, and a count-only check
    would skip exactly those rows (measured: a 20 763-unit node re-plans
    3→3 chunks with different boundaries).

    "Could not determine" is NOT "current": a missing/non-int ``chunk_num``,
    a row-set that changed between the two fetches, or ANY planner error
    returns False, so the caller falls through to re-embed — the repair
    runs rather than a skip that would freeze stale boundaries. Raises are
    NOT caught here on purpose: the embed-skip block's existing soft-fail
    ``except`` turns any raise into the same conservative fall-through.
    """
    # W8: the comparison plans through the SAME call the two WRITE paths in
    # this script make (``_plan_for`` → ``kg_chunk_plan.plan_node_chunks``,
    # which the MCP store also calls), so what this judges "current" against
    # is by construction what either writer stored.
    _plan = _plan_for(server, content, source_id="plan-check")
    plan_total = _plan.total
    # The texts the writers EMBED: the full file for a single-chunk plan.
    plan_contents: List[str] = (
        [content] if _plan.is_single else [c.content for c in _plan.chunks]
    )

    if stored_row_count < plan_total:
        return False
    if stored_row_count == plan_total == 1:
        return True

    # v0.2.106 split on refusal: a chunk the model refused whole is stored as
    # several CONSECUTIVE rows whose texts concatenate to that chunk, so more
    # rows than plan chunks can still be current — the stored texts decide.
    # Second fetch pulls just this entry's chunk contents.
    # v0.2.101 B3: through the exact-path reader — the tokenized filter alone
    # also returns token-superset siblings' chunks, which would make the count
    # below never match (a needless re-chunk of an up-to-date entry).
    fetched_rows = _fetch_exact_path_rows(
        collection,
        _file_path_filter(canonical_fp),
        canonical_fp,
        return_properties=["chunk_num", "content", "file_path"],
    )
    numbered: List[Tuple[int, str]] = []
    for obj in fetched_rows:
        props = obj.properties or {}
        num = props.get("chunk_num")
        if not isinstance(num, int) or isinstance(num, bool):
            return False  # cannot order the rows → cannot judge → re-embed
        numbered.append((num, props.get("content")))
    if len(numbered) != stored_row_count:
        return False  # row set changed between fetches → not judgeable
    numbered.sort(key=lambda pair: pair[0])
    if [n for n, _ in numbered] != list(range(1, stored_row_count + 1)):
        return False  # duplicate/gap in chunk_num → not judgeable
    return _stored_rows_cover_plan([c for _, c in numbered], plan_contents)

# Project root — resolved ONCE at module top (v0.2.89 BUG 3, see
# `_resolve_project_root` above) with the layered precedence
# `--project-root` argv > `KG_SYNC_PROJECT_ROOT` env > legacy `KG_BASE_DIR`
# env > script location. `PROJECT_ROOT` / `_PROJECT_ROOT_SOURCE` are
# assigned right after the resolver definition so `_resolve_collections()`
# keys the hub off the SAME root the sync walks.
KNOWLEDGE_ROOT = PROJECT_ROOT / "knowledge"

# Development docs collection (project-scoped). Uses the same chunker, named
# vectors, and `index_null_state=True` schema as the KG collection — the only
# differences are: docs may have no frontmatter, no typed WikiLinks, no
# tags/status (we synthesize a small set from the filesystem).
# v0.2.21 Step 18: name resolved alongside COLLECTION_NAME via the hub
# (_resolve_collections above); env-fallback preserved.
DEV_COLLECTION_NAME = _RESOLVED_DEV_COLLECTION

# v0.2.70 FIX #6 (enhancement): the dev-docs root defaults to ``docs/`` but
# can be overridden via the ``DEV_DOCS_ROOT`` env var for projects that keep
# their documentation under a different folder (e.g. ``documentation/``). The
# value may be a bare subdirectory name (joined under PROJECT_ROOT) or an
# absolute path. Empty / unset → the historical ``docs/`` default, so existing
# projects are unaffected.
# v0.2.111 (round-2 L2-M5): the value is the PROJECT's persisted one — its
# Claude Code settings `env` (`vco_lib.dev_doc_index.effective_env`) — when
# this process does not set it, so a launcher / install / terminal run sees
# the same folder as a Claude Code session. Display only here; every walk
# and classification goes through `_dev_docs`, which applies the same rule.
_dev_docs_root_env = str(_dev_docs.effective_env(PROJECT_ROOT).get(
    _dev_docs.DOCS_ROOT_ENV, "") or "").strip()
if _dev_docs_root_env:
    _dev_docs_candidate = Path(_dev_docs_root_env)
    DOCS_ROOT = (
        _dev_docs_candidate
        if _dev_docs_candidate.is_absolute()
        else PROJECT_ROOT / _dev_docs_candidate
    )
else:
    DOCS_ROOT = PROJECT_ROOT / "docs"

# v0.2.18: named-vector slot is resolved per-instance from
# `EmbeddingService.text_vector_slot` (see WeaviateWrapper below). The
# old `_KG_NAMED_VECTOR_SLOTS` tuple + `_active_named_vector_for_kg()`
# qwen3-only assertion were removed — they predated the central
# dispatcher and silently broke arctic/openai installs (audit finding
# KG-W1, 2026-04-30, fixed in v0.2.18).


class WeaviateWrapper:
    """Weaviate client + EmbeddingService bundle.

    Replaces the v0.2.17 ``WeaviateWrapper`` which hardcoded
    ``qwen3-embedding:0.6b`` for every embed call. v0.2.18: the embed
    backend + active named-vector slot are resolved from environment by
    ``EmbeddingService.for_project()`` — supports ollama (qwen3 / arctic /
    mxbai / nomic), openai (text-embedding-3-small / -large), and any
    future model registered in the embedding-service slot maps.

    Lifecycle: instantiate once at script entry, call ``close()`` (or use
    as context manager) to release HTTP sessions on both the Weaviate
    client and the embedding service.
    """
    def __init__(self, weaviate_url, embedding_service, grpc_port=None):
        # v0.2.77 Part 7a: connect via the shared connect_v4 factory. Behaviour
        # is preserved exactly — plaintext HTTP (http_secure=False), the same
        # gRPC-port fallback, and skip_init_checks=False (this batch path always
        # did the startup readiness handshake and we don't change that here).
        from vco_lib import weaviate_helpers as _wh
        self.client = _wh.connect_v4(
            weaviate_url,
            grpc_port=grpc_port or 50051,
            http_secure=False,
            skip_init_checks=False,
        )
        # The EmbeddingService is the single source of truth for: which
        # model to call, which named-vector slot to write, whether the
        # backend is currently reachable, and whether to fan out to
        # multiple slots (multi-slot enrichment writes).
        self.embedding_service = embedding_service

    @property
    def text_vector_slot(self) -> str:
        """Active named-vector slot for KG writes (e.g. 'qwen3_embed').

        v0.2.94: resolved through the ONE home (``vco_lib.kg_vector_slot``)
        that every READER now shares — the duplicate scanner, the MCP write
        path and the KG search CLI. The service stays authoritative here (it
        is the object that produces the vectors); the shared helper only
        guarantees the writer and the readers cannot name different slots.
        """
        return active_text_vector_slot(self.embedding_service)

    def close(self) -> None:
        """Close the Weaviate connection (and embedding HTTP session)
        to prevent resource leaks."""
        try:
            self.client.close()
        except Exception:
            pass
        # The EmbeddingService is closed by main() — it may be shared
        # across multiple wrappers in future, so we don't auto-close it
        # here.

    def _get_embedding(self, text: str) -> List[float]:
        """Embed via the active text backend (ollama / openai / ...)."""
        return self.embedding_service.embed_text(text)

    def _get_all_kg_embeddings(self, text: str) -> Dict[str, List[float]]:
        """Embed into every CONFIGURED + REACHABLE text backend.

        Returns ``{slot_name: vector}``. Used for the enrichment-migration
        write path: when the user switches text model (e.g. qwen3 →
        openai), this populates BOTH slots on every new node so search
        continues to work with either model active.

        Empty dict on total backend failure (caller decides whether to
        skip or fail).
        """
        return self.embedding_service.embed_text_all_configured(text)

    def _get_all_kg_embeddings_tagged(
        self, text: str
    ) -> "Tuple[Dict[str, List[float]], List[str]]":
        """Tagged variant: the vectors AND the per-call truncation record.

        W3 (v0.2.92 wiring audit): ``_build_vector_arg`` persists the
        record as the ``truncated_slots`` / ``secondary_truncated_slots``
        chunk properties, so EVERY kg-sync-written row (the install-time
        seed, every post-file-edit hook sync, the ``--rechunk`` remedy)
        carries the partition capability — pre-fix only the MCP
        multi-chunk branch tagged, which is ~no rows a real user has.

        Delegates to ``EmbeddingService.embed_text_all_configured_tagged``
        — the ONE atomic capture (same call, before returning), NEVER the
        derived ``last_*_truncated`` properties (race-prone under
        concurrency). Under DUAL_EMBEDDING_ENABLED=false the underlying
        fan-out returns exactly the ACTIVE slot, so the flat-vector legacy
        branch uses this too and gains the same record.
        """
        return self.embedding_service.embed_text_all_configured_tagged(text)


# For backward compatibility
WeaviateMCPServer = WeaviateWrapper


def _embedding_failures_jsonl_hint() -> str:
    """The jsonl path to name in a failure message — and MAKE TRUE.

    Two things were wrong with the literal this replaces. It named
    ``~/.claude/metrics/embedding_failures.jsonl``, which v0.2.92 W7 turned
    into a FROZEN ARCHIVE (the live stream is ``vct_metrics_dir()``, i.e.
    ``~/.vct/metrics/``), and the file it named contains outage rows written
    only when ``EmbeddingService.for_project()`` raises at CONSTRUCTION —
    never the case here, where construction SUCCEEDED and every per-slot
    embed failed at call time. So the pointer was doubly false for exactly
    the population it was shown to.

    This resolves the real path AND appends the matching outage row through
    the shared writer, so the message and the file agree. Soft-fails to the
    canonical string if either step is unavailable — a broken hint must
    never replace the caller's real error.
    """
    try:
        from vco_lib.embedding_fidelity import append_outage_row
        from vco_lib.paths import vct_metrics_dir

        append_outage_row(
            "kg-sync: no embedding backend produced a vector for a KG write "
            "(service constructed, every configured slot failed at call time)"
        )
        return str(vct_metrics_dir() / "embedding_failures.jsonl")
    except Exception:  # noqa: BLE001 — never mask the real failure
        return "<vct-state-dir>/metrics/embedding_failures.jsonl"


def _build_vector_arg(
    server: "WeaviateMCPServer",
    text: str,
    collection_name: str = "",
) -> "Tuple[object, Mapping[str, List[float]], Optional[List[str]]]":
    """Embed *text* and shape it for `Weaviate.collection.data.insert(vector=)`.

    Returns ``(vector_arg, slots_map, truncated_slots)`` (W3: the third
    element is the per-call truncation record — the sorted names of every
    slot whose vector came from a bounded leading sub-window, the ACTIVE
    slot included — captured ATOMICALLY with the vectors; the caller stamps
    it on the stored row via ``truncation_tag_properties``). The record
    names ONLY slots this call actually STORES, and is ``None`` when the
    stored vector did not come from the tagged capture at all (see the
    legacy branch below) — the stamper then writes no property and the row
    resolves UNKNOWN rather than claiming a fidelity nobody measured.

    Behaviour:
      * ``DUAL_EMBEDDING_ENABLED=true`` (default) → multi-slot write.
        Calls ``server._get_all_kg_embeddings_tagged()`` which fans out to
        every reachable backend (qwen3 always tried; openai if the key is
        valid). The returned ``vector_arg`` is a ``{slot: vec}`` dict,
        and ``slots_map`` is the same dict (so the caller can log which
        slots got populated).
        Failure modes:
          - All backends fail → empty dict → raises RuntimeError so the
            caller's exception handler kicks in and counts a failure.
          - Active backend fails but a secondary succeeds → RAISES
            (v0.2.102 W6-I, ``kg_embed_model.complete_write_vectors``): a
            row holding only another model's vector was invisible to every
            search on the active slot (W6-H's "fallback-only write"). While
            ``collection_name`` fills toward a newly selected model, the
            RECORDED model's vector is added too (the carry), so a rewritten
            node never leaves the slot searches still read.
      * ``DUAL_EMBEDDING_ENABLED=false`` (legacy) → single flat vector
        from the active backend. ``vector_arg`` is a ``list[float]``,
        ``slots_map`` is ``{slot_name: vec}`` so logging stays uniform.
        The tagged capture still runs (with the default write-all-slots
        toggle OFF the fan-out IS exactly the ACTIVE embed the flat path
        took), so the record is persisted in this mode too — narrowed to
        the ACTIVE slot, because that is the only vector this branch
        stores; a secondary the fan-out happened to embed has no vector on
        this row and must not appear in its record. On a total failure the
        original flat-path behaviour (raise) is preserved, and when the
        untagged fallback embed supplies the vector the record is ``None``
        (no honest answer exists for it).
    """
    if DUAL_EMBEDDING_ENABLED:
        slots, truncated = server._get_all_kg_embeddings_tagged(text)
        if not slots:
            raise RuntimeError(
                "No embedding backend produced a vector. "
                f"See {_embedding_failures_jsonl_hint()} for details."
            )
        truncated = list(truncated)
        slots = _kg_embed_model.complete_write_vectors(
            getattr(server, "embedding_service", None), dict(slots), text, collection_name, truncated,
            active_slot=server.text_vector_slot)
        return slots, slots, truncated
    # Legacy flat-vector path (DUAL_EMBEDDING_ENABLED=false).
    slots, truncated = server._get_all_kg_embeddings_tagged(text)
    active_slot = server.text_vector_slot
    vec = slots.get(active_slot) if slots else None
    if vec is None:
        # Tagged gather produced no active-slot vector (service down →
        # inline fallback shapes, or a total failure): fall back to the
        # original flat embed, whose failure semantics (raise) the caller
        # has always relied on. That embed is NOT covered by the capture,
        # so no honest record exists for the vector actually stored.
        fallback_vec = server._get_embedding(text)
        return fallback_vec, {active_slot: fallback_vec}, None
    return vec, {active_slot: vec}, [s for s in truncated if s == active_slot]


# ──────────────────────────────────────────────────────────────────────
# v0.2.70 Part 2: pre-shipped embedding INGEST support.
#
# A future orchestrator update may ship pre-computed embeddings for the
# curated KG nodes alongside the (already-shipped) summaries, so a 3rd-party
# install does not have to re-embed all ~117 curated nodes on first sync
# (the arctic-on-CPU install-hang class). The vectors live in a per-slot
# sidecar under knowledge/:
#
#     knowledge/.node_embeddings.<slot>.json   (one file per named-vector slot)
#
# Format (schema_version 1) — see knowledge/.node_embeddings.README.txt:
#     {
#       "schema_version": 1,
#       "slot": "qwen3_embed",                 # the named-vector slot these
#                                              #   vectors belong to
#       "model_id": "qwen3-embedding:0.6b",    # informational / provenance
#       "dim": 1024,                           # informational / provenance
#       "nodes": {
#         "<signature>": {                     # _content_signature_excluding_
#                                              #   updated (FULL 64-hex sha256,
#                                              #   `updated:` line excluded) —
#                                              #   NOT the 16-hex summary
#                                              #   content_hash
#           "total_chunks": 1,
#           "chunks": [
#             {"chunk_num": 1, "vector": [<float>, ...]}
#           ],
#           "splits": {"2": [<chars>, ...]}    # v0.2.106, optional: plan
#                                              #   chunk → piece lengths of a
#                                              #   chunk the model refused
#                                              #   whole (rows = plan + pieces)
#         },
#         ...
#       }
#     }
#
# v0.2.70 shipped the plumbing only (no data file → strict NO-OP). v0.2.89
# ships the data for the bundled curated set (qwen3_embed + arctic2_embed
# sidecars, root-only materialization) AND extends ingest with the §8.5
# dual-slot merge: an active-slot hit also pulls every OTHER configured
# slot's sidecar hit for the same signature/chunk into the {slot: vec} map
# (never computing for a missing secondary). Absent sidecars still mean
# "compute locally" — nothing breaks without the data.
#
# Two non-negotiable guards on ingest (the cross-model invariant from the
# v0.2.70 same-active-slot ruling):
#   (a) STALENESS  — the shipped vector's content_hash MUST equal the node's
#                    CURRENT content signature. A stale vector (node edited
#                    since the vector was computed) is never ingested.
#   (b) SLOT-MATCH — the sidecar's slot MUST equal the install's ACTIVE
#                    named-vector slot. A qwen3 vector is NEVER written into
#                    an arctic install (and vice-versa) — that would mix
#                    embedding spaces and silently corrupt search.
# Either guard failing → fall back to computing the embedding (today's
# behaviour). The sidecar is loaded once and cached per (knowledge_root, slot).
# ──────────────────────────────────────────────────────────────────────

#: Cache: (knowledge_root_str, slot) -> parsed sidecar dict OR None (absent /
#: unreadable / slot-mismatch). None is cached too, so a missing sidecar is
#: probed at most once per run.
_SHIPPED_EMBED_CACHE: Dict[Tuple[str, str], Optional[dict]] = {}


def _current_chunker_revision() -> str:
    """The live ``_CHUNKER_REVISION`` of the chunker this script plans with."""
    from weaviate_mcp.chunking import _CHUNKER_REVISION

    return _CHUNKER_REVISION


def _shipped_embeddings_path(knowledge_root: Path, slot: str) -> Path:
    """Path to the per-slot shipped-embeddings sidecar under knowledge/."""
    return knowledge_root / f".node_embeddings.{slot}.json"


def _load_shipped_embeddings(knowledge_root: Path, slot: str) -> Optional[dict]:
    """Load the shipped-embeddings sidecar for *slot*, or None.

    Returns None (cached) when the sidecar is absent, unparseable, schema-
    incompatible, or declares a DIFFERENT slot than requested (slot-mismatch
    guard at the file level — a defensive second check on top of the
    filename, in case a file is mis-named), or was built under a DIFFERENT
    chunker revision (v0.2.106). Soft-fail: never raises.

    The revision guard closes a silent wrong-vector ingest: the per-entry
    guards check the content hash and the chunk COUNT, but a chunker change
    can move boundaries while keeping the count (measured at the v0.2.106
    revision: 3 of 113 curated nodes — 2 chunks before, 2 chunks after, with
    different text in each). A sidecar that does not name the CURRENT
    ``_CHUNKER_REVISION`` (absent included: every pre-v0.2.106 file) is
    therefore treated as absent and the node is embedded locally.
    """
    key = (str(knowledge_root), slot)
    if key in _SHIPPED_EMBED_CACHE:
        return _SHIPPED_EMBED_CACHE[key]

    result: Optional[dict] = None
    path = _shipped_embeddings_path(knowledge_root, slot)
    try:
        if path.is_file():
            import json as _json
            data = _json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and int(data.get("schema_version", 0)) == 1
                and isinstance(data.get("nodes"), dict)
                # File-level slot guard: the declared slot must match the slot
                # we were asked for. A mismatch means this file is for another
                # model — treat as absent (never cross-model ingest).
                and data.get("slot") == slot
                # Chunker-revision guard (v0.2.106): vectors planned under
                # other chunk boundaries are never ingested.
                and data.get("chunker_revision") == _current_chunker_revision()
            ):
                result = data
    except Exception:
        # Corrupt JSON, permission error, etc. — treat as absent. The embed
        # path computes vectors as usual; nothing breaks.
        result = None

    _SHIPPED_EMBED_CACHE[key] = result
    return result


def _shipped_slot_chunk_vector(
    knowledge_root: Path,
    slot: str,
    content_hash: str,
    chunk_num: int,
    expected_chunks: int,
    expected_layout: "Optional[Mapping[str, Any]]" = None,
) -> Optional[List[float]]:
    """Pure per-(slot, chunk) sidecar lookup with EVERY ingest guard applied.

    One home for the guard chain shared by ``_shipped_vector_for`` (single-
    object path, chunk 1) and ``_shipped_chunk_vector`` (multi-chunk path),
    and reused verbatim for the v0.2.89 §8.5 secondary-slot merge. Returns
    the validated vector or None when ANY guard fails:

      * no sidecar for *slot* (absent / unparseable / slot-mismatched file),
      * no entry for *content_hash* (staleness guard: a vector computed
        against a now-edited node is never reused),
      * the entry's chunk count != *expected_chunks* (the node would chunk
        differently than the shipped vectors cover),
      * the entry's split layout (``splits`` — which plan chunks the builder's
        model refused whole and stored as several rows, v0.2.106) differs
        from *expected_layout* when one is given: rows cut at other places
        hold other text, so their vectors are never mixed in,
      * no chunk with this 1-indexed *chunk_num*, or its vector is
        missing / empty / non-numeric (incl. a non-int ``chunk_num`` field
        in the sidecar — malformed data falls back to compute, never raises).
    """
    data = _load_shipped_embeddings(knowledge_root, slot)
    if data is None:
        return None

    entry = data["nodes"].get(content_hash)
    if not isinstance(entry, dict):
        return None
    chunks = entry.get("chunks")
    if not isinstance(chunks, list) or not chunks or len(chunks) != expected_chunks:
        return None
    if expected_layout is not None and (entry.get("splits") or {}) != dict(expected_layout):
        return None

    target = None
    for c in chunks:
        try:
            if isinstance(c, dict) and int(c.get("chunk_num", -1)) == chunk_num:
                target = c
                break
        except (TypeError, ValueError):
            continue  # malformed chunk_num → skip this chunk entry
    if target is None:
        return None
    return _coerce_vector(target.get("vector"))


def _shipped_secondary_slots(knowledge_root: Path, active_slot: str) -> List[str]:
    """Discover NON-active slots that ship a sidecar under *knowledge_root*.

    v0.2.89 §8.5: candidates come from the ``.node_embeddings.<slot>.json``
    files actually present (each is still subject to the file-level slot
    guard in ``_load_shipped_embeddings``). Slots are filtered against the
    ``KG_NAMED_VECTORS`` CODE catalog — the static set of slots the codebase
    can ever configure — NOT the live collection schema. A pre-v0.2.18
    collection could therefore still lack a catalog slot and fail the
    insert; that residual exposure is identical to the dual-write COMPUTE
    path's (which populates the same catalog slots without a schema check),
    so shipped ingest is no worse than a normal sync there. A live-schema
    intersection was considered and skipped: an extra schema roundtrip per
    run buys protection only for that near-nil pre-v0.2.18 case. Soft-fail:
    any error returns [] (active-slot-only behaviour, exactly pre-v0.2.89).
    """
    slots: List[str] = []
    try:
        catalog: Optional[set] = None
        try:
            from vco_lib.weaviate_schema import KG_NAMED_VECTORS
            catalog = {s.name for s in KG_NAMED_VECTORS}
        except Exception:
            catalog = None  # no catalog available → accept discovered slots
        prefix = ".node_embeddings."
        suffix = ".json"
        for p in sorted(knowledge_root.glob(f"{prefix}*{suffix}")):
            name = p.name[len(prefix):-len(suffix)]
            if not name or name == active_slot:
                continue
            if catalog is not None and name not in catalog:
                continue
            slots.append(name)
    except Exception:
        return []
    return slots


def _merge_secondary_shipped_slots(
    knowledge_root: Path,
    active_slot: str,
    slots: "Dict[str, List[float]]",
    content_hash: str,
    chunk_num: int,
    expected_chunks: int,
    expected_layout: "Optional[Mapping[str, Any]]" = None,
) -> None:
    """v0.2.89 §8.5 dual-slot ingest merge (mutates *slots* in place).

    When the ACTIVE slot had a shipped hit, also look up every OTHER
    configured slot's sidecar for the SAME signature/chunk and merge hits
    into the ``{slot: vec}`` map — mirroring what the compute path's
    multi-backend fan-out would have populated. NEVER computes for a
    missing secondary (the v0.2.70 "never synthesise" rule): a secondary
    with no valid entry simply stays unpopulated, exactly as a
    partial-backend compute run leaves it. Only called when
    ``DUAL_EMBEDDING_ENABLED`` (the legacy single-slot mode keeps its
    active-slot-only shape).
    """
    for other_slot in _shipped_secondary_slots(knowledge_root, active_slot):
        vec2 = _shipped_slot_chunk_vector(
            knowledge_root, other_slot, content_hash, chunk_num, expected_chunks,
            expected_layout=expected_layout,
        )
        if vec2 is not None:
            slots[other_slot] = vec2


def _shipped_rows_for(
    server: "WeaviateMCPServer",
    knowledge_root: Path,
    content_hash: str,
    plan_texts: "Sequence[str]",
) -> "Optional[List[Tuple[str, object, Mapping[str, List[float]]]]]":
    """The node's ROWS from the shipped sidecar — ``[(row_text, vector_arg,
    slots_map), ...]`` in ``chunk_num`` order — or None (→ compute locally).

    ``plan_texts`` is the node's chunk plan as the writer embeds it (the full
    file text for a single-chunk plan). The sidecar entry's ``splits``
    (v0.2.106 split on refusal: which plan chunks the builder's model refused
    whole, and the lengths of the pieces it stored instead) rebuilds the exact
    row texts through ``vco_lib.embed_split.apply_row_layout``; a layout that
    does not describe this plan → None. Every row needs the ACTIVE slot's
    vector (guard chain: ``_shipped_slot_chunk_vector``, with the row count
    and the layout as the expected shape).

    Shapes mirror ``_build_vector_arg``: with ``DUAL_EMBEDDING_ENABLED`` the
    vector arg is ``{slot: vec, ...}`` and every OTHER configured slot's
    sidecar is merged for the same row when its entry has the same row count
    AND the same split layout (v0.2.89 §8.5; never computed for); the legacy
    single-slot mode returns ``(vec_list, {slot: vec})`` per row. The active
    slot is ``server.text_vector_slot``, so a vector only ever lands in the
    slot whose embedding space produced it (the never-cross-model invariant).
    """
    slot = server.text_vector_slot
    data = _load_shipped_embeddings(knowledge_root, slot)
    if data is None:
        return None
    entry = data["nodes"].get(content_hash)
    if not isinstance(entry, dict):
        return None
    layout = entry.get("splits") or {}
    if not isinstance(layout, dict):
        return None
    from vco_lib.embed_split import apply_row_layout

    row_texts = apply_row_layout(list(plan_texts), layout)
    if row_texts is None:
        return None
    total = len(row_texts)
    rows: "List[Tuple[str, object, Mapping[str, List[float]]]]" = []
    for index, (_source, row_text) in enumerate(row_texts):
        vec = _shipped_slot_chunk_vector(
            knowledge_root, slot, content_hash, chunk_num=index + 1,
            expected_chunks=total, expected_layout=layout,
        )
        if vec is None:
            return None  # one missing row → the whole node computes locally
        if DUAL_EMBEDDING_ENABLED:
            slots: Dict[str, List[float]] = {slot: vec}
            _merge_secondary_shipped_slots(
                knowledge_root, slot, slots, content_hash,
                chunk_num=index + 1, expected_chunks=total,
                expected_layout=layout,
            )
            rows.append((row_text, slots, slots))
        else:
            rows.append((row_text, vec, {slot: vec}))
    return rows


def _coerce_vector(raw: object) -> Optional[List[float]]:
    """Validate + coerce a shipped vector to ``list[float]``, or None.

    Rejects empty lists and non-numeric contents (a malformed sidecar must
    fall back to computing, never insert a bad vector).
    """
    if not isinstance(raw, list) or not raw:
        return None
    try:
        return [float(x) for x in raw]
    except (TypeError, ValueError):
        return None


def _update_frontmatter_timestamp(file_path: Path, content: str) -> str:
    """
    Update the `updated:` field in YAML frontmatter to current UTC time
    ONLY IF the file's content (excluding the `updated:` line itself) has
    changed since the last sync.

    Writes the updated content back to the file and returns it.

    Content-aware skip (v0.2.14, fix 3): the previous behavior touched
    `updated:` on EVERY sync, even for re-sync passes where the file
    bytes weren't actually changed. Result: every install.py --update
    run produced 60+ KG-node-timestamp-only commits in the working
    tree. Now we hash the (frontmatter-minus-updated + body) and
    compare to the on-disk version of the same hash. If equal,
    skip the write. The user's actual content edits via Edit/Write
    tools always change the body and will pass through unchanged.
    """
    if not content.strip().startswith('---'):
        return content

    parts = content.split('---', 2)
    if len(parts) < 3:
        return content

    # Content-aware skip: if the file on disk has identical
    # signature-excluding-updated, we are in a pass-through re-sync.
    # Don't bump the timestamp.
    try:
        on_disk = file_path.read_text(encoding='utf-8')
        if _content_signature_excluding_updated(on_disk) == _content_signature_excluding_updated(content):
            return content
    except (OSError, UnicodeDecodeError):
        # If we can't read the file (race / permissions / encoding), fall
        # through to the unconditional update — preserves prior behavior
        # in edge cases.
        pass

    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    fm_text = parts[1]

    updated_pattern = re.compile(r'^updated:.*$', re.MULTILINE)
    if updated_pattern.search(fm_text):
        new_fm = updated_pattern.sub(f'updated: {now_iso}', fm_text)
    else:
        # Add after 'created:' line if present, else append before end of block
        created_pattern = re.compile(r'^(created:.*)$', re.MULTILINE)
        if created_pattern.search(fm_text):
            new_fm = created_pattern.sub(r'\1\nupdated: ' + now_iso, fm_text)
        else:
            new_fm = fm_text.rstrip('\n') + f'\nupdated: {now_iso}\n'

    new_content = '---' + new_fm + '---' + parts[2]
    file_path.write_text(new_content, encoding='utf-8')
    return new_content


def _split_tags_string(raw: str) -> List[str]:
    """Split a ``tags:`` value given as a STRING into a list of tag tokens.

    ``"a, b c"`` → ``["a", "b", "c"]``; a ``#``-prefixed token loses the
    ``#``; an empty/whitespace-only string → ``[]``. Order preserved,
    duplicates dropped (the inline-harvest path dedupes the same way).
    """
    tags: List[str] = []
    for token in re.split(r'[,\s]+', raw.strip()):
        token = token.lstrip('#').strip()
        if token and token not in tags:
            tags.append(token)
    return tags


# v0.2.102 W6-Y follow-up 2: the REQUIRED frontmatter fields, as ONE code
# definition beside the canonical-dialect shape _normalise_frontmatter's
# docstring documents. This is the same six-field set docs/CONFIGURATION.md
# names as the required fields ("title, type, tags, created, updated,
# status") and the canonical dialect that docstring documents — promoted
# from prose to
# code so consumers (maintain_knowledge_graph's missing-field report)
# import it instead of re-listing it. ``valid_from`` / ``valid_until`` are
# deliberately absent: they are optional point-in-time fields (docs/
# features/04-knowledge-and-code-graph.md "Optional frontmatter fields").
REQUIRED_FRONTMATTER_FIELDS: tuple = (
    "title", "type", "tags", "created", "updated", "status",
)


def _normalise_frontmatter(fm: Any, file_label: Optional[str] = None) -> Any:
    """Normalise parsed frontmatter so every consumer sees ONE shape.

    Two frontmatter dialects exist in the wild. The canonical one (all
    shipped templates) keeps every key at the top level::

        title: … / type: … / tags: […] / created: … / updated: … / status: …

    The nested one — written by agents copying the Claude Code skill/memory
    frontmatter contract — tucks the node keys under a ``metadata:`` mapping
    and names the node with ``name:`` instead of ``title:``::

        ---
        name: artup-pay-payment-orchestration
        description: …
        metadata:
          type: concept
          tags: [Acme, Acme-PAY, payments]
        ---

    Before v0.2.95 the parser read the top level only, so a nested-dialect
    node silently lost its tags/type — and the inline ``#tag`` body harvest
    then scraped issue references like ``#4`` out of the prose as tags,
    while the folder name ("concepts") became the node type. Three
    normalisations applied here, so EVERY consumer of
    :func:`parse_frontmatter` sees one shape:

    1. ``metadata:`` mapping → each of its keys is promoted to the top
       level ONLY where the top level does not already declare that key
       (top level always wins). Promotion is generic — it covers every key
       the parse path reads at the top level (``title``/``name``, ``tags``,
       ``type``, ``created``, ``updated``, ``status``, ``valid_from``,
       ``valid_until``, ``external_links``, ``scope``) and anything added
       later.
    2. ``name:`` → used as ``title:`` when ``title:`` is absent. It slots
       ABOVE the first ``# H1`` in the title precedence — ``name:`` is
       explicit frontmatter metadata, and declared frontmatter beats
       body-derived values everywhere else in this parser (tags, type); an
       H1 in a skill-dialect file is often a directive heading, not the
       node's name. Full precedence: ``title:`` > ``name:`` > first
       ``# H1`` > filename stem.
    3. ``tags:`` given as a string → split into a list
       (:func:`_split_tags_string`); list values pass through unchanged.

    When the nested dialect was promoted and ``file_label`` is given, one
    line naming the file is printed to stdout, so a bulk resync shows how
    many nodes came from the foreign dialect.
    """
    if not isinstance(fm, dict):
        return fm

    nested = fm.get('metadata')
    if isinstance(nested, dict):
        promoted = [key for key in nested if key not in fm]
        for key in promoted:
            fm[key] = nested[key]
        if promoted and file_label:
            print(
                f"  ↳ frontmatter: promoted nested `metadata:` keys "
                f"({', '.join(promoted)}) for '{file_label}'"
            )

    if 'title' not in fm:
        name = fm.get('name')
        if isinstance(name, str) and name.strip():
            fm['title'] = name.strip()

    raw_tags = fm.get('tags')
    if isinstance(raw_tags, str):
        fm['tags'] = _split_tags_string(raw_tags)

    return fm


def parse_frontmatter(
    content: str, file_label: Optional[str] = None
) -> Tuple[Optional[Dict], str]:
    """
    Parse YAML frontmatter from markdown content, normalised to ONE shape
    (see :func:`_normalise_frontmatter`).

    A frontmatter block that exists but is empty or fails YAML parsing
    yields an EMPTY mapping, not ``None``: an existing block DECLARES
    frontmatter (so consumers such as the tag harvester must not fall back
    to body scraping), and every existing consumer already treats ``{}``
    like the old ``None`` (truthiness checks / ``fm or {}``). ``None`` is
    returned only when there is no frontmatter block at all.

    Args:
        content: Markdown file content
        file_label: Optional file name used to attribute the nested-dialect
            promotion note on stdout.

    Returns:
        Tuple of (frontmatter_dict, content_without_frontmatter)
    """
    if not content.strip().startswith('---'):
        return None, content

    parts = content.split('---', 2)
    if len(parts) < 3:
        return None, content

    try:
        frontmatter = yaml.safe_load(parts[1])
    except yaml.YAMLError:
        frontmatter = None
    if frontmatter is None:
        # Empty block (`---` `---`) or malformed YAML — a block EXISTS.
        frontmatter = {}
    content_without_fm = parts[2].strip()
    return _normalise_frontmatter(frontmatter, file_label), content_without_fm


# Node types shipped with every project. The vocabulary is deliberately OPEN:
# a project extends it by declaring additional classes in its
# knowledge/VOCABULARY.md ontology (`#### **`co:X`** (alias: `x`)` headings —
# see that file's "Declaring your own node types" section), which
# _load_vocabulary_node_types() picks up alongside these built-ins.
# Validation must not hardcode a closed set; note the RL reranker's
# type-embedding capacity lives in the private RL module (the SSOT parser
# records a soft warning past 256 types — verify against your module).
#
# SSOT: vco_lib/kg_vocabulary.py (task #33, v0.2.91). This literal MUST MATCH
# vco_lib.kg_vocabulary.BUILTIN_NODE_TYPES (parity pinned by
# tests/test_v0291_kg_vocabulary_consumers.py) — kept inline only for the
# version-skew fallback below.
_BUILTIN_NODE_TYPES = frozenset(
    {"project", "concept", "tool", "research", "model", "hardware", "pattern", "insight", "guide"}
)
_VOCABULARY_TYPES_CACHE: Optional[frozenset] = None
_VOCAB_IMPORT_WARNED = False

# Fallback parser — MUST MATCH vco_lib/kg_vocabulary.py's type extraction
# (_CLASS_HEADING_RE / _FENCE_RE semantics; same parity test as above).
# Heading-anchored + fence-aware so prose or documentation examples that
# merely DESCRIBE a declaration (e.g. "(alias: `x`)" in a fenced code block)
# can never declare a type — a naive `alias:` scan fails toward green.
_VOCAB_CLASS_HEADING_RE = re.compile(
    r"^\s{0,3}#{1,6}\s+\*\*`co:[A-Za-z0-9_-]+`\*\*\s*"
    r"\(alias:\s*`([A-Za-z0-9_-]+)`\)\s*$"
)
_VOCAB_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")


def _parse_vocabulary_types_fallback(text: str) -> set:
    """Aliases declared by REAL class-heading lines (fenced blocks inert)."""
    aliases: set = set()
    fence_delim = None
    for line in text.splitlines():
        fence_m = _VOCAB_FENCE_RE.match(line)
        if fence_m:
            delim = fence_m.group(1)
            if fence_delim is None:
                fence_delim = delim
            elif delim == fence_delim:
                fence_delim = None
            continue
        if fence_delim is not None:
            continue
        m = _VOCAB_CLASS_HEADING_RE.match(line)
        if m:
            aliases.add(m.group(1).lower())
    return aliases


def _folder_node_type(folder: str) -> str:
    """Singular node type for a knowledge/ folder (v0.2.102 W4-G).

    One home: ``vco_lib.kg_vocabulary.node_type_for_folder``. The ImportError
    arm is the same VERSION-SKEW case ``_load_vocabulary_node_types``
    documents (a bundled script newer than the clone's vco_lib): it keeps the
    pre-0.2.102 folder-name value and says so once on stderr.
    """
    global _VOCAB_IMPORT_WARNED
    try:
        from vco_lib.kg_vocabulary import load_vocabulary, node_type_for_folder
    except ImportError as exc:
        if not _VOCAB_IMPORT_WARNED:
            _VOCAB_IMPORT_WARNED = True
            print(
                f"⚠️  vco_lib.kg_vocabulary is older than this script ({exc}) — "
                "folder-derived node types keep the folder name. Run "
                "`python install.py --update` from the orchestrator root.",
                file=sys.stderr,
            )
        return folder
    return node_type_for_folder(folder, load_vocabulary(PROJECT_ROOT))


def _load_vocabulary_node_types() -> frozenset:
    """Valid node types = built-ins ∪ aliases declared in the project's
    knowledge/VOCABULARY.md. Missing/unreadable ontology → built-ins only.

    A-leg (one home): delegates to the SSOT ``vco_lib.kg_vocabulary``.
    vco_lib is already a hard dependency of this script (see the
    ``embedding_service`` import at module top), so the ImportError branch
    only fires on VERSION SKEW — a project whose bundled script is newer
    than the orchestrator clone's vco_lib (predating ``kg_vocabulary``).
    Per-node validation must not crash kg-sync for that, so we warn once
    and fall back to the inline parser above (parity-locked to the SSOT).
    """
    global _VOCABULARY_TYPES_CACHE, _VOCAB_IMPORT_WARNED
    if _VOCABULARY_TYPES_CACHE is not None:
        return _VOCABULARY_TYPES_CACHE
    try:
        from vco_lib.kg_vocabulary import load_vocabulary
        types = frozenset(load_vocabulary(PROJECT_ROOT).node_types)
    except ImportError as exc:
        if not _VOCAB_IMPORT_WARNED:
            _VOCAB_IMPORT_WARNED = True
            print(
                f"⚠️  vco_lib.kg_vocabulary unavailable ({exc}) — validating "
                f"node types with the built-in fallback parser. Run "
                f"`python install.py --update` from the orchestrator root "
                f"to refresh vco_lib.",
                file=sys.stderr,
            )
        merged = set(_BUILTIN_NODE_TYPES)
        try:
            text = (PROJECT_ROOT / "knowledge" / "VOCABULARY.md").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            pass  # missing/unreadable/mis-encoded ontology → built-ins only
        else:
            merged |= _parse_vocabulary_types_fallback(text)
        types = frozenset(merged)
    _VOCABULARY_TYPES_CACHE = types
    return _VOCABULARY_TYPES_CACHE


def validate_node_against_vocabulary(node_data: Dict, file_path: Path) -> List[str]:
    """
    Validate node against vocabulary and tag hierarchy rules.

    Args:
        node_data: Parsed node data
        file_path: Path to node file

    Returns:
        List of validation warnings (empty if all valid)
    """
    warnings = []

    # 1. Type validation (open vocabulary: built-ins + VOCABULARY.md aliases)
    # v0.2.101 P299-A3: membership is CASE-INSENSITIVE — the declaration
    # parser lowercases every alias, so `Concept` and `concept` are the same
    # type. The shared gate (vco_lib.kg_vocabulary.classify_node_type)
    # classifies case-insensitively; a case-sensitive compare here warned on
    # a type the gate called known. This validator stays warn-only (it is
    # also the migrate_to_vocabulary.py report path); the ACT/FAIL decision
    # lives in sync_node's `_apply_vocabulary_type_gate`.
    valid_types = _load_vocabulary_node_types()
    node_type = node_data.get("node_type", "")
    node_type_key = (
        node_type.strip().lower() if isinstance(node_type, str) else ""
    )
    if node_type_key not in valid_types:
        warnings.append(
            f"Node type '{node_type}' not declared (known: {', '.join(sorted(valid_types))}). "
            f"Declare custom types in knowledge/VOCABULARY.md as a class heading with (alias: `{node_type}`)"
        )

    # 2. Tag validation
    tags = node_data.get("tags", [])

    # Check tag count (3-10 recommended)
    if len(tags) < 3:
        warnings.append(f"Too few tags ({len(tags)}) - recommended 3-10 tags")
    elif len(tags) > 10:
        warnings.append(f"Too many tags ({len(tags)}) - recommended 3-10 tags")

    # Check tag format
    for tag in tags:
        # Tags should be lowercase or UPPERCASE (acronyms)
        # Multi-word tags should use hyphens
        if " " in tag:
            warnings.append(f"Tag '{tag}' contains spaces - use hyphens instead")
        if "_" in tag:
            warnings.append(f"Tag '{tag}' uses underscores - use hyphens instead")
        # Check for camelCase (not allowed except for acronyms)
        if any(c.isupper() for c in tag) and not tag.isupper() and "-" not in tag:
            # Could be acronym like "AI" or camelCase like "MyTag"
            if len([c for c in tag if c.isupper()]) > 1 and not tag.isupper():
                warnings.append(f"Tag '{tag}' uses camelCase - use lowercase with hyphens")

    # Check for recommended tag categories (for technical nodes)
    if node_type in {"project", "concept", "tool", "pattern"}:
        # Should have at least 1 domain tag
        domain_tags = {"AI", "ML", "NLP", "CV", "database", "workflow", "tooling",
                      "infrastructure", "frontend", "backend", "security"}
        has_domain = any(tag in domain_tags for tag in tags)

        # Should have abstraction level (except for tools)
        abstraction_tags = {"high-level-plan", "mid-level-architecture",
                          "low-level-implementation", "function-description"}
        has_abstraction = any(tag in abstraction_tags for tag in tags)

        if not has_domain:
            warnings.append("No domain tag found (recommended: #AI, #database, #workflow, etc.)")

        if not has_abstraction and node_type != "tool":
            warnings.append("No abstraction level tag (recommended: #high-level-plan, #mid-level-architecture, #low-level-implementation)")

    # 3. External links validation (if present)
    external_links = node_data.get("external_links", "")
    if external_links:
        try:
            import json
            links = json.loads(external_links) if isinstance(external_links, str) else external_links
            if not isinstance(links, dict):
                warnings.append("external_links should be a dictionary")
        except (json.JSONDecodeError, TypeError):
            warnings.append("external_links is not valid JSON")

    return warnings


def _invalid_type_reason(node_type: object) -> str:
    """The ONE refusal message for an invalid frontmatter `type:` — shared
    by the pre-write precheck and the post-parse gate so the two can never
    teach different things."""
    return (
        f"invalid node type {node_type!r} — a frontmatter `type:` must be "
        f"a non-empty single token of letters/digits/'-'/'_'; empty or "
        f"malformed types are never stored (fix the frontmatter, then "
        f"re-sync; an UNDECLARED but wellformed type is fine — it is "
        f"auto-declared in knowledge/VOCABULARY.md)"
    )


def _invalid_type_precheck(
    content: str, file_path: Path, rel_path: str
) -> "Optional[SyncOutcome]":
    """GLM wave-2 review nit 3 (v0.2.101 P299-A3) — refuse an INVALID
    frontmatter `type:` BEFORE ``_update_frontmatter_timestamp`` runs.

    The gate proper (``_apply_vocabulary_type_gate``) sits after the parse,
    which is after the timestamp step's file write — so a permanently
    invalid node (one that can never sync until its frontmatter is fixed)
    could still get its ``updated:`` field rewritten by the pass that
    refuses it. This precheck runs the SAME shared decision
    (``vco_lib.kg_vocabulary.classify_node_type``) on the raw frontmatter,
    ahead of ANY file side effect, and returns the FAILED outcome for the
    invalid half only; the extendable half (auto-extend + report line)
    stays in the post-parse gate, which is where the parsed node lives.

    Archived precedence is preserved: a frontmatter-archived node is
    deliberately not indexed, so its type never matters — the precheck
    stands aside (via the shared ``_is_archived_node`` predicate) and the
    normal frontmatter-archive skip handles it, exactly as before.

    VERSION SKEW: same contract as the gate — ImportError ⇒ ``None`` (the
    historical warn-only path), never a refusal this install cannot back.
    """
    frontmatter, _body = parse_frontmatter(content)
    if not isinstance(frontmatter, dict) or 'type' not in frontmatter:
        return None  # folder-derived type — historical warn-only path
    if _is_archived_node(file_path, frontmatter=frontmatter)[0]:
        return None  # archived wins: deliberately not indexed, type moot
    try:
        from vco_lib.kg_vocabulary import (
            TYPE_INVALID,
            classify_node_type,
            load_vocabulary,
        )
    except ImportError:
        return None  # version skew — warn-only legacy path
    node_type = frontmatter['type']
    if classify_node_type(node_type, load_vocabulary(PROJECT_ROOT)) != TYPE_INVALID:
        return None
    reason = _invalid_type_reason(node_type)
    print(f"❌ {rel_path}: {reason}")
    return SyncOutcome(OUTCOME_FAILED, rel_path, reason)


def _apply_vocabulary_type_gate(
    node_data: Dict, rel_path: str
) -> "Optional[SyncOutcome]":
    """v0.2.101 P299-A3 — the node-type vocabulary gate for ONE parsed node.

    ONE home for the decision: ``vco_lib.kg_vocabulary`` — the SAME rule the
    MCP ``store_knowledge_node`` path applies and ``kg_sync_drift``'s skip
    predicate mirrors (parity pinned by
    ``tests/test_v02101_kg_vocabulary_autoextend.py``).

    * unknown-but-wellformed frontmatter ``type:`` → the type is APPENDED to
      ``knowledge/VOCABULARY.md`` (``extend_vocabulary`` — open vocabulary:
      the 2026-09 incident rejected 169 of 546 nodes for undeclared types)
      with a visible report line, and the node syncs normally;
    * empty/malformed frontmatter ``type:`` → INVALID: returns a FAILED
      outcome (named in the run's not-synced summary) — never stored, never
      silently skipped;
    * folder-derived types (no frontmatter ``type:`` key) keep the historical
      warn-only path in ``validate_node_against_vocabulary`` — auto-declaring
      folder names would pollute the vocabulary with "concepts"/"general"
      nobody declared, and a folder name with odd characters must not FAIL a
      node whose author never wrote a ``type:`` line;
    * VERSION SKEW (this bundled script newer than the install's vco_lib —
      the only ImportError branch, same contract as
      ``_load_vocabulary_node_types``): historical warn-only behaviour, never
      extend, never fail.

    Returns the FAILED ``SyncOutcome`` for an invalid type, else ``None``
    (side effects: the vocabulary append + its report line).
    """
    global _VOCABULARY_TYPES_CACHE
    if not node_data.get("type_from_frontmatter"):
        return None
    node_type = node_data.get("node_type")
    try:
        from vco_lib.kg_vocabulary import (
            TYPE_EXTENDABLE,
            TYPE_INVALID,
            classify_node_type,
            extend_vocabulary,
            load_vocabulary,
        )
    except ImportError:
        return None  # version skew — warn-only legacy path (see docstring)

    decision = classify_node_type(node_type, load_vocabulary(PROJECT_ROOT))
    if decision == TYPE_INVALID:
        # Backstop: `_invalid_type_precheck` already refuses these BEFORE the
        # timestamp side effect (nit 3); this branch only fires if the two
        # ever disagree, and keeps the gate self-contained. ONE message home.
        reason = _invalid_type_reason(node_type)
        print(f"❌ {rel_path}: {reason}")
        return SyncOutcome(OUTCOME_FAILED, rel_path, reason)
    if decision == TYPE_EXTENDABLE:
        result = extend_vocabulary(PROJECT_ROOT, [node_type])
        if result.added:
            # The file just grew — drop this script's resolved-types cache so
            # the validator below (and every later node in this run) sees the
            # declaration instead of re-warning on a type now declared.
            _VOCABULARY_TYPES_CACHE = None
            print(
                f"📖 Auto-declared node type '{result.added[0]}' in "
                f"knowledge/VOCABULARY.md (open vocabulary — the node syncs "
                f"normally)"
            )
        if result.error:
            # Soft-fail, LOUD: the node still syncs (a vocabulary write
            # failure must never drop a node — that is the very defect this
            # gate closes), and the next run retries the append.
            print(
                f"⚠️  Could not extend knowledge/VOCABULARY.md "
                f"({result.error}) — syncing the node anyway; declare "
                f"`(alias: {str(node_type).strip().lower()})` manually to "
                f"silence the type warning"
            )
    return None


def parse_markdown_node(content: str, file_path: Path) -> Dict:
    """
    Parse markdown file to extract knowledge node data

    Args:
        content: Markdown file content
        file_path: Path to markdown file

    Returns:
        Dictionary with node data (title, tags, links, etc.)
    """
    # Parse YAML frontmatter (if present), normalised to one shape (nested
    # `metadata:` dialect promoted, `name:` → title, string tags split) —
    # see _normalise_frontmatter.
    frontmatter, content_body = parse_frontmatter(content, file_label=str(file_path))

    lines = content.strip().split('\n')

    # Extract title — precedence: frontmatter `title:` (a nested-dialect
    # `name:` is promoted to it by _normalise_frontmatter) > first #
    # heading > filename. Declared frontmatter beats the body-derived H1
    # for the same reason it does for tags and type below.
    if frontmatter and 'title' in frontmatter:
        title = frontmatter['title']
    else:
        title = file_path.stem  # Default to filename
        for line in lines:
            if line.startswith('# '):
                title = line[2:].strip()
                break

    # Extract tags — from frontmatter ONLY when a frontmatter block exists
    # (even empty/malformed — parse_frontmatter returns {} for those): a
    # node that declares frontmatter declares its tags, and harvesting
    # inline `#tag` tokens from such a body returns WRONG data (prose
    # issue/section references like `#4`/`#12`), not missing data. The
    # inline harvest below stays for files with NO frontmatter at all —
    # the Obsidian-style use it was written for.
    tags = []
    if frontmatter is not None:
        # Frontmatter tags (list format — a string value was already split
        # into a list by _normalise_frontmatter) - convert all to strings
        raw_tags = (
            frontmatter['tags']
            if isinstance(frontmatter, dict) and isinstance(frontmatter.get('tags'), list)
            else []
        )
        tags = [str(tag) for tag in raw_tags]
    else:
        # Inline tags (Obsidian style: #tag) — no-frontmatter files only.
        # Purely numeric tokens (`#4`, `#12`) are dropped: a number after a
        # hash is an issue/section reference, never a tag.
        tag_pattern = r'#([a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*)'
        for match in re.finditer(tag_pattern, content):
            tag = match.group(1)
            if tag.isdigit():
                continue
            if tag not in tags:
                tags.append(tag)

    # Extract WikiLinks - supports both typed and untyped
    # Typed: [[uses::Redis]], [[implements::Pattern]]
    # Untyped: [[Redis]] (defaults to "relatedTo")
    links = []  # Untyped links (backward compatibility)
    typed_links = []  # New: Typed relationships

    # Updated pattern to capture optional relationship type
    # Matches: [[type::target]] or [[target]]
    link_pattern = r'\[\[(?:([a-zA-Z_]+)::)?([^\]]+)\]\]'

    for match in re.finditer(link_pattern, content):
        relation_type = match.group(1)  # None if untyped
        target_title = match.group(2).strip()

        if relation_type:
            # Typed relationship
            typed_link = {
                "relation_type": relation_type,
                "target_title": target_title
            }
            if typed_link not in typed_links:
                typed_links.append(typed_link)
        else:
            # Untyped (backward compatibility)
            if target_title not in links:
                links.append(target_title)

    # Node type (from frontmatter — promoted, for the nested dialect — or
    # directory)
    if frontmatter and 'type' in frontmatter:
        node_type = frontmatter['type']
        type_from_frontmatter = True
    else:
        rel_path = file_path.relative_to(KNOWLEDGE_ROOT)
        # v0.2.102 W4-G: the folder stands for a SINGULAR type
        # (`concepts/` → `concept`), resolved by the one vocabulary home;
        # rows stored under the plural heal on the zero-embed metadata
        # repair (KG_METADATA_REPAIR_BUMPS gains 0.2.102).
        node_type = (
            _folder_node_type(str(rel_path.parts[0]))
            if len(rel_path.parts) > 1 else "general"
        )
        type_from_frontmatter = False

    # Temporal metadata from frontmatter
    temporal_data = {}
    if frontmatter:
        # Created/updated timestamps (YAML parses ISO timestamps as datetime objects)
        if 'created' in frontmatter and frontmatter['created'] != 'unknown':
            try:
                val = frontmatter['created']
                # If already a datetime object, use it directly
                if isinstance(val, datetime):
                    temporal_data['created'] = val.isoformat()
                else:
                    # Parse string format
                    val_str = str(val)
                    if 'T' in val_str:
                        created_dt = datetime.fromisoformat(val_str.replace('Z', '+00:00'))
                    else:
                        created_dt = datetime.strptime(val_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    temporal_data['created'] = created_dt.isoformat()
            except (ValueError, TypeError):
                pass

        if 'updated' in frontmatter and frontmatter['updated'] != 'unknown':
            try:
                val = frontmatter['updated']
                if isinstance(val, datetime):
                    temporal_data['updated'] = val.isoformat()
                else:
                    val_str = str(val)
                    if 'T' in val_str:
                        updated_dt = datetime.fromisoformat(val_str.replace('Z', '+00:00'))
                    else:
                        updated_dt = datetime.strptime(val_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    temporal_data['updated'] = updated_dt.isoformat()
            except (ValueError, TypeError):
                pass

        # Valid from/until timestamps
        if 'valid_from' in frontmatter:
            try:
                val = frontmatter['valid_from']
                if isinstance(val, datetime):
                    temporal_data['valid_from'] = val.isoformat()
                else:
                    val_str = str(val)
                    if 'T' in val_str:
                        valid_from_dt = datetime.fromisoformat(val_str.replace('Z', '+00:00'))
                    else:
                        valid_from_dt = datetime.strptime(val_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    temporal_data['valid_from'] = valid_from_dt.isoformat()
            except (ValueError, TypeError):
                pass

        # `valid_until` semantics:
        #   - Frontmatter omits it OR sets it to None → "never expires"; the
        #     property is left unset (null) in the DB.
        #   - Frontmatter sets a real date → write it.
        #
        # Null is filterable because the collection is created with
        # `inverted_index_config=Configure.inverted_index(index_null_state=True)`
        # (see `_create_kg_collection`). The MCP `_stale_filter()` then uses
        # `valid_until is_none(True) | valid_until > now`. Setting that
        # config at create time is required — Weaviate doesn't allow toggling
        # it later (`Reconfigure.inverted_index` lacks `index_null_state`).
        if 'valid_until' in frontmatter and frontmatter['valid_until'] is not None:
            try:
                val = frontmatter['valid_until']
                if isinstance(val, datetime):
                    temporal_data['valid_until'] = val.isoformat()
                else:
                    val_str = str(val)
                    if 'T' in val_str:
                        valid_until_dt = datetime.fromisoformat(val_str.replace('Z', '+00:00'))
                    else:
                        valid_until_dt = datetime.strptime(val_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    temporal_data['valid_until'] = valid_until_dt.isoformat()
            except (ValueError, TypeError):
                pass

        # Status
        if 'status' in frontmatter:
            temporal_data['status'] = frontmatter['status']

    # External links from frontmatter (RDF-inspired)
    external_links = ""
    if frontmatter and 'external_links' in frontmatter:
        ext_links = frontmatter['external_links']
        if isinstance(ext_links, dict):
            # Convert dict to JSON string for storage (Weaviate TEXT field)
            import json
            external_links = json.dumps(ext_links)

    # Fallback: File timestamps for old created_at/updated_at fields
    stat = file_path.stat()
    created_at = datetime.fromtimestamp(stat.st_ctime, tz=timezone.utc)
    updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)

    result = {
        "title": title,
        "content": content,
        "file_path": _canonical_file_path(file_path),
        "node_type": node_type,
        "tags": tags,
        "links": links,
        "typed_links": typed_links,  # Typed relationships
        "external_links": external_links,  # External links (DBpedia, official docs, etc.)
        "created_at": created_at.isoformat(),
        "updated_at": updated_at.isoformat()
    }

    # v0.2.89 BUG 6: pass the raw frontmatter `scope:` value through for the
    # per-node routing decision in `sync_node` (normalized + validated there
    # via `_node_scope`). NOT a Weaviate property — `data_obj` is built from
    # an explicit key list, so this never reaches the collection schema.
    if frontmatter and 'scope' in frontmatter:
        result["scope"] = frontmatter['scope']

    # v0.2.101 P299-A3: where node_type came from. The vocabulary gate in
    # `sync_node` auto-extends / fails ONLY a frontmatter-declared `type:` —
    # a folder-derived value keeps the historical warn-only path (auto-
    # declaring folder names like "concepts"/"general" would pollute the
    # vocabulary with types nobody declared). Same key-list contract as
    # `scope` above: NOT a Weaviate property.
    result["type_from_frontmatter"] = type_from_frontmatter

    # Add temporal metadata if present
    result.update(temporal_data)

    return result


# v0.2.38 A4: Canonical scalar-property registry for KG collections.
#
# BOTH the fresh-create path AND the additive-migrate path inside
# `ensure_collection_exists` must stay in sync. Previously they were
# independent inline dicts — V37-C Gap 6d found that chunking props
# (chunk_num / total_chunks / source_node_id) existed in the create
# branch but not the migrate branch, causing "no such prop" failures
# on legacy collections. Hoisting into ONE constant here guarantees
# the two paths can never diverge again.
#
# Mapping: prop_name → DataType sentinel.  DataType is a lazy import
# inside ensure_collection_exists so we use string sentinels at the
# module level and resolve them at runtime (avoids importing weaviate
# at parse-time for scripts that only need the constant for inspection,
# e.g. unit tests).
#
# String sentinels match DataType attribute names: "TEXT", "INT",
# "DATE", "TEXT_ARRAY".  Non-scalar props (typed_links OBJECT_ARRAY,
# linksTo cross-reference) are handled separately because they require
# nested_properties / ReferenceProperty which can't be expressed as
# a simple name→DataType mapping.
_KG_NODE_SCALAR_PROPERTIES: dict[str, str] = {
    # Core identity
    "title":           "TEXT",
    "content":         "TEXT",
    "file_path":       "TEXT",
    "node_type":       "TEXT",
    # Multi-value arrays (TEXT_ARRAY is still a "scalar" Weaviate primitive)
    "tags":            "TEXT_ARRAY",
    "links":           "TEXT_ARRAY",
    # External links (RDF-inspired; stored as JSON text since Weaviate OBJECT
    # requires nested properties)
    "external_links":  "TEXT",
    # Legacy filesystem timestamps (back-compat)
    "created_at":      "DATE",
    "updated_at":      "DATE",
    # Canonical temporal metadata (from frontmatter, PR-24 2026-05-16)
    "created":         "DATE",
    "updated":         "DATE",
    "valid_from":      "DATE",
    "valid_until":     "DATE",
    # v0.2.17: status + content-hash for embed-skip on re-sync
    "status":          "TEXT",
    "content_hash":    "TEXT",
    # v0.2.37 Gap 6d: chunking props — MUST be present in both fresh-create
    # and additive-migrate paths to avoid "no such prop 'chunk_num'" failures
    # on legacy collections.  Validated by test_kg_schema_consistency.py.
    "chunk_num":       "INT",
    "total_chunks":    "INT",
    "source_node_id":  "TEXT",
    # W3 (v0.2.92 wiring audit): the per-slot truncation record — the
    # complete ``truncated_slots`` list (presence = the row can answer for
    # every slot) and the frozen-meaning ``secondary_truncated_slots`` view.
    # Declared here so FRESH collections get them up-front and EXISTING
    # collections additively migrate them (the same A4 invariant path as
    # every other scalar prop; autoschema remains the belt-and-braces).
    "truncated_slots":             "TEXT_ARRAY",
    "secondary_truncated_slots":   "TEXT_ARRAY",
    # The slots the write MEASURED — what scopes the record above from a
    # "presence means complete" claim to "answers for exactly these".
    "truncation_measured_slots":   "TEXT_ARRAY",
}


def _property_already_exists(exc: BaseException) -> bool:
    """True when ``exc`` is the server saying the property is already there.

    The additive schema migration asks for the config, then adds what is
    missing; "already exists" from the add means the server has the property
    although the read did not show it. That is the state the migration wants,
    so it is neither printed as a failed schema update nor allowed to stop the
    additions that follow. Any other error keeps its warning.
    """
    return "already exists" in str(exc).lower()


def ensure_collection_exists(server: WeaviateMCPServer) -> bool:
    """
    Ensure the project's KG_COLLECTION (env-resolved, fallback "KnowledgeGraph")
    exists with proper schema.

    Named-vector slots (v0.2.18): sourced from
    `vco_lib.weaviate_schema.KG_NAMED_VECTORS` for parity with the
    `project_init.kg_class_definition` canonical path. Falls back to the
    legacy 3-slot config if the import fails (one-off script runs outside
    the orchestrator clone). Mirrors `ensure_dev_collection_exists`.

    Scalar properties sourced from `_KG_NODE_SCALAR_PROPERTIES` (v0.2.38 A4)
    so fresh-create and additive-migrate paths cannot diverge.

    Args:
        server: Weaviate MCP server instance

    Returns:
        True if collection exists or was created
    """
    try:
        from weaviate.classes.config import Configure, Property, DataType

        # Resolve DataType values from the module-level string sentinels.
        # Done once per call so tests can inspect _KG_NODE_SCALAR_PROPERTIES
        # without importing weaviate.
        _dt_map: dict[str, object] = {
            "TEXT":       DataType.TEXT,
            "INT":        DataType.INT,
            "DATE":       DataType.DATE,
            "TEXT_ARRAY": DataType.TEXT_ARRAY,
        }
        _scalar_props: dict[str, object] = {
            name: _dt_map[sentinel]
            for name, sentinel in _KG_NODE_SCALAR_PROPERTIES.items()
        }

        if server.client.collections.exists(COLLECTION_NAME):
            print(f"✓ Collection '{COLLECTION_NAME}' exists")

            # Additive-migrate path: add any scalar prop missing from an
            # existing collection (temporal + chunking + hash).  Uses the
            # same canonical list as the fresh-create path below — A4
            # invariant enforced by test_kg_schema_consistency.py.
            try:
                collection = server.client.collections.get(COLLECTION_NAME)
                config = collection.config.get()
                existing_props = {prop.name for prop in config.properties}
                existing_refs = {ref.name for ref in (config.references or [])}

                # Add every scalar prop that's missing. One prop at a time:
                # a server that answers "already exists" for a prop the config
                # read did not list (seen on every `--all` for
                # `secondary_truncated_slots`) has the prop — the goal state,
                # not a failure — and must not abort the additions after it
                # (the remaining scalars, typed_links, linksTo), which the
                # single try around this whole block used to do.
                for prop_name, prop_type in _scalar_props.items():
                    if prop_name not in existing_props:
                        try:
                            collection.config.add_property(
                                Property(name=prop_name, data_type=prop_type)
                            )
                        except Exception as add_err:  # noqa: BLE001
                            if not _property_already_exists(add_err):
                                raise
                        else:
                            print(f"  Adding property: {prop_name}")

                # Add typed_links property if missing
                if 'typed_links' not in existing_props:
                    print("  Adding property: typed_links (nested objects)")
                    collection.config.add_property(
                        Property(
                            name="typed_links",
                            data_type=DataType.OBJECT_ARRAY,
                            nested_properties=[
                                Property(name="relation_type", data_type=DataType.TEXT),
                                Property(name="target_title", data_type=DataType.TEXT)
                            ]
                        )
                    )

                # ``external_links`` is one of the scalar props added by the
                # loop above; a second add here ran in the same pass against
                # the stale ``existing_props`` and made the server answer
                # "already exists" on every collection that lacked it.

                # Add cross-reference property if missing
                from weaviate.classes.config import ReferenceProperty
                if 'linksTo' not in existing_refs:
                    print("  Adding cross-reference: linksTo")
                    collection.config.add_reference(
                        ReferenceProperty(
                            name="linksTo",
                            target_collection=COLLECTION_NAME
                        )
                    )

                print("✓ Schema up to date")
            except Exception as e:
                print(f"⚠️  Could not update schema: {e}")

            return True

        print(f"Creating collection '{COLLECTION_NAME}'...")

        # v0.2.18: pull the 5-slot named-vector catalog from the canonical
        # source (`vco_lib.weaviate_schema.KG_NAMED_VECTORS`) so this
        # runtime fallback creates the KG collection at the same shape as
        # `vco_lib.project_init.kg_class_definition`. Fall back to the
        # legacy 3-slot config when the import fails (one-off script runs
        # outside an orchestrator clone where vco_lib isn't on the path).
        # The migrate dispatcher's additive `copy` action picks up any
        # missing slot later when the user does run install/update.
        #
        # Mirrors the Dev-collection variant at `ensure_dev_collection_exists`
        # (landed bcacfc0). Both sites stay in lockstep with the canonical
        # `project_init.{kg,development}_class_definition` so the migrate
        # dispatcher's additive patch_props diff doesn't trip phantom
        # missing-slot loops.
        try:
            from vco_lib.weaviate_schema import KG_NAMED_VECTORS
            from vco_lib.weaviate_vector_index import client_named_vector
            # v0.2.105: each slot carries the vector-index policy (cache cap).
            named_vectors = [
                client_named_vector(slot.name, COLLECTION_NAME)
                for slot in KG_NAMED_VECTORS
            ]
        except Exception as import_err:  # noqa: BLE001 — best-effort fallback
            print(f"  ⚠️  Could not import KG_NAMED_VECTORS ({import_err}); "
                  "falling back to legacy 3-slot config")
            named_vectors = [
                Configure.NamedVectors.none(name="qwen3_embed"),     # active
                Configure.NamedVectors.none(name="ollama_embed"),    # legacy
                Configure.NamedVectors.none(name="openai_embed"),    # optional
            ]

        # Fresh-create path: build Property list from the canonical scalar
        # registry (_KG_NODE_SCALAR_PROPERTIES) so this path and the
        # additive-migrate path above are always identical in coverage.
        # Non-scalar props (typed_links, content_hash note, etc.) are
        # appended inline below.
        scalar_property_list = [
            Property(name=name, data_type=dt)
            for name, dt in _scalar_props.items()
        ]

        _no_case_twin(COLLECTION_NAME, WEAVIATE_URL)
        server.client.collections.create(
            name=COLLECTION_NAME,
            description="Claude knowledge graph nodes with semantic search (chunked for large files)",
            properties=scalar_property_list + [
                # Typed relationships as JSON objects (non-scalar — needs
                # nested_properties, cannot be expressed in the scalar registry)
                Property(
                    name="typed_links",
                    data_type=DataType.OBJECT_ARRAY,
                    nested_properties=[
                        Property(name="relation_type", data_type=DataType.TEXT),
                        Property(name="target_title", data_type=DataType.TEXT)
                    ]
                ),
            ],
            # Named vectors must match `vco_lib.weaviate_schema.KG_NAMED_VECTORS`
            # (the canonical v0.2.18 catalog). Without these the collection
            # accepts only the unnamed default vector, and per-named-vector
            # inserts fail at runtime ("collection configured without
            # multiple named vectors but received named vectors:
            # map[ollama_embed:...]"). Vectors are still computed manually
            # (Configure.NamedVectors.none).
            vectorizer_config=named_vectors,
            # `index_null_state=True` enables `is_none(True)` filters on date
            # properties (notably `valid_until`). Required for the MCP
            # `_stale_filter` to filter out expired/archived nodes at query
            # time. CANNOT be added later via Reconfigure — must be set at
            # create time. (Weaviate 1.28; verified 2026-04-30 against the
            # python client v4.)
            inverted_index_config=Configure.inverted_index(index_null_state=True),
        )

        print(f"✓ Created collection '{COLLECTION_NAME}' "
              f"({len(named_vectors)} named vectors + index_null_state=True)")
        return True

    except Exception as e:
        print(f"❌ Error ensuring collection: {e}")
        return False


def ensure_dev_collection_exists(server: WeaviateMCPServer) -> bool:
    """Create the development docs collection if missing.

    Schema is a **near-subset** of the KG schema. Matches
    `vco_lib.project_init.development_class_definition` exactly — this is
    the runtime-fallback path used when `project_init` didn't get there
    first (one-off `python -m sync_knowledge_graph --all-docs` runs from a
    project that hasn't been re-installed since the v0.2.18 schema bump).
    Both write sites MUST stay in lockstep so the migrate dispatcher's
    additive patch_props diff doesn't trip a phantom missing-prop loop.

    Properties:
      - title, content, file_path (the load-bearing trio)
      - created_at, updated_at (legacy filesystem timestamps; back-compat)
      - created, updated, valid_from, valid_until (canonical temporal,
        PR-24 2026-05-16) — required by MCP `_stale_filter` (valid_until
        is_none(True) | valid_until > now)
      - status (v0.2.18 2026-05-19) — KG parity for archived-doc filter
      - content_hash (v0.2.18 2026-05-19) — KG parity, powers the
        embed-skip fast-path in `sync_doc`
      - chunk_num, total_chunks, source_node_id (chunking support)

    Explicitly NOT mirrored from KG (user direction 2026-05-19):
      - tags / links / typed_links — KG-only graph metadata
      - external_links — KG-only RDF metadata
      - node_type — redundant (every row in a Dev collection is unambiguously
        a "doc" by class name)

    Named-vector slots (v0.2.18): sourced from
    `vco_lib.weaviate_schema.KG_NAMED_VECTORS` for parity with the
    `project_init.development_class_definition` canonical path. With
    fallback to the legacy 3-slot config if the import fails (one-off
    script runs outside the orchestrator clone).

    Returns True if the collection exists or was created.
    """
    if not DEV_COLLECTION_NAME:
        print("ℹ️  DEVELOPMENT_COLLECTION env not set — skipping dev collection")
        return False
    try:
        from weaviate.classes.config import Configure, Property, DataType

        if server.client.collections.exists(DEV_COLLECTION_NAME):
            print(f"✓ Dev collection '{DEV_COLLECTION_NAME}' exists")
            # v0.2.111: the additive leg for `doc_kind` (which folder a row
            # came from). Added in place — no row is re-embedded; a class
            # that cannot take it keeps syncing without the property.
            try:
                coll = server.client.collections.get(DEV_COLLECTION_NAME)
                declared = {p.name for p in coll.config.get().properties}
                if "doc_kind" not in declared:
                    try:
                        coll.config.add_property(
                            Property(name="doc_kind", data_type=DataType.TEXT))
                        print("  Adding property: doc_kind")
                    except Exception as add_err:  # noqa: BLE001
                        if not _property_already_exists(add_err):
                            raise
            except Exception as mig_err:  # noqa: BLE001 — additive, never fatal
                print(f"  ⚠️  Could not add `doc_kind` to '{DEV_COLLECTION_NAME}' "
                      f"({mig_err}); rows sync without it")
            return True

        # v0.2.18: pull the 5-slot named-vector catalog from the canonical
        # source (`vco_lib.weaviate_schema.KG_NAMED_VECTORS`) so this
        # runtime fallback creates collections at the same shape as the
        # `project_init.development_class_definition` path. Fall back to
        # the legacy 3-slot config when the import fails (one-off script
        # runs outside an orchestrator clone where vco_lib isn't on the
        # path). The migrate dispatcher's additive `copy` action picks up
        # any missing slot later when the user does run install/update.
        try:
            from vco_lib.weaviate_schema import KG_NAMED_VECTORS
            from vco_lib.weaviate_vector_index import client_named_vector
            # v0.2.105: each slot carries the vector-index policy (cache cap).
            named_vectors = [
                client_named_vector(slot.name, DEV_COLLECTION_NAME)
                for slot in KG_NAMED_VECTORS
            ]
        except Exception as import_err:  # noqa: BLE001 — best-effort fallback
            print(f"  ⚠️  Could not import KG_NAMED_VECTORS ({import_err}); "
                  "falling back to legacy 3-slot config")
            named_vectors = [
                Configure.NamedVectors.none(name="qwen3_embed"),
                Configure.NamedVectors.none(name="ollama_embed"),
                Configure.NamedVectors.none(name="openai_embed"),
            ]

        print(f"Creating dev collection '{DEV_COLLECTION_NAME}'...")
        _no_case_twin(DEV_COLLECTION_NAME, WEAVIATE_URL)
        server.client.collections.create(
            name=DEV_COLLECTION_NAME,
            description="Project development documentation (docs/) — chunked, "
                        "schema-paired with KG, auto-bound when project is "
                        "given KG access via the launcher.",
            properties=[
                Property(name="title", data_type=DataType.TEXT),
                Property(name="content", data_type=DataType.TEXT),
                Property(name="file_path", data_type=DataType.TEXT),
                # Legacy filesystem timestamps (kept for back-compat; older
                # docs were ingested with these names).
                Property(name="created_at", data_type=DataType.DATE),
                Property(name="updated_at", data_type=DataType.DATE),
                # Canonical temporal metadata — mirrors KG schema +
                # vco_lib.project_init.development_class_definition.
                # Required so the MCP `_stale_filter` (valid_until is_none
                # OR > now) doesn't fail with "no such prop" on Dev
                # collections. PR-24 (2026-05-16).
                Property(name="created", data_type=DataType.DATE),
                Property(name="updated", data_type=DataType.DATE),
                Property(name="valid_from", data_type=DataType.DATE),
                Property(name="valid_until", data_type=DataType.DATE),
                # v0.2.18 (2026-05-19): KG parity. `status` lets archived
                # docs be filtered out by `hybrid_search`; `content_hash`
                # powers the embed-skip fast-path in `sync_doc`. Must
                # match `project_init.development_class_definition`
                # exactly so the migrate dispatcher's additive patch_props
                # diff doesn't loop.
                Property(name="status", data_type=DataType.TEXT),
                Property(name="content_hash", data_type=DataType.TEXT),
                # v0.2.111: which indexed folder a row came from
                # (`vco_lib.dev_doc_index`: doc / document / context).
                Property(name="doc_kind", data_type=DataType.TEXT),
                # Chunking support
                Property(name="chunk_num", data_type=DataType.INT),
                Property(name="total_chunks", data_type=DataType.INT),
                Property(name="source_node_id", data_type=DataType.TEXT),
            ],
            vectorizer_config=named_vectors,
            inverted_index_config=Configure.inverted_index(index_null_state=True),
        )
        print(f"✓ Created dev collection '{DEV_COLLECTION_NAME}' "
              f"({len(named_vectors)} named vectors + index_null_state=True)")
        return True
    except Exception as e:
        print(f"❌ Error ensuring dev collection: {e}")
        return False


def _doc_title_from_file(file_path: Path, content: str) -> str:
    """Pick a title for a doc file (no frontmatter assumed).

    Order: first H1 heading; first H2 heading; filename stem (humanized).
    """
    for line in content.splitlines()[:50]:
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
    for line in content.splitlines()[:50]:
        s = line.strip()
        if s.startswith("## "):
            return s[3:].strip()
    return file_path.stem.replace("-", " ").replace("_", " ").strip().title()


def parse_doc_file(content: str, file_path: Path) -> Dict:
    """Parse a docs/ file. Returns the same shape as `parse_markdown_node`
    but with KG-specific fields (tags, links, etc.) absent or empty.

    Docs lack frontmatter. We synthesize:
      - title: first H1, falling back to H2, falling back to filename stem
      - created_at / updated_at: filesystem stat, since git history is more
        expensive to compute and the chunker doesn't need exact provenance
    """
    title = _doc_title_from_file(file_path, content)
    try:
        st = file_path.stat()
        # Both timestamps from filesystem; we don't have richer provenance
        # without git. Good enough: the index respects updated_at for
        # `days=N` recency filters.
        created_at = datetime.fromtimestamp(st.st_ctime, tz=timezone.utc)
        updated_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    except OSError:
        now = datetime.now(timezone.utc)
        created_at = now
        updated_at = now
    return {
        "title": title,
        "content": content,
        "file_path": _canonical_file_path(file_path),
        "created_at": created_at.isoformat(),
        "updated_at": updated_at.isoformat(),
        # Empty KG-specific fields — kept for symmetry with sync_node's
        # data_obj structure but never written into the dev collection
        # (its schema doesn't have them).
        "tags": [],
        "links": [],
        "typed_links": [],
        "external_links": "",
        "node_type": "doc",
    }


# ──────────────────────────────────────────────────────────────────────
# v0.2.92 WP-B1 — per-node outcome + run tally (terminal honesty).
#
# Field report (D12): archived / frontmatter-skipped nodes returned True
# and were counted as SUCCEEDED, so "117/117 succeeded" could hide nodes
# that are intentionally absent from Weaviate, and no run ever listed
# WHICH paths failed or were skipped or WHY. `sync_node`/`sync_doc` now
# return a `SyncOutcome` carrying the category + path + reason; the
# `--all` / file-list drivers tally them into a `SyncTally` whose summary
# line appends ", K skipped" and whose details block names every
# non-synced path. `SyncOutcome.__bool__` preserves the historical
# truthiness contract (skip == not-a-failure) for external callers such
# as `maintain_knowledge_graph.py`'s `if sync_node(...):`.
# ──────────────────────────────────────────────────────────────────────

#: Outcome categories. The first five are non-failures; only "failed"
#: makes a run exit 1.
OUTCOME_SYNCED = "synced"
OUTCOME_EMBED_SKIPPED = "embed-skipped"          # unchanged, already current in Weaviate
OUTCOME_ARCHIVED_SKIPPED = "archived-skipped"    # path or frontmarker: intentionally not indexed
OUTCOME_FRONTMATTER_SKIPPED = "frontmatter-skipped"
OUTCOME_EXCLUDED_SKIPPED = "excluded-skipped"    # meta files / out-of-root targets / dev-unset / --prune-missing removals
OUTCOME_FAILED = "failed"

_NON_FAILURE_OUTCOMES = frozenset({
    OUTCOME_SYNCED,
    OUTCOME_EMBED_SKIPPED,
    OUTCOME_ARCHIVED_SKIPPED,
    OUTCOME_FRONTMATTER_SKIPPED,
    OUTCOME_EXCLUDED_SKIPPED,
})


class SyncOutcome:
    """What happened to ONE node/doc during a sync_node/sync_doc call.

    ``status`` is one of the ``OUTCOME_*`` constants, ``path`` the
    canonical relative file_path (best effort), ``reason`` a one-line
    human explanation for the tally's details block (empty for plain
    successes). Boolean truth == "not a failure" — identical to the
    pre-v0.2.92 ``bool`` return for every caller that only asked
    "did this file fail?".
    """

    __slots__ = ("status", "path", "reason")

    def __init__(self, status: str, path: str = "", reason: str = "") -> None:
        self.status = status
        self.path = path
        self.reason = reason

    def __bool__(self) -> bool:
        return self.status != OUTCOME_FAILED

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"SyncOutcome({self.status!r}, {self.path!r}, {self.reason!r})"


class SyncTally:
    """Aggregated per-run outcomes for one tree (`--all`) or file list.

    ``succeeded`` counts real writes only; ``failed`` counts failures;
    ``skipped`` sums every intentional non-sync (embed-skip because the
    content hash matched, archived, frontmarker, excluded). ``records``
    keeps every non-synced outcome so the terminal details block and the
    run log can name paths WITH reasons.
    """

    def __init__(self) -> None:
        self.counts: Dict[str, int] = {c: 0 for c in _NON_FAILURE_OUTCOMES}
        self.counts[OUTCOME_FAILED] = 0
        self.records: List[SyncOutcome] = []

    def add(self, outcome: SyncOutcome) -> None:
        self.counts[outcome.status] = self.counts.get(outcome.status, 0) + 1
        if outcome.status != OUTCOME_SYNCED:
            self.records.append(outcome)

    @property
    def succeeded(self) -> int:
        return self.counts[OUTCOME_SYNCED]

    @property
    def failed(self) -> int:
        return self.counts[OUTCOME_FAILED]

    @property
    def skipped(self) -> int:
        return (
            self.counts[OUTCOME_EMBED_SKIPPED]
            + self.counts[OUTCOME_ARCHIVED_SKIPPED]
            + self.counts[OUTCOME_FRONTMATTER_SKIPPED]
            + self.counts[OUTCOME_EXCLUDED_SKIPPED]
        )

    @property
    def total(self) -> int:
        """Every outcome this tally saw — i.e. how many files the run CONSIDERED.

        v0.2.94: distinct from ``succeeded``, and the distinction is what the
        paired ledger clears need. Zero here means the tree was not walked at
        all (no such directory, or nothing in it), which is not the same as
        "walked and found nothing owed" — a clear predicated on the second must
        not fire on the first.
        """
        return sum(self.counts.values())

    def summary_fragment(self) -> str:
        """`S succeeded, F failed, K skipped` — the exact fragment the
        launcher's ``parse_summary_line`` reads (which accepts both this
        and the legacy two-count shape)."""
        return f"{self.succeeded} succeeded, {self.failed} failed, {self.skipped} skipped"


# ──────────────────────────────────────────────────────────────────────
# v0.2.96 (ship-gate MAJOR-1): the seed child's `[VCO-EVENT]` heartbeat.
#
# The launcher's update stall watchdog (update_pipeline.rs) treats ANY
# line on install.py's stdout as progress and warns after N minutes of
# total silence. While install.py blocks inside run_child_logged() on
# THIS script, install.py itself prints nothing, and the WP-1 relay
# forwards only `[VCO-EVENT]`-prefixed child lines — so before this
# emitter existed, a healthy seed longer than the stall window
# (default 600 s) triggered a false "update may be stalled" notice on
# every GUI update. These throttled ticks are the producer that
# premise always assumed (the 2026-09-21 ship-gate finding).
#
# The GRAMMAR, the env gate and the soft-fail are NOT restated here: they
# live in `vco_lib.progress_event`, the ONE Python home (v0.2.96, D-1),
# which also carries the must-match relationship to the Rust consumer and
# the relay filter. A second prose copy of a contract drifts from the first,
# and this block's copy of the parse rule was already the only remaining
# hand-written instance of the line prefix in this file.
#
# What is THIS producer's own policy, and therefore stays: the step token
# and detail cap below, and the throttle clock.
#   * `installer_step_to_user_label` maps the step; `kg-sync` is
#     DELIBERATELY unknown to that table so the short detail surfaces
#     verbatim (progress.rs unknown-step fallback, detail < 200 chars).
#   * the launcher is the ONLY setter of the env gate (update_pipeline.rs),
#     and it reaches this child through seed_env's `os.environ.copy()` —
#     so CLI runs stay quiet.
# ──────────────────────────────────────────────────────────────────────

#: Step token for this script's events — unknown to
#: ``installer_step_to_user_label`` ON PURPOSE: a known token (e.g.
#: ``7c/10``) would collapse every tick onto one static label and hide
#: the node counts; the unknown-step fallback surfaces the detail.
_SYNC_EVENT_STEP = "kg-sync"

#: One tick per this many seconds, MAX. Time-based rather than per-node
#: on purpose: a fast hash-skip sync (hundreds of nodes in seconds)
#: must emit only its two bracketing beats, not a per-node burst, while
#: a slow re-embed must never be silent longer than this. 15 s keeps
#: nominal silence under the watchdog's configured floor
#: (MIN_STALL_WARN_SECS = 30 in update_pipeline.rs) and 40× under its
#: 600 s default window.
_HEARTBEAT_MIN_INTERVAL_S = 15.0

#: ``None`` until a tree walk emits its first line (the per-chunk hook
#: below must stay silent on single-file CLI runs); set on every emit.
#: Module-level because ``sync_node``/``sync_doc`` hook the chunk beats
#: without a signature change.
_heartbeat_last_emit: "Optional[float]" = None


def _emit_sync_event(phase: str, detail: str) -> None:
    """This script's ``[VCO-EVENT]`` tick: producer POLICY over the shared
    grammar.

    v0.2.96 (duplication register D-1): the LINE GRAMMAR, the
    ``VCO_PROGRESS_STREAM`` gate and the soft-fail belong to
    ``vco_lib.progress_event`` — the ONE Python home, locked against the
    Rust consumer by a parity test. Both producers used to format the line
    themselves and nothing on either side of the language boundary said they
    had to agree.

    What stays HERE is this producer's own policy, which the other producer
    deliberately does not share: the 180-char detail cap (a KG tick's detail
    is generated text, not a fixed stage label) and the throttle clock, which
    is only advanced on an emission that was actually gated through.
    """
    global _heartbeat_last_emit
    if os.environ.get(_progress_event.STREAM_ENV) != "1":
        return
    safe = " ".join(str(detail or "").split())
    if len(safe) > 180:
        safe = safe[:177] + "..."
    _progress_event.emit(_SYNC_EVENT_STEP, phase, safe)
    _heartbeat_last_emit = time.monotonic()


def _heartbeat_due() -> bool:
    last = _heartbeat_last_emit
    return last is None or (time.monotonic() - last) >= _HEARTBEAT_MIN_INTERVAL_S


def _heartbeat_note_node(idx: int, total: int, label: str,
                         tally: "SyncTally") -> None:
    """Throttled mid-walk tick (one per :data:`_HEARTBEAT_MIN_INTERVAL_S`
    at most). The last node is skipped — the closing beat follows it."""
    if idx >= total or not _heartbeat_due():
        return
    _emit_sync_event(
        "ok",
        f"{label}: {idx}/{total} nodes "
        f"({tally.succeeded} ok, {tally.failed} failed, "
        f"{tally.skipped} skipped)",
    )


def _heartbeat_note_chunk() -> None:
    """Per-chunk beat for a single node whose embed outlives the throttle
    window. Only while a walk is armed — a single-file CLI run never
    started one."""
    if _heartbeat_last_emit is None or not _heartbeat_due():
        return
    _emit_sync_event("ok", "embedding a large node — chunk-level progress")


# ──────────────────────────────────────────────────────────────────────
# v0.2.95 WP-5 — the ACTIVE named-vector slot gate for the embed-skip.
#
# ONE home for "may this row set be skipped, given the slot the running
# backend actually reads and writes?". `sync_node` and `sync_doc` both
# call it, so the two fast paths can no longer answer the same question
# differently — which is precisely what they did until now: `sync_doc`
# checked the slot, `sync_node` did not, and the comment asserting
# otherwise was the WP-0(a) false promise.
#
# WHY THIS IS NARROWER THAN A NAIVE "no vector ⇒ re-embed".
# `vco_lib/kg_vector_slot.py` records the standing rule for this exact
# question — "cannot confirm → do nothing" — together with the reason a
# guess is dangerous here: a LEGACY class carrying one UNNAMED vector
# still exists in the field (that module verified one live), and asking
# it for a NAMED slot is an ERROR, not an empty answer. A gate reading
# "active slot not found ⇒ re-embed" would therefore re-embed every row
# of such a collection on EVERY sync, forever — and the re-embed could
# never clear the objection, because the slot is missing from the
# SCHEMA, which only `migrate-collections` can change. An unbounded,
# self-perpetuating re-embed is a worse defect than the one WP-5 fixes.
#
# So the gate engages only where a re-embed can actually repair what it
# objects to:
#
#   schema unreadable            (None) → INCONCLUSIVE   → skip permitted
#   no named vectors (legacy)      (()) → not applicable → skip permitted
#   named, active slot undeclared       → schema matter  → skip permitted
#   named, active slot declared         → GATE APPLIES, per object
#
# and inside the applying case an object whose vector payload cannot be
# read is inconclusive as well. The ONLY verdict that forces work is a
# positively-observed EMPTY active slot on a slot the class declares —
# and that one a re-embed does repair, because every write path here puts
# a vector in `server.text_vector_slot` (`_build_vector_arg`; the
# shipped-ingest path REQUIRES an active-slot hit or returns None and
# computes). The gate therefore cannot loop.
#
# Cost: one `collection.config.get()` per COLLECTION per process, cached
# below — not one per node. The gate is evaluated only after the cheap
# hash/count/shape checks have already voted to skip.
# ──────────────────────────────────────────────────────────────────────

#: Named-vector schema probe cache, keyed by collection name. A schema does
#: not change under a running sync (a migration is a separate, consented
#: operation), so one probe per collection is both correct and the reason
#: the gate costs nothing at tree scale.
_SLOT_SCHEMA_CACHE: "Dict[str, Optional[Tuple[str, ...]]]" = {}


def _collection_declares_slot(
    collection: object, collection_name: str, slot: str
) -> Optional[bool]:
    """Does *collection*'s live schema declare named-vector *slot*?

    Returns True / False, or **None for UNDETERMINABLE** — the third
    answer `collection_vector_slots` exists to preserve. False covers both
    "this class has named vectors but not that one" and "this class has
    one unnamed vector"; neither is repairable by re-embedding, so both
    are treated identically by the caller.
    """
    if collection_name in _SLOT_SCHEMA_CACHE:
        slots = _SLOT_SCHEMA_CACHE[collection_name]
    else:
        slots = collection_vector_slots(collection)
        _SLOT_SCHEMA_CACHE[collection_name] = slots
    if slots is None:
        return None
    return slot in slots


# ──────────────────────────────────────────────────────────────────────
# v0.2.96 WP-2(a) — OLD-SCHEMA TOLERANCE for the existing-row lookup.
#
# The 2026-09-20 update hang (register issue 2): a machine whose canonical
# shared class predates `chunk_num`/`total_chunks` (pre-0.2.74) errors
# EVERY read that NAMES those props, so all three rungs of `sync_node`'s
# lookup ladder failed and the raised third became a per-node traceback
# storm that filled the 64 KiB launcher pipe. The fix is TRIM, never skip
# (review M-4): probe the class schema once per run, ask only for the
# DECLARED properties, and skip the chunk-count-match gate the missing
# props feed — so the hash-gated embed-skip fast path stays LIVE on
# old-schema classes (the zero-re-embed pin). Skipping the lookup leg
# instead would re-embed every node on every sync, which is exactly what
# "never re-embed unchanged content" forbids.
# ──────────────────────────────────────────────────────────────────────

#: The chunk-bookkeeping props the embed-skip count gate feeds on. A class
#: that predates them is the "old schema" this block tolerates.
_CHUNK_PROPS: "frozenset[str]" = frozenset({"chunk_num", "total_chunks"})

#: Declared-PROPERTY schema probe cache, keyed by collection name — the
#: same once-per-collection-per-process discipline as `_SLOT_SCHEMA_CACHE`
#: above (a schema does not change under a running sync; a migration is a
#: separate, consented operation), so a full-tree sync over a legacy class
#: pays one probe, not one per node.
_PROP_SCHEMA_CACHE: "Dict[str, Optional[frozenset[str]]]" = {}

#: Collections already warned for the old-schema trim THIS RUN — the
#: warning is per (run, collection), never per node.
_OLD_SCHEMA_TRIM_WARNED: "set[str]" = set()


def _collection_declared_props(
    collection: object, collection_name: str
) -> "Optional[frozenset[str]]":
    """Property names *collection*'s live schema declares, or ``None``.

    One ``collection.config.get()`` per collection per process, through
    the client the script already holds — the same read
    :func:`vco_lib.kg_vector_slot.collection_vector_slots` makes for the
    named-vector slots.

    ``None`` is UNDETERMINABLE (the schema call raised, or the client
    exposed ``properties`` in a shape this function cannot read): callers
    must then keep today's untrimmed ask exactly — a probe that cannot
    CONFIRM an old schema must not degrade into a guess that trims one.
    """
    if collection_name in _PROP_SCHEMA_CACHE:
        return _PROP_SCHEMA_CACHE[collection_name]
    try:
        # getattr, not attribute access: `collection` is the untyped seam
        # object (same discipline as `collection_vector_slots`), and an
        # old client / test double without `.config` is simply
        # UNDETERMINABLE, not an error.
        config = getattr(collection, "config", None)
        config_get = getattr(config, "get", None) if config is not None else None
        payload = config_get() if callable(config_get) else None
        raw = getattr(payload, "properties", None)
        names = (
            frozenset(
                str(prop.name)
                for prop in raw
                if getattr(prop, "name", None)
            )
            if raw
            else None
        )
    except Exception:  # noqa: BLE001 — old client / double / transport error
        names = None
    if names is not None and not names:
        # Every real class declares at least `file_path`; "no readable
        # names at all" means the shape was unreadable, not that the
        # class is empty.
        names = None
    _PROP_SCHEMA_CACHE[collection_name] = names
    return names


def _warn_old_schema_trimmed_once(
    collection_name: str, missing: "frozenset[str]"
) -> None:
    """Exactly ONE warning line per (run, collection) when the trim fires."""
    if collection_name in _OLD_SCHEMA_TRIM_WARNED:
        return
    _OLD_SCHEMA_TRIM_WARNED.add(collection_name)
    print(
        f"⚠️  Old schema on '{collection_name}': "
        f"{', '.join(sorted(missing))} not declared — existing-row lookups "
        f"ask declared properties only and the chunk-count gate is skipped "
        f"(hash-gated embed-skip stays live)"
    )


def _active_slot_gate_ok(
    collection: object,
    collection_name: str,
    objects: object,
    active_slot: str,
    *,
    vectors_requested: bool,
) -> bool:
    """True when the active vector slot does NOT veto an embed-skip.

    Args:
        collection: the Weaviate collection the rows came from (schema probe).
        collection_name: its name — the cache key.
        objects: the fetched row objects (``obj.vector`` is consulted).
        active_slot: ``server.text_vector_slot``; ``""`` disables the gate.
        vectors_requested: whether the fetch that produced *objects* asked
            for vectors. False means every ``obj.vector`` is empty BY
            CONSTRUCTION and says nothing — the gate must not read that as
            "no vector stored".

    Returns False only on a positively-observed empty active slot for a
    slot the class declares. Every other path returns True, preserving the
    pre-existing (content_hash + chunk_count) skip semantics.
    """
    if not active_slot or not vectors_requested:
        return True
    try:
        rows = list(objects or [])
    except Exception:  # noqa: BLE001 — unreadable result → inconclusive
        return True
    if not rows:
        return True
    if _collection_declares_slot(collection, collection_name, active_slot) is not True:
        return True
    for obj in rows:
        vec_field = getattr(obj, "vector", None)
        if not isinstance(vec_field, dict):
            # Nothing to judge (older client / double that drops vectors).
            return True
        slot_vec = vec_field.get(active_slot)
        try:
            populated = bool(slot_vec) and len(slot_vec) > 0
        except Exception:  # noqa: BLE001 — unreadable payload → inconclusive
            populated = True
        if not populated:
            return False
    return True


# ──────────────────────────────────────────────────────────────────────
# v0.2.95 — METADATA REPAIR on the embed-skip path.
#
# The skip gate above answers "is the stored TEXT current?" (content_hash)
# and "is the stored VECTOR usable?" (the slot gate). Nothing answered "are
# the stored PROPERTIES what today's parser derives from this file?" — and
# after v0.2.95 taught `_normalise_frontmatter` two frontmatter dialects,
# that question has a different answer than it did when the row was
# written. A node stored under the old parse keeps its wrong `tags` /
# `node_type` / `title` for as long as its text is untouched, and a bulk
# `--all` did not repair it either: the skip returned having written
# nothing, printing its "promoted nested `metadata:` keys" line over a row
# it then left exactly as wrong as it found it.
#
# The repair is a PROPERTY PATCH, never a re-embed and never a hash change.
# The content hash matching is the proof the text — and therefore the
# stored vector — is still valid, so re-embedding here would spend a model
# call to rewrite bytes that did not change. It is also why the hash must
# NOT be perturbed to force the rewrite: `install.py`'s CI-10 seed-diff
# gate and `vco_lib.kg_sync_drift` both RECOMPUTE that signature from the
# file with no knowledge of frontmatter dialects, the shipped-vector
# sidecar is KEYED on it, and the curated provenance registry gates a
# DELETION on it. A hash whose writer and reader disagree is the
# 2026-07-20 sidecar incident; this path does not re-enter it.
#
# Decision + the never-half-write discipline live in
# `vco_lib.kg_metadata_repair` (pure, reusing the code graph's
# SKIP/STAMP/EMBED vocabulary — EMBED never returned here); this function
# is the I/O seam and the reporting.
# ──────────────────────────────────────────────────────────────────────


def _repair_stale_metadata(
    collection: object,
    objects: object,
    node_data: Dict,
    *,
    metadata_props_available: bool,
) -> "Tuple[int, Optional[str]]":
    """Patch stale stored properties for an about-to-be-skipped node.

    Args:
        collection: the Weaviate collection the rows came from.
        objects: the fetched row objects (every chunk of THIS node).
        node_data: the freshly parsed node — the desired values.
        metadata_props_available: whether the fetch that produced *objects*
            actually asked for the repairable properties. False means every
            stored value is absent BY CONSTRUCTION and says nothing — the
            repair must not read that as "they differ".

    Returns ``(rows_patched, error)``. ``error`` is non-None only when a
    patch was attempted and failed; the caller reports it and counts it.

    Conservative on every uncertainty: a fetch that could not carry the
    properties, a row whose properties are unreadable, a stored value of an
    unexpected type, a parse whose value is unusable — each leaves the node
    entirely alone. A wrong "they differ" verdict would rewrite every row of
    a knowledge graph, so only a positively-established difference writes.
    """
    global _METADATA_REPAIRED_COUNT, _METADATA_REPAIR_FAILED_COUNT

    if not metadata_props_available:
        return 0, None

    try:
        rows = [
            (getattr(obj, "uuid", None), getattr(obj, "properties", None))
            for obj in (objects or [])
        ]
        desired = {
            name: node_data.get(name)
            for name in REPAIRABLE_PROPERTIES
            if name in node_data
        }
        plan = plan_metadata_repair(rows, desired)
    except Exception as plan_err:  # noqa: BLE001 — cannot judge → do nothing
        print(f"   (metadata repair check skipped: {plan_err})")
        return 0, None

    if plan.verdict is not _MetadataRowAction.STAMP:
        return 0, None

    def _patch(row_uuid: str, payload: Dict) -> None:
        collection.data.update(uuid=row_uuid, properties=payload)

    patched, error = apply_metadata_repair(plan, _patch)

    if error is None:
        _METADATA_REPAIRED_COUNT += 1
        print(
            f"   🔧 Metadata repair: {patched} chunk row(s) patched "
            f"[{', '.join(plan.fields)}] — content unchanged, no re-embed"
        )
        return patched, None

    # Loud, counted, and RETRYABLE: the rows already patched now hold the
    # correct value (reverting them would write the wrong one back), the
    # rest are untouched, and the next run sees the same matching hash with
    # the same remaining difference — so it retries exactly what is left.
    _METADATA_REPAIR_FAILED_COUNT += 1
    print(
        f"   ⚠️  Metadata repair INCOMPLETE: {patched} of "
        f"{plan.row_count} chunk row(s) patched before {error} — the next "
        f"sync retries the rest"
    )
    return patched, error


def _print_metadata_repair_report() -> None:
    """Name the run's metadata repairs — both halves, one home.

    Called by every driver that prints a run report (``--all`` and the
    file-list path the kg-sync-on-edit hook uses), so a repair cannot be
    visible in one run shape and silent in the other. Prints nothing when
    nothing was repaired and nothing failed, which is the ordinary case
    after the first post-upgrade sync.
    """
    if _METADATA_REPAIRED_COUNT:
        print(
            f"🔧 Repaired stored metadata on {_METADATA_REPAIRED_COUNT} "
            f"unchanged node(s) — tags/type/title re-read from frontmatter, "
            f"zero re-embeds"
        )
    if _METADATA_REPAIR_FAILED_COUNT:
        print(
            f"⚠️ Metadata repair could not complete on "
            f"{_METADATA_REPAIR_FAILED_COUNT} node(s) (named above with the "
            f"reason) — still owed; the next sync retries them"
        )


def _truncation_record_ask(declared_props: "Optional[set]") -> List[str]:
    """``["truncated_slots"]`` when the class POSITIVELY declares the property.

    v0.2.106: the embed-skip gates read the stored truncation record so a row
    whose vector of a slot this sync writes was a leading window (written by
    the retired shrink ladder, before split on refusal) is re-embedded once
    (``_split_rows_heal_reason``). Asked only when the
    schema probe saw the property: naming an undeclared property errors the
    whole read, and an unknown schema keeps the pre-existing ask.
    """
    from vco_lib.kg_truncation_tags import TRUNCATED_SLOTS_PROP

    if declared_props is not None and TRUNCATED_SLOTS_PROP in declared_props:
        return [TRUNCATED_SLOTS_PROP]
    return []


def _access_ask(declared_props: "Optional[Set[str] | frozenset[str]]") -> List[str]:
    """The per-node restriction, asked for where the class declares it (the
    same rule as :func:`_truncation_record_ask`)."""
    prop = _kg_node_access.ACCESS_PROPERTY
    return [prop] if declared_props is not None and prop in declared_props else []


def _carried_access(collection, rows, canonical: str, declared_props) -> dict:
    """What every row replacing *rows* must carry of the owner's per-node
    restriction (``vco_lib.kg_node_access.carried_restriction``)."""
    return _kg_node_access.carried_restriction(
        rows, declared=declared_props,
        refetch=lambda: _fetch_exact_path_rows(
            collection, _file_path_filter(canonical), canonical,
            return_properties=["file_path", _kg_node_access.ACCESS_PROPERTY],
        ),
    )


def _kg_write_models(
    server: "WeaviateMCPServer", collection_name: str, active_slot: str,
) -> Dict[str, str]:
    """``{slot: model}`` for every slot a sync of ``collection_name`` rewrites.

    The service's document fan-out set (``EmbeddingService.
    configured_text_write_models`` — the ONE decision the fan-out itself gates
    on) plus the carry model of a pending model fill (``kg_embed_model``), so
    the re-embed-once gate below re-lays a row only for a slot the rewrite
    actually produces. A slot outside it (an RL slot regen's store-back, a
    secondary switched off since) is never a reason to re-embed: the rewrite
    would not write it, and the gate would fire again on every sync.
    Soft-fails to the active slot alone.
    """
    svc = getattr(server, "embedding_service", None)
    models: Dict[str, str] = {}
    try:
        models = dict(svc.configured_text_write_models())  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 — degenerate wrapper / double
        models = {}
    target = str(getattr(svc, "text_model_id", "") or "")
    if active_slot and active_slot not in models:
        models[active_slot] = target
    try:
        res = _kg_embed_model.resolve_kg_model(
            collection_name, role="write", target=target or None,
        )
        if res.carry:
            models.setdefault(_kg_embed_model.text_model_slot(res.carry)[0], res.carry)
    except Exception:  # noqa: BLE001 — no record resolvable → no carry
        pass
    return models


def _split_rows_heal_reason(
    server: "WeaviateMCPServer",
    collection_name: str,
    rows: Any,
    content: str,
    active_slot: str,
) -> Optional[str]:
    """Why a content-current node must still be re-embedded once, or None.

    v0.2.106 (owner rulings 2026-11-11, "split on refusal" and "extra rows in
    both places"): every slot a sync writes is now embedded whole or the
    chunk is split into rows, so two kinds of stored row are stale although
    their text is current. The ONE gate for both, shared by ``sync_node`` and
    ``sync_doc``:

    1. a row whose truncation record names a slot this sync writes — its
       vector covers only a leading window (the shrink ladder, v0.2.105 and
       before, recorded it). Re-embedded rows record no cut, so it fires once.
    2. while a chunker-revision crossing is pending (the update's one-time
       re-chunk window; ``_chunker_resync_pending``): a row holding the
       vector of a NON-active slot this sync writes (an enabled secondary, the
       fill's carry) whose model may have refused a chunk of this node
       (``embedding_service.text_may_exceed_window`` on the plan's chunks).
       Such a vector may be the length-weighted mean the first split-on-
       refusal build wrote — that build recorded nothing on the row, so the
       crossing (bumped for exactly this, ``_CHUNKER_REVISION`` v0.2.106.1)
       is the only "once". A chunk that provably fits every such model was
       never refused, and its node keeps its vectors.

    3. (v0.2.106, owner ruling 2026-11-12 "backfill once") a row the
       one-time secondary backfill of THIS run found refused whole by a newly
       enabled secondary model (``kg_secondary_backfill.relay_reason``): the
       fill cannot add rows, so the node is re-laid here — the finest split
       any model of its vector set needs, embedded first, replaced after.

    Unknown (no record, an unreadable value, no vector payload) never forces
    work beyond these: the gate keeps its pre-existing skip.
    """
    from vco_lib.kg_secondary_backfill import relay_reason
    from vco_lib.kg_truncation_tags import TRUNCATED_SLOTS_PROP

    rows = list(rows or ())
    relay = relay_reason(collection_name, rows)
    if relay:
        return relay
    named: set = set()
    for obj in rows:
        record = (getattr(obj, "properties", None) or {}).get(TRUNCATED_SLOTS_PROP)
        if isinstance(record, (list, tuple)):
            named.update(str(s) for s in record if isinstance(s, str))
    write_models: Optional[Dict[str, str]] = None
    if named:
        write_models = _kg_write_models(server, collection_name, active_slot)
        cut = sorted(named & set(write_models))
        if cut:
            return (
                f"a stored row's {', '.join(cut)} vector covers only part of its "
                "text (written before split on refusal)"
            )
    if not _chunker_resync_pending():
        return None
    if write_models is None:
        write_models = _kg_write_models(server, collection_name, active_slot)
    present: set = set()
    for obj in rows:
        vec_field = getattr(obj, "vector", None)
        if isinstance(vec_field, dict):
            present.update(s for s, v in vec_field.items() if v)
    others = {
        s: m for s, m in write_models.items()
        if s != active_slot and s in present and m
    }
    if not others:
        return None
    from vco_lib.embedding_service import text_may_exceed_window

    plan = _plan_for(server, content, source_id="split-rows-heal")
    texts = [content] if plan.is_single else [c.content for c in plan.chunks]
    for slot in sorted(others):
        if any(text_may_exceed_window(t, others[slot]) for t in texts):
            return (
                f"a stored row's {slot} vector may be an average of split pieces "
                "(written before split rows; re-laid once on this chunker-revision "
                "crossing)"
            )
    return None


def sync_doc(server: WeaviateMCPServer, file_path: Path) -> "SyncOutcome":
    """Sync a single indexed file (docs/, documents/ or .claude/context/ —
    `vco_lib.dev_doc_index`) to the development collection, tagged with its
    `doc_kind`. A PDF is indexed by its extracted text.

    Mirrors `sync_node` minus the KG-specific concerns (no frontmatter
    parsing, no WikiLink resolution, no
    cross-references). Same chunker, same active-vector-slot logic.

    v0.2.18 (2026-05-19): mirrors the v0.2.17 KG content_hash embed-skip
    fast-path. Before re-embedding, query existing objects for this
    `file_path` and check (a) every existing chunk has a non-empty
    `content_hash` equal to the current file's hash, (b) chunk-count
    matches what we'd reproduce, and (c) the active named-vector slot
    (`server.text_vector_slot`) is populated on every chunk. When all
    three hold → skip the delete-and-re-embed entirely. Saves the entire
    Ollama embed roundtrip + Weaviate delete/insert per unchanged file.

    Conservative gating: any missing chunk-vector, any empty hash, any
    mismatched chunk-count, or any exception in the fast-path check falls
    through to the existing delete-and-re-embed path (and that path
    writes `content_hash` so the NEXT re-sync will hit the fast path).
    This handles the warm-up case where an existing v0.2.17 Dev collection
    just gained the `content_hash` property via additive patch_props but
    none of its rows have a value yet.

    v0.2.96 (ship-gate F-L5): the lookup is OLD-SCHEMA TOLERANT, the same
    TRIM-never-SKIP rule WP-2(a) gave `sync_node`. A `<X>_Development` class
    predating `chunk_num`/`total_chunks` used to error BOTH fetch rungs, and
    the ladder's `existing = None` then re-embedded every unchanged doc on
    every sync — the zero-re-embed anti-promise WP-2 fixed on the KG
    collection and left standing on this one.
    """
    if not DEV_COLLECTION_NAME:
        print(f"⊘ DEVELOPMENT_COLLECTION not set — skipping {file_path}")
        return SyncOutcome(
            OUTCOME_EXCLUDED_SKIPPED,
            _relative_file_path(file_path),
            "DEVELOPMENT_COLLECTION not set — dev collection sync disabled",
        )

    start_time = time.time()

    try:
        # v0.2.111: WHICH files this collection holds is decided by the one
        # home (`vco_lib.dev_doc_index`): docs/ (doc), documents/ (document,
        # .md + .pdf) and .claude/context/ (context, minus VCO's own files).
        target = _dev_docs.classify(PROJECT_ROOT, file_path)
        if not file_path.exists():
            if _PRUNE_MISSING and target is not None:
                # The file is gone: its rows go too (the --prune-missing
                # contract the KG side already had).
                removed = _delete_doc_by_file_path(server, target.rel)
                print(f"🧹 {target.rel}: file gone — removed {removed} row(s)")
                return SyncOutcome(OUTCOME_EXCLUDED_SKIPPED, target.rel,
                                   f"file gone — {removed} row(s) removed")
            print(f"❌ File not found: {file_path}")
            return SyncOutcome(
                OUTCOME_FAILED,
                _relative_file_path(file_path),
                "file not found",
            )
        if target is None:
            return SyncOutcome(
                OUTCOME_EXCLUDED_SKIPPED, _relative_file_path(file_path),
                "not an indexed document (excluded file or unlisted type)")

        # Same archive predicate as the KG (`vco_lib.kg_node_status`), on the
        # PROJECT-RELATIVE path: an `archive/` segment here, or (below, once
        # the text is read) a frontmatter `status` archived/deprecated/
        # superseded. v0.2.70 FIX #1: rows are deleted by file_path (unique),
        # NOT by title — a title-scoped delete removed any active doc sharing
        # this archived doc's synthesized title during a --all docs run.
        reason = _dev_docs.archived_reason(target, None)
        if reason:
            return _skip_archived_doc(server, target, reason)

        try:
            content = _dev_docs.read_document_text(file_path)
        except _dev_docs.DocumentTextUnavailable as unreadable:
            if unreadable.broken_install:
                print(f"❌ {target.rel}: {unreadable.reason}", file=sys.stderr)
                return SyncOutcome(OUTCOME_FAILED, target.rel, unreadable.reason)
            removed = _delete_doc_by_file_path(server, target.rel)
            print(f"⊘ {target.rel}: {unreadable.reason}"
                  + (f" (removed {removed} prior row(s))" if removed else ""))
            return SyncOutcome(OUTCOME_EXCLUDED_SKIPPED, target.rel,
                               unreadable.reason)
        reason = _dev_docs.archived_reason(target, content)
        if reason:
            return _skip_archived_doc(server, target, reason)
        doc_data = parse_doc_file(content, file_path)
        doc_data["doc_kind"] = target.kind

        print(f"🔄 Syncing doc: {doc_data['title']}")

        coll = server.client.collections.get(DEV_COLLECTION_NAME)

        # v0.2.18: compute content_hash BEFORE the delete-and-re-embed
        # pipeline so we can short-circuit on the unchanged-file case.
        # The hash function is the same one used by the KG path
        # (`_content_signature_excluding_updated`); for a docs/ file with
        # no frontmatter it degenerates to plain SHA-256 of the body —
        # exactly what we want.
        current_content_hash = _content_signature_excluding_updated(content)

        # Active named-vector slot for the running backend (e.g.
        # 'qwen3_embed' for Ollama qwen3, 'openai_text_embed' for OpenAI).
        # The fast-path requires this slot to be populated on every
        # existing chunk; otherwise we're in the v0.2.17 -> v0.2.18 warm-up
        # case where the user just switched backends and the new slot is
        # empty, and we MUST re-embed to populate it.
        try:
            active_slot = server.text_vector_slot
        except Exception:  # noqa: BLE001 — soft-fail on degenerate wrapper
            active_slot = ""

        # v0.2.96 (ship-gate F-L5) — OLD-SCHEMA TOLERANCE, the same TRIM-never-
        # SKIP rule WP-2(a) gave `sync_node`, now on THIS collection too. A
        # `<X>_Development` class that predates `chunk_num`/`total_chunks`
        # (pre-0.2.74) ERRORS every read that names them, so both rungs below
        # failed and the ladder ended at `existing = None  # forces fall-
        # through to re-embed` — silently re-embedding every unchanged doc on
        # every sync. That is the zero-re-embed anti-promise WP-2 fixed for the
        # KG collection, left standing on the other one. Same ONE probe
        # (`_collection_declared_props`, cached per collection per process),
        # same one-line-per-(run, collection) warning, same consequence: the
        # count gate the missing props feed is skipped (with no stored counts
        # there is nothing to match, and `0 == N` would veto every skip),
        # while the hash + shape + active-slot gates stay live.
        _base_return_props = [
            "file_path", "content_hash", "chunk_num", "total_chunks",
        ]
        _chunk_count_gate_live = True
        _declared_props = _collection_declared_props(coll, DEV_COLLECTION_NAME)
        if _declared_props is not None and not _CHUNK_PROPS <= _declared_props:
            _base_return_props = [
                p for p in _base_return_props if p in _declared_props
            ]
            _chunk_count_gate_live = False
            _warn_old_schema_trimmed_once(
                DEV_COLLECTION_NAME, _CHUNK_PROPS - _declared_props
            )
        _base_return_props += _truncation_record_ask(_declared_props)
        _base_return_props += _access_ask(_declared_props)
        # v0.2.111: `doc_kind` is written (and read back for the skip path's
        # repair) only where the class declares it — an older class keeps
        # syncing without it until its additive migration ran.
        _kind_declared = bool(_declared_props) and "doc_kind" in _declared_props
        if _kind_declared:
            _base_return_props.append("doc_kind")

        # Pull existing objects WITH vectors so we can verify the active
        # slot is populated. `include_vector=True` returns `obj.vector` as
        # a dict keyed by slot name for named-vector collections.
        _vectors_requested = True
        # v0.2.101 B3: `existing` is the EXACT-path row list (or None). The
        # tokenized filter only narrows the read; `_fetch_exact_path_rows`
        # keeps the rows whose raw `file_path` names THIS doc, so the gate
        # below judges — and the delete further down removes — this doc's
        # rows only, never a token-superset sibling's (`docs/README.md` ⊂
        # `docs/setup/README.md`).
        try:
            existing = _fetch_exact_path_rows(
                coll,
                _file_path_filter(doc_data["file_path"]),
                doc_data["file_path"],
                return_properties=_base_return_props,
                include_vector=True,
            )
        except Exception as fetch_err:  # noqa: BLE001
            # Older Weaviate clients / mocked clients that don't accept
            # `include_vector` keyword → fall back to the basic fetch and
            # skip the active-slot check (defer to content_hash + chunk
            # count). Any real client supports this kw since Weaviate v4.
            #
            # v0.2.95 WP-5: that promise is now KEPT. Until this release the
            # fallback did the opposite of what this comment says — with no
            # vectors in hand, every row scored "slot not populated" and the
            # whole docs tree re-embedded on every sync. `_vectors_requested`
            # is the flag that makes the sentence true: the shared gate reads
            # it as "no information", not as "no vector stored".
            _vectors_requested = False
            print(f"   (fetch_objects(include_vector=True) failed: "
                  f"{fetch_err}; falling back to hash-only check)")
            try:
                existing = _fetch_exact_path_rows(
                    coll,
                    _file_path_filter(doc_data["file_path"]),
                    doc_data["file_path"],
                    return_properties=_base_return_props,
                )
            except Exception:
                # Both rungs failed for a reason the trim cannot explain
                # (transport down, filter rejected). Nothing is known about
                # the stored rows, so the conservative answer is the one that
                # produces correct data: re-embed.
                existing = None  # forces fall-through to re-embed

        # EMBED-SKIP fast path. Mirrors sync_node's v0.2.17 implementation
        # plus an active-slot check that sync_node does NOT perform.
        #
        # v0.2.95 WP-0(a) — TRUTH REPAIR. This comment used to claim that
        # "sync_node's fast-path also relies on [the active-slot check]
        # implicitly via the chunk_count gate". It does not, and a comment
        # describing a guard is part of that guard, so the claim was itself
        # the defect. The real asymmetry, stated once:
        #
        #   * `chunk_count_ok` counts OBJECTS — each row's stored
        #     `total_chunks` against the number of rows returned. It reads
        #     no vector and can say nothing about one.
        #   * sync_node does not even ASK for vectors: its fetch omits
        #     `include_vector`, so `obj.vector` is empty there by
        #     construction. Nothing in its gate could consult a slot.
        #
        # Consequence, one-directional: a row set whose `content_hash`
        # matches while the ACTIVE named-vector slot is empty is caught
        # here and skipped forever by sync_node. That is exactly the state
        # an aborted embedding-model change leaves behind — and it is why
        # `last_installed_active_embedding` had no repair path on the KG
        # side (see install.py's leg-(b) gate).
        if existing:
            try:
                existing_hashes: List[str] = []
                existing_total_chunks: List[int] = []
                existing_file_paths: List[str] = []
                for obj in existing:
                    props = obj.properties or {}
                    existing_hashes.append(props.get("content_hash", "") or "")
                    tc = props.get("total_chunks", 0)
                    try:
                        existing_total_chunks.append(int(tc) if tc is not None else 0)
                    except (TypeError, ValueError):
                        existing_total_chunks.append(0)
                    existing_file_paths.append(props.get("file_path", "") or "")

                if _chunk_count_gate_live:
                    chunk_count_ok = (
                        len(existing_total_chunks) > 0
                        and all(
                            tc == len(existing_total_chunks)
                            for tc in existing_total_chunks
                        )
                    )
                else:
                    # v0.2.96 F-L5: this class declares no chunk props, so the
                    # count-match gate has no data to judge on — skip the GATE,
                    # never the lookup (the WP-2(a) M-4 rule). The hash, shape
                    # and vector-slot gates still apply.
                    chunk_count_ok = True
                hashes_ok = (
                    len(existing_hashes) > 0
                    and all(h == current_content_hash for h in existing_hashes)
                    and all(h for h in existing_hashes)  # no empty strings
                )
                # v0.2.92 WP-B1 (D13): skip only when no found row
                # reports a NON-canonical (legacy backslash) file_path —
                # same rule as sync_node's fast path. v0.2.101 B3: every
                # row here was CONFIRMED to name this doc (exact-path
                # reader), so a row without a file_path never reaches this
                # gate; the only non-canonical value left is a legacy
                # separator spelling, which must re-write to heal.
                shapes_ok = all(
                    fp == doc_data["file_path"] for fp in existing_file_paths
                )
                # v0.2.95 WP-5: ONE home for this decision — the same
                # `_active_slot_gate_ok` `sync_node` now calls. The inline
                # loop that used to live here judged an unreadable vector
                # payload as "slot empty", which re-embedded the entire
                # tree whenever the vector fetch degraded; the shared gate
                # treats every unverifiable state as inconclusive and only
                # forces work on a POSITIVELY observed empty slot in a slot
                # the class declares. See its header for the full table.
                slots_ok = _active_slot_gate_ok(
                    coll,
                    DEV_COLLECTION_NAME,
                    existing,
                    active_slot,
                    vectors_requested=_vectors_requested,
                )
                # v0.2.92 chunk-plan transition repair — same rule as
                # sync_node's fast path (see the block above it): while a
                # chunker-revision crossing is pending, a self-consistent
                # row set must ALSO match the CURRENT chunker's plan for
                # this content, or the doc re-chunks.
                _self_consistent = (
                    chunk_count_ok and hashes_ok and slots_ok and shapes_ok
                )
                # v0.2.106: a row whose vector of a slot this sync writes is a
                # recorded leading window, or (on the chunker-revision crossing)
                # may be an averaged one, is not current — re-embed once.
                _heal = (
                    _split_rows_heal_reason(
                        server, DEV_COLLECTION_NAME, existing, content, active_slot,
                    )
                    if _self_consistent else None
                )
                if _heal:
                    _self_consistent = False
                    print(f"   ♻️  Re-embedding: {_heal}")
                _plan_ok = True
                # v0.2.96 F-L5: the plan check hard-asks chunk props, so on an
                # old-schema class it can only ever answer False — a needless
                # re-embed window whenever the chunker-resync deferral is set.
                # Skip it exactly when the count gate already told us the props
                # are absent (the same carve-out `sync_node` carries).
                if (
                    _self_consistent
                    and _chunker_resync_pending()
                    and _chunk_count_gate_live
                ):
                    _plan_ok = _stored_plan_matches_current(
                        server, coll, doc_data["file_path"], content,
                        len(existing_hashes),
                    )
                    if not _plan_ok:
                        global _RECHUNKED_COUNT
                        _RECHUNKED_COUNT += 1
                        print(
                            "   ♻️  Re-chunking: stored chunk plan predates "
                            "the current chunker revision "
                            "(revision-crossing repair)"
                        )
                if _self_consistent and _plan_ok:
                    elapsed = time.time() - start_time
                    print(
                        f"   ⏭️  Embed-skip: content_hash matches "
                        f"({current_content_hash[:12]}…); "
                        f"{len(existing_hashes)} chunk(s) preserved "
                        f"in {active_slot or '<no-slot>'} "
                        f"({elapsed*1000:.0f} ms)"
                    )
                    if _kind_declared:
                        _stamp_doc_kind(coll, existing, target.kind)
                    return SyncOutcome(
                        OUTCOME_EMBED_SKIPPED,
                        doc_data["file_path"],
                        "content_hash match — already current in Weaviate",
                    )
            except Exception as skip_err:  # noqa: BLE001
                # Soft-fail: fall through to the delete-and-re-embed path.
                print(f"   (embed-skip check failed: {skip_err}; re-embedding)")

        # Fast path didn't apply (or no existing objects). Re-embed, then
        # replace the old versions. The `content_hash` written below means
        # the NEXT re-sync will hit the fast path. v0.2.106: the delete runs
        # only once every new vector exists (see `sync_node`'s note) — a
        # failed embed leaves the doc's old rows in place.
        _old_doc_rows = list(existing or [])
        _kept_access = _carried_access(
            coll, existing, doc_data["file_path"], _declared_props)

        def _delete_old_doc_rows() -> None:
            for obj in _old_doc_rows:
                coll.data.delete_by_id(obj.uuid)

        source_id = str(uuid.uuid4())
        # W8: ONE shared plan — same computation as `sync_node` and the MCP
        # store (see `_plan_for`); the gate and the boundaries below are the
        # same call's answer, never two. (The separate `token_count` /
        # `_max_tokens` locals this replaced had no reader on the docs path
        # once the plan carried the decision.)
        _plan = _plan_for(
            server, content,
            source_id=source_id,
            metadata={
                "title": doc_data["title"],
                "file_path": doc_data["file_path"],
            },
        )

        # v0.2.106 split on refusal: rows are the plan's chunks, a chunk any
        # model of the row refuses whole becoming several rows (the ONE row embed
        # `sync_node` uses, `_embed_node_rows`). Every row is embedded before
        # the old rows are deleted.
        if _plan.is_single:
            _plan_texts = [content]
        else:
            # W8: the boundaries are the SAME plan the gate above decided on.
            print(f"   Split into {len(_plan.chunks)} chunks", flush=True)
            _plan_texts = [chunk.content for chunk in _plan.chunks]
        _rows = _embed_node_rows(server, _plan_texts, DEV_COLLECTION_NAME)
        _total_rows = len(_rows)
        _keep_body = _plan.is_single and _total_rows == 1
        _delete_old_doc_rows()
        last_slots: Mapping[str, List[float]] = {}
        for i, (_row_text, vec_arg, last_slots, truncated_slots) in enumerate(_rows):
            data_obj = {
                "title": doc_data["title"],
                "content": doc_data["content"] if _keep_body else _row_text,
                "file_path": doc_data["file_path"],
                "created_at": doc_data["created_at"],
                "updated_at": doc_data["updated_at"],
                "chunk_num": i + 1,
                "total_chunks": _total_rows,
                "source_node_id": source_id,
                # v0.2.18 (2026-05-19): every row of the same file shares the
                # same content_hash (computed over the whole file). The
                # embed-skip fast-path above requires ALL rows for a
                # file_path to carry an identical, non-empty hash before it
                # skips — writing the same value here keeps that invariant.
                "content_hash": current_content_hash,
            }
            data_obj.update(_kept_access)
            if _kind_declared:
                data_obj["doc_kind"] = target.kind
            # W3: per-row truncation record (the shared stamper derives BOTH
            # properties from the ONE atomic capture).
            data_obj.update(
                truncation_tag_properties(
                    truncated_slots, server.text_vector_slot,
                    measured_slots=last_slots,
                )
            )
            coll.data.insert(properties=data_obj, vector=vec_arg)
            if _total_rows > 1:
                # v0.2.69 FIX 3 (review SHOULD-FIX): per-chunk heartbeat for
                # the launcher's kg-sync stall watchdog, which re-arms on
                # every output line (a large multi-chunk doc would otherwise
                # embed+insert silently past the watchdog window).
                # `flush=True` guarantees prompt emission on a direct-CLI run.
                print(f"   ✓ Stored chunk {i + 1}/{_total_rows}", flush=True)
                _heartbeat_note_chunk()
        if _total_rows == 1:
            print(f"   ✓ Stored doc as single chunk (vectors={sorted(last_slots)})")
        else:
            print(f"   ✓ Stored {_total_rows} chunks (vectors={sorted(last_slots)})", flush=True)
        # v0.2.111: a LONG documents/ file (more than one chunk) also gets
        # its KG summary node — the behaviour process_documents.py kept,
        # now fed by this one path. Soft-fail: the rows above are written.
        if target.kind == _dev_docs.KIND_DOCUMENT and not _plan.is_single:
            _refresh_document_summary(server, doc_data, content, _total_rows)
        return SyncOutcome(OUTCOME_SYNCED, doc_data["file_path"])
    except Exception as e:
        import traceback
        print(f"❌ Error syncing doc {file_path}: {e}")
        traceback.print_exc()
        return SyncOutcome(
            OUTCOME_FAILED, _relative_file_path(file_path), f"error: {e}"
        )


def _delete_doc_by_file_path(server: WeaviateMCPServer, file_path_value: str) -> int:
    """File_path-scoped dev-collection cleanup (v0.2.70 FIX #1).

    Mirror of :func:`_delete_node_by_file_path` for the development
    collection. ``file_path`` is unique per doc, so this never collides
    with an active sibling the way the title-scoped delete did — PROVIDED
    the match is exact: v0.2.101 B3 confirms each row's raw ``file_path``
    in Python (``_fetch_exact_path_rows``), because the tokenized filter
    alone also returns token-superset siblings' rows.
    """
    if not DEV_COLLECTION_NAME:
        return 0
    try:
        coll = server.client.collections.get(DEV_COLLECTION_NAME)
        existing = _fetch_exact_path_rows(
            coll,
            _file_path_filter(file_path_value),
            file_path_value,
            return_properties=["file_path"],
        )
        n = 0
        for obj in existing:
            coll.data.delete_by_id(obj.uuid)
            n += 1
        return n
    except Exception:
        return 0


def _skip_archived_doc(server: WeaviateMCPServer, target, reason: str
                       ) -> "SyncOutcome":
    """An archived indexed file: its own rows go, and so do the rows it left
    under the path it had before it was moved into an archive folder."""
    print(f"⊘ Skipping archived doc: {reason}")
    try:
        removed = _delete_doc_by_file_path(server, target.rel)
        if removed:
            print(f"  ↳ Removed {removed} prior dev entry(ies) for '{target.rel}'")
    except Exception as e:
        print(f"  ↳ Could not remove prior dev entry: {e}")
    _archived_move_cleanup(server, DEV_COLLECTION_NAME, target.rel, "")
    return SyncOutcome(OUTCOME_ARCHIVED_SKIPPED, target.rel,
                       f"archived doc: {reason}")


def _stamp_doc_kind(coll, rows, kind: str) -> None:
    """Embed-skip path: give rows written before v0.2.111 (or under another
    folder's kind) their `doc_kind` in place — a property patch, no
    re-embed. Soft-fail: the next sync tries again."""
    for obj in rows or []:
        if (getattr(obj, "properties", None) or {}).get("doc_kind") == kind:
            continue
        try:
            coll.data.update(uuid=obj.uuid, properties={"doc_kind": kind})
        except Exception as e:  # noqa: BLE001
            print(f"   (doc_kind not stamped: {e})")
            return


def _refresh_document_summary(server: WeaviateMCPServer, doc_data: Dict,
                              content: str, rows: int) -> None:
    """The KG summary node of a long ``documents/`` file (process_documents'
    kept behaviour), then a KG sync of every node it wrote. Never fails the
    document's own sync."""
    try:
        import process_documents as _pd  # beside this script in every bundle

        written = _pd.refresh_summary_node(
            server, kg_collection=COLLECTION_NAME, title=doc_data["title"],
            content=content, rel_path=doc_data["file_path"], chunk_count=rows,
            knowledge_root=KNOWLEDGE_ROOT)
    except Exception as e:  # noqa: BLE001 — the document's rows are written
        print(f"   ⚠️  Document summary node not refreshed: {e}")
        return
    for node in written:
        sync_node(server, Path(node))


#: v0.2.111: archived files met during a whole-tree walk, as
#: ``(collection, rel, content_hash)`` — the walk runs ONE moved-into-archive
#: cleanup at its end instead of a collection scan per archived file. ``None``
#: outside a walk (each file is cleaned up when it is synced).
_ARCHIVE_BATCH: "Optional[List[Tuple[str, str, str]]]" = None


def _archived_move_cleanup(server: WeaviateMCPServer, collection_name: str,
                           rel: str, content_hash: str) -> None:
    if _ARCHIVE_BATCH is not None:
        _ARCHIVE_BATCH.append((collection_name, rel, content_hash))
        return
    _run_archived_move_cleanup(server, collection_name, [(rel, content_hash)])


def _archived_kg_move_cleanup(server: WeaviateMCPServer, file_path: Path) -> None:
    """The KG side of :func:`_archived_move_cleanup` for an archived node
    (its content_hash is what the shared-identity class requires)."""
    try:
        hashes = sorted(_doc_rows.archived_node_hashes(
            file_path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        hashes = [""]
    for signature in hashes:  # one item per accepted hash, same path
        _archived_move_cleanup(server, COLLECTION_NAME,
                               _relative_file_path(file_path), signature)


def _run_archived_move_cleanup(server: WeaviateMCPServer, collection_name: str,
                               items: "List[Tuple[str, str]]") -> None:
    """Remove the rows archived files left under their pre-move paths
    (`vco_lib.doc_row_reconcile.remove_archived_move_rows`). Only on this
    project's own collection (the registered-owner gate); on a KG class that
    is also the shared one, a row must carry an archived file's exact
    content_hash. Soft-fail, never changes the exit code."""
    if not collection_name or not items:
        return
    try:
        from vco_lib.collection_repair import (
            collection_owner_refusal,
            is_shared_identity_collection,
        )

        refusal = collection_owner_refusal(PROJECT_ROOT, collection_name)
        if refusal:
            print(f"  ↳ moved-into-archive cleanup skipped: {refusal}")
            return
        hashes = None
        if collection_name == COLLECTION_NAME and is_shared_identity_collection(
                COLLECTION_NAME, SHARED_COLLECTION_NAME, PROJECT_ROOT):
            hashes = {h for _rel, h in items if h}
        coll = server.client.collections.get(collection_name)
        result = _doc_rows.remove_archived_move_rows(
            coll, PROJECT_ROOT, [rel for rel, _h in items], require_hashes=hashes)
    except Exception as e:  # noqa: BLE001 — best-effort cleanup
        print(f"  ↳ moved-into-archive cleanup skipped: {e}")
        return
    if result.deleted:
        print(f"  ↳ Removed {result.deleted} row(s) left under the old path of "
              f"{len(items)} archived file(s) ({collection_name})")
    elif result.outcome not in ("ok", "nothing_archived"):
        print(f"  ↳ moved-into-archive cleanup: {result.line()}")


def _sweep_dev_orphans(server: WeaviateMCPServer) -> None:
    """End of a docs walk: rows of files deleted, moved out of the indexed
    folders or archived leave the Development collection
    (`vco_lib.doc_row_reconcile.sweep_development_collection`, the ONE orphan
    core). Registered-owner gate as every prune; soft-fail."""
    try:
        from vco_lib.collection_repair import collection_owner_refusal

        refusal = collection_owner_refusal(PROJECT_ROOT, DEV_COLLECTION_NAME)
        if refusal:
            print(f"🧹 Docs orphan sweep skipped: {refusal}")
            return
        coll = server.client.collections.get(DEV_COLLECTION_NAME)
        result = _doc_rows.sweep_development_collection(
            coll, PROJECT_ROOT, log=lambda line: print(f"🧹 {line}"))
    except Exception as e:  # noqa: BLE001 — best-effort cleanup, never fatal
        print(f"⚠️  Docs orphan sweep failed (non-fatal): {e}")
        return
    print(f"🧹 Docs orphan sweep: {result.line()}")


def sync_all_docs(server: WeaviateMCPServer) -> "SyncTally":
    """Walk every indexed folder (`vco_lib.dev_doc_index`: docs/,
    documents/, .claude/context/) into the dev collection, then sweep the
    rows whose file left them."""
    global _ARCHIVE_BATCH
    tally = SyncTally()
    if not DEV_COLLECTION_NAME:
        print("ℹ️  DEVELOPMENT_COLLECTION not set — skipping dev sync")
        return tally
    if not _dev_docs.any_root_exists(PROJECT_ROOT):
        print("ℹ️  No docs/, documents/ or .claude/context/ — skipping")
        return tally
    files = [path for path, _target in _dev_docs.iter_candidates(PROJECT_ROOT)]
    total = len(files)
    print(f"📚 Found {total} files in docs/, documents/ and .claude/context/")
    _emit_sync_event("start", f"syncing docs: {total} nodes")
    # v0.2.70 FIX C: running "doc M/N" counter (flush=True), same rationale as
    # sync_all_nodes — visibility for a long re-embed, no watchdog/timeout.
    # Moved-into-archive cleanups are not run per file here: the orphan
    # sweep below covers every one of them in a single pass.
    _ARCHIVE_BATCH = []
    try:
        for idx, path in enumerate(files, start=1):
            print(f"[{idx}/{total}] {path.name}", flush=True)
            tally.add(sync_doc(server, path))
            _heartbeat_note_node(idx, total, "docs", tally)
            print(f"  → progress: {idx}/{total} docs processed "
                  f"({tally.succeeded} ok, {tally.failed} failed, "
                  f"{tally.skipped} skipped)", flush=True)
    finally:
        _ARCHIVE_BATCH = None
    _sweep_dev_orphans(server)
    _emit_sync_event(
        "ok",
        f"synced docs: {total} nodes ({tally.succeeded} ok, "
        f"{tally.failed} failed, {tally.skipped} skipped)")
    return tally


def _title_target_row(collection, title: str, **fetch_kwargs):
    """The first chunk-1 row whose ``title`` names *title* — or ``None``.

    ``title`` is word-tokenized, so ``Filter...equal(title)`` is a NARROWING
    read that also returns every title CONTAINING the link's tokens. The row
    is confirmed in Python with ``is_same_title`` (same token sequence — the
    case/punctuation insensitivity a WikiLink relies on, minus the superset
    matches). One home for the WikiLink-target lookup (``resolve_wikilinks_to_uuids``).
    """
    if not title:
        return None
    rows = _fetch_matching_rows(
        collection,
        Filter.by_property("title").equal(title)
        & Filter.by_property("chunk_num").equal(1),  # first chunk has full metadata
        lambda props: _is_same_title(props.get("title"), title),
        max_matches=1,
        **fetch_kwargs,
    )
    return rows[0] if rows else None


def resolve_wikilinks_to_uuids(
    server: WeaviateMCPServer,
    wikilinks: List[str],
    collection_name: Optional[str] = None,
) -> List[str]:
    """
    Resolve WikiLink titles to Weaviate UUIDs.

    Args:
        server: Weaviate MCP server instance
        wikilinks: List of WikiLink titles (e.g., ["Node Title 1", "Node Title 2"])
        collection_name: Collection to resolve within (v0.2.89 BUG 6 — the
            node's TARGET collection, so cross-references from shared-scoped
            nodes point at shared-collection objects). Defaults to the
            project collection.

    Returns:
        List of UUIDs for matching nodes
    """
    if not wikilinks:
        return []

    try:
        collection = server.client.collections.get(
            collection_name or COLLECTION_NAME
        )
        uuids = []

        for link_title in wikilinks:
            # Query for nodes with matching title (case-insensitive)
            # Note: For chunked nodes, we want the parent node, not chunks
            # v0.2.101 B3 follow-up: exact token-sequence title match (see
            # `_title_target_row`) — the tokenized `Equal` + `limit=1` pointed
            # a cross-reference at whichever CONTAINING title came first.
            target_row = _title_target_row(collection, link_title)
            if target_row is not None:
                uuids.append(str(target_row.uuid))

        return uuids

    except Exception as e:
        print(f"    ⚠️  Could not resolve WikiLinks: {e}")
        return []


def _canonical_file_path(file_path: Path) -> str:
    """Return the project-relative file_path string used as a node's
    Weaviate dedup key, in canonical POSIX form (forward slashes).

    v0.2.92 WP-B1 (D13, Windows field audit): pre-fix this returned
    ``str(file_path.relative_to(PROJECT_ROOT))`` — host-OS-shaped, i.e.
    BACKSLASHES on Windows — while the MCP ``store_knowledge_node`` path
    stores the caller's POSIX spelling (server.py C-7 has normalized to
    POSIX at write since v0.2.75). Two shapes for one file meant the
    delete-by-file_path leg of this script's upsert MISSED the other
    writer's rows, so every alternating write INSERTED a duplicate set
    instead of replacing — exactly the 4x/2x duplicate objects observed
    in the field. ONE canonical shape (``vco_lib.paths.to_posix_rel``,
    the repo's shared normalizer) closes the class at the source.

    Every write site (``parse_markdown_node``, ``parse_doc_file``) and
    every delete/lookup site (``_relative_file_path`` → here,
    ``_file_path_filter``) routes through THIS function so they cannot
    drift apart again. Falls back to ``str(file_path)`` (POSIX-swapped)
    when the path isn't under PROJECT_ROOT — defensive, same as before.
    """
    try:
        rel = file_path.relative_to(PROJECT_ROOT)
    except ValueError:
        rel = file_path
    return to_posix_rel(rel)


def _relative_file_path(file_path: Path) -> str:
    """Canonical (POSIX) project-relative file_path — see
    :func:`_canonical_file_path`. Kept as the named entry point the
    archived-node cleanup and shared-scope migration already call."""
    return _canonical_file_path(file_path)


def _file_path_filter(canonical: str):
    """NARROWING read filter for *canonical*'s ``file_path`` rows — BOTH
    spellings when a legacy backslash variant exists.

    v0.2.92 WP-B1 transition rule (state-keyed, not version-keyed): rows
    written by a pre-canonical Windows sync carry ``knowledge\\concepts\\
    foo.md``; the filter asks for both spellings so the upsert's delete
    reaches them instead of leaving a duplicate set behind.

    v0.2.101 B3 — TRUTH REPAIR: this docstring used to call the filter an
    "OR of two EXACT ``.equal()`` predicates". It is not exact.
    ``file_path`` is ``TEXT`` with Weaviate's default ``word`` tokenization,
    so ``Equal`` matches every row whose token set CONTAINS the path's tokens
    — ``knowledge/concepts/knowledge-graph.md`` also returns the rows of
    ``orchestrator-knowledge-graph.md`` and ``orchestrator-code-graph.md``.
    Every caller deleted that whole set, wiping active siblings. So this is
    a candidate-selection filter ONLY: every reader passes it to
    ``_fetch_exact_path_rows``, which keeps the rows whose RAW ``file_path``
    names *canonical* (compared in Python) before anything is judged or
    deleted. Built by the one shared home
    (``vco_lib.weaviate_exact_match.path_narrowing_filter``) that the MCP
    ``store_knowledge_node`` also uses; the module-level ``Filter`` is
    passed in so tests can swap it for an in-memory fake.
    """
    return _path_narrowing_filter(Filter, canonical)


def _shared_class_exists(server: WeaviateMCPServer) -> bool:
    """True unless Weaviate answers that the shared class is absent. A failed
    probe returns True so the delete runs and reports its own error — an
    unreadable state is never reported as "nothing there"."""
    try:
        return bool(server.client.collections.exists(SHARED_COLLECTION_NAME))
    except Exception:  # noqa: BLE001
        return True


def _delete_node_by_file_path(
    server: WeaviateMCPServer,
    file_path_value: str,
    on_error: "Optional[Callable[[Exception], None]]" = None,
    *,
    only_content_hash: "Optional[str]" = None,
    on_kept: "Optional[Callable[[int], None]]" = None,
    collection: "Optional[str]" = None,
    only_content_hashes: "Optional[Set[str]]" = None,
) -> int:
    """Remove all Weaviate entries (incl. chunks) for a specific file_path.

    v0.2.70 FIX #1 (silent batch data loss): the archived-node cleanup
    previously deleted by ``title``. During a ``--all`` run, an archived node
    sharing its ``title`` with a DIFFERENT active node would delete the active
    node's rows too — so the active node silently vanished while ``sync_node``
    still returned True (counted as a success). ``file_path`` is unique per
    node, so scoping the cleanup to it removes only the archived file's own
    rows and never collides with an active sibling.

    Returns the number of objects deleted. Silent (returns 0) when the
    collection is missing or the connection is down — sync must not block
    on best-effort cleanup.

    v0.2.101 B3: "unique per node" holds only for an EXACT match. The
    tokenized ``file_path`` filter also returns token-superset siblings
    (archiving ``concepts/knowledge-graph.md`` used to delete the rows of the
    active ``concepts/orchestrator-knowledge-graph.md``), so the rows are
    confirmed in Python by ``_fetch_exact_path_rows`` before any delete.
    Callers: the two archived-node branches of ``sync_node``, the project →
    shared migration delete (``_finish_shared_scope_write``), the
    v0.2.101 archived-removal routing and the v0.2.103 ``--prune-missing``
    removal of a vanished node (:func:`_prune_missing_node`) — all go
    through this function.

    ``on_error`` (v0.2.103 R30 M3) receives the swallowed exception, so a
    caller that must REPORT a failed removal (the prune leg) can; the
    return value stays 0 either way (soft-fail contract unchanged).

    ``only_content_hash`` (v0.2.103 R33 N1) narrows the delete further to
    the exact-path rows whose stored ``content_hash`` equals it (the
    shared-collection prune: a sibling project's row at the same path with
    other content survives); ``on_kept`` then receives how many exact-path
    rows were left because their hash differs.

    ``collection`` (v0.2.103 FINAL3 L-2) names the collection to delete
    from — ``None`` (every pre-L-2 caller) means ``COLLECTION_NAME``. The
    prune's shared arm passes ``SHARED_COLLECTION_NAME``; no other caller
    changes.

    ``only_content_hashes`` (v0.2.111 round 2) is the same narrowing with a
    SET of accepted hashes (an archived ``scope: shared`` node's rows: its
    archived text or the text before the archiving status line); combined
    with ``only_content_hash`` the two are united. An empty set deletes
    nothing.
    """
    allowed: "Optional[Set[str]]" = None
    if only_content_hash is not None or only_content_hashes is not None:
        allowed = set(only_content_hashes or ())
        if only_content_hash is not None:
            allowed.add(only_content_hash)
    try:
        coll = server.client.collections.get(collection or COLLECTION_NAME)
        existing = _fetch_exact_path_rows(
            coll,
            _file_path_filter(file_path_value),
            file_path_value,
            return_properties=(["file_path"] if allowed is None
                               else ["file_path", "content_hash"]),
        )
        n = 0
        kept = 0
        for obj in existing:
            if (allowed is not None
                    and (obj.properties or {}).get("content_hash")
                    not in allowed):
                kept += 1
                continue
            coll.data.delete_by_id(obj.uuid)
            n += 1
        if on_kept is not None:
            on_kept(kept)
        return n
    except Exception as exc:
        if on_error is not None:
            on_error(exc)
        return 0


def _prune_missing_node(server: WeaviateMCPServer, file_path: Path) -> "SyncOutcome":
    """Remove the Weaviate rows of a ``knowledge/`` node whose file is gone
    (``--prune-missing``, v0.2.103 R30 M3 / R33 N1).

    Deletes through :func:`_delete_node_by_file_path` (exact file_path, the
    one delete home). When the KG collection IS the shared one
    (``collection_repair.is_shared_identity_collection`` — the predicate
    every prune caller uses; true on the orchestrator root) a sibling
    project's ``scope: shared`` row can carry the same relative file_path,
    so the delete is scoped to rows whose stored ``content_hash`` equals the
    target's ``--prune-hash`` (the bytes the post-commit KG reviewer wrote
    and reverted); a sibling row survives unless byte-identical (minus
    ``updated:``). With no hash for the target there, nothing is deleted.
    On a non-shared collection every exact-path row goes (the hash is not
    needed: nothing else writes there).

    v0.2.103 FINAL3 L-2: a NON-root project's edit-time sync routes a
    ``scope: shared`` node to ``SHARED_COLLECTION_NAME`` (the v0.2.89 scope
    routing), so the reverted write's rows can sit in the SHARED collection
    while the project arm above finds nothing. When a distinct shared
    collection is configured, its exact-path rows carrying the
    ``--prune-hash`` are deleted too — hash-scoped ALWAYS there (the same
    sibling risk: a same-path row survives unless byte-identical; no hash →
    no shared delete, reported) — and the shared arm is SKIPPED with a
    reason when shared writes are disabled for this project
    (``SHARED_KG_WRITE_DISABLED``: this sync then never embeds into the
    shared collection, so no row of it can exist).

    Every arm prints ONE ``vco_lib.kg_prune_result`` line so the caller
    logs what actually happened, never an assumed removal — with a
    per-collection breakdown when the shared arm ran. A failed removal
    (Weaviate unreachable) is a FAILED outcome with the error named.
    """
    fp_value = _relative_file_path(file_path)
    try:
        from vco_lib import kg_prune_result as _pr
    except ImportError as e:
        print(f"❌ {fp_value}: missing node not removed: vco_lib import "
              f"failed ({e}) — broken install?", file=sys.stderr)
        return SyncOutcome(OUTCOME_FAILED, fp_value,
                           "missing node not removed (vco_lib import failed)")
    try:
        from vco_lib.collection_repair import is_shared_identity_collection
    except ImportError as e:
        print(f"❌ {fp_value}: missing node not removed: vco_lib import "
              f"failed ({e}) — broken install?", file=sys.stderr)
        print(_pr.format_line(fp_value, _pr.STATUS_FAILED,
                              reason=f"vco_lib import failed ({e})"))
        return SyncOutcome(OUTCOME_FAILED, fp_value,
                           "missing node not removed (vco_lib import failed)")
    is_root = is_shared_identity_collection(
        COLLECTION_NAME, SHARED_COLLECTION_NAME, PROJECT_ROOT,
    )
    expect_hash: "Optional[str]" = None
    if is_root:
        expect_hash = _PRUNE_HASHES.get(fp_value)
        if expect_hash is None:
            reason = (f"'{COLLECTION_NAME}' is the shared collection and no "
                      "--prune-hash names this path (a sibling project's "
                      "shared row may carry the same path)")
            print(f"ℹ️  {fp_value}: file is gone; its rows are kept — {reason}")
            print(_pr.format_line(fp_value, _pr.STATUS_SKIPPED, reason=reason))
            return SyncOutcome(OUTCOME_EXCLUDED_SKIPPED, fp_value,
                               "missing node: shared collection, rows kept")
    errors: List[Exception] = []
    kept_box: List[int] = []
    removed = _delete_node_by_file_path(
        server, fp_value, on_error=errors.append,
        only_content_hash=expect_hash, on_kept=kept_box.append,
    )
    kept = kept_box[0] if kept_box else 0
    if errors:
        print(f"❌ {fp_value}: file is gone but its Weaviate rows could not be "
              f"removed: {errors[0]}")
    else:
        scope = ("" if expect_hash is None
                 else f" whose content_hash is {expect_hash[:12]}…"
                      f" ({kept} row(s) with other content kept)")
        print(f"🗑  {fp_value}: file is gone — removed {removed} Weaviate "
              f"row(s){scope} from '{COLLECTION_NAME}'")
    # FINAL3 L-2 — the shared arm (non-root, distinct shared collection):
    # a `scope: shared` reverted node's rows were embedded there by the
    # edit-time sync. Hash-scoped ALWAYS (a sibling project's same-path row
    # survives unless byte-identical); SHARED_KG_WRITE_DISABLED or a missing
    # hash skips it with a reason the result line carries.
    shared_recs: "Dict[str, dict]" = {}
    if not is_root and SHARED_COLLECTION_NAME and \
            SHARED_COLLECTION_NAME != COLLECTION_NAME:
        shared_hash = _PRUNE_HASHES.get(fp_value)
        if _resolve_shared_kg_write_disabled():
            reason = ("shared KG writes are disabled for this project "
                      "(SHARED_KG_WRITE_DISABLED), so this sync never "
                      "embedded the node there")
            print(f"ℹ️  {fp_value}: shared collection "
                  f"'{SHARED_COLLECTION_NAME}' not pruned — {reason}")
            shared_recs[SHARED_COLLECTION_NAME] = {
                "status": _pr.STATUS_SKIPPED, "deleted": 0, "kept": 0,
                "reason": reason}
        elif not _shared_class_exists(server):
            reason = (f"the shared class '{SHARED_COLLECTION_NAME}' does not "
                      "exist, so nothing was ever embedded there (R37 N-2)")
            print(f"ℹ️  {fp_value}: shared collection not pruned — {reason}")
            shared_recs[SHARED_COLLECTION_NAME] = {
                "status": _pr.STATUS_SKIPPED, "deleted": 0, "kept": 0,
                "reason": reason}
        elif shared_hash is None:
            reason = ("no --prune-hash names this path — only rows "
                      "byte-identical to the reverted node's bytes are "
                      "deleted from the shared collection (a sibling "
                      "project's row at the same path must survive)")
            print(f"ℹ️  {fp_value}: shared collection "
                  f"'{SHARED_COLLECTION_NAME}' not pruned — {reason}")
            shared_recs[SHARED_COLLECTION_NAME] = {
                "status": _pr.STATUS_SKIPPED, "deleted": 0, "kept": 0,
                "reason": reason}
        else:
            s_errors: List[Exception] = []
            s_kept_box: List[int] = []
            s_removed = _delete_node_by_file_path(
                server, fp_value, on_error=s_errors.append,
                only_content_hash=shared_hash, on_kept=s_kept_box.append,
                collection=SHARED_COLLECTION_NAME)
            s_kept = s_kept_box[0] if s_kept_box else 0
            if s_errors:
                print(f"❌ {fp_value}: shared collection "
                      f"'{SHARED_COLLECTION_NAME}' rows could not be "
                      f"removed: {s_errors[0]}")
                shared_recs[SHARED_COLLECTION_NAME] = {
                    "status": _pr.STATUS_FAILED, "deleted": s_removed,
                    "kept": s_kept, "reason": str(s_errors[0])}
            else:
                print(f"🗑  {fp_value}: file is gone — removed {s_removed} "
                      f"Weaviate row(s) whose content_hash is "
                      f"{shared_hash[:12]}… ({s_kept} row(s) with other "
                      f"content kept) from '{SHARED_COLLECTION_NAME}'")
                shared_recs[SHARED_COLLECTION_NAME] = {
                    "status": (_pr.STATUS_DELETED if s_removed
                               else _pr.STATUS_NOTHING_MATCHED),
                    "deleted": s_removed, "kept": s_kept, "reason": ""}
    if not shared_recs:
        # single-collection prune (root or no distinct shared collection):
        # the exact pre-L-2 record and outcome
        if errors:
            print(_pr.format_line(fp_value, _pr.STATUS_FAILED,
                                  reason=str(errors[0])))
            return SyncOutcome(OUTCOME_FAILED, fp_value,
                               f"missing node: row removal failed "
                               f"({errors[0]})")
        print(_pr.format_line(
            fp_value,
            _pr.STATUS_DELETED if removed else _pr.STATUS_NOTHING_MATCHED,
            deleted=removed, kept=kept))
        return SyncOutcome(OUTCOME_EXCLUDED_SKIPPED, fp_value,
                           f"missing node: removed {removed} row(s)")
    # shared arm ran: one aggregated record with the per-collection
    # breakdown, so the guard's log names each collection and its counts
    colls: "Dict[str, dict]" = {COLLECTION_NAME: {
        "status": (_pr.STATUS_FAILED if errors else
                   _pr.STATUS_DELETED if removed
                   else _pr.STATUS_NOTHING_MATCHED),
        "deleted": removed, "kept": kept,
        "reason": (str(errors[0]) if errors else "")}}
    colls.update(shared_recs)
    total_deleted = removed + sum(
        r["deleted"] for r in shared_recs.values())
    total_kept = kept + sum(r["kept"] for r in shared_recs.values())
    failed = [r for r in colls.values() if r["status"] == _pr.STATUS_FAILED]
    skipped = [(n, r) for n, r in colls.items()
               if r["status"] == _pr.STATUS_SKIPPED]
    if failed:
        status = _pr.STATUS_FAILED
        reason = "; ".join(r["reason"] for r in failed if r["reason"])
    elif total_deleted:
        status = _pr.STATUS_DELETED
        reason = ""
    elif skipped:
        status = _pr.STATUS_SKIPPED
        reason = "; ".join(f"'{n}': {r['reason']}" for n, r in skipped
                           if r["reason"])
    else:
        status = _pr.STATUS_NOTHING_MATCHED
        reason = ""
    print(_pr.format_line(fp_value, status, deleted=total_deleted,
                          kept=total_kept, reason=reason,
                          collections=colls))
    if failed:
        return SyncOutcome(OUTCOME_FAILED, fp_value,
                           f"missing node: row removal failed ({reason})")
    return SyncOutcome(OUTCOME_EXCLUDED_SKIPPED, fp_value,
                       f"missing node: removed {total_deleted} row(s)")


# ──────────────────────────────────────────────────────────────────────
# v0.2.89 BUG 6: `scope: shared` frontmatter routing (Windows field audit).
#
# Frontmatter contract (top-level key):
#     scope: shared    # valid: project (default) | shared; any other
#                      # value → warn + treat as project
#
# `sync_node` mirrors `store_knowledge_node`'s semantics (server.py):
#   * targets_shared = scope=="shared" AND SHARED_COLLECTION_NAME nonempty
#     AND SHARED_COLLECTION_NAME != COLLECTION_NAME (identity case — the
#     orchestrator root — routes to the project collection, no special-
#     casing and no migration delete).
#   * Write gate keyed on the REQUESTED scope, not the resolved name
#     (v0.2.44 fix-now-6): scope=="shared" + SHARED_KG_WRITE_DISABLED →
#     the node FAILS with an explicit error — NO silent reroute.
#   * Access-matrix gate composes on top for shared writes (fail-open with
#     a warning on resolver absence/crash, deny only on explicit verdicts).
#   * project → shared transition: after a successful shared write the
#     same-file_path rows are deleted from the PROJECT collection.
#   * shared → project transition (key removed): shared rows are NOT
#     auto-deleted — deleting from a cross-project store on the evidence
#     of a local frontmatter edit risks destroying a colliding sibling
#     project's rows (`file_path` is not project-qualified in the shared
#     store). A one-line notice names the leftover rows instead.
# ──────────────────────────────────────────────────────────────────────

#: Count of nodes routed to the shared collection this run (successful
#: writes + embed-skips). Surfaced in main()'s `--all` summary line.
_SHARED_ROUTED_COUNT = 0


def _node_scope(node_data: Dict) -> Tuple[str, str]:
    """Normalize the node's requested scope. Returns ``(scope, warning)``.

    Absent key → ``("project", "")`` — zero behavior change for every
    existing node. Invalid value → ``("project", <warning text>)`` so the
    caller can print the warning once per node.
    """
    raw = node_data.get("scope")
    if raw is None:
        return "project", ""
    val = str(raw).strip().lower()
    if val in ("project", "shared"):
        return val, ""
    return "project", (
        f"Invalid frontmatter scope: {raw!r} (valid: project | shared) — "
        f"treating as project"
    )


def _resolve_shared_kg_write_disabled() -> bool:
    """Resolve the shared-write gate from env, honouring the legacy alias.

    MUST match ``weaviate_mcp.server._resolve_shared_kg_write_disabled``
    (the store_knowledge_node gate) so the sync script and the MCP agree on
    whether a shared write is allowed. Precedence:

      1. SHARED_KG_WRITE_DISABLED (canonical) — wins if SET, even to a
         falsy spelling ("false"/"0"/"") so users can explicitly RE-ENABLE
         writes on a project that had the legacy opt-out.
      2. SHARED_KG_OPT_OUT (legacy alias) — read only when the canonical
         key is literally absent from the environment.
      3. False (default: writes allowed).

    Resolved at CALL time (not import) so a mid-session override is
    honoured — same rationale as the MCP's call-time resolution.
    """
    canonical = os.environ.get("SHARED_KG_WRITE_DISABLED")
    if canonical is not None:
        return canonical.strip().lower() in ("1", "true", "yes")
    legacy = os.environ.get("SHARED_KG_OPT_OUT")
    if legacy is not None:
        return legacy.strip().lower() in ("1", "true", "yes")
    return False


def _shared_write_matrix_allows(target_collection_name: str) -> Tuple[bool, str]:
    """Access-matrix gate for shared writes — parity with store_knowledge_node.

    Returns ``(allowed, note)``; *note* (possibly empty) is a caller-printed
    one-liner. Mirrors server.py's composition rules:

      * resolver module not installed (pre-v0.2.49 path) → allow silently;
        any OTHER ImportError re-raises (a real bug must stay visible — MF5).
      * VCT_PROJECT_ID unset → allow + visible note (the MCP's v0.2.49 SB1
        silent-allow default; the JSONL metric/deferral machinery is
        MCP-local, the sync script surfaces the skip inline instead).
      * resolver crash → allow + warning (fail-open, loud — MF6 parity).
      * explicit non-"write" verdict → deny.

    Project-scope writes never consult this gate (plan §3.3.4).
    """
    try:
        from vco_lib.access_resolver import check_access_level
    except ImportError as imp_err:
        if "access_resolver" not in str(imp_err):
            raise
        return True, ""  # pre-v0.2.49 install: no resolver, no gate
    project_id = os.environ.get("VCT_PROJECT_ID", "")
    if not project_id:
        return True, "access-matrix gate skipped (VCT_PROJECT_ID unset)"
    try:
        level = check_access_level(project_id, target_collection_name)
    except Exception as gate_exc:  # noqa: BLE001 — fail-open by contract
        return True, f"access-matrix gate crashed ({gate_exc}); failing open"
    if level != "write":
        return False, (
            f"access matrix denies writes to '{target_collection_name}' "
            f"(level={level})"
        )
    return True, ""


def _finish_shared_scope_write(server: "WeaviateMCPServer", fp_value: str) -> None:
    """Post-success bookkeeping for a shared-routed node.

    Counts the node for the summary line and performs the project → shared
    MIGRATION DELETE: same-``file_path`` rows are removed from the PROJECT
    collection so the node doesn't surface twice. Runs on BOTH success exits
    (full write AND embed-skip fast path) so leftover project rows from a
    partially-failed earlier migration still get cleaned. Never fires in the
    identity case (shared == kg ⇒ ``targets_shared`` is False ⇒ not called).
    ``_delete_node_by_file_path`` is soft-fail by design (returns 0 on any
    error) — a failed cleanup never fails the node.
    """
    global _SHARED_ROUTED_COUNT
    _SHARED_ROUTED_COUNT += 1
    removed = _delete_node_by_file_path(server, fp_value)
    if removed:
        print(
            f"   ↪ moved out of project collection (scope: shared): removed "
            f"{removed} row(s) from '{COLLECTION_NAME}'"
        )


def _remove_archived_shared_rows(server: "WeaviateMCPServer", fp_value: str,
                                 text: str) -> int:
    """An archived ``scope: shared`` node's rows leave the SHARED collection
    too (v0.2.111 round 2, owner ruling: archived documents disappear from
    Weaviate, shared-scope knowledge nodes included).

    Only rows PROVABLY this node's go: ``file_path`` is not
    project-qualified in the shared store, so a sibling project's
    ``scope: shared`` node can sit at the same path. A row is removed only
    when its ``content_hash`` is one of
    :func:`vco_lib.doc_row_reconcile.archived_node_hashes` (this node's
    archived text, that text with its archiving status line absent or set to
    any live status, or the text this project last committed at that path:
    :func:`vco_lib.doc_row_reconcile.committed_text`) — the exact-path rows
    here, and through
    :func:`vco_lib.doc_row_reconcile.remove_archived_move_rows` the rows it
    left under the path it had before it was moved into an archive folder
    (matched the same way, with the pre-move path's committed text). A node
    edited after its last commit and then archived with more edits matches
    none of these: its row stays and is named.
    Anything kept is named by :func:`_notice_leftover_shared_rows`.

    Not run when there is no distinct shared collection (on the orchestrator
    root the one class is cleaned by the archived-node branch itself, its
    move cleanup hash-scoped), when shared writes are disabled for this
    project (this sync never embedded there; the notice names any row), or
    when the shared class does not exist. Returns the rows removed;
    soft-fail."""
    if not SHARED_COLLECTION_NAME or SHARED_COLLECTION_NAME == COLLECTION_NAME:
        return 0
    if _resolve_shared_kg_write_disabled():
        print(f"  ↳ shared collection '{SHARED_COLLECTION_NAME}' not cleaned for "
              f"'{fp_value}': shared KG writes are disabled for this project")
        _notice_leftover_shared_rows(server, fp_value)
        return 0
    if not _shared_class_exists(server):
        return 0
    # The archived text and its pre-archive variants, plus (round 3,
    # A2-L1) the text this project last COMMITTED at this path: a node
    # archived and edited in the same change still matches its own rows.
    hashes = _doc_rows.archived_node_hashes(
        text, prior_texts=[_doc_rows.committed_text(PROJECT_ROOT, fp_value)])
    errors: List[Exception] = []
    removed = _delete_node_by_file_path(
        server, fp_value, on_error=errors.append,
        only_content_hashes=hashes, collection=SHARED_COLLECTION_NAME)
    if errors:
        print(f"  ↳ shared rows of '{fp_value}' could not be removed: {errors[0]}")
    try:
        coll = server.client.collections.get(SHARED_COLLECTION_NAME)
        moved = _doc_rows.remove_archived_move_rows(
            coll, PROJECT_ROOT, [fp_value], require_hashes=hashes,
            prior_text=lambda rel: _doc_rows.committed_text(PROJECT_ROOT, rel))
        removed += moved.deleted
    except Exception as e:  # noqa: BLE001 — best-effort cleanup
        print(f"  ↳ shared moved-into-archive cleanup skipped: {e}")
    if removed:
        print(f"  ↳ Removed {removed} row(s) of the archived shared node "
              f"'{fp_value}' from '{SHARED_COLLECTION_NAME}'")
    _notice_leftover_shared_rows(server, fp_value)
    return removed


def _notice_leftover_shared_rows(server: "WeaviateMCPServer", fp_value: str) -> None:
    """Leftover-shared-rows notice (NO delete — conservative gate).

    Probe the shared collection for rows with the same ``file_path``. If
    any exist, print a one-line notice: they may be leftovers from a
    removed ``scope: shared`` key — or a colliding sibling project's
    legitimate shared rows (``file_path`` is not project-qualified in the
    shared store), which is exactly why they are NEVER auto-deleted here.
    Soft-fail: any probe error is silent.

    Called on the full-write PROJECT-routed path (removing a
    ``scope: shared`` key changes the content signature, so the first
    post-flip sync always takes the full-write path and the notice fires
    exactly when it matters; subsequent unchanged syncs hit the embed-skip
    fast path and stay quiet) AND on the archived-node skip path when the
    node declares ``scope: shared`` (wave-2 review F8 — archiving a shared
    node never auto-deletes its shared rows; this makes the persistence
    visible instead of silent).
    """
    if not SHARED_COLLECTION_NAME or SHARED_COLLECTION_NAME == COLLECTION_NAME:
        return
    try:
        coll = server.client.collections.get(SHARED_COLLECTION_NAME)
        # v0.2.101 B3: count only rows that name THIS file_path exactly —
        # the tokenized filter alone would also count siblings' rows.
        existing = _fetch_exact_path_rows(
            coll,
            _file_path_filter(fp_value),
            fp_value,
            return_properties=["file_path"],
        )
        n = len(existing)
        if n:
            print(
                f"   ℹ️  {n} row(s) for '{fp_value}' remain in shared "
                f"collection '{SHARED_COLLECTION_NAME}' — not auto-deleted "
                f"(a sibling project may own them; and if this file_path "
                f"collides with a curated path, the shared rows may be the "
                f"ROOT's canonical curated node). If this node was "
                f"previously `scope: shared`, verify the shared rows' "
                f"title/content actually match this node before any manual "
                f"delete (e.g. delete-by-file_path via the launcher's "
                f"Weaviate panel)."
            )
    except Exception:
        pass


def _is_archived_node(file_path: Path, frontmatter: dict | None = None) -> tuple[bool, str]:
    """Decide whether a node should be excluded from Weaviate sync.

    Returns (is_archived, reason). A node is archived if either:
      - its filesystem path contains an `archive/` segment (knowledge/archive/...
        or any docs subtree), including the dot/underscore-prefixed
        conventions `.archive/` and `_archive/`, OR
      - its frontmatter `status` is `"archived"`, `"deprecated"`, or
        `"superseded"`.

    `superseded` was added 2026-05-22: nodes marked `status: superseded` (in
    favour of a canonical replacement) were silently still being synced to
    Weaviate because this check only recognised `archived|deprecated`. The
    cleanup pass that day discovered three such nodes still appearing in MCP
    results: `weaviate-usage-patterns`, `VLM_Prompt_Engineering_Best_Practices_2026`,
    `WD14_Tag_Rotation_Strategy`. Authors who write `status: superseded` mean
    "should disappear from KG queries"; honour that.

    v0.2.70 FIX #5: the path leg previously matched only the exact segment
    ``"archive"``. The widely-used dot/underscore variants ``.archive`` and
    ``_archive`` (Obsidian's hidden-folder convention; common ``_archive/``
    layouts) slipped through and got indexed. We now match those three exact
    segment forms. We deliberately do NOT do a substring match — that would
    wrongly skip legitimate dirs like ``architecture/`` or ``archived-specs/``.

    Archived nodes are kept on disk (so future-anyone can grep / read history)
    but skipped on Weaviate sync — they shouldn't return from KG queries.
    The `_stale_filter()` at query time provides a second layer (in case an
    archived node slips through with a real `valid_until` in the past), but
    upstream skipping is the cleaner default: it keeps the index lean and
    avoids paying embedding cost for content that won't surface.
    """
    # v0.2.101 (item 3): ONE predicate, shared with the seed's change check.
    # The rule (path segments / frontmatter status) lives in
    # `vco_lib.kg_node_status`; this name stays so the skip/delete call-sites
    # and their tests are untouched.
    return _is_archived_node_shared(file_path, frontmatter)


# NEW-11 (2026-05-28): normalize typed_links to list-of-objects before any
# Weaviate insert.  Pre-canonicalization writers emitted list-of-strings in
# "relation::target" form; Weaviate's gRPC serializer cannot pack
# []interface{} and raises "creating primitive value for typed_links: proto:
# invalid type: []interface {}" which crashes the whole iterator.
#
# Canonical shape: [{"relation_type": str, "target_title": str}, ...]
#
# Three cases handled:
#   • list-of-objects with correct keys  → returned unchanged
#   • list-of-strings ("rel::target")    → parsed and converted
#   • anything else (single str, None…)  → warning logged, field dropped
def _normalize_typed_links(typed_links: object, context: str = "") -> list:
    """Return typed_links in the canonical list-of-objects shape.

    Args:
        typed_links: raw value from node_data (any type coming from disk).
        context: description of the node being written (for warning messages).

    Returns:
        list of {"relation_type": str, "target_title": str} dicts (may be empty).
    """
    if not typed_links:
        # None, [], empty string — treat as empty; no warning needed
        return []

    if not isinstance(typed_links, list):
        print(
            f"   ⚠ typed_links: unexpected type {type(typed_links).__name__!r} "
            f"for {context!r} — dropping field to avoid gRPC crash"
        )
        return []

    normalized: list = []
    for item in typed_links:
        if isinstance(item, dict):
            # Canonical shape — validate required keys are present
            if "relation_type" in item and "target_title" in item:
                normalized.append(item)
            else:
                print(
                    f"   ⚠ typed_links item missing required keys {list(item.keys())!r} "
                    f"for {context!r} — skipping item"
                )
        elif isinstance(item, str):
            # Legacy "relation::target" string form — parse and convert
            if "::" in item:
                relation, _, target = item.partition("::")
                normalized.append({"relation_type": relation.strip(), "target_title": target.strip()})
            else:
                # Plain string with no separator — treat as relatedTo
                print(
                    f"   ⚠ typed_links string {item!r} has no '::' separator "
                    f"for {context!r} — storing as relatedTo"
                )
                normalized.append({"relation_type": "relatedTo", "target_title": item.strip()})
        else:
            print(
                f"   ⚠ typed_links item type {type(item).__name__!r} unexpected "
                f"for {context!r} — skipping item"
            )
    return normalized


def _embed_node_rows(
    server: "WeaviateMCPServer",
    plan_texts: "Sequence[str]",
    collection_name: str,
) -> "List[Tuple[str, Any, Mapping[str, List[float]], Any]]":
    """Embed a node's (or doc's) plan chunks into ROWS — the ONE row embed both
    writers here use (`sync_node`, `sync_doc`).

    Returns ``[(row_text, vector_arg, slots_map, truncated_slots), ...]``.
    v0.2.106 split on refusal: through ``vco_lib.embed_split.embed_rows``, so a
    chunk ANY model of the row refuses whole (the active one, an enabled
    secondary, the carry of a model fill) comes back as several rows, each
    embedded whole by every model (the same driver the MCP `store_knowledge_node` and the
    shipped-sidecar builder use). Every row is embedded before this returns,
    which is what lets the callers delete the old rows only afterwards. A
    piece still refused at the split floor raises
    ``UnsplittableTextError`` — the node fails, its old rows stay.
    """
    plan_total = len(plan_texts)
    embedded = [0]

    def _one(text: str):
        out = _build_vector_arg(server, text, collection_name)
        embedded[0] += 1
        # Heartbeat per EMBEDDED row: the embeds are the slow part, and the
        # launcher's stall watchdog re-arms on every line.
        if plan_total > 1 or embedded[0] > 1:
            print(
                f"   ✓ Embedded chunk {embedded[0]} ({len(text)} chars)",
                flush=True,
            )
            _heartbeat_note_chunk()
        return out

    rows = _embed_rows(list(plan_texts), _one)
    if len(rows) > plan_total:
        refused = len({r.source_index for r in rows if r.piece_count > 1})
        print(
            f"   ✂️  The embedding model refused {refused} chunk(s) whole; "
            f"stored as {len(rows)} rows instead of {plan_total} "
            "(nothing cut off)",
            flush=True,
        )
    return [(r.text, *r.payload) for r in rows]


def sync_node(server: WeaviateMCPServer, file_path: Path) -> "SyncOutcome":
    """
    Sync a single knowledge node to Weaviate (with chunking support)

    Args:
        server: Weaviate MCP server instance
        file_path: Path to markdown file

    Returns:
        SyncOutcome — truthy (bool(outcome) is True) when the file did not
        FAIL; see the v0.2.92 WP-B1 block above `sync_doc` for why the
        plain-bool return became a categorized outcome.
    """
    start_time = time.time()
    chunks_created = 0
    error_msg = None

    try:
        if not file_path.exists():
            if _PRUNE_MISSING:
                outcome = _prune_missing_node(server, file_path)
                if not outcome:
                    error_msg = outcome.reason
                return outcome
            print(f"❌ File not found: {file_path}")
            error_msg = "File not found"
            return SyncOutcome(
                OUTCOME_FAILED, _relative_file_path(file_path), "file not found"
            )

        # Skip archived nodes — see _is_archived_node docstring. Do this
        # BEFORE the timestamp-update side effect so editing an archived
        # node doesn't bump its `updated:` field for no reason.
        archived, reason = _is_archived_node(file_path)
        if archived:
            print(f"⊘ Skipping archived node: {reason}")
            # If it was previously synced (archived after sync), drop it
            # from Weaviate so stale content stops surfacing.
            # v0.2.70 FIX #1: delete by file_path (unique per node), NOT by
            # title — a title-scoped delete here silently removed any active
            # sibling sharing this archived node's title during a --all run.
            try:
                fp_value = _relative_file_path(file_path)
                removed = _delete_node_by_file_path(server, fp_value)
                if removed:
                    print(f"  ↳ Removed {removed} prior Weaviate entry(ies) for '{fp_value}'")
            except Exception as e:
                print(f"  ↳ Could not remove prior Weaviate entry: {e}")
            # v0.2.111: and the rows it left under the path it had BEFORE it
            # was moved into the archive folder (they used to linger until a
            # confirmation-gated sweep). Only an explained move is judged.
            _archived_kg_move_cleanup(server, file_path)
            # v0.2.111 round 2 (owner ruling): an archived `scope: shared`
            # node's SHARED rows leave too — only the rows provably its own
            # (`_remove_archived_shared_rows`: content-hash match; a sibling
            # project's same-path row stays, and is named). Frontmatter isn't
            # parsed on this path — sniff the scope key; soft-fail.
            try:
                _archived_text = file_path.read_text(encoding="utf-8")
                fm, _fm_body = parse_frontmatter(_archived_text)
                if _node_scope(fm or {})[0] == "shared":
                    _remove_archived_shared_rows(
                        server, _relative_file_path(file_path), _archived_text)
            except Exception as e:  # noqa: BLE001 — never fails the node
                print(f"  ↳ shared rows of the archived node not checked: {e}")
            return SyncOutcome(
                OUTCOME_ARCHIVED_SKIPPED,
                _relative_file_path(file_path),
                f"archived node: {reason}",
            )  # not a sync failure — intentional skip (now counted as
            # "skipped", never "succeeded" — v0.2.92 WP-B1 / D12)

        # Read, auto-update `updated:` timestamp, write back, then parse
        content = file_path.read_text(encoding='utf-8')

        # v0.2.101 nit 3 (GLM wave-2 review): refuse an INVALID frontmatter
        # `type:` BEFORE the timestamp write below — a node that can never
        # sync must not get its `updated:` bumped by the run that refuses it
        # (no file side effect at all for a refused node).
        _precheck_failure = _invalid_type_precheck(
            content, file_path, _relative_file_path(file_path)
        )
        if _precheck_failure is not None:
            # NOT dead: consumed by the finally-block ToolUsageLogger row.
            error_msg = _precheck_failure.reason
            return _precheck_failure

        content = _update_frontmatter_timestamp(file_path, content)
        node_data = parse_markdown_node(content, file_path)

        # Defence in depth: in case the path-based check missed a frontmatter-only
        # archive marker (e.g. status: archived but path doesn't contain 'archive/'),
        # check again after parsing. Same skip + delete behaviour.
        archived2, reason2 = _is_archived_node(file_path, frontmatter=node_data)
        if archived2:
            print(f"⊘ Skipping (frontmatter): {reason2}")
            # v0.2.70 FIX #1: delete by file_path (the stored dedup key), NOT
            # by title — see the path-based archive branch above for the
            # cross-node title-collision data-loss this prevents. node_data
            # carries the canonical relative file_path already.
            try:
                fp_value = node_data.get("file_path") or _relative_file_path(file_path)
                removed = _delete_node_by_file_path(server, fp_value)
                if removed:
                    print(f"  ↳ Removed {removed} prior Weaviate entry(ies) for '{fp_value}'")
            except Exception as e:
                print(f"  ↳ Could not remove prior Weaviate entry: {e}")
            _archived_kg_move_cleanup(server, file_path)
            # v0.2.111 round 2: same shared-rows removal as the path-based
            # archive branch above (hash-matched rows only).
            try:
                if _node_scope(node_data)[0] == "shared":
                    _remove_archived_shared_rows(
                        server,
                        node_data.get("file_path")
                        or _relative_file_path(file_path),
                        content,
                    )
            except Exception as e:  # noqa: BLE001 — never fails the node
                print(f"  ↳ shared rows of the archived node not checked: {e}")
            return SyncOutcome(
                OUTCOME_FRONTMATTER_SKIPPED,
                node_data.get("file_path") or _relative_file_path(file_path),
                f"archived node (frontmatter): {reason2}",
            )

        # ── v0.2.89 BUG 6: per-node target selection (`scope:` frontmatter).
        # See the routing-contract comment block above `_node_scope`.
        requested_scope, scope_warning = _node_scope(node_data)
        if scope_warning:
            print(f"⚠️  {scope_warning}")
        targets_shared = (
            requested_scope == "shared"
            and bool(SHARED_COLLECTION_NAME)
            and SHARED_COLLECTION_NAME != COLLECTION_NAME
        )
        # Write gate — keyed on the REQUESTED scope, not the resolved name
        # (v0.2.44 fix-now-6 semantics, mirrored from store_knowledge_node):
        # after the orchestrator-root rebind (KG == SHARED) a name-equality
        # predicate would never fire; the gate's intent is "block cross-
        # project shared writes", which is scope=='shared' regardless of the
        # physical collection. Refuse LOUDLY — no silent reroute to the
        # project collection (the node's declared destination was refused).
        if (
            requested_scope == "shared"
            and SHARED_COLLECTION_NAME
            and _resolve_shared_kg_write_disabled()
        ):
            # NOT dead: consumed by the finally-block ToolUsageLogger row
            # (success=error_msg is None, error=error_msg) — removing it
            # would log this refused write as success=True.
            error_msg = "shared KG writes disabled (SHARED_KG_WRITE_DISABLED)"
            print(
                f"❌ {_relative_file_path(file_path)}: scope: shared refused — "
                "shared KG writes are disabled for "
                "this project (SHARED_KG_WRITE_DISABLED). Either set "
                "SHARED_KG_WRITE_DISABLED=false to enable shared writes, or "
                "drop the `scope: shared` frontmatter key to keep the node "
                "project-scoped. Not rerouting to the project collection."
            )
            return SyncOutcome(
                OUTCOME_FAILED,
                _relative_file_path(file_path),
                "scope: shared refused — SHARED_KG_WRITE_DISABLED",
            )
        if targets_shared:
            matrix_allowed, matrix_note = _shared_write_matrix_allows(
                SHARED_COLLECTION_NAME
            )
            if matrix_note:
                print(f"   ⚠️  {matrix_note}")
            if not matrix_allowed:
                # NOT dead: consumed by the finally-block ToolUsageLogger
                # row — see the write-gate branch above.
                error_msg = "access matrix denies shared write"
                print(
                    f"❌ {_relative_file_path(file_path)}: scope: shared refused — "
                    f"the launcher's access matrix "
                    f"denies this project write access to "
                    f"'{SHARED_COLLECTION_NAME}'. Grant write access in the "
                    f"launcher GUI, or drop the `scope: shared` key."
                )
                return SyncOutcome(
                    OUTCOME_FAILED,
                    _relative_file_path(file_path),
                    f"scope: shared refused — access matrix denies writes to "
                    f"'{SHARED_COLLECTION_NAME}'",
                )
        target_collection_name = (
            SHARED_COLLECTION_NAME if targets_shared else COLLECTION_NAME
        )
        if targets_shared:
            print(f"   ↪ scope: shared → routing to '{target_collection_name}'")

        # ── v0.2.101 P299-A3: node-type vocabulary gate ──────────────────
        # The ACT/FAIL decision (shared home: vco_lib.kg_vocabulary — the
        # MCP store path and the drift scanner apply the SAME rule): an
        # undeclared wellformed `type:` AUTO-EXTENDS knowledge/VOCABULARY.md
        # and syncs; an empty/malformed one FAILS loudly into this run's
        # not-synced summary. Runs BEFORE the warn-only validation below (an
        # auto-declared type no longer warns) and BEFORE any Weaviate
        # query/write for this node.
        _gate_failure = _apply_vocabulary_type_gate(
            node_data, _relative_file_path(file_path)
        )
        if _gate_failure is not None:
            # NOT dead: consumed by the finally-block ToolUsageLogger row
            # (success=error_msg is None) — the same contract the scope
            # refusals above follow.
            error_msg = _gate_failure.reason
            return _gate_failure

        # Validate against vocabulary (report warnings, don't block sync)
        validation_warnings = validate_node_against_vocabulary(node_data, file_path)
        if validation_warnings:
            print(f"⚠️  Vocabulary validation warnings ({len(validation_warnings)}):")
            for warning in validation_warnings[:3]:  # Show first 3
                print(f"   - {warning}")
            if len(validation_warnings) > 3:
                print(f"   ... and {len(validation_warnings) - 3} more warnings")

        # v0.2.102 OD-1 (owner, 2026-10-07; re-confirmed 2026-10-13): the
        # stored `tags` are EXACTLY the node's frontmatter tags. The KG is not
        # hierarchical, so nothing propagates through typed links — the
        # pre-v0.2.102 link-based tag inference (and the interim W4-C
        # TAG_HIERARCHY-admitted variant) was removed with owner approval.
        # Rows inflated by older versions converge on the zero-embed metadata
        # repair (`_repair_stale_metadata`; `KG_METADATA_REPAIR_BUMPS` 0.2.102).

        print(f"🔄 Syncing node: {node_data['title']} ({node_data['node_type']})")
        print(f"   Tags: {', '.join(node_data['tags']) if node_data['tags'] else 'none'}")
        total_links = len(node_data['links']) + len(node_data['typed_links'])
        typed_count = len(node_data['typed_links'])
        print(f"   Links: {total_links} connections ({typed_count} typed)")

        # v0.2.17 (plan 0.2): compute content-hash for embed-skip.
        # Uses the same signature function as the file-write skip
        # (_content_signature_excluding_updated), so a file whose only
        # delta is the `updated:` timestamp hashes identically to its
        # pre-sync state — exactly what we want for the no-op fast
        # path on every install.py --update.
        current_content_hash = _content_signature_excluding_updated(content)

        # Delete old version (by file_path).
        # v0.2.89 BUG 6: EVERY downstream step (existing-object query,
        # embed-skip fast path, delete-and-reinsert, chunked path) operates
        # on the SELECTED collection — the fast path in particular MUST
        # query the TARGET collection, or the skip check would silently
        # read the wrong store.
        collection = server.client.collections.get(target_collection_name)

        # v0.2.95 WP-5: the slot the running backend reads and writes.
        # Soft-fail to "" (gate disabled → pre-existing semantics) exactly
        # as `sync_doc` does: a wrapper that cannot name its slot must not
        # be read as "the slot is empty".
        try:
            _active_slot_for_gate = server.text_vector_slot
        except Exception:  # noqa: BLE001 — degenerate wrapper / double
            _active_slot_for_gate = ""

        # Query for existing nodes with same file_path — BOTH spellings
        # (v0.2.92 WP-B1 / D13): a legacy Windows-written row carries the
        # backslash variant; a POSIX-only filter would miss it, the delete
        # below would skip it, and the insert would duplicate it.
        #
        # v0.2.101 B3: `where_filter` is a NARROWING read only — `file_path`
        # is word-tokenized, so it also returns token-superset siblings
        # (`concepts/knowledge-graph.md` → `orchestrator-code-graph.md`'s
        # rows). Each rung below reads through `_fetch_exact_path_rows`, so
        # `existing_rows` holds THIS node's rows only: the embed-skip gate
        # judges them and the delete-and-re-embed removes them, nothing else.
        where_filter = _file_path_filter(node_data["file_path"])
        _canonical_fp = node_data["file_path"]
        # v0.2.95 WP-5: request VECTORS too, so the embed-skip gate below can
        # see whether the ACTIVE named-vector slot is actually populated.
        # Until now this fetch omitted `include_vector`, which is why a node
        # with a matching content_hash and an EMPTY active slot was skipped
        # forever (the state an aborted embedding-model change leaves).
        #
        # `_vectors_requested` records whether the ask SUCCEEDED. On the
        # fallback fetch every `obj.vector` is empty BY CONSTRUCTION, and the
        # gate must read that as "no information", never as "no vector
        # stored" — otherwise one client incompatibility re-embeds the whole
        # knowledge graph. A failure of the FALLBACK fetch still propagates
        # exactly as it did before this change.
        #
        # v0.2.95 metadata repair: the SAME fetch also carries the
        # repairable properties, so the repair costs no extra roundtrip.
        # They are asked for in their own ARM, not appended to the arms
        # below: Weaviate errors a read that names a property the class
        # does not declare, and a collection old enough to lack one of
        # these must keep exactly the behaviour it had before this release
        # — which is why a failure here retries the PRE-EXISTING ask
        # (vectors, base properties) before the pre-existing hash-only
        # fallback. `_metadata_props_available` records which arm answered:
        # on either fallback the repairable properties are absent BY
        # CONSTRUCTION, and the repair must read that as "no information".
        _base_return_props = [
            "file_path", "content_hash", "chunk_num", "total_chunks",
        ]
        # v0.2.96 WP-2(a) — OLD-SCHEMA TOLERANCE: trim, never skip (review
        # M-4; see the `_CHUNK_PROPS` block above for the full why). The
        # once-per-run probe narrows EVERY rung's ask below to the DECLARED
        # intersection — `file_path` + `content_hash` survive on every
        # field-verified stale class (register issue 2) — so the fetch
        # SUCCEEDS where the pre-fix ladder errored on all three rungs, and
        # the chunk-count gate those props feed is skipped: with no stored
        # counts there is nothing to match, and `0 == N` would otherwise
        # veto every skip and re-embed the whole class. The embed-skip fast
        # path below stays live on old-schema classes (the zero-re-embed
        # pin, field-verified load-bearing by the owner 2026-09-20).
        _chunk_count_gate_live = True
        _repairable_ask = list(REPAIRABLE_PROPERTIES)
        _declared_props = _collection_declared_props(
            collection, target_collection_name
        )
        if _declared_props is not None and not _CHUNK_PROPS <= _declared_props:
            _base_return_props = [
                p for p in _base_return_props if p in _declared_props
            ]
            _repairable_ask = [
                p for p in _repairable_ask if p in _declared_props
            ]
            _chunk_count_gate_live = False
            _warn_old_schema_trimmed_once(
                target_collection_name, _CHUNK_PROPS - _declared_props
            )
        _base_return_props += _truncation_record_ask(_declared_props)
        _base_return_props += _access_ask(_declared_props)
        _vectors_requested = True
        _metadata_props_available = True
        try:
            existing_rows = _fetch_exact_path_rows(
                collection, where_filter, _canonical_fp,
                return_properties=_base_return_props + _repairable_ask,
                include_vector=True,
            )
        except Exception as _meta_fetch_err:  # noqa: BLE001 — older client / legacy schema
            _metadata_props_available = False
            try:
                existing_rows = _fetch_exact_path_rows(
                    collection, where_filter, _canonical_fp,
                    return_properties=_base_return_props,
                    include_vector=True,
                )
            except Exception as _vec_fetch_err:  # noqa: BLE001 — older/mocked client
                print(f"   (fetch_objects(include_vector=True) failed: "
                      f"{_vec_fetch_err}; falling back to hash-only check)")
                _vectors_requested = False
                existing_rows = _fetch_exact_path_rows(
                    collection, where_filter, _canonical_fp,
                    return_properties=_base_return_props,
                )

        # v0.2.17 (plan 0.2): EMBED-SKIP fast path. If every existing
        # object for this file_path has content_hash matching the
        # current source hash AND the count of objects matches what
        # we'd reproduce (single-chunk → 1, multi-chunk → N), skip
        # the delete-and-re-embed pipeline entirely. Saves hundreds
        # of Ollama embed calls + Weaviate roundtrips per re-sync
        # pass when content is unchanged.
        #
        # Conservative gating (Reviewer A finding E2 + original
        # design): skip ONLY when ALL existing objects' content_hash
        # matches AND at least one is non-empty AND the count of
        # existing objects matches the `total_chunks` recorded on
        # each (so a previous crash mid-chunk-write — leaving e.g.
        # 3/4 chunks with the new hash — does NOT cause a permanent
        # skip with missing chunk 4). If anything looks off, fall
        # through to the delete-and-re-embed path. Soft-fail: any
        # exception here also falls through.
        try:
            existing_hashes: List[str] = []
            existing_total_chunks: List[int] = []
            existing_file_paths: List[str] = []
            for obj in existing_rows:
                props = obj.properties or {}
                existing_hashes.append(props.get("content_hash", "") or "")
                # total_chunks may be int OR (legacy) missing/None.
                # Treat missing as 0 → forces fall-through.
                tc = props.get("total_chunks", 0)
                try:
                    existing_total_chunks.append(int(tc) if tc is not None else 0)
                except (TypeError, ValueError):
                    existing_total_chunks.append(0)
                existing_file_paths.append(props.get("file_path", "") or "")

            if _chunk_count_gate_live:
                chunk_count_ok = (
                    len(existing_total_chunks) > 0
                    and all(
                        tc == len(existing_total_chunks)
                        for tc in existing_total_chunks
                    )
                )
            else:
                # v0.2.96 WP-2(a): this class declares no chunk props, so
                # the count-match gate has no data to judge on — skip the
                # GATE, never the lookup (review M-4). The hash, shape and
                # vector-slot gates still apply.
                chunk_count_ok = True
            # v0.2.92 WP-B1 (D13): the skip may only fire when no found
            # row reports a NON-canonical (legacy backslash) spelling — a
            # legacy-shaped row reached through the dual-shape filter must
            # NOT be preserved by the fast path; it falls through to
            # delete-and-rewrite so the row shape itself heals.
            # v0.2.101 B3: every row here was CONFIRMED to name this node
            # (exact-path reader), so a row that reports no file_path never
            # reaches this gate any more; the only non-canonical value left
            # is a legacy separator spelling of this same path.
            shapes_canonical = all(
                fp == node_data["file_path"] for fp in existing_file_paths
            )
            # v0.2.92 chunk-plan transition repair: a revision crossing is
            # pending when the deferral ledger carries
            # `chunker_preset_overhaul_pending`. In that state a
            # self-consistent row set is NOT sufficient to skip — compare
            # the stored plan against what the CURRENT chunker produces for
            # this content. Unchanged plan → still skip (the overwhelming
            # majority); changed plan → fall through to delete-and-re-embed
            # so this entry re-chunks. No crossing pending → exactly the
            # pre-v0.2.92 semantics (no plan CPU paid).
            _hashes_and_shape_ok = (
                len(existing_hashes) > 0
                and all(h == current_content_hash for h in existing_hashes)
                and all(h for h in existing_hashes)  # no empty strings
                and chunk_count_ok
                and shapes_canonical
            )
            # v0.2.95 WP-5: the ACTIVE named-vector slot gate (shared home:
            # `_active_slot_gate_ok`, the same one `sync_doc` calls). A row
            # set can be perfectly self-consistent on hash, count and shape
            # and STILL carry no vector in the slot the running backend
            # reads — the residue of an embedding-model change whose sync
            # aborted part-way. content_hash is computed from file bytes
            # alone and carries no model identity, so nothing else in this
            # gate can see that state.
            #
            # Evaluated only when the cheap checks already voted to skip:
            # a row set that is re-embedding anyway must not pay a schema
            # probe. Conservative by construction — see the helper's header
            # for every inconclusive path and why each keeps the
            # pre-existing skip semantics instead of forcing work.
            _slots_ok = True
            if _hashes_and_shape_ok:
                _slots_ok = _active_slot_gate_ok(
                    collection,
                    target_collection_name,
                    existing_rows,
                    _active_slot_for_gate,
                    vectors_requested=_vectors_requested,
                )
                if not _slots_ok:
                    print(
                        f"   ♻️  Re-embedding: active vector slot "
                        f"{_active_slot_for_gate!r} is empty on at least one "
                        f"stored chunk (content unchanged — model/slot change "
                        f"residue)"
                    )
            _self_consistent = _hashes_and_shape_ok and _slots_ok
            # v0.2.106: a row whose vector of a slot this sync writes is a
            # recorded leading window (the retired shrink ladder), or — on the
            # chunker-revision crossing — may be an averaged one (the first
            # split-on-refusal build), is not current: re-embed once; a refused
            # chunk is now split into rows for every model instead.
            _heal = (
                _split_rows_heal_reason(
                    server, target_collection_name, existing_rows, content,
                    _active_slot_for_gate,
                )
                if _self_consistent else None
            )
            if _heal:
                _self_consistent = False
                print(f"   ♻️  Re-embedding: {_heal}")
            _plan_ok = True
            # WP-2 review MINOR-2: the plan check hard-asks chunk props, so
            # on an old-schema class (chunk props undeclared) it can only
            # answer False — a self-terminating but needless re-embed window
            # whenever the chunker-resync deferral is set. Skip it exactly
            # when the count gate already told us chunk props are absent.
            if _self_consistent and _chunker_resync_pending() and _chunk_count_gate_live:
                _plan_ok = _stored_plan_matches_current(
                    server, collection, node_data["file_path"], content,
                    len(existing_hashes),
                )
                if not _plan_ok:
                    global _RECHUNKED_COUNT
                    _RECHUNKED_COUNT += 1
                    print(
                        "   ♻️  Re-chunking: stored chunk plan predates the "
                        "current chunker revision (revision-crossing repair)"
                    )
            all_match = _self_consistent and _plan_ok
            if all_match:
                elapsed = time.time() - start_time
                print(
                    f"   ⏭️  Embed-skip: content_hash matches "
                    f"({current_content_hash[:12]}…); "
                    f"{len(existing_hashes)} chunk(s) preserved "
                    f"({elapsed*1000:.0f} ms)"
                )
                # Return success without delete/embed/insert. The
                # caller's success_count/fail_count tally still
                # counts this as a successful sync — the data is
                # already in Weaviate.
                # v0.2.89 BUG 6: a shared-routed node still runs the
                # project→shared migration cleanup on this exit, so
                # leftover project rows from a partially-failed earlier
                # migration get cleaned even when the shared rows are
                # already up to date.
                #
                # v0.2.95: and the stored PROPERTIES are brought up to
                # today's parse before returning — the one thing a matching
                # content_hash does NOT prove current. Guarded so it can
                # never reach the `except` below: that handler falls
                # through to delete-and-re-embed, and a metadata repair
                # must not be able to cause the re-embed of text it just
                # proved unchanged.
                _repair_reason = ""
                try:
                    _, _repair_err = _repair_stale_metadata(
                        collection,
                        existing_rows,
                        node_data,
                        metadata_props_available=_metadata_props_available,
                    )
                    if _repair_err:
                        _repair_reason = f"; metadata repair incomplete ({_repair_err})"
                    if _access_ask(_declared_props):
                        _kg_node_access.spread_restriction(
                            collection, existing_rows,
                            _carried_access(collection, existing_rows,
                                            _canonical_fp, _declared_props))
                except Exception as _repair_exc:  # noqa: BLE001 — never re-embeds
                    global _METADATA_REPAIR_FAILED_COUNT
                    _METADATA_REPAIR_FAILED_COUNT += 1
                    _repair_reason = f"; metadata repair failed ({_repair_exc})"
                    print(f"   ⚠️  Metadata repair failed: {_repair_exc}")
                if targets_shared:
                    _finish_shared_scope_write(server, node_data["file_path"])
                return SyncOutcome(
                    OUTCOME_EMBED_SKIPPED,
                    node_data["file_path"],
                    "content_hash match — already current in Weaviate"
                    + _repair_reason,
                )
        except Exception as skip_err:  # noqa: BLE001 — soft-fail by design
            # Fall through to delete-and-re-embed. Log so future
            # debugging knows the fast path tried but didn't apply.
            print(f"   (embed-skip check failed: {skip_err}; re-embedding)")

        # v0.2.106: the old rows are deleted only once EVERY new vector for
        # this node exists (`_delete_old_rows` runs right before the first
        # insert). Deleting first meant a failed embed — backend down, a
        # refusal the shrink ladder could not resolve — left the node with NO
        # rows until a later sync; a chunker-revision re-chunk runs this path
        # for every re-planned node, so that window would have been opened
        # across the whole KG at once.
        _old_rows = list(existing_rows)  # exact-path rows only (v0.2.101 B3)
        # v0.2.113 (MCPREAD-04): the owner's per-node restriction lives only on
        # those rows. Read before anything is deleted.
        _kept_access = _carried_access(
            collection, _old_rows, _canonical_fp, _declared_props)

        def _delete_old_rows() -> None:
            deleted_count = 0
            for obj in _old_rows:
                collection.data.delete_by_id(obj.uuid)
                deleted_count += 1
            if deleted_count > 0:
                print(f"   ✓ Deleted {deleted_count} old version(s)")

        # Check if content needs chunking.
        # W8 (v0.2.92 wiring audit): the gate AND the boundaries come from
        # the ONE shared plan (`_plan_for` → `kg_chunk_plan.plan_node_chunks`)
        # that the MCP `store_knowledge_node` and the `--rechunk` comparison
        # also use — two separate calls here (threshold, then chunker) is
        # what let the two writers drift for the same node.
        source_node_id = str(uuid.uuid4())
        _plan = _plan_for(
            server, content,
            source_id=source_node_id,
            metadata={
                "title": node_data["title"],
                "file_path": node_data["file_path"],
                "node_type": node_data["node_type"],
            },
        )
        token_count = TokenCounter.count_tokens(content)
        print(f"   Content size: {token_count} tokens")
        _max_tokens = _plan.threshold

        # v0.2.106 (owner ruling 2026-11-11, split on refusal): the ROWS are
        # the plan's chunks, except that a chunk any model of the row refuses
        # whole is split at its best boundary nearest the middle and stored
        # as several rows of this node, each embedded whole — nothing is cut
        # off. A single-chunk plan embeds the FULL file text (as before); its
        # stored `content` stays the body unless it had to be split.
        # Every row's vectors exist before the old rows are deleted.
        if _plan.is_single:
            print("   Storing as single object")
            _plan_texts = [content]
        else:
            # W8: the boundaries come from the SAME plan the gate above
            # decided on (one `_plan_for` call), and `source_node_id` is the
            # per-write id that plan was built with.
            print(f"   ⚠️  Content exceeds {_max_tokens} tokens - chunking required")
            print(f"   Split into {len(_plan.chunks)} chunks")
            _plan_texts = [chunk.content for chunk in _plan.chunks]

        # v0.2.70 Part 2 + v0.2.89 §8.5: try the pre-shipped embeddings
        # FIRST (`_shipped_rows_for` — content_hash staleness, active-slot
        # match, row count AND split layout must all hold, or every row is
        # computed: shipped and computed vectors are never mixed in a node).
        _shipped_rows = _shipped_rows_for(
            server, KNOWLEDGE_ROOT, current_content_hash, _plan_texts
        )
        # (row_text, vector_arg, slots_map, truncated_slots_or_None)
        _rows: List[Tuple[str, Any, Mapping[str, List[float]], Any]]
        if _shipped_rows is not None:
            # Shipped sidecar vectors carry NO truncation record (computed
            # elsewhere, at release time) — those rows deliberately get NO
            # truncated_slots property, so their state resolves UNKNOWN for
            # every slot (never a guessed False).
            _rows = [(t, v, sl, None) for t, v, sl in _shipped_rows]
            print(
                f"   📦 Ingested shipped vector(s) for {len(_rows)} row(s) "
                f"(slots={sorted(_rows[0][2])}, no embed call)"
            )
        else:
            # v0.2.18: embed via EmbeddingService (multi-slot when
            # DUAL_EMBEDDING_ENABLED — see _build_vector_arg).
            _rows = _embed_node_rows(server, _plan_texts, target_collection_name)
        _total_rows = len(_rows)
        _keep_body = _plan.is_single and _total_rows == 1

        _delete_old_rows()  # v0.2.106: only now — every row's vectors exist
        last_slots: Mapping[str, List[float]] = {}
        for _row_index, (_row_text, vec_arg, last_slots, truncated_slots) in enumerate(_rows):
            data_obj = {
                "title": node_data["title"],
                "content": node_data["content"] if _keep_body else _row_text,
                "file_path": node_data["file_path"],
                "node_type": node_data["node_type"],
                "tags": node_data["tags"],
                "links": node_data["links"],
                # NEW-11 (2026-05-28): guard against legacy list-of-strings form
                # that crashes Weaviate gRPC serialiser with "invalid type:
                # []interface {}".  Canonical shape: list-of-objects.
                "typed_links": _normalize_typed_links(
                    node_data["typed_links"], context=node_data.get("title", "")
                ),
                "external_links": node_data["external_links"],  # External links (RDF)
                "created_at": node_data["created_at"],
                "updated_at": node_data["updated_at"],
                "chunk_num": _row_index + 1,  # 1-indexed
                "total_chunks": _total_rows,
                "source_node_id": source_node_id,
                # v0.2.17 (plan 0.2): every row of the same file shares the
                # same content_hash (computed over the whole file). The
                # embed-skip check requires ALL rows for a file_path to carry
                # an identical, non-empty hash before it skips.
                "content_hash": current_content_hash,
                **_kept_access,
            }
            # W3: persist the per-call truncation record on the COMPUTED
            # embed path only — a shipped-sidecar ingest leaves the row
            # without the property (UNKNOWN, never a guessed False).
            if _shipped_rows is None:
                data_obj.update(
                    truncation_tag_properties(
                        truncated_slots, server.text_vector_slot,
                        measured_slots=last_slots,
                    )
                )

            # Add temporal metadata if present
            for field in ['created', 'updated', 'valid_from', 'valid_until', 'status']:
                if field in node_data:
                    data_obj[field] = node_data[field]

            # Insert into the configured named-vector slots. With multi-slot
            # writes (DUAL_EMBEDDING_ENABLED=true, the default since v0.2.18)
            # every reachable backend's vector lands in its own slot. NEVER
            # cross-write a vector under a name that implies a different
            # model: the EmbeddingService fan-out enforces same model → same
            # slot (see `vco_lib.weaviate_schema.add_named_vector_slot` for
            # slots added after creation).
            obj_uuid = collection.data.insert(
                properties=data_obj,
                vector=vec_arg
            )
            chunks_created += 1

            # Cross-references for WikiLinks — from the FIRST row only (it
            # represents the main node). v0.2.89 BUG 6: resolved within the
            # TARGET collection, the one the `linksTo` property targets.
            if _row_index == 0 and node_data["links"]:
                target_uuids = resolve_wikilinks_to_uuids(
                    server, node_data["links"],
                    collection_name=target_collection_name,
                )
                if target_uuids:
                    for target_uuid in target_uuids:
                        try:
                            collection.data.reference_add(
                                from_uuid=obj_uuid,
                                from_property="linksTo",
                                to=target_uuid
                            )
                        except Exception:
                            # Skip if the reference already exists or the target is gone
                            pass
                    print(f"   ✓ Created {len(target_uuids)} cross-references")

            if _total_rows == 1:
                print(f"   ✓ Stored node with UUID: {str(obj_uuid)[:8]}... (vectors={sorted(last_slots)})")
            else:
                # v0.2.69 FIX 3: per-row heartbeat for the launcher's
                # re-armed-per-line stall watchdog (`flush=True` for a
                # direct-CLI run that doesn't inherit PYTHONUNBUFFERED).
                print(
                    f"   ✓ Stored chunk {_row_index + 1}/{_total_rows} "
                    f"({len(_row_text)} chars)",
                    flush=True,
                )
                _heartbeat_note_chunk()

        if _total_rows > 1 and last_slots:
            print(f"   ✓ All chunks written to vectors={sorted(last_slots)}")

        # v0.2.89 BUG 6 scope transitions (see the contract block above
        # `_node_scope`): shared-routed → migrate same-file_path rows OUT of
        # the project collection; project-routed → advisory-only probe for
        # leftover shared rows (never auto-deleted — collision class).
        if targets_shared:
            _finish_shared_scope_write(server, node_data["file_path"])
        else:
            _notice_leftover_shared_rows(server, node_data["file_path"])

        print(f"✅ Successfully synced {node_data['title']}")
        return SyncOutcome(OUTCOME_SYNCED, node_data["file_path"])

    except Exception as e:
        error_msg = str(e)
        print(f"❌ Error syncing node {file_path}: {e}")
        import traceback
        traceback.print_exc()
        return SyncOutcome(
            OUTCOME_FAILED, _relative_file_path(file_path), f"error: {e}"
        )

    finally:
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
            ToolUsageLogger.log_kg_sync(
                file_path=str(file_path),
                chunks_created=chunks_created,
                duration_ms=duration_ms,
                success=error_msg is None,
                error=error_msg,
                project=_project,
            )


def sync_all_nodes(server: WeaviateMCPServer) -> "SyncTally":
    """
    Sync all knowledge graph markdown files

    Args:
        server: Weaviate MCP server instance

    Returns:
        SyncTally — succeeded counts real writes only; archived /
        frontmarker / excluded / embed-skipped nodes are counted as
        SKIPPED, never as succeeded (v0.2.92 WP-B1 / D12).
    """
    tally = SyncTally()

    # Find all .md files in knowledge/
    md_files = list(KNOWLEDGE_ROOT.rglob("*.md"))

    # Exclude meta files (schema/reference documentation, not searchable content)
    EXCLUDED_FILES = {'TAG_HIERARCHY.md', 'VOCABULARY.md'}
    # v0.2.92 WP-B1: excluded meta files are recorded in the tally (with a
    # reason) instead of silently vanishing from every count — "Found N"
    # below deliberately still reports the post-exclusion total, unchanged.
    for f in md_files:
        if f.name in EXCLUDED_FILES:
            tally.add(SyncOutcome(
                OUTCOME_EXCLUDED_SKIPPED,
                _relative_file_path(f),
                f"excluded meta file ({f.name}) — never synced by design",
            ))
    md_files = [f for f in md_files if f.name not in EXCLUDED_FILES]

    total = len(md_files)
    print(f"📚 Found {total} markdown files in knowledge/")
    print()
    _emit_sync_event("start", f"syncing knowledge: {total} nodes")

    # v0.2.70 FIX C: emit a running "node M/N" counter (flush=True) so a long
    # full re-embed (e.g. an arctic model-swap over thousands of shared-KG
    # nodes) shows forward motion on install.py's inherited stdout — the cure
    # for "appears hung" is visibility, NOT a watchdog/timeout. Pure feedback:
    # no timer, no kill. Per-chunk heartbeats inside sync_node remain the
    # finer-grained signal for big single nodes.
    # v0.2.111: archived nodes met on the way are cleaned up ONCE, after the
    # walk (one collection scan for all of them, not one per node).
    global _ARCHIVE_BATCH
    _ARCHIVE_BATCH = []
    try:
        for idx, md_file in enumerate(sorted(md_files), start=1):
            print(f"[{idx}/{total}] {md_file.name}", flush=True)
            tally.add(sync_node(server, md_file))
            _heartbeat_note_node(idx, total, "knowledge", tally)
            print(f"  → progress: {idx}/{total} nodes processed "
                  f"({tally.succeeded} ok, {tally.failed} failed, "
                  f"{tally.skipped} skipped)", flush=True)
            print()  # Blank line between nodes
        batch = [(rel, h) for coll, rel, h in _ARCHIVE_BATCH
                 if coll == COLLECTION_NAME]
    finally:
        _ARCHIVE_BATCH = None
    _run_archived_move_cleanup(server, COLLECTION_NAME, batch)

    _emit_sync_event(
        "ok",
        f"synced knowledge: {total} nodes ({tally.succeeded} ok, "
        f"{tally.failed} failed, {tally.skipped} skipped)")
    return tally


#: Cap on per-row "removed stale row" stdout lines in the prune report (the
#: count line always prints the full total; a 400-row prune doesn't need 400
#: lines on the launcher's console — the count and the log carry it).
_PRUNE_PRINT_CAP = 50


def _prune_stored_only_rows(*, run_clean: bool, kg_total: int) -> None:
    """v0.2.103: after a full ``--all`` walk, remove rows whose source file
    is gone from this knowledge root — the mirror image of the upsert.

    The upsert only ever deletes rows for files that still exist on disk
    (the archived-node cleanup keys on a file the walk just read), so rows
    whose ``.md`` was deleted or moved out of ``knowledge/`` stayed in the
    collection forever and kept surfacing in search. The prune closes that
    gap by delegating to the repo's ONE prune home,
    ``vco_lib.collection_repair.prune_foreign_rows`` (bundle updates and
    install.py's seed step already run it) — its reviewed guards apply
    unchanged here:

    * rows whose file EXISTS on disk are never touched;
    * rows with an empty / absolute / ``..`` file_path are defensively kept
      (unresolvable to this knowledge root — never deleted on a guess);
    * enumeration failure ⇒ skip (no destructive action without an
      authoritative row list).

    Additional gates on THIS caller (data-destroying path — conservative
    defaults):

    * ``run_clean`` — a partial walk (any knowledge-node failure) proves
      nothing about the tree, so nothing is pruned;
    * ``KNOWLEDGE_ROOT`` must exist and the walk must have considered at
      least one node (``kg_total > 0``) — a missing/empty tree is more
      likely a mis-resolved root than a deliberate bulk delete, and the
      doctor census names the leftover rows either way;
    * SHARED-IDENTITY skip, decided by the prune home's ONE predicate
      (``collection_repair.is_shared_identity_collection``, v0.2.103 R2
      review H-2): a name match with the shared collection OR this root
      being the orchestrator clone — the latter holds even when the shared
      NAME is empty/unresolved (hub down, free tier), the case a
      name-only check let through on the root, where "file absent
      locally" is NORMAL (sibling projects' shared-scope rows live there);
    * REGISTERED-OWNER gate (v0.2.103 R2, review M-3): the walked root
      must be the collection's registered owner in launcher.db — a
      worktree or second clone resolves the same collection but prunes
      against the wrong tree. It lives in the prune home
      (``collection_repair.collection_owner_refusal``, evaluated inside
      ``prune_foreign_rows``; final review M-2) so the bundle and CLI
      callers are covered too; its refusal arrives here as ``skipped``.

    Existence inside the home is judged on the path AS THE SYNC STORES IT
    (lexical, symlink-following), and a stored path resolving OUTSIDE the
    root is kept — a symlinked ``knowledge/`` (vault layout) no longer
    reads as "every file gone" (v0.2.103 R2, review H-1).

    Soft-fail throughout: a skipped or failed prune never changes the sync
    exit code (the rows it would have removed are named by ``vco doctor``'s
    kg_drift_census on the next report).
    """
    if not run_clean:
        print("🧹 Stored-only prune skipped: the walk was partial "
              "(node failures) — nothing pruned this run")
        return
    if not KNOWLEDGE_ROOT.is_dir():
        print("🧹 Stored-only prune skipped: no knowledge/ tree under the "
              f"resolved root {PROJECT_ROOT} — refusing to prune")
        return
    if kg_total <= 0:
        print("🧹 Stored-only prune skipped: the walk considered 0 knowledge "
              "nodes — refusing to prune (a mis-resolved root must not wipe "
              "the collection)")
        return
    try:
        from vco_lib.collection_repair import (
            is_shared_identity_collection,
            prune_foreign_rows,
        )
    except ImportError as e:
        # Broken install (vco_lib is a shipped dependency of this script) —
        # loud on stderr, but the sync itself already succeeded; failing the
        # run now would discard a healthy sync over a best-effort cleanup.
        print(f"⚠️  Stored-only prune not run: vco_lib import failed "
              f"({e}) — broken install?", file=sys.stderr)
        return
    if is_shared_identity_collection(
        COLLECTION_NAME, SHARED_COLLECTION_NAME, PROJECT_ROOT,
    ):
        print(f"🧹 Stored-only prune skipped: '{COLLECTION_NAME}' is the "
              "shared collection (sibling projects' shared-scope rows live "
              "here — never pruned)")
        return
    try:
        result = prune_foreign_rows(
            PROJECT_ROOT,
            COLLECTION_NAME,
            weaviate_url=WEAVIATE_URL,
            shared_kg_collection=SHARED_COLLECTION_NAME,
        )
    except Exception as e:  # noqa: BLE001 — best-effort cleanup, never fatal
        print(f"⚠️  Stored-only prune failed (non-fatal): {e}")
        return
    if result.get("skipped"):
        print(f"🧹 Stored-only prune skipped: {result['skipped']}")
        return
    deleted = result.get("deleted", 0)
    if not deleted:
        if result.get("defensive_skipped"):
            print(
                f"🧹 Stored-only prune: 0 removed; "
                f"{result['defensive_skipped']} row(s) with an empty or "
                f"absolute file_path left untouched (unresolvable)"
            )
        return
    for row in result.get("stale_rows", [])[:_PRUNE_PRINT_CAP]:
        title = row.get("title") or ""
        print(f"  ↳ removed stale row: {row.get('path')}"
              + (f" (title: {title})" if title else ""))
    _hidden = len(result.get("stale_rows", [])) - _PRUNE_PRINT_CAP
    if _hidden > 0:
        print(f"  ↳ … and {_hidden} more (see the count below)")
    print(
        f"🧹 Pruned {deleted} stale Weaviate row(s) whose source file is "
        f"gone from knowledge/ ({len(result.get('stale_paths', []))} "
        f"path(s), collection '{COLLECTION_NAME}')"
    )


def _classify_sync_target(raw: str) -> Tuple[Path, bool, bool]:
    """Classify an explicit sync-target path as knowledge / docs / neither.

    v0.2.70 FIX #6: a symlink physically located under ``docs/`` (or
    ``knowledge/``) whose TARGET lives outside the tree used to be rejected.
    The old code ran ``Path(raw).resolve()`` first — which rewrites a symlink
    to its out-of-tree target — then checked ``relative_to(DOCS_ROOT)``, so
    the file was reported "not in knowledge/ or docs/ — skipping".

    We classify by the path's LOCATION first. ``os.path.abspath`` normalises
    ``..`` / cwd lexically WITHOUT resolving the final component's symlink, so
    a link sitting under ``docs/`` is recognised by where the user placed it.
    The resolved form is checked as a fallback so a user who passes a path
    THROUGH a symlinked ancestor (e.g. a symlinked repo root) still matches.

    Returns ``(file_path, in_knowledge, in_docs)``. ``file_path`` is the
    location path when that form is in-tree (so the stored ``file_path``
    property reflects the docs/ location and ``read_text()`` follows the link
    to load content), otherwise the resolved path.
    """
    loc = Path(os.path.abspath(raw))
    try:
        resolved = Path(raw).resolve()
    except OSError:
        resolved = loc

    def _under(cand: Path, root: Path) -> bool:
        try:
            cand.relative_to(root)
            return True
        except ValueError:
            return False

    # v0.2.111: "in docs" means any folder the Development collection
    # indexes (`vco_lib.dev_doc_index`: docs/, documents/, .claude/context/),
    # judged with the same location-first rule.
    loc_in_knowledge = _under(loc, KNOWLEDGE_ROOT)
    loc_in_docs = _dev_docs.classify(PROJECT_ROOT, loc) is not None
    res_in_knowledge = _under(resolved, KNOWLEDGE_ROOT)
    res_in_docs = _dev_docs.classify(PROJECT_ROOT, resolved) is not None

    in_knowledge = loc_in_knowledge or res_in_knowledge
    in_docs = loc_in_docs or res_in_docs

    # Prefer the location path when it is itself in-tree; otherwise the
    # resolved path carried us in-tree (symlinked-ancestor case).
    if loc_in_knowledge or loc_in_docs:
        file_path = loc
    else:
        file_path = resolved

    return file_path, in_knowledge, in_docs


#: Cap on per-path detail lines printed to stdout at the end of a run —
#: the FULL list always goes to the run log (below), so a 400-node drift
#: fix doesn't bury the terminal in lines it can't act on anyway.
_DETAILS_PRINT_CAP = 50


def _details_log_path() -> "Optional[Path]":
    """`<vct_root>/logs/kg-sync-<UTC ts>.log` — the full-list sink for a
    run's not-synced details. Honors ``VCT_STATE_DIR`` through
    ``vco_lib.paths.vct_root_dir()``. Returns None (and never raises) when
    the state root can't be resolved."""
    try:
        from vco_lib.paths import vct_root_dir

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return vct_root_dir() / "logs" / f"kg-sync-{ts}.log"
    except Exception:  # noqa: BLE001 — diagnostics must never break the run
        return None


def _print_run_details(*tallies: "SyncTally", run_kind: str) -> None:
    """End-of-run honesty block (v0.2.92 WP-B1 / D12; v0.2.101 P299-A3).

    Names every path that did NOT end in a real sync — failures with their
    reason, and every skip category with its reason — instead of letting
    them hide inside a "succeeded" count. Bounded to
    ``_DETAILS_PRINT_CAP`` stdout lines; the complete list is written to
    the run log under ``<vct_root>/logs/`` (soft-fail: if the log can't be
    written, the bounded stdout block still prints).

    v0.2.101 (P299-A3): this line IS the owner-directed
    ``N of M … not synced: <reasons>`` summary — N of the M items the run
    CONSIDERED, with counts per reason category (the per-path lines below
    carry each item's exact reason). It deliberately extends THIS mechanism
    instead of adding a second summary printer (one concern, one home).
    GLM wave-2 review nit 4: the noun is ``items``, not ``nodes`` — M is
    every considered outcome, which INCLUDES excluded non-nodes (meta
    files like VOCABULARY.md/TAG_HIERARCHY.md, out-of-root targets), and
    N counts their records too; the breakdown names that category
    explicitly (``K excluded-skipped``), so the denominator stays honest.
    The ``📊 … S succeeded, F failed, K skipped`` fragment parsed by the
    launcher (kg_sync.rs::parse_summary_line) is a DIFFERENT line and
    stays untouched.

    ``tallies`` may be empty (nothing to report → no output at all).
    """
    records: List[SyncOutcome] = [r for t in tallies for r in t.records]
    if not records:
        return

    counts: Dict[str, int] = {}
    for r in records:
        counts[r.status] = counts.get(r.status, 0) + 1
    breakdown = ", ".join(
        f"{counts[c]} {c}" for c in (
            OUTCOME_FAILED, OUTCOME_EMBED_SKIPPED, OUTCOME_ARCHIVED_SKIPPED,
            OUTCOME_FRONTMATTER_SKIPPED, OUTCOME_EXCLUDED_SKIPPED,
        ) if counts.get(c)
    )
    considered = sum(t.total for t in tallies)
    print(
        f"📋 {len(records)} of {considered} items not synced this run "
        f"({run_kind}): {breakdown}"
    )

    log_path = None
    try:
        log_path = _details_log_path()
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            header = [
                f"kg-sync run {datetime.now(timezone.utc).isoformat()} "
                f"(project root: {PROJECT_ROOT})",
                f"not-synced records: {len(records)} ({breakdown})",
                "",
            ]
            body = [
                f"[{r.status}] {r.path} — {r.reason or '(no reason recorded)'}"
                for r in records
            ]
            log_path.write_text("\n".join(header + body) + "\n", encoding="utf-8")
    except Exception as e:  # noqa: BLE001 — soft-fail, see docstring
        log_path = None
        print(f"   (could not write the full-list log: {e})", file=sys.stderr)

    glyph = {OUTCOME_FAILED: "✗"}.get
    for r in records[:_DETAILS_PRINT_CAP]:
        print(f"   {glyph(r.status, '⊘')} {r.path} — {r.reason or '(no reason recorded)'}")
    if len(records) > _DETAILS_PRINT_CAP:
        print(f"   … and {len(records) - _DETAILS_PRINT_CAP} more "
              f"(full list in the run log)")
    if log_path is not None:
        print(f"   full list: {log_path}")


def _regen_node_formats_after_full_sync() -> None:
    """KG-4 (v0.2.75): after a `--all` sync, refresh the
    `knowledge/.node_formats.json` sidecar so retrieval summaries don't stay
    stale until the next install/per-edit fire.

    The sidecar (descriptions + summaries surfaced by auto-tier retrieval) is
    written by `generate-kg-summary.py` — the per-edit hook and the `--all`
    bulk mode (v0.2.103 merged the retired Ollama-only bulk generator into
    it) — but a bare `kg-sync --all` never touched it
    (grep 0), so a bulk resync left every node's summary stale.
    This calls the SAME generator as a capped, soft-fail
    post-sync step: any error (no generator, no summary backend, timeout) is
    swallowed with a log line — a summary refresh must never fail the sync.
    """
    import subprocess

    # v0.2.94 — ROOT-vs-NON-ROOT PARITY (field report 2026-09-09).
    #
    # This used to look for the generator under the SYNCED PROJECT's own
    # `claude_mcp_servers/scripts/` — a directory that exists ONLY in the
    # orchestrator clone. Every user project therefore fell through to
    # `.claude/scripts/generate-kg-summary.py --all`, which at the time was
    # the PER-EDIT generator: its argparse took a FILE, so `--all` was a
    # usage error and it exited 2. Observed live after a user project's
    # `kg-sync --all`: `(node-format refresh exited 2; summaries left as-is
    # — non-fatal)`. Net effect: after ANY bulk sync, no non-root project
    # has EVER had its `.node_formats.json` refreshed, and the only trace
    # was one stderr line.
    #
    # The fix is the user's standing rule — ONE component for root and non-root.
    # `generate-kg-summary.py` accepts `--knowledge-dir` (its bulk `--all`
    # mode arrived in v0.2.103 with the merge of the retired Ollama-only
    # bulk generator), and sets its project root from it, so
    # pointing the clone's generator at this project's `knowledge/` is the
    # identical invocation in both cases (for the root,
    # install_root == PROJECT_ROOT and nothing changes). `sys.executable` is
    # right here: the kg-sync wrapper already activated the orchestrator
    # venv, which is why `vco_lib` imports below.
    gen = None
    install_root = None
    try:
        from vco_lib.python_exe import resolve_install_root

        install_root = resolve_install_root()
    except Exception as exc:  # noqa: BLE001 — a summary refresh never breaks a sync
        print(f"   (node-format refresh: install root unresolved: {exc})",
              file=sys.stderr)
    if install_root is not None:
        candidate = (
            Path(install_root) / "templates" / "scripts"
            / "generate-kg-summary.py"
        )
        if candidate.is_file():
            gen = candidate
    if gen is None:
        # No orchestrator clone reachable from here. NOT a silent skip any more:
        # the summaries genuinely stay stale. Record it as owed work.
        _emit_node_formats_deferral(
            PROJECT_ROOT,
            reason=(
                "the orchestrator clone's "
                "`templates/scripts/generate-kg-summary.py` could "
                "not be located from this project "
                f"(install root: {install_root or 'unresolved'})"
            ),
        )
        return
    if not KNOWLEDGE_ROOT.is_dir():
        return  # nothing to summarise; not a failure
    try:
        py = sys.executable or "python3"
        # v0.2.92 WP-B1: this exact line is the STAGE MARKER the launcher's
        # kg_sync.rs maps to phase "finalize" (the regen below can legitimately
        # run for a LONG time AFTER the summary-count lines — the ladder's CLI
        # tier spawns per call and a fresh install summarises every node.
        # Without this signal the GUI showed a stalled "embedding (N/N)"
        # while the process was honestly still working).
        # Text is load-bearing: change it only with
        # the Rust matcher in kg_sync.rs. flush=True so the marker reaches the
        # launcher's line reader BEFORE the (potentially long) regen starts,
        # including on direct-CLI runs without PYTHONUNBUFFERED.
        print("📝 Refreshing .node_formats.json summaries (KG-4, soft-fail) ...",
              flush=True)
        # The same silence hazard on the UPDATE watchdog's surface: the regen
        # runs with piped output, so this script produces nothing while it
        # works. One event restarts that clock AND tells the modal what the
        # wait is. There is deliberately NO whole-run wall-clock cap
        # (v0.2.103, review H-3 / owner rule "no timeout may cut valid long
        # work"): every LLM call inside the generator is already bounded by
        # ``summary_backends.TIMEOUT`` (default 180 s per call), and the
        # generator persists the sidecar incrementally after each node.
        # Liveness instead of a cap: a heartbeat event every 120 s while the
        # child runs, so the watchdog clock never expires on honest work.
        _emit_sync_event(
            "start", "refreshing KG summaries (this can take several minutes)")
        # NO `--force`: the generator skips nodes whose formats already exist,
        # so a re-run over an already-summarised project regenerates nothing.
        # (Standing rule: never re-embed / re-generate hash-unchanged content.)
        proc = subprocess.Popen(
            [py, "-X", "utf8", str(gen), "--all", "--knowledge-dir", str(KNOWLEDGE_ROOT)],
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        # v0.2.106 field report: this step sat silent for 28 minutes. The
        # generator DOES print `[i/total] OK …` per node, but `communicate()`
        # buffered it and the parent never forwarded it — so a working refresh
        # was indistinguishable from a hang. Forward the child's lines as they
        # arrive (high-water tails kept for the failure messages below) and
        # keep a 120 s per-CHUNK heartbeat; there is deliberately NO whole-run
        # cap (every LLM call inside the generator has its own per-call bound
        # and the sidecar is persisted after each node).
        import threading  # noqa: PLC0415

        out_tail: "list[str]" = []
        err_tail: "list[str]" = []

        def _pump(stream, sink, tail: "list[str]") -> None:
            try:
                for line in stream:
                    sink.write(line)
                    sink.flush()
                    tail.append(line.rstrip("\n"))
                    if len(tail) > 200:
                        del tail[:100]
            except (OSError, ValueError):
                return

        _t_out = threading.Thread(
            target=_pump, args=(proc.stdout, sys.stdout, out_tail), daemon=True,
        )
        _t_err = threading.Thread(
            target=_pump, args=(proc.stderr, sys.stderr, err_tail), daemon=True,
        )
        _t_out.start()
        _t_err.start()
        _refresh_started = time.monotonic()
        while proc.poll() is None:
            try:
                proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                _elapsed = int(time.monotonic() - _refresh_started)
                print(
                    f"   … KG-summary refresh still running ({_elapsed}s; each "
                    "generator call has its own bound — no whole-run cap)",
                    flush=True,
                )
                _emit_sync_event(
                    "start",
                    "refreshing KG summaries (still working — no whole-run cap)",
                )
        _t_out.join(5)
        _t_err.join(5)
        # The child has exited: close our ends of its pipes (they were left to
        # the garbage collector, which reported an unclosed file on every
        # `--all`). A pump still draining after the join keeps its stream.
        for _thread, _stream in ((_t_out, proc.stdout), (_t_err, proc.stderr)):
            if _stream is not None and not _thread.is_alive():
                try:
                    _stream.close()
                except OSError:
                    pass
        out = "\n".join(out_tail)
        err = "\n".join(err_tail)
        if proc.returncode == _NODE_FORMATS_EXIT_NO_BACKEND:
            # "Owed, retry later" WITHOUT arming the auto-retry that re-runs
            # a full `--all` sync (review M-2): no backend was selectable at
            # all (VRAM/code-graph-walk guard, no CLI, no keys). A full-sync
            # retry would re-walk and re-prune the tree to maybe find a
            # backend, competing with the very code-graph walk the guard
            # protects. Recorded as the environmental condition; the next
            # organic sync or per-edit hook picks the nodes up when a
            # backend exists.
            tail = ((err or out or "").strip().splitlines() or [""])[-1]
            print(
                "   (node-format refresh found no summary backend; nodes stay "
                f"owed — non-fatal) {tail[:300]}",
                file=sys.stderr,
            )
            _emit_node_formats_no_backend_deferral(PROJECT_ROOT)
        elif proc.returncode != 0:
            tail = ((err or out or "").strip().splitlines() or [""])[-1]
            print(
                "   (node-format refresh exited "
                f"{proc.returncode}; summaries left as-is — non-fatal)",
                file=sys.stderr,
            )
            _emit_node_formats_deferral(
                PROJECT_ROOT,
                reason=(
                    f"`{gen.name} --all --knowledge-dir {KNOWLEDGE_ROOT}` exited "
                    f"{proc.returncode}: {tail[:300] or '<no output>'}"
                ),
            )
        else:
            # Paired resolution (decision-#12 shape): a refresh that exited 0 is
            # the proof the earlier failure no longer holds. Nothing else clears
            # these entries.
            _clear_node_formats_deferral(PROJECT_ROOT)
    except Exception as e:  # noqa: BLE001 — soft-fail, never break the sync
        print(f"   (node-format refresh skipped: {e} — non-fatal)", file=sys.stderr)
        _emit_node_formats_deferral(PROJECT_ROOT, reason=f"{type(e).__name__}: {e}")


#: Condition id for a failed post-sync `.node_formats.json` refresh (v0.2.94).
#: Declared in `vco_lib/deferral_conditions.toml` as `auto_retryable`.
_NODE_FORMATS_CID = "kg_node_formats_refresh_failed"

#: Condition id for the post-sync refresh finding NO summary backend
#: (v0.2.103, review M-2): declared `environmental` — true of the machine
#: while no backend is selectable, resolved by the paired clear below.
_NODE_FORMATS_NO_BACKEND_CID = "kg_node_formats_backend_unavailable"

#: The generator's ``BULK_EXIT_NO_BACKEND`` exit code ("owed, retry later").
#: MUST match ``BULK_EXIT_NO_BACKEND`` in ``templates/scripts/
#: generate-kg-summary.py`` — pinned by
#: ``tests/test_v02103_nodeformats_merge.py``.
_NODE_FORMATS_EXIT_NO_BACKEND = 3


def _clear_drift_deferral(project_root: Path) -> None:
    """Resolve ``kg_sync_drift_detected`` after a FULLY successful tree sync.

    v0.2.94. ``--check-drift`` is read-only against WEAVIATE but it does write
    the project ledger (that is how a finding reaches the user), and since the
    launcher's bundle-update gate started running it automatically, an
    ``action_required`` entry saying "run `kg-sync --all`" outlived the run that
    had already done exactly that.

    The clear is NARROW, like its two siblings: only an ``--all`` that finished
    with zero per-node failures may retire it, because only that run proves the
    missing/stale nodes the scan named actually landed.

    Soft-fail: a sync's exit code never depends on ledger bookkeeping.
    """
    try:
        from vco_lib.deferral_emit import resolve_conditions
        from vco_lib.kg_sync_drift import CID_DRIFT

        resolve_conditions(project_root, (CID_DRIFT,))
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral clear failed: {inner})", file=sys.stderr)


def _record_chunker_resync_kg_half(project_root: Path) -> None:
    """Record that the KG half of the chunker re-sync remedy has run.

    v0.2.95 F1. ``chunker_preset_overhaul_pending`` tells the user, in the
    entry itself, that it "self-resolves on the next bundle update" once the
    two printed commands have been run — and until now nothing recorded that
    they had, so the row was immortal and the plan comparison below
    (``_chunker_resync_pending``) was paid forever. This is the KG half's
    half of the evidence; the code-graph half is stamped by
    ``analyze_code_graph.py`` at its own success point, and the registry probe
    ``chunker_resync_still_owed`` clears the entry when BOTH name the current
    revision.

    NARROW, exactly like the three clears beside this call, and narrower still
    (review MAJOR-2). The caller must establish ALL THREE before calling:
    zero failures, the knowledge tree actually walked, and
    :func:`_chunker_resync_pending` true for this run. Only then did the
    re-chunk happen — the plan comparison is what rewrites stale boundaries,
    and it runs only while it is armed. An unarmed ``--all`` hash-skips every
    unchanged node, so recording it would stamp work nobody did.

    Soft-fail: a sync's exit code never depends on ledger bookkeeping.
    """
    try:
        from vco_lib.chunker_revision import record_resync_half

        record_resync_half(project_root, "kg")
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (chunker re-sync stamp failed: {inner})", file=sys.stderr)


def _record_metadata_repair_pass(project_root: Path) -> None:
    """Record that this project's tree has been walked under the current
    metadata-repair generation (v0.2.95).

    The PROJECT half of the one-time repair trigger. ``install.py``'s leg (d)
    keys the same decision off a GLOBAL ``app_state`` row, which can only ever
    speak for the install root's own tree; a registered project is synced by
    the launcher's bundle update, whose gate asks ``--check-drift`` — and drift
    is *recomputed signature ≠ stored hash*, EQUAL for exactly the rows this
    release repairs. So no project ever spawned the pass. This stamp is what
    ``--check-drift`` reads to answer "repair owed", and writing it here is
    what retires that answer.

    NARROW, like the three clears beside this call, but NOT on the same three
    facts. The caller establishes two: zero sync failures, and zero INCOMPLETE
    metadata repairs — a node whose repair could not complete keeps stale
    properties AND a content hash that still MATCHES, so no later diff, drift
    scan or edit can ever see that it is owed; stamping over that would retire
    the pass permanently with the work undone, which is the exact failure the
    whole mechanism exists to end. It deliberately does NOT establish "the
    knowledge tree was actually walked": an empty walk under generation G is a
    complete walk under generation G (round-6 ship-gate MINOR-6; the reasoning
    is at the call site, beside the guard it is exempt from).

    The THIRD fact is this function's own, because only the module can state
    it: the run must have resolved a REAL KG collection. ``_resolve_collections``
    falls back to the literal ``"KnowledgeGraph"`` when the hub is unreachable
    AND ``KG_COLLECTION`` is unset, so a by-hand ``--all`` in that state walks
    the tree into a collection nobody reads — and a later configured
    ``--check-drift`` finds the REAL rows present at a matching hash, answers
    ``ok``, and the stamp keeps the repair retired for the collection the user
    actually has (round-6 ship-gate MINOR-1). Mirrors the root's third
    precondition (``install.py`` passes ``bool(current_kg_collection)`` into
    ``install_weaviate.kg_metadata_repair_certified``) and sits HERE rather
    than at the call site for the reason the root's sits there: whoever CAN
    establish the fact, owns it — and here that is the module, for every
    caller this helper ever acquires.

    Soft-fail: a sync's exit code never depends on ledger bookkeeping.
    """
    if not _KG_COLLECTION_RESOLVED:
        print(
            "   (metadata-repair stamp withheld: no KG collection resolved — "
            "this run wrote to the fallback default, not the project's "
            "collection; a configured run will repair and stamp)"
        )
        return
    try:
        from vco_lib.kg_metadata_repair_state import write_stamp

        write_stamp(project_root)
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (metadata-repair stamp failed: {inner})", file=sys.stderr)


def _clear_node_formats_deferral(project_root: Path) -> None:
    """Resolve :data:`_NODE_FORMATS_CID` (and the no-backend sibling) after a
    refresh that exited 0.

    The paired half of :func:`_emit_node_formats_deferral`. Soft-fail: the
    sync's exit code never depends on ledger bookkeeping.
    """
    try:
        from vco_lib.deferral_emit import resolve_conditions

        resolve_conditions(
            project_root, (_NODE_FORMATS_CID, _NODE_FORMATS_NO_BACKEND_CID)
        )
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral clear failed: {inner})", file=sys.stderr)


def _node_formats_recovery_command(project_root: Path) -> str:
    """The recovery command printed in the node-formats deferrals (L-1).

    A printed command is shipped code: it must run AS PRINTED. Bare `python`
    is exactly the defect the venv resolver exists for (a system python has
    no `vco_lib`), and `<orchestrator-root>` is a placeholder a user cannot
    paste. Resolve BOTH: the orchestrator venv interpreter via the ONE
    resolver home (``vco_lib.python_exe``), and the clone's generator path.
    Fallbacks keep the old shape only when resolution itself fails.
    """
    py = sys.executable or "python3"
    gen = "<orchestrator-root>/templates/scripts/generate-kg-summary.py"
    try:
        from vco_lib.python_exe import resolve_install_root, resolve_or_current

        py = resolve_or_current()
        root = resolve_install_root()
        if root is not None:
            candidate = Path(root) / "templates" / "scripts" / "generate-kg-summary.py"
            if candidate.is_file():
                gen = str(candidate)
    except Exception:  # noqa: BLE001 — the printed command must still print
        pass
    return (
        "# Refresh the summary sidecar for this project "
        "(existing summaries are skipped):\n"
        f"{py} {gen} --all --knowledge-dir {project_root / 'knowledge'}"
    )


def _emit_node_formats_deferral(project_root: Path, reason: str) -> None:
    """Record a failed summary refresh as owed work instead of one stderr line.

    Pre-v0.2.94 this failure printed `(node-format refresh exited 2; ...)` and
    vanished — which is how a refresh that had NEVER worked on a non-root
    project survived unnoticed. Soft-fail: the bookkeeping never breaks a sync.
    """
    try:
        from vco_lib.deferral_emit import DeferralEntry, emit

        entry = DeferralEntry(
            condition_id=_NODE_FORMATS_CID,
            title="KG summaries (.node_formats.json) not refreshed after the sync",
            detected=(
                f"The post-sync `.node_formats.json` refresh did not complete: "
                f"{reason}. The nodes ARE in Weaviate; what is stale is the "
                f"description/summary sidecar `hybrid_search`'s `summary` and "
                f"`titles` tiers read, so retrieval will show older summaries "
                f"(or none) for nodes this sync changed."
            ),
            why_deferred=(
                "The summary refresh is a soft-fail rider on the sync: it must "
                "never fail a run that successfully embedded every node. The "
                "condition is auto-retryable — the next successful `--all` "
                "tree sync runs the refresh again and clears this entry. "
                "Nothing is lost meanwhile except summary freshness."
            ),
            command_to_apply=_node_formats_recovery_command(project_root),
            severity="warning",
        )
        emit(project_root, entry)
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral emit failed: {inner})", file=sys.stderr)


def _emit_node_formats_no_backend_deferral(project_root: Path) -> None:
    """Record the no-backend refresh outcome as ENVIRONMENTAL, not owed-retry.

    v0.2.103 (review M-2): the generator's ``BULK_EXIT_NO_BACKEND`` means no
    summary backend was selectable at all (VRAM/code-graph-walk guard, no
    `claude` CLI, no keys). That is a true fact about the machine while it
    lasts — NOT a failure the auto-retry can fix: re-running a full `--all`
    sync to maybe find a backend re-walks and re-prunes the tree and competes
    with the very code-graph walk the guard protects. The nodes stay owed for
    the next organic sync or per-edit run; this entry is their paper trail
    and is cleared by the paired resolution on the first refresh that runs.
    """
    try:
        from vco_lib.deferral_emit import DeferralEntry, emit

        entry = DeferralEntry(
            condition_id=_NODE_FORMATS_NO_BACKEND_CID,
            title="No summary backend available — KG summaries stay owed",
            detected=(
                "The post-sync `.node_formats.json` refresh found NO summary "
                "backend it could use (the local tier was deferred — low free "
                "VRAM or an active code-graph walk — and no `claude` CLI or "
                "cloud key was available). Nothing was generated and nothing "
                "was lost: the nodes are in Weaviate, only their summary "
                "sidecar entries are pending."
            ),
            why_deferred=(
                "This is a fact about the machine right now, not a failed "
                "step: while no backend is selectable, retrying cannot "
                "succeed, and an automatic full-sync retry would compete "
                "with the code-graph walk the deferral guard exists to "
                "protect. The next `kg-sync --all` (or the per-edit "
                "regeneration of a node you touch) picks the work up when a "
                "backend is available, and that successful refresh clears "
                "this entry."
            ),
            command_to_apply=_node_formats_recovery_command(project_root),
            severity="info",
        )
        emit(project_root, entry)
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral emit failed: {inner})", file=sys.stderr)


#: Prefix of the ONE machine-readable line ``--check-drift`` emits (v0.2.94).
#: MUST MATCH ``kg_sync.rs::KG_DRIFT_SENTINEL`` — the launcher's bundle-update
#: gate parses this line to decide whether an "on-disk unchanged" project still
#: owes a sync. A PREFIXED JSON line rather than a ``--json`` mode because this
#: script prints progress/setup chatter on stdout before ``main()`` even runs,
#: so "stdout is JSON" would be a contract it cannot keep; and rather than the
#: human summary line because a caller that regexes prose pins the prose.
DRIFT_SENTINEL_PREFIX = "KG_DRIFT_JSON "


def _print_drift_sentinel(binding, report, repair_owed=None, rechunk_owed=None) -> None:
    """Emit the machine-readable drift verdict. Best-effort; never raises.

    Always printed — including on the ``unbound`` early exit, where ``report``
    is ``None`` — so a caller can distinguish "checked, nothing owed" from
    "never got a verdict". Silence must never read as "every node is present".

    ``repair_owed`` (v0.2.95) is the SECOND question this line answers, and it
    is deliberately NOT folded into ``status``/``missing``/``stale``: those
    describe nodes the STORE is missing or holds at a stale content hash, and
    a node owing the metadata repair is missing from nothing — its text, and
    therefore its hash, match exactly. Reporting it as drift would make the
    counts lie, and the Rust consumer treats a ``drift`` verdict carrying zero
    drifted nodes as a contradiction anyway. Only a POSITIVE True reaches the
    wire as true: ``None`` means the stamp could not be read, and "could not
    look" must leave the launcher on its prior behaviour rather than spawn a
    pass on every update forever.

    ``rechunk_owed`` (v0.2.106) is the THIRD question, on the same footing:
    a chunker-revision crossing left this project's stored chunk boundaries
    stale (the ledger carries ``chunker_preset_overhaul_pending`` and the KG
    half has not run under the current revision —
    ``vco_lib.chunker_revision.kg_rechunk_owed``). The texts did not change,
    so ``status`` cannot see it either; only a positive True reaches the wire.
    """
    import json  # local import — this script imports json per-function

    try:
        payload = {
            "binding": getattr(binding, "status", "") or "",
            "kg_collection": getattr(binding, "kg_collection", "") or "",
            "status": getattr(report, "status", "") if report is not None else "unknown",
            "scanned": int(getattr(report, "scanned", 0) or 0) if report is not None else 0,
            "missing": len(getattr(report, "missing", ()) or ()) if report is not None else 0,
            "stale": len(getattr(report, "stale", ()) or ()) if report is not None else 0,
            # v0.2.102 W4-C L2: the stored-only dimension rides the sentinel
            # WITHOUT touching `status` (the Rust gate's "drift ⇒ spawn an
            # `--all` pass" must not fire for rows a re-sync cannot clear).
            "stored_only": len(getattr(report, "stored_only", ()) or ()) if report is not None else 0,
            "detail": (
                getattr(report, "detail", "") if report is not None
                else (getattr(binding, "detail", "") or "no KG binding")
            ),
            "repair_owed": repair_owed is True,
            "rechunk_owed": rechunk_owed is True,
        }
        print(DRIFT_SENTINEL_PREFIX + json.dumps(payload), flush=True)
    except Exception as exc:  # noqa: BLE001 — a report line never breaks a scan
        print(f"   (drift sentinel not emitted: {exc})", file=sys.stderr)


def _run_check_drift() -> None:
    """``--check-drift``: detect (never repair) knowledge/ content that
    never reached Weaviate — both "no KG collection binding at all" (a
    setup gap: this script's own `_resolve_collections()` silently falls
    back to the literal default `"KnowledgeGraph"` when nothing is
    configured, which `check_kg_binding` does NOT trust — it independently
    verifies a REAL binding was resolved) and "binding exists, some
    node(s) unsynced or stale" (drift; see `vco_lib.kg_sync_drift` module
    docstring for the double-sided finding this closes).

    Read-only end to end: no embedding calls, no Weaviate writes. Surfaces
    findings through the SAME deferral ledger every other soft-fail
    condition in this script uses (`kg_sync_no_embedding_backend`,
    `residue_cleanup_pending`) — see `vco_lib.kg_sync_drift.surface_drift` /
    `surface_binding_gap` for why the surfaced entries are explicitly
    `action_required` rather than `auto_retryable`. Always exits 0: every
    outcome here (unbound, drift, ok, could-not-determine) is a successful
    completion of a read-only scan, not a script failure — a non-zero exit
    would wrongly signal "this run failed" to a caller like install.py.

    NOTE this entry point is BUNDLE-DEPENDENT (it only exists where
    `.claude/scripts/sync_knowledge_graph.py` was installed) — it is NOT
    reachable for a "registered but unbundled" project, which is precisely
    the scenario `vco_lib.kg_sync_drift`'s own `python -m` CLI exists to
    cover instead (see that module's docstring).
    """
    from vco_lib.kg_metadata_repair_state import repair_owed as metadata_repair_owed
    from vco_lib.kg_sync_drift import check_kg_binding, scan_drift, surface_binding_gap, surface_drift

    # Pass the RAW env var (not COLLECTION_NAME, which _resolve_collections()
    # already defaulted to the literal "KnowledgeGraph" when nothing is
    # configured) — an operator-provided real value is honored as "bound"
    # without a hub/local-file round-trip; a genuinely absent env var still
    # falls through to check_kg_binding's own hub/local-config resolution.
    binding = check_kg_binding(
        PROJECT_ROOT, KNOWLEDGE_ROOT,
        kg_collection=os.environ.get("KG_COLLECTION", "").strip(),
    )
    b_icon = {"bound": "✅", "unbound": "⚠️ ", "ok": "✅"}.get(binding.status, "•")
    print(f"{b_icon} KG binding check: {binding.status} — {binding.detail}")
    surface_binding_gap(PROJECT_ROOT, binding)

    if binding.status == "unbound":
        print(
            "   → no drift scan possible without a binding. Register/"
            "bundle this project, then re-run --check-drift."
        )
        _print_drift_sentinel(binding, None)
        sys.exit(0)

    report = scan_drift(
        KNOWLEDGE_ROOT,
        weaviate_url=WEAVIATE_URL,
        kg_collection=binding.kg_collection or COLLECTION_NAME,
        shared_kg_collection=SHARED_COLLECTION_NAME,
    )
    icon = {"ok": "✅", "drift": "⚠️ ", "unknown": "❓"}.get(report.status, "•")
    print(f"{icon} KG sync drift check: {report.status} — {report.detail}")
    print(
        f"   scanned={report.scanned} archived_skipped={report.archived_skipped} "
        f"excluded_skipped={report.excluded_skipped} "
        f"shared_scope_skipped={report.shared_scope_skipped} "
        f"invalid_type_skipped={report.invalid_type_skipped}"
    )
    if report.invalid_type_skipped:
        print(
            "   ⚠️  invalid-type node(s) skipped — a frontmatter `type:` that "
            "is empty/malformed can never sync (kg-sync FAILS it loudly); "
            "fix the frontmatter, then re-run `.claude/scripts/kg-sync --all`."
        )
    if report.missing:
        print(f"   missing from Weaviate ({len(report.missing)}):")
        for p in report.missing:
            print(f"     - {p}")
    if report.stale:
        print(f"   stale in Weaviate ({len(report.stale)}):")
        for p in report.stale:
            print(f"     - {p}")
    if report.stored_only:
        print(f"   stored-only in Weaviate ({len(report.stored_only)}) — "
              "file gone, a re-sync does NOT remove these rows:")
        for p in report.stored_only:
            print(f"     - {p}")
    if report.status == "drift":
        print(
            "   → run `.claude/scripts/kg-sync --all` to reconcile "
            "(content-hash gated: unaffected nodes are skipped, nothing "
            "is deleted)."
        )
    # v0.2.95: the SECOND question this probe answers for the bundle-update
    # gate. `scan_drift` above compares CONTENT HASHES, and the rows this
    # release repairs match theirs by definition — the file text never
    # changed, which is the defect's whole premise — so the scan is silent
    # about them and the gate spawned nothing for a registered project. The
    # per-project stamp is the evidence instead: absent (the state every
    # project upgrading from 0.2.94 is in) or below the newest bump ⇒ owed.
    # Unreadable ⇒ None, which the sentinel reports as not-owed, so a corrupt
    # stamp degrades to prior behaviour instead of spawning a pass forever.
    #
    # Gated on a REAL binding, and that is not belt-and-braces: `binding` is
    # `"ok"` (never `"bound"`) for a tree with no non-archived content, and
    # such a tree has no row the pass could patch AND no run the LAUNCHER
    # would let record one — it short-circuits a project with no markdown
    # before the subprocess (`kg_sync.rs::run_sync_task`), so the spawn the
    # signal asks for never happens. Reporting `owed` there would print
    # a remedy that nothing automatic can retire, every time the probe is run
    # by hand. (A by-hand `--all` CAN retire it — an empty walk stamps, since
    # round-6 MINOR-6 — which is why the gate rests on the launcher's
    # short-circuit and not on the stamp rule.) The Rust consumer already
    # discards a non-`bound` verdict, so this costs it nothing; the field is
    # made honest AT THE SOURCE so a later consumer reading `repair_owed`
    # alone cannot be misled by it.
    repair_owed = (
        metadata_repair_owed(PROJECT_ROOT) if binding.status == "bound" else False
    )
    if repair_owed:
        print(
            "🔧 KG metadata repair: owed — stored properties on this "
            "project's rows predate the current frontmatter parse. A "
            "whole-tree `--all` patches them (property writes only; a node "
            "whose content hash matches is never re-embedded to do it)."
        )
    # v0.2.106: the chunker re-chunk, same gating and the same "only a
    # positive True" rule (`kg_rechunk_owed` returns None on anything it
    # could not read). The whole-tree `--all` the launcher then spawns is
    # armed by the same ledger entry, re-embeds only nodes whose stored plan
    # differs, and stamps the KG half — so the next probe answers False.
    rechunk_owed = False
    if binding.status == "bound":
        from vco_lib.chunker_revision import kg_rechunk_owed

        rechunk_owed = kg_rechunk_owed(PROJECT_ROOT) is True
    if rechunk_owed:
        print(
            "♻️  KG re-chunk: owed — the chunker revision changed and this "
            "project's KG has not been re-chunked under it yet. A whole-tree "
            "`--all` re-embeds only the nodes whose chunks changed."
        )
    surface_drift(PROJECT_ROOT, report)
    _print_drift_sentinel(binding, report, repair_owed, rechunk_owed)
    sys.exit(0)


#: The complete flag vocabulary `main()` accepts after import-time
#: ``--project-root`` extraction. ONE home, HERE — the ``.sh``/``.ps1``
#: wrappers stay dumb forwarders so the vocabulary cannot drift between
#: three entry points (v0.2.92 WP-B1; field report: "unknown flags
#: degrade into sync targets").
_ACCEPTED_MODE_FLAGS = ("--all", "--all-docs", "--check-drift", "--refresh-node-formats")
_ACCEPTED_HELP_FLAGS = ("-h", "--help")


def _print_usage(stream=None) -> None:
    """The usage block — printed for no-args (exit 2), `-h`/`--help`
    (exit 0), and every flag-validation failure (exit 2). Lists EXACTLY
    the accepted flags; a printed contract is shipped code."""
    if stream is None:
        stream = sys.stdout
    print("Usage: sync_knowledge_graph.py <file_path>", file=stream)
    print("       sync_knowledge_graph.py --all              (knowledge/ + the docs folders)", file=stream)
    print("       sync_knowledge_graph.py --all-docs         (docs/, documents/, .claude/context/ only)", file=stream)
    print("       sync_knowledge_graph.py --check-drift      (detect unsynced nodes, never repairs)", file=stream)
    print("       sync_knowledge_graph.py --refresh-node-formats  (.node_formats.json summaries only)", file=stream)
    print("       sync_knowledge_graph.py <f1> <f2> ...      (explicit file list)", file=stream)
    print("       (any form accepts --project-root <path> to pin the target project)", file=stream)
    print("       (any form accepts --rechunk to force the chunk-plan comparison even", file=stream)
    print("        with no revision crossing pending — repairs stale chunk boundaries)", file=stream)
    print("       (a file list accepts --prune-missing: a knowledge/ or docs-folder target", file=stream)
    print("        that no longer exists has its Weaviate rows removed instead of failing)", file=stream)
    print("Exit codes: 0 clean · 1 per-node/per-doc failures · 2 usage error or refused root", file=stream)


def _validate_argv_flags(argv: "List[str]") -> None:
    """Reject every argv token `main()` does not understand — exit 2.

    v0.2.92 WP-B1 (field report: unknown flags degrade into sync targets):
    pre-fix, ``--typo value`` fell into the file-list branch (both tokens
    became "sync targets", each reported "not under knowledge/ or docs/ —
    skipping", exit 0 with ``0 succeeded, 0 failed``) and a LONE
    ``--typo`` matched NO dispatch branch at all — the script connected
    to Weaviate, printed nothing after the banner, and exited 0. Both
    silent-success shapes are now hard usage errors BEFORE any backend
    connection: this runs after the import-time ``--project-root``
    extraction and before ``EmbeddingService.for_project``.

    Exit 2 = usage (distinct from 1 = per-node failures, and the same
    code the wrong-root tree check uses). ``-h``/``--help`` print usage
    and exit 0 from here.
    """
    # Mode flags take NO file arguments — pre-fix `--all extra.md` silently
    # ignored the extra token and synced the whole tree (same silent-drop
    # class as the unknown-flag bug above).
    mode = argv[1] if len(argv) > 1 else ""
    if mode in _ACCEPTED_MODE_FLAGS and len(argv) > 2:
        print(
            f"❌ {mode} takes no file arguments (got: {' '.join(argv[2:])})",
            file=sys.stderr,
        )
        _print_usage(sys.stderr)
        sys.exit(2)

    for tok in argv[1:]:
        if not tok.startswith("-"):
            continue  # positional sync targets are classified downstream
        if tok in _ACCEPTED_MODE_FLAGS:
            continue
        if tok in _ACCEPTED_HELP_FLAGS:
            _print_usage(sys.stdout)
            sys.exit(0)
        if tok == "--project-root" or tok.startswith("--project-root="):
            # Import-time extraction consumed the FIRST --project-root and
            # removed it; a leftover one means it appeared twice.
            print(
                "❌ --project-root may appear at most once (the first "
                "occurrence was already consumed)",
                file=sys.stderr,
            )
            _print_usage(sys.stderr)
            sys.exit(2)
        print(f"❌ Unrecognized option: {tok}", file=sys.stderr)
        _print_usage(sys.stderr)
        sys.exit(2)


def _refuse_fixture_shaped_targets() -> None:
    """Pre-flight refusal: never write a class named for a TEST FIXTURE.

    v0.2.94 W-WEAVIATE. `Alpha_KnowledgeGraph` on the maintainer's live
    Weaviate held 70 REAL `knowledge/concepts/*.md` nodes, and `Alpha` is not
    a project — it is a pytest fixture's project name. The writer was this
    script: a child spawned inside a test session that had leaked
    `KG_COLLECTION=Alpha_KnowledgeGraph` into `os.environ` while nothing
    pinned `WEAVIATE_URL` away from the live instance.

    ONE call site, here in `main()`, covers every write the script can make —
    project nodes, docs, and shared-scope routing all run under it — and it
    fires BEFORE any backend connection, so a refused run touches nothing.
    `--check-drift` is already handled above: it is a READ, and this is a
    write guard.

    Exit 2 (usage / refused root), matching the sibling wrong-root refusal
    right below it: nothing was attempted, so it is not a sync failure.
    """
    from vco_lib.fixture_class_guard import (
        FixtureClassWriteRefused,
        guard_fixture_class_write,
    )

    for target in (COLLECTION_NAME, DEV_COLLECTION_NAME, SHARED_COLLECTION_NAME):
        if not target:
            continue
        try:
            guard_fixture_class_write(
                target, operation="sync into", weaviate_url=WEAVIATE_URL
            )
        except FixtureClassWriteRefused as refusal:
            print(f"❌ {refusal}", file=sys.stderr)
            sys.exit(2)


def main():
    """Main entry point.

    Routes by path:
      - file under knowledge/  → sync_node (KG collection)
      - file under docs/, documents/ or .claude/context/
                               → sync_doc (development collection;
                                 vco_lib.dev_doc_index decides)
      - --all                  → sync_all_nodes + sync_all_docs
      - --all-docs             → sync_all_docs only (dev collection bootstrap)

    Every `-`-prefixed token must be in the accepted vocabulary (see
    `_validate_argv_flags`); unknown flags exit 2 BEFORE any backend
    connection. Exit codes: 0 clean (skips are fine) · 1 per-node
    failures · 2 usage error / refused root.
    """
    if len(sys.argv) < 2:
        _print_usage(sys.stderr)
        # v0.2.92 WP-B1: aligned with the exit contract (usage = 2, distinct
        # from 1 = per-node failures). Was exit 1.
        sys.exit(2)

    # v0.2.92 WP-B1: reject unknown flags BEFORE the banner and before any
    # backend construction — see _validate_argv_flags.
    _validate_argv_flags(sys.argv)

    # v0.2.89 BUG 3: loud, unconditional resolution banner — names WHICH
    # root won and via WHICH channel, so a misrouted run is diagnosable
    # from its output instead of "succeeding" against the wrong project.
    print(
        f"🧭 project root: {Path(os.path.abspath(str(PROJECT_ROOT)))} "
        f"(source: {_PROJECT_ROOT_SOURCE}) "
        f"→ KG={COLLECTION_NAME} DEV={DEV_COLLECTION_NAME or '(unset)'}",
        flush=True,
    )

    # v0.2.92: --check-drift is a READ-ONLY reconciliation (compares on-disk
    # knowledge/ content hashes against what Weaviate actually holds) — it
    # never embeds anything, so it's handled BEFORE the EmbeddingService
    # construction below and works even when the embedding backend is down
    # (Weaviate itself still needs to be reachable; scan_drift degrades to
    # status="unknown" — never a false "everything is missing" — when it
    # isn't). See vco_lib.kg_sync_drift for the full contract.
    if sys.argv[1] == "--check-drift":
        _run_check_drift()
        return

    # v0.2.107 (A-003): the post-sync summary refresh ALONE — what the
    # owed-work retry of `kg_node_formats_refresh_failed` runs instead of a
    # whole-tree sync. It writes no Weaviate row (the generator fills the
    # sidecar), and its own paired clear retires the entry on exit 0.
    if sys.argv[1] == "--refresh-node-formats":
        _regen_node_formats_after_full_sync()
        sys.exit(0)

    # v0.2.94 W-WEAVIATE: refuse a write into a TEST-FIXTURE-named class
    # before anything connects. See `_refuse_fixture_shaped_targets`.
    _refuse_fixture_shaped_targets()

    # v0.2.89 BUG 3 validation leg: refuse to run a TREE sync against a
    # root that has neither knowledge/ nor a docs root — the exact shape of
    # the silent wrong-tree run this converts into a diagnosable failure.
    # Exit 2 (distinct from exit 1 = per-node sync failures).
    if sys.argv[1] in ("--all", "--all-docs"):
        if not KNOWLEDGE_ROOT.is_dir() and not _dev_docs.any_root_exists(PROJECT_ROOT):
            print(
                f"❌ Resolved project root '{PROJECT_ROOT}' "
                f"(source: {_PROJECT_ROOT_SOURCE}) contains neither "
                f"'knowledge/' nor an indexed docs folder ('{DOCS_ROOT}', "
                f"documents/, .claude/context/) — refusing to "
                f"run a tree sync against it. If this is the wrong project, "
                f"pass --project-root <path> (or fix the env channel named "
                f"above).",
                file=sys.stderr,
            )
            sys.exit(2)

    embedding_service = None
    try:
        # v0.2.18: construct EmbeddingService at script entry. Probes all
        # configured backends once; raises NoEmbeddingBackendError when
        # zero are reachable (auto-writes the embedding-failure jsonl under
        # <vct_root_dir()>/metrics + .claude/context/EMBEDDING_FAILURES.md for
        # Claude diagnostic). The path is RESOLVED, never restated — see
        # `embedding_fidelity.failures_jsonl_display_path`.
        try:
            embedding_service = EmbeddingService.for_project(PROJECT_ROOT)
        except NoEmbeddingBackendError as e:
            # Soft-fail at the install seed boundary (same pattern as the
            # KG-summary "no backend available" deferral). Emit a deferral
            # entry so install.py can surface it via UPDATE_DEFERRED.md and
            # exit 0 — KG sync simply won't happen this run.
            _emit_sync_deferral_no_backend(PROJECT_ROOT, e)
            print(f"⚠️  KG sync skipped: {e}", file=sys.stderr)
            # Resolved, not restated. Deliberately NOT this file's
            # `_embedding_failures_jsonl_hint()`: that helper APPENDS an outage
            # row, and the NoEmbeddingBackendError capture has already written
            # one — reusing it here would double-count the same outage.
            from vco_lib.embedding_fidelity import failures_jsonl_display_path

            print("   See .claude/context/EMBEDDING_FAILURES.md + "
                  f"{failures_jsonl_display_path()}",
                  file=sys.stderr)
            sys.exit(0)

        # Initialize Weaviate client + bind to the embedding service
        server = WeaviateMCPServer(
            weaviate_url=WEAVIATE_URL,
            embedding_service=embedding_service,
            grpc_port=GRPC_PORT
        )

        # Ensure both collections exist (dev one only if env var set)
        if not ensure_collection_exists(server):
            print("❌ Cannot proceed without KG collection")
            sys.exit(1)
        ensure_dev_collection_exists(server)  # graceful no-op if env unset

        print()

        # Sync files
        if sys.argv[1] == "--all":
            # v0.2.102 W6-I: a selected model that differs from a collection's
            # recorded one is filled additively BEFORE the walk (only missing
            # vectors embed), so unchanged nodes then skip with zero re-embeds.
            # v0.2.106 ("backfill once"): the same pre-walk leg backfills a
            # newly enabled SECONDARY slot once (`vco_lib.kg_secondary_backfill`).
            _kg_embed_model.fill_before_walk(_fill_collections(), embedding_service,
                                             folder=PROJECT_ROOT)
            kg_tally = sync_all_nodes(server)
            doc_tally = sync_all_docs(server)
            total_fail = kg_tally.failed + doc_tally.failed
            _kg_embed_model.after_walk(_fill_collections(), PROJECT_ROOT,
                                       embedding_service, full_tree=True)
            # v0.2.103: a CLEAN full walk is also the paired proof for the
            # prune — rows whose source file is gone from this knowledge
            # root are removed now (gates + rationale in
            # `_prune_stored_only_rows`; a partial walk prunes nothing).
            _prune_stored_only_rows(
                run_clean=total_fail == 0,
                kg_total=kg_tally.total,
            )
            # v0.2.89 BUG 6: surface how many nodes routed to the shared
            # collection via `scope: shared` frontmatter.
            _shared_note = (
                f" ({_SHARED_ROUTED_COUNT} → shared)"
                if _SHARED_ROUTED_COUNT else ""
            )
            # v0.2.92 WP-B1: skipped (archived / frontmarker / excluded /
            # embed-skip) is now part of the terminal line. The `📊 KG:` /
            # `📊 Docs:` prefixes and the "N succeeded, M failed" fragment
            # are load-bearing — kg_sync.rs::parse_summary_line parses them
            # (and accepts both this and the legacy two-count shape).
            print(f"📊 KG:   {kg_tally.summary_fragment()}{_shared_note}")
            print(f"📊 Docs: {doc_tally.summary_fragment()}")
            # v0.2.92 chunk-plan transition repair: name how many entries
            # re-embedded ONLY because their stored chunk plan predates the
            # current chunker revision — distinct from ordinary content
            # re-syncs, so the revision-crossing repair is visible as such
            # in the run report (and in the launcher's log_tail).
            if _RECHUNKED_COUNT:
                print(
                    f"♻️ Re-chunked {_RECHUNKED_COUNT} entrie(s) whose stored "
                    f"chunk plan predates the current chunker revision "
                    f"(boundaries rewritten; unchanged entries were skipped)"
                )
            # v0.2.95: same reporting rule for the metadata repair — a row
            # patched on the skip path is work this run DID, and a repair
            # that could not complete is work it still owes.
            _print_metadata_repair_report()
            # v0.2.92 WP-B1 / D12: name every non-synced path (failures AND
            # skips, with reasons) instead of burying them in the counts.
            _print_run_details(kg_tally, doc_tally, run_kind="--all")
            # KG-4 (v0.2.75): refresh the .node_formats.json summaries after a
            # full resync (soft-fail — never changes the sync exit code).
            # v0.2.92 WP-B1: this step prints the `📝 Refreshing …` STAGE
            # MARKER the launcher maps to phase "finalize" — the regen can
            # run up to 600 s AFTER these final counts, and without the
            # marker the GUI showed a stalled bar on an honest, live process.
            _regen_node_formats_after_full_sync()
            # v0.2.91 WP-B: the paired clear (decision #12 — NARROW home). A
            # tree sync that completed with zero failures is the proof the
            # entry's premise ("the seed was skipped") no longer holds. A
            # PARTIAL sync deliberately does not clear: the next clean run will.
            if total_fail == 0:
                _clear_sync_deferral_no_backend(PROJECT_ROOT)
                # v0.2.92 D17: a clean tree sync also retires the owed-work
                # entry a failing run left behind — same narrow-clear rule:
                # only a FULLY successful --all proves the failed nodes
                # from an earlier run actually landed.
                _clear_sync_failures_deferral(PROJECT_ROOT)
                # v0.2.101 item 4: and, when THIS run targeted the shared
                # collection, it retires the shared-seed entry install.py
                # enqueued. Narrow by construction — a normal project run has
                # COLLECTION_NAME != SHARED_COLLECTION_NAME and clears nothing;
                # the orchestrator root (where the two names ARE equal) never
                # enqueues this row at all.
                if _targets_shared_collection():
                    _clear_shared_seed_deferral(PROJECT_ROOT)
                # v0.2.94: and it retires the DRIFT entry `--check-drift` wrote.
                #
                # The launcher's bundle-update gate now runs `--check-drift`
                # automatically and spawns THIS run when it reports drift. The
                # scan surfaces `kg_sync_drift_detected` (action_required, "run
                # kg-sync --all") — and pre-fix nothing here cleared it, because
                # its only paired resolution was a LATER scan returning `ok`.
                # So every automatic repair left the project carrying an
                # action-required entry telling the user to do the thing that
                # had just been done for them.
                #
                # A `--all` that finished with ZERO failures AND actually
                # covered the knowledge tree IS the paired proof: it wrote every
                # node the scan found missing or stale. Same narrow-clear rule
                # as the two above — a partial run proves nothing.
                #
                # `kg_tally.total` is load-bearing, not belt-and-braces:
                # `total_fail` sums KG **and** docs failures, so a project with
                # a populated `docs/` and a missing or empty `knowledge/` would
                # otherwise reach zero failures having considered ZERO knowledge
                # nodes — and retire a drift entry about nodes it never looked
                # at. `not KNOWLEDGE_ROOT.exists()` is the honest exception: with
                # no tree at all there is nothing a drift entry could still be
                # true about, so a stale one is safe to retire.
                if kg_tally.total > 0 or not KNOWLEDGE_ROOT.exists():
                    _clear_drift_deferral(PROJECT_ROOT)
                    # v0.2.95 F1: the same run is the KG half of the chunker
                    # re-sync remedy. Same guard for the same reason — a run
                    # that considered ZERO knowledge nodes re-chunked nothing,
                    # so it must not count as the half having been done.
                    #
                    # AND the comparison must have been ARMED (review MAJOR-2):
                    # re-chunking happens only while `_chunker_resync_pending()`
                    # is true, so an unarmed run hash-skips every unchanged node
                    # and re-chunks nothing. That window is reachable by hand —
                    # an orchestrator that has updated while a project's bundle
                    # still lags, plus the `kg-sync --all` some OTHER entry's
                    # remedy prints — and stamping there would retire the
                    # deferral for work nobody did, which is the exact failure
                    # this whole mechanism exists to end. Cached per run, so
                    # this reads the value that was in force DURING the walk.
                    if _chunker_resync_pending():
                        _record_chunker_resync_kg_half(PROJECT_ROOT)
                # v0.2.95: the SAME run is the one-time metadata-repair pass —
                # it visited every node, so every embed-skip gate got its
                # chance to patch stale stored properties.
                #
                # OUTSIDE the walk guard above, deliberately, and this is the
                # one clear here that must be (round-6 ship-gate MINOR-6). The
                # guard exists because a clear predicated on "the tree was
                # walked and found clean" must not fire on a run that walked NO
                # knowledge tree — a drift entry names nodes, and a re-chunk
                # names entries, so both can still be TRUE about a tree this
                # run never looked at. A metadata-repair stamp names neither:
                # it records WHICH GENERATION this project's tree has been
                # walked under, and an empty walk under generation G is a
                # complete walk under generation G — there is no node left
                # holding a stale property, because there is no node. Leaving
                # it inside also split the two empty-tree shapes for no reason
                # anyone could state: `knowledge/` ABSENT stamped (the guard's
                # own `or not KNOWLEDGE_ROOT.exists()` exception) while
                # `knowledge/` PRESENT-but-EMPTY did not, so the second re-ran
                # an empty `--all` on every update once install.py's app_state
                # record became a projection of this stamp.
                #
                # The one guard this stamp does keep is its own: a repair that
                # could not COMPLETE leaves a node stale behind a matching
                # content hash, where nothing would ever look again, so it must
                # not be recorded as done. (The third precondition — that this
                # run resolved a REAL collection — is the helper's; see it.)
                if _METADATA_REPAIR_FAILED_COUNT == 0:
                    _record_metadata_repair_pass(PROJECT_ROOT)
                # v0.2.101 (caller-audit Gap 4/5/6): the run that walked the
                # whole tree records WHAT it walked it against. ONE rule in ONE
                # place, so every seeding entry point converges — install's
                # foreground seed, the detached driver (install-spawned OR
                # session-start), the launcher's Sync button, migrate-collections
                # and a hand-run `kg-sync --all` all run THIS script.
                _record_context_triple(total_fail)
            else:
                # v0.2.92 D17: record the per-node failures as owed,
                # auto-retryable work — pre-fix, failed nodes were counted
                # (WP-B1) but NOTHING ever retried them.
                _emit_sync_failures_deferral(
                    PROJECT_ROOT, total_fail, run_kind="--all",
                    detail=(
                        f"{kg_tally.failed} knowledge node(s), "
                        f"{doc_tally.failed} doc(s)"
                    ),
                    failed_paths=_failed_paths(kg_tally, doc_tally),
                )
            # This exit code is READ, and by more than a shell. install.py's
            # v0.2.95 WP-4 carve-out advances the context triple
            # (`last_installed_active_embedding` + the two collection names)
            # only when a leg-(b) run exits 0, because a non-zero exit cannot
            # distinguish "one node failed" from "died early, most of the tree
            # never visited" — and stamping the second shape leaves previous-
            # model vectors in place permanently. Consequence, deliberate and
            # named in that comment (ship-gate MINOR-5): a PERMANENTLY failing
            # node keeps this non-zero, so every later `--update` re-enters leg
            # (b) and walks `--all` again. Bounded, not free: WP-5's active-slot
            # gate skips the embed for every node already current, so the repeat
            # is a fetch per node rather than a re-embed, and the owed work is on
            # the ledger as `kg_sync_failures_pending`. Do not "fix" that by
            # exiting 0 on partial success — the exit code is the only signal
            # install.py has, and softening it re-opens the silent state.
            sys.exit(0 if total_fail == 0 else 1)
        elif sys.argv[1] == "--all-docs":
            doc_tally = sync_all_docs(server)
            _kg_embed_model.after_walk(_fill_collections(), PROJECT_ROOT,
                                       embedding_service, full_tree=False)
            print(f"📊 Docs: {doc_tally.summary_fragment()}")
            _print_run_details(doc_tally, run_kind="--all-docs")
            # v0.2.92 D17: docs-only failures are owed work too. NO clear
            # on a clean docs-only run — it proves nothing about knowledge
            # nodes an earlier run failed on (narrow clear lives in --all).
            if doc_tally.failed:
                _emit_sync_failures_deferral(
                    PROJECT_ROOT, doc_tally.failed, run_kind="--all-docs",
                    detail=f"{doc_tally.failed} doc(s)",
                    failed_paths=_failed_paths(doc_tally),
                )
            sys.exit(0 if doc_tally.failed == 0 else 1)
        elif len(sys.argv) > 2 or (len(sys.argv) == 2 and not sys.argv[1].startswith("--")):
            # v0.2.42 CI-10: accept a list of file paths as positional args.
            # When multiple files are given, sync only those files rather than
            # the full tree — used by install.py's content-hash diff gate to
            # sync only the files that changed since the last install.
            # Single-file path (the original behaviour) also falls through here
            # when it has no `--` prefix.
            raw_args = sys.argv[1:]
            tally = SyncTally()
            for raw in raw_args:
                file_path, in_knowledge, in_docs = _classify_sync_target(raw)
                if in_knowledge:
                    outcome = sync_node(server, file_path)
                elif in_docs:
                    outcome = sync_doc(server, file_path)
                else:
                    # v0.2.89 BUG 3: name the resolved root + its source —
                    # the bare "not in knowledge/ or docs/" message was
                    # undiagnosable when the root itself was misrouted.
                    print(
                        f"ℹ️  {raw}: not under knowledge/ or an indexed docs "
                        f"folder (docs/, documents/, .claude/context/) of "
                        f"project root '{PROJECT_ROOT}' "
                        f"(source: {_PROJECT_ROOT_SOURCE}) — skipping"
                    )
                    outcome = SyncOutcome(
                        OUTCOME_EXCLUDED_SKIPPED,
                        to_posix_rel(raw),
                        "not under knowledge/ or an indexed docs folder of the "
                        "resolved project root",
                    )
                tally.add(outcome)

            _kg_embed_model.after_walk(_fill_collections(), PROJECT_ROOT,
                                       embedding_service, full_tree=False)
            if len(raw_args) > 1:
                print(f"📊 List: {tally.summary_fragment()}")
            # v0.2.95: the hook path repairs metadata too (a single edited
            # node resyncs through here), so it reports it the same way.
            _print_metadata_repair_report()
            _print_run_details(tally, run_kind="file list")
            # v0.2.92 D17: explicit-file sync failures (the kg-sync-on-edit
            # hook path) are owed work too. A clean list run clears ONLY when
            # it covered every path the CURRENT entry recorded as failed
            # (v0.2.107 — the narrow retry's paired clear); an entry that owes
            # the whole tree has no record and still needs a clean --all.
            if tally.failed:
                _emit_sync_failures_deferral(
                    PROJECT_ROOT, tally.failed, run_kind="file list",
                    detail=f"{tally.failed} sync target(s)",
                    failed_paths=_failed_paths(tally),
                )
            else:
                try:
                    from vco_lib.owed_work import settle_clean_sync_paths

                    settle_clean_sync_paths(PROJECT_ROOT, raw_args)
                except Exception as inner:  # noqa: BLE001 — best-effort
                    print(f"   (failed-path settle skipped: {inner})", file=sys.stderr)
            sys.exit(0 if tally.failed == 0 else 1)

    except Exception as e:
        print(f"❌ Fatal error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
    finally:
        try:
            server.close()
        except Exception:
            pass
        if embedding_service is not None:
            try:
                embedding_service.close()
            except Exception:
                pass


#: The one condition id this script owns. Named once so the emitter and the
#: paired clear can never drift apart (the v0.2.91 WP-B pairing).
_SYNC_NO_BACKEND_CID = "kg_sync_no_embedding_backend"

#: v0.2.92 D17: owed-work condition for per-node write FAILURES (distinct
#: from ``_SYNC_NO_BACKEND_CID``, which records the seed being SKIPPED
#: entirely). Registered in ``vco_lib/deferral_conditions.toml`` as
#: ``auto_retryable`` with ``retry_action = "retry:py:kg_seed"`` — a real
#: retry: the WP-H dispatcher re-runs this script's ``--all`` for the
#: project once the backend answers. Named once, same discipline.
_SYNC_FAILURES_CID = "kg_sync_failures_pending"

#: v0.2.101 item 4: owed-work condition for the SHARED-collection seed that
#: install.py enqueues (it used to block on it). Registered in
#: ``vco_lib/deferral_conditions.toml`` as ``auto_retryable`` with
#: ``retry_action = "retry:py:kg_seed_shared"``. The paired clear is HERE —
#: the run that targets the shared class is the only thing that proves the
#: shared seed landed, so the clear lives with that run. Named once.
_SYNC_SHARED_CID = "kg_sync_shared_pending"


def _clear_sync_deferral_no_backend(install_root: Path) -> None:
    """Resolve ``kg_sync_no_embedding_backend`` after a SUCCESSFUL tree sync.

    v0.2.91 WP-B (decision #12 — the NARROW clear home). Before this, the
    condition had no clear anywhere: not in install.py's owned set, not in the
    bundle reconcile map, no ``resolve_conditions`` site. A user could fix their
    backend, run a full successful sync, and the "KG sync skipped" entry stayed
    in their ledger forever — while its sibling ``kg_summary_no_backend``
    self-healed on its own success path (``embedding_service._clear_failure_deferral``).
    This is that missing pair.

    NARROW on purpose: only the end of a tree sync that FULLY succeeded clears
    it. "A backend is reachable again" is NOT the same claim as "the seed
    actually ran" — the entry says the seed was skipped, so only a completed
    seed may retire it. (Re-running the seed automatically when the backend
    returns is v0.2.91 WP-H's retry class, a separate mechanism.)

    Soft-fail: the sync's exit code must never depend on ledger bookkeeping.
    """
    try:
        from vco_lib.deferral_emit import resolve_conditions

        resolve_conditions(install_root, (_SYNC_NO_BACKEND_CID,))
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral clear failed: {inner})", file=sys.stderr)


def _emit_sync_deferral_no_backend(install_root: Path, exc: Exception) -> None:
    """Soft-fail deferral when no embedding backend is reachable at seed time.

    Adds an entry to ``<install_root>/.claude/context/UPDATE_DEFERRED.md``
    so install.py / the launcher can surface the issue. Idempotent (the
    emitter is last-write-wins per ``condition_id``). Soft-fail on any IO /
    import error — we're already in an error path.

    v0.2.91 WP-B: routed through the LOCKED emitter ``vco_lib.deferral_emit``.
    This was the LAST shipped writer still hand-rolling the raw
    ``DeferralReport.read/add_entry/write`` triplet that v0.2.83 WP-B1
    eliminated everywhere else — and the most dangerous place for it, because
    this script runs as a SUBPROCESS while install.py's own flow is live, so its
    unlocked read/write pair could interleave with ``finalize()``'s and drop
    entries. ``tests/test_deferral_registry_completeness_v0291.py`` now
    source-scans for that triplet so it cannot come back.
    """
    try:
        # Import locally because vco_lib is on sys.path now (added at top
        # of file), but the emitter isn't needed in the happy path — keep
        # it lazy.
        from vco_lib.deferral_emit import DeferralEntry, emit
        # Same laziness, same reason. The jsonl path is RESOLVED here rather
        # than restated: it moved out of ~/.claude in W7 and four shipped
        # scripts kept printing the old location.
        from vco_lib.embedding_fidelity import failures_jsonl_display_path
        from vco_lib.embed_outage import ollama_remedy

        entry = DeferralEntry(
            condition_id=_SYNC_NO_BACKEND_CID,
            title="KG sync skipped: no embedding backend reachable",
            detected=(
                "sync_knowledge_graph.py at install/seed time could not "
                "reach any configured embedding backend (the local model server / CodeEmbed / "
                f"OpenAI). Error: {exc}"
            ),
            why_deferred=(
                "Soft-fail policy: install must never block on transient "
                "service unavailability. Knowledge-graph search stays empty "
                "for this project until a sync run succeeds. This entry "
                "clears itself at the end of the next FULLY successful tree "
                "sync (`--all` with zero failures) — including the one the "
                "next `install.py --update` runs for you once a backend is "
                "reachable. Nothing else clears it: a backend simply being "
                "up again does not mean the seed ran. See "
                f"{failures_jsonl_display_path()} for the "
                "per-backend diagnostic written by EmbeddingService."
            ),
            command_to_apply=(
                "# Restore the embedding backend named by the error, then re-run the seed:\n"
                f"# If CodeEmbed is stopped: {_runtime_command_hint('start vco_code_embed')}\n"
                f"{ollama_remedy('the configured models', exc=exc)}\n"
                "python templates/scripts/sync_knowledge_graph.py --all"
            ),
            severity="warning",
            # v0.2.97: this used to list a maintainer-private
            # embedding-service node no install ships, so the deferral
            # promised a file the user cannot open. The facts live
            # inline above (why_deferred) and in the failures JSONL it
            # already points at; no curated node covers this topic.
            kg_node_refs=[],
        )
        emit(install_root, entry)
    except Exception as inner:
        # Soft-fail — don't escalate. The failure JSONL written by
        # NoEmbeddingBackendError already captures the diagnostic.
        print(f"   (deferral emit failed: {inner})", file=sys.stderr)


_FILL_COLLECTIONS: "Optional[List[str]]" = None


def _fill_collections() -> "List[str]":
    """The collections this run writes (v0.2.102 W6-I fill set): the
    project's KG, the shared KG when this project may write it, and the
    development collection. Resolved once per process (one access-matrix
    ask per run, also on the per-edit path)."""
    global _FILL_COLLECTIONS
    if _FILL_COLLECTIONS is None:
        names = [COLLECTION_NAME, DEV_COLLECTION_NAME]
        if (SHARED_COLLECTION_NAME and not _resolve_shared_kg_write_disabled()
                and _shared_write_matrix_allows(SHARED_COLLECTION_NAME)[0]):
            names.append(SHARED_COLLECTION_NAME)
        _FILL_COLLECTIONS = [n for n in names if n]
    return list(_FILL_COLLECTIONS)


def _clear_sync_failures_deferral(install_root: Path) -> None:
    """Resolve ``kg_sync_failures_pending`` after a FULLY successful tree sync.

    v0.2.92 D17 — the recovery half the field report was missing: ~210
    nodes existed as ``.md`` files with no Weaviate object and nothing ever
    retried them. The emit side (``_emit_sync_failures_deferral``) records
    the owed work as ``auto_retryable``; THIS narrow clear is its
    paired resolution, the same decision-#12 shape as
    ``_clear_sync_deferral_no_backend``: only the end of an ``--all`` run
    with ZERO failures proves the failed nodes from an earlier run actually
    landed, so only that run may retire the entry. A clean file-list or
    docs-only run proves nothing about those nodes and deliberately does
    not clear.

    Soft-fail: the sync's exit code must never depend on ledger bookkeeping.
    """
    try:
        from vco_lib.deferral_emit import resolve_conditions

        resolve_conditions(install_root, (_SYNC_FAILURES_CID,))
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral clear failed: {inner})", file=sys.stderr)
        return
    try:
        from vco_lib.owed_work import forget_failed_sync_paths

        forget_failed_sync_paths(install_root)
    except Exception:  # noqa: BLE001 — bookkeeping is best-effort
        pass


def _record_context_triple(failures: int) -> None:
    """Record the context this whole-tree run embedded against (v0.2.101).

    Called from the ``--all`` success path, and *failures* is the run's REAL
    per-node failure count — passed in rather than assumed zero, so the RULE in
    ``vco_lib.kg_context_triple.certified_from_run`` refuses a failing run by
    itself. (Placement inside the ``total_fail == 0`` branch is a second guard,
    not the only one: a call moved out of the branch must not record.) The rest
    of the rule: whole-tree, a POSITIVELY RESOLVED collection (a run that fell
    back to the literal ``"KnowledgeGraph"`` proved a pass over a class nobody
    reads), the tree being the ORCHESTRATOR ROOT's, and no shared-target marker.

    The profile comes from this process's own env / launcher.db tier
    (``active_embedding_profile``), so a child spawned by the launcher or by hand
    records the same value an install-spawned one does.

    Soft-fail: bookkeeping must never change a sync's exit code.
    """
    try:
        import os as _os

        from vco_lib.kg_context_triple import SHARED_SEED_ENV, record_from_run
        from vco_lib.orchestrator_identity import is_orchestrator_clone

        record_from_run(
            whole_tree=True,
            failures=failures,
            kg_collection_resolved=_KG_COLLECTION_RESOLVED,
            # SF-1: the row is machine-global and install.py compares it for the
            # ROOT's seed — a registered project's own `--all` must leave it be.
            orchestrator_root=is_orchestrator_clone(PROJECT_ROOT),
            # A shared-targeted pass says nothing about the per-project context.
            shared_targeted=_os.environ.get(SHARED_SEED_ENV) == "1",
            kg_collection=COLLECTION_NAME,
            shared_kg_collection=SHARED_COLLECTION_NAME,
        )
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (context-triple record failed: {inner})", file=sys.stderr)


def _targets_shared_collection() -> bool:
    """Did THIS run seed the SHARED class rather than the project's own?

    v0.2.101 item 4 — the gate on ``_clear_shared_seed_deferral``. True only
    when a shared class is configured AND the run's effective target IS that
    class (which is what ``KG_COLLECTION=<shared>`` in the child env produces).
    A normal project run targets its own class and must clear nothing.
    """
    return bool(SHARED_COLLECTION_NAME) and COLLECTION_NAME == SHARED_COLLECTION_NAME


def _clear_shared_seed_deferral(install_root: Path) -> None:
    """Resolve ``kg_sync_shared_pending`` after a successful SHARED-collection
    tree sync (v0.2.101 item 4).

    install.py enqueues the shared seed instead of blocking on it, so the owed
    work needs a paired resolution — and THIS run is the only thing that proves
    it: the entry says "the project's knowledge/ has not been pushed into the
    shared class yet", and only an ``--all`` run that TARGETED that class with
    ZERO failures retires it. A normal project run does not target the shared
    class, so it deliberately does not clear (the same narrow-clear shape as
    ``_clear_sync_failures_deferral``).

    Soft-fail: the sync's exit code must never depend on ledger bookkeeping.
    """
    try:
        from vco_lib.deferral_emit import resolve_conditions

        resolve_conditions(install_root, (_SYNC_SHARED_CID,))
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral clear failed: {inner})", file=sys.stderr)


def _emit_sync_failures_deferral(
    install_root: Path,
    failed: int,
    run_kind: str,
    detail: str = "",
    failed_paths: "Sequence[str]" = (),
) -> None:
    """Record per-node write FAILURES as owed, auto-retryable work (D17).

    Fired at the end of any run shape (``--all``, ``--all-docs``, file
    list) whose tally counted at least one ``OUTCOME_FAILED``. The entry
    names the failure count; its registry row
    (``kg_sync_failures_pending``) declares ``retry_action =
    "retry:py:kg_seed"`` so the WP-H retry dispatcher re-runs this
    script's ``--all`` for this project on its own — the retry this
    defect never had. Last-write-wins per condition_id: a later failing
    run refreshes the count rather than stacking entries.

    v0.2.107 (A-003): the entry's failed PATHS are recorded beside it
    (``vco_lib.owed_work.record_sync_failures``), so the retry re-syncs only
    those files; a whole-tree entry (no record) still gets ``--all``.

    Soft-fail on any IO / import error — the run's own exit code and
    ``_print_run_details`` output already carry the failure facts.
    """
    prior = (False, None)
    try:
        from vco_lib.owed_work import failed_paths_state

        prior = failed_paths_state(install_root)
    except Exception:  # noqa: BLE001 — no record ⇒ the retry walks the tree
        pass
    try:
        from vco_lib.deferral_emit import DeferralEntry, emit

        breakdown = f" ({detail})" if detail else ""
        entry = DeferralEntry(
            condition_id=_SYNC_FAILURES_CID,
            title=(
                f"KG sync left {failed} node(s)/doc(s) unsynced — retry pending"
            ),
            detected=(
                f"A `{run_kind}` sync run finished with {failed} per-node "
                f"write failure(s){breakdown}. Those files exist on disk but "
                f"have no Weaviate object — they are invisible to KG "
                f"retrieval until a later sync succeeds. The failing paths "
                f"and reasons are named in this run's output and its "
                f"kg-sync log."
            ),
            why_deferred=(
                "Soft-fail policy: a tree sync never aborts on per-node "
                "errors — one failed write must not block the rest of the "
                "tree. This entry records the owed work so it is retried "
                "instead of forgotten: the condition is auto-retryable, and "
                "VCO's background owed-work worker re-syncs the files that "
                "failed (the whole tree only when the failed files were not "
                "recorded) once Weaviate and the embedding backend answer. "
                "It clears when a sync covering every failed file finishes "
                "with no failure, or at the end of the next FULLY successful "
                "`--all` tree sync."
            ),
            command_to_apply=(
                "# Re-run the tree sync (content-hash gated — unaffected nodes skip):\n"
                "python templates/scripts/sync_knowledge_graph.py --all"
            ),
            severity="warning",
        )
        emit(install_root, entry)
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (deferral emit failed: {inner})", file=sys.stderr)
        return
    try:
        from vco_lib.owed_work import record_sync_failures

        record_sync_failures(install_root, list(failed_paths),
                             whole_tree=run_kind == "--all", prior=prior)
    except Exception as inner:  # noqa: BLE001 — bookkeeping is best-effort
        print(f"   (failed-path record skipped: {inner})", file=sys.stderr)


def _failed_paths(*tallies: "SyncTally") -> "List[str]":
    """The paths a run FAILED on (v0.2.107), for the failed-path record."""
    return [o.path for t in tallies for o in t.records
            if o.status == OUTCOME_FAILED and o.path]


if __name__ == "__main__":
    main()
