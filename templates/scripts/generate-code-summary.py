#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Generate LLM summaries for CODE entities → `.claude/.code_formats.json`.

v0.2.73 M2 — the code analogue of ``generate-kg-summary.py``: the code
`summary` render tier had only ``signature + doc`` or a raw body snippet;
this sidecar gives it a real LLM ``one_liner`` + ``summary`` (+ per-chunk
summaries for multi-chunk entities). Consumed by the MCP/CLI renderer
(`server.py::_get_code_format`, T-RENDER).

Sidecar contract (FROZEN v1 — plan §3 D1; the consumer codes against this):
  * Path: ``<project-root>/.claude/.code_formats.json``.
  * Key: ``f"{file_path}::{full_name}"`` (composite — bare full_name
    collides across files; F-KEY).
  * Entry: ``{full_name, file_path, collection, one_liner, summary,
    generated_at, content_hash, backend, model}`` + optional ``total_chunks`` /
    (``model`` is additive since v0.2.112: the model the backend asked for;
    older entries lack it and stay current) /
    ``chunk_summaries`` (multi-chunk entities only). ``collection`` is the
    BASE class ("CodeFunction" / "CodeClass"). ``content_hash`` is the ROW's
    stored ``content_hash`` property — staleness checks need no file reads:
    an entry is stale iff its hash != the row's current one.

Content source is WEAVIATE (not source files): canonical rows
(``chunk_num`` 0/NULL) of ``<Prefix>_CodeFunction`` + ``<Prefix>_CodeClass``.

Triggers (D3):
  1. Background rider on the resync module: the resync DRIVER
     (``run_resync_and_verify``) spawns this as a detached child once its
     analyzer has EXITED (v0.2.100 WP-13 — before, it started beside the
     analyzer and summarised the rows the walk was about to replace).
  2. Manual CLI: ``.claude/scripts/generate-code-summary.py --project X
     [--max-per-run N] [--force]``.
  NOT a per-edit hook (code edits are orders of magnitude more frequent than
  KG edits; a PostToolUse trigger would burn the local LLM continuously).

Cost gating (D3):
  * ``--max-per-run`` (default 150; env ``VCO_CODE_SUMMARY_MAX_PER_RUN``,
    empty-string coercion) caps LLM-visited entities per run. Resumable by
    construction: each run processes the next stale/missing entries and
    writes the sidecar incrementally (atomic tmp+rename).
  * Priority: ``n_callers`` DESC (hub entities first — M4 synergy), then
    ``total_chunks`` DESC, then name. Missing ``n_callers`` → 0.
  * Every text is strictly shorter than its code, checked before it is stored.
    Bodies < 200 chars get no text and no model call (the entry says so in
    ``omitted``), bodies < 400 chars a ``one_liner`` only.
  * NO global timeout (locked rule) — per-call timeout only
    (``KG_SUMMARY_TIMEOUT``, via summary_backends).
  * v0.2.100 WP-13 — batching: on the CLI tier, up to
    ``VCO_CODE_SUMMARY_BATCH_SIZE`` (default 8) entities share ONE
    ``claude -p`` spawn through the JSON envelope in summary_backends; an
    entity the reply does not answer validly falls back to its own calls.
    Every spawn starts with no MCP server and no hook (see
    ``summary_backends.cli_isolation_args``).

Exit status (v0.2.100 WP-13): 0 after a complete scan; 1 when Weaviate is
unreachable or a collection scan fails — the failure is named in the run
summary and that collection's sidecar entries are kept, never GC'd against
an empty scan. Properties are fetched per collection from its own schema
(``coll.config.get()``), so a property only CodeFunction carries
(``n_callers``) no longer fails the CodeClass scan.

