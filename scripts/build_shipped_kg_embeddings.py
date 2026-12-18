#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Release tool: build + verify the pre-shipped KG-embedding sidecars (§8.2).

Generates ``templates/knowledge/.node_embeddings.<slot>.json`` — one file per
named-vector slot — holding pre-computed embedding vectors for every bundled
curated KG node, so a 3rd-party install INGESTS them at seed time instead of
re-embedding all ~115 nodes locally (the arctic-on-CPU install-hang class).
The ingest plumbing shipped in v0.2.70 (``sync_knowledge_graph.py``,
today ``_shipped_rows_for``); v0.2.89 ships the DATA
for the two canonical local slots (``qwen3_embed`` + ``arctic2_embed``).

HASH SCHEME — the one non-negotiable detail
-------------------------------------------
The sidecar's ``nodes`` map is keyed by the node's STORAGE-LAYER content
signature: ``_content_signature_excluding_updated`` from
``templates/scripts/sync_knowledge_graph.py`` — the FULL 64-hex sha256 of
(frontmatter minus the ``updated:`` line + body). This is deliberately
DISTINCT from the summary sidecar's key (``.node_formats.json`` uses
``sha256(full text)[:16]``). Shipping data keyed by the 16-hex summary hash
would be a silent 100 % ingest miss (the 2026-07-20 hash-scheme-mismatch
incident class), so this tool IMPORTS the real function from the sync script
(never a re-implementation) and a parity test
(``tests/test_v0289_shipped_kg_embeddings.py``) locks generator-key ==
sync-lookup-key.

Chunk decision — replicated from ``sync_node``
----------------------------------------------
Per slot, the chunk layout mirrors what an install ACTIVE on that slot's
model would produce: ``TokenCounter.count_tokens(full file text) <=
chunking_preset_for_model(model_id).max`` → one chunk embedding the FULL
file text; otherwise ``Chunker.for_model(model_id).chunk_text(...)`` and one
vector per ``chunk.content`` (``chunk_num`` 1-indexed, matching
``_shipped_rows_for``). Note the layouts legitimately DIFFER per slot
(since v0.2.106 qwen3's preset max is 4 890 units; arctic2's is 1 766 — a
number of larger nodes are multi-chunk in the arctic sidecar only). The ingest-side
chunk-count guard turns any residual mismatch into a conservative
compute-locally fallback, never a bad ingest.

Backend — LOUD-FAIL by design
-----------------------------
This is a RELEASE tool, not a client path: the per-slot embedding backend is
REQUIRED. The service is constructed directly with the explicit
``--model`` (never ``EmbeddingService.for_project()``, whose env/launcher.db
resolution could silently substitute a different model), the model→slot
mapping is cross-checked against ``TEXT_SLOT_MAP``, and an unreachable
backend / missing model / wrong-dim vector aborts with a non-zero exit.

Refused chunks — split, never cut (v0.2.106)
--------------------------------------------
The chunk gate counts tokens at ~4 chars/token, so token-DENSE content (JSON,
tables, LaTeX, CJK) can pass it yet exceed the model's real window; the server
then refuses the over-window embed (HTTP 400, the contract Ollama's
``truncate: false`` gave). This tool used to ship
a LEADING-WINDOW vector for such a chunk (34 of 188 arctic chunks at the
v0.2.106 chunker revision). It now embeds through the SAME row driver as
kg-sync and the MCP store (``vco_lib.embed_split.embed_rows``): a refused
chunk is split at its best boundary nearest the middle and both halves are
embedded, recursively, so it ships as several rows, each embedded whole. The
entry's ``splits`` map records the lengths of those pieces per plan chunk, and
the ingest rebuilds the same rows from it. A piece still refused at the split
floor aborts the build (loud-fail).

Output schema (v0.2.70 ``schema_version`` 1; ``chunker_revision`` v0.2.106)
---------------------------------------------------------------------------
``{"schema_version": 1, "slot", "model_id", "dim", "chunker_revision",
"nodes": {<sig>:
{"total_chunks": N, "chunks": [{"chunk_num": 1..N, "vector": [...]}],
"splits": {"<plan chunk, 1-based>": [<piece lengths>]}}}}`` — ``N`` counts
ROWS (plan chunks plus split pieces); ``splits`` is present only when a chunk
was split.
Floats are rounded to 7 significant decimals (cosine impact ≪ 1e-6); the
file is written atomically via ``vco_lib.atomic.atomic_write_text``.

