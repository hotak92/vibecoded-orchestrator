# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Ollama embedding adapter.

Ollama exposes two embedding endpoints with different shapes:

  * ``POST /api/embed`` (newer, v0.4+) — accepts ``{"model", "input"}``
    where ``input`` is ``str`` OR ``list[str]``, returns
    ``{"model", "embeddings": [[...], ...]}`` (always plural, always a
    list of lists, even for single-item input).
  * ``POST /api/embeddings`` (legacy, pre-v0.4) — accepts
    ``{"model", "prompt"}`` where ``prompt`` is a single ``str``,
    returns ``{"embedding": [...]}`` (single vector).

This adapter tries ``/api/embed`` first (one HTTP call per batch even
for multi-item inputs) and falls back to per-item ``/api/embeddings``
calls if the server returns 404 (= old Ollama). The fallback path is
N HTTP calls for a batch of N — slower but functionally equivalent.

Embedding-capable models on Ollama (as of 2026-05):

  * ``qwen3-embedding:0.6b`` — 1024 dim, the VCO default for KG.
    Window 10 240 (arch supports 32k): VCO sends ``num_ctx=10240``
    (see ``MODEL_TOKEN_LIMITS``) while the chunk policy caps chunks at
    8 192 units — deliberate headroom, because the unit counter
    under-counts real tokens by 1.5-18% and an equal window would
    truncate the largest chunks (R40).
  * ``snowflake-arctic-embed2:latest`` — 1024 dim, legacy default
    preserved by the multi-slot schema (``ollama_embed`` slot).
  * ``snowflake-arctic-embed-l-v2.0`` / ``arctic-embed:*`` — 1024 dim,
    on-prem arctic variants surfaced by the GUI dropdown.
  * ``mxbai-embed-large`` — 1024 dim.
  * ``unclemusclez/jina-embeddings-v2-base-code:latest`` — 768 dim,
    CPU code-embedding fallback when the GPU CodeEmbed service is
    not available.
  * ``nomic-embed-text`` — 768 dim.

The model list is queried dynamically from ``/api/tags`` so the user
sees whatever they have pulled — we don't hardcode it. The filter
predicate is "looks like an embedding model" (substring match on
common embedding-model name fragments).
"""

from __future__ import annotations

import logging
import math
from typing import Any

import requests

from vco_lib.embedding_providers._http import bounded_post

# v0.2.103 (Windows field run F1): the Ollama embed BODY policy — num_ctx
# from the one table, keep_alive, truncate:false and the builder itself —
# moved to the stdlib-only ``vco_lib.ollama_embed_body`` so install's
# compose writer can project it into the code_embed container (which ships
# without vco_lib) without importing ``requests``. Re-exported here so every
# existing caller and the adapter below keep one name for it.
from vco_lib.ollama_embed_body import (  # noqa: F401 — re-export
    _KEEP_ALIVE_DEFAULT as _KEEP_ALIVE_DEFAULT,
    _NUM_CTX_FALLBACK as _NUM_CTX_FALLBACK,
    _keep_alive as _keep_alive,
    _num_ctx_for_model,
    _with_keep_alive as _with_keep_alive,
    embed_request_body,
)

# Model-name substrings that flag an Ollama model as embedding-capable.
# Ollama doesn't tell us via /api/tags whether a model can embed; the
# canonical signal is the model's metadata in /api/show, but probing
# every model individually is too slow for catalog discovery. The
# substring filter is good enough — false positives just show up
# greyed-out in the GUI dropdown if the embed call fails downstream.
_EMBEDDING_MODEL_HINTS: tuple[str, ...] = (
    "embed",       # qwen3-embedding, mxbai-embed, arctic-embed, ...
    "embedding",   # text-embedding-3-small, voyage-embedding, ...
)

# Per-model dim mappings for known embedding models. Used by catalog
# discovery when the dim can't be cheaply probed. Falls back to "unknown"
# (0) for models not in this list — the caller can probe by making a
# 1-token embed call if it really needs the dim.
KNOWN_OLLAMA_DIMS: dict[str, int] = {
    "qwen3-embedding:0.6b": 1024,
    "qwen3-embedding": 1024,
    "snowflake-arctic-embed2:latest": 1024,
    "snowflake-arctic-embed2": 1024,
    "snowflake-arctic-embed-l-v2.0": 1024,
    "snowflake-arctic-embed:latest": 1024,
    "snowflake-arctic-embed": 1024,
    "arctic-embed:l2": 1024,
    "arctic-embed": 1024,
    "mxbai-embed-large": 1024,
    "mxbai-embed-large:latest": 1024,
    "nomic-embed-text": 768,
    "nomic-embed-text:latest": 768,
    "unclemusclez/jina-embeddings-v2-base-code:latest": 768,
}


def looks_like_embedding_model(name: str) -> bool:
    """Return True if `name` looks like an Ollama embedding model."""
    lowered = name.lower()
    return any(hint in lowered for hint in _EMBEDDING_MODEL_HINTS)


_LOG = logging.getLogger(__name__)


class OllamaHTTPError(RuntimeError):
    """A non-2xx Ollama response with its status available structurally."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class OllamaInvalidEmbeddingError(RuntimeError):
    """Ollama answered 200 but returned a vector that would poison a graph.

    Ollama issue #17878 is an all-zero vector with HTTP 200. NaN and infinity
    are equally unusable. The health classifier treats this as a model-runner
    crash: the transport is alive, but the answer is not an embedding.
    """


