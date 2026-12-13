# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE home for the body of a VCO EMBED request — stdlib only.

v0.2.111 (P1, Ollama → llama.cpp): :func:`embed_request_body` now builds the
local model server's ``/v1/embeddings`` body by delegating to the one wire
home, :func:`vco_lib.local_model_server.llamacpp.embeddings_request_body`
(``{"model": <served name>, "input": ...}``). The window is no longer a
request option — it is the server preset's ``c`` (registry ``context``) — and
an over-long input is refused by the server, as ``truncate: false`` made
Ollama do. The module keeps its name and public functions because many
importers use them; the keep_alive helper below is the legacy Ollama-API CHAT
body's (``vco_lib.ollama_generate``, until P4 moves the chat client to
llama.cpp) — no llama-server route reads a keep-alive, and the idle policy is
the hub's. The functional health probe sends the embed path's own body too
(``vco_lib.local_model_server.health.probe_request``, P2): no Ollama-shaped
embed body remains.

Split out of ``vco_lib.embedding_providers.ollama`` in v0.2.103 (Windows field
run, finding F1). The code_embed container's Ollama backend must send the SAME
body as every other VCO caller (owner ruling 2026-10-08: one runner per model,
which needs identical load options), but the container ships WITHOUT vco_lib
by design (its build context is the service directory). A>B>C, option B
(shared config): install resolves the body here, on the host, and projects it
into the container's environment as :data:`CONTAINER_BODY_ENV_KEY`
(``vco_lib.compose_env.compose_substitution_env`` → ``infrastructure/.env`` →
``docker-compose.yml``); the service merges the prompt into that template and
REFUSES when the template is missing or names another model — never a
silently different ``num_ctx``.

This module must stay importable without third-party packages: compose_env
sits on install.py's bootstrap path, before the venv exists, and the provider
module (which imports ``requests``) re-exports everything below.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

#: The env key that carries the resolved body template into the code_embed
#: container. MUST MATCH ``claude_mcp_servers/code_embedding_service/server.py``
#: ``OLLAMA_BODY_ENV_KEY`` and the ``code_embed`` environment entry in
#: ``infrastructure/docker-compose.yml`` (a parity test pins all three).
CONTAINER_BODY_ENV_KEY = "CODE_EMBED_OLLAMA_BODY"

# v0.2.47 RL-7.5 (2026-06-04): default num_ctx we send to Ollama when the
# caller doesn't override. Used when the model isn't registered in
# MODEL_TOKEN_LIMITS (chunking.py). Conservative — matches the pre-v0.2.47
# default so unknown models still embed at 8k rather than the Ollama
# default of 4k (which silently truncates inputs > 4096 tokens).
_NUM_CTX_FALLBACK: int = 8192


def _num_ctx_for_model(model: str) -> int:
    """Resolve the ``num_ctx`` to send to Ollama for a given embedding model.

    Reads ``claude_mcp_servers.weaviate_mcp.chunking.MODEL_TOKEN_LIMITS``
    when importable (the canonical source of truth for "what num_ctx do
    we want for this model"), falling back to ``_NUM_CTX_FALLBACK``
    otherwise. The chunking module is the SoT because chunk sizes must
    match the context window we actually request — if they're out of
    sync, oversized chunks get silently truncated by Ollama at num_ctx
    and the embedding signal degrades.

    Soft-fail: the lookup is best-effort. Any import error or missing
    entry falls through to ``_NUM_CTX_FALLBACK`` (8192).
    """
    try:
        from claude_mcp_servers.weaviate_mcp.chunking import MODEL_TOKEN_LIMITS
    except Exception:
        return _NUM_CTX_FALLBACK
    val = MODEL_TOKEN_LIMITS.get(model)
    if val is None:
        # Partial match (e.g. caller passed "qwen3-embedding" while the dict
        # has both "qwen3-embedding" AND "qwen3-embedding:0.6b").
        for key, registered in MODEL_TOKEN_LIMITS.items():
            if key in model or model in key:
                val = registered
                break
    return int(val) if val is not None else _NUM_CTX_FALLBACK


# v0.2.77: every embed request carried a keep_alive so the model stayed
# resident between calls; v0.2.102 W4-E dropped it from 24h to 10m (one KG
# search had pinned 8.3 GB of VRAM for a day); v0.2.106 moved unloading to
# the hub. Since v0.2.111 (llama.cpp) no llama-server route reads a
# keep-alive: the embed body and the code-embed container's body carry none,
# and the one owner of unloading is vct-hub (the idle time from Preferences,
# the "Keep loaded" list, and the server's own timer off). What is left here
# is the value the legacy Ollama-API GENERATE body still sends
# (``vco_lib.ollama_generate``, until the chat client moves to llama.cpp):
# ``caller_keep_alive`` from ``ollama_model_lifetime.toml`` beside this
# module, bounded — the pre-v0.2.106 fail-safe. The env override that used to
# change it (``VCO_OLLAMA_KEEP_ALIVE``) is RETIRED, with no alias: to keep a
# model loaded for good, the Preferences "Keep loaded" list replaced it.
_LIFETIME_TABLE = Path(__file__).with_name("ollama_model_lifetime.toml")


