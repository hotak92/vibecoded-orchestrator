# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Input-coverage reporting for local-model embeds from the server's token count.

SCOPE (corrected v0.2.92 round-3): this module can prove an input was seen
WHOLE (count < window). It cannot prove the opposite — a count EQUAL to the
window means the window was filled, which an exact fit and a truncation
produce identically. The server never truncates (llama-server refuses an
over-long input, as Ollama's ``truncate: false`` did), so truncation is known
from the REFUSAL and from whether the caller bounded the text itself — not
from this number.

v0.2.111: the count is ``usage.prompt_tokens`` of the ``/v1/embeddings``
response — the TRUE number of tokens the server embedded (identical to
Ollama's ``prompt_eval_count`` on the same text, measured in the llama.cpp
bench). The adapter returns it structurally
(:meth:`OllamaAdapter.embed_with_usage`), so the response-observing session
proxy the Ollama era needed is gone: the count travels with THIS call's
result, which is thread-safe by construction.

A batch reports one aggregate count, so per-item verdicts come only from
single-item embeds; the char-ratio budget in ``vco_lib.embedding_service``
remains the ESTIMATE elsewhere.
"""

from __future__ import annotations

from vco_lib.embedding_providers.local_models import OllamaAdapter, _num_ctx_for_model

__all__ = ["TruncationAwareOllamaAdapter"]


class TruncationAwareOllamaAdapter(OllamaAdapter):
    """``OllamaAdapter`` that can report EXACT input coverage per embed.

    The inherited ``embed`` / ``embed_batch`` / health / discovery methods are
    used VERBATIM. The one addition is :meth:`embed_with_truncation`, which
    runs the inherited single-item embed and compares the token count the
    server reported for THAT call with the window.
    """

    def embed_with_truncation(
        self,
        model: str,
        text: str,
        num_ctx: int | None = None,
    ) -> "tuple[list[float], bool | None]":
        """Embed one text and report whether the server SAW the whole input.

        Returns ``(vector, truncated)`` where ``truncated`` is:

          * ``False`` — EXACT: the token count came back BELOW the window, so
            the server demonstrably embedded the whole input.
          * ``None`` when the count reaches the window — the window was
            filled: an exact fit and a truncation are indistinguishable from
            this number, so it is deliberately not ``True``.
          * ``None`` — no usable count was reported. The caller falls back to
            its char-ratio estimate.

        ``num_ctx=None`` resolves the window from the same table the client
        bound uses (``chunking.MODEL_TOKEN_LIMITS``, pinned equal to the served
        window), so the comparison is against the window actually served.

        Raises exactly what the inherited ``embed`` raises.
        """
        window = num_ctx if num_ctx is not None else _num_ctx_for_model(model)
        self._check_window(model, num_ctx)
        vector, count = self.embed_with_usage(model, text)
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            return vector, None
        if count is None:
            return vector, None
        if count < window:
            return vector, False
        return vector, None