def _validated_embedding(values: list[Any], model: str) -> list[float]:
    """The ONE validation gate for every Ollama vector (write and query).

    Called after each modern, batch and legacy response parse. Returning from
    this function is the only way the adapter returns an embedding, so a zero
    or non-finite vector can never reach a write or a query by another path.
    """
    vector = [float(value) for value in values]
    reason = ""
    if any(not math.isfinite(value) for value in vector):
        reason = "non-finite"
    elif math.hypot(*vector) <= 1e-12:
        reason = "all-zero"
    if reason:
        _LOG.error("Ollama model %s returned a %s embedding vector; rejecting it", model, reason)
        raise OllamaInvalidEmbeddingError(
            f"Ollama model {model} returned a {reason} embedding vector; "
            "the model runner is unhealthy (Ollama issue #17878)"
        )
    return vector


class OllamaAdapter:
    """Adapter for Ollama's embedding endpoints.

    The adapter is stateless apart from its injected
    :class:`requests.Session` (used so callers can pool HTTP
    connections across many calls). It does NOT own the session —
    the caller is responsible for ``close()``.

    Attributes:
        base_url: Root URL of the Ollama HTTP API
            (e.g. ``"http://localhost:11435"``). No trailing slash.
        session: Injected ``requests.Session`` for connection pooling.
        timeout: TOTAL per-request wall-clock deadline in seconds. Default
            60s when constructed bare; EmbeddingService threads the resolved
            ``VCT_EMBED_REQUEST_TIMEOUT_SECS`` value (180s default) in.
            v0.2.70 FIX A: embed POSTs go through :func:`bounded_post`, which
            enforces this as a *total* deadline for the whole request rather
            than the inter-byte read gap a scalar ``requests`` timeout gives —
            so a dribbling/wedged Ollama socket fails THIS chunk's request
            instead of hanging forever. Health/discovery GETs keep the plain
            scalar ``min(timeout, 5s)`` (a probe that dribbles isn't the wedge
            we're guarding, and clamping keeps liveness checks snappy).
    """

    def __init__(
        self,
        base_url: str,
        session: requests.Session,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout = timeout

    # ---- health / discovery -------------------------------------------------

    def is_reachable(self) -> bool:
        """Return True if the Ollama server responds to ``GET /api/tags``."""
        try:
            response = self.session.get(
                f"{self.base_url}/api/tags",
                timeout=min(self.timeout, 5.0),
            )
        except requests.RequestException:
            return False
        return response.status_code == 200

    def list_models(self) -> list[dict[str, Any]]:
        """List all locally-pulled Ollama models via ``GET /api/tags``.

        Returns a list of dicts shaped like Ollama's response:
        ``[{"name": "qwen3-embedding:0.6b", "size": ..., "modified_at": ...}, ...]``.
        Returns an empty list on any error.
        """
        try:
            response = self.session.get(
                f"{self.base_url}/api/tags",
                timeout=min(self.timeout, 5.0),
            )
            response.raise_for_status()
        except requests.RequestException:
            return []
        try:
            data = response.json()
        except ValueError:
            return []
        return list(data.get("models", []))

    def list_embedding_models(self) -> list[dict[str, Any]]:
        """Subset of ``list_models()`` that look like embedding models."""
        return [m for m in self.list_models() if looks_like_embedding_model(str(m.get("name", "")))]

    # ---- embed --------------------------------------------------------------

    def embed(self, model: str, text: str, num_ctx: int | None = None) -> list[float]:
        """Embed a single text with the named model.

        Tries ``/api/embed`` first (newer Ollama), falls back to
        ``/api/embeddings`` on 404 (older Ollama).

        ``num_ctx`` controls the Ollama context window. When the caller
        passes ``None`` (the v0.2.47+ default), it's auto-resolved from
        ``MODEL_TOKEN_LIMITS`` in ``claude_mcp_servers.weaviate_mcp.chunking``
        so it matches the chunker's per-model target. Pre-v0.2.47 default
        was a hard 8192 which silently truncated longer inputs for
        qwen3-embedding: the then-preset packed chunks up to ~13.5k tokens,
        32% above qwen3's 10 240 num_ctx — the overflow bug the v0.2.47
        chunker overhaul fixed. Chunks are now capped at the 8192 R39
        policy ceiling (``CHUNK_TOKEN_POLICY_CEILING`` in chunking), below
        qwen3's window, so the auto-resolved num_ctx never truncates a
        legal chunk.

        Raises:
            RuntimeError: On non-2xx responses other than the 404 that
                triggers the legacy fallback.
        """
        if num_ctx is None:
            num_ctx = _num_ctx_for_model(model)
        # Try the modern batched endpoint first.
        # v0.2.70 FIX A: bounded_post enforces a TOTAL per-request deadline so a
        # dribbling/wedged socket fails this single chunk instead of hanging.
        # v0.2.102 W4-E: the body comes from the ONE shared builder
        # (embed_request_body) so every VCO caller sends identical load
        # options per model — one runner, no second copy.
        try:
            response = bounded_post(
                self.session,
                f"{self.base_url}/api/embed",
                json=embed_request_body(model, input=text, num_ctx=num_ctx),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Ollama /api/embed network error: {exc}") from exc

        if response.status_code == 404:
            # Old Ollama — fall back to /api/embeddings (single-item only).
            return self._embed_legacy(model, text, num_ctx)

        if response.status_code != 200:
            raise OllamaHTTPError(
                f"Ollama /api/embed returned HTTP {response.status_code}: "
                f"{response.text[:500]}",
                status_code=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Ollama /api/embed returned non-JSON: {response.text[:500]}"
            ) from exc

        embeddings = payload.get("embeddings")
        if not embeddings or not isinstance(embeddings, list):
            raise RuntimeError(
                f"Ollama /api/embed returned no embeddings: {payload!r}"
            )
        first = embeddings[0]
        if not isinstance(first, list):
            raise RuntimeError(
                f"Ollama /api/embed returned malformed embeddings: {payload!r}"
            )
        return _validated_embedding(first, model)

    def embed_batch(
        self,
        model: str,
        texts: list[str],
        num_ctx: int | None = None,
    ) -> list[list[float]]:
        """Embed a batch of texts with the named model.

        On modern Ollama this is ONE HTTP call per batch (server handles
        the loop). On legacy Ollama (``/api/embed`` returns 404) we fall
        back to one HTTP call per text. Order is preserved in both
        cases.

        An empty ``texts`` list returns an empty list without making
        any HTTP call.

        ``num_ctx`` matches ``embed()``'s behavior — None auto-resolves
        via ``_num_ctx_for_model``. See ``embed`` docstring for rationale.

        Raises:
            RuntimeError: On non-2xx responses other than the 404 that
                triggers the legacy fallback.
        """
        if not texts:
            return []

        if num_ctx is None:
            num_ctx = _num_ctx_for_model(model)

        # v0.2.70 FIX A: a batch is still ONE HTTP request — the bounded total
        # deadline applies per-batch (the embed unit), never per-node.
        # v0.2.102 W4-E: body from the ONE shared builder (see embed()).
        try:
            response = bounded_post(
                self.session,
                f"{self.base_url}/api/embed",
                json=embed_request_body(model, input=texts, num_ctx=num_ctx),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Ollama /api/embed network error: {exc}") from exc

        if response.status_code == 404:
            # Legacy Ollama: loop per-item over /api/embeddings.
            return [self._embed_legacy(model, t, num_ctx) for t in texts]

        if response.status_code != 200:
            raise OllamaHTTPError(
                f"Ollama /api/embed returned HTTP {response.status_code}: "
                f"{response.text[:500]}",
                status_code=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Ollama /api/embed returned non-JSON: {response.text[:500]}"
            ) from exc

        embeddings = payload.get("embeddings")
        if not embeddings or not isinstance(embeddings, list):
            raise RuntimeError(
                f"Ollama /api/embed returned no embeddings: {payload!r}"
            )
        if len(embeddings) != len(texts):
            raise RuntimeError(
                f"Ollama /api/embed returned {len(embeddings)} embeddings "
                f"for {len(texts)} inputs — order cannot be reconstructed"
            )
        result: list[list[float]] = []
        for i, vec in enumerate(embeddings):
            if not isinstance(vec, list):
                raise RuntimeError(
                    f"Ollama /api/embed returned malformed embedding at "
                    f"index {i}: {vec!r}"
                )
            result.append(_validated_embedding(vec, model))
        return result

    # ---- legacy fallback ----------------------------------------------------

    def _embed_legacy(
        self, model: str, text: str, num_ctx: int | None = None
    ) -> list[float]:
        """Single-item embed via legacy ``/api/embeddings`` endpoint.

        Carries the SAME window and truncation policy as ``/api/embed``
        (round-6). This path shipped with neither ``num_ctx`` nor
        ``truncate``, so on an older Ollama daemon — the only condition
        under which it runs — every embed silently truncated at the
        server's default window and returned HTTP 200. That is precisely
        the defect R40 and R45 exist to remove, surviving on the
        compatibility path because the gate that scans embed request sites
        could not see this file (its URL is built from an attribute, and it
        is passed as ``bounded_post``'s SECOND argument).

        The legacy endpoint answers an over-window input with HTTP **500**
        rather than 400, carrying the same message — which is why the
        overflow detector matches on the message, not the status.
        """
        if num_ctx is None:
            num_ctx = _num_ctx_for_model(model)
        # v0.2.70 FIX A: bounded total deadline, same per-request granularity.
        # v0.2.102 W4-E: body from the ONE shared builder (see embed()).
        try:
            response = bounded_post(
                self.session,
                f"{self.base_url}/api/embeddings",
                json=embed_request_body(model, prompt=text, num_ctx=num_ctx),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Ollama /api/embeddings network error: {exc}"
            ) from exc

        if response.status_code != 200:
            raise OllamaHTTPError(
                f"Ollama /api/embeddings returned HTTP {response.status_code}: "
                f"{response.text[:500]}",
                status_code=response.status_code,
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Ollama /api/embeddings returned non-JSON: {response.text[:500]}"
            ) from exc

        vec = payload.get("embedding")
        if not vec or not isinstance(vec, list):
            raise RuntimeError(
                f"Ollama /api/embeddings returned no embedding: {payload!r}"
            )
        return _validated_embedding(vec, model)