Usage
-----
    # Regenerate BOTH canonical slot files (needs the local model server serving
    # qwen3-embedding:0.6b AND snowflake-arctic-embed2), then self-verify:
    python scripts/build_shipped_kg_embeddings.py

    # Regenerate one slot (model defaults to the slot's canonical model):
    python scripts/build_shipped_kg_embeddings.py \
        --slot qwen3_embed --model qwen3-embedding:0.6b
    python scripts/build_shipped_kg_embeddings.py \
        --slot arctic2_embed --model snowflake-arctic-embed2:latest

    # PRE-TAG GATE (no backend needed): assert every current template
    # node's signature is covered in BOTH slot files with the right chunk
    # counts. Non-zero exit on any gap → wire this into the pre-tag battery:
    python scripts/build_shipped_kg_embeddings.py --verify

Env: ``LOCAL_MODELS_URL`` overrides the backend URL (default
``http://localhost:11435``; the pre-v0.2.111 ``OLLAMA_URL`` is read as a
fallback until v0.2.112).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_KNOWLEDGE = REPO_ROOT / "templates" / "knowledge"
SYNC_SCRIPT_PATH = REPO_ROOT / "templates" / "scripts" / "sync_knowledge_graph.py"

# vco_lib lives at the repo root; weaviate_mcp (chunking presets) under
# claude_mcp_servers/. Both are editable-installed on a healthy install, but
# a release checkout may run this tool from a bare venv — pin the repo's own
# copies so generator and sync script resolve the SAME source either way.
for _p in (REPO_ROOT, REPO_ROOT / "claude_mcp_servers"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# Mirror of sync_knowledge_graph.py::sync_all_nodes EXCLUDED_FILES — the two
# reference docs are never synced/embedded as nodes, so they ship no vectors.
EXCLUDED_BASENAMES = frozenset({"TAG_HIERARCHY.md", "VOCABULARY.md"})

#: Canonical slot → model for the shipped sidecars. The arctic model id
#: matches ``vco_lib.embedding_service.ARCTIC_SECONDARY_MODEL`` (the model
#: the dual-write secondary fan-out uses), so shipped arctic vectors live in
#: the same embedding space the compute path would populate.
DEFAULT_SLOT_MODELS: Dict[str, str] = {
    "qwen3_embed": "qwen3-embedding:0.6b",
    "arctic2_embed": "snowflake-arctic-embed2:latest",
}

_SIG_HEX_LEN = 64  # full sha256 hexdigest — NOT the 16-hex summary hash

_sync_mod = None


def _sync_module():
    """Load templates/scripts/sync_knowledge_graph.py by path (cached).

    The signature function and the chunking classes are taken FROM the sync
    script so the generator can never drift from the ingest side. Loud-fail:
    a broken import means a broken checkout/venv — surface it, don't degrade
    (per the vco_lib loud-fail rule).
    """
    global _sync_mod
    if _sync_mod is None:
        # Keep the module import hermetic: short-circuit the vct-hub
        # collection resolver (we never touch Weaviate from this tool).
        os.environ.setdefault("VCT_DISABLE_HUB_RESOLVER", "1")
        spec = importlib.util.spec_from_file_location(
            "_shipped_embed_sync_kg", SYNC_SCRIPT_PATH
        )
        if spec is None or spec.loader is None:  # pragma: no cover (defensive)
            raise RuntimeError(f"cannot load sync script at {SYNC_SCRIPT_PATH}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_shipped_embed_sync_kg"] = mod
        spec.loader.exec_module(mod)
        _sync_mod = mod
    return _sync_mod


def content_signature(text: str) -> str:
    """The sidecar lookup key — DELEGATES to the sync script's function.

    ``_content_signature_excluding_updated``: full 64-hex sha256 of
    (frontmatter minus ``updated:`` line + body). Never re-implement this
    here — the parity test pins this delegation.
    """
    return _sync_module()._content_signature_excluding_updated(text)


def current_chunker_revision() -> str:
    """The live ``_CHUNKER_REVISION`` — the same module ``chunk_plan`` plans with."""
    from weaviate_mcp.chunking import _CHUNKER_REVISION

    return _CHUNKER_REVISION


def chunk_plan(content: str, model_id: str) -> List[Tuple[int, str]]:
    """Reproduce ``sync_node``'s chunk decision for *content* under *model_id*.

    Returns ``[(chunk_num, chunk_text), ...]`` with ``chunk_num`` 1-indexed:

      * single-chunk (token count <= the model preset's max): ONE entry whose
        text is the FULL file content — exactly what the single-object path
        embeds (``_build_vector_arg(server, content)``);
      * multi-chunk: ``Chunker.for_model(model_id).chunk_text(content)`` and
        one entry per ``chunk.content`` (the stripped chunk text the
        multi-chunk insert loop embeds), ``chunk_num = chunk.chunk_number+1``.

    W8 (v0.2.92 wiring audit): this is the THIRD producer of the same plan
    (the MCP ``store_knowledge_node`` write and kg-sync's ``_plan_for`` are
    the other two), and a sidecar planned differently from what the consumer
    stores is a sidecar that never ingests. So it calls the ONE shared
    computation they call, ``weaviate_mcp.kg_chunk_plan.plan_node_chunks`` —
    not the primitives underneath it, which is how the previous version
    could drift while still looking correct. ``tests/test_v0292_chunk_plan_
    shared.py`` pins the output against the primitives directly, so the
    delegation cannot silently change the answer.

    ``chunk_plan`` takes a bare ``model_id`` rather than kg-sync's live
    ``server`` (this tool has none; it iterates known shipped slot model
    ids, which are never empty) — the shared function's own signature.
    """
    from weaviate_mcp.kg_chunk_plan import plan_node_chunks

    plan = plan_node_chunks(
        content, model_id, source_id="shipped-embeddings-plan", metadata={},
    )
    if plan.is_single:
        return [(1, content)]
    return [(c.chunk_number + 1, c.content) for c in plan.chunks]


def iter_shipped_nodes() -> List[Path]:
    """Every current INGESTABLE template node, sorted.

    Mirrors the consumer side exactly:

      * ``sync_all_nodes`` EXCLUDED_FILES (TAG_HIERARCHY.md / VOCABULARY.md
        are reference docs, never embedded);
      * ``sync_node``'s archived skip — nodes whose frontmatter ``status``
        is archived/deprecated/superseded (or whose path holds an archive
        segment) are NEVER embedded by sync, so shipping vectors for them
        would be dead data no install can ingest. The predicate is the
        IMPORTED ``_is_archived_node`` (fed the parsed frontmatter, same as
        sync_node's defence-in-depth second check) — never a local copy.
    """
    mod = _sync_module()
    out: List[Path] = []
    for p in sorted(TEMPLATES_KNOWLEDGE.rglob("*.md")):
        if p.name in EXCLUDED_BASENAMES:
            continue
        frontmatter, _body = mod.parse_frontmatter(p.read_text(encoding="utf-8"))
        if mod._is_archived_node(p, frontmatter=frontmatter or {})[0]:
            continue
        out.append(p)
    return out


def sidecar_path(slot: str) -> Path:
    return TEMPLATES_KNOWLEDGE / f".node_embeddings.{slot}.json"


def _round7(x: float) -> float:
    """Round to 7 significant decimals (≈10 B/number in JSON, §8.3)."""
    v = float(f"{float(x):.7g}")
    if not math.isfinite(v):
        raise ValueError(f"non-finite vector component: {x!r}")
    return v


def _row_embed_fn(
    embed_fn: Callable[[str], List[float]], model_id: str
) -> Callable[[str], List[float]]:
    """``embed_fn`` as the row driver needs it: a refusal is a ChunkOverflowError.

    The real ``EmbeddingService.embed_text`` already raises it inside the row
    driver's scope; an injected embedder (tests, a bare adapter) raises the
    backend's own overflow error, which the ONE detector
    (``embedding_service._is_context_overflow_error``) recognises here.
    Every other error propagates untouched (loud-fail).
    """
    from vco_lib.embed_split import ChunkOverflowError
    from vco_lib.embedding_service import _is_context_overflow_error

    def _fn(text: str) -> List[float]:
        try:
            return embed_fn(text)
        except ChunkOverflowError:
            raise
        except Exception as exc:  # noqa: BLE001 — typed when an overflow, else re-raised
            if _is_context_overflow_error(exc):
                raise ChunkOverflowError(model_id, len(text), str(exc)) from exc
            raise

    return _fn


def expected_rows(content: str, model_id: str, entry: dict) -> Optional[List[str]]:
    """The row texts an install rebuilds for *content* from a sidecar *entry*.

    The plan (``chunk_plan``) with the entry's ``splits`` applied — the SAME
    ``vco_lib.embed_split.apply_row_layout`` the ingest side calls. None when
    the layout does not describe this plan.
    """
    from vco_lib.embed_split import apply_row_layout

    plan_texts = [text for _num, text in chunk_plan(content, model_id)]
    rows = apply_row_layout(plan_texts, entry.get("splits") or {})
    if rows is None:
        return None
    return [text for _src, text in rows]


def build_slot_data(
    slot: str,
    model_id: str,
    embed_fn: Callable[[str], List[float]],
    dim: int,
    *,
    progress: bool = True,
) -> dict:
    """Build the sidecar dict for *slot* by embedding every current node.

    ``embed_fn`` is injectable for tests; the real path is
    ``EmbeddingService.embed_text``. Every vector is validated (length ==
    *dim*, finite floats) BEFORE rounding — a wrong-dim or NaN vector aborts
    the build (release tool: loud-fail, never ship bad data).

    v0.2.106 (split on refusal): the rows are embedded through the SAME row
    driver kg-sync and the MCP store use (``vco_lib.embed_split.embed_rows``),
    so a plan chunk the model refuses whole ships as several rows, each
    embedded whole — no shipped vector is a leading window any more. The
    entry's ``splits`` records which plan chunks were split and the lengths
    of their pieces (``row_layout``); the ingest rebuilds the identical row
    texts from it. An entry without ``splits`` is one row per plan chunk.
    """
    from vco_lib.embed_split import embed_rows, row_layout

    row_fn = _row_embed_fn(embed_fn, model_id)
    nodes: Dict[str, dict] = {}
    files = iter_shipped_nodes()
    n_chunks_total = 0
    split_nodes: List[str] = []
    for i, node in enumerate(files, 1):
        rel = node.relative_to(TEMPLATES_KNOWLEDGE).as_posix()
        text = node.read_text(encoding="utf-8")
        sig = content_signature(text)
        if sig in nodes:
            # Two byte-equivalent nodes (mod `updated:` line) share one
            # signature — one entry serves both at ingest time.
            if progress:
                print(f"  [{i}/{len(files)}] {rel} — duplicate signature, reusing entry")
            continue
        plan = chunk_plan(text, model_id)
        rows = embed_rows([chunk_text for _num, chunk_text in plan], row_fn)
        chunks_out: List[dict] = []
        for row_num, row in enumerate(rows, 1):
            vec = row.payload
            label = f"{rel} row {row_num}"
            if not isinstance(vec, list) or len(vec) != dim:
                raise RuntimeError(
                    f"{label}: backend returned "
                    f"{len(vec) if isinstance(vec, list) else type(vec).__name__} "
                    f"values, expected dim={dim} — refusing to ship"
                )
            chunks_out.append(
                {"chunk_num": row_num, "vector": [_round7(x) for x in vec]}
            )
        entry: dict = {"total_chunks": len(chunks_out), "chunks": chunks_out}
        layout = row_layout(rows)
        if layout:
            entry["splits"] = layout
            split_nodes.append(
                f"{rel}: {len(plan)} plan chunk(s) -> {len(rows)} rows"
            )
        nodes[sig] = entry
        n_chunks_total += len(chunks_out)
        if progress:
            print(
                f"  [{i}/{len(files)}] {rel} ({len(plan)} chunk(s), "
                f"{len(rows)} row(s))",
                flush=True,
            )

    if progress:
        print(f"  → {len(nodes)} node entries, {n_chunks_total} row vectors")
        if split_nodes:
            print(
                f"  ✂️  {len(split_nodes)} node(s) had a chunk the model refused "
                f"whole; shipped as extra rows (nothing cut off):"
            )
            for label in split_nodes:
                print(f"       - {label}")
    return {
        "schema_version": 1,
        "slot": slot,
        "model_id": model_id,
        "dim": dim,
        # v0.2.106: the chunker revision the plans above were made under. The
        # ingest side refuses a sidecar naming any other revision (a chunker
        # change can move boundaries while keeping the chunk COUNT, which the
        # per-entry count guard cannot see).
        "chunker_revision": current_chunker_revision(),
        "nodes": nodes,
    }


def render_sidecar_json(data: dict) -> str:
    """Compact, deterministic JSON (float noise is the whole file — no indent)."""
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False) + "\n"


