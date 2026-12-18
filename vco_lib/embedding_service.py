# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Single source of truth for embedding dispatch across the orchestrator.

History (v0.2.18, 2026-05-18):

Before this module, every consumer read ``EMBEDDING_MODEL`` /
``ACTIVE_EMBEDDING`` env vars directly and hardcoded its own slot
name. ``templates/scripts/sync_knowledge_graph.py`` even had a
``RuntimeError`` for any ``ACTIVE_EMBEDDING != "qwen3"`` (KG-W1 audit
finding, 2026-04-30), which silently broke fresh installs that
install.py auto-selected for ``arctic`` or ``openai`` presets.

This module centralises everything:

  * **Catalogue discovery** — what models are reachable on the
    machine right now? Surfaces the answer to the GUI dropdown.
  * **Per-project slot resolution** — for a given project, which
    named-vector slot do we write to? (qwen3_embed / arctic2_embed /
    openai_text_embed / codesage_embed / openai_code_embed / ...)
  * **Single + batched embed calls** for both text (KG) and code
    (code graph), pooled through ONE ``requests.Session`` per
    instance so re-indexing loops don't re-establish TLS for every
    call.
  * **Multi-slot writes** — for enrichment migration, embed the same
    text into EVERY configured backend so the resulting object has
    every slot populated.
  * **Failure capture** — when zero backends are reachable, write a
    diagnostic to ``~/.claude/metrics/embedding_failures.jsonl`` AND
    a Claude-readable hint to ``.claude/context/EMBEDDING_FAILURES.md``
    so the user can ask Claude to investigate.

Design decisions (LOCKED, from v0.2.18 plan):

  1. **Per-project instance, NOT singleton** — concurrency + permissions
     isolation. Each project gets its own HTTP session, its own
     keyring resolution, its own validation cache.
  2. **Construction-time discovery** — backends are probed once when
     ``for_project()`` is called. Stale results are acceptable for
     short-lived processes (sync script ~minutes). Long-lived
     processes (MCP server) should re-construct periodically.
  3. **No silent fallback across embedding spaces** — if the user
     configured ``openai`` and OpenAI is down, we do NOT fall back
     to qwen3 (mixing 1536-dim and 1024-dim vectors in the same slot
     would corrupt search). Instead we raise.
  4. **Multi-slot writes are EXPLICIT** — ``embed_text`` produces
     ONE vector for the active slot; ``embed_text_all_configured``
     produces a dict of every-reachable-slot vectors. Callers pick.

API surface (locked):

    >>> from vco_lib.embedding_service import (
    ...     EmbeddingService, ModelChoice, NoEmbeddingBackendError
    ... )
    >>> svc = EmbeddingService.for_project()
    >>> svc.text_vector_slot
    'qwen3_embed'
    >>> svc.embed_text("hello")
    [0.012, -0.034, ...]
    >>> EmbeddingService.discover_text_models()
    [ModelChoice(id='qwen3-embedding:0.6b', label='qwen3-embedding (1024d)', ...)]

CLI entry point::

    python -m vco_lib.embedding_service discover

Prints a JSON catalogue suitable for the future Tauri
``get_embedding_catalog`` command (Commit 8).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Mapping, Optional

import requests

from vco_lib.containers import runtime_command_hint
from vco_lib.embed_split import (
    SPLIT_FLOOR_CHARS,
    ChunkOverflowError,
    UnsplittableTextError,
    combine_vectors,
    embed_split_pieces,
    row_split_active,
    row_split_scope,
)
from vco_lib.embedding_providers import (
    CodeEmbedAdapter,
    OllamaAdapter,
    OpenAIAdapter,
)
from vco_lib.embedding_providers.local_models import KNOWN_OLLAMA_DIMS
from vco_lib.embedding_providers.ollama_truncation import TruncationAwareOllamaAdapter
from vco_lib.embedding_providers.openai import (
    KNOWN_OPENAI_EMBEDDING_MODELS,
)
from vco_lib.embedding_selection import (
    TEXT_MODEL_QWEN3,
    model_id_for_active as _model_id_for_active_shared,
)
from vco_lib.local_model_server.endpoint import DEFAULT_URL as _LOCAL_MODELS_DEFAULT_URL
from vco_lib.local_model_server.endpoint import base_url as local_models_base_url
from vco_lib.local_model_server.llamacpp import HEALTH_PATH as _LOCAL_MODEL_HEALTH_PATH
from vco_lib.paths import claude_metrics_dir
from vco_lib.retry_after import (
    CODE_EMBED_CLIENT_TIMEOUT_SECS,
    DEFAULT_503_FALLBACK_BACKOFFS,
    compute_503_delay,
    error_retry_after,
    is_503_error,
    resolve_503_delay_scale,
    resolve_503_tolerance,
)

logger = logging.getLogger(__name__)

# ── v0.2.77 5c task 4: bounded 503 backoff-before-vectorless ──────────
#
# The code-embed FastAPI service sheds with HTTP 503 when its in-flight
# semaphore is saturated (a burst, e.g. an update-all fan-out) OR while a model
# (re)loads. Pre-v0.2.77 the retry was a SINGLE attempt (C-9); under the 5c
# update-all incident a saturating burst outlived one 2s retry and the embed
# call chain still failed → the analyzer degraded the object to VECTORLESS
# (embed_revision=0). A bounded exponential backoff rides out the burst window
# WITHOUT masking a genuinely-down backend (the schedule is finite; after the
# last delay a persistent 503 re-raises and the fail-safe vectorless-degrade
# path takes over exactly as before).
#
# Schedule: retries at 2s, 5s, 10s after the initial try, each with a small
# +jitter to de-synchronise many concurrent objects hammering the service in
# lock-step. Module-level so the constants are visible + tunable in ONE place;
# the first delay is overridable via VCO_EMBED_503_RETRY_DELAY (back-compat
# with the C-9 knob — it SCALES the whole schedule proportionally so a "0" in
# tests makes every delay 0).
#
# v0.2.102 r2: the schedule is now the FALLBACK for a 503 that carries no
# Retry-After; when the server sends one (its queue wait was exceeded, or its
# CUDA-OOM load budget is exhausted / cooling down) the retry waits the
# server's OWN number, and retries continue until VCO_EMBED_503_TOLERANCE_SECS
# (default 420 s ≥ the server's default 12 × 30 s = 360 s load-OOM budget)
# instead of a fixed ~17 s total. The service QUEUES requests now (owner rule:
# concurrent users wait, none are dropped), so a 503 means "GPU recovering"
# and deserves minutes of patience — this supersedes the old "~17 s < the
# 20 s/object budget" sizing. The canonical tuple lives in vco_lib.retry_after
# (the weaviate-MCP inline fallback retries on the SAME numbers through the
# same helper — one home; this name stays as the alias existing call sites and
# tests import).
_EMBED_503_RETRY_BACKOFFS: "tuple[float, ...]" = DEFAULT_503_FALLBACK_BACKOFFS
# Jitter added to schedule-derived delays (NOT to a server-provided
# Retry-After, which is honoured verbatim): uniform [0, delay * frac].
_EMBED_503_JITTER_FRAC = 0.25

__all__ = [
    "EmbeddingService",
    "ModelChoice",
    "NoEmbeddingBackendError",
    "TEXT_SLOT_MAP",
    "CODE_SLOT_MAP",
]


# ---------------------------------------------------------------------------
# Slot name maps. Single source of truth for "which model writes to which
# named-vector slot". Anything added here must also be added to the Weaviate
# schema in Commit 4 (vco_lib/weaviate_schema.py) — drift between this map
# and the schema means embeddings end up in the wrong slot, silently.
# ---------------------------------------------------------------------------

# Text models → KG named-vector slots. Keys are matched as substrings,
# case-insensitive, against the model id reported by the backend.
# Order matters: first match wins. Put more-specific names first.
TEXT_SLOT_MAP: tuple[tuple[str, str, int], ...] = (
    # (model_substring_lower, slot_name, dim)
    # OpenAI
    ("text-embedding-3-large", "openai_text_embed", 3072),
    ("text-embedding-3-small", "openai_text_embed", 1536),
    ("text-embedding-ada-002", "openai_text_embed", 1536),
    ("openai-", "openai_text_embed", 1536),
    # Arctic
    ("snowflake-arctic-embed2", "arctic2_embed", 1024),
    ("snowflake-arctic-embed-l-v2", "arctic2_embed", 1024),
    ("arctic-embed:l2", "arctic2_embed", 1024),
    ("arctic-embed2", "arctic2_embed", 1024),
    ("snowflake-arctic", "ollama_embed", 1024),  # legacy arctic
    ("arctic", "ollama_embed", 1024),            # legacy arctic
    # qwen3 (default)
    ("qwen3-embedding", "qwen3_embed", 1024),
    ("qwen3_embedding", "qwen3_embed", 1024),
    # Other Ollama models — fall into the legacy "ollama_embed" slot
    ("mxbai-embed", "ollama_embed", 1024),
    ("nomic-embed-text", "ollama_embed", 768),
)

# Code models → code-collection named-vector slots.
from vco_lib.code_embed_serving import OPENAI_CODE_SLOT_ROWS as _OPENAI_CODE_ROWS  # noqa: E402

CODE_SLOT_MAP: tuple[tuple[str, str, int], ...] = (
    # OpenAI (forward-compat — OpenAI doesn't have a code-specific model
    # today, but the slot is reserved per the locked design decision). The
    # patterns' ONE home is code_embed_serving.OPENAI_CODE_SLOT_ROWS, which the
    # serving map matches too (v0.2.102 W6-B2).
    *((sub, "openai_code_embed", dim) for sub, dim in _OPENAI_CODE_ROWS),
    # CodeSage (default GPU code embed)
    ("codesage-large-v2", "codesage_embed", 2048),
    ("codesage/codesage-large-v2", "codesage_embed", 2048),
    ("codesage-large", "codesage_embed", 2048),
    ("codesage", "codesage_embed", 2048),
    # Jina code (legacy)
    ("jina-embeddings-v2-base-code", "jina_embed", 768),
    ("jina-code", "jina_embed", 768),
    ("unclemusclez/jina-embeddings-v2-base-code", "jina_embed", 768),
    # Qwen3 fallback for code on CPU-only machines (no dedicated code
    # model — we reuse qwen3_embed slot for code too).
    ("qwen3-embedding", "qwen3_embed", 1024),
)


# Default fallback when a model name doesn't match any entry in the maps
# above. The unknown-text fallback IS the legacy ollama_embed slot
# because that's what pre-v0.2.18 collections wrote into; mapping there
# preserves searchability for un-recognised Ollama models the user has
# pulled themselves.
DEFAULT_TEXT_SLOT = ("ollama_embed", 1024)
DEFAULT_CODE_SLOT = ("ollama_code_embed", 768)


def _memo_key(text: str) -> str:
    """Cheap, collision-resistant fingerprint for the embed-memo cache.

    24 hex chars of sha256 = 96 bits of entropy → collision probability
    ~negligible up to ~10^14 distinct strings (well past the 512-entry
    LRU cap). Cheaper than a full sha256 hexdigest and dict-key-friendly.
    """
    import hashlib

    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:24]


def _resolve_text_slot(model_id: str) -> tuple[str, int]:
    """Map a model id to (slot_name, dim) using TEXT_SLOT_MAP."""
    lowered = model_id.lower()
    for substr, slot, dim in TEXT_SLOT_MAP:
        if substr in lowered:
            return slot, dim
    return DEFAULT_TEXT_SLOT


def _resolve_code_slot(model_id: str) -> tuple[str, int]:
    """Map a model id to (slot_name, dim) using CODE_SLOT_MAP."""
    lowered = model_id.lower()
    for substr, slot, dim in CODE_SLOT_MAP:
        if substr in lowered:
            return slot, dim
    return DEFAULT_CODE_SLOT


# Where a code model's embeddings are SERVED from — the ONE map lives in
# vco_lib.code_embed_serving (stdlib-only: install's bootstrap path decides the
# container pairing from it too). Before v0.2.102 the client routed BY SLOT and
# sent `jina_embed` to the code_embed container whenever its /health answered —
# on a GPU host a container serving CodeSage (v0.2.18 c2cf6be5).
from vco_lib.code_embed_serving import (  # noqa: E402 — the one serving map
    CODE_SERVED_BY_CONTAINER,
    code_serving_backend,
)


# ---------------------------------------------------------------------------
# OpenAI catalog-id ↔ API-model-name translation
# ---------------------------------------------------------------------------
#
# The GUI dropdown's source-of-truth identifier for an OpenAI model is the
# *prefixed* form (``"openai-text-embedding-3-small"``) — matches what
# `openai_cmd.rs::register_openai_api_key` writes to
# ``app_state.default_text_embedding`` and what install.py's
# ``_preset_to_default_models`` writes for the OpenAI preset. The pre-select
# logic in `KgCodegraphTab.svelte` compares ``app_state`` values to the
# catalog entry's ``id`` field by exact string equality; emitting the raw
# (un-prefixed) form here breaks that comparison silently.
#
# The OpenAI HTTP API, on the other hand, requires the RAW model name
# (``"text-embedding-3-small"``); passing the prefixed form to
# ``POST /v1/embeddings`` returns HTTP 400. So we translate at exactly two
# boundaries:
#
#   1. *Emission* — discover_text_models / discover_code_models pass the
#      raw model name from KNOWN_OPENAI_EMBEDDING_MODELS through
#      ``_to_openai_catalog_id`` before writing it to ``ModelChoice.id``.
#   2. *API call* — when something carrying a catalog id reaches the HTTP
#      layer (only happens in app_state-driven paths today, but the helper
#      is here for future call sites), ``_to_openai_api_model`` strips the
#      prefix back off.
#
# The raw form is also accepted as input to both helpers (idempotent) so
# legacy env-driven configs (``EMBEDDING_MODEL=text-embedding-3-small``)
# continue to round-trip cleanly without back-compat breaks.
OPENAI_MODEL_ID_PREFIX = "openai-"


def _to_openai_catalog_id(raw_model_name: str) -> str:
    """Convert an OpenAI raw model name to the GUI catalog id.

    Adds the ``openai-`` prefix unless one is already present. Idempotent.

    >>> _to_openai_catalog_id("text-embedding-3-small")
    'openai-text-embedding-3-small'
    >>> _to_openai_catalog_id("openai-text-embedding-3-small")
    'openai-text-embedding-3-small'
    """
    if raw_model_name.startswith(OPENAI_MODEL_ID_PREFIX):
        return raw_model_name
    return f"{OPENAI_MODEL_ID_PREFIX}{raw_model_name}"


def _to_openai_api_model(catalog_id: str) -> str:
    """Convert a GUI catalog id to the raw OpenAI API model name.

    Strips the ``openai-`` prefix if present. Idempotent for already-raw
    input — passes ``"text-embedding-3-small"`` through unchanged.

    Use this at any HTTP-call boundary where the input might be a
    catalog id (e.g. read from ``app_state.default_text_embedding``)
    rather than a raw env-driven model name.

    >>> _to_openai_api_model("openai-text-embedding-3-small")
    'text-embedding-3-small'
    >>> _to_openai_api_model("text-embedding-3-small")
    'text-embedding-3-small'
    """
    if catalog_id.startswith(OPENAI_MODEL_ID_PREFIX):
        return catalog_id[len(OPENAI_MODEL_ID_PREFIX):]
    return catalog_id


# ---------------------------------------------------------------------------
# No cross-model fallback — ever (owner ruling 2026-10-10)
# ---------------------------------------------------------------------------
#
# "falling back to a different embedding model should never be done because
# the vectors would just not be comparable to those used to embed the data in
# weaviate". The v0.2.18 chain that switched a CodeSage code graph to an Ollama
# embedder when code_embed was down (made opt-in by v0.2.100 as
# VCO_CODE_EMBED_ALLOW_FALLBACK) is REMOVED. A down backend = transient retry
# (vco_lib.retry_after) while the hub watchdog restarts the container, then a
# LOUD error (vco_lib.embed_outage) — never a model switch.

#: jina-v2-base-code's Ollama tag (the Preferences "jina" pin's model).
_FALLBACK_JINA_MODEL = "unclemusclez/jina-embeddings-v2-base-code:latest"


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelChoice:
    """One row in the catalogue dropdown.

    Attributes:
        id: Backend-specific model id (``"qwen3-embedding:0.6b"``,
            ``"text-embedding-3-small"``, ``"codesage-large-v2"``).
            This is the exact string the consumer sends to the backend.
        label: Human-readable label for the dropdown (includes dim hint
            and backend, e.g. ``"qwen3-embedding (1024d, local model server)"``).
        dim: Vector dimension. 0 if unknown (model not in the static
            dim table and no cheap probe available).
        slot: Named-vector slot in Weaviate this model writes to
            (``"qwen3_embed"``, ``"openai_text_embed"``, ...).
        backend: ``"ollama"`` / ``"codeembed"`` / ``"openai"``.
        available_now: True if a probe at construction time found the
            backend reachable AND the model registered with it.
        reason_unavailable: Human-readable cause when ``available_now``
            is False (so the GUI dropdown can show a tooltip).
    """

    id: str
    label: str
    dim: int
    slot: str
    backend: str
    available_now: bool
    reason_unavailable: Optional[str] = None


class NoEmbeddingBackendError(RuntimeError):
    """Raised when no embedding backend is reachable.

    The construction of this exception triggers the failure-capture
    side-effects (writing the JSONL log + the EMBEDDING_FAILURES.md
    hint). Catching and re-raising does NOT re-trigger them — capture
    happens exactly once per exception instance.

    Attributes:
        attempted_backends: List of backend ids we tried
            (``["ollama", "codeembed", "openai"]``).
        error_per_backend: Map of backend id → human-readable cause.
        install_root: Project root used during the failed
            ``for_project()`` call (None for module-level discovery).
    """

    def __init__(
        self,
        message: str,
        *,
        attempted_backends: list[str] | None = None,
        error_per_backend: dict[str, str] | None = None,
        install_root: Path | None = None,
        env_snapshot: dict[str, str] | None = None,
        capture: bool = True,
    ) -> None:
        super().__init__(message)
        self.attempted_backends = list(attempted_backends or [])
        self.error_per_backend = dict(error_per_backend or {})
        self.install_root = install_root
        self.env_snapshot = dict(env_snapshot or {})
        if capture:
            _write_failure_jsonl(self)
            _write_failure_markdown(self)
            _write_failure_deferral(self)


# ---------------------------------------------------------------------------
# Failure capture
# ---------------------------------------------------------------------------

# Env vars whose values are safe to capture verbatim. Anything else
# (notably OPENAI_API_KEY) gets redacted before serialisation.
_SAFE_ENV_KEYS: tuple[str, ...] = (
    "LOCAL_MODELS_URL",
    # Captured while it is still the one-release read fallback (v0.2.112
    # deletes the fallback, and this entry with it).
    "OLLAMA_URL",
    "CODE_EMBED_SERVICE_URL",
    "CODE_EMBED_BACKEND",
    "CODE_EMBED_MODEL",
    "EMBEDDING_MODEL",
    "ACTIVE_EMBEDDING",
    "DUAL_EMBEDDING_ENABLED",
    "KG_COLLECTION",
    "SHARED_KG_COLLECTION",
    "DEVELOPMENT_COLLECTION",
    "PROJECT_NAME",
    "WEAVIATE_URL",
)


def _redacted_env_snapshot() -> dict[str, str]:
    """Snapshot relevant env vars for the failure log, redacting secrets."""
    out: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key, "")
        if val:
            out[key] = val
    # Redact: presence + length only — no character of the key reaches the
    # failure log (v0.2.97; it used to carry a 4-char prefix). Resolved the
    # way the service resolves it — the ONE resolver, this project's
    # dedicated vco_openai_api_key first then the shared slot (OD-4,
    # v0.2.102; the environment has not been a source since v0.2.98), so
    # this entry reports the key VCO would actually use.
    from vco_lib.openai_key import resolve_openai_api_key

    api_key = resolve_openai_api_key()
    out["OPENAI_API_KEY"] = f"<redacted len={len(api_key)}>" if api_key else "<unset>"
    return out


def _failure_jsonl_path() -> Path:
    """The embedding-failure jsonl, resolved — NOT a fixed path.

    It is NO LONGER under ``~/.claude``: v0.2.92 W7 moved the metrics home to
    ``<vct_root_dir()>/metrics`` and ``paths.claude_metrics_dir`` became a
    deprecated ALIAS that moved with it. This docstring used to name the old
    location, and four shipped scripts copied that string into messages they
    printed at users — pointing them at a file the rows are not in. Interpolate
    this function; never restate the path.

    Routed through :func:`vco_lib.paths.claude_metrics_dir` rather than
    reconstructing ``Path.home() / ".claude"`` inline, because inline was
    unsteerable: with no override anywhere in the chain, the test suite's
    fixture failures appended to the maintainer's REAL telemetry stream on
    every local ``pytest tests/`` (v0.2.92 W-CLAUDE; rows identifiable by
    ``"attempted_backends": []`` / ``"install_root": null``). Import is
    hard — a failing ``vco_lib`` import means a broken install, and this
    module is itself ``vco_lib``.
    """
    return claude_metrics_dir() / "embedding_failures.jsonl"


def _project_surface_root(install_root: Path | None) -> Path | None:
    """The folder whose per-project failure surfaces (the ``.md`` hint and the
    ``UPDATE_DEFERRED`` ledger + ``CLAUDE.md`` reminder) this run may touch, or
    None.

    Only a VCO project/install qualifies — the marker rule of
    :func:`vco_lib.project_root.looks_like_vco_project` (``.claude/settings.json``
    or ``.claude/env``). The cwd rung of :func:`_detect_project_root` already
    required it, but the explicit / ``KG_BASE_DIR`` / ``VCT_ORCHESTRATOR_ROOT``
    rungs accept ANY existing folder — and a bare source checkout (a CI clone of
    the orchestrator repo, which every spawned child inherits as
    ``VCT_ORCHESTRATOR_ROOT``) then got a ledger rendered into it and a
    "Pending VCO action" block spliced into its TRACKED ``CLAUDE.md``. A folder
    that is not a VCO project has no launcher banner and no session that reads
    its ledger, so the row informs nobody there; the machine-level JSONL log
    (:func:`_write_failure_jsonl`) still records the outage. "Could not
    confirm" ⇒ do nothing (the project_root rule: writers skip, never guess).
    """
    if install_root is None:
        return None
    from vco_lib.project_root import looks_like_vco_project  # noqa: PLC0415

    if not looks_like_vco_project(install_root):
        logger.debug(
            "embedding failure surfaces skipped for %s: not a VCO project "
            "(no .claude/settings.json or .claude/env)", install_root,
        )
        return None
    return install_root


def _failure_markdown_path(install_root: Path | None) -> Path | None:
    """``<install_root>/.claude/context/EMBEDDING_FAILURES.md``.

    Returns None if ``install_root`` is None (module-level discovery
    failures have no project to write the hint into) or is not a VCO
    project (:func:`_project_surface_root`).
    """
    root = _project_surface_root(install_root)
    if root is None:
        return None
    return root / ".claude" / "context" / "EMBEDDING_FAILURES.md"


def _write_failure_jsonl(exc: NoEmbeddingBackendError) -> None:
    """Append one JSON line per failure to ``~/.claude/metrics/...``.

    Soft-fail: any IO error here is logged but does not propagate
    (we're already inside an error path; don't make it worse).
    """
    path = _failure_jsonl_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "install_root": str(exc.install_root) if exc.install_root else None,
            "attempted_backends": exc.attempted_backends,
            "error_per_backend": exc.error_per_backend,
            "env_snapshot": exc.env_snapshot or _redacted_env_snapshot(),
            "message": str(exc),
        }
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as e:
        logger.warning("Failed to write embedding failure JSONL: %s", e)


_MD_TEMPLATE = """# Embedding backend failure

**Timestamp**: {ts}
**Install root**: `{install_root}`
**Attempted backends**: {backends}

## Per-backend errors

{per_backend}

## What this means

`EmbeddingService.for_project()` tried every embedding backend
configured for this install and none of them were reachable. Until at
least one backend comes back online, KG syncs / code-graph indexing /
search calls that require fresh vectors will fail or be skipped.

## How Claude can help

Ask Claude to investigate the detailed failure log at:

  `{jsonl_path}`

The log lists every attempt with the redacted env snapshot. Claude can
read it, diagnose which service is down (the local model server not running, CodeEmbed
container OOM'd, OpenAI key revoked, etc.), and walk you through the
fix.

This file is auto-cleared the next time
`EmbeddingService.for_project()` succeeds.
"""


