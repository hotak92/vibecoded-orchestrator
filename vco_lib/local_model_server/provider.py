# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Provider protocol and shared types for VCO's local model server — stdlib only.

Every backend of the local model server raises THESE errors and returns
THESE results, so a caller (the embedding service, the health classifier,
the outage messages) decides on structure — an HTTP status, a refused
window, an unreachable server, a poisoned vector — never on a backend's
wording.

Error tree (all are ``RuntimeError`` so pre-existing ``except RuntimeError``
handlers keep catching them):

* :class:`LocalModelError` — base.
* :class:`LocalModelUnreachable` — no HTTP answer at all (connection refused,
  reset, DNS, timeout). ``status_code`` is ``None``; ``timed_out`` tells a
  deadline from a refusal.
* :class:`LocalModelHTTPError` — the server answered non-2xx.
  ``status_code`` carries it (503 = busy/loading, 500 = crash/load failure,
  400 = request refused); ``context_overflow`` is True when the refusal was
  the input not fitting the served window.
* :class:`InvalidEmbeddingError` — HTTP 200 with a vector that would poison a
  graph (all-zero, NaN, infinity): the runner is unhealthy.
* :class:`MalformedResponseError` — HTTP 200 whose payload is not the wire
  shape (wrong count, missing field, non-JSON).
* :class:`ReasoningOnlyResponseError` — HTTP 200 chat reply whose ``content``
  is empty while ``reasoning_content`` is not: thinking mode leaked into a
  no-thinking job (the answer went to the reasoning channel). A loud error
  naming the model, never a silent blank summary (owner ruling 2026-12-10).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol, Sequence, runtime_checkable

__all__ = [
    "EmbedResult",
    "EmbeddingProvider",
    "InvalidEmbeddingError",
    "LocalModelError",
    "LocalModelHTTPError",
    "LocalModelUnreachable",
    "MalformedResponseError",
    "ReasoningOnlyResponseError",
    "ServedModel",
    "validated_embedding",
]

_LOG = logging.getLogger(__name__)


class LocalModelError(RuntimeError):
    """Base of every local-model-server failure."""

    status_code: Optional[int] = None


class LocalModelUnreachable(LocalModelError):
    """The server gave no HTTP answer (refused, reset, DNS, deadline)."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out


class LocalModelHTTPError(LocalModelError):
    """A non-2xx answer, with its status available structurally."""

    def __init__(
        self,
        message: str,
        status_code: int,
        *,
        context_overflow: bool = False,
        error_type: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.context_overflow = context_overflow
        self.error_type = error_type


class InvalidEmbeddingError(LocalModelError):
    """HTTP 200 with a zero or non-finite vector — the runner is unhealthy."""


class MalformedResponseError(LocalModelError):
    """HTTP 200 whose payload is not the expected wire shape."""


class ReasoningOnlyResponseError(LocalModelError):
    """HTTP 200 chat reply: empty ``content``, non-empty ``reasoning_content``.

    Thinking mode is ON for a no-thinking job — the model spent its answer
    budget reasoning and returned no answer. Raised by
    :func:`vco_lib.local_model_server.chat.parse_chat_response` so a blank
    summary is never cached (owner ruling 2026-12-10)."""


@dataclass(frozen=True)
class EmbedResult:
    """Vectors in INPUT order, plus the server's token count for the request.

    ``prompt_tokens`` is the total over every input (one number per request),
    so it is an exact per-input count only for a single-input request; None
    when the server reported none."""

    vectors: list[list[float]]
    prompt_tokens: Optional[int] = None


@dataclass(frozen=True)
class ServedModel:
    """One model the server knows, keyed by VCO's id."""

    id: str
    served_as: str
    status: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class EmbeddingProvider(Protocol):
    """What the embedding path needs from a local model server backend."""

    def embed(self, model: str, inputs: Sequence[str]) -> EmbedResult:
        """Embed ``inputs`` with VCO model ``model``; vectors in input order."""
        ...

    def is_reachable(self) -> bool:
        """True when the server answers its liveness probe."""
        ...

    def list_models(self) -> list[ServedModel]:
        """Models the server can serve (empty on any failure)."""
        ...


def validated_embedding(values: Sequence[Any], model: str) -> list[float]:
    """The ONE validation gate for every local-model vector, write and query.

    Every host-side adapter that hands a local model's vector to a write or a
    query calls this function: the local model server backend
    (``vco_lib.local_model_server.llamacpp``, behind
    ``vco_lib.embedding_providers.local_models``) and the code_embed container's
    adapter (``vco_lib.embedding_providers.codeembed``), which covers the
    container's own backends too (CodeSage fp16, or its llama-server relay —
    the container cannot carry vco_lib, so the host adapter validates what it
    relays). An all-zero or non-finite vector (a crashed runner answering
    HTTP 200 — Ollama #17878 is the field case) raises
    :class:`InvalidEmbeddingError` there. A new adapter must call it too."""
    try:
        vector = [float(value) for value in values]
    except (TypeError, ValueError) as exc:
        raise MalformedResponseError(f"model {model} returned a non-numeric embedding: {exc}") from exc
    if not vector:
        raise MalformedResponseError(f"model {model} returned an empty embedding")
    reason = ""
    if any(not math.isfinite(value) for value in vector):
        reason = "non-finite"
    elif math.hypot(*vector) <= 1e-12:
        reason = "all-zero"
    if reason:
        _LOG.error("Local model %s returned a %s embedding vector; rejecting it", model, reason)
        raise InvalidEmbeddingError(
            f"local model {model} returned a {reason} embedding vector; "
            "the model runner is unhealthy"
        )
    return vector