Backends: the shared ladder (``summary_backends.py`` — claude CLI → the KG
commit reviewer's cloud rungs → the local model server (tier id ``ollama``) → OpenAI-with-consent → Anthropic API → skip). No backend → logs +
exits 0 (sidecar untouched; the renderer keeps today's behaviour).
``CODE_SUMMARY_BACKEND`` forces the backend, falling back to
``KG_SUMMARY_BACKEND``.

Staleness + GC (D4): stale entries (hash mismatch) regenerate (count toward
the cap); entries whose key matches no live canonical row are pruned at the
end of a run; renames regenerate under the new key (old key GC'd).

v0.2.92 WP-Q: an entry whose stored text is a model NON-ANSWER also counts
as stale, even when its hash still matches — a row that never held a valid
summary must not be treated as satisfied by it. And when every ladder tier
has been demoted (usage limit / auth / sustained capacity), the run STOPS
rather than walking the rest of the worklist raising: that walk is what
turned one capped account into hundreds of doomed `claude -p` spawns.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# The shared backend ladder lives beside this script (templates/scripts/ in
# the orchestrator clone; .claude/scripts/ in installed projects).
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
import summary_backends as _sb  # noqa: E402

# ── Project root / paths (mirror generate-kg-summary.py's resolution) ────────
_DEFAULT_ROOT = Path(__file__).resolve().parent.parent.parent
CLAUDE_PROJECT = Path(os.getenv("KG_PROJECT_ROOT", str(_DEFAULT_ROOT))).resolve()
FORMATS_RELPATH = Path(".claude") / ".code_formats.json"
LOG_PATH = CLAUDE_PROJECT / ".claude" / "logs" / "code-summary-generator.log"

# The backend-force env alias: CODE_SUMMARY_BACKEND first, falling back to
# the shared KG_SUMMARY_BACKEND knob (plan §3 D2).
_ENV_KEYS = ("CODE_SUMMARY_BACKEND", "KG_SUMMARY_BACKEND")
_LABEL = "code-summary"

# Per-run cap default + env override (empty-string coercion discipline).
DEFAULT_MAX_PER_RUN = 150
_ENV_MAX_PER_RUN = "VCO_CODE_SUMMARY_MAX_PER_RUN"

# Every stored text is strictly shorter than the code it describes (owner
# 2026-12-23; vco_lib/summary_length.py). Below TRIVIAL_BODY_CHARS a sentence
# is as long as the code, so no model is called and the entry says so; below
# SUMMARY_BODY_CHARS an entity gets a one_liner only, because the summary tier
# shows the code itself up to that size. Measured on 2 758 Python entities of
# one project: 350 of the 671 one_liners below 200 characters were as long as
# the code, 3 of the 2 087 above; for summaries 470 of 1 237 below 400, 97 of
# 1 521 above (those are asked for within a limit, and checked).
TRIVIAL_BODY_CHARS = 200
SUMMARY_BODY_CHARS = 400

# v0.2.100 WP-13: entities per CLI spawn. Each `claude -p` costs a process
# start (plus, before WP-13, every MCP server registered for the folder), so
# the CLI tier sends several entities in one JSON envelope; any entity the
# reply does not answer validly falls back to one call per entity. 1 turns
# batching off. Only the CLI tier batches: a local model's output budget
# (Ollama num_predict) would truncate a multi-entity reply.
DEFAULT_BATCH_SIZE = 8
_ENV_BATCH_SIZE = "VCO_CODE_SUMMARY_BATCH_SIZE"
# Upper bound on one batch prompt (characters) — a batch closes early rather
# than send a prompt the per-call timeout cannot cover.
BATCH_CHAR_BUDGET = 48_000
# The most of ONE entity a batch prompt carries: a larger entity than the
# budget above is sent alone, whole up to here (it fits every tier a batch
# may reach).
BATCH_ENTITY_BUDGET = 240_000

# Collections summarised. CodeModule is excluded at v1: module rows embed a
# generated module_summary already; Function/Class are where the summary tier
# renders raw body snippets today.
BASE_COLLECTIONS = ("CodeFunction", "CodeClass")
_BODY_FIELD = {"CodeFunction": "function_body", "CodeClass": "class_body"}
_KIND = {"CodeFunction": "function", "CodeClass": "class"}


def log(msg: str) -> None:
    print(msg)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {msg}\n")
    except Exception:
        pass


_sb.set_logger(log)

_FORCE_API = False


def select_backend() -> str:
    return _sb.select_backend(
        force_api=_FORCE_API, env_keys=_ENV_KEYS, label=_LABEL
    )


def call_llm(prompt: str, *, forbid: "tuple[str, ...] | frozenset" = (),
             response_format=None) -> str:
    return _sb.call_llm(prompt, force_api=_FORCE_API, env_keys=_ENV_KEYS,
                        label=_LABEL, forbid=forbid, response_format=response_format)


def call_batch(prompt: str) -> str:
    """One batch envelope; its reply is one JSON object.

    M-1 (v0.2.103 R2): an envelope the local tier's window cannot hold
    (up to BATCH_CHAR_BUDGET ≈ 12-16k tokens against 8 192) must NEVER
    descend there — the front of the prompt would be silently truncated,
    the envelope instructions lost, the parse failed and every entity
    re-run. ``forbid`` raises instead and the caller splits to per-entity
    prompts that DO fit. An envelope that fits may land on the local tier,
    which is the one tier that honours ``response_format`` (llama-server's
    JSON mode); the other tiers ignore it."""
    forbid = () if _sb.fits_local_window(prompt) else (_sb.LOCAL_TIER,)
    return call_llm(prompt, forbid=forbid, response_format={"type": "json_object"})


# ──────────────────────────────────────────────────────────────────────
# Pure helpers (unit-tested without Weaviate)
# ──────────────────────────────────────────────────────────────────────
def entry_key(file_path: str, full_name: str) -> str:
    """FROZEN v1 composite key: ``file_path::full_name`` (F-KEY)."""
    return f"{file_path}::{full_name}"


def resolve_max_per_run(cli_value: "int | None", env: "dict | None" = None) -> int:
    """CLI flag → env override → default. Empty-string / unparseable env
    values fall through (v0.2.27 coercion discipline).

    The env leg is a DOCUMENTED COPY — must match
    ``vco_lib/env_values.py::env_int(name, default, env=env)``: this script
    runs as ``.claude/scripts/`` in user projects and imports ``vco_lib`` only
    after resolving the orchestrator root (:func:`atomic_write_json`), which a
    pure resolver must not trigger. Parity: ``tests/test_v02102_env_values.py``.
    """
    if cli_value is not None:
        return cli_value
    raw = (env if env is not None else os.environ).get(_ENV_MAX_PER_RUN)
    if raw is not None:
        stripped = str(raw).strip()
        if stripped:
            try:
                return int(stripped)
            except ValueError:
                pass
    return DEFAULT_MAX_PER_RUN


def resolve_batch_size(env: "dict | None" = None) -> int:
    """Env override → default; values below 1 / unparseable fall through.

    DOCUMENTED COPY — must match ``vco_lib/env_values.py::env_int(name,
    default, env=env, minimum=1)`` (see :func:`resolve_max_per_run` for why
    it is not imported). Parity: ``tests/test_v02102_env_values.py``.
    """
    raw = (env if env is not None else os.environ).get(_ENV_BATCH_SIZE)
    if raw is not None and str(raw).strip():
        try:
            value = int(str(raw).strip())
            if value >= 1:
                return value
        except ValueError:
            pass
    return DEFAULT_BATCH_SIZE


def is_trivial(body: str) -> bool:
    """Too short for any text: the entity's own code is shown."""
    return len((body or "").strip()) < TRIVIAL_BODY_CHARS


def wants_summary(body: str) -> bool:
    return len((body or "").strip()) >= SUMMARY_BODY_CHARS


def row_source(row: dict, chunks: "list | None" = None) -> str:
    """The whole entity: its chunks joined, or the canonical row's body (all
    there is of a single-chunk entity)."""
    if not chunks:
        return str(row.get("_body") or "")
    from vco_lib.codegraph_guards import join_chunk_bodies

    return join_chunk_bodies(chunks, "\n\n")


def is_multi_chunk(row: dict) -> bool:
    try:
        return int(row.get("total_chunks") or 1) > 1
    except (TypeError, ValueError):
        return False


def text_too_long(entry: "dict | None", row: dict, field: str) -> bool:
    """True when the entry's *field* is as long as the entity's code or longer.
    A multi-chunk entity's row holds its first chunk only, and is far longer
    than any summary: not judged."""
    body = str(row.get("_body") or "")
    text = (entry or {}).get(field)
    if not (isinstance(text, str) and text.strip()) or not body.strip() \
            or is_multi_chunk(row):
        return False
    from vco_lib.summary_length import is_shorter

    return not is_shorter(text, body)


def entry_is_poisoned(entry: "dict | None") -> bool:
    """True when a cached entry's stored text is a model NON-ANSWER.

    v0.2.92 WP-Q. An EMPTY ``summary`` is legitimate here — a trivial body
    gets no summary (see ``wants_summary``) — so only a NON-EMPTY summary is
    validated. ``one_liner`` is required unless the entry records it as
    omitted.
    """
    if not isinstance(entry, dict):
        return False
    from vco_lib.summary_length import is_omitted

    one_liner = entry.get("one_liner")
    if _sb.is_non_answer(one_liner) and (
            one_liner or not is_omitted(entry, "one_liner")):
        return True
    summary = entry.get("summary")
    if isinstance(summary, str) and summary.strip() and _sb.is_non_answer(summary):
        return True
    return False


def needs_generation(existing_entry: "dict | None", row_content_hash: str,
                     force: bool) -> bool:
    """Missing entry, POISONED entry, hash drift, or --force → regenerate.

    No stored row hash (pre-v0.2.61 rows) → generate only when the entry is
    missing (we cannot cheaply detect staleness without a hash; never churn).

    The poisoned check sits ABOVE the hash comparison on purpose: a
    non-answer row is stale regardless of whether the source row changed,
    which is exactly the case the hash gate alone froze forever.
    """
    if force:
        return True
    if existing_entry is None:
        return True
    if entry_is_poisoned(existing_entry):
        return True
    if not row_content_hash:
        return False
    return existing_entry.get("content_hash") != row_content_hash


def priority_key(row: dict) -> tuple:
    """Sort key: n_callers DESC, total_chunks DESC, then name ASC (D3)."""
    n_callers = row.get("n_callers") or 0
    total_chunks = row.get("total_chunks") or 1
    try:
        n_callers = int(n_callers)
    except (TypeError, ValueError):
        n_callers = 0
    try:
        total_chunks = int(total_chunks)
    except (TypeError, ValueError):
        total_chunks = 1
    return (-n_callers, -total_chunks, str(row.get("full_name") or ""))


def plan_work(rows: list, formats: dict, *, force: bool) -> list:
    """Order the stale/missing subset of *rows* by priority.

    ``rows`` are canonical-row dicts carrying at least ``full_name`` /
    ``file_path`` / ``content_hash`` (+ optional ``n_callers`` /
    ``total_chunks``). Returns the worklist (the caller applies the cap).
    """
    work = []
    for row in rows:
        fp = row.get("file_path") or ""
        fn = row.get("full_name") or ""
        if not fn or not fp:
            continue  # un-keyable row — never guess
        entry = formats.get(entry_key(fp, fn))
        if (needs_generation(entry, str(row.get("content_hash") or ""), force)
                or text_too_long(entry, row, "one_liner")
                or text_too_long(entry, row, "summary")):
            work.append(row)
    work.sort(key=priority_key)
    return work


def settle_without_model(rows: list, collection: str, formats: dict, *,
                         force: bool) -> int:
    """What needs no model call: record the entities too short for any text,
    and empty a stored summary that is as long as its small entity's code (its
    one_liner stays). Returns the number of entries changed."""
    changed = 0
    for row in rows:
        fp, fn = row.get("file_path") or "", row.get("full_name") or ""
        body = str(row.get("_body") or "")
        if not fp or not fn or is_multi_chunk(row):
            continue
        key = entry_key(fp, fn)
        entry = formats.get(key)
        stale = needs_generation(entry, str(row.get("content_hash") or ""), force)
        if is_trivial(body):
            if stale or text_too_long(entry, row, "one_liner"):
                formats[key] = build_entry(row, collection, one_liner="",
                                           summary="", backend="")
                changed += 1
                continue
        if (entry is not None and not stale and not wants_summary(body)
                and text_too_long(entry, row, "summary")):
            entry["summary"] = ""
            changed += 1
    return changed


def gc_dead_keys(formats: dict, live_keys: set,
                 collections: tuple = BASE_COLLECTIONS) -> int:
    """Prune entries (for the scanned collections) whose key matches no live
    row. Returns the number removed. Entries of OTHER collections are left
    alone (future collections must not be GC'd by an older generator)."""
    dead = [
        k for k, v in formats.items()
        if isinstance(v, dict)
        and v.get("collection") in collections
        and k not in live_keys
    ]
    for k in dead:
        del formats[k]
    return len(dead)


def atomic_write_json(path: Path, data: dict) -> None:
    """Atomic write through :func:`vco_lib.atomic.atomic_write_text`.

    v0.2.92 (duplication-merge): this used to carry an inline tmp+rename
    fallback "if vco_lib is not importable". That branch was DEAD: every
    path that reaches this writer has already gone through
    `_collection_prefix()`, which imports `vco_lib` from the same ladder
    (``VCT_ORCHESTRATOR_ROOT`` → the clone root) and makes `run()` a no-op
    when it cannot. A quiet inline copy behind an import that cannot fail
    here is exactly the drift the one-home rule forbids, so the import is
    now HARD and names the ladder it searched.
    """
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    env_root = os.getenv("VCT_ORCHESTRATOR_ROOT", "").strip()
    for root in (env_root, str(_DEFAULT_ROOT)):
        if root and (Path(root) / "vco_lib").is_dir() and root not in sys.path:
            sys.path.insert(0, root)
    try:
        from vco_lib.atomic import atomic_write_text  # type: ignore
    except ImportError as exc:  # pragma: no cover — broken install, say so
        raise ImportError(
            "generate-code-summary: vco_lib is not importable "
            f"(VCT_ORCHESTRATOR_ROOT={env_root!r}, default root {_DEFAULT_ROOT}); "
            "this is a broken VCO install — re-run install.py"
        ) from exc
    atomic_write_text(path, payload)


def load_formats(path: Path) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError) as exc:
            log(f"  code-summary: unreadable sidecar {path} ({exc}) — "
                "starting fresh (regenerable derived data)")
    return {}


# ──────────────────────────────────────────────────────────────────────
# Prompts (mirror generate-kg-summary.py's shapes, code-flavoured)
# ──────────────────────────────────────────────────────────────────────
# The whole entity is sent; ``summary_backends.SourcePrompt`` fits it to the tier
# that answers. Limits are characters, scaled to the code.
def one_liner_limit(body: str) -> int:
    from vco_lib.summary_length import length_limit

    return length_limit(body, at_most=300, share=2)


def summary_limit(body: str) -> int:
    from vco_lib.summary_length import length_limit

    return length_limit(body, at_most=900, share=2)


def _context(full_name: str, signature: str, doc: str) -> str:
    return (f"Name: {full_name}\nSignature: {signature}\nDoc: {doc[:800]}\n\n"
            "Code:\n")


def generate_one_liner(kind: str, full_name: str, signature: str, doc: str,
                       body: str) -> str:
    shape = (f"Write a 1-sentence summary of what this {kind} does. Be maximally "
             "specific — name the concrete behaviour, not the category.")
    return _sb.ask_shorter(call_llm, shape, _context(full_name, signature, doc),
                           body, one_liner_limit(body), label=_LABEL)


def generate_summary(kind: str, full_name: str, signature: str, doc: str,
                     body: str) -> str:
    shape = (f"Summarize this {kind} in 1-4 sentences: its role, its key behaviour "
             "(inputs/outputs, side effects, error handling), and when it is used. "
             "Be technical and specific.")
    return _sb.ask_shorter(call_llm, shape, _context(full_name, signature, doc),
                           body, summary_limit(body), label=_LABEL)


def generate_chunk_summary(full_name: str, chunk_num: int, total: int,
                           chunk_body: str) -> str:
    shape = (f"Write a 1-sentence summary of this section (chunk {chunk_num}/{total}) "
             f'of the code entity "{full_name}". Be specific about what THIS chunk covers.')
    return _sb.ask_shorter(call_llm, shape, "Code:\n", chunk_body,
                           one_liner_limit(chunk_body), label=_LABEL)


# v0.2.100 WP-13 — the same three asks, for several entities in one call.
BATCH_INSTRUCTIONS = """You are given several code entities. For EACH one write a JSON object with:
- "one_liner": a 1-sentence summary of what it does. Be maximally specific — name the concrete behaviour, not the category.
- "summary" (only when the entity's Wanted line lists it): 2-4 sentences — its role, its key behaviour (inputs/outputs, side effects, error handling), and when it is used. Be technical and specific.
- "chunks" (only when the Wanted line lists chunk numbers): an object mapping each listed chunk number (as a string) to a 1-sentence summary of what THAT section covers.
Each text must stay within the character limit its Wanted line gives: it must be much shorter than the code itself."""


def batch_wants(row: dict, chunks: "list | None") -> "tuple[bool, list[str]]":
    """(summary wanted?, chunk numbers wanted) — the per-entity rules
    (triviality skip, chunk summaries for multi-chunk entities) unchanged."""
    want_summary = wants_summary(row_source(row, chunks))
    chunk_nums = [str(cn) for cn, text in (chunks or []) if not is_trivial(text)]
    return want_summary, chunk_nums


def batch_block(kind: str, row: dict, chunks: "list | None") -> str:
    """One entity's block inside a batch prompt: its whole code (a multi-chunk
    entity as its sections), cut only where it alone would not fit a call."""
    want_summary, chunk_nums = batch_wants(row, chunks)
    source = row_source(row, chunks)
    wanted = [f"one_liner (at most {one_liner_limit(source)} characters)"]
    if want_summary:
        wanted.append(f"summary (at most {summary_limit(source)} characters)")
    if chunk_nums:
        wanted.append(f"chunks {', '.join(chunk_nums)} (at most 300 characters each)")
    lines = [
        f"Kind: {kind}",
        f"Name: {row.get('full_name') or ''}",
        f"Signature: {row.get('signature') or ''}",
        f"Doc: {str(row.get('doc') or '')[:800]}",
        f"Wanted: {'; '.join(wanted)}",
        "",
        "Code:",
    ]
    if not chunks:
        lines.append(_sb.fit_text(source, BATCH_ENTITY_BUDGET))
    for cn, chunk_body in chunks or []:
        lines += ["", f"Chunk {cn}/{len(chunks or [])}:", _sb.fit_text(
            str(chunk_body or ""), BATCH_ENTITY_BUDGET // len(chunks or [1]))]
    return "\n".join(lines)


def calls_for_one(row: dict, chunks: "list | None") -> int:
    """CLI calls the single-entity path makes for ``row`` (one_liner +
    summary unless trivial + one per chunk)."""
    want_summary, chunk_nums = batch_wants(row, chunks)
    return 1 + int(want_summary) + len(chunk_nums)


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not _sb.is_non_answer(value)


def batch_answer(answer: object, want_summary: bool, chunk_nums: "list[str]",
                 source: str = "", chunks: "list | None" = None,
                 ) -> "tuple[str, str, dict | None] | None":
    """``(one_liner, summary, chunk_summaries)`` from one entity's batch
    answer, or ``None`` when ANY wanted part is missing, a non-answer, or as
    long as its code (*source*; *chunks* for the sections) — the entity then
    falls back to its own calls (nothing half-written)."""
    def _fits(text: object, code: str) -> bool:
        return _valid_text(text) and (
            not code or len(str(text).strip()) < len(code.strip()))

    if not isinstance(answer, dict):
        return None
    one_liner = answer.get("one_liner")
    if not _fits(one_liner, source):
        return None
    summary = answer.get("summary") if want_summary else ""
    if want_summary and not _fits(summary, source):
        return None
    chunk_summaries = None
    if chunk_nums:
        got = answer.get("chunks")
        if not isinstance(got, dict):
            return None
        chunk_summaries = {}
        sections = {str(cn): str(text or "") for cn, text in chunks or []}
        for cn in chunk_nums:
            text = got.get(cn)
            if not _fits(text, sections.get(cn, "")):
                return None
            chunk_summaries[cn] = str(text).strip()
    return str(one_liner).strip(), str(summary or "").strip(), chunk_summaries


def build_entry(row: dict, collection: str, *, one_liner: str, summary: str,
                backend: str, chunk_summaries: "dict | None" = None) -> dict:
    """Assemble one FROZEN-v1 sidecar entry (plan §3 D1). An empty *one_liner*
    is recorded as omitted, with the reason."""
    entry = {
        "full_name": row.get("full_name") or "",
        "file_path": row.get("file_path") or "",
        "collection": collection,
        "one_liner": one_liner,
        "summary": summary,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "content_hash": str(row.get("content_hash") or ""),
        "backend": backend,
        "model": _sb.tier_model(backend),
    }
    if not one_liner:
        from vco_lib.summary_length import (
            OMIT_NOT_SHORTER, OMIT_SOURCE_SHORT, OMITTED_FIELD,
        )

        short = not is_multi_chunk(row) and is_trivial(str(row.get("_body") or ""))
        entry[OMITTED_FIELD] = {
            "one_liner": OMIT_SOURCE_SHORT if short else OMIT_NOT_SHORTER}
    total_chunks = row.get("total_chunks") or 1
    try:
        total_chunks = int(total_chunks)
    except (TypeError, ValueError):
        total_chunks = 1
    if total_chunks > 1:
        entry["total_chunks"] = total_chunks
        if chunk_summaries:
            entry["chunk_summaries"] = chunk_summaries
    return entry


# ──────────────────────────────────────────────────────────────────────
# Weaviate access (lazy imports — module import stays dependency-light)
# ──────────────────────────────────────────────────────────────────────
def _vco_lib_on_path() -> None:
    """The ladder every ``vco_lib`` import of this script relies on."""
    env_root = os.getenv("VCT_ORCHESTRATOR_ROOT", "").strip()
    for root in (env_root, str(_DEFAULT_ROOT)):
        if root and (Path(root) / "vco_lib").is_dir() and root not in sys.path:
            sys.path.insert(0, root)


def _collection_prefix(project_name: str) -> "str | None":
    """Project name → Weaviate class prefix via the ENDORSED SSOT wrapper
    (``codegraph_naming.sanitize_collection_prefix`` →
    ``canonical_class_prefix``). No new sanitizer copy —
    mirrors ``vco_lib.codegraph_resync._collection_prefix``. ``None`` when
    unresolvable (the caller then does NOTHING — never guess a prefix)."""
    _vco_lib_on_path()
    try:
        from vco_lib.codegraph_naming import (  # type: ignore
            sanitize_collection_prefix as _sanitize,
        )
    except Exception as exc:  # noqa: BLE001 — partial install
        log(f"  code-summary: prefix resolver unavailable: {exc}")
        return None
    try:
        return _sanitize(project_name) or None
    except Exception as exc:  # noqa: BLE001
        log(f"  code-summary: cannot derive prefix: {exc}")
        return None


def _connect_weaviate():
    """Weaviate client from env (WEAVIATE_URL / WEAVIATE_PORT / GRPC_PORT).

    Returns ``None`` on failure (soft-fail; the call site exits 0).

    v0.2.96: the base URL is resolved by the ONE home,
    :func:`vco_lib.weaviate_helpers.weaviate_url_default`, rather than by a
    local ``os.getenv`` of ``WEAVIATE_URL`` alone with the canonical port as
    its literal fallback — a shape that ignored ``WEAVIATE_PORT`` entirely
    (and which a test now bans repo-wide, so do not restore it even in
    prose). This is a CALL rather than a category-C mirror because
    ``vco_lib`` is already proven importable by the time this runs: ``run()``
    calls :func:`_collection_prefix` FIRST and returns early when that cannot
    import ``vco_lib``, and ``_collection_prefix`` puts the same ladder
    (``VCT_ORCHESTRATOR_ROOT`` → the clone root) on ``sys.path``.

    The import sits OUTSIDE the ``try`` on purpose: a failed ``vco_lib``
    import is a BROKEN install, and reporting it as "Weaviate unreachable"
    would be the silent-fallback this repo forbids.
    """
    from vco_lib.weaviate_helpers import weaviate_url_default

    try:
        import weaviate
        from urllib.parse import urlparse

        # v0.2.102 W4-E: no PyPI version lookup on connect (one home:
        # weaviate_helpers.disable_weaviate_client_pypi_check; guarded).
        try:
            from vco_lib.weaviate_helpers import disable_weaviate_client_pypi_check
            disable_weaviate_client_pypi_check()
        except Exception:
            pass
        from vco_lib.loopback_address import connect_host
        from vco_lib.weaviate_helpers import direct_grpc_config

        url = urlparse(weaviate_url_default())
        return weaviate.connect_to_local(
            host=connect_host(url.hostname or "localhost", url.port or 8081),
            port=url.port or 8081,
            grpc_port=int(os.getenv("GRPC_PORT", "50052")),
            additional_config=direct_grpc_config(url.hostname or "localhost"),
        )
    except Exception as exc:  # noqa: BLE001 — soft-fail, exit 0 at call site
        log(f"  code-summary: Weaviate unreachable: {exc}")
        return None


_ROW_PROPS = [
    "full_name", "file_path", "signature", "doc", "language",
    "content_hash", "total_chunks", "n_callers", "chunk_num",
]


def schema_properties(coll) -> "set[str] | None":
    """The property names ``coll`` actually declares (``coll.config.get()``),
    or ``None`` when the config cannot be read."""
    try:
        config = coll.config.get()
        return {str(p.name) for p in (getattr(config, "properties", None) or [])}
    except Exception as exc:  # noqa: BLE001 — the caller reports the scan as failed
        log(f"  code-summary: cannot read the schema of {getattr(coll, 'name', '?')}: {exc}")
        return None


def row_properties(base: str, declared: "set[str]") -> "list[str]":
    """The properties to fetch for ``base``: what this generator wants,
    intersected with what the collection declares (v0.2.100 WP-13).

    Asking for a property a collection does not declare fails the whole
    iterator: ``n_callers`` is a CodeFunction property, so the CodeClass
    scan used to fail on it every run and no class was ever summarised. A
    wanted property the schema lacks reads as missing (``n_callers`` → 0 in
    :func:`priority_key`), which every consumer already handles."""
    wanted = _ROW_PROPS + [_BODY_FIELD[base]]
    return [p for p in wanted if p in declared]


def _iter_canonical_rows(client, prefix: str, base: str) -> "list | None":
    """All canonical rows (chunk_num 0/NULL) of ``<prefix>_<base>`` as dicts.

    ``[]`` when the collection does not exist (nothing to summarise);
    ``None`` when the scan FAILED — the caller reports it, exits non-zero and
    keeps that collection's sidecar entries (an empty scan read as "no live
    rows" would GC every one of them)."""
    name = f"{prefix}_{base}"
    try:
        if hasattr(client.collections, "exists") and not client.collections.exists(name):
            return []
        coll = client.collections.get(name)
    except Exception as exc:  # noqa: BLE001
        log(f"  code-summary: cannot open {name}: {exc}")
        return None
    declared = schema_properties(coll)
    if declared is None:
        return None
    body_field = _BODY_FIELD[base]
    rows = []
    try:
        from vco_lib.codegraph_cursor import iter_class  # the ONE class listing

        for obj in iter_class(
            coll, "generate-code-summary._iter_canonical_rows",
            return_properties=row_properties(base, declared),
        ):
            props = dict(getattr(obj, "properties", None) or {})
            chunk_num = props.get("chunk_num")
            if chunk_num not in (None, 0):
                continue  # sibling chunk rows fetched on demand
            props["_body"] = str(props.get(body_field) or "")
            rows.append(props)
    except Exception as exc:  # noqa: BLE001 — partial scan is worse than none
        log(f"  code-summary: scan of {name} failed: {exc}")
        return None
    return rows


def _fetch_chunk_bodies(client, prefix: str, base: str, full_name: str) -> list:
    """``[(chunk_num, body), ...]`` for a multi-chunk entity, sorted."""
    try:
        from weaviate.classes.query import Filter

        coll = client.collections.get(f"{prefix}_{base}")
        resp = coll.query.fetch_objects(
            filters=Filter.by_property("full_name").equal(full_name),
            limit=50,
        )
        body_field = _BODY_FIELD[base]
        chunks = []
        for obj in resp.objects:
            props = obj.properties or {}
            # `full_name` is word-tokenized: the read also returns `a.f#2`,
            # `a.f_all` … for `a.f`; only this entity's own chunks count.
            if str(props.get("full_name") or full_name) != full_name:
                continue
            cn = props.get("chunk_num")
            chunks.append((int(cn) if cn is not None else 0,
                           str(props.get(body_field) or "")))
        chunks.sort(key=lambda x: x[0])
        return chunks
    except Exception as exc:  # noqa: BLE001 — chunk summaries are optional
        log(f"  code-summary: chunk fetch for {full_name} failed: {exc}")
        return []


# ──────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────
def _summarise_one(client, prefix: str, base: str, kind: str, row: dict,
                   chunks: "list | None" = None) -> "tuple[str, str, dict | None]":
    """One entity, one call per ask (the pre-batching path and the fallback
    for any entity a batch reply did not answer). Raises on a backend
    failure — the caller isolates it. A text the model would not write
    shorter than the code comes back empty."""
    full_name = str(row.get("full_name") or "")
    total_chunks = int(row.get("total_chunks") or 1)
    if total_chunks > 1 and chunks is None:
        chunks = _fetch_chunk_bodies(client, prefix, base, full_name)
    body = row_source(row, chunks)
    signature = str(row.get("signature") or "")
    doc = str(row.get("doc") or "")

    def _ask(generate, *args) -> str:
        try:
            return generate(*args)
        except _sb.AnswerNotShorter:
            return ""  # logged there

    one_liner = _ask(generate_one_liner, kind, full_name, signature, doc, body)
    summary = "" if not wants_summary(body) else _ask(
        generate_summary, kind, full_name, signature, doc, body)
    chunk_summaries = None
    if total_chunks > 1:
        chunk_summaries = {}
        for cn, chunk_body in chunks or []:
            text = "" if is_trivial(chunk_body) else _ask(
                generate_chunk_summary, full_name, cn, total_chunks, chunk_body)
            if text:
                chunk_summaries[str(cn)] = text
    return one_liner, summary, chunk_summaries


def _batch_groups(items: list, batch_size: int, block_of) -> list:
    """Split ``items`` into batches of at most ``batch_size`` entities whose
    blocks fit :data:`BATCH_CHAR_BUDGET` (a lone oversize entity is its own
    batch). ``block_of(item)`` → ``(block_text, chunks)``. Returns a list of
    ``[(item, block_text, chunks), ...]``."""
    groups: list = []
    current: list = []
    chars = 0
    for row in items:
        block, chunks = block_of(row)
        if current and (len(current) >= batch_size
                        or chars + len(block) > BATCH_CHAR_BUDGET):
            groups.append(current)
            current, chars = [], 0
        current.append((row, block, chunks))
        chars += len(block)
    if current:
        groups.append(current)
    return groups


class _RunState:
    """Counters of one run (one place, so the batch and fallback paths
    cannot drift on what counts as generated / failed)."""

    def __init__(self) -> None:
        self.generated = 0
        self.failures = 0
        self.batch_calls = 0
        self.exhausted = False
        self.persisted_at = 0


def run(project: str, *, project_root: Path, max_per_run: int,
        force: bool) -> int:
    """One generation pass. Exit status: 0 on a complete scan (whatever the
    backend did — a skipped or cooling-down ladder is not a failure), 1 when
    Weaviate could not be reached or a collection scan failed (named in the
    run summary; that collection's sidecar entries are kept, not GC'd)."""
    formats_path = project_root / FORMATS_RELPATH
    prefix = _collection_prefix(project)
    if prefix is None:
        return 0  # logged; conservative no-op

    if select_backend() == "skip":
        return 0  # ladder tier 5 — sidecar stays as-is, renderer unaffected

    client = _connect_weaviate()
    if client is None:
        log("  code-summary: nothing scanned (Weaviate unreachable) — exit 1")
        return 1

    try:
        formats = load_formats(formats_path)
        all_rows: dict[str, list] = {}
        scan_failed: list[str] = []
        live_keys: set = set()
        for base in BASE_COLLECTIONS:
            rows = _iter_canonical_rows(client, prefix, base)
            if rows is None:
                scan_failed.append(base)
                continue
            all_rows[base] = rows
            for r in rows:
                fp, fn = r.get("file_path") or "", r.get("full_name") or ""
                if fp and fn:
                    live_keys.add(entry_key(fp, fn))

        state = _RunState()
        batch_size = resolve_batch_size() if select_backend() == "cli" else 1

        def _store(row: dict, base: str, result: tuple) -> None:
            one_liner, summary, chunk_summaries = result
            key = entry_key(str(row.get("file_path") or ""),
                            str(row.get("full_name") or ""))
            formats[key] = build_entry(
                row, base, one_liner=one_liner, summary=summary,
                backend=_sb.served_backend(),
                chunk_summaries=chunk_summaries,
            )
            state.generated += 1
            # Incremental persistence: a killed run keeps its progress.
            if state.generated - state.persisted_at >= 10:
                atomic_write_json(formats_path, formats)
                state.persisted_at = state.generated

        def _ladder_exhausted() -> bool:
            # v0.2.92 WP-Q: when every tier has been demoted there is
            # nothing left to try, and continuing would walk the remaining
            # worklist raising once per entity. Stop and say so; the next
            # run picks up where this one left off.
            if select_backend() == "skip":
                log("  code-summary: no backend left — every tier is "
                    "cooling down; stopping this run early "
                    "(resumes next run)")
                state.exhausted = True
            return state.exhausted

        def _one(base: str, kind: str, row: dict, chunks) -> None:
            try:
                result = _summarise_one(client, prefix, base, kind, row, chunks)
            except Exception as exc:  # noqa: BLE001 — per-entity isolation
                state.failures += 1
                log(f"  code-summary: {row.get('full_name')} failed: {exc}")
                _ladder_exhausted()
                return
            _store(row, base, result)

        def _batch(group: list) -> None:
            ids = [f"e{i + 1}" for i in range(len(group))]
            answers: dict = {}
            try:
                # An envelope too large for the local tier's window raises
                # (call_batch, M-1) and the per-entity fallback below splits
                # the work into prompts that DO fit.
                reply = call_batch(_sb.build_batch_prompt(
                    BATCH_INSTRUCTIONS,
                    [(item_id, block) for item_id, (_item, block, _c) in zip(ids, group)],
                ))
                state.batch_calls += 1
                answers = _sb.parse_batch_reply(reply, ids)
            except Exception as exc:  # noqa: BLE001 — falls back per entity
                log(f"  code-summary: batch of {len(group)} failed: {exc}")
                if _ladder_exhausted():
                    return
            for item_id, ((base, row), _block, chunks) in zip(ids, group):
                if state.exhausted:
                    return
                want_summary, chunk_nums = batch_wants(row, chunks)
                result = batch_answer(answers.get(item_id), want_summary, chunk_nums,
                                      row_source(row, chunks), chunks)
                if result is None:
                    # graceful single-entity fallback
                    _one(base, _KIND[base], row, chunks)
                else:
                    _store(row, base, result)

        # ONE worklist across the collections (functions first, then
        # classes, each by priority), capped as a whole: --max-per-run
        # bounds the entities visited, and a batch may mix kinds.
        worklist: list = []
        settled = 0
        for base in BASE_COLLECTIONS:
            if base not in all_rows:
                continue
            settled += settle_without_model(all_rows[base], base, formats, force=force)
            work = plan_work(all_rows[base], formats, force=force)
            worklist += [(base, row) for row in
                         work[:max(0, max_per_run - len(worklist))]]

        if batch_size <= 1:
            for base, row in worklist:
                if state.exhausted:
                    break
                _one(base, _KIND[base], row, None)
        else:
            def _block_of(item: tuple):
                base, row = item
                chunks = None
                if int(row.get("total_chunks") or 1) > 1:
                    chunks = _fetch_chunk_bodies(
                        client, prefix, base, str(row.get("full_name") or ""))
                return batch_block(_KIND[base], row, chunks), chunks

            for group in _batch_groups(worklist, batch_size, _block_of):
                if state.exhausted:
                    break
                (base, row), _block, chunks = group[0]
                if len(group) == 1 and calls_for_one(row, chunks) == 1:
                    # A lone entity that needs one call anyway: the envelope
                    # would save nothing and add a parse step.
                    _one(base, _KIND[base], row, chunks)
                else:
                    _batch(group)

        # D4: GC entries whose key matches no live canonical row — only for
        # the collections whose scan SUCCEEDED (a failed scan has no live set).
        scanned = tuple(b for b in BASE_COLLECTIONS if b in all_rows)
        removed = gc_dead_keys(formats, live_keys, scanned)
        if state.generated or removed or settled or force:
            atomic_write_json(formats_path, formats)
        failed_note = (
            f"; SCAN FAILED for {', '.join(prefix + '_' + b for b in scan_failed)} "
            "(entries kept, see above)" if scan_failed else ""
        )
        log(f"  code-summary: {state.generated} generated, {settled} settled "
            f"without a model, {removed} pruned, "
            f"{state.failures} failed"
            f"{' (backends exhausted)' if state.exhausted else ''}"
            f", {state.batch_calls} batch call(s) of up to {batch_size}"
            f" (cap {max_per_run}){failed_note} → {formats_path}")
        return 1 if scan_failed else 0
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    global _FORCE_API
    _vco_lib_on_path()
    from vco_lib.console_text import harden_stdio
    harden_stdio()
    parser = argparse.ArgumentParser(
        description="Generate LLM summaries for code entities (.code_formats.json)"
    )
    parser.add_argument("--project", required=True,
                        help="Project name (Weaviate collection prefix source)")
    parser.add_argument("--project-root", default=None,
                        help="Project root holding .claude/ (default: "
                             "KG_PROJECT_ROOT env, else the script's install root)")
    parser.add_argument("--max-per-run", type=int, default=None,
                        help=f"Cap LLM-visited entities per run (default "
                             f"{DEFAULT_MAX_PER_RUN}; env {_ENV_MAX_PER_RUN})")
    parser.add_argument("--force", action="store_true",
                        help="Regenerate every entry (also full GC)")
    parser.add_argument("--force-api", action="store_true",
                        help="Bypass the kg_summary_openai_consent gate "
                             "(operator override)")
    args = parser.parse_args()

    if args.force_api:
        _FORCE_API = True
    project_root = (
        Path(args.project_root).resolve() if args.project_root else CLAUDE_PROJECT
    )
    return run(
        args.project,
        project_root=project_root,
        max_per_run=resolve_max_per_run(args.max_per_run),
        force=args.force,
    )


if __name__ == "__main__":
    sys.exit(main())