def place_model_command(model_id: str, *, install_root=None, row: Any = None) -> str:
    """The command that places ONE model for VCO's local model server (llama.cpp)
    and makes the server read it.

    ``python -m vco_lib.embedding_pull_plan ensure`` places the MACHINE's plan,
    which need not hold the model this run asks for (an explicit ``--model``, or
    arctic while its secondary opt-in is off). The per-model path is
    ``python -m vco_lib.local_model_server.provision``. The destination is the
    directory the shipped resolver answers for THIS install
    (:func:`vco_lib.local_model_server.provision_wire.models_dir_as_installed`:
    an install's ``VCT_LOCAL_MODELS_SOURCE``, else ``<vct root>/local-models``
    under ``VCT_STATE_DIR``), never a typed path; the reload instruction follows
    the endpoint row's recorded backend (:func:`vco_lib.local_models_ops.reload_hint`).
    """
    from vco_lib.local_model_server import provision_wire
    from vco_lib.local_models_ops import reload_hint

    root = Path(install_root) if install_root is not None else REPO_ROOT
    dest = (provision_wire.models_dir_as_installed(root / "infrastructure")
            or provision_wire.default_local_models_dir())
    return (f"`python -m vco_lib.local_model_server.provision --model {model_id} --dest {dest}`, "
            f"then {reload_hint(root, row)}")


