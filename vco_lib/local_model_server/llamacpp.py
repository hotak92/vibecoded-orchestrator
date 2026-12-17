# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The upstream llama.cpp ``llama-server`` (router mode) backend.

The ONE home for the llama-server wire shape on the embedding path:

* ``POST /v1/embeddings`` ``{"model": <served name>, "input": str | [str]}``
  → ``{"data": [{"embedding": [...], "index": n}], "usage": {"prompt_tokens": n}}``
  (verified against build b13119, P0 spike). There is no per-request window:
  the window is the preset's ``c`` (registry ``context``), and an over-long
  input is REFUSED, never truncated — the same contract Ollama's
  ``truncate: false`` gave, so the client-side bound in
  ``vco_lib.embedding_service`` stays the first line of defence and a refusal
  is reported structurally (:attr:`LocalModelHTTPError.context_overflow`).
* ``GET /health`` — liveness.
* ``GET /models`` — ``{"data": [{"id": <served name>, "status": {"value": ...}}]}``.

Every request carries the machine's API key (v0.2.111 NETX,
:func:`vco_lib.local_model_server.api_key.auth_headers_for`): the server answers
401 to everything but ``/health`` without it. A missing key raises
:class:`~vco_lib.local_model_server.api_key.LocalModelsKeyError` — never an
unauthenticated retry.

The pure wire helpers (:func:`embeddings_url`, :func:`embeddings_request_body`,
:func:`parse_embeddings_response`, :func:`http_error`) are stdlib-only so the
inline legs that use another HTTP client (the weaviate MCP's aiohttp legs) and
the stdlib body builder share them. :class:`LlamaServerBackend` adds the
``requests`` transport (imported lazily, so importing this module never needs
a third-party package).

Chat (``/v1/chat/completions``) lives in :mod:`.chat` (P4) — it reuses this
module's :func:`http_error` so a non-2xx answer is the SAME structured error
on both paths. Idle unload (``POST /models/unload``) and the functional health
verdicts are later phases (P5 / P6); they extend this module rather than open
a second home for the wire.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Optional, Sequence

from vco_lib.local_model_server.api_key import auth_headers_for
from vco_lib.local_model_server.provider import (
    EmbedResult,
    LocalModelHTTPError,
    LocalModelUnreachable,
    MalformedResponseError,
    ServedModel,
    validated_embedding,
)
from vco_lib.local_model_server.registry import model_id_for_served_name, served_name

if TYPE_CHECKING:  # pragma: no cover
    import requests

__all__ = [
    "EMBEDDINGS_PATH",
    "HEALTH_PATH",
    "KEY_GATED_PROBE_PATHS",
    "MODELS_LIST_PATH",
    "MODELS_PATH",
    "LlamaServerBackend",
    "embeddings_request_body",
    "embeddings_url",
    "http_error",
    "is_context_overflow_refusal",
    "parse_embeddings_response",
]

EMBEDDINGS_PATH = "/v1/embeddings"
HEALTH_PATH = "/health"
MODELS_PATH = "/models"
#: The OpenAI-shaped model listing: llama-server's router AND an adopted Ollama
#: answer it, so readiness, presence, inventory and the watchdog read it (the
#: ONE home of this path in Python — review round 2, L1-L3).
MODELS_LIST_PATH = "/v1/models"
#: The listing paths a SERVICE PROBE (:func:`vco_lib.service_probe_http.open_probe`)
#: asks the local model server — they need its key (v0.2.111 NETX; only
#: ``/health`` is public). Weaviate and code-embed have no such route.
KEY_GATED_PROBE_PATHS = (MODELS_LIST_PATH, MODELS_PATH)
#: Per-request, not Session-global: EmbeddingService shares its Session with
#: OpenAI, whose remote calls may legitimately need the environment proxy.
#: Empty proxy URLs bypass that environment only for these keyed local calls.
_NO_PROXIES = {"http": "", "https": ""}

#: llama-server's error ``type`` for an input that does not fit the window.
_OVERFLOW_ERROR_TYPES = ("exceed_context_size_error",)
#: The refusal wordings for an input the slot cannot take (lowercased): the
#: window refusal, and the physical-batch one — a pooled embedding must fit
#: ONE ubatch, so an input longer than ``ub`` is refused as "too large to
#: process" even inside the window (the registry pins ubatch = context).
_OVERFLOW_PHRASES = (
    "exceeds the available context size",
    "larger than the max context size",
    "too large to process",
)


def embeddings_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}{EMBEDDINGS_PATH}"


def embeddings_request_body(model: str, inputs: "str | Sequence[str]") -> dict[str, Any]:
    """The ``/v1/embeddings`` body for VCO model ``model`` (one home).

    ``model`` is VCO's id; the wire carries the registry's served name. A
    single string stays a string (one input); a sequence becomes a list."""
    payload: "str | list[str]" = inputs if isinstance(inputs, str) else list(inputs)
    return {"model": served_name(model), "input": payload}


def _error_fields(text: str) -> tuple[str, str]:
    """``(type, message)`` from a llama-server error body (best effort)."""
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return "", text or ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("type") or ""), str(error.get("message") or "")
    if isinstance(error, str):
        return "", error
    return "", text or ""