def _caller_keep_alive_default() -> str:
    """``caller_keep_alive`` from the shared table — read once. The file
    ships beside this module, so a read or parse failure is a broken install
    and raises (loud), never a guessed default."""
    with _LIFETIME_TABLE.open("rb") as fh:
        value = tomllib.load(fh)["caller_keep_alive"]
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"{_LIFETIME_TABLE}: caller_keep_alive must be a duration string")
    return value.strip()


_KEEP_ALIVE_DEFAULT = _caller_keep_alive_default()


def _keep_alive() -> str:
    """The ``keep_alive`` the legacy Ollama-API GENERATE body carries:
    ``caller_keep_alive`` from the shared table. Nothing overrides it — the
    former ``VCO_OLLAMA_KEEP_ALIVE`` is retired (see the note above)."""
    return _KEEP_ALIVE_DEFAULT


def _with_keep_alive(body: dict[str, Any]) -> dict[str, Any]:
    """Return ``body`` with the shared ``keep_alive`` added.

    Mutates a copy, never the caller's dict.
    """
    out = dict(body)
    out["keep_alive"] = _keep_alive()
    return out


def embed_request_body(
    model: str,
    *,
    prompt: "str | None" = None,
    input: "str | list[str] | None" = None,  # noqa: A002 — the wire field
) -> dict[str, Any]:
    """ONE home for the body of a VCO EMBED request (v0.2.102 W4-E; v0.2.111).

    The local model server's ``/v1/embeddings`` body, built by the one wire
    helper (:func:`vco_lib.local_model_server.llamacpp.embeddings_request_body`):
    ``{"model": <registry served name>, "input": <str | [str]>}``. Every embed
    caller — the canonical adapter, the weaviate-MCP inline legs, the
    code_embed container (through :func:`container_body_template`), the
    migrate script — builds its request through THIS function or the adapter,
    so the shapes cannot drift apart.

    What the Ollama-era body carried moved to the server, once, per model:
    the window (``options.num_ctx`` → the preset's ``c``, registry
    ``context``), the refusal (``truncate: false`` → llama-server never
    truncates) and one copy per model (identical load options → one preset
    section per model). ``keep_alive``: none — the idle policy is the hub's
    (its explicit unload; the server's own timer is off).

    Exactly one of ``prompt`` (a single text — the pre-v0.2.111 legacy-endpoint
    keyword, still accepted) or ``input`` (str or batch) must be given.
    """
    if (prompt is None) == (input is None):
        raise ValueError("pass exactly one of prompt= or input=")
    from vco_lib.local_model_server.llamacpp import embeddings_request_body  # noqa: PLC0415

    if prompt is not None:
        return embeddings_request_body(model, prompt)
    if input is None:  # unreachable after the exactly-one check; narrows the type
        raise ValueError("pass exactly one of prompt= or input=")
    return embeddings_request_body(model, input)


def container_body_template(model: str) -> str:
    """The embed body for ``model`` WITHOUT its input, as compact JSON — the
    value of :data:`CONTAINER_BODY_ENV_KEY`.

    The template is that body plus ``"vco_model": <model>`` — VCO's id, which
    the wire's served name does not carry — so the service can refuse a
    template resolved for another model. The service checks and REMOVES
    ``vco_model``, adds ``"input": <text>`` and posts the result to
    ``/v1/embeddings``, so what it sends is exactly
    ``embed_request_body(model, input=<text>)``. Compact separators and no
    ``$`` / ``#`` / whitespace keep the value one literal token for every
    ``.env`` reader on the path (compose-go, python-dotenv,
    ``vco_lib.envfile``).

    The body carries no keep-alive, so nothing from the environment feeds
    the template."""
    # Strict: the served name comes from the registry that ships in this
    # checkout; an unreadable registry is a broken install — loud
    # (``load_registry`` raises), never a template with a guessed name.
    from vco_lib.local_model_server.registry import load_registry  # noqa: PLC0415

    load_registry()
    body = embed_request_body(model, input="")
    body.pop("input")
    body[CONTAINER_TEMPLATE_MODEL_KEY] = model
    return json.dumps(body, separators=(",", ":"), sort_keys=True)


#: The template key naming VCO's model id. MUST MATCH
#: ``claude_mcp_servers/code_embedding_service/server.py``
#: ``TEMPLATE_MODEL_KEY`` (pinned by tests/test_v02103_code_embed_ollama_body.py).
CONTAINER_TEMPLATE_MODEL_KEY = "vco_model"