def _write_failure_markdown(exc: NoEmbeddingBackendError) -> None:
    """Write the Claude-readable hint file (soft-fail).

    Skips when ``install_root`` is None (no project context) or is not a VCO
    project (:func:`_project_surface_root`).
    """
    path = _failure_markdown_path(exc.install_root)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        per_backend_lines: list[str] = []
        if exc.error_per_backend:
            for backend, msg in sorted(exc.error_per_backend.items()):
                per_backend_lines.append(f"- **{backend}**: {msg}")
        else:
            per_backend_lines.append("- (no per-backend errors recorded)")
        content = _MD_TEMPLATE.format(
            ts=datetime.now(timezone.utc).isoformat(),
            install_root=str(exc.install_root) if exc.install_root else "(unknown)",
            backends=", ".join(exc.attempted_backends) or "(none)",
            per_backend="\n".join(per_backend_lines),
            jsonl_path=_failure_jsonl_path(),
        )
        path.write_text(content, encoding="utf-8")
    except OSError as e:
        logger.warning("Failed to write embedding failure markdown: %s", e)


def _clear_failure_markdown(install_root: Path | None) -> None:
    """Remove the EMBEDDING_FAILURES.md hint after a successful construction.

    No-op if the file or its directory doesn't exist. Soft-fail on IO.
    """
    path = _failure_markdown_path(install_root)
    if path is None or not path.exists():
        return
    try:
        path.unlink()
    except OSError as e:
        logger.debug("Failed to clear embedding failure markdown: %s", e)


# ---------------------------------------------------------------------------
# Deferral integration (v0.2.18 Commit 11 / observability)
#
# Reuses the existing DeferralReport / UPDATE_DEFERRED.md mechanism so the
# failure shows up on the launcher's GUI deferral banner alongside any
# other unresolved install actions. The launcher reads UPDATE_DEFERRED.md
# and surfaces the same condition_id; CLAUDE.md gets a wrapped reminder
# block injected automatically via DeferralReport.write().
#
# Soft-fail throughout — deferral_report is part of vco_lib but the import
# is local to the function so a circular-import or partial-install state
# can't break the embedding failure path (we're already in a failure
# branch; don't compound it).
# ---------------------------------------------------------------------------

_DEFERRAL_CONDITION_ID = "kg_summary_no_backend"


def _write_failure_deferral(exc: "NoEmbeddingBackendError") -> None:
    """Write/refresh a ``kg_summary_no_backend`` entry in UPDATE_DEFERRED.md.

    The entry points at the JSONL log + the .md hint and lists the exact
    backends probed. This is the third surface (alongside the JSONL log
    + the EMBEDDING_FAILURES.md hint) so the GUI deferral banner can pick
    up the failure without reading our private files.

    Skips when ``install_root`` is None or not a VCO project
    (:func:`_project_surface_root` — no project to write into).
    Soft-fail on any error — never propagates.
    """
    root = _project_surface_root(exc.install_root)
    if root is None:
        return
    try:
        # Local import: avoid circular-import risk if deferral_emit ever
        # imports from embedding_service (it doesn't today, but the import
        # is cheap and the safety margin is worth it on the error path).
        # v0.2.83 (WP-B1): routed through the ONE emitter home
        # (vco_lib.deferral_emit) — locked read-modify-write.
        from vco_lib.deferral_emit import DeferralEntry, emit

        backends = ", ".join(exc.attempted_backends) or "(none)"
        per_backend_lines: list[str] = []
        for backend, msg in sorted(exc.error_per_backend.items()):
            per_backend_lines.append(f"- {backend}: {msg}")
        per_backend_block = "\n".join(per_backend_lines) or "(no per-backend errors recorded)"

        detected = (
            f"EmbeddingService.for_project() found no reachable backend. "
            f"Backends probed: {backends}. "
            f"Per-backend errors: {per_backend_block}"
        )
        why_deferred = (
            "Cannot auto-fix: the user must bring up a local backend "
            "(the local model server / CodeEmbed) or store an OpenAI key in the secrets "
            "panel — this project's dedicated vco_openai_api_key or the "
            "shared openai_api_key slot (v0.2.102). "
            "KG syncs and code-graph indexing that require fresh vectors "
            "are blocked until at least one backend comes back online."
        )
        command_to_apply = (
            "bash claude_mcp_servers/start-all.sh   "
            "# OR: start the local model server via the container engine, OR: store a key in VCO's "
            "OpenAI slot (`vct set --shared --key openai_api_key`, value on "
            "stdin — never in argv or shell history — or the launcher's "
            "Preferences → Secrets → Shared (this user))"
        )
        hint_md = _failure_markdown_path(exc.install_root)
        kg_refs: list[str] = []
        if hint_md is not None:
            try:
                kg_refs.append(str(hint_md.relative_to(root)))
            except ValueError:
                kg_refs.append(str(hint_md))
        kg_refs.append(str(_failure_jsonl_path()))

        emit(
            root,
            DeferralEntry(
                condition_id=_DEFERRAL_CONDITION_ID,
                title="Embedding backend unreachable; KG seed deferred",
                detected=detected,
                why_deferred=why_deferred,
                command_to_apply=command_to_apply,
                severity="warning",
                kg_node_refs=kg_refs,
            ),
            log=logger,
        )
    except Exception as e:  # noqa: BLE001 — soft-fail on the error path
        logger.warning("Failed to write embedding failure deferral entry: %s", e)


def _clear_failure_deferral(install_root: Path | None, *, code_backend_ok: bool = True) -> None:
    """Mark the ``kg_summary_no_backend`` entry resolved (paired with success).

    No-op if there's no deferral file or no matching entry. A root that is
    not a VCO project (:func:`_project_surface_root`) is resolved ONLY when its
    ledger file already exists: even a no-op resolve opens the ledger lock,
    creating ``.claude/context/`` in a folder that never had one, but a ledger
    a pre-v0.2.104 run rendered there (it had no project gate) would otherwise
    never clear (R32 NIT). Resolving it only removes this module's own rows.
    Soft-fail.
    """
    root = _project_surface_root(install_root)
    if root is None:
        if install_root is None:
            return
        from vco_lib.deferral_report import _DEFERRED_JSON_REL, _DEFERRED_REL  # noqa: PLC0415

        if not ((install_root / _DEFERRED_REL).exists()
                or (install_root / _DEFERRED_JSON_REL).exists()):
            return
        root = install_root
    try:
        # v0.2.83 (WP-B1): resolve through the ONE emitter home — the locked
        # read-modify-write reads the current report, tombstones + drops the
        # condition, and writes once (deleting the file when empty).
        # resolve_conditions is a safe no-op when the entry isn't present.
        from vco_lib.deferral_emit import resolve_conditions

        ids = (_DEFERRAL_CONDITION_ID,)
        if code_backend_ok:
            from vco_lib.embedding_pull_plan import CODE_EMBED_UNAVAILABLE_CID

            ids += (CODE_EMBED_UNAVAILABLE_CID,)
        resolve_conditions(root, ids, log=logger)
    except Exception as e:  # noqa: BLE001 — soft-fail; success path must not fail
        logger.debug("Failed to clear embedding failure deferral entry: %s", e)


# ---------------------------------------------------------------------------
# Project root resolution
# ---------------------------------------------------------------------------


def _detect_project_root(explicit: Path | None = None) -> Path | None:
    """Resolve the install_root used for failure-capture and config.

    Resolution order:

      1. Explicit ``project_root`` arg to ``for_project()``.
      2. ``KG_BASE_DIR`` env var (set by VS Code extension; equivalent
         to the workspace root).
      3. ``VCT_ORCHESTRATOR_ROOT`` env var (set by the launcher when
         spawning the bundled scripts).
      4. The nearest VCO project at or above ``Path.cwd()`` —
         :func:`vco_lib.project_root.find_vco_project_root`: a folder with
         ``.claude/settings.json`` or ``.claude/env``, never the user's
         home. Pre-v0.2.102 this was "the cwd, if it holds any ``.claude/``",
         so a stray ``<sub>/.claude/state`` (planted by the bare-cwd state
         writers W6-W fixed) was taken for an install root and got a
         deferral ledger + a rewritten ``CLAUDE.md``.
      5. None — caller is responsible for handling "no project context"
         (currently means the failure-markdown hint isn't written).
    """
    if explicit is not None:
        return Path(explicit).resolve()

    for env_var in ("KG_BASE_DIR", "VCT_ORCHESTRATOR_ROOT"):
        v = os.environ.get(env_var, "").strip()
        if v:
            p = Path(v).resolve()
            if p.exists():
                return p

    from vco_lib.project_root import find_vco_project_root  # noqa: PLC0415

    return find_vco_project_root()


# ---------------------------------------------------------------------------
# EmbeddingService
# ---------------------------------------------------------------------------


# Default backend-URL constants. These mirror the values in install.py
# and the MCP server — keeping them in one place avoids the historical
# fragmentation that motivated this whole refactor.
#: Kept for callers that import it; the RESOLUTION of the local model server
#: URL is :func:`vco_lib.local_model_server.endpoint.base_url`.
DEFAULT_OLLAMA_URL = _LOCAL_MODELS_DEFAULT_URL
#: Kept for callers that import it; the RESOLUTION of the code-embed base URL
#: now lives in ``vco_lib.code_embed_image.service_base_url`` (see
#: ``_shared_service_base_url`` below), which also honours ``CODE_EMBED_PORT``.
DEFAULT_CODE_EMBED_URL = "http://localhost:11440"
#: One home with the profile->model table that yields it
#: (:data:`vco_lib.embedding_selection.TEXT_MODEL_QWEN3`) — the default text
#: embedder and the qwen3 row of that table are the same fact, and a literal
#: here could drift from it.
class OpenAIEmbeddingsConsentRefusal(NoEmbeddingBackendError):
    """An OpenAI EMBEDDING call (KG text or code graph) without the
    embeddings consent (v0.2.102 W6-B2, :mod:`vco_lib.openai_consent`).

    PERMANENT: no probe can grant consent, so ``_raise_if_code_backend_down``
    raises it on every code embed regardless of reachability — nothing pays,
    nothing silently re-routes to another embedder.
    """

    permanent = True

    def __init__(self, message: str, model_id: str) -> None:
        super().__init__(
            message,
            attempted_backends=["openai"],
            error_per_backend={"openai": "openai_embeddings_consent not granted"},
            capture=False,
        )
        self.model_id = model_id


DEFAULT_TEXT_MODEL = TEXT_MODEL_QWEN3
DEFAULT_CODE_MODEL = "codesage-large-v2"


def _shared_service_base_url(explicit: "str | None" = None) -> str:
    """The code-embed base URL, from the ONE shared resolver.

    Imported lazily and wrapped in a thin function so the two call sites in
    this module name a single thing (per the one-concern-one-home rule) rather
    than repeating an import + call. ``code_embed_image`` imports only stdlib
    at module level, so there is no cycle back into this module.
    """
    from vco_lib.code_embed_image import service_base_url

    return service_base_url(explicit)


# v0.2.69 FIX 3: per-embed-REQUEST timeout (the correct granularity).
#
# Background: install.py used to wrap the WHOLE sync_knowledge_graph.py
# subprocess in a per-PROCESS timeout (600s / 900s). Those fired on
# legitimate slow re-embeds — a snowflake-arctic re-embed on a cold CPU
# can take far longer than any whole-process cap we'd pick, and killing
# it mid-seed strands the user. Per the maintainer ruling, there is NO
# per-process timeout on install/seed; the only guard is at CHUNK
# granularity — i.e. one HTTP embed request for one chunk.
#
# This timeout bounds a SINGLE embed request. A genuinely-wedged embedder
# (hung socket, dead container holding the connection) fails within the
# cap instead of hanging forever; a slow-but-progressing one — where each
# chunk completes under the cap — runs to completion no matter how many
# chunks there are. Override via ``VCT_EMBED_REQUEST_TIMEOUT_SECS`` when
# hardware is unusually slow (or to tighten it on fast machines). Applies
# to every embed backend (Ollama / CodeEmbed / OpenAI) — the value is
# threaded into each adapter at construction.
#
# v0.2.102 r2: raised from 180 s. The CodeEmbed service now QUEUES
# over-capacity requests (owner rule: none dropped) up to its
# ``CODE_EMBED_QUEUE_WAIT_SECS`` bound (server default 600 s), and a client
# deadline BELOW the server's queue bound would abort requests the server is
# still legitimately holding — a drop by another name. The client-side floor
# lives in ONE home: ``vco_lib.retry_after.CODE_EMBED_CLIENT_TIMEOUT_SECS``
# (660 s = queue bound + margin); the old "~6x the 30 s/chunk arctic-on-CPU
# boundary" sizing stays satisfied an order of magnitude over.
DEFAULT_EMBED_REQUEST_TIMEOUT_SECS = CODE_EMBED_CLIENT_TIMEOUT_SECS
EMBED_REQUEST_TIMEOUT_ENV = "VCT_EMBED_REQUEST_TIMEOUT_SECS"


def _resolve_embed_request_timeout() -> float:
    """Return the per-embed-request timeout in seconds.

    Reads ``VCT_EMBED_REQUEST_TIMEOUT_SECS`` (a positive number of
    seconds); falls back to :data:`DEFAULT_EMBED_REQUEST_TIMEOUT_SECS`
    when the var is unset, empty, non-numeric, or non-positive. A
    non-positive or garbage value is treated as "use the default"
    rather than disabling the guard, because an unbounded embed request
    is exactly the wedge this fix exists to prevent.

    Returns:
        A positive float — the ``timeout=`` value passed to every embed
        HTTP call.
    """
    from vco_lib.env_values import env_float  # noqa: PLC0415 — the one env-float reader

    val = env_float(EMBED_REQUEST_TIMEOUT_ENV, None)
    # This reader's extra: a set-but-bad value is SAID (quoted as set).
    raw = os.environ.get(EMBED_REQUEST_TIMEOUT_ENV, "").strip()
    if val is None:
        if not raw:
            return DEFAULT_EMBED_REQUEST_TIMEOUT_SECS
        logger.warning(
            "%s=%r is not a number; using default %.0fs",
            EMBED_REQUEST_TIMEOUT_ENV,
            raw,
            DEFAULT_EMBED_REQUEST_TIMEOUT_SECS,
        )
        return DEFAULT_EMBED_REQUEST_TIMEOUT_SECS
    if val <= 0:
        logger.warning(
            "%s=%r is not positive; using default %.0fs (an unbounded "
            "embed request is the wedge this guard prevents)",
            EMBED_REQUEST_TIMEOUT_ENV,
            raw,
            DEFAULT_EMBED_REQUEST_TIMEOUT_SECS,
        )
        return DEFAULT_EMBED_REQUEST_TIMEOUT_SECS
    return val


# v0.2.71 Piece 5c — second-slot enrichment write toggle (default OFF).
#
# THE COST (audit `update-all-kg-reembed-serialization-2026-06-30.md` §5):
# ``embed_text_all_configured`` / ``embed_code_all_configured`` populate the
# ACTIVE named slot PLUS every other reachable backend's slot (qwen3, openai,
# codesage). On an arctic-active install with Ollama up that means TWO embed
# calls per write (arctic2_embed + qwen3_embed) — the "doubling" multiplier
# the tester saw, compounding the concurrency problem under contention.
#
# THE FEATURE IT SERVES (user, 2026-06-30): the second slot exists so a later
# model SWITCH (qwen3 → openai, arctic → qwen3) doesn't require a full
# re-embed — the destination slot is already populated. The user also wants
# the option to populate BOTH slots so BOTH the arctic AND qwen3 RL-module
# neural nets can have their embedding spaces filled. It is a REAL feature,
# not waste — but it doubles embed cost, so per user decision it is now
# **opt-in, DEFAULT OFF**.
#
# ``DUAL_EMBEDDING_ENABLED`` (default true in sync_knowledge_graph.py,
# analyze_code_graph.py, search_knowledge.py) is NOT a dual-WRITING switch
# despite its name (L1-F25): it selects the named-vector LAYOUT (target_vector
# on reads, a named-vector dict on writes). Whether a second embedder is
# written — and therefore pulled (vco_lib.embedding_pull_plan) — is decided
# only by ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` and ``DUAL_EMBEDDING_ARCTIC_SECONDARY``.
#
# WHY A DEDICATED FLAG (not flipping ``DUAL_EMBEDDING_ENABLED``): in the MCP
# server + sync scripts, ``DUAL_EMBEDDING_ENABLED`` ALSO selects named-vector
# schema/read/write. Flipping ITS default to false would make searches stop
# passing ``target_vector`` (server.py:7108) and make writes emit a FLAT
# vector into a named-vector collection (sync_knowledge_graph.py
# ``_build_vector_arg`` legacy branch + collection.data.insert), BREAKING
# reads and writes on every existing install. This flag isolates ONLY the
# second-slot WRITE fan-out: the active named slot is ALWAYS written (so reads
# and existing dual data stay queryable), the SECONDARY slots are written only
# when this is explicitly enabled. Default OFF = the cost saving; set to true
# to keep the multi-slot model-switch-without-re-embed + dual-net enrichment.
#
# Opt-in: ``DUAL_EMBEDDING_WRITE_ALL_SLOTS=true``.
DUAL_EMBEDDING_WRITE_ALL_SLOTS_ENV = "DUAL_EMBEDDING_WRITE_ALL_SLOTS"