def is_context_overflow_refusal(error_type: str, message: str) -> bool:
    """True when a llama-server refusal means "the input does not fit"."""
    if error_type in _OVERFLOW_ERROR_TYPES:
        return True
    lowered = message.lower()
    return any(phrase in lowered for phrase in _OVERFLOW_PHRASES)


def http_error(status_code: int, text: str, *, model: str, path: str = EMBEDDINGS_PATH) -> LocalModelHTTPError:
    """The structured error for a non-2xx llama-server answer."""
    error_type, message = _error_fields(text)
    return LocalModelHTTPError(
        f"llama-server {path} returned HTTP {status_code} for model {model}: {(text or '')[:500]}",
        status_code=status_code,
        context_overflow=is_context_overflow_refusal(error_type, message),
        error_type=error_type,
    )


def parse_embeddings_response(payload: Any, *, model: str, expected: int) -> EmbedResult:
    """Validated vectors in INPUT order from a ``/v1/embeddings`` 200 body.

    Order comes from each item's ``index`` (never from list position alone);
    a count, index or shape mismatch raises — a batch whose order cannot be
    reconstructed must never be written. Every vector passes
    :func:`validated_embedding`."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data:
        raise MalformedResponseError(f"llama-server returned no embeddings for model {model}: {payload!r:.500}")
    if len(data) != expected:
        raise MalformedResponseError(
            f"llama-server returned {len(data)} embeddings for {expected} inputs "
            f"(model {model}) — order cannot be reconstructed"
        )
    slots: list[Optional[list[float]]] = [None] * expected
    for position, item in enumerate(data):
        if not isinstance(item, dict) or not isinstance(item.get("embedding"), list):
            raise MalformedResponseError(f"llama-server returned a malformed embedding at {position} (model {model})")
        index = item.get("index", position)
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < expected or slots[index] is not None:
            raise MalformedResponseError(
                f"llama-server returned embedding index {index!r} for {expected} inputs "
                f"(model {model}) — order cannot be reconstructed"
            )
        slots[index] = validated_embedding(item["embedding"], model)
    usage = payload.get("usage")
    tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    if isinstance(tokens, bool) or not isinstance(tokens, int):
        tokens = None
    return EmbedResult(vectors=[v for v in slots if v is not None], prompt_tokens=tokens)


class LlamaServerBackend:
    """``requests`` transport over the wire helpers above.

    Does NOT own ``session`` (the caller pools and closes it). ``timeout`` is
    the TOTAL per-request deadline for an embed — enforced by
    :func:`vco_lib.embedding_providers._http.bounded_post`, so a dribbling
    socket fails this request instead of hanging; probes clamp to 5 s."""

    def __init__(self, base_url: str, session: "requests.Session", timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout = timeout

    def embed(self, model: str, inputs: Sequence[str]) -> EmbedResult:
        texts = list(inputs)
        if not texts:
            return EmbedResult(vectors=[], prompt_tokens=None)
        import requests

        from vco_lib.embedding_providers._http import bounded_post

        try:
            # Keep the endpoint expression visible to the request-site ratchet
            # (tests/test_v0292_num_ctx_always_set.py) while computing it once.
            embeddings_url_value = embeddings_url(self.base_url)
            response = bounded_post(
                self.session,
                embeddings_url_value,
                json=embeddings_request_body(model, texts[0] if len(texts) == 1 else texts),
                timeout=self.timeout,
                headers=auth_headers_for(embeddings_url_value),
                allow_redirects=False,
                proxies=_NO_PROXIES,
            )
        except requests.RequestException as exc:
            raise LocalModelUnreachable(
                f"llama-server {EMBEDDINGS_PATH} network error: {exc}",
                timed_out=isinstance(exc, requests.Timeout),
            ) from exc
        if response.status_code != 200:
            raise http_error(response.status_code, response.text, model=model)
        try:
            payload = response.json()
        except ValueError as exc:
            raise MalformedResponseError(
                f"llama-server {EMBEDDINGS_PATH} returned non-JSON: {response.text[:500]}"
            ) from exc
        return parse_embeddings_response(payload, model=model, expected=len(texts))

    def _get(self, path: str) -> Any:
        import requests

        try:
            url = f"{self.base_url}{path}"
            response = self.session.get(url, timeout=min(self.timeout, 5.0),
                                        headers=auth_headers_for(url), allow_redirects=False,
                                        proxies=_NO_PROXIES)
        except requests.RequestException:
            return None
        return response

    def is_reachable(self) -> bool:
        response = self._get(HEALTH_PATH)
        return response is not None and response.status_code == 200

    def list_models(self) -> list[ServedModel]:
        response = self._get(MODELS_PATH)
        if response is None or response.status_code != 200:
            return []
        try:
            payload = response.json()
        except ValueError:
            return []
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            return []
        models: list[ServedModel] = []
        for item in data:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            status = item.get("status")
            value = status.get("value") if isinstance(status, dict) else status
            models.append(ServedModel(
                id=model_id_for_served_name(item["id"]),
                served_as=item["id"],
                status=str(value or ""),
                raw=item,
            ))
        return models
