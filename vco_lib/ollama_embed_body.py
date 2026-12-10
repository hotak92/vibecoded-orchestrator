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
importers use them; the keep_alive helpers below are the CHAT body's
(``vco_lib.ollama_generate``, P4) and the idle-unload policy's (P5), and
:func:`ollama_wire_embed_body` is the Ollama-shaped body the Ollama health
probe still sends until P6 ports it.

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
import os
import re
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


# v0.2.77 Part 9 task 6: every embed request carries a keep_alive so the
# model stays resident between calls (Ollama's own default is ~5 min, and a
# reload costs ~1.9 s). v0.2.102 W4-E dropped the value from 24h to 10m
# (owner ruling 2026-10-08: one KG search had pinned 8.3 GB of VRAM for a day).
#
# v0.2.106 (owner ruling 2026-11-11, "the hub manages unloading"): the
# callers no longer own the timer. vct-hub unloads a model once no VCO request
# has used it for the idle time set in Preferences (10 min when unset — the
# pre-v0.2.106 behaviour). What the callers send is the FAIL-SAFE: one
# bounded value, longer than any idle time the hub accepts, so Ollama never
# unloads first while the hub runs and a model still unloads on its own when
# the hub is down. The numbers live in ``ollama_model_lifetime.toml`` beside
# this module, which the hub embeds too (A>B>C option B), so the hub can tell
# a VCO-loaded model (unloaded by the hub) from one somebody pinned
# differently (left to Ollama's own timer).
#
# ``VCO_OLLAMA_KEEP_ALIVE`` stays the explicit override and wins over the hub:
# any value Ollama accepts ("30m", "2h", "-1" = never evict, "0" = unload
# after each request); a model whose expiry does not match the shared value is
# left alone by the hub. An EMPTY value sends no keep_alive at all (Ollama's
# server-side OLLAMA_KEEP_ALIVE applies — 10m in the shipped compose files).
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

_BARE_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)$")


def _keep_alive(environ: "Any" = None) -> "str | int | float | None":
    """Resolve the keep_alive value to attach to Ollama requests.

    Returns the value to send, or ``None`` to send no keep_alive field
    (explicit opt-out via an empty ``VCO_OLLAMA_KEEP_ALIVE``). ``environ``
    defaults to this process's environment.

    A bare number (``"-1"``, ``"0"``, ``"3600"``) is sent as a JSON NUMBER:
    Ollama reads a number as seconds (negative = never evict) but parses a
    STRING as a Go duration, which needs a unit — so the documented
    ``VCO_OLLAMA_KEEP_ALIVE=-1`` must not go out as the string ``"-1"``.
    """
    val = (os.environ if environ is None else environ).get("VCO_OLLAMA_KEEP_ALIVE")
    if val is None:
        return _KEEP_ALIVE_DEFAULT
    val = val.strip()
    if val == "":
        # Explicit opt-out: caller wants Ollama's own default behaviour.
        return None
    if _BARE_NUMBER.match(val):
        number = float(val)
        return int(number) if number.is_integer() else number
    return val


def _with_keep_alive(body: dict[str, Any]) -> dict[str, Any]:
    """Return ``body`` with ``keep_alive`` added when one is configured.

    Mutates a copy, never the caller's dict. Adding the key is a no-op when
    the user opted out (``_keep_alive()`` returns ``None``).
    """
    ka = _keep_alive()
    if ka is None:
        return body
    out = dict(body)
    out["keep_alive"] = ka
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
    section per model). ``keep_alive`` is the idle-unload policy's (P5:
    the server's ``sleep-idle-seconds`` + the hub's explicit unload).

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


def ollama_wire_embed_body(model: str, *, input: str) -> dict[str, Any]:  # noqa: A002
    """The OLLAMA ``/api/embed`` body — used ONLY by the Ollama functional
    health probe (``vco_lib.ollama_pull.ollama_embed_verdict``) until P6 of
    the llama.cpp migration ports that probe to the local model server and
    deletes this function. No embed caller may use it: the embedding path
    speaks ``/v1/embeddings`` (:func:`embed_request_body`)."""
    return _with_keep_alive({
        "model": model,
        "options": {"num_ctx": _num_ctx_for_model(model)},
        "truncate": False,
        "input": input,
    })

#: The ``infrastructure/.env`` key that PERSISTS the container's keep_alive
#: knob (review V02103-FINAL4 L3, coordinator ruling 2026-10-16): install
#: writes the resolved ``VCO_OLLAMA_KEEP_ALIVE`` here when its environment sets
#: it, and a later install whose environment does not set it reuses this value
#: (:func:`vco_lib.compose_env.container_keep_alive_environ`).
#: v0.2.111: the ``/v1/embeddings`` body carries no keep_alive (the server's
#: idle policy replaces it), so this value no longer reaches the container's
#: body; P5 of the llama.cpp migration (idle unload) ports the knob to the
#: server's ``sleep-idle-seconds`` and decides this key's future.
CONTAINER_KEEP_ALIVE_ENV_KEY = "CODE_EMBED_OLLAMA_KEEP_ALIVE"


def container_body_template(model: str, *, environ: "Any" = None) -> str:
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

    ``environ`` is accepted for compose_env's call shape; it fed the Ollama
    body's keep_alive, which the ``/v1/embeddings`` body no longer has (see
    :data:`CONTAINER_KEEP_ALIVE_ENV_KEY` — P5 owns the idle policy)."""
    del environ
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