def backend_unreachable_message(model_id: str, url: str, *, row: Any = None) -> str:
    """The exit text when the embedding backend does not answer: start it, and
    place THIS model if it is not on it yet."""
    return (
        f"❌ embedding backend unreachable at {url} for model "
        f"{model_id!r}. This is a RELEASE tool: the backend is REQUIRED "
        f"(start the local model server; if {model_id!r} is not on it yet, "
        f"place it: {place_model_command(model_id, row=row)})."
    )


def preflight_failure_message(model_id: str, url: str, exc: BaseException, *,
                              row: Any = None) -> str:
    """The exit text when the preflight embed fails: the model is usually not
    placed yet — the remedy names how, and the reload once."""
    return (
        f"❌ preflight embed failed for model {model_id!r} at {url}: "
        f"{exc}\n   (is the model placed for the local model server? "
        f"{place_model_command(model_id, row=row)})"
    )


def _build_embedding_service(slot: str, model_id: str, *, row: Any = None):
    """Construct the per-slot EmbeddingService with LOUD preflight checks.

    Direct construction (NOT ``for_project()``): the model must be exactly
    the one requested — env / launcher.db resolution substituting a
    different model here would ship vectors in the wrong embedding space.
    """
    from vco_lib.embedding_service import (
        DEFAULT_CODE_EMBED_URL,
        DEFAULT_TEXT_MODEL,
        EmbeddingService,
    )
    from vco_lib.local_model_server.endpoint import base_url

    ollama_url = base_url()
    svc = EmbeddingService(
        project_root=REPO_ROOT,
        ollama_url=ollama_url,
        code_embed_url=DEFAULT_CODE_EMBED_URL,
        text_model_id=model_id,
        code_model_id=DEFAULT_TEXT_MODEL,  # unused — text path only
        openai_api_key="",  # local slots only; never touch OpenAI here
    )
    if svc.text_vector_slot != slot:
        raise SystemExit(
            f"❌ --model {model_id!r} maps to slot {svc.text_vector_slot!r}, "
            f"not {slot!r} (TEXT_SLOT_MAP) — refusing to build a cross-model sidecar"
        )
    if not svc.text_backend_ready():
        raise SystemExit(backend_unreachable_message(model_id, ollama_url, row=row))
    # Preflight embed: proves the MODEL is actually present (reachability
    # alone doesn't) and that the returned dim matches the slot map.
    try:
        probe = svc.embed_text("shipped-kg-embeddings preflight probe")
    except Exception as exc:
        raise SystemExit(preflight_failure_message(model_id, ollama_url, exc, row=row))
    if len(probe) != svc.text_dim:
        raise SystemExit(
            f"❌ model {model_id!r} returned {len(probe)}-dim vectors but the "
            f"slot map says {svc.text_dim} — slot/dim drift, refusing to ship"
        )
    return svc


