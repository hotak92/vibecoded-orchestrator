# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The local-model embedding adapter (historical name: ``OllamaAdapter``).

v0.2.111 (P1 of the Ollama → llama.cpp migration): VCO's local embeddings are
served by upstream llama.cpp ``llama-server`` in router mode. This module keeps
the public names every importer uses — :class:`OllamaAdapter`,
:data:`KNOWN_OLLAMA_DIMS`, :func:`looks_like_embedding_model`,
:func:`embed_request_body`, :class:`OllamaHTTPError`,
:class:`OllamaInvalidEmbeddingError` — and DELEGATES the wire to the one home,
:mod:`vco_lib.local_model_server` (``POST /v1/embeddings``, ``GET /health``,
``GET /models``). Nothing here speaks Ollama's ``/api/embed`` any more; the
legacy ``/api/embeddings`` fallback went with it (there is no older server to
fall back to).

What did NOT change, by design:

* Model ids are the Ollama-era strings (``qwen3-embedding:0.6b``,
  ``unclemusclez/jina-embeddings-v2-base-code:latest``,
  ``snowflake-arctic-embed2:latest``): stored vectors, slots and records are
  keyed on them. The registry maps each to the router's served name.
* Windows: the served window is the registry's ``context`` (10 240 qwen,
  2 048 jina, 4 096 arctic) — pinned equal to ``chunking.MODEL_TOKEN_LIMITS``,
  which the client-side bound in ``vco_lib.embedding_service`` sizes text by.
  llama-server REFUSES an over-long input (it never truncates), the same
  contract ``truncate: false`` gave on Ollama; the refusal is structural
  (:attr:`LocalModelHTTPError.context_overflow`).
