# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""CodeEmbed FastAPI service adapter.

The CodeEmbed service is a thin FastAPI wrapper around
sentence-transformers, running in ``claude_mcp_servers/code_embedding_service``
(or the equivalent container) on port 11440 by default. It exposes:

  * ``GET /health`` →
    ``{"status": "ok", "backend": "...", "model": "...", "dim": N, ...}``
  * ``POST /embed`` with ``{"texts": [...], "is_query": false, "task": null}`` →
    ``{"embeddings": [[...]], "dim": N, "count": N, "backend": "...", "model": "..."}``
    Max 256 texts per call (server-side limit). ``task`` (v0.2.101) names the
    retrieval task so the service picks the right query instruction wording for
    its loaded model (``is_query`` must be true for it to matter).
  * ``POST /api/embeddings`` (Ollama-compatible single-item shim) with
    ``{"model": "", "prompt": "..."}`` → ``{"embedding": [...]}``

This adapter ALWAYS prefers ``/embed`` (native batched) over the
Ollama-compat shim. The shim is only used by upstream scripts that
want a drop-in for Ollama; new code paths through ``EmbeddingService``
use ``/embed`` directly because it returns the model + dim metadata
we need for cataloguing.

Loaded model is discovered at construction time (cached after first
``/health`` probe). The service can be configured to run on CPU
(qwen3-embedding fallback) or GPU (CodeSage-Large-v2); the adapter
doesn't care — it reads whatever ``backend`` and ``model`` the service
reports.
"""

from __future__ import annotations

from typing import Any

import requests

from vco_lib.embedding_providers._http import bounded_post
from vco_lib.local_model_server.provider import validated_embedding
from vco_lib.retry_after import CODE_EMBED_CLIENT_TIMEOUT_SECS, parse_retry_after

# Maximum batch size in one HTTP call. The server enforces 256, we use
# the same constant so callers can chunk preemptively.
MAX_BATCH_SIZE = 256


class CodeEmbedHTTPError(RuntimeError):
    """Non-2xx response from the CodeEmbed service, carrying the HTTP status
    and the server's ``Retry-After`` (when present) as structured attributes.

    v0.2.102 r2: the service's 503s (queue-wait bound exceeded, CUDA-OOM load
    budget exhausted, inference OOM) all carry ``Retry-After``; the retry layers
    (``EmbeddingService._retry_once_on_503`` and the weaviate-MCP inline
    fallback) read it through the ONE shared helper ``vco_lib.retry_after``
    instead of re-parsing message substrings. Subclasses ``RuntimeError`` and
    the message keeps the long-standing phrase contract
    ``CodeEmbed /embed returned HTTP {status}: {body}`` —
    ``vco_lib.embedding_service._is_context_overflow_error`` matches the 400
    over-window refusal THROUGH this exact wrapper, so do not change the format.
    """

    def __init__(
        self,
        message: str,
        status_code: "int | None" = None,
        retry_after: "float | None" = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class CodeEmbedAdapter:
    """Adapter for the CodeEmbed FastAPI service.

    Attributes:
        base_url: Root URL of the CodeEmbed HTTP API
            (e.g. ``"http://localhost:11440"``). No trailing slash.
        session: Injected ``requests.Session`` for connection pooling.
            The caller owns ``close()``.
        timeout: TOTAL per-request wall-clock deadline in seconds. Default
            :data:`CODE_EMBED_CLIENT_TIMEOUT_SECS` (660 s) when constructed
            bare; EmbeddingService threads the resolved
            ``VCT_EMBED_REQUEST_TIMEOUT_SECS`` value in. v0.2.102 r2: the
            default MUST exceed the server's queue wait
            (``CODE_EMBED_QUEUE_WAIT_SECS``, default 600 s) — the service now
            QUEUES over-capacity requests instead of shedding them, and a
            client deadline shorter than the queue bound would abort a request
            the server is still legitimately holding (a drop by another name).
            v0.2.70 FIX A: the ``/embed`` POST goes through :func:`bounded_post`
            so the deadline bounds the whole request (one batch ≤
            MAX_BATCH_SIZE = the embed unit), catching a wedged service instead
            of the inter-byte read gap a scalar ``requests`` timeout gives.
            Health GETs keep the plain clamped scalar probe.
    """

    def __init__(
        self,
        base_url: str,
        session: requests.Session,
        timeout: float = CODE_EMBED_CLIENT_TIMEOUT_SECS,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout = timeout
        self._health_cache: dict[str, Any] | None = None

    # ---- health / discovery -------------------------------------------------

    def health(self) -> dict[str, Any] | None:
        """Return cached health response, or None if the service is unreachable.

        Health is cached after first successful call — the loaded model
        won't change without a service restart. To force a re-probe,
        call :meth:`invalidate_health` first.
        """
        if self._health_cache is not None:
            return self._health_cache

        try:
            response = self.session.get(
                f"{self.base_url}/health",
                timeout=min(self.timeout, 5.0),
            )
        except requests.RequestException:
            return None

        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if payload.get("status") != "ok":
            return None
        self._health_cache = payload
        return payload

    def invalidate_health(self) -> None:
        """Drop the cached health response — next ``health()`` re-probes."""
        self._health_cache = None

    def is_reachable(self) -> bool:
        """Return True if ``/health`` reports a healthy service."""
        return self.health() is not None

    @property
    def model_name(self) -> str | None:
        """Loaded model name reported by ``/health``, or None if unreachable."""
        h = self.health()
        return h.get("model") if h else None

    @property
    def model_dim(self) -> int | None:
        """Embedding dimension reported by ``/health``, or None if unreachable."""
        h = self.health()
        if h is None:
            return None
        dim = h.get("dim")
        try:
            return int(dim) if dim is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def backend(self) -> str | None:
        """Reported backend (``"gpu"`` / ``"ollama"`` / ``"cpu"`` / ...)."""
        h = self.health()
        return h.get("backend") if h else None

    # ---- embed --------------------------------------------------------------

    def embed(
        self, text: str, is_query: bool = False, task: str | None = None
    ) -> list[float]:
        """Embed a single text.

        Always goes through the batched ``/embed`` endpoint (one-item
        batch). The ``is_query`` flag is passed through to the service
        — sentence-transformers code-embedding models use a different
        prefix for query vs document at inference time, so callers
        should set ``is_query=True`` when embedding a search query.

        ``task`` (v0.2.101) names the retrieval task (``chunking.QUERY_TASKS``
        key) so the SERVICE can pick the right instruction wording for its
        loaded model; ignored for models whose prefix is literal or empty.
        Callers embedding a document leave it ``None``.

        Raises:
            RuntimeError: On non-2xx response or malformed payload.
        """
        results = self.embed_batch([text], is_query=is_query, task=task)
        return results[0]

    def embed_batch(
        self,
        texts: list[str],
        is_query: bool = False,
        task: str | None = None,
    ) -> list[list[float]]:
        """Embed a batch of texts (auto-chunks at MAX_BATCH_SIZE).

        An empty list returns an empty list without an HTTP call.

        Raises:
            RuntimeError: On non-2xx response or malformed payload.
        """
        if not texts:
            return []

        if len(texts) <= MAX_BATCH_SIZE:
            return self._embed_chunk(texts, is_query=is_query, task=task)

        # Split into MAX_BATCH_SIZE-sized chunks; preserve order.
        out: list[list[float]] = []
        for i in range(0, len(texts), MAX_BATCH_SIZE):
            chunk = texts[i : i + MAX_BATCH_SIZE]
            out.extend(self._embed_chunk(chunk, is_query=is_query, task=task))
        return out

    def _embed_chunk(
        self,
        texts: list[str],
        is_query: bool,
        task: str | None = None,
    ) -> list[list[float]]:
        """One HTTP call to ``/embed`` for a chunk ≤ MAX_BATCH_SIZE."""
        # v0.2.70 FIX A: bounded total deadline per embed request (= one batch).
        try:
            response = bounded_post(
                self.session,
                f"{self.base_url}/embed",
                json={"texts": texts, "is_query": is_query, "task": task},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"CodeEmbed /embed network error: {exc}") from exc

        if response.status_code != 200:
            raise CodeEmbedHTTPError(
                f"CodeEmbed /embed returned HTTP {response.status_code}: "
                f"{response.text[:500]}",
                status_code=response.status_code,
                # v0.2.102 r2: surface the server's Retry-After (503 = queue
                # bound exceeded / GPU busy) so the retry layers honour it
                # instead of guessing a schedule.
                retry_after=parse_retry_after(response.headers.get("Retry-After")),
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"CodeEmbed /embed returned non-JSON: {response.text[:500]}"
            ) from exc

        embeddings = payload.get("embeddings")
        if not isinstance(embeddings, list):
            raise RuntimeError(
                f"CodeEmbed /embed returned no embeddings: {payload!r}"
            )
        if len(embeddings) != len(texts):
            raise RuntimeError(
                f"CodeEmbed /embed returned {len(embeddings)} embeddings "
                f"for {len(texts)} inputs — order cannot be reconstructed"
            )
        # M5 (v0.2.111): the container relays its backend's vectors (CodeSage
        # fp16, or llama-server for the local tier) unchecked — it cannot
        # carry vco_lib. Every vector it returns passes the ONE validation
        # gate here, on the host, before any write or query can use it: an
        # all-zero or non-finite vector raises InvalidEmbeddingError.
        model = str(payload.get("model") or "code-embed")
        result: list[list[float]] = []
        for i, vec in enumerate(embeddings):
            if not isinstance(vec, list):
                raise RuntimeError(
                    f"CodeEmbed /embed returned malformed embedding at "
                    f"index {i}: {vec!r}"
                )
            result.append(validated_embedding(vec, model))
        return result