def generate_slot(slot: str, model_id: str) -> Path:
    """Embed every current node for *slot* and atomically write its sidecar."""
    from vco_lib.atomic import atomic_write_text
    from vco_lib.local_models_ops import _machine_ollama_row

    print(f"🔨 building {sidecar_path(slot).name} (model={model_id}) …", flush=True)
    row = _machine_ollama_row(None)
    svc = _build_embedding_service(slot, model_id, row=row)
    try:
        data = build_slot_data(slot, model_id, svc.embed_text, svc.text_dim)
    finally:
        try:
            svc.close()
        except Exception:
            pass
    path = sidecar_path(slot)
    atomic_write_text(path, render_sidecar_json(data))
    # atomic_write_text's mkstemp leaves 0600; shipped template data is
    # world-readable like its siblings (git normalizes to 644 anyway).
    try:
        path.chmod(0o644)
    except OSError:
        pass
    size = path.stat().st_size
    print(f"✅ wrote {path} ({size:,} bytes, {len(data['nodes'])} nodes)")
    return path


def verify_slots(slot_models: Optional[Dict[str, str]] = None) -> List[str]:
    """Assert every current template node is covered in every slot file.

    Returns a list of problem strings (empty == green). Backend-free — this
    is the pre-tag gate leg (``--verify``). Checks per slot file:

      * present + parseable + schema_version 1 + slot field == filename slot;
      * ``model_id`` maps to this slot via TEXT_SLOT_MAP and ``dim`` matches;
      * EVERY current node's signature has an entry whose row count equals
        the rows the ingest side would rebuild — the chunk plan with the
        entry's ``splits`` applied (the goes-red-on-unregenerated-edit
        invariant; a layout that does not fit the plan is a problem too);
      * chunk_nums are exactly 1..N, every vector has ``dim`` finite floats;
      * no stale orphan entries (signatures matching no current node).
    """
    from vco_lib.embedding_service import _resolve_text_slot

    problems: List[str] = []
    for slot, default_model in (slot_models or DEFAULT_SLOT_MODELS).items():
        path = sidecar_path(slot)
        name = path.name
        if not path.is_file():
            problems.append(
                f"{name}: MISSING — regenerate with "
                f"`python scripts/build_shipped_kg_embeddings.py`"
            )
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{name}: unreadable/unparseable ({exc})")
            continue
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            problems.append(f"{name}: schema_version != 1")
            continue
        if data.get("slot") != slot:
            problems.append(
                f"{name}: slot field {data.get('slot')!r} != {slot!r} "
                f"(the file-level slot guard would reject this at ingest)"
            )
        if data.get("chunker_revision") != current_chunker_revision():
            problems.append(
                f"{name}: chunker_revision {data.get('chunker_revision')!r} != "
                f"{current_chunker_revision()!r} — the ingest guard would ignore "
                f"the whole file; regenerate with "
                f"`python scripts/build_shipped_kg_embeddings.py`"
            )
        model_id = data.get("model_id") or default_model
        map_slot, map_dim = _resolve_text_slot(model_id)
        if map_slot != slot:
            problems.append(
                f"{name}: model_id {model_id!r} maps to slot {map_slot!r}, "
                f"not {slot!r} — cross-model data"
            )
            continue
        if data.get("dim") != map_dim:
            problems.append(
                f"{name}: dim {data.get('dim')!r} != {map_dim} for {model_id!r}"
            )
        nodes = data.get("nodes")
        if not isinstance(nodes, dict) or not nodes:
            problems.append(f"{name}: nodes map missing/empty")
            continue

        current_sigs: set = set()
        for node in iter_shipped_nodes():
            rel = node.relative_to(TEMPLATES_KNOWLEDGE).as_posix()
            text = node.read_text(encoding="utf-8")
            sig = content_signature(text)
            current_sigs.add(sig)
            entry = nodes.get(sig)
            if not isinstance(entry, dict):
                problems.append(
                    f"{name}: no entry for {rel} (sig {sig[:12]}…) — node "
                    f"edited without regenerating? Run "
                    f"`python scripts/build_shipped_kg_embeddings.py`"
                )
                continue
            expected = expected_rows(text, model_id, entry)
            if expected is None:
                problems.append(
                    f"{name}: {rel} split layout {entry.get('splits')!r} does "
                    f"not describe the current chunk plan — regenerate"
                )
                continue
            chunks = entry.get("chunks")
            if not isinstance(chunks, list) or len(chunks) != len(expected):
                problems.append(
                    f"{name}: {rel} ships "
                    f"{len(chunks) if isinstance(chunks, list) else 'malformed'} "
                    f"row(s), ingest expects {len(expected)} — regenerate"
                )
                continue
            if entry.get("total_chunks") != len(chunks):
                problems.append(f"{name}: {rel} total_chunks != len(chunks)")
            nums = sorted(
                c.get("chunk_num") for c in chunks if isinstance(c, dict)
            )
            if nums != list(range(1, len(chunks) + 1)):
                problems.append(f"{name}: {rel} chunk_nums {nums} != 1..{len(chunks)}")
                continue
            for c in chunks:
                vec = c.get("vector")
                if (
                    not isinstance(vec, list)
                    or len(vec) != map_dim
                    or not all(
                        isinstance(x, (int, float)) and math.isfinite(x) for x in vec
                    )
                ):
                    problems.append(
                        f"{name}: {rel} chunk {c.get('chunk_num')} vector "
                        f"malformed (len/dim/finite check failed)"
                    )
                    break

        orphans = set(nodes) - current_sigs
        if orphans:
            problems.append(
                f"{name}: {len(orphans)} stale orphan entr"
                f"{'y' if len(orphans) == 1 else 'ies'} (signature matches no "
                f"current node) — regenerate to prune"
            )
    return problems


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Build/verify the shipped KG-embedding sidecars "
        "(templates/knowledge/.node_embeddings.<slot>.json)."
    )
    ap.add_argument(
        "--slot",
        choices=sorted(DEFAULT_SLOT_MODELS),
        help="generate ONE slot (default: generate all canonical slots)",
    )
    ap.add_argument(
        "--model",
        help="embedding model id for --slot (default: the slot's canonical model)",
    )
    ap.add_argument(
        "--verify",
        action="store_true",
        help="verify-only (no backend needed): every current node covered in "
        "every canonical slot file — the pre-tag gate leg",
    )
    args = ap.parse_args(argv)

    if args.verify:
        if args.slot or args.model:
            ap.error("--verify takes no --slot/--model (it checks all canonical slots)")
        problems = verify_slots()
        if problems:
            print("❌ shipped-embeddings verification FAILED:", file=sys.stderr)
            for p in problems:
                print(f"   - {p}", file=sys.stderr)
            return 2
        n_slots = len(DEFAULT_SLOT_MODELS)
        n_nodes = len(iter_shipped_nodes())
        print(f"✅ shipped embeddings verified: {n_nodes} nodes covered in "
              f"{n_slots} slot sidecars")
        return 0

    if args.model and not args.slot:
        ap.error("--model requires --slot")

    if args.slot:
        targets = {args.slot: args.model or DEFAULT_SLOT_MODELS[args.slot]}
    else:
        targets = dict(DEFAULT_SLOT_MODELS)

    for slot, model_id in targets.items():
        generate_slot(slot, model_id)

    # Self-check: a just-generated set must verify green (full-slot runs
    # only — a single-slot regen may legitimately leave the OTHER file stale
    # until its own regen, which --verify at pre-tag will still catch).
    if not args.slot:
        problems = verify_slots()
        if problems:
            print("❌ post-generation verification FAILED:", file=sys.stderr)
            for p in problems:
                print(f"   - {p}", file=sys.stderr)
            return 2
        print("✅ post-generation verification passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