* ``embed_batch`` is one request per batch and returns vectors in input order
  (from each item's ``index``), refusing a count it cannot map back.
* Every vector passes the one zero / non-finite gate
  (:func:`vco_lib.local_model_server.provider.validated_embedding`).

Catalog discovery lists the router's models (``GET /models``) keyed by VCO
id; the "looks like an embedding model" filter still applies to ids the
registry does not list.
"""

from __future__ import annotations

from typing import Any

import requests

from vco_lib.local_model_server.llamacpp import LlamaServerBackend
from vco_lib.local_model_server.provider import (
    InvalidEmbeddingError,
    LocalModelHTTPError,
    validated_embedding,
)
from vco_lib.local_model_server.registry import lookup as _registry_lookup

# The embed BODY and the window resolver live in the stdlib-only
# ``vco_lib.ollama_embed_body`` (install's compose writer projects the body
# into the code_embed container, which ships without vco_lib). Re-exported here
# so every existing importer keeps one name for them.
from vco_lib.ollama_embed_body import (  # noqa: F401 — re-export
    _KEEP_ALIVE_DEFAULT as _KEEP_ALIVE_DEFAULT,
    _NUM_CTX_FALLBACK as _NUM_CTX_FALLBACK,
    _keep_alive as _keep_alive,
    _num_ctx_for_model as _num_ctx_for_model,
    _with_keep_alive as _with_keep_alive,
    embed_request_body as embed_request_body,
)

# Model-name substrings that flag a model as embedding-capable. Used for ids
# the registry does not list (a user's own model on the server); a registered
# row's role is authoritative.
_EMBEDDING_MODEL_HINTS: tuple[str, ...] = (
    "embed",       # qwen3-embedding, mxbai-embed, arctic-embed, ...
    "embedding",   # text-embedding-3-small, voyage-embedding, ...
)

# Per-model dim mappings for known embedding models. Used by catalog
# discovery when the dim can't be cheaply probed. Falls back to "unknown"
# (0) for models not in this list — the caller can probe by making a
# 1-token embed call if it really needs the dim. The registered rows' dims are
# pinned equal to the registry's (tests/test_v02111_local_model_server.py).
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
    """Return True if ``name`` is (or looks like) an embedding model."""
    spec = _registry_lookup(name)
    if spec is not None:
        return spec.is_embedding
    lowered = name.lower()
    return any(hint in lowered for hint in _EMBEDDING_MODEL_HINTS)


#: The pre-v0.2.111 names of the structured errors, kept importable: the
#: health classifier (``vco_lib.ollama_pull``) and callers catch these names.
#: They ARE the local-model-server classes, so a status code, the
#: context-overflow flag and the poisoned-vector verdict travel unchanged.
OllamaHTTPError = LocalModelHTTPError
OllamaInvalidEmbeddingError = InvalidEmbeddingError


def _validated_embedding(values: list[Any], model: str) -> list[float]:
    """Kept name for the one vector gate (``validated_embedding``)."""
    return validated_embedding(values, model)


class OllamaAdapter:
    """VCO's local-model embedding adapter (llama-server underneath).

    Stateless apart from its injected :class:`requests.Session` (connection
    pooling; the caller owns and closes it).

    Attributes:
        base_url: Root URL of the local model server
            (e.g. ``"http://localhost:11435"``). No trailing slash.
        session: Injected ``requests.Session``.
        timeout: TOTAL per-request deadline in seconds for an embed (default
            60 s bare; EmbeddingService threads ``VCT_EMBED_REQUEST_TIMEOUT_SECS``
            in). Enforced by ``bounded_post`` inside the backend, so a
            dribbling socket fails THIS request instead of hanging; probes
            clamp to ``min(timeout, 5s)``.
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

    def _server(self) -> LlamaServerBackend:
        # Built per call from the live attributes, so a caller (or a test)
        # that swaps ``session`` / ``timeout`` after construction is honoured.
        return LlamaServerBackend(self.base_url, self.session, self.timeout)

    # ---- health / discovery -------------------------------------------------

    def is_reachable(self) -> bool:
        """True if the server answers ``GET /health`` with 200."""
        return self._server().is_reachable()

    def list_models(self) -> list[dict[str, Any]]:
        """Models the server serves (``GET /models``), keyed by VCO id.

        Returns ``[{"name": <VCO id>, "model": <served name>, "status": ...}]``
        (``name`` is the long-standing catalog field). Empty on any error."""
        return [
            {"name": m.id, "model": m.served_as, "status": m.status}
            for m in self._server().list_models()
        ]

    def list_embedding_models(self) -> list[dict[str, Any]]:
        """Subset of ``list_models()`` that are (or look like) embedding models."""
        return [m for m in self.list_models() if looks_like_embedding_model(str(m.get("name", "")))]

    # ---- embed --------------------------------------------------------------

    @staticmethod
    def _check_window(model: str, num_ctx: "int | None") -> None:
        """``num_ctx`` no longer travels on the wire — the server's window is
        the registry's ``context``. A caller asking for MORE than a registered
        model is served with would be silently held to the smaller window, so
        it is refused; ``None`` or a window within the served one is fine (the
        client-side bound sizes text by the same table)."""
        if num_ctx is None:
            return
        spec = _registry_lookup(model)
        if spec is not None and num_ctx > spec.context:
            raise ValueError(
                f"num_ctx {num_ctx} exceeds the window {spec.context} that "
                f"{model} is served with (vco_lib/local_model_server/model_registry.toml)"
            )

    def embed_with_usage(self, model: str, text: str) -> "tuple[list[float], int | None]":
        """Embed one text; return its vector and the server's token count."""
        result = self._server().embed(model, [text])
        return result.vectors[0], result.prompt_tokens

    def embed(self, model: str, text: str, num_ctx: int | None = None) -> list[float]:
        """Embed a single text with the named model (``POST /v1/embeddings``).

        Raises:
            LocalModelHTTPError (= ``OllamaHTTPError``): non-2xx; carries
                ``status_code`` and ``context_overflow``.
            LocalModelUnreachable: no HTTP answer (refused / deadline).
            InvalidEmbeddingError (= ``OllamaInvalidEmbeddingError``): a zero
                or non-finite vector.
            MalformedResponseError: a 200 that is not the wire shape.
            ValueError: ``num_ctx`` above the served window.
        """
        self._check_window(model, num_ctx)
        return self.embed_with_usage(model, text)[0]

    def embed_batch(
        self,
        model: str,
        texts: list[str],
        num_ctx: int | None = None,
    ) -> list[list[float]]:
        """Embed a batch in ONE request; vectors in input order.

        An empty ``texts`` list returns ``[]`` without any HTTP call. Raises
        what :meth:`embed` raises; a response whose count or indices cannot be
        mapped back to the inputs raises ``MalformedResponseError`` ("order
        cannot be reconstructed").
        """
        if not texts:
            return []
        self._check_window(model, num_ctx)
        return self._server().embed(model, texts).vectors