def _resolve_write_all_slots(env: "Optional[Mapping[str, str]]" = None) -> bool:
    """Return whether to write the SECONDARY enrichment slots on each embed.

    Default FALSE (v0.2.71 Piece 5c — opt-in). The active slot is always
    written regardless; this only controls the qwen3/openai/codesage
    secondary fan-out. Any value other than a truthy string ("1"/"true"/
    "yes"/"on", case-insensitive) resolves to False.

    ``env`` (v0.2.106) reads a PROJECT's projected env instead of this
    process's — the secondary-backfill scheduler asks it for a folder it is
    not running in (``vco_lib.kg_secondary_backfill``).
    """
    source = os.environ if env is None else env
    raw = str(source.get(DUAL_EMBEDDING_WRITE_ALL_SLOTS_ENV, "") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


# ── WP-O (2026-07-22): arctic as a locally-served SECONDARY text slot ─────────
#
# R2-5 gap: the secondary text fan-out was qwen3 + openai ONLY, so a
# qwen3-ACTIVE install could never populate the ``arctic2_embed`` named slot —
# the user's arctic RL corpus stayed empty on their own machine (arctic only
# ever appeared when it was the ACTIVE model). The user ruling: the dual-model
# logging component EXISTS; make arctic work as the configured secondary rather
# than forcing an ACTIVE switch.
#
# This adds a SECOND opt-in flag layered on top of ``DUAL_EMBEDDING_WRITE_ALL_SLOTS``:
# arctic is fanned out to ``arctic2_embed`` (via Ollama
# ``snowflake-arctic-embed2:latest``, 1024-dim) as a secondary ONLY WHEN:
#
#   1. ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` is on (the master secondary gate — no
#      secondary is ever written without it), AND
#   2. ``DUAL_EMBEDDING_ARCTIC_SECONDARY`` is on (this flag), AND
#   3. arctic is NOT already the ACTIVE slot (no self-duplication).
#
# Why a DEDICATED flag rather than "arctic is always a secondary under write-all":
# arctic is a locally-served Ollama model, so on a machine that has it pulled the
# fan-out would double every KG write's embed cost silently the moment write-all
# flips on. openai-secondary is self-gating (needs a key); qwen3-secondary is the
# default-always-present model. arctic is neither — a user who wants the qwen3
# corpus but not the arctic one must be able to keep it off. Default OFF; the
# arctic corpus is opt-in exactly like the master write-all fan-out.
#
# The model id is resolvable via ``LEGACY_TEXT_EMBEDDING_MODEL`` in the MCP layer
# for back-compat, but the canonical secondary-fan-out constant lives HERE (the
# SSOT embedding layer). It maps to the ``arctic2_embed`` slot via TEXT_SLOT_MAP
# (``snowflake-arctic-embed2`` → ``arctic2_embed``, 1024) — the SAME slot the
# arctic-ACTIVE path and the dual-log other-slot resolver already use, so a
# secondary-written arctic vector is byte-space-identical to an active one.
DUAL_EMBEDDING_ARCTIC_SECONDARY_ENV = "DUAL_EMBEDDING_ARCTIC_SECONDARY"

# Canonical Ollama model id for the arctic secondary slot. Matches
# ``_model_id_for_active("arctic")`` and the MCP layer's
# ``LEGACY_TEXT_EMBEDDING_MODEL`` default so every arctic embed — active,
# secondary, or dual-log re-embed — hits the identical backend + num_ctx.
ARCTIC_SECONDARY_MODEL = "snowflake-arctic-embed2:latest"


def _resolve_arctic_secondary(env: "Optional[Mapping[str, str]]" = None) -> bool:
    """Return whether to fan out an arctic ``arctic2_embed`` SECONDARY slot.

    Default FALSE (opt-in). This is a SECOND-layer gate: it only has any effect
    when ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` is ALSO on (the master secondary gate)
    AND arctic is not already the active slot. Any value other than a truthy
    string ("1"/"true"/"yes"/"on", case-insensitive) resolves to False.

    See ``DUAL_EMBEDDING_ARCTIC_SECONDARY_ENV`` for the full rationale.
    ``env`` as in :func:`_resolve_write_all_slots`.
    """
    source = os.environ if env is None else env
    raw = str(source.get(DUAL_EMBEDDING_ARCTIC_SECONDARY_ENV, "") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


# ── P299-B4 (v0.2.101): secondary-slot circuit breaker ────────────────────────
#
# A missing secondary model (e.g. ``snowflake-arctic-embed2`` not pulled) makes
# every secondary fan-out attempt raise, and the pre-breaker code CALLED the
# dead backend and logged a fresh warning on every embed — hours of identical
# 404s in one sync, and a WAN round trip per embed for the OpenAI secondaries
# (P299 §5; V0299-OUTAGE-INVESTIGATION §5). The breaker SKIPS the call once the
# slot is known to be down.
#
# Correctness is UNCHANGED, by design: an OPEN breaker omits the slot from the
# returned dict exactly as a failure does, so callers, the ``truncated_slots``
# record and the stored-vector semantics need no change (the slot is optional /
# opt-in, so skipping it can never reduce active-slot functionality). The
# ACTIVE slot is NEVER routed through the breaker — a primary-backend outage is
# never quietened or skipped.
#
# State machine, per slot, per instance (``_SecondarySlotBreaker``):
#   * CLOSED    — the attempt runs. Success drops the state (fresh count next
#                 time). A failure bumps the consecutive-failure count; below
#                 the threshold the per-call warning is kept (an isolated
#                 failure stays visible).
#   * OPEN      — tripped at the threshold (ONE consolidated warning naming the
#                 remedy). The backend is NOT called; the slot is omitted.
#   * HALF-OPEN — after a cool-down the breaker lets ONE probe through, so a
#                 slot that recovers is picked back up WITHOUT a process
#                 restart. (Pure skip-for-process-life could never earn the
#                 success that closes it.) Success CLOSES the breaker; a failed
#                 probe RE-OPENS it and restarts the cool-down.
#
# Half-open trigger: ``HALF_OPEN_SKIPS`` skipped calls OR ``HALF_OPEN_SECS``
# seconds since opening, whichever comes first. Both legs are needed: a busy
# sync reaches the call count in seconds, while an idle process needs the clock
# leg. The cool-down is deliberately short (60 s, not the origin's ~10 min)
# because a localhost probe is free and the RL-corpus standing rule favours
# quick recovery; corpus loss is bounded by one probe interval.
#
# N = 3 mirrors the watchdog's conservative give-up threshold
# (``infra_watchdog.rs::MAX_CONSECUTIVE_FAILURES``): three consecutive failures
# is a persistent fault, not a blip. A slot that keeps failing re-reports its
# running count every ``REPORT_EVERY`` suppressed calls, so the log stays honest
# about how long the outage has run (a one-shot line could not tell 4 failures
# from 40 000).
SECONDARY_BREAKER_THRESHOLD = 3
SECONDARY_BREAKER_HALF_OPEN_SKIPS = 100
SECONDARY_BREAKER_HALF_OPEN_SECS = 60.0
SECONDARY_BREAKER_REPORT_EVERY = 500

# The remedy named in the consolidated warning — what to check / pull /
# configure to bring the slot back. The origin asked for the remedy inline
# ("pull the model or disable DUAL_EMBEDDING_ARCTIC_SECONDARY"); ONE home here
# so every slot names a concrete action and the trip line can never drift from
# the fix.
_SECONDARY_SLOT_REMEDIES: dict[str, str] = {
    "qwen3_embed": (
        "check the local model server is running and place the model "
        "(`python -m vco_lib.embedding_pull_plan ensure`)"
    ),
    "arctic2_embed": (
        "place the model (`python -m vco_lib.embedding_pull_plan ensure`) or disable "
        "`DUAL_EMBEDDING_ARCTIC_SECONDARY`"
    ),
    "openai_text_embed": (
        "check the OpenAI key / rate limit, or disable the secondary fan-out "
        "with `DUAL_EMBEDDING_WRITE_ALL_SLOTS=false`"
    ),
    "codesage_embed": (
        "check the code-embed service (`CODE_EMBED_SERVICE_URL`), or leave the "
        "code graph on its active embedder"
    ),
    "openai_code_embed": (
        "check the OpenAI key / rate limit, or disable the secondary fan-out "
        "with `DUAL_EMBEDDING_WRITE_ALL_SLOTS=false`"
    ),
}
_SECONDARY_SLOT_REMEDY_DEFAULT = (
    "check the slot's backend and its model / credentials, or disable its "
    "secondary fan-out"
)


@dataclass
class _SecondarySlotBreaker:
    """Per-slot circuit-breaker state (see the P299-B4 block above).

    ``failures`` counts consecutive failed ATTEMPTS (drives the trip and a
    probe-fail re-open). ``skipped`` counts calls skipped while OPEN (cumulative
    for the outage, so the running count shown in the log only grows).
    ``skips_since_probe`` is the count-leg trigger for the half-open probe;
    ``opened_at`` is a monotonic timestamp for the time-leg trigger (both reset
    per cool-down). ``probing`` is set while a probe is in flight so a
    concurrent call keeps skipping. ``last_report_count`` is the
    ``failures + skipped`` value of the last emitted line (drives the periodic
    re-report).
    """

    failures: int = 0
    skipped: int = 0
    skips_since_probe: int = 0
    open: bool = False
    probing: bool = False
    opened_at: float = 0.0
    last_report_count: int = 0


# ── WP-O rework (2026-07-22, no-functionality-loss rule) ──────────────────────
#
# STANDING RULE: the ACTIVE slot's chunk fidelity must NEVER drop below the
# single-write baseline. A dual-write install must produce active-slot data
# byte-≥-identical to a single-write install. So chunk boundaries follow the
# ACTIVE model's OWN preset (unclamped) — the min-across-slots clamp that the
# G5/fix-r2 pass introduced is REMOVED from active-slot sizing (it degraded qwen3
# to arctic's 4 096 tier). The SECONDARY slot is the degradable one.
#
# DEGRADATION MECHANISM (tagged, secondary-only): when a chunk exceeds a
# secondary Ollama model's num_ctx, we embed a BOUNDED LEADING SUB-WINDOW of the
# text (the model's own num_ctx worth) rather than handing the full chunk to
# Ollama and letting it SILENTLY truncate at num_ctx. The sub-window boundary is
# EXPLICIT and the fact is reported to the caller as ``truncated=True``. The KG
# write path (``store_knowledge_node``) reads the per-call truncated set via
# ``embed_text_all_configured_tagged`` and PERSISTS it on THREE surfaces:
#   1. the ``truncated_slots`` Weaviate chunk property (v0.2.92, m-R6-1) — the
#      COMPLETE per-call record: every configured slot, the ACTIVE one
#      included, whose vector was embedded from a bounded leading sub-window.
#      Its PRESENCE is the era marker a reader uses to tell "this row records
#      all slots" from "this row records only secondaries" — see
#      ``rl_enrichment.TRUNCATED_SLOTS_PROP``.
#   2. the ``secondary_truncated_slots`` Weaviate chunk property (R3-2) — the
#      SECONDARY-only view, derived from the SAME single capture by dropping
#      the active slot, byte-identical to what R3-2 wrote. A truncated arctic
#      vector is no longer indistinguishable from a full-fidelity one in the
#      vector DB; and
#   3. the per-node ``emb_truncated`` field on the v4 RL retrieval events
#      (rl_logger schema v4) — the surface the TRAINER reads (launcher.db
#      ``rl_events``) — on BOTH the dual-log (other-slot) event AND, since
#      v0.2.92, the MAIN (active-slot) event, so per-model dataset assembly
#      can partition truncated-vs-full vectors from the RL event ALONE, with
#      no Weaviate join. The field is tri-state on the wire: true / false
#      when known, ABSENT (= unknown) for pre-v4 events, on-the-fly
#      backfilled vectors, and rows/events that predate the state they are
#      asked for — see ``rl_logger.resolve_emb_truncation_state``.
#      Absence must never be read as "not truncated".
# This is strictly better than the silent-Ollama-truncation status quo (same
# coverage, now labelled AND persisted). Since round-5 the ACTIVE slot's
# truncation is recorded in the SAME per-call record as the secondaries', so the
# active fact is persisted like the secondary fact instead of living in a
# WARNING log. Since v0.2.106 (split on refusal) a stored DOCUMENT is never cut
# on either slot — a refused text is split (``vco_lib.embed_split``) — so the
# record names a slot only for a search QUERY that was cut to a leading window.
#
# We approximate the num_ctx-worth of text by a CHARACTER budget derived from
# num_ctx. v0.2.92 defect-1 fix (2026-09-04): the budget uses PER-MODEL
# MEASURED-MINIMUM chars/token ratios — NOT the chunker's model-agnostic
# ``CHARS_PER_TOKEN_TEXT`` (4), which is a chunking unit and over-counts the
# chars a dense tokenizer actually fits (arctic measured as low as 2.30
# chars/token, so a "4 096-token" 16 384-char budget was really 4 158-7 124
# true tokens against a 4 096 window). The MINIMUM is used, not the median,
# because the minimum is what overflows. A 25% safety margin (user-set
# 2026-09-04; do NOT widen it without a new measurement) is then taken OFF the
# top: char_budget = num_ctx × ratio_min × (1 − 0.25).
#
# Measured real-content ratios behind the table (defect-1 investigation,
# 2026-09-04): snowflake-arctic-embed2 min/median/max = 2.30 / 3.195 / 3.87;
# qwen3-embedding = 2.547 / 3.977 / 4.669.
#
# ONE HOME for these ratios: this table. A drifted duplicate token table
# already caused a live 4x over-budget bug this cycle — do not copy these
# numbers anywhere else. This is DELIBERATELY a different table from
# ``chunking.CHARS_PER_TOKEN_TEXT`` (frozen, the chunk-boundary unit): the
# chunker sizes chunk boundaries; this table bounds what is HANDED to a
# secondary embedder, and the two must not be coupled.
#
# Unmeasured-but-registered models (e.g. text-embedding-3-small, jina-code) get
# the measured FLOOR (the smallest ratio measured across the shipped models): an
# unmeasured tokenizer is a genuine unknown, and under-filling a window is a
# fidelity cost while over-filling it is the silent truncation this bound
# exists to prevent.
# MEDIAN, not minimum — and the reason is measured, not preferential.
#
# Declaring the measured MINIMUM ratio makes the bound safe for the densest
# conceivable chunk, but it truncates everything else far too early: on a real
# project corpus the minimum-ratio bound truncated 312 of 859 chunks (36.3%),
# against 40 (4.7%) before — roughly 300 chunks losing text that would have
# fitted the window comfortably. For the SECONDARY slot, whose whole purpose is
# to be a faithful training corpus, that is a large self-inflicted loss.
#
# Declaring the MEDIAN is safe because a denser-than-median chunk is not lost
# silently: the server REFUSES an over-window input (the contract Ollama's
# `truncate: false` gave), and a row writer splits the refused chunk into rows for every model until each
# piece fits (`_embed_secondary_with_refusal_retry` → `_embed_whole_or_refuse`,
# v0.2.106; a QUERY still shrinks — the history below is the shrink ladder's).
#
# CORRECTED (round-3/4). This block previously claimed truncation was "detected
# EXACTLY" from `prompt_eval_count` pinning at `num_ctx`, and concluded "so
# there is no retry". Both halves were wrong:
#   * a pinned count means the window was FILLED — an exact fit and a
#     truncation produce the identical number, and the server refuses an
#     over-window input (the contract Ollama's `truncate: false` gave), so the
#     pinned case is almost always an exact FIT. Reporting it as truncation flagged the inputs that
#     fit best;
#   * there IS a retry, and there had to be: without one, the server's
#     over-window refusal (the contract Ollama's `truncate: false` gave) was
#     logged and dropped — no vector at all, strictly worse than the truncated-and-tagged vector it
#     replaced.
# Truncation is now known LOCALLY — we tagged it because we sent less than we
# were given — not inferred from the response.
#
# TIERS, because the runner REFUSES rather than truncates (measured
# 2026-09-04, this Ollama build):
#   /api/embed      over-window -> HTTP 400 {"error":"the input length exceeds
#                                            the context length"}
#   /api/embeddings over-window -> HTTP 500, SAME message (legacy endpoint)
# v0.2.111: the local model server (llama-server, /v1/embeddings) refuses the
# same way — HTTP 400 ``exceed_context_size_error`` — and the refusal reaches
# the detector STRUCTURALLY (LocalModelHTTPError.context_overflow).
# A refusal is worse than a truncation: the soft-fail logs a warning and
# persists NOTHING, so the secondary slot gets no vector at all for that chunk.
#
# Tier 1 (MEDIAN) is what we ATTEMPT: it lets typical content embed in full.
# (The cost of declaring the minimum instead is measured in the block above.)
# Tier 2 (MIN) is the FIRST shrink on a refusal. It is NOT a floor, and an
# earlier version of this comment wrongly claimed it was "provably <= num_ctx,
# so it cannot be refused again". That arithmetic used a minimum ratio measured
# on PROSE (2.30 chars/token). Real KG content is much denser — markdown tables
# 1.41, box-drawing 1.61, CJK 1.35 — and refuses at this tier too. With only
# two attempts the second refusal propagated and the slot got NO vector, which
# is the failure the retry exists to prevent, on the dominant non-prose
# content.
#
# So the retry does not STOP at tier 2; it continues by HALVING until the
# runner accepts or reaches `_EMBED_RETRY_FLOOR_CHARS`. That terminates for any
# density, because each step strictly shrinks and the floor cannot exceed any
# supported window. The guarantee comes from the loop, not from a constant.
#
# Tier 2 earns its place by being the LARGEST useful first shrink, not by being
# safe. Halving straight from the attempt over-shrinks exactly the content the
# MIN ratio was measured on: arctic refused at 9 815 would go to 4 907 chars
# (~2 133 tokens at 2.30) when 7 065 (~3 072 tokens) is accepted — a third of
# the window given up. `_shrink_step` therefore takes the larger of {MIN tier,
# half} that is strictly below the current attempt, and once the attempt is at
# or below the MIN tier the sequence is plain halving.
_EMBED_BOUND_CHARS_PER_TOKEN_ATTEMPT: dict[str, float] = {
    "snowflake-arctic-embed2": 3.195,  # measured MEDIAN, real content
    "qwen3-embedding": 3.977,          # measured MEDIAN, real content
    # W1 (2026-09-05): measured with the CodeSage tokenizer inside the
    # code-embed container on real repo Python — budget-window slices
    # aggregate 3.46-3.48 chars/token. Sizes the CODE legs' attempt budget
    # and the first-shrink tier now that the CodeEmbed service leg shrinks.
    "codesage": 3.46,
}
_EMBED_BOUND_MIN_CHARS_PER_TOKEN: dict[str, float] = {
    # Measured MINIMUM over the sampled corpus — the first shrink tier, NOT a
    # proof. Denser content exists (see the block above); the halving loop, not
    # this number, is what guarantees termination.
    "snowflake-arctic-embed2": 2.30,
    "qwen3-embedding": 2.547,
    # Densest budget-window slice observed on the same W1 measurement
    # (the head of a dense module: 3 584 chars -> 1 193 tokens).
    "codesage": 2.96,
}
# First-shrink ratio for models with no measurement: stay on the low side for
# the unknown. Like the table above, a starting point for the loop, not a bound.
_EMBED_BOUND_MIN_CHARS_PER_TOKEN_FLOOR: float = 2.30
# User-set safety margin (2026-09-04). Do NOT exceed 0.25.
_EMBED_BOUND_SAFETY_MARGIN: float = 0.25
#: Chars below which an overflow is not a window problem. The query shrink
#: ladder (`_embed_shrinking_on_overflow`) and the document split
#: (`vco_lib.embed_split`) stop at the SAME value — one home, the split module.
_EMBED_RETRY_FLOOR_CHARS: int = SPLIT_FLOOR_CHARS


def _min_chars_per_token_for(model_id: str, conservative: bool = False) -> float:
    """Measured-minimum chars/token for ``model_id`` (defect-1 ratio home).

    Partial-match lookup mirrors the rule ``chunking._num_ctx_for_model``
    uses (``"qwen3-embedding"`` matches ``"qwen3-embedding:0.6b"`` and vice
    versa). Unmeasured models resolve to the measured FLOOR — the
    conservative side, see the table's comment block.
    """
    table = (_EMBED_BOUND_MIN_CHARS_PER_TOKEN if conservative
             else _EMBED_BOUND_CHARS_PER_TOKEN_ATTEMPT)
    val = table.get(model_id)
    if val is None:
        for key, registered in table.items():
            if key in model_id or model_id in key:
                val = registered
                break
    return float(val) if val is not None else _EMBED_BOUND_MIN_CHARS_PER_TOKEN_FLOOR


# NOTE (round-5): there was a second overflow detector here —
# ``is_length_refusal`` plus an ``_OLLAMA_LENGTH_REFUSAL`` phrase constant —
# added in round 4 without checking that ``_is_context_overflow_error`` (below,
# same file) already existed. It matched NARROWER, returning False for two
# documented older Ollama phrasings, so an older runner's refusal would have
# propagated instead of triggering a retry. Round 4 made it delegate; round 5
# deleted it, because a delegating alias with no production caller is a second
# name for one concern that the next editor has to keep in sync for nothing.
# ``_is_context_overflow_error`` is the one home. Its markers cover the two
# HTTP codes the same cause produces (400 on /api/embed, 500 on the legacy
# /api/embeddings), which is why they match on the MESSAGE, not the status.


def _char_budget_for_model(
    model_id: str,
    conservative: bool = False,
    *,
    full_coverage: bool = True,
) -> int:
    """Char budget for ``model_id``'s num_ctx (0 when the model is unregistered).

    ``num_ctx × chars/token × (1 − 0.25 margin)`` — the defect-1 bound, using
    the MEDIAN ratio by default and the measured-MINIMUM one under
    ``conservative=True``.

    This is an ESTIMATE, not a guarantee. At the measured minimum ratio it
    lands at 75% of the true token window *for content as dense as the sample*
    — and denser content exists (markdown tables 1.41 chars/token, box-drawing
    1.61, CJK 1.35), so a budgeted text CAN still overflow. Nothing may rely on
    this value being unrefusable; the caller splits on refusal
    (``_embed_whole_on_overflow`` / ``vco_lib.embed_split``; a query shrinks,
    ``_embed_shrinking_on_overflow``).
    """
    num_ctx = _num_ctx_for_secondary(model_id)
    if not num_ctx or num_ctx <= 0:
        return 0
    ratio = _min_chars_per_token_for(model_id, conservative=conservative)
    budget = int(num_ctx * ratio * (1.0 - _EMBED_BOUND_SAFETY_MARGIN))
    if conservative or not full_coverage:
        # The shrink tier is never widened by the primary's chunker-max floor.
        #
        # `full_coverage=False` is the SECONDARY role. The own-chunker-max
        # floor below is a PRIMARY guarantee — "never truncate chunks this
        # model sized itself". A secondary receives text chunked for the
        # ACTIVE model, so its own chunker maximum is not a meaningful
        # floor there, and applying it swallowed the user-set 25% margin
        # whole: arctic's attempt became 12 800 chars = 4 006 tokens
        # against a 4 096 window, an effective margin of 2.2%. The margin
        # exists to keep refusals rare; a floor that erases it turns every
        # dense secondary chunk into a refusal-plus-retry round trip.
        return budget
    # PRIMARY FULL COVERAGE (WP-O, restated 2026-09-04): a slot must never be
    # bounded below what its OWN chunker already produced for it. The chunker
    # sizes chunks to this model's preset; re-bounding them more tightly here
    # would truncate the ACTIVE slot's own correctly-sized chunks — a coverage
    # loss on the primary retrieval path to satisfy a margin meant for the
    # SECONDARY (whose window is smaller) and for legacy corpora chunked for a
    # different model.
    #
    # So the attempt budget is at least the chunker's own maximum for this
    # model. The bound remains a real safety net for the case WP-R was built
    # for — chunks sized for a LARGER model reaching a smaller one after a
    # model switch — while never firing on a chunk this model's chunker made.
    try:
        from claude_mcp_servers.weaviate_mcp.chunking import (
            CHARS_PER_TOKEN_TEXT,
            chunking_preset_for_model,
        )
        # The model-aware resolver (v0.2.106): the chunker's maximum for THIS
        # model includes its dense-budget clamp, so the floor names what the
        # chunker really produced. (It calls back into this function with
        # conservative=True, which returns above, before this block.)
        _min_t, max_t, _target_t = chunking_preset_for_model(model_id)
        own_chunker_max_chars = int(max_t) * int(CHARS_PER_TOKEN_TEXT)
        budget = max(budget, own_chunker_max_chars)
    except Exception:
        # chunking unimportable (standalone script context) — keep the ratio
        # budget. Conservative, and never silently wrong: the worst case is a
        # tighter bound, which is tagged, not a silent overflow.
        pass
    return budget



def _chars_per_token_text() -> int:
    from claude_mcp_servers.weaviate_mcp.chunking import CHARS_PER_TOKEN_TEXT
    return CHARS_PER_TOKEN_TEXT


def __getattr__(name: str):
    # PEP 562: `_CHARS_PER_TOKEN` stays importable by name for the two tests
    # that pin the char-budget arithmetic, but it is the SAME object as
    # `chunking.CHARS_PER_TOKEN_TEXT`, not a second literal.
    if name == "_CHARS_PER_TOKEN":
        return _chars_per_token_text()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _num_ctx_for_secondary(model_id: str) -> "int | None":
    """Resolve a secondary model's num_ctx via the chunking SoT (soft-fail None).

    Reuses ``MODEL_TOKEN_LIMITS`` (the single source of truth for per-model
    num_ctx) with the same partial-match rule the Ollama adapter uses. Returns
    None when the model isn't registered (caller then does NOT bound — an
    unknown model gets the full text, same as before this rework).
    """
    try:
        from claude_mcp_servers.weaviate_mcp.chunking import _num_ctx_for_model
        return _num_ctx_for_model(model_id)
    except Exception:  # noqa: BLE001 — best-effort; caller falls back to full text
        return None


#: Tokens a model may add around a document beyond its text (BOS/EOS/CLS/SEP,
#: SentencePiece's leading word marker). Generous on purpose: the bound below
#: only ever errs toward re-embedding.
_WINDOW_BOUND_SPECIAL_TOKENS: int = 16


def text_may_exceed_window(text: str, model_id: str) -> bool:
    """False only when ``model_id`` PROVABLY accepts ``text`` whole.

    Every tokenizer of the shipped models emits at most one token per UTF-8
    byte (byte-level BPE for qwen3, CodeSage and OpenAI; byte-fallback /
    character-level vocabularies for arctic and jina), plus a few special
    tokens. So a text whose UTF-8 length plus
    :data:`_WINDOW_BOUND_SPECIAL_TOKENS` fits the model's window
    (``MODEL_TOKEN_LIMITS``) can never be refused — no model call, no
    chars/token estimate. A longer text MAY be refused (most are not); an
    unregistered model is unknown, so True.

    Used by the one-time v0.2.106 heals that find stored rows a writer before
    split rows may have averaged or cut (kg-sync during the chunker-revision
    crossing, the code-graph revision-2 stamp gate): a row that provably fit
    every model of its vector set was never refused, so it keeps its vectors.
    """
    num_ctx = _num_ctx_for_secondary(model_id)
    if not num_ctx or num_ctx <= 0:
        return True
    return len(text.encode("utf-8", "surrogatepass")) + _WINDOW_BOUND_SPECIAL_TOKENS > num_ctx


def _bounded_for_model(
    text: str,
    model_id: str,
    conservative: bool = False,
    *,
    full_coverage: bool = True,
) -> "tuple[str, bool]":
    """Return ``(text_or_subwindow, truncated)`` bounded to ``model_id``'s num_ctx.

    ONE shared home for the "don't feed an over-num_ctx chunk to Ollama" rule
    (WP-R 2026-07-22 generalised WP-O's secondary-only ``_bounded_for_secondary``
    so the ACTIVE embed path can reuse it — no second copy).

    If ``text`` fits within ``model_id``'s num_ctx character budget (or the model
    is unregistered / measurement unavailable), returns ``(text, False)`` — a
    faithful full vector. If it exceeds, returns the LEADING sub-window
    (``_char_budget_for_model``: num_ctx × the model's MEASURED-MINIMUM
    chars/token × 0.75 safety margin — see the ratio table above for why the
    chunker's model-agnostic constant is not used here) and ``True`` so the
    caller can react (tag/log). Never raises.

    This char budget is the pre-embed ESTIMATE, and it is an estimate that can
    be WRONG in the unsafe direction: it is derived from a median chars/token
    ratio, and denser-than-median content (markdown tables 1.41, box-drawing
    1.61, CJK 1.35) overflows the window at a length this budget allows.
    Such a text is not silently truncated — the local model server refuses
    an input longer than its window (as ``truncate: false`` once made Ollama
    do), so the request fails and ``_embed_secondary_with_refusal_retry``
    halves until it is accepted, tagging the result truncated because WE sent
    less than we were given. Truncation is known locally, from our own
    bounding; it is not inferred from the response (see the corrected
    ``_EMBED_BOUND`` block above for why ``prompt_eval_count`` cannot say it).

    Two callers, same rule, different intent:
      * SECONDARY-slot embed (WP-O): records the truncated slot in the
        per-call truncation record (``_last_truncated_slots``), which
        ``store_knowledge_node`` persists as the ``truncated_slots`` /
        ``secondary_truncated_slots`` chunk properties (R3-2 + v0.2.92); the
        ACTIVE slot stays full-fidelity on this bound.
      * ACTIVE-slot batch embed (WP-R): prevents the Ollama ``/api/embed`` HTTP
        400 ("input exceeds context length") + whole-batch rejection that a
        small-num_ctx ACTIVE model (e.g. arctic 4 096, jina 2 048) hit on a
        corpus whose chunks were sized for a larger model. Without this
        bound, ONE oversized item 400'd the entire batch of 100 → 0 enriched.
    """
    num_ctx = _num_ctx_for_secondary(model_id)
    if not num_ctx or num_ctx <= 0:
        return text, False
    char_budget = _char_budget_for_model(
        model_id, conservative=conservative, full_coverage=full_coverage
    )
    if len(text) <= char_budget:
        return text, False
    return text[:char_budget], True


# Back-compat alias: the WP-O secondary path + its tests reference the original
# name. It is THE SAME rule (bound to the model's num_ctx) — a rename with an
# alias, not a fork. Prefer ``_bounded_for_model`` in new code.
_bounded_for_secondary = _bounded_for_model


def _shrink_step(current_len: int, floor: int, min_tier: int) -> int:
    """Next attempt length: the LARGEST candidate strictly below ``current_len``.

    Candidates are the measured-MIN tier (only while it is below the current
    length) and half. Preferring the MIN tier on the first shrink is what keeps
    code-dense content from over-shrinking — see the ``_EMBED_BOUND`` block.
    Once the attempt is at or below the MIN tier the candidate is half, so the
    sequence still strictly shrinks and therefore terminates at ``floor``.
    """
    candidate = current_len // 2
    if 0 < min_tier < current_len and min_tier > candidate:
        candidate = min_tier
    return max(floor, candidate)


def _note_fidelity(kind: str, model_id: str, *args: Any) -> None:
    """Record a fidelity event for the SessionStart notice. Never raises.

    Telemetry must never be able to fail an embed — the whole point of the
    shrink ladder is that a dense chunk still produces a vector. Import is
    lazy and the whole call is guarded: on any failure the embed proceeds and
    the only loss is one summary row.
    """
    try:
        from vco_lib import embedding_fidelity

        if kind == "shrink":
            embedding_fidelity.note_shrink(model_id, *args)
        elif kind == "split":
            embedding_fidelity.note_split(model_id, *args)
        else:
            embedding_fidelity.note_floor_refusal(model_id, *args)
    except Exception:  # noqa: BLE001 — telemetry never breaks the embed
        pass


def _embed_shrinking_on_overflow(
    embed_fn: Callable[[str], Any],
    text: str,
    *,
    model_id: str,
    floor: int = _EMBED_RETRY_FLOOR_CHARS,
    on_shrink: Optional[Callable[[str, int], None]] = None,
) -> "tuple[Any, int]":
    """Call ``embed_fn(attempt)``, shrinking on a context overflow until accepted.

    Returns ``(result, sent_len)`` — ``sent_len`` is how many characters were
    actually embedded, so the caller decides truncation LOCALLY (we know we
    sent less than we were given) rather than inferring it from the response.

    v0.2.106 (owner ruling 2026-11-11, split on refusal): QUERY VECTORS ONLY.
    Stored content no longer comes here — a refused chunk is split, never cut
    (``_embed_whole_on_overflow`` for one vector, ``vco_lib.embed_split``'s
    row driver for more rows). A search query keeps this ladder because it
    is embedded once, on a latency-bounded hook path, and is never stored:
    a query longer than the window is already bounded by the enrichment
    budget (``query_enrichment._resolve_budget``), so the ladder only fires
    on a hand-typed query denser than that budget, and a leading-window
    query vector costs one search, not a stored row's fidelity. Its
    shrinks keep being recorded (``note_shrink``) so they stay visible.

    THE one home for this loop (v0.2.92 round-5). Three paths need it and it
    existed as two near-identical copies while the third — the PRIMARY single
    embed — had none. That gap was a P1 regression: the server refuses an
    over-window input (the contract Ollama's ``truncate: false`` gave), and
    R45's own text credited "the caller catches and
    retries". On the primary, no caller caught: a dense chunk (CJK, a
    box-drawing diagram, a symbolic table — all inside the normal preset range)
    lost its ACTIVE vector entirely, where v0.2.91 had stored a leading-window
    one. A third copy of the loop would have been the same defect waiting to
    happen on the fourth path.

    Termination: each iteration returns, raises, or strictly shrinks
    (``_shrink_step`` is < current whenever current > floor), and at or below
    ``floor`` an overflow is re-raised — an overflow that small is not a window
    problem. Non-overflow exceptions propagate untouched: shrinking is the
    remedy for "too long", and applying it to an auth error would turn a
    diagnosable failure into a silent half-answer.
    """
    min_tier = _char_budget_for_model(model_id, conservative=True)
    attempt = text
    while True:
        try:
            result = embed_fn(attempt), len(attempt)
        except Exception as exc:  # noqa: BLE001 — re-raised unless retriable
            overflowed = _is_context_overflow_error(exc)
            if not overflowed or len(attempt) <= floor:
                if overflowed:
                    # At/below the floor and STILL refused: this slot gets no
                    # vector. Rare by construction and actionable, so it is
                    # recorded for the SessionStart fidelity notice — the
                    # non-overflow arm is NOT recorded, because propagating an
                    # auth or network error untouched is correct behaviour,
                    # not a fidelity loss.
                    _note_fidelity(
                        "floor_refusal", model_id, len(attempt), str(exc)
                    )
                raise
            attempt = attempt[: _shrink_step(len(attempt), floor, min_tier)]
            if on_shrink is not None:
                try:
                    on_shrink(model_id, len(attempt))
                except Exception:  # noqa: BLE001 — logging must never break the embed
                    pass
        else:
            # Record the OUTCOME, not each rung: a three-step ladder is ONE
            # input that lost text, not three shrinks. Counting per iteration
            # would inflate the summary by the ladder depth and make a single
            # pathological chunk look like a corpus-wide problem.
            if len(attempt) < len(text):
                _note_fidelity("shrink", model_id, len(text), len(attempt))
            return result


def _embed_whole_or_refuse(
    embed_fn: Callable[[str], "list[float]"],
    text: str,
    *,
    model_id: str,
) -> "list[float]":
    """Embed ``text`` WHOLE, or raise ``ChunkOverflowError`` when ``model_id``
    refuses it for length — the ONE refusal-to-typed-error conversion every
    document leg uses inside a row writer (owner ruling 2026-11-11, "extra
    rows in both places").

    The caller never splits or averages here: a row writer's driver
    (``vco_lib.embed_split.embed_rows``) catches the typed error and splits
    the CHUNK into more rows, embedded again with every model of the row's
    vector set. A ``ChunkOverflowError`` raised by ``embed_fn`` itself (a
    nested leg) passes through unchanged; every other exception propagates
    untouched — splitting answers "too long", never an auth error or a down
    backend.
    """
    try:
        return embed_fn(text)
    except ChunkOverflowError:
        raise
    except Exception as exc:  # noqa: BLE001 — typed when an overflow, else re-raised
        if _is_context_overflow_error(exc):
            raise ChunkOverflowError(model_id, len(text), str(exc)) from exc
        raise


def _secondary_refused_whole(slot: str, refused: ChunkOverflowError) -> None:
    """A SECONDARY slot's model refused a DOCUMENT whole — the one decision.

    Inside a row writer (``row_split_scope``) the refusal is re-raised: the
    row driver splits the chunk and embeds both halves with EVERY model, so
    the finest split any model needs is the row layout and every row carries
    every model's vector. Outside a row writer nothing can add rows, so the
    slot is left EMPTY for this call (a warning, never an averaged vector);
    the circuit breaker is not charged — a refusal proves the backend is up.
    """
    if row_split_active():
        raise refused
    logger.warning(
        "%s secondary: %s refused a %d-char text whole and no row writer can "
        "split it here; the slot is left empty for this embed",
        slot, refused.model_id, refused.chars,
    )


def _embed_whole_on_overflow(
    embed_fn: Callable[[str], "list[float]"],
    text: str,
    *,
    model_id: str,
    pre_split_chars: int = 0,
    on_split: Optional[Callable[[str, int], None]] = None,
) -> "tuple[list[float], int]":
    """The document embed of ONE text with every character embedded.

    INSIDE a row writer (``vco_lib.embed_split.row_split_scope`` — kg-sync,
    the MCP store, the sidecar builder, the code-graph
    analyzer, the enrichment batch's per-item retry) this is
    :func:`_embed_whole_or_refuse`: a refusal raises ``ChunkOverflowError``
    and the writer stores the chunk as more rows, so no stored row's vector
    is ever an average (owner ruling 2026-11-11, "extra rows in both
    places"). Returns ``(vector, 1)``.

    OUTSIDE a row writer — a ONE-vector consumer whose text is not a stored
    row to split (the RL n_emb recovery and slot regen, the legacy migrate
    script, the MCP ``backfill_embeddings`` tool) — a refused text is split
    at the best boundary nearest its middle (``vco_lib.embed_split.
    split_point``), both halves embedded recursively until accepted, and the
    piece vectors combined (length-weighted mean, L2-normalised).
    ``pre_split_chars`` (> 0) splits up front there where an estimate already
    says the text is too long. A text that fits is ONE piece and its vector is
    exactly ``embed_fn(text)``. A piece at the floor that is still refused
    raises ``UnsplittableTextError`` (recorded as a floor refusal).
    Non-overflow exceptions propagate untouched on both arms.
    """
    _EMBED_TLS.combined = False
    if row_split_active():
        return _embed_whole_or_refuse(embed_fn, text, model_id=model_id), 1
    try:
        pieces = embed_split_pieces(
            embed_fn, text,
            is_overflow=_is_context_overflow_error,
            model_id=model_id,
            pre_split_chars=pre_split_chars,
            floor_chars=_EMBED_RETRY_FLOOR_CHARS,
        )
    except UnsplittableTextError as exc:
        _note_fidelity("floor_refusal", model_id, exc.chars, exc.cause)
        raise
    if len(pieces) > 1:
        _EMBED_TLS.combined = True
        _note_fidelity("split", model_id, len(text), len(pieces))
        if on_split is not None:
            try:
                on_split(model_id, len(pieces))
            except Exception:  # noqa: BLE001 — logging must never break the embed
                pass
    return combine_vectors(pieces), len(pieces)


#: Per-thread record of whether THIS thread's last ``_embed_whole_on_overflow``
#: combined piece vectors. ``embed_text`` / ``embed_code`` never memoize such a
#: vector: the memo is shared with row writers, and a combined vector served
#: from it to a row would be exactly the averaged row the split-rows ruling
#: forbids. Thread-local because the MCP embeds on worker threads that share
#: one service instance.
_EMBED_TLS = threading.local()


def _last_embed_was_combined() -> bool:
    """True when this thread's last document embed combined piece vectors."""
    return bool(getattr(_EMBED_TLS, "combined", False))


def _embed_secondary_with_refusal_retry(
    ollama: Any,
    model_id: str,
    text: str,
    *,
    query: bool = False,
) -> "tuple[list[float], bool]":
    """Embed a SECONDARY slot so the runner accepts it. Returns ``(vec, truncated)``.

    DOCUMENT (default; owner ruling 2026-11-11, "extra rows in both
    places"): the text is embedded WHOLE. A refusal raises
    ``ChunkOverflowError`` (``_embed_whole_or_refuse``) — never a combined
    vector: inside a row writer the driver splits the CHUNK into more rows
    for every model of the row, and the fan-out outside a row writer leaves
    this slot empty (``_embed_text_all_configured``). There is no pre-split
    by the char-budget estimate any more: the layout is the finest split a
    model actually REFUSES, so it is deterministic per model set and never
    finer than a refusal requires. ``truncated`` is False unless the
    response's own token count proves the text was cut
    (``_embed_with_exact_truncation`` — the ONE-WAY signal; the server refuses
    an over-window input, as Ollama's ``truncate: false`` did, so it does not
    fire in practice).

    QUERY (``query=True``): one prefixed query vector, the leading-window
    ladder this function always had (``_embed_shrinking_on_overflow``) — see
    that function for why a query keeps it. ``truncated`` is then "we sent
    less than we were given", known locally.

    Both arms detect a refusal with ``_is_context_overflow_error`` (one
    detector); non-overflow exceptions propagate untouched.
    """
    if query:
        sub, bounded = _bounded_for_model(text, model_id, full_coverage=False)

        def _attempt(candidate: str) -> "tuple[list[float], Optional[bool]]":
            return _embed_with_exact_truncation(
                ollama, model_id, candidate, bounded or len(candidate) < len(text)
            )

        def _log(model: str, new_len: int) -> None:
            logger.info(
                "%s secondary query overflowed its window; retrying under a "
                "tighter %d-char sub-window", model, new_len,
            )

        (vec, _exact), sent = _embed_shrinking_on_overflow(
            _attempt, sub, model_id=model_id, on_shrink=_log,
        )
        return vec, sent < len(text)

    exact_cut: list[bool] = []

    def _whole(candidate: str) -> "list[float]":
        vector, cut = _embed_with_exact_truncation(ollama, model_id, candidate, False)
        exact_cut.append(bool(cut))
        return vector

    vec = _embed_whole_or_refuse(_whole, text, model_id=model_id)
    return vec, any(exact_cut)

def _embed_with_exact_truncation(
    ollama: Any,
    model_id: str,
    bounded_text: str,
    ratio_truncated: bool,
) -> "tuple[list[float], bool]":
    """Embed a secondary slot's text, consulting the response's
    ``prompt_eval_count`` where it is available (v0.2.92 defect-3, corrected
    round-3/4).

    Returns ``(vector, truncated)``. The count is a ONE-WAY signal, and only
    the negative direction is sound: ``count < window`` proves the runner saw
    the input WHOLE. A count pinned AT the window proves only that the window
    was filled — an exact fit and a truncation produce the identical number —
    so ``_prompt_eval_truncated`` returns ``None`` there rather than guessing,
    and this function keeps the ratio verdict. (The server refuses an
    over-window input under the contract Ollama's ``truncate: false`` gave, so
    a pinned count is in practice an exact FIT; the retired form tagged precisely the inputs that
    used the window best.) The ratio verdict is OR-ed in, never overridden: a
    text this bound already sub-windowed stays truncated even though the
    smaller input fit.

    When the adapter lacks the capability (injected test stubs, a custom
    adapter) the ratio estimate stands unchanged — the "response not
    available" fallback leg. The ACTIVE-slot WP-R batch path also stays on
    the estimate: ``/api/embed`` batches return one aggregate count for the
    whole batch, so a per-item verdict cannot be read from it.

    Raises exactly what ``ollama.embed`` raises — the caller's existing
    per-slot exception handling is unchanged.
    """
    embed_with_truncation = (
        ollama.embed_with_truncation
        if isinstance(ollama, TruncationAwareOllamaAdapter)
        else None
    )
    if embed_with_truncation is None:
        return ollama.embed(model_id, bounded_text), bool(ratio_truncated)
    vector, exact = embed_with_truncation(model_id, bounded_text)
    if exact is None:
        return vector, bool(ratio_truncated)
    return vector, bool(ratio_truncated or exact)


# WP-R: a text-only backend error naming the context length (the CodeEmbed
# service's refusal, which quotes the Ollama-era wording; the local model
# server's refusal is decided structurally above). The message text has
# been stable across Ollama versions ("input length exceeds the context length" /
# "input exceeds context length"). We match on the durable substrings so the
# per-item sub-window retry only fires for a genuine window overflow — a network
# error / model-not-found / other 4xx must still raise so the caller sees it.
_CONTEXT_OVERFLOW_MARKERS = (
    "exceeds the context length",
    "exceeds context length",
    "context length",
    "input length",
)


def _is_context_overflow_error(exc: BaseException) -> bool:
    """True iff ``exc`` is a window overflow refusal (WP-R).

    v0.2.111: the local model server's refusal is STRUCTURAL —
    :class:`vco_lib.local_model_server.provider.LocalModelHTTPError` carries
    ``context_overflow`` (decided once, in ``local_model_server.llamacpp``,
    from llama-server's error type / wording). Other backends (the CodeEmbed
    service, OpenAI) still raise text-only errors, so the conservative
    substring match below stays for them. Non-overflow errors (network, 404
    model-not-found, malformed response) return False so they propagate
    unchanged rather than triggering a futile sub-window retry.
    """
    if getattr(exc, "context_overflow", False) is True:
        return True
    # A text-only wrapper of a local-model-server refusal (the code_embed
    # container's local-model backend relays the server's body in a 502):
    # the llama-server wording is decided in ITS one home.
    from vco_lib.local_model_server.llamacpp import is_context_overflow_refusal

    if is_context_overflow_refusal("", str(exc)):
        return True
    msg = str(exc).lower()
    # Require an HTTP-400-ish or explicit context phrase so a bare "length"
    # mention elsewhere doesn't false-positive.
    if "400" in msg or "context" in msg or "input length" in msg:
        return any(m in msg for m in _CONTEXT_OVERFLOW_MARKERS)
    return False


def resolve_active_text_model_id(env: "Optional[Mapping[str, str]]" = None) -> str:
    """Return the ACTIVE text-slot model id, honoring the env override.

    ONE resolution home for "which text model does the active slot use", shared
    by ``EmbeddingService.for_project`` (constructs the live service) and
    ``configured_text_models`` (env-only chunk-budget SSOT). Precedence mirrors
    ``for_project`` exactly so the two never diverge:

      1. ``EMBEDDING_MODEL`` env (non-empty) — the explicit per-project override
         (config_projection / install.py subprocess thread). A custom-model
         install (e.g. ``jina-embeddings-v2-base-code`` num_ctx 2 048) reaches here.
      2. ``OPENAI_EMBEDDING_MODEL`` when the active profile is ``openai``.
      3. ``_model_id_for_active(active)`` — derive from the resolved profile.

    Before this helper existed, ``configured_text_models`` took ONLY leg 3, so a
    custom ``EMBEDDING_MODEL`` install (profile qwen3) got xlarge chunks sized to
    qwen3's 10 240-ctx fed to e.g. a 2 048-ctx embedder → silent truncation of the
    ACTIVE slot (R2-3).
    """
    # ``env`` (v0.2.102 W6-I): another process's env (a project's projected
    # ``.claude/settings.json`` env, read by the KG embedding self-heal that
    # runs in the launcher's/installer's process) — same chain, no copy.
    source = os.environ if env is None else env
    env_text_model = (source.get("EMBEDDING_MODEL") or "").strip()
    if env_text_model:
        return env_text_model
    active = _resolve_active_embedding(env)
    if active == "openai":
        return (
            (source.get("OPENAI_EMBEDDING_MODEL") or "text-embedding-3-small").strip()
            or "text-embedding-3-small"
        )
    return _model_id_for_active(active)


# The CODE model is resolved in ONE place, :mod:`vco_lib.code_embed_model`
# (v0.2.102 W6-B2): the selected TARGET (env → project selection → launcher
# Preferences pin → install default → install-projected CODE_EMBED_BACKEND →
# codesage) versus the model the graph's complete slot is RECORDED as holding.
# Searches use the record; writes fill the target additively and the record
# flips when the target's slot is complete. ``for_project`` below asks it.


def configured_text_models() -> "list[str]":
    """Return the model ids of every TEXT slot a KG write would populate.

    Dual-write slot-fan-out SSOT (2026-07-22): mirrors the slot fan-out of
    ``EmbeddingService.embed_text_all_configured`` but env-only (no service
    instance). This returns the WRITE-SET (which slots get embedded), NOT the
    active-slot chunk budget. Under the WP-O rework (v0.2.88) the KG active-slot
    chunker is sized to the ACTIVE model ALONE (unclamped) — this fan-out set is
    NO LONGER wired into active-slot chunk sizing (that would clamp the active
    slot to the tightest secondary and drop its fidelity below single-write). Any
    min-across-slots collapse a caller runs over this list is a RETAINED UTILITY
    (tests / future consumers), not the write-path boundary. The set is:

      * the ACTIVE text model (always written) — resolved via
        ``resolve_active_text_model_id()`` (honors the ``EMBEDDING_MODEL`` /
        ``OPENAI_EMBEDDING_MODEL`` env override exactly like ``for_project``, so
        a custom-model install is sized to its real ctx, not qwen3's — R2-3);
      * ``DEFAULT_TEXT_MODEL`` (qwen3) as the secondary enrichment slot, IFF the
        active slot isn't already qwen3 AND ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` is
        on (this is exactly the ``embed_text_all_configured`` condition — the
        Ollama-reachability check there is a runtime soft-fail, not a config
        decision, so for chunk sizing we assume the configured slot is live);
      * the arctic secondary (``ARCTIC_SECONDARY_MODEL``, num_ctx 4 096) IFF
        ``DUAL_EMBEDDING_ARCTIC_SECONDARY`` is on AND the active slot isn't
        already arctic AND write-all-slots is on (WP-O — the locally-served
        secondary embedded alongside the active slot on a qwen3-active install).
        Its 4 096 num_ctx is TIGHTER than qwen3's 10 240, but under the WP-O
        rework the active chunk is NOT shrunk to fit it — instead this arctic
        slot is embedded from a bounded, tagged sub-window when a chunk exceeds
        4 096 (``embed_text_all_configured``), so the active slot keeps full
        fidelity;
      * the OpenAI text model IFF VCO's own OpenAI slot resolves a key
        (``resolve_openai_api_key`` — not the environment, v0.2.98) AND the
        active slot isn't already OpenAI AND write-all-slots is on.

    When write-all-slots is OFF this returns a single-element list (the active
    model) — so any min-across-slots collapse a caller runs is a no-op and the
    single-model preset is preserved byte-identically (no behaviour change for
    the default install). The active-slot chunker sizes to that single active
    model in every case (dual on or off) — see the WP-O rework note above.

    Order: active model first, then secondaries. De-duplicated, order-preserving.
    """
    active_model = resolve_active_text_model_id()
    models: list[str] = [active_model]

    if not _resolve_write_all_slots():
        return models

    # Secondary qwen3 enrichment slot (unless active is already qwen3) and the
    # WP-O arctic secondary (opt-in via DUAL_EMBEDDING_ARCTIC_SECONDARY, unless
    # arctic is already active). ONE rule, shared with the Ollama pull plan
    # (v0.2.100 AD-6) so the models written are exactly the models pulled. The
    # Ollama-reachability check in ``embed_text_all_configured`` is a runtime
    # soft-fail; for the write-set we assume the configured slot is live. The
    # arctic entry only adds to the WRITE fan-out — the active chunk boundary
    # is not clamped to arctic's 4 096 num_ctx (WP-O rework, see above).
    from vco_lib.embedding_pull_plan import kg_secondary_models

    models.extend(kg_secondary_models(
        active_model, write_all=True, arctic_secondary=_resolve_arctic_secondary()
    ))

    # Secondary OpenAI slot (unless active is already OpenAI) when a key exists.
    # Presence of the key is the config signal; validity is a runtime concern.
    # v0.2.98: the environment is not a source here — the ONE resolver answers
    # (project scope first, then shared, since v0.2.102 OD-4) — so this
    # admission test agrees with the key the write path will actually embed
    # with (``self.openai_api_key``, resolved the same way). It used to OR in
    # ``$OPENAI_EMBEDDING_API_KEY``, which admitted
    # a slot into the write-set that the write path then skipped for want of a
    # key — a fan-out entry with no write behind it.
    if "openai" not in active_model.lower():
        from vco_lib.openai_key import resolve_openai_api_key

        if resolve_openai_api_key():
            openai_model = _to_openai_api_model(
                os.environ.get("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
            )
            models.append(openai_model)

    # De-dup, order-preserving.
    seen: set[str] = set()
    out: list[str] = []
    for m in models:
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


# v0.2.52 V52-AJ: active-embedding resolution helpers.
#
# Single canonical resolution path for the ACTIVE_EMBEDDING value:
#   env (ACTIVE_EMBEDDING)  →  launcher.db (app_state[embedding.active_profile])
#                            →  "qwen3" default.
#
# Used by ``EmbeddingService.for_project()``. install.py uses the SAME
# launcher.db reader (``read_app_state_active_embedding``) to thread the
# resolved value into subprocess env BEFORE spawning sync_knowledge_graph.py
# — so both code paths arrive at the same answer.
#
# No back-compat fallback ladder (per the v0.2.52 "consistent" rule,
# user-locked 2026-06-09): exactly one resolution chain, env always wins.


def _resolve_active_embedding(env: "Optional[Mapping[str, str]]" = None) -> str:
    """Return the active embedding profile (lowercased, stripped).

    Thin delegate to the ONE home, ``vco_lib.kg_context_triple.
    active_embedding_profile`` (v0.2.101). That home owns the WHOLE chain —
    ``ACTIVE_EMBEDDING`` env → ``launcher.db app_state[embedding.active_profile]``
    → the hardware-pick derive (``app_state[default_text_embedding]`` →
    profile) → the ``qwen3`` floor — so the profile EmbeddingService embeds
    with and the profile recorded in the context triple can never disagree.

    Kept under this name because call sites and tests reference it (the only
    production caller is :func:`resolve_active_text_model_id`).

    History: before v0.2.101 this held a PRIVATE copy of the chain, and the
    canonical home LACKED the hardware-pick leg — so on an install whose only
    ``app_state`` row was ``default_text_embedding`` the two answered
    differently (``arctic`` here, ``qwen3`` there). The leg now lives once, in
    the canonical home; the behaviour of this function is UNCHANGED
    (env → active_profile → hardware-pick derive → ``qwen3``), including the
    empty/invalid handling (empty strings are 'absent'; any DB failure
    soft-fails to the default).

    Returns:
        A non-empty lowercase string identifying the active embedding
        profile (typically ``"qwen3"``, ``"arctic"``, ``"openai"``).
    """
    from vco_lib.kg_context_triple import active_embedding_profile

    return active_embedding_profile(env)


def _model_id_for_active(active: str) -> str:
    """Map an active-embedding profile to its canonical Ollama / OpenAI model id.

    Thin delegate to :func:`vco_lib.embedding_selection.model_id_for_active`
    (v0.2.96 — the ONE home), kept under this name because
    ``embedding_enrichment`` and the v0.2.52 test suite import it from here.
    The home is the pure stdlib leaf rather than this module: install.py
    needs the same table at step 2, before the venv exists, and cannot
    import a module that pulls ``requests``.

    The mapping mirrors install.py's ``EMBEDDING_CONFIGS`` table — keeping
    one resolution rule per profile prevents drift between the install-time
    choice and the runtime ``EmbeddingService`` selection.

    Args:
        active: profile id (case-insensitive). One of ``"qwen3"``,
            ``"arctic"``, ``"openai"``, ``"codesage"``. Anything else
            falls back to qwen3 (the safe default — install.py's preset
            chooser refuses to write any other value, so this branch
            should never fire in production).

    Returns:
        The model id string the relevant adapter expects (e.g.
        ``"snowflake-arctic-embed2:latest"`` for Ollama,
        ``"text-embedding-3-small"`` for OpenAI).

    See also:
        install.py ``EMBEDDING_CONFIGS`` — install-time presets that
        produce these same active→model mappings.
    """
    return _model_id_for_active_shared(active)


class EmbeddingService:
    """Per-project embedding dispatcher.

    Construct via :classmethod:`for_project` (the canonical entry
    point). Direct ``__init__`` is allowed for tests / advanced
    callers that want to inject mock adapters.

    The instance owns one ``requests.Session`` shared across all
    adapters. Call :meth:`close` (or use as a context manager) to
    release HTTP connections.

    All ``embed_*`` methods are SYNCHRONOUS. The Weaviate MCP server's
    async embedding helpers (``get_ollama_embedding`` etc.) still
    exist for the MCP path; this class is the sync API for scripts +
    install.py + Tauri subprocess calls.
    """

    def __init__(
        self,
        *,
        project_root: Path | None,
        ollama_url: str,
        code_embed_url: str,
        text_model_id: str,
        code_model_id: str,
        openai_api_key: str,
        session: requests.Session | None = None,
        # v0.2.69 FIX 3: per-embed-request timeout (seconds). Defaults to
        # None, which resolves to VCT_EMBED_REQUEST_TIMEOUT_SECS (or the
        # shipped default — 660s since v0.2.102 r2, which must EXCEED the
        # CodeEmbed server's 600s queue wait; see vco_lib/retry_after.py).
        # Threaded into every real adapter so a wedged
        # embedder fails at chunk granularity rather than hanging forever.
        # Tests can pass an explicit value to make the cap small + assertable.
        embed_request_timeout: float | None = None,
        # Adapter injection points for tests:
        ollama_adapter: OllamaAdapter | None = None,
        code_adapter: CodeEmbedAdapter | None = None,
        openai_adapter: OpenAIAdapter | None = None,
    ) -> None:
        self.project_root = project_root
        self.ollama_url = ollama_url
        self.code_embed_url = code_embed_url
        self.text_model_id = text_model_id
        self.code_model_id = code_model_id
        self.openai_api_key = openai_api_key

        # Resolve the per-embed-request timeout once and reuse for every
        # adapter so the whole instance shares one cap.
        self.embed_request_timeout = (
            embed_request_timeout
            if embed_request_timeout is not None
            else _resolve_embed_request_timeout()
        )

        self._owns_session = session is None
        self.session = session or requests.Session()

        # Build adapters. Tests can inject mocks; default is the real ones.
        # The per-embed-request timeout is passed to each real adapter so a
        # single hung embed call aborts at the configured cap. (Health /
        # discovery probes inside the adapters clamp to min(timeout, 5s),
        # so a large embed timeout never slows liveness checks.)
        #
        # The DEFAULT Ollama adapter is the truncation-aware subclass (v0.2.92
        # defect-3): identical behaviour to the base adapter, plus
        # ``embed_with_truncation`` so the secondary-slot fan-out can determine
        # truncation EXACTLY from the Ollama response's ``prompt_eval_count``
        # instead of the char-ratio estimate. The default is built through the
        # ``OllamaAdapter`` name first (the long-standing test/injection seam —
        # patching that name must keep yielding the patched object verbatim)
        # and upgraded only when it really is a plain base instance; anything
        # injected — mock, subclass, custom adapter — is kept EXACTLY as given,
        # and the exact path is feature-detected at the call site via
        # isinstance, so a plain adapter silently keeps the estimate-only
        # behaviour.
        if ollama_adapter is None:
            ollama_adapter = OllamaAdapter(
                base_url=ollama_url,
                session=self.session,
                timeout=self.embed_request_timeout,
            )
            if type(ollama_adapter) is OllamaAdapter:
                ollama_adapter = TruncationAwareOllamaAdapter(
                    base_url=ollama_url,
                    session=self.session,
                    timeout=self.embed_request_timeout,
                )
        self.ollama: OllamaAdapter = ollama_adapter
        self.codeembed: CodeEmbedAdapter = code_adapter or CodeEmbedAdapter(
            base_url=code_embed_url,
            session=self.session,
            timeout=self.embed_request_timeout,
        )
        self.openai: OpenAIAdapter = openai_adapter or OpenAIAdapter(
            api_key=openai_api_key,
            session=self.session,
            timeout=self.embed_request_timeout,
        )

        # Pre-compute slot assignments for the configured models.
        self._text_slot, self._text_dim = _resolve_text_slot(text_model_id)
        self._code_slot, self._code_dim = _resolve_code_slot(code_model_id)

        # Lazily computed health checks (probed on first access).
        self._text_ready: bool | None = None
        self._code_ready: bool | None = None

        # Per-instance embed-result memo cache (v0.2.47 RL-3).
        # MCP-side RL telemetry calls ``embed_text`` for both the query
        # (at retrieval time) and the answer chunks (at citation time);
        # users often re-query the same string within a session. Without
        # this memo, every call hits Ollama / OpenAI fresh — cold-path
        # tax that dominates the citation-detection latency.
        # Key = sha256(text)[:24] (cheap collision-resistant fingerprint).
        # Cap = 512 entries (~4 MB at 1024-dim float32); evict oldest on
        # overflow. Cache is per-EmbeddingService instance and intentionally
        # process-local (no cross-process sharing).
        self._embed_memo_text: dict[str, list[float]] = {}
        self._embed_memo_code: dict[str, list[float]] = {}
        self._embed_memo_cap: int = 512

        # v0.2.92: ONE per-call record of EVERY slot — the ACTIVE text/code
        # slots included — whose embed used a bounded leading sub-window (since
        # v0.2.106 only a search QUERY can: a refused or over-budget DOCUMENT is
        # split and every character embedded, so its entry is False). Reset at the
        # start of every ``embed_text_all_configured`` / ``embed_code_all_configured``
        # / ``embed_code`` call. TWO views are
        # DERIVED from it and must stay derived — a second parallel record here
        # is exactly how the active and secondary stories would drift apart:
        #   * ``last_secondary_truncated`` — every slot except the active
        #     text/code slots. This is the pre-v0.2.92
        #     ``secondary_truncated_slots`` property's meaning, FROZEN for
        #     back-compat: widening a stored property's meaning would silently
        #     reinterpret every row written before this release.
        #   * ``last_active_truncated`` — the ACTIVE text slot's own verdict.
        # ``embed_text_all_configured_tagged`` captures the COMPLETE record
        # atomically with the vectors; the KG write persists it as the
        # ``truncated_slots`` chunk property and derives the secondary-only
        # view from it (see the WP-O block above).
        self._last_truncated_slots: dict[str, bool] = {}
        # P299-B4 (v0.2.101): per-slot circuit-breaker state for the OPTIONAL
        # SECONDARY fan-out slots (text: qwen3/openai/arctic; code:
        # codesage/openai). An OPEN breaker SKIPS the failing backend until a
        # half-open probe; the ACTIVE slot is not tracked here — its error path
        # is unchanged. See the ``SECONDARY_BREAKER_*`` block above and
        # ``_SecondarySlotBreaker``.
        self._secondary_breakers: dict[str, _SecondarySlotBreaker] = {}
        # Serialises the breaker state machine. A re-entrant lock (not a plain
        # ``Lock``) because ``_note_secondary_embed_skipped`` /
        # ``..._failure`` call ``_emit_secondary_breaker_report`` while already
        # holding it. Cheap, and closes the check-then-set race on ``probing``
        # (else N concurrent calls could each grant a probe). Never raises — a
        # bookkeeping error inside the guarded body fails OPEN at the caller.
        self._secondary_breaker_lock = threading.RLock()
        # v0.2.100: set by ``for_project`` when the configured CodeSage
        # backend is down (no silent switch) — code embeds raise it.
        self._code_backend_error: Optional[NoEmbeddingBackendError] = None
        # v0.2.102 W6-B2: the code-model resolver's whole answer (record vs
        # pick, pending, refusal) when built by ``for_project``; None otherwise.
        self.code_model_resolution: Any = None
        # v0.2.102 W6-B2: the ONE OpenAI-embeddings consent (for_project sets it
        # from vco_lib.openai_consent; a directly constructed service keeps the
        # pre-.102 behaviour) and the fill's carry service (recorded model).
        self._openai_embeddings_consent: bool = True
        self._code_carry_service: Any = None

    # ---- construction --------------------------------------------------

    @classmethod
    def for_project(
        cls,
        project_root: Path | None = None,
        *,
        codegraph_prefix: Optional[str] = None,
        code_model_role: str = "query",
        code_model_record: "Any" = None,
    ) -> "EmbeddingService":
        """Construct an EmbeddingService from environment.

        The CODE model comes from :func:`vco_lib.code_embed_model.resolve_code_model`
        (v0.2.102 W6-B2) for the code graph named by ``codegraph_prefix``
        (default ``CODE_GRAPH_PROJECT``): the model that graph is RECORDED as
        indexed with (searches) or the configured TARGET (``code_model_role=
        "write"``, the analyzer and the slot fill — owner ruling 2026-10-10: a
        selection is applied automatically, additively; while the target's slot
        fills, writes also carry the recorded model's vector so searches never
        miss a row). ``code_model_record`` supersedes the launcher.db record
        read (the analyzer passes one it read off live data). The full answer is
        kept on ``svc.code_model_resolution``. OpenAI embeddings — text and
        code — are gated on ONE reader,
        :func:`vco_lib.openai_consent.embeddings_consent_granted`.

        Reads:

          * the local model server URL — ``LOCAL_MODELS_URL``, else the
            pre-v0.2.111 ``OLLAMA_URL`` (until v0.2.112), else
            ``http://localhost:11435``
            (:func:`vco_lib.local_model_server.endpoint.base_url`)
          * ``CODE_EMBED_SERVICE_URL`` → defaults to ``http://localhost:11440``
          * ``EMBEDDING_MODEL`` → if unset, falls back to launcher.db
            ``app_state[embedding.active_profile]`` mapping, then
            ``qwen3-embedding:0.6b`` (v0.2.52 V52-AJ).
          * ``CODE_EMBED_MODEL`` → defaults to ``codesage-large-v2``
          * ``ACTIVE_EMBEDDING`` → if unset, falls back to launcher.db
            ``app_state[embedding.active_profile]``, then ``"qwen3"``
            (v0.2.52 V52-AJ). Drives slot selection when value indicates
            a non-default provider (``"openai"`` selects the OpenAI
            text model, ``"arctic"`` selects snowflake-arctic-embed2).
          * the OpenAI key is NOT read from the environment: it resolves
            through :func:`vco_lib.openai_key.resolve_openai_api_key` —
            the project's dedicated ``vco_openai_api_key`` secret first,
            then VCO's shared ``openai_api_key`` slot (owner decision OD-4
            + its 2026-10-09 refinement); an empty string is
            "no key configured" (also the paused-key answer, which warns
            once naming the Secrets panel).
          * ``CODE_EMBED_MODEL`` / ``CODE_EMBED_BACKEND`` → read by the code
            model resolver (:mod:`vco_lib.code_embed_model`): the first is
            the operator's explicit pick, the second only the last-resort
            default (it is the code_embed container's backend selector).

        v0.2.52 V52-AJ — launcher.db fallback:
            When ``ACTIVE_EMBEDDING`` / ``EMBEDDING_MODEL`` env vars are
            absent or empty, ``for_project()`` consults launcher.db's
            ``app_state[embedding.active_profile]`` (written by the
            Identity-tab embedding selector or install.py's preset
            seeding). This unblocks install.py's ``sync_knowledge_graph.py``
            subprocess on Windows + CPU-only machines where the launcher
            stored ``arctic`` but the install.py subprocess inherited an
            empty env. Env always wins; launcher.db is fallback; default
            ``qwen3`` is the final fallback when launcher.db is also
            unreachable (free-tier install without the launcher).

        Raises:
            NoEmbeddingBackendError: If neither a text backend NOR a
                code backend can be reached after construction. The
                exception itself writes the failure log + the
                Claude-readable hint.
        """
        resolved_root = _detect_project_root(project_root)
        ollama_url = local_models_base_url()
        # ONE home for the three-step order (v0.2.92 R2): explicit →
        # CODE_EMBED_SERVICE_URL → http://localhost:<CODE_EMBED_PORT|11440>.
        # It was inlined here, at ``configured_code_models`` below, and in
        # ``vco_lib/codegraph_resync.py``. Both copies here also IGNORED
        # ``CODE_EMBED_PORT``, so moving the service off 11440 with that
        # variable (the knob compose and install.py both honour) left this
        # probing the old port and silently demoting to an Ollama code tier.
        code_embed_url = _shared_service_base_url()

        # v0.2.52 V52-AJ: the active-profile resolution (env → launcher.db
        # app_state → "qwen3" default; env always wins) is now encapsulated
        # inside ``resolve_active_text_model_id`` below (R2-3 unified the two
        # sites). No separate ``_resolve_active_embedding()`` call is needed
        # here — the previous local was dead after R2-3 routed resolution
        # through the shared resolver (R3-11).
        # Choose text model id with provider awareness. ONE resolution home
        # shared with ``configured_text_models`` (R2-3): EMBEDDING_MODEL env wins,
        # else OPENAI_EMBEDDING_MODEL when active=openai, else derive from the
        # resolved profile (the install.py-Windows-CPU arctic fix — an empty
        # EMBEDDING_MODEL must NOT collapse a seeded arctic profile to qwen3).
        text_model_id = resolve_active_text_model_id()

        # Code model id — the ONE resolver (v0.2.102 W6-B2): searches use the
        # graph's recorded model; writes use the configured target (filling its
        # slot additively). An OpenAI model without the EMBEDDINGS consent is
        # kept (slot stays openai_code_embed) and REFUSED on every code embed —
        # text/KG path unaffected.
        from vco_lib.code_embed_model import resolve_code_model
        from vco_lib.openai_consent import embeddings_consent_granted, refusal_message

        code_resolution = resolve_code_model(
            codegraph_prefix=codegraph_prefix,
            record=code_model_record,
            role=code_model_role,
        )
        code_model_id = code_resolution.model
        code_pref_error = code_resolution.refusal
        if code_pref_error is not None:
            print(f"[vct] {code_pref_error}", file=sys.stderr)
        elif code_resolution.filling and code_resolution.recorded is not None:
            print(
                f"[vct] code-embed: searches use {code_resolution.recorded.model} until "
                f"{code_resolution.target}'s slot is complete; writes fill it "
                "(nothing is dropped)",
                file=sys.stderr,
            )
        openai_embeddings_ok = embeddings_consent_granted()
        if "openai" in _resolve_text_slot(text_model_id)[0] and not openai_embeddings_ok:
            print(f"[vct] {refusal_message(text_model_id, 'the KG text profile')}",
                  file=sys.stderr)

        # v0.2.102 (OD-4 + refinement): the ONE resolver — this project's
        # dedicated `vco_openai_api_key` first (keychain per-project row →
        # per-project file store), then VCO's shared `openai_api_key` slot
        # (shared scope only; a per-project `openai_api_key` is never read
        # for VCO). The env var and the project's `.env` are NOT sources
        # (the matrix is the store; no new env name, no new store). The
        # resolved root is the lookup scope for the dedicated key and the
        # REQUESTER identity for the hub's pause matrix (a paused key on
        # either leg ⇒ empty ⇒ the OpenAI slot stays off, with one WARNING
        # naming the Secrets panel).
        from vco_lib.openai_key import resolve_openai_api_key

        openai_api_key = resolve_openai_api_key(str(resolved_root))

        svc = cls(
            project_root=resolved_root,
            ollama_url=ollama_url,
            code_embed_url=code_embed_url,
            text_model_id=text_model_id,
            code_model_id=code_model_id,
            openai_api_key=openai_api_key,
        )

        # A CodeSage graph whose container is down at construction: the
        # typed error stays on the service (code embeds raise it; the
        # embed-time re-probe self-heals once the watchdog restarted the
        # container) — never a switch to another embedder (owner ruling
        # 2026-10-10). v0.2.100 W3R-04: no ledger write from construction (it
        # runs at every session start while the ensure hook may still be
        # starting a container that loads its model for minutes).
        if svc._code_served_by_container() and not svc.codeembed.is_reachable():
            from vco_lib.embed_outage import code_backend_unavailable_message

            exc = NoEmbeddingBackendError(
                code_backend_unavailable_message(svc.code_model_id, code_embed_url),
                attempted_backends=["codeembed"],
                error_per_backend={"codeembed": f"{code_embed_url}/health did not answer"},
                capture=False,
            )
            print(f"[vct] {exc}", file=sys.stderr)
            svc._code_backend_error = exc
            svc._code_ready = False

        # v0.2.102 W6-B: a refused OpenAI model (consent gate) is recorded
        # like a down backend — but PERMANENTLY: every code embed raises it
        # (see _raise_if_code_backend_down) instead of making a cost-bearing
        # call or silently re-routing the code graph.
        if code_pref_error is not None:
            svc._code_backend_error = code_pref_error
            svc._code_ready = False
        svc.code_model_resolution = code_resolution
        svc._openai_embeddings_consent = openai_embeddings_ok
        # The fill's CARRY leg: the recorded model, so a row (re)written while
        # the target slot fills keeps a vector in the slot searches still use.
        if code_resolution.carry:
            svc._code_carry_service = cls(
                project_root=resolved_root, ollama_url=ollama_url,
                code_embed_url=code_embed_url, text_model_id=text_model_id,
                code_model_id=code_resolution.carry, openai_api_key=openai_api_key,
            )
            svc._code_carry_service._openai_embeddings_consent = openai_embeddings_ok

        # Probe both readiness flags so we can fail fast with a useful
        # error and write the diagnostic.
        text_ready = svc.text_backend_ready()
        code_ready = svc.code_backend_ready()

        if not text_ready and not code_ready:
            error_per_backend = svc._collect_backend_errors()
            attempted = sorted(error_per_backend.keys())
            raise NoEmbeddingBackendError(
                "No embedding backend is reachable. Tried: "
                + ", ".join(attempted)
                + f". See {_failure_jsonl_path()} for details.",
                attempted_backends=attempted,
                error_per_backend=error_per_backend,
                install_root=resolved_root,
                env_snapshot=_redacted_env_snapshot(),
            )

        # Success — clear any stale failure markdown + deferral entry (and the
        # code-backend entry when this construction found the backend up).
        _clear_failure_markdown(resolved_root)
        _clear_failure_deferral(
            resolved_root, code_backend_ok=svc._code_backend_error is None
        )
        return svc

    def _collect_backend_errors(self) -> dict[str, str]:
        """Map of backend id → why it's not reachable. Used in error path."""
        errors: dict[str, str] = {}
        if not self.ollama.is_reachable():
            from vco_lib.embed_outage import ollama_remedy

            errors["ollama"] = (
                f"The local model server at {self.ollama_url} did not respond to "
                f"GET {_LOCAL_MODEL_HEALTH_PATH}. "
                f"{ollama_remedy(self.text_model_id)}"
            )
        if not self.codeembed.is_reachable():
            errors["codeembed"] = (
                f"CodeEmbed service at {self.code_embed_url} did not respond "
                f"to GET /health. Is the container running? "
                f"`{runtime_command_hint('start vco_code_embed')}`."
            )
        if self.openai_api_key:
            res = self.openai.validate()
            if not res.valid:
                errors["openai"] = f"OpenAI key validation failed: {res.reason}"
        # If we tried no backends, also note that:
        if not errors:
            errors["none"] = (
                "All backends responded as reachable — this code path "
                "should not have triggered NoEmbeddingBackendError. "
                "Possible bug in EmbeddingService."
            )
        return errors

    # ---- context manager ----------------------------------------------

    def __enter__(self) -> "EmbeddingService":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Release the HTTP session if this instance owns it.

        Idempotent: safe to call multiple times.
        """
        carry, self._code_carry_service = self._code_carry_service, None
        if carry is not None:
            carry.close()
        if self._owns_session and self.session is not None:
            try:
                self.session.close()
            except Exception:  # pragma: no cover (defensive)
                pass

    # ---- per-instance properties (locked API) -------------------------

    @property
    def text_vector_slot(self) -> str:
        """Named-vector slot the configured text model writes to."""
        return self._text_slot

    @property
    def last_secondary_truncated(self) -> "dict[str, bool]":
        """SECONDARY slots embedded from a bounded sub-window on the last call.

        A VIEW over the single per-call record ``_last_truncated_slots`` (every
        configured slot, the active ones included), excluding the ACTIVE text
        and code slots. Populated by ``embed_text_all_configured``: maps each
        secondary slot whose embed used a bounded leading sub-window (chunk
        exceeded that model's num_ctx) to ``True``. Empty when no secondary was
        truncated. The ACTIVE slot is never present. A COPY is returned so
        callers can't mutate instance state.

        NOTE: for PERSISTING the tag alongside the vectors (the KG write path),
        prefer ``embed_text_all_configured_tagged`` — it captures the COMPLETE
        record ATOMICALLY with the vectors so a concurrent call from another
        task can't reset the per-instance record between the embed and this read
        (R3-2). This property is the low-level in-process SECONDARY view;
        ``store_knowledge_node`` persists the complete record as the
        ``truncated_slots`` Weaviate chunk property and derives the
        secondary-only ``secondary_truncated_slots`` property from it, which
        lets stored arctic (and other secondary) vectors be partitioned
        truncated-vs-full from stored data alone.
        """
        return {
            name: flag
            for name, flag in self._last_truncated_slots.items()
            if name not in (self._text_slot, self._code_slot)
        }

    @property
    def last_active_truncated(self) -> bool:
        """Whether the ACTIVE TEXT slot's last embed was shrunk after a refusal.

        A VIEW over the single per-call record ``_last_truncated_slots``: the
        ACTIVE TEXT slot's own entry. False for every DOCUMENT embed since
        v0.2.106 (a refused text is split and every character embedded). It
        goes True only when a search QUERY was refused and
        ``_embed_shrinking_on_overflow`` fell back to a leading sub-window —
        logged at WARNING.

        Scope, stated exactly because a looser sentence here would be wrong:
        the entry is ASSIGNED (not raised) by every text embed that actually
        reaches the active Ollama backend, so it describes THAT embed and
        cannot latch across later ones. Two consequences worth knowing —

        * ``embed_text`` is memoised, so a cache HIT does not re-embed and
          leaves the entry describing the last real embed;
        * the OpenAI active leg records its entry like the Ollama leg (since
          v0.2.106 both run through the same refusal handling).

        ``embed_text_all_configured`` resets the whole record up front, which
        is why the tagged variant reads cleanly per call. The ACTIVE CODE leg
        records its verdict in the SAME record under ``_code_slot``; this
        property deliberately surfaces only the TEXT slot's entry (the KG
        write path it serves embeds text), and a code-active embed whose slot
        name differs from the text slot's is not visible through it — the
        tagged capture resets the record anyway, so a code verdict never
        reaches a persisted text tag.
        """
        return bool(self._last_truncated_slots.get(self._text_slot, False))

    @property
    def text_dim(self) -> int:
        """Vector dim of the configured text model."""
        return self._text_dim

    def text_model_short_id(self) -> str:
        """Return the short source tag for the configured text model.

        Maps the resolved ``text_model_id`` (which may be a full Ollama
        tag like ``qwen3-embedding:0.6b`` or an OpenAI catalog id like
        ``openai-text-embedding-3-small``) to the canonical short tag
        that ``rl_logger.RLDataLogger.embedding_source`` expects:

          ``qwen3`` / ``arctic`` / ``openai`` / ``codesage`` / ``legacy``

        The mapping is deliberately coarse — these tags partition the
        RL training corpus into mutually-incompatible embedding spaces
        (different dims, different model families). Cross-mapping
        would corrupt training data.

        Resolution order:
          1. Slot-name based (``qwen3_embed`` → ``qwen3``). This is
             the canonical mapping because the slot itself is what
             the KG named-vector lives in.
          2. Substring scan on the raw model id for edge cases the
             slot doesn't disambiguate (e.g. legacy arctic in
             ``ollama_embed``).
          3. Fallback: ``"legacy"`` (matches rl_server.py's default
             for un-tagged events).
        """
        # 1. Slot-driven dispatch (the common case).
        slot = self._text_slot
        if slot == "qwen3_embed":
            return "qwen3"
        if slot == "arctic2_embed":
            return "arctic"
        if slot == "openai_text_embed":
            return "openai"
        if slot == "codesage_embed":
            return "codesage"

        # 2. Model-id substring scan for slot-ambiguous cases.
        # ``ollama_embed`` is the legacy bucket and contains BOTH old
        # arctic and exotic Ollama models; disambiguate here.
        lowered = (self.text_model_id or "").lower()
        if "arctic" in lowered:
            return "arctic"
        if "qwen3" in lowered or "qwen3-embedding" in lowered:
            return "qwen3"
        if "text-embedding-3" in lowered or "openai" in lowered:
            return "openai"
        if "codesage" in lowered:
            return "codesage"

        # 3. Fallback — matches rl_server.py's "legacy_1024" partition.
        return "legacy"

    @property
    def code_vector_slot(self) -> str:
        """Named-vector slot the configured code model writes to."""
        return self._code_slot

    @property
    def code_dim(self) -> int:
        """Vector dim of the configured code model."""
        return self._code_dim

    # ---- readiness ----------------------------------------------------

    def text_backend_ready(self) -> bool:
        """Whether the configured text backend is currently reachable.

        Result is cached after first call. Re-construct the service to
        re-probe.
        """
        if self._text_ready is not None:
            return self._text_ready

        if "openai" in self._text_slot:
            self._text_ready = (
                self._openai_embeddings_consent
                and bool(self.openai_api_key) and self.openai.validate().valid
            )
        else:
            self._text_ready = self.ollama.is_reachable()
        return self._text_ready

    def code_backend_ready(self) -> bool:
        """Whether the configured code backend is currently reachable.

        Result is cached after first call.
        """
        if self._code_ready is not None:
            return self._code_ready

        if "openai" in self._code_slot:
            self._code_ready = (
                bool(self.openai_api_key) and self.openai.validate().valid
            )
        elif self._code_served_by_container():
            # CodeSage: ONLY its own container (v0.2.102 W6-B2 — serving
            # follows the model; no cross-model fallback, owner ruling
            # 2026-10-10). A container serving another model is not ready.
            self._code_ready = self._container_serves_code_model()
        else:
            # qwen3-embed CPU fallback or generic Ollama code model.
            self._code_ready = self.ollama.is_reachable()
        return self._code_ready

    # ---- single-item embed --------------------------------------------

    def _retry_once_on_503(self, fn, *args):
        """Retry a provider embed on HTTP 503, HONOURING the server's
        Retry-After within a total tolerance (v0.2.102 r2; supersedes the
        v0.2.77 5c fixed schedule as the primary driver, which itself
        superseded the v0.2.73 C-9 single retry).

        The code-embed service now QUEUES over-capacity requests (owner rule:
        none dropped) and emits 503 + ``Retry-After`` only when its queue wait
        bound was exceeded or the GPU is occupied (its CUDA-OOM load budget is
        exhausted / cooling down, or an inference OOMed). This method honours
        that header through the ONE shared helper (:mod:`vco_lib.retry_after` —
        the same module the weaviate-MCP inline fallback uses; no second copy
        of the policy) and keeps retrying until ``VCO_EMBED_503_TOLERANCE_SECS``
        (default 420 s) of wall time has elapsed — AT LEAST as long as the
        server's default load-OOM budget (12 × 30 s = 360 s), so a retrying
        caller rides out one full server-side recovery instead of giving up
        mid-budget and degrading the object to VECTORLESS. An error with no
        Retry-After falls back to the v0.2.77 schedule
        (``_EMBED_503_RETRY_BACKOFFS`` + jitter, last entry repeating).

        It does NOT mask a genuinely-down backend: the tolerance is finite; a
        persistent 503 re-raises once it is spent and the caller's fail-safe
        (vectorless degrade) takes over exactly as before. Non-503 errors
        re-raise IMMEDIATELY (only 503 is transient-retryable).

        The name is kept (many call sites reference it).

        ``VCO_EMBED_503_RETRY_DELAY`` still SCALES every computed delay
        proportionally for back-compat with the C-9 knob (a value of ``0``
        makes every delay 0). A scale of exactly 0 keeps the LEGACY bounded
        behaviour — ``len(_EMBED_503_RETRY_BACKOFFS)`` retries, zero delays,
        Retry-After ignored — which is what keeps test harnesses fast and
        finite. Malformed → delays used unscaled (a knob must not be a kill
        switch).
        """
        scale = resolve_503_delay_scale(
            base=_EMBED_503_RETRY_BACKOFFS[0] or 1.0
        )
        legacy_bounded = scale == 0.0
        deadline = time.monotonic() + resolve_503_tolerance()

        last_exc: "Exception | None" = None
        attempt = 0  # failed attempts so far (attempt 0 = the initial try)
        while True:
            try:
                return fn(*args)
            except Exception as exc:  # noqa: BLE001 — inspect, then re-raise
                if not is_503_error(exc):
                    raise
                last_exc = exc
                attempt += 1
                if legacy_bounded:
                    if attempt > len(_EMBED_503_RETRY_BACKOFFS):
                        break  # legacy schedule exhausted → re-raise below
                    delay = 0.0  # zero-delay mode never sleeps
                else:
                    if time.monotonic() >= deadline:
                        break  # tolerance spent → re-raise below
                    delay = compute_503_delay(
                        attempt,
                        error_retry_after(exc),
                        _EMBED_503_RETRY_BACKOFFS,
                        scale,
                        _EMBED_503_JITTER_FRAC,
                    )
                logger.info(
                    "Embed backend returned 503 (queued past the wait bound / "
                    "GPU busy?): %s — retry %d after %.1fs",
                    exc, attempt, delay,
                )
                if delay > 0:
                    time.sleep(delay)
        # Every attempt raised 503 → propagate the last one so the caller's
        # fail-safe degrade runs (never a silent swallow).
        assert last_exc is not None
        raise last_exc

    def embed_text(self, text: str) -> list[float]:
        """Embed one text via the active text backend.

        v0.2.47 RL-3: memo'd per-instance via ``_embed_memo_text``
        (cap 512). Returns the cached vector when the same text has
        been embedded before in this process.

        Raises:
            RuntimeError: If the active backend is unreachable or
                returns an error.
        """
        key = _memo_key(text)
        cached = self._embed_memo_text.get(key)
        if cached is not None:
            return cached
        vec = self._retry_once_on_503(self._embed_text_via_active, text)
        if not _last_embed_was_combined():
            # A combined (one-vector-consumer) vector is never memoized: a row
            # writer embedding the same text must split it, not reuse it.
            self._memo_put(self._embed_memo_text, key, vec)
        return vec

    def embed_code(self, code: str) -> list[float]:
        """Embed one code snippet via the active code backend.

        v0.2.47 RL-3: memo'd per-instance via ``_embed_memo_code``.

        Raises:
            RuntimeError: If the active backend is unreachable or
                returns an error.
        """
        # Reset the per-call truncation record before anything else (even a
        # memo hit): this call's verdict must not inherit an entry a previous
        # fan-out call left — the record describes THIS embed, same contract
        # as ``embed_text_all_configured`` / ``embed_code_all_configured``.
        self._last_truncated_slots = {}
        key = _memo_key(code)
        cached = self._embed_memo_code.get(key)
        if cached is not None:
            return cached
        vec = self._retry_once_on_503(self._embed_code_via_active, code)
        if not _last_embed_was_combined():
            # Same rule as ``embed_text``: a combined vector never reaches a row.
            self._memo_put(self._embed_memo_code, key, vec)
        return vec

    # ---- query-side embed (v0.2.101) ----------------------------------
    #
    # Documents embed through ``embed_text`` / ``embed_code`` (UNPREFIXED, so
    # every stored vector is unchanged and nothing is re-embedded). SEARCH
    # QUERIES embed through the two methods below, which apply the active
    # model's query-side instruction. The prefix is the ONE table in
    # ``chunking.MODEL_QUERY_PREFIXES`` (re-checked against each model card);
    # ``task`` selects the per-use sentence (``QUERY_TASKS``).

    def embed_text_query(self, text: str, task: "str | None" = None) -> list[float]:
        """Embed a SEARCH QUERY via the active text backend, PREFIXED.

        Applies the active model's query-side instruction from the one table
        (``chunking.MODEL_QUERY_PREFIXES``); a model that needs none (or an
        unknown model) resolves to an empty prefix and the vector equals
        ``embed_text``'s for any query that fits the window. Queries are keyed in the memo under a distinct
        namespace so a query and a document with the same text cannot collide.

        Raises:
            RuntimeError: If the active backend is unreachable or errors.
        """
        from claude_mcp_servers.weaviate_mcp.chunking import query_prefix_for_model

        prefix = query_prefix_for_model(self.text_model_id, task)
        prefixed = prefix + text
        key = _memo_key("query:" + prefixed)
        cached = self._embed_memo_text.get(key)
        if cached is not None:
            return cached
        # v0.2.106: the QUERY arm of the active leg — a query keeps the
        # leading-window ladder; stored content is split instead (see
        # ``_embed_text_via_active``). A model with no prefix therefore no
        # longer delegates to ``embed_text`` (the document leg): the vector is
        # the same for every query that fits, and only the over-window
        # handling differs.
        vec = self._retry_once_on_503(
            lambda t: self._embed_text_via_active(t, query=True), prefixed
        )
        self._memo_put(self._embed_memo_text, key, vec)
        return vec

    def embed_code_query(self, code: str, task: "str | None" = None) -> list[float]:
        """Embed a SEARCH QUERY into the active code space, PREFIXED.

        Two routes, ONE rule (no double prefix):
          * the code_embed CONTAINER (the model is CodeSage —
            :func:`vco_lib.code_embed_serving.code_serving_backend`; a down or
            mis-serving container is a loud error, never another embedder):
            the SERVICE resolves its own loaded model's prefix from the SAME
            table, so the client sends the RAW query with ``is_query=True``
            and the task key (``QUERY_TASKS``) — never prepending anything
            itself. The service applies the wording for that task.
          * OpenAI / Ollama legs (jina, qwen3, OpenAI): no service is involved, so the CLIENT
            prepends the resolved prefix here (with the same task).

        ``task`` defaults to the code wording (``QUERY_TASK_DEFAULT_CODE`` —
        ``code_nl``); code→code callers pass ``"code_similarity"``.

        The per-call truncation record resets like ``embed_code``; a query is
        not persisted, so nothing is tagged from it. Memoised under a distinct
        namespace (query vs document never collide).
        """
        from claude_mcp_servers.weaviate_mcp.chunking import query_prefix_for_model
        from claude_mcp_servers.weaviate_mcp.chunking import (
            QUERY_TASK_DEFAULT_CODE as _CODE_TASK,
        )

        task = task or _CODE_TASK
        self._last_truncated_slots = {}
        # Service leg: hand the RAW query through with is_query=True + the task
        # key. The SERVICE owns the prefix here (no client-side prepend).
        if self._code_served_by_container():
            self._raise_if_code_backend_down()
            self._require_container_serves_code_model(interactive=True)
            key = _memo_key("query:" + task + ":" + code)
            cached = self._embed_memo_code.get(key)
            if cached is not None:
                return cached
            vec = self._container_call(
                self._embed_code_via_active, code, True, task, interactive=True
            )
            self._memo_put(self._embed_memo_code, key, vec)
            return vec
        # OpenAI / Ollama leg: client prefix.
        prefix = query_prefix_for_model(self.code_model_id, task)
        if not prefix:
            return self.embed_code(code)
        return self.embed_code(prefix + code)

    def _memo_put(
        self, memo: dict[str, list[float]], key: str, vec: list[float]
    ) -> None:
        """Insert into a memo dict, evicting the oldest entry when over cap."""
        if len(memo) >= self._embed_memo_cap:
            # dict iteration order = insertion order (PEP 468); pop oldest.
            memo.pop(next(iter(memo)))
        memo[key] = vec

    # ---- batched embed (preferred for re-indexing) --------------------

    def embed_text_batch(self, texts: list[str]) -> list[list[float]]:
        """Batched text embedding. Empty input → empty output, no HTTP call.

        Order is preserved. See provider docs for batch-size limits
        (CodeEmbed: 256, OpenAI: chunked at 100).

        WP-R (2026-07-22), v0.2.106: for the ACTIVE Ollama text model every
        input is embedded WHOLE (``_embed_batch_whole``): an input over the
        model's char budget is sent on its own rather than in the batch, and
        an input the model refuses gets the empty-vector sentinel — the
        caller (the enrichment backfill of EXISTING rows, whose row set it
        cannot change) leaves that row for its writer, which splits it into
        rows. A whole-batch ``/api/embed`` failure is
        ISOLATED to a per-item retry so one oversized item can never fail the
        batch. Root cause this closes: a small-num_ctx ACTIVE model (arctic
        4 096, jina 2 048, …) on a corpus whose chunks were
        sized for a larger model (qwen3 10 240) 400'd on any over-window item,
        and Ollama's ``/api/embed`` rejects the ENTIRE batch of 100 if ANY single
        input overflows → 100 % failure, 0 enriched (observed: 1 011/1 011 failed
        on the KG+Development arctic enrich). OpenAI's adapter chunks + validates
        its own token windows, so it keeps its straight batch path.
        """
        if not texts:
            return []
        if "openai" in self._text_slot:
            self._require_openai_embeddings(self.text_model_id, "the KG text profile")
            return self._retry_once_on_503(
                self.openai.embed_batch, self.text_model_id, texts
            )
        return self._embed_ollama_batch_bounded(self.text_model_id, texts)

    def _embed_ollama_batch_bounded(
        self, model_id: str, texts: list[str]
    ) -> list[list[float]]:
        """Ollama batch embed, every input whole, one refusal never fails the batch.

        WP-R shared path for both ``embed_text_batch`` and the Ollama code
        fallback in ``embed_code_batch``; the loop itself is
        ``_embed_batch_whole`` (shared with the CodeEmbed twin). Ollama's
        ``/api/embed`` rejects the ENTIRE batch if ANY single input overflows
        (observed: 1 011/1 011 failed on an arctic enrich of a qwen3-sized
        corpus), so an input over ``model_id``'s char budget is kept out of
        the batch call and embedded alone, whole (v0.2.106 — this used to
        embed a leading sub-window and drop the rest).
        """
        return self._embed_batch_whole(
            texts, model_id,
            lambda batch: self._retry_once_on_503(
                self.ollama.embed_batch, model_id, batch
            ),
            lambda text: self._embed_ollama_one_bounded(model_id, text),
            "Ollama",
        )

    def _embed_batch_whole(
        self,
        texts: list[str],
        model_id: str,
        batch_fn: Callable[[list[str]], "list[list[float]]"],
        one_fn: Callable[[str], "list[float]"],
        label: str,
    ) -> list[list[float]]:
        """The ONE batch loop for the Ollama and CodeEmbed legs (v0.2.106).

        Its only caller is the enrichment backfill of EXISTING rows
        (``embedding_enrichment``), which fills one slot on a row set it
        cannot change — so every input is embedded WHOLE and a refused input
        is never split and averaged into one vector (owner ruling 2026-11-11,
        "extra rows in both places"): it yields the EMPTY-VECTOR SENTINEL
        (``[]``) and the row is left to its writer (kg-sync's active-slot gate
        / the code-graph walk's vector check re-embed that node and split it
        into rows).

        1. An input over ``model_id``'s char budget (``_char_budget_for_model``
           — an estimate) is kept OUT of the batch call: Ollama's
           ``/api/embed`` and the CodeEmbed service reject the WHOLE batch if
           any single input overflows. Those inputs, and every input of a
           batch that still failed, are embedded one by one through
           ``one_fn`` inside a row scope (``_embed_whole_or_refuse`` — a
           refusal raises, nothing is combined).
        2. A per-item failure (a refusal, or a non-window error) yields ``[]``
           for THAT index only; the consumer (``embedding_enrichment.
           _flush_batch``) marks that uuid failed and keeps the survivors.

        Order is preserved; returns exactly ``len(texts)`` entries.
        """
        budget = _char_budget_for_model(model_id)
        results: "list[Optional[list[float]]]" = [None] * len(texts)
        in_batch = [
            i for i, text in enumerate(texts) if budget <= 0 or len(text) <= budget
        ]
        if len(in_batch) < len(texts):
            logger.info(
                "%s batch embed: %d/%d input(s) exceed model %r's char budget; "
                "embedding them one by one, whole (a refused one is left for its "
                "row writer to split into rows).",
                label, len(texts) - len(in_batch), len(texts), model_id,
            )
        if in_batch:
            try:
                vectors = batch_fn([texts[i] for i in in_batch])
                if len(vectors) != len(in_batch):
                    raise RuntimeError(
                        f"{label} batch returned {len(vectors)} vectors for "
                        f"{len(in_batch)} inputs"
                    )
                for i, vec in zip(in_batch, vectors):
                    results[i] = vec
            except Exception as batch_exc:  # noqa: BLE001 — isolate to per-item
                logger.warning(
                    "%s batch embed failed for %d input(s) with model %r (%s); "
                    "isolating to per-item embed so one un-embeddable item can't "
                    "fail the surviving items",
                    label, len(in_batch), model_id, batch_exc,
                )
        hard_failures = 0
        with row_split_scope():
            for i, text in enumerate(texts):
                if results[i] is not None:
                    continue
                try:
                    results[i] = one_fn(text)
                except Exception as item_exc:  # noqa: BLE001 — isolate per item
                    hard_failures += 1
                    logger.warning(
                        "%s per-item embed failed for one input with model %r "
                        "(%s); marking that item failed (empty-vector "
                        "sentinel) and preserving the batch's survivors",
                        label, model_id, item_exc,
                    )
                    results[i] = []
        if hard_failures:
            logger.warning(
                "%s batch: %d/%d input(s) could not be embedded whole (marked "
                "failed; a refused row is split into rows by its writer's next "
                "run); %d survivor(s) embedded",
                label, hard_failures, len(texts), len(texts) - hard_failures,
            )
        return [vec if vec is not None else [] for vec in results]

    def _embed_ollama_one_bounded(self, model_id: str, text: str) -> list[float]:
        """Embed ONE text via Ollama WHOLE — the batch loop's per-item leg.

        A context-overflow refusal (Ollama HTTP 400 "input exceeds context
        length") raises ``ChunkOverflowError`` (``_embed_whole_or_refuse``):
        the batch caller fills existing rows it cannot re-lay, so it marks
        THIS item failed and continues; the row's writer splits it into rows.
        """
        return _embed_whole_or_refuse(
            lambda candidate: self._retry_once_on_503(
                self.ollama.embed, model_id, candidate
            ),
            text,
            model_id=model_id,
        )

    def _embed_codeembed_one_bounded(self, code: str) -> "tuple[list[float], bool]":
        """Embed ONE code text via the CodeEmbed service WHOLE. Returns
        ``(vector, truncated)`` — ``truncated`` is always False since v0.2.106
        (nothing is cut off; the tuple shape is kept for the callers that
        persist the verdict). A refusal raises ``ChunkOverflowError``
        (``_embed_whole_or_refuse``): the codesage SECONDARY leg of a row
        writer splits the entity into rows on it, the batch loop marks the
        item failed — no caller averages pieces.

        W1 / MAJOR-W2 (wiring audit, 2026-09-05): the service's gpu backend
        refuses over-window input with HTTP 400 ("input length exceeds the
        context length"); its ``ollama`` backend 502s wrapping the IDENTICAL
        Ollama phrase. Both surface through the CodeEmbedAdapter as a
        RuntimeError whose text ``_is_context_overflow_error`` matches, so
        the ONE shared detector covers both backend modes and the refusal
        handler is the same one every other leg uses.
        """
        vec = _embed_whole_or_refuse(
            lambda candidate: self._retry_once_on_503(
                self.codeembed.embed, candidate
            ),
            code,
            # The container serves CodeSage: name it, not an Ollama active model.
            model_id=(self.code_model_id if self._code_served_by_container()
                      else DEFAULT_CODE_MODEL),
        )
        return vec, False

    def _embed_codeembed_batch_bounded(
        self, codes: list[str]
    ) -> list[list[float]]:
        """CodeEmbed-service batch embed — the twin of
        ``_embed_ollama_batch_bounded`` (W1), through the SAME loop
        (``_embed_batch_whole``): the service's ``/embed`` rejects the WHOLE
        batch when any single text is over-window, exactly like Ollama's
        ``/api/embed``, so over-budget entities are embedded on their own and
        a whole-batch refusal is isolated per item.
        """
        return self._embed_batch_whole(
            codes, self.code_model_id,
            lambda batch: self._retry_once_on_503(
                self.codeembed.embed_batch, batch
            ),
            lambda code: self._embed_codeembed_one_bounded(code)[0],
            "CodeEmbed",
        )

    def embed_code_batch(self, codes: list[str]) -> list[list[float]]:
        """Batched code embedding. Empty input → empty output.

        Serving follows the model (:func:`code_serving_backend`): CodeSage →
        the code_embed container when reachable (and serving CodeSage);
        jina / qwen3 / other Ollama models → Ollama; OpenAI → the ``openai``
        adapter.

        W1 (2026-09-05): the CodeEmbed leg is bounded + failure-isolated
        like the Ollama twin — one over-window entity can neither silently
        truncate (gpu backend pre-refusal) nor 400/502 the whole batch.
        """
        if not codes:
            return []
        if "openai" in self._code_slot:
            # v0.2.102 W6-B: the consent refusal (a PERMANENT
            # _code_backend_error) must gate this leg too — it would
            # otherwise make the cost-bearing OpenAI call the gate exists
            # to prevent.
            self._raise_if_code_backend_down()
            return self._retry_once_on_503(
                self.openai.embed_batch, self.code_model_id, codes
            )
        self._raise_if_code_backend_down()
        if self._code_served_by_container():
            # CodeSage → its container ONLY (bounded + isolated, W1); jina /
            # qwen3 / other Ollama models never reach it (v0.2.102 W6-B2 —
            # serving follows the model); a down container is a loud error,
            # never another embedder (owner ruling 2026-10-10).
            self._require_container_serves_code_model()
            return self._embed_codeembed_batch_bounded(codes)
        # WP-R: the Ollama code fallback (e.g. jina/qwen3 code embeds served via
        # Ollama on a CPU/low-VRAM floor) shares the same num_ctx/whole-batch
        # hazard as the text path, so route it through the SAME bounded + isolated
        # helper (one home) instead of a bare batch call.
        return self._embed_ollama_batch_bounded(self.code_model_id, codes)

    # ---- multi-slot writes --------------------------------------------

    def configured_text_write_models(self) -> "dict[str, str]":
        """``{slot: model}`` for every text slot a DOCUMENT fan-out of this
        service attempts — the ONE decision (``_embed_text_all_configured``
        gates every secondary leg on it; kg-sync's re-embed-once gates read
        it, so a row is re-laid only for a slot the writer actually rewrites).

        The active slot always; with ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` on,
        also qwen3 (when not active), arctic (when not active and
        ``DUAL_EMBEDDING_ARCTIC_SECONDARY`` is on) and OpenAI (when not active,
        a key is configured and the embeddings consent is given). Reachability,
        the circuit breaker and key validity are per-call conditions, not
        configuration — they are checked by the fan-out, not here.
        """
        models = {self._text_slot: self.text_model_id}
        if not _resolve_write_all_slots():
            return models
        if self._text_slot != "qwen3_embed":
            models["qwen3_embed"] = DEFAULT_TEXT_MODEL
        if self._text_slot != "arctic2_embed" and _resolve_arctic_secondary():
            models["arctic2_embed"] = ARCTIC_SECONDARY_MODEL
        if (
            "openai" not in self._text_slot
            and self.openai_api_key
            and self._openai_embeddings_consent
        ):
            models["openai_text_embed"] = _to_openai_api_model(
                os.environ.get("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
            )
        return models

    def embed_text_all_configured(
        self, text: str, *, include_active: bool = True
    ) -> dict[str, list[float]]:
        """Embed ``text`` into the configured text slot(s) as a DOCUMENT.

        v0.2.101: every slot's vector is UNPREFIXED, so stored vectors stay
        byte-identical. For a SEARCH QUERY use
        :meth:`embed_text_query_all_configured`, which applies each slot
        model's query prefix (shared table) — the two share ONE implementation
        (``_embed_text_all_configured``).

        ``include_active=False`` (v0.2.100 W5R-07) skips the ACTIVE slot and
        returns the secondaries only — for a caller that already holds the
        active vector (the dual-RL-log query embed on a latency-bounded hook,
        which used to re-embed the active slot inside its 1 s budget).

        Returns ``{slot_name: vector}``. Includes the active slot
        (``self._text_slot``) unless ``include_active=False`` (see above). The SECONDARY enrichment slots (qwen3,
        openai, and — WP-O, opt-in via ``DUAL_EMBEDDING_ARCTIC_SECONDARY`` —
        arctic ``arctic2_embed``) are added only when
        ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` is enabled (v0.2.71 Piece 5c —
        default OFF). The arctic secondary is what lets a qwen3-active install
        collect the arctic RL corpus without switching the ACTIVE model (R2-5).

        The secondary slots exist for the enrichment-migration path: when a
        user switches from qwen3 to OpenAI, a pre-populated qwen3_embed slot
        means search-with-qwen3 keeps working after the switch (no full
        re-embed), and BOTH RL nets' embedding spaces can be filled. That is
        opt-in because it doubles embed cost (see
        ``DUAL_EMBEDDING_WRITE_ALL_SLOTS_ENV``). With the toggle OFF this
        returns a single-entry ``{active_slot: vector}`` dict — still a valid
        named-vector write (NOT a flat vector), so existing named-vector
        collections keep working and previously-written dual data stays
        queryable; we simply stop WRITING the second slot going forward.

        Soft-fail per backend: if one slot's embed call fails (e.g.
        rate limited), it's omitted from the returned dict and a log
        line is emitted. The caller can choose to retry just those.
        """
        return self._embed_text_all_configured(
            text, include_active=include_active, task=None
        )

    def embed_text_query_all_configured(
        self,
        text: str,
        *,
        task: "str | None" = None,
        include_active: bool = True,
    ) -> dict[str, list[float]]:
        """Embed a SEARCH QUERY into the configured text slot(s), PREFIXED.

        The query-side twin of :meth:`embed_text_all_configured`: the SAME
        slot fan-out (active + secondaries under the same gates), but each
        slot's vector is the QUERY embedding for THAT slot's model — the
        shared ``chunking.MODEL_QUERY_PREFIXES`` prefix for ``task`` prepended
        client-side (ONE prefix home; no second table).

        Why it exists (v0.2.101 caller audit, Gap 1): the dual-RL-log twin used
        the DOCUMENT fan-out, so its logged ``other_query_emb`` was unprefixed
        while a retrieval in that slot now uses the prefixed query vector — RL
        training data would diverge from inference. The twin now uses THIS
        method, so the logged vector equals the vector the slot's retrieval
        would produce.

        ``task`` (a ``chunking.QUERY_TASKS`` key) defaults to
        ``QUERY_TASK_DEFAULT`` (KG/docs search) — matching
        ``_get_search_vector``'s default; the hook path passes
        ``hook_injection``.
        """
        from claude_mcp_servers.weaviate_mcp.chunking import QUERY_TASK_DEFAULT

        return self._embed_text_all_configured(
            text,
            include_active=include_active,
            task=task or QUERY_TASK_DEFAULT,
        )

    def _embed_text_all_configured(
        self, text: str, *, include_active: bool, task: "str | None"
    ) -> dict[str, list[float]]:
        """Shared fan-out impl for the document / query variants above.

        ``task is None`` → DOCUMENT (every slot UNPREFIXED). Otherwise → QUERY:
        each slot's model prefix for ``task`` is prepended before its embed.
        """
        result: dict[str, list[float]] = {}
        # ONE per-call record of every slot embedded from a bounded leading
        # sub-window — the SECONDARY legs (chunk exceeded that model's num_ctx)
        # and, since round-5, the ACTIVE leg (the runner REFUSED the full text,
        # which chunk sizing normally prevents) all write here under their slot
        # name. ``embed_text_all_configured_tagged`` captures the COMPLETE
        # record atomically with the vectors; the KG write persists it as the
        # ``truncated_slots`` chunk property and derives the secondary-only
        # legacy view from it. The ACTIVE slot's truncation is therefore
        # persisted like the secondaries' (v0.2.92 m-R6-1) — no longer a
        # WARNING-log-only fact.
        self._last_truncated_slots = {}

        is_query = task is not None

        def _q(model_id: str, body: str) -> str:
            """Apply ``model_id``'s query prefix (QUERY mode) or the identity."""
            if not is_query:
                return body
            from claude_mcp_servers.weaviate_mcp.chunking import (
                query_prefix_for_model,
            )

            return query_prefix_for_model(model_id, task) + body

        # Active backend — ALWAYS written (this is the slot reads target), from the
        # FULL text. Active-slot fidelity is never reduced by the secondary fan-out
        # (no-functionality-loss rule): chunk boundaries already follow the
        # active model's own preset, and here the active embed sees the whole
        # chunk. The one exception is a model of the row's vector set REFUSING
        # the whole chunk (the active one here, or a secondary below): inside a
        # row writer's ``row_split_scope`` the refusal is raised as
        # ``ChunkOverflowError`` and the writer stores the chunk as more rows,
        # each embedded whole by every model (v0.2.106, owner ruling 2026-11-11
        # "extra rows in both places" — finer rows lose no text, so the
        # active slot keeps full coverage); a one-vector caller outside a row
        # writer gets the pieces combined. Never no vector, never a leading
        # window.
        if include_active:
            try:
                if is_query:
                    # QUERY mode: the active slot uses the SAME query method a
                    # retrieval would (prefix + memo), never the document leg.
                    result[self._text_slot] = self.embed_text_query(text, task)
                else:
                    result[self._text_slot] = self._embed_text_via_active(text)
            except ChunkOverflowError:
                # A row writer asked for the refusal (``row_split_scope``): it
                # splits this chunk into more rows and calls again per piece.
                # Swallowing it here would store a row with no active vector.
                raise
            except Exception as exc:
                logger.warning("Active text backend failed: %s", exc)

        # v0.2.71 Piece 5c: secondary enrichment slots are opt-in (default
        # OFF). When disabled, return only the active slot above. Which
        # secondaries are attempted is ONE decision
        # (``configured_text_write_models`` — kg-sync's heal gate reads it too).
        planned = self.configured_text_write_models()
        planned.pop(self._text_slot, None)  # the active leg ran above
        if not planned:
            if include_active and not is_query:
                self._report_secondary_write(planned, result)
            return result

        # qwen3 fallback if not already the active slot. qwen3's num_ctx (10 240)
        # is the WIDEST text tier, so a chunk sized to a tighter active model never
        # exceeds it — but bound defensively anyway (a custom active model could be
        # wider) so the same tagged-degradation
        # contract holds for every secondary.
        if "qwen3_embed" in planned and self.ollama.is_reachable():
            if self._secondary_breaker_should_skip("qwen3_embed"):
                self._note_secondary_embed_skipped("qwen3_embed")
            else:
                try:
                    # A DOCUMENT is embedded whole; a LENGTH refusal raises
                    # ChunkOverflowError (round-3 BLOCKER-B: truncate=false makes
                    # an over-window chunk a hard 400). v0.2.106 "extra rows in
                    # both places": a row writer splits the chunk into rows for
                    # every model, never an averaged vector — a query still
                    # shrinks.
                    result["qwen3_embed"], trunc = _embed_secondary_with_refusal_retry(
                        self.ollama, DEFAULT_TEXT_MODEL, _q(DEFAULT_TEXT_MODEL, text),
                        query=is_query,
                    )
                    if trunc:
                        self._last_truncated_slots["qwen3_embed"] = True
                        logger.info(
                            "qwen3 secondary embedded from a bounded sub-window "
                            "(chunk exceeded qwen3 num_ctx); slot tagged truncated"
                        )
                except ChunkOverflowError as refused:
                    _secondary_refused_whole("qwen3_embed", refused)
                except Exception as exc:
                    self._note_secondary_embed_failure(
                        "qwen3_embed", "qwen3 fallback", exc
                    )
                else:
                    self._note_secondary_embed_success("qwen3_embed")
        # Arctic SECONDARY slot (WP-O) — opt-in via DUAL_EMBEDDING_ARCTIC_SECONDARY,
        # only when arctic isn't already the active slot and Ollama is up. This is
        # what lets a qwen3-active install collect the arctic RL corpus without an
        # ACTIVE switch (R2-5). Writes the SAME ``arctic2_embed`` slot the active
        # path + the dual-log other-slot resolver use (TEXT_SLOT_MAP:
        # snowflake-arctic-embed2 → arctic2_embed, 1024).
        #
        # SECONDARY DEGRADATION (no-functionality-loss rule): arctic's num_ctx (4 096) is
        # NARROWER than qwen3's (10 240). Chunks are sized to the ACTIVE model, so
        # on a qwen3-active install an oversized chunk would overflow arctic. It is
        # never silently truncated (the server refuses an over-window input, the
        # contract Ollama's truncate:false gave) nor cut: inside a row writer the
        # refusal splits the chunk into rows that BOTH models accept (v0.2.106
        # "extra rows in both places"), so every row carries a whole arctic
        # vector and the active slot still covers every character.
        if "arctic2_embed" in planned and self.ollama.is_reachable():
            if self._secondary_breaker_should_skip("arctic2_embed"):
                self._note_secondary_embed_skipped("arctic2_embed")
            else:
                try:
                    # Whole, or ChunkOverflowError on a LENGTH refusal (round-3
                    # BLOCKER-B; v0.2.106 "extra rows in both places" — a query
                    # still shrinks).
                    result["arctic2_embed"], trunc = _embed_secondary_with_refusal_retry(
                        self.ollama, ARCTIC_SECONDARY_MODEL, _q(ARCTIC_SECONDARY_MODEL, text),
                        query=is_query,
                    )
                    if trunc:
                        self._last_truncated_slots["arctic2_embed"] = True
                        logger.info(
                            "arctic secondary embedded from a bounded sub-window "
                            "(chunk %d chars exceeded arctic num_ctx); slot tagged "
                            "truncated (active slot unaffected)", len(text)
                        )
                except ChunkOverflowError as refused:
                    _secondary_refused_whole("arctic2_embed", refused)
                except Exception as exc:
                    self._note_secondary_embed_failure(
                        "arctic2_embed", "arctic secondary", exc
                    )
                else:
                    self._note_secondary_embed_success("arctic2_embed")
        # OpenAI if not already and key configured + valid
        if "openai_text_embed" in planned:
            if self._secondary_breaker_should_skip("openai_text_embed"):
                self._note_secondary_embed_skipped("openai_text_embed")
            elif self.openai.validate().valid:
                try:
                    # OPENAI_EMBEDDING_MODEL canonically holds the raw API
                    # name (back-compat with env-driven installs), but a
                    # user copy-pasting a catalog id from the GUI will land
                    # the prefixed form here — strip defensively so the
                    # HTTP call always sees the raw name OpenAI's API
                    # expects (passing "openai-text-embedding-3-small" to
                    # /v1/embeddings returns HTTP 400). Resolved once, in
                    # ``configured_text_write_models``.
                    openai_model = planned["openai_text_embed"]
                    # Bound the OpenAI secondary the same way (its 8 191 num_ctx is
                    # tighter than qwen3's 10 240) — explicit sub-window + tag,
                    # never a silent OpenAI-side truncation. (This is also the R2-4
                    # boundary case; the active slot stays full-fidelity.)
                    #
                    # ``full_coverage=False`` because this is a SECONDARY role
                    # (round-5 MAJOR-R5-3). Reaching the shared bound through the
                    # ``_bounded_for_secondary`` alias hid that the DEFAULT is the
                    # primary tier, whose own-chunker-max floor (25 600 chars for
                    # this model) overrides the ratio bound entirely — so a
                    # 32 768-char qwen3 chunk was sent as 25 600 chars, ~10 240
                    # tokens on table-dense content against an 8 191 window.
                    # The secondary tier is 14 129.
                    #
                    # A QUERY keeps the bounded leading window (estimate-only by
                    # necessity: the OpenAI adapter exposes no token count). A
                    # DOCUMENT is embedded whole (v0.2.106 "extra rows in both
                    # places"): OpenAI's over-length answer is an HTTP 400
                    # naming the "maximum context length", which the ONE
                    # detector's markers match (the wording was not re-checked
                    # against a live response in v0.2.106), so a row writer
                    # splits the chunk into rows for every model. An answer the
                    # detector does not recognise drops this secondary with a
                    # warning — never a half-embedded or averaged vector.
                    if is_query:
                        sub, trunc = _bounded_for_secondary(
                            _q(openai_model, text), openai_model, full_coverage=False
                        )
                        result["openai_text_embed"] = self.openai.embed(
                            openai_model, sub
                        )
                    else:
                        trunc = False
                        result["openai_text_embed"] = _embed_whole_or_refuse(
                            lambda whole: self.openai.embed(openai_model, whole),
                            text, model_id=openai_model,
                        )
                    if trunc:
                        self._last_truncated_slots["openai_text_embed"] = True
                        logger.info(
                            "OpenAI secondary embedded from a bounded sub-window "
                            "(chunk exceeded openai num_ctx); slot tagged truncated"
                        )
                except ChunkOverflowError as refused:
                    _secondary_refused_whole("openai_text_embed", refused)
                except Exception as exc:
                    self._note_secondary_embed_failure(
                        "openai_text_embed", "OpenAI fallback", exc
                    )
                else:
                    self._note_secondary_embed_success("openai_text_embed")
        if include_active and not is_query:
            self._report_secondary_write(planned, result)
        return result

    def _report_secondary_write(
        self, planned: "Mapping[str, str]", written: "Mapping[str, Any]"
    ) -> None:
        """Tell the secondary-slot backfill what a DOCUMENT write stored
        (v0.2.106, owner ruling 2026-11-12 "backfill once").

        A configured secondary this write could not embed (backend down,
        breaker open, a refusal outside a row writer) leaves a row without
        that slot, so a completed backfill stamp for it is no longer true;
        a secondary not configured in this process means rows are being
        written without it. Both are recorded by
        :func:`vco_lib.kg_secondary_backfill.observe_document_write` (a cheap
        state-file check; it writes only when a stamp must be invalidated).
        Bookkeeping never fails the embed.
        """
        try:
            from vco_lib.kg_secondary_backfill import observe_document_write

            observe_document_write(self.project_root, planned, written)
        except Exception as exc:  # noqa: BLE001 — bookkeeping must never fail a write
            logger.warning("secondary-backfill bookkeeping skipped: %s", exc)

    def embed_text_all_configured_tagged(
        self, text: str
    ) -> "tuple[dict[str, list[float]], list[str]]":
        """Like ``embed_text_all_configured`` but returns the truncation record
        ATOMICALLY with the vectors (R3-2; widened v0.2.92 to every slot).

        Returns ``(slots, truncated_slot_names)`` where ``truncated_slot_names``
        is the sorted list of EVERY configured slot — the ACTIVE slot included —
        whose vector was embedded from a bounded leading sub-window on THIS call
        (a subset of ``slots``' keys). This is the ONE per-call capture the KG
        write persists: ``store_knowledge_node`` stores it verbatim as the
        ``truncated_slots`` chunk property (the COMPLETE record; its presence
        marks a row that can answer for every slot) and derives the narrower
        ``secondary_truncated_slots`` property from it by dropping the active
        slot, whose pre-v0.2.92 meaning is frozen for back-compat (see
        ``rl_enrichment.TRUNCATED_SLOTS_PROP``).

        Reading ``last_secondary_truncated`` / ``last_active_truncated`` as
        separate property calls is race-prone under concurrency (a second
        ``embed_text_all_configured`` from another task resets the per-instance
        record between the embed and the read). Capturing here — same call,
        before returning — closes that window so the KG write can persist a
        truncated tag that FAITHFULLY matches the vectors it stores. Callers
        that persist the tag MUST use this, not the properties.
        """
        slots = self.embed_text_all_configured(text)
        truncated = sorted(
            name for name, flag in self._last_truncated_slots.items() if flag
        )
        return slots, truncated

    def configured_code_write_models(self) -> "dict[str, str]":
        """``{slot: model}`` for every code slot ``embed_code_all_configured``
        writes — the ONE decision (the fan-out gates its secondaries on it;
        the analyzer's revision-2 heal checks a stored row against exactly
        these models).

        The active code slot; the fill's carry (the recorded model, v0.2.102
        W6-B2) when one rides along; with ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` on,
        the CodeSage container secondary (when the active model is not
        container-served and the container answers serving CodeSage) and the
        OpenAI secondary (when not active, a key is configured and the
        embeddings consent is given).
        """
        models = {self._code_slot: self.code_model_id}
        carry = self._code_carry_service
        if carry is not None:
            models[carry._code_slot] = carry.code_model_id
        models.update(self._code_secondary_models())
        return models

    def _code_secondary_models(self) -> "dict[str, str]":
        """The SECONDARY part of :meth:`configured_code_write_models` — the
        legs ``embed_code_all_configured`` runs after the active one and the
        carry (``{}`` unless ``DUAL_EMBEDDING_WRITE_ALL_SLOTS``)."""
        models: "dict[str, str]" = {}
        if not _resolve_write_all_slots():
            return models
        if not self._code_served_by_container() and self._container_serves_code_model():
            models["codesage_embed"] = DEFAULT_CODE_MODEL
        if ("openai" not in self._code_slot and self.openai_api_key
                and self._openai_embeddings_consent):
            models["openai_code_embed"] = _to_openai_api_model(
                os.environ.get("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
            )
        return models

    def embed_code_all_configured(self, code: str) -> dict[str, list[float]]:
        """Embed ``code`` into the configured code slot(s).

        Mirrors ``embed_text_all_configured`` (v0.2.71 Piece 5c): ALWAYS
        writes the active code slot; the secondary slots (codesage, openai)
        are added only when ``DUAL_EMBEDDING_WRITE_ALL_SLOTS`` is enabled
        (default OFF). With the toggle off, returns a single-entry
        ``{active_code_slot: vector}`` dict — a valid named-vector write.
        """
        result: dict[str, list[float]] = {}
        # Reset the per-call truncation record, mirroring the text side: the
        # secondary ``codesage_embed`` entry is only ever WRITTEN True (never
        # assigned False), so without this reset one sub-windowed secondary
        # latches into every later code fan-out's verdict.
        self._last_truncated_slots = {}
        # Active backend — ALWAYS written. Inside a row writer (the code-graph
        # analyzer's ``row_split_scope``) a refusal raises ChunkOverflowError
        # and the analyzer stores the entity as more rows (v0.2.106 "extra
        # rows in both places") — it must never be swallowed into a row with
        # no active vector.
        # A 503 (the code-embed service reloading its model or past its queue
        # bound) is retried within the tolerance, exactly as ``embed_code``
        # does: this is the analyzer's default write path, and a bare call
        # turned one busy answer into a row with no vector.
        try:
            result[self._code_slot] = self._retry_once_on_503(
                self._embed_code_via_active, code)
        except ChunkOverflowError:
            raise
        except Exception as exc:
            logger.warning("Active code backend failed: %s", exc)
        # v0.2.102 W6-B2: while the target slot fills, the recorded model's
        # vector rides along (searches still read that slot until the flip).
        # It is part of the row's vector set: its refusal splits the row too.
        carry = self._code_carry_service
        if carry is not None and self._code_slot in result:
            try:
                result[carry._code_slot] = carry._retry_once_on_503(
                    carry._embed_code_via_active, code)
            except ChunkOverflowError:
                raise
            except Exception as exc:
                logger.warning("Carry code backend (%s) failed: %s",
                               carry.code_model_id, exc)

        # v0.2.71 Piece 5c: secondary enrichment slots are opt-in (default OFF).
        # Which ones run is ONE decision (``_code_secondary_models``, part of
        # ``configured_code_write_models`` the analyzer's revision-2 heal reads).
        planned = self._code_secondary_models()
        if not planned:
            return result

        # CodeEmbed service if not active and reachable
        if "codesage_embed" in planned:
            if self._secondary_breaker_should_skip("codesage_embed"):
                self._note_secondary_embed_skipped("codesage_embed")
            else:
                try:
                    # W1 (2026-09-05): the service's over-window refusal is
                    # caught like every secondary leg's (v0.2.106 "extra rows
                    # in both places": inside the analyzer's row scope it splits
                    # the entity into rows for every model; nothing is cut or
                    # averaged, so ``trunc`` is False).
                    vec, trunc = self._embed_codeembed_one_bounded(code)
                    result["codesage_embed"] = vec
                    if trunc:
                        self._last_truncated_slots["codesage_embed"] = True
                        logger.info(
                            "codesage secondary embedded from a bounded sub-window "
                            "(entity exceeded the served window); slot tagged "
                            "truncated"
                        )
                except ChunkOverflowError as refused:
                    _secondary_refused_whole("codesage_embed", refused)
                except Exception as exc:
                    self._note_secondary_embed_failure(
                        "codesage_embed", "CodeEmbed fallback", exc
                    )
                else:
                    self._note_secondary_embed_success("codesage_embed")
        # OpenAI — same prefix-strip defense as embed_text_all_configured
        if "openai_code_embed" in planned:
            if self._secondary_breaker_should_skip("openai_code_embed"):
                self._note_secondary_embed_skipped("openai_code_embed")
            elif self.openai.validate().valid:
                try:
                    openai_model = planned["openai_code_embed"]
                    result["openai_code_embed"] = _embed_whole_or_refuse(
                        lambda whole: self.openai.embed(openai_model, whole),
                        code, model_id=openai_model,
                    )
                except ChunkOverflowError as refused:
                    _secondary_refused_whole("openai_code_embed", refused)
                except Exception as exc:
                    self._note_secondary_embed_failure(
                        "openai_code_embed", "OpenAI code fallback", exc
                    )
                else:
                    self._note_secondary_embed_success("openai_code_embed")
        return result

    # ---- secondary-slot circuit breaker (P299-B4, v0.2.101) --------------

    def _secondary_breaker_should_skip(self, slot: str) -> bool:
        """True iff the breaker is OPEN and this call must be SKIPPED.

        Called before each OPTIONAL-secondary attempt. On the half-open trigger
        (``HALF_OPEN_SKIPS`` skipped calls OR ``HALF_OPEN_SECS`` since opening) a
        single probe is allowed through — returns False and marks ``probing`` so
        a concurrent call keeps skipping. A probe that has been "in flight"
        longer than the cool-down is treated as LOST: ``probing`` is cleared and
        a fresh probe is granted, so a stranded probe can never skip the slot
        for the process life. That is the SF-N1 fix — a ``BaseException``
        (``asyncio.CancelledError`` / ``KeyboardInterrupt`` / ``SystemExit``)
        escaping the call-site's ``except Exception`` arm runs neither breaker
        note, leaving ``probing`` set. Never raises: any bookkeeping error fails
        OPEN (returns False → the attempt proceeds), so the breaker can only
        ever reduce outage cost, never block a healthy embed.
        """
        try:
            with self._secondary_breaker_lock:
                st = self._secondary_breakers.get(slot)
                if st is None or not st.open:
                    return False
                if st.probing and (
                    time.monotonic() - st.opened_at
                ) < SECONDARY_BREAKER_HALF_OPEN_SECS:
                    st.skipped += 1
                    st.skips_since_probe += 1
                    return True  # a live probe is in flight — keep skipping
                # No probe, or a probe stranded past the cool-down: fall through
                # and let the trigger (aged clock) grant a fresh one.
                st.probing = False
                st.skips_since_probe += 1
                if (
                    st.skips_since_probe >= SECONDARY_BREAKER_HALF_OPEN_SKIPS
                    or (time.monotonic() - st.opened_at)
                    >= SECONDARY_BREAKER_HALF_OPEN_SECS
                ):
                    st.probing = True
                    st.skips_since_probe = 0
                    st.opened_at = time.monotonic()
                    return False  # let ONE probe through
                st.skipped += 1
                return True
        except Exception:  # noqa: BLE001 — bookkeeping must never block an embed
            return False

    def _note_secondary_embed_skipped(self, slot: str) -> None:
        """Record a SKIPPED secondary call (breaker open). Omit the slot.

        Emits the periodic re-report every ``REPORT_EVERY`` suppressed calls so
        a long outage stays visible with a GROWING count (a one-shot line could
        not tell 4 suppressed calls from 40 000). Never raises.
        """
        try:
            with self._secondary_breaker_lock:
                st = self._secondary_breakers.get(slot)
                if st is None:
                    return
                count = st.failures + st.skipped
                if count - st.last_report_count >= SECONDARY_BREAKER_REPORT_EVERY:
                    self._emit_secondary_breaker_report(slot, st)
        except Exception:  # noqa: BLE001 — the breaker must never fail the caller
            pass

    def _note_secondary_embed_failure(
        self, slot: str, leg_label: str, exc: Exception
    ) -> None:
        """Record a failed secondary embed ATTEMPT at a bounded log cadence.

        Below ``SECONDARY_BREAKER_THRESHOLD`` this is the existing per-call
        warning (an isolated failure stays visible). At the threshold it TRIPS
        the breaker (the next calls are SKIPPED) and emits ONE consolidated
        warning naming the remedy. A failed half-open probe simply re-opens it —
        the periodic re-report covers the "still failing" cadence. Never raises
        into the caller.
        """
        try:
            with self._secondary_breaker_lock:
                st = self._secondary_breakers.get(slot)
                if st is None:
                    st = _SecondarySlotBreaker()
                    self._secondary_breakers[slot] = st
                first_trip = not st.open
                st.failures += 1
                st.probing = False
                if st.failures < SECONDARY_BREAKER_THRESHOLD:
                    logger.warning("%s embedding failed: %s", leg_label, exc)
                    return
                # Trip / re-open: skip the backend until the next half-open probe.
                st.open = True
                st.skips_since_probe = 0
                st.opened_at = time.monotonic()
                if first_trip:
                    self._emit_secondary_breaker_report(slot, st)
        except Exception:  # noqa: BLE001 — the breaker must never fail the caller
            pass

    def _emit_secondary_breaker_report(
        self, slot: str, st: _SecondarySlotBreaker
    ) -> None:
        """Emit the ONE consolidated breaker line (trip + periodic re-report).

        Names the slot, the running count of suppressed calls and the concrete
        remedy for that slot. Kept in ONE home so the trip line and the
        re-report can never drift. Runs under the breaker lock (re-entrant) so
        the decision and the ``last_report_count`` stamp cannot be torn.
        """
        with self._secondary_breaker_lock:
            count = st.failures + st.skipped
            st.last_report_count = count
            logger.warning(
                "secondary slot %s failing: suppressed after %d failures "
                "(count=%d); %s",
                slot,
                SECONDARY_BREAKER_THRESHOLD,
                count,
                _SECONDARY_SLOT_REMEDIES.get(slot, _SECONDARY_SLOT_REMEDY_DEFAULT),
            )

    def _note_secondary_embed_success(self, slot: str) -> None:
        """Close the breaker for ``slot`` after a successful embed.

        Drops the state entirely, so the next failure starts a fresh count and a
        NEW outage is announced again. Never raises.
        """
        try:
            with self._secondary_breaker_lock:
                self._secondary_breakers.pop(slot, None)
        except Exception:  # noqa: BLE001 — the breaker must never fail the caller
            pass

    # ---- internal dispatch -------------------------------------------

    def _embed_text_via_active(self, text: str, *, query: bool = False) -> list[float]:
        """Route a single text embed to the configured backend.

        For the OpenAI backend, ``text_model_id`` may have been populated
        from a launcher-managed env file that carries the catalog id form
        (``"openai-text-embedding-3-small"``); strip the prefix at the
        HTTP-call boundary because OpenAI's API rejects the prefixed form
        with HTTP 400.

        The Ollama leg attempts the WHOLE text — the primary slot is never
        pre-bounded (R45 primary full coverage; chunks are already sized to
        this model's own preset) — and acts ONLY if the runner refuses it.
        The server refuses an over-window input (the contract Ollama's
        ``truncate: false`` gave), never silently dropping its tail; what happens next (v0.2.106, owner
        ruling 2026-11-11 "split on refusal"):

        * inside a row writer (``vco_lib.embed_split.row_split_scope`` — kg-sync,
          the MCP ``store_knowledge_node``, the sidecar builder, the carry of a
          model fill) the refusal is raised as ``ChunkOverflowError`` and the
          writer stores the chunk as MORE ROWS of the same node, each embedded
          whole by every model (``_embed_whole_on_overflow``);
        * a ONE-vector document embed outside a row writer (RL regen/recovery,
          the migrate script, the MCP backfill tool) splits the text and
          combines the piece vectors — every character embedded;
        * a search QUERY (``query=True``) keeps the leading-window ladder
          (``_embed_shrinking_on_overflow``; why: see there), logs at WARNING
          and records the truncation under the active slot.
        """
        model_id = self.text_model_id
        if "openai" in self._text_slot:
            self._require_openai_embeddings(model_id, "the KG text profile")
            api_model = _to_openai_api_model(model_id)

            # OpenAI's over-length answer is an HTTP 400 naming the "maximum
            # context length", which the shared detector's markers match, so
            # the same three arms apply (v0.2.106; the wording was not
            # re-checked against a live response). An answer the detector does
            # not recognise propagates exactly as it did before.
            def _embed(candidate: str) -> "list[float]":
                return self.openai.embed(api_model, candidate)
        else:
            def _embed(candidate: str) -> "list[float]":
                return self.ollama.embed(model_id, candidate)

        if query:
            def _warn(model: str, new_len: int) -> None:
                logger.warning(
                    "ACTIVE query embed refused by %s for a %d-char query "
                    "(num_ctx exceeded); retrying under a tighter %d-char "
                    "sub-window — this query's vector covers only its "
                    "leading window",
                    model, len(text), new_len,
                )

            vec, sent = _embed_shrinking_on_overflow(
                _embed, text, model_id=model_id, on_shrink=_warn,
            )
            # Record under the ACTIVE TEXT slot (assign, never latch).
            self._last_truncated_slots[self._text_slot] = sent < len(text)
            return vec

        def _log_split(model: str, pieces: int) -> None:
            logger.info(
                "ACTIVE text embed: %s refused a %d-char input whole; embedded "
                "it as %d pieces and combined them (nothing cut off)",
                model, len(text), pieces,
            )

        vec, _pieces = _embed_whole_on_overflow(
            _embed, text, model_id=model_id, on_split=_log_split,
        )
        # Every character embedded — the active slot is never a leading
        # window on a document embed any more (assign, never latch).
        self._last_truncated_slots[self._text_slot] = False
        return vec

    def _require_openai_embeddings(self, model: str, what: str) -> None:
        """v0.2.102 W6-B2: the ONE OpenAI-embeddings consent gates every
        cost-bearing OpenAI embed (refusal names the launcher toggle)."""
        if not self._openai_embeddings_consent:
            from vco_lib.openai_consent import refusal_message

            raise OpenAIEmbeddingsConsentRefusal(refusal_message(model, what), model)

    def _code_served_by_container(self) -> bool:
        return code_serving_backend(self.code_model_id) == CODE_SERVED_BY_CONTAINER

    def _container_serves_code_model(self) -> bool:
        """The container answers AND serves this model. A container whose
        /health names ANOTHER model (``backend=ollama`` proxying the tier's
        Ollama model, on a 6-12 GB NVIDIA / AMD host) is not CodeSage — never
        a silent stand-in. An unreported name is not judged."""
        if not self.codeembed.is_reachable():
            return False
        name = getattr(self.codeembed, "model_name", None)
        return not isinstance(name, str) or not name or "codesage" in name.lower()

    def _container_down_error(self) -> NoEmbeddingBackendError:
        """The ONE loud outage error for the CodeSage container (owner ruling
        2026-10-10): names the container, the watchdog state and the remedy;
        never a different embedder."""
        from vco_lib.embed_outage import code_backend_unavailable_message

        return NoEmbeddingBackendError(
            code_backend_unavailable_message(self.code_model_id, self.code_embed_url),
            attempted_backends=["codeembed"],
            error_per_backend={"codeembed": f"{self.code_embed_url}/health did not answer"},
            capture=False,
        )

    def _probe_container(self) -> bool:
        invalidate = getattr(self.codeembed, "invalidate_health", None)
        if callable(invalidate):
            invalidate()
        return bool(self.codeembed.is_reachable())

    def _container_call(self, fn, *args, interactive: bool):
        """A CodeSage-container embed: a 503 or a refused connection (the
        container restarting) is retried on the shared transient policy
        (:func:`vco_lib.retry_after.retry_transient_embed`); a connection
        failure that outlasts it becomes the loud outage error."""
        from vco_lib.retry_after import is_connection_error, retry_transient_embed

        try:
            return retry_transient_embed(fn, *args, log=logger, interactive=interactive)
        except Exception as exc:  # noqa: BLE001 — classify, then re-raise
            if is_connection_error(exc):
                invalidate = getattr(self.codeembed, "invalidate_health", None)
                if callable(invalidate):
                    invalidate()
                raise self._container_down_error() from exc
            raise

    def _require_container_serves_code_model(self, *, interactive: bool = False) -> None:
        if not self.codeembed.is_reachable():
            # Down. A QUERY waits on the shared transient policy's refused
            # bound (~10 s, vco_lib.retry_after.resolve_refused_tolerance)
            # while the hub watchdog restarts the container; a batch write
            # fails at once (the walk's own retry/backoff owns batch pacing —
            # unchanged from v0.2.101). Then the loud outage error.
            if not interactive:
                raise self._container_down_error()
            from vco_lib.retry_after import wait_until_reachable

            if not wait_until_reachable(self._probe_container, interactive=True, log=logger):
                raise self._container_down_error()
            if not getattr(self._code_backend_error, "permanent", False):
                self._code_backend_error = None
                self._code_ready = True
        if not self._container_serves_code_model():
            served = getattr(self.codeembed, "model_name", None)
            raise NoEmbeddingBackendError(
                f"The code_embed container at {self.code_embed_url} serves "
                f"{served!r}, not {self.code_model_id} — CodeSage is "
                "only served by that container in its gpu backend (re-run the installer's "
                "hardware selection to serve CodeSage, or select a local model server code model). "
                "No embedding is stored with another model's vectors.",
                attempted_backends=["codeembed"],
                error_per_backend={"codeembed": f"serves {served!r}"},
                capture=False,
            )

    def _raise_if_code_backend_down(self) -> None:
        """v0.2.100: the configured CodeSage backend was down at construction
        and no substitute embedder is allowed — raise the typed error (not an
        Ollama call for a model Ollama does not serve) until it answers again.

        v0.2.102 W6-B: a PERMANENT error (``OpenAIEmbeddingsConsentRefusal`` — the
        OpenAI embeddings consent refused the model) raises regardless of
        reachability; no probe can grant consent."""
        if self._code_backend_error is None:
            return
        if getattr(self._code_backend_error, "permanent", False):
            raise self._code_backend_error
        if self._code_served_by_container():
            # Transient: _require_container_serves_code_model waits for the
            # watchdog's restart, then raises the loud outage error.
            return
        if not self.codeembed.is_reachable():
            raise self._code_backend_error

    def _embed_code_via_active(
        self, code: str, is_query: bool = False, task: str | None = None
    ) -> list[float]:
        """Route a single code embed to the configured backend.

        ``is_query`` / ``task`` (v0.2.101) are forwarded to the CodeEmbed
        SERVICE only — the service then applies its loaded model's query-side
        instruction for that task (``chunking.MODEL_QUERY_PREFIXES`` +
        ``QUERY_TASKS``). The OpenAI/Ollama legs ignore both (the caller
        ``embed_code_query`` applies the prefix itself before calling here).
        Defaults keep every document/backfill caller byte-identical.

        Serving follows the model (:func:`code_serving_backend`): CodeSage →
        the FastAPI container when reachable (refused if it serves another
        model); every other local model → Ollama. OpenAI path applies the
        same catalog-id-prefix strip as ``_embed_text_via_active``.

        On a refusal (v0.2.106, owner ruling 2026-11-11 "extra rows in both
        places"), through ``_embed_whole_on_overflow``: inside the analyzer's
        row scope a DOCUMENT refusal raises ``ChunkOverflowError`` and the
        analyzer stores the entity's refused chunk as more chunk rows (ordered,
        deterministic ids, the layout recorded in ``split_layout``), so no code
        row's vector is an average; a one-vector caller outside a row writer
        (the RL n_emb recovery) gets the split pieces combined; a QUERY
        (``is_query``) keeps the leading-window ladder. The history below
        explains why a refusal must be caught at all.

        The Ollama leg shrank on refusal for the same reason the text leg
        did (round-6 BLOCKER, the twin of round-5's): the server's over-window
        refusal (the contract Ollama's `truncate: false` gave) is a hard 400, and this is the path the code-graph
        analyzer uses PER ENTITY — so without a catcher an entity the runner
        refuses gets no vector at all.

        W1 (wiring audit, 2026-09-05): the CodeEmbed SERVICE leg — the
        DEFAULT GPU tier's path — gets the same treatment. It could not even
        refuse before: sentence-transformers truncated silently at the
        SERVED window (sentence_bert_config.json max_seq_length = 1 024,
        not the 2 048 architectural cap every budget was sized for), so a
        maximal entity lost roughly half its text at HTTP 200 with no
        warning and no tag. The service now refuses over-window input with
        HTTP 400 carrying the phrase `_is_context_overflow_error` already
        matches, and this leg routes that refusal through the ONE shared
        refusal handler — never a silent halving and never a dropped entity.
        The same wiring also covers the
        service's ``ollama`` backend mode (MAJOR-W2), whose 502 wraps the
        identical Ollama phrase.

        It is not a rare case here. Entities are pre-sized by
        ``code_truncation`` at ``num_ctx × CHARS_PER_TOKEN_CODE`` with
        CHARS_PER_TOKEN_CODE = 3.5, while real code measures ~2.8-2.95
        chars/token on the Ollama code tiers (measured 2026-09-04: jina
        1 719 tokens for 4 800 chars, qwen3 9 491 for 28 000) and
        2.96-3.47 on CodeSage budget-window slices (measured 2026-09-05,
        W1). A maximal entity therefore overflows its own budget on
        ORDINARY code. The split makes that correct rather than fatal;
        retuning the 3.5 constant would move code-graph boundaries and
        force a re-embed, so it is a separate, user-owned decision and is
        deliberately NOT taken here.
        """
        if "openai" in self._code_slot:
            # v0.2.102 W6-B: the consent refusal gates this leg before any
            # cost-bearing OpenAI call (see embed_code_batch).
            self._raise_if_code_backend_down()
            api_model = _to_openai_api_model(self.code_model_id)

            def _embed(candidate: str) -> "list[float]":
                return self.openai.embed(api_model, candidate)
        elif self._code_served_by_container():
            self._raise_if_code_backend_down()
            self._require_container_serves_code_model()

            def _embed(candidate: str) -> "list[float]":
                return self.codeembed.embed(candidate, is_query=is_query, task=task)
        else:
            self._raise_if_code_backend_down()
            model_id = self.code_model_id

            def _embed(candidate: str) -> "list[float]":
                return self.ollama.embed(model_id, candidate)

        if is_query:
            def _warn(model: str, new_len: int) -> None:
                logger.warning(
                    "ACTIVE code query refused by %s for a %d-char query "
                    "(num_ctx exceeded); retrying under a tighter %d-char "
                    "sub-window — this query's vector covers only its "
                    "leading window",
                    model, len(code), new_len,
                )

            vec, sent = _embed_shrinking_on_overflow(
                _embed, code, model_id=self.code_model_id, on_shrink=_warn,
            )
            # Record under the ACTIVE CODE slot (assign, never latch). The KG
            # write path never captures this key (its record resets on every
            # ``embed_text_all_configured``), so a code verdict cannot leak
            # into a persisted text tag.
            self._last_truncated_slots[self._code_slot] = sent < len(code)
            return vec

        def _log_split(model: str, pieces: int) -> None:
            logger.info(
                "ACTIVE code embed: %s refused a %d-char entity whole; embedded "
                "it as %d pieces and combined them (nothing cut off)",
                model, len(code), pieces,
            )

        vec, _pieces = _embed_whole_on_overflow(
            _embed, code, model_id=self.code_model_id, on_split=_log_split,
        )
        self._last_truncated_slots[self._code_slot] = False
        return vec

    # ---- catalogue discovery (classmethods) ----------------------------

    @classmethod
    def discover_text_models(
        cls,
        *,
        ollama_url: str | None = None,
        openai_api_key: str | None = None,
        session: requests.Session | None = None,
    ) -> list[ModelChoice]:
        """Catalogue of text-embedding models reachable right now.

        Probes the local model server (``GET /health``, then its ``GET
        /models`` listing filtered to embedding-capable models), CodeEmbed is skipped here (it's a code-only backend),
        OpenAI is probed via the free ``/v1/models/<model>`` endpoint
        if VCO's OpenAI slot resolves a key (or one is passed in).

        Each returned :class:`ModelChoice` carries ``available_now``
        based on whether the backend responded AND (for OpenAI) the
        key validates.

        For models not reachable, the entry is still included with
        ``available_now=False`` so the GUI dropdown can show greyed-out
        options that explain WHY (e.g. "OpenAI: no API key configured").
        """
        ollama_url = ollama_url or local_models_base_url()
        if openai_api_key is None:
            # The ONE resolver (v0.2.98 retired the env-var read; v0.2.102
            # OD-4 made it project-scope-first through the secrets matrix) —
            # never a second resolution path beside ``resolve_openai_api_key``.
            from vco_lib.openai_key import resolve_openai_api_key

            openai_api_key = resolve_openai_api_key()

        owns_session = session is None
        sess = session or requests.Session()
        try:
            choices = cls._discover_text_choices(sess, ollama_url, openai_api_key)
        finally:
            if owns_session:
                sess.close()
        return choices

    @classmethod
    def discover_code_models(
        cls,
        *,
        ollama_url: str | None = None,
        code_embed_url: str | None = None,
        openai_api_key: str | None = None,
        session: requests.Session | None = None,
    ) -> list[ModelChoice]:
        """Catalogue of code-embedding models reachable right now.

        Probes the CodeEmbed FastAPI service (preferred for code),
        Ollama (jina / qwen3 fallback), and OpenAI (forward-compat
        slot — same model id used for text + code today).
        """
        ollama_url = ollama_url or local_models_base_url()
        # Same ONE home as ``for_project`` above (v0.2.92 R2).
        code_embed_url = _shared_service_base_url(code_embed_url)
        if openai_api_key is None:
            # Same ONE home as ``discover_text_models`` above (v0.2.98;
            # project-scope-first since v0.2.102 OD-4).
            from vco_lib.openai_key import resolve_openai_api_key

            openai_api_key = resolve_openai_api_key()

        owns_session = session is None
        sess = session or requests.Session()
        try:
            choices = cls._discover_code_choices(
                sess, ollama_url, code_embed_url, openai_api_key
            )
        finally:
            if owns_session:
                sess.close()
        return choices

    @classmethod
    def _discover_text_choices(
        cls,
        session: requests.Session,
        ollama_url: str,
        openai_api_key: str,
    ) -> list[ModelChoice]:
        choices: list[ModelChoice] = []

        # Ollama side.
        ollama = OllamaAdapter(ollama_url, session=session)
        ollama_reachable = ollama.is_reachable()
        if ollama_reachable:
            for m in ollama.list_embedding_models():
                name = str(m.get("name", ""))
                if not name:
                    continue
                slot, dim = _resolve_text_slot(name)
                # Try to upgrade dim from known table if resolver fell back
                if dim == DEFAULT_TEXT_SLOT[1] and name in KNOWN_OLLAMA_DIMS:
                    dim = KNOWN_OLLAMA_DIMS[name]
                choices.append(
                    ModelChoice(
                        id=name,
                        label=f"{name} ({dim}d, local model server)",
                        dim=dim,
                        slot=slot,
                        backend="ollama",
                        available_now=True,
                    )
                )
        else:
            # Emit a placeholder so the GUI can show "local model server not reachable"
            choices.append(
                ModelChoice(
                    id="ollama-unreachable",
                    label="Local model server (not reachable)",
                    dim=0,
                    slot="",
                    backend="ollama",
                    available_now=False,
                    reason_unavailable=(
                        f"The local model server at {ollama_url} did not respond to "
                        f"GET {_LOCAL_MODEL_HEALTH_PATH}."
                    ),
                )
            )

        # OpenAI side.
        #
        # Catalog id translation: the dict keys in KNOWN_OPENAI_EMBEDDING_MODELS
        # are the RAW OpenAI API model names (the form the HTTP API expects).
        # We probe the API with the raw form but emit the catalog id in the
        # PREFIXED form so it matches what `openai_cmd.rs`,
        # `install.py::_preset_to_default_models`, and the GUI dropdown all
        # write/expect for `app_state.default_text_embedding`. See
        # `_to_openai_catalog_id` for the boundary rationale.
        if openai_api_key:
            oa = OpenAIAdapter(openai_api_key, session=session)
            # v0.2.92: a `validate("text-embedding-3-small")` pre-probe sat
            # here with its result never read. Not a dropped branch — that id
            # is a KEY of KNOWN_OPENAI_EMBEDDING_MODELS, so the loop below
            # probes it anyway (and OpenAIAdapter caches per model). Don't
            # re-add it; the code sibling never had one.
            for raw_model_id, dim in KNOWN_OPENAI_EMBEDDING_MODELS.items():
                catalog_id = _to_openai_catalog_id(raw_model_id)
                slot, _ = _resolve_text_slot(raw_model_id)
                # Probe each known model individually so the user can
                # see which ones their key can access. Probe uses the RAW
                # name (the only form the HTTP API understands).
                v = oa.validate(raw_model_id)
                choices.append(
                    ModelChoice(
                        id=catalog_id,
                        label=f"{raw_model_id} ({dim}d, OpenAI)",
                        dim=dim,
                        slot=slot,
                        backend="openai",
                        available_now=v.valid,
                        reason_unavailable=None if v.valid else v.reason,
                    )
                )
        else:
            for raw_model_id, dim in KNOWN_OPENAI_EMBEDDING_MODELS.items():
                catalog_id = _to_openai_catalog_id(raw_model_id)
                slot, _ = _resolve_text_slot(raw_model_id)
                choices.append(
                    ModelChoice(
                        id=catalog_id,
                        label=f"{raw_model_id} ({dim}d, OpenAI)",
                        dim=dim,
                        slot=slot,
                        backend="openai",
                        available_now=False,
                        # Names the remedy the user can act on: the key
                        # lives in VCO's slot, not in an env var (v0.2.98).
                        reason_unavailable="no OpenAI key in VCO's slot",
                    )
                )

        return choices

    @classmethod
    def _discover_code_choices(
        cls,
        session: requests.Session,
        ollama_url: str,
        code_embed_url: str,
        openai_api_key: str,
    ) -> list[ModelChoice]:
        choices: list[ModelChoice] = []

        # CodeEmbed service
        codeembed = CodeEmbedAdapter(code_embed_url, session=session)
        if codeembed.is_reachable():
            model_name = codeembed.model_name or "codesage-large-v2"
            dim = codeembed.model_dim or 2048
            slot, _ = _resolve_code_slot(model_name)
            backend = codeembed.backend or "codeembed"
            choices.append(
                ModelChoice(
                    id=model_name,
                    label=f"{model_name} ({dim}d, CodeEmbed/{backend})",
                    dim=dim,
                    slot=slot,
                    backend="codeembed",
                    available_now=True,
                )
            )
        else:
            choices.append(
                ModelChoice(
                    id="codesage-large-v2",
                    label="codesage-large-v2 (2048d, CodeEmbed service)",
                    dim=2048,
                    slot="codesage_embed",
                    backend="codeembed",
                    available_now=False,
                    reason_unavailable=(
                        f"CodeEmbed service at {code_embed_url} did not respond to /health."
                    ),
                )
            )

        # Ollama side — list whatever code-capable embedding models the
        # user has pulled (jina-v2, qwen3 fallback, etc.).
        ollama = OllamaAdapter(ollama_url, session=session)
        if ollama.is_reachable():
            for m in ollama.list_embedding_models():
                name = str(m.get("name", ""))
                if not name:
                    continue
                slot, dim = _resolve_code_slot(name)
                if dim == DEFAULT_CODE_SLOT[1] and name in KNOWN_OLLAMA_DIMS:
                    dim = KNOWN_OLLAMA_DIMS[name]
                # Skip pure-text models that don't have a code use
                # (we still emit them — better to show all options than
                # second-guess the user)
                choices.append(
                    ModelChoice(
                        id=name,
                        label=f"{name} ({dim}d, local model server code/fallback)",
                        dim=dim,
                        slot=slot,
                        backend="ollama",
                        available_now=True,
                    )
                )

        # OpenAI (text-embedding-3-small / -large as code embed too).
        # Catalog id translation: see the equivalent block in
        # `_discover_text_choices` for the rationale — the dict keys are
        # raw API names, the catalog id emits the prefixed form so it
        # round-trips with `app_state.default_code_embedding`.
        if openai_api_key:
            oa = OpenAIAdapter(openai_api_key, session=session)
            for raw_model_id, dim in KNOWN_OPENAI_EMBEDDING_MODELS.items():
                catalog_id = _to_openai_catalog_id(raw_model_id)
                slot, _ = _resolve_code_slot(raw_model_id)
                v = oa.validate(raw_model_id)
                choices.append(
                    ModelChoice(
                        id=catalog_id,
                        label=f"{raw_model_id} ({dim}d, OpenAI as code)",
                        dim=dim,
                        slot=slot,
                        backend="openai",
                        available_now=v.valid,
                        reason_unavailable=None if v.valid else v.reason,
                    )
                )
        else:
            for raw_model_id, dim in KNOWN_OPENAI_EMBEDDING_MODELS.items():
                catalog_id = _to_openai_catalog_id(raw_model_id)
                slot, _ = _resolve_code_slot(raw_model_id)
                choices.append(
                    ModelChoice(
                        id=catalog_id,
                        label=f"{raw_model_id} ({dim}d, OpenAI as code)",
                        dim=dim,
                        slot=slot,
                        backend="openai",
                        available_now=False,
                        # Names the remedy the user can act on: the key
                        # lives in VCO's slot, not in an env var (v0.2.98).
                        reason_unavailable="no OpenAI key in VCO's slot",
                    )
                )

        return choices


# ---------------------------------------------------------------------------
# CLI entry point — for Tauri sidecar invocation
# ---------------------------------------------------------------------------


def _cli_discover(project_root: Path | None = None) -> int:
    """Implement ``python -m vco_lib.embedding_service discover``.

    Prints a JSON document with shape::

        {
          "text_models": [<ModelChoice asdict>, ...],
          "code_models": [<ModelChoice asdict>, ...],
          "current_text_slot": "qwen3_embed",
          "current_code_slot": "codesage_embed",
          "errors": []
        }

    Stdout is JSON-only; logs go to stderr. This is the contract the
    Tauri ``get_embedding_catalog`` command (Commit 8) consumes.

    Args:
        project_root: optional project-root override for
            ``EmbeddingService.for_project()`` — forwards the GUI's
            "which project are we asking about" context. When ``None``,
            ``EmbeddingService.for_project()`` falls back to its
            normal env/cwd-based discovery.

    Returns exit code 0 on success, 1 if discovery itself raised
    (Ollama URL malformed, etc.).
    """
    errors: list[str] = []
    try:
        text_models = EmbeddingService.discover_text_models()
    except Exception as exc:
        text_models = []
        errors.append(f"discover_text_models failed: {exc}")

    try:
        code_models = EmbeddingService.discover_code_models()
    except Exception as exc:
        code_models = []
        errors.append(f"discover_code_models failed: {exc}")

    # Best-effort: also report the current project's active slots.
    current_text_slot: str | None = None
    current_code_slot: str | None = None
    try:
        svc = EmbeddingService.for_project(project_root=project_root)
        try:
            current_text_slot = svc.text_vector_slot
            current_code_slot = svc.code_vector_slot
        finally:
            svc.close()
    except NoEmbeddingBackendError as exc:
        errors.append(f"for_project() failed: {exc}")

    payload = {
        "text_models": [asdict(m) for m in text_models],
        "code_models": [asdict(m) for m in code_models],
        "current_text_slot": current_text_slot,
        "current_code_slot": current_code_slot,
        "errors": errors,
    }
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def _build_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.embedding_service",
        description=(
            "EmbeddingService — central dispatcher for VCO embeddings. "
            "Use 'discover' to print a JSON catalog of reachable models."
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    discover = sub.add_parser(
        "discover",
        help="Print a JSON catalog of reachable embedding models",
    )
    # --project-root: forwarded into ``EmbeddingService.for_project()`` so
    # the GUI can ask "for this project, what slots are active?". When
    # the Tauri ``get_embedding_catalog`` is called with a project_id, the
    # Rust side resolves it to a folder path and passes it through here.
    discover.add_argument(
        "--project-root",
        type=str,
        default=None,
        help=(
            "Project root path used to resolve current_text_slot / "
            "current_code_slot. Defaults to env-based discovery."
        ),
    )
    # --json: accept-and-ignore for spec parity. Output is JSON-only
    # regardless. Kept as an explicit no-op so future callers that
    # forget the implicit-JSON contract don't trip the argparse error
    # path.
    discover.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="No-op: output is always JSON. Kept for caller-side clarity.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_argparser()
    args = parser.parse_args(argv)
    if args.cmd == "discover":
        project_root = Path(args.project_root) if args.project_root else None
        return _cli_discover(project_root=project_root)
    parser.error(f"Unknown command: {args.cmd}")
    return 2  # unreachable; parser.error exits


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
