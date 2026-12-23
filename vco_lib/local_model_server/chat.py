# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE home for VCO's local-model CHAT wire (v0.2.111, P4 of the
Ollama → llama.cpp migration).

Every no-thinking generation job — KG summaries, node formats, document
summaries, code summaries — posts the local model server's
``/v1/chat/completions`` through :func:`generate`, and every request body is
built by :func:`chat_request_body` from the SAME registry row the server
preset renders (``model_registry.toml`` → ``preset.py``). One model, one
window, one sampling, server and client agreeing:

* **Window** — the served window is the preset's ``c`` (the registry row's
  ``context``). llama-server has NO per-request window: an over-long prompt is
  refused by the server, never silently truncated. A caller's load-time
  options (``num_ctx`` and friends) are therefore DROPPED here (with one
  stderr note), exactly as the Ollama-era builder dropped them to keep one
  resident copy — the window now lives in the registry, not the request.
* **Sampling** — the registry row's ``sampling`` (temperature / top_k / top_p
  / presence_penalty) is applied verbatim; it is the same table the preset
  renders, so the request never diverges from the server's own default. A
  caller's sampling options override it; ``num_predict`` becomes the wire's
  ``max_tokens`` (the output budget is the caller's, not the model's).
* **Reasoning OFF** (owner ruling 2026-12-10, binding) — Qwen3.5 is a thinking
  model: upstream llama.cpp puts the answer in ``reasoning_content`` and
  leaves ``content`` EMPTY unless thinking is disabled. For every no-thinking
  job it must be off in BOTH places: the preset section (``reasoning = off``,
  rendered by ``preset.py``) AND the request's
  ``chat_template_kwargs: {"enable_thinking": false}`` (here, whenever the row
  says ``reasoning = "off"``). :func:`parse_chat_response` is the guard: a
  response with empty ``content`` but non-empty ``reasoning_content`` raises
  :class:`~vco_lib.local_model_server.provider.ReasoningOnlyResponseError`
  naming the model — never a silent blank summary.
* **Structured output** — a caller that wants JSON passes
  ``response_format={"type": "json_object"}`` (or a ``json_schema``); it is
  sent verbatim (llama-server's OpenAI-compatible structured-output field,
  verified on build b13119, P0 spike §4).

The pure wire helpers (:func:`chat_url`, :func:`chat_request_body`,
:func:`parse_chat_response`) are stdlib-only. :func:`generate` adds the
stdlib ``urllib`` transport (the summary ladder's transport), reusing the
embedding path's structured errors (:func:`.llamacpp.http_error`,
:class:`.provider.LocalModelUnreachable`) so a caller decides on structure —
an HTTP status, an unreachable server, a reasoning-only reply — never on a
backend's wording. No ``keep_alive`` is sent: no llama-server route reads one;
the hub owns unloading (the server's own idle timer is off).
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import urllib.error
import urllib.request
from typing import Any, Mapping, Optional

from vco_lib.local_model_server.llamacpp import http_error
from vco_lib.local_model_server.provider import (
    LocalModelUnreachable,
    MalformedResponseError,
    ReasoningOnlyResponseError,
)
from vco_lib.local_model_server.registry import lookup, served_name

__all__ = [
    "CHAT_PATH",
    "LOAD_TIME_OPTIONS",
    "chat_request_body",
    "chat_url",
    "generate",
    "parse_chat_response",
]

CHAT_PATH = "/v1/chat/completions"

#: Ollama-era options that are part of a runner's LOAD identity. Under
#: llama-server the window is the preset's ``c`` (the registry row's
#: ``context``), so none of these is a per-request field: a caller passing one
#: has it dropped (with a note) rather than silently ignored on the wire.
#: Re-exported by ``vco_lib.ollama_generate`` for its existing importers.
LOAD_TIME_OPTIONS = frozenset(
    {"num_ctx", "num_batch", "num_gpu", "main_gpu", "use_mmap", "num_thread"}
)

#: Caller (Ollama-name) options → the chat wire's field names. Everything not
#: listed passes through unchanged (llama-server accepts the OpenAI sampling
#: fields and its own extensions such as ``repeat_penalty``).
_OPTION_WIRE = {"num_predict": "max_tokens"}

_warned: set[str] = set()


def _note(msg: str) -> None:
    if msg in _warned:
        return
    _warned.add(msg)
    print(f"[vco local-chat] {msg}", file=sys.stderr)


def chat_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}{CHAT_PATH}"


def chat_request_body(
    model: str,
    *,
    prompt: str,
    system: Optional[str] = None,
    options: Optional[Mapping[str, Any]] = None,
    response_format: Optional[Mapping[str, Any]] = None,
    think: Optional[bool] = None,
    stream: bool = False,
) -> dict[str, Any]:
    """The ``/v1/chat/completions`` body for VCO model ``model`` (one home).

    ``model`` is VCO's id; the wire carries the registry's served name. The
    registry row supplies the sampling and the reasoning-off flag; ``options``
    carries the caller's overrides (load-time keys dropped, ``num_predict`` →
    ``max_tokens``). ``think`` explicitly forces the template's
    ``enable_thinking`` (None → the registry row decides); ``response_format``
    is sent verbatim for a JSON-asking caller.
    """
    spec = lookup(model)
    messages: list[dict[str, str]] = []
    if system is not None:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    body: dict[str, Any] = {
        "model": served_name(model),
        "messages": messages,
        "stream": bool(stream),
    }
    # The row's sampling — the SAME table the server preset renders.
    if spec is not None:
        for key, value in spec.sampling.items():
            body[key] = value
    # Caller overrides; load-time keys never reach the wire (window = preset c).
    for key, value in dict(options or {}).items():
        if key in LOAD_TIME_OPTIONS:
            _note(
                f"dropping caller option {key}={value!r} for {model}: the served "
                "window is the registry row's context (the llama-server preset's "
                "c), not a per-request option"
            )
            continue
        body[_OPTION_WIRE.get(key, key)] = value
    # Reasoning OFF for no-thinking jobs — the per-request half of the owner
    # ruling (the preset section is the server half). An explicit `think`
    # wins; otherwise the registry row's `reasoning = "off"` decides.
    enable_thinking: Optional[bool] = None
    if think is not None:
        enable_thinking = bool(think)
    elif spec is not None and spec.reasoning == "off":
        enable_thinking = False
    if enable_thinking is not None:
        body["chat_template_kwargs"] = {"enable_thinking": enable_thinking}
    if response_format is not None:
        body["response_format"] = dict(response_format)
    return body


def parse_chat_response(payload: Any, *, model: str) -> str:
    """The answer text from a ``/v1/chat/completions`` 200 body.

    The reasoning-only guard (owner ruling 2026-12-10): empty ``content`` with
    non-empty ``reasoning_content`` means thinking mode leaked into a
    no-thinking job — a LOUD error naming the model, never a blank summary.
    """
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise MalformedResponseError(
            f"llama-server {CHAT_PATH} returned no choices for model {model}: {payload!r:.500}"
        )
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise MalformedResponseError(
            f"llama-server {CHAT_PATH} returned a malformed message for model {model}: {payload!r:.500}"
        )
    content = message.get("content")
    reasoning = message.get("reasoning_content")
    content_str = content if isinstance(content, str) else ""
    reasoning_str = reasoning if isinstance(reasoning, str) else ""
    if not content_str.strip() and reasoning_str.strip():
        raise ReasoningOnlyResponseError(
            f"local model {model} put its answer in reasoning_content and left content empty "
            f"({len(reasoning_str)} chars of reasoning) — thinking mode is ON for a no-thinking "
            "job. Disable it in BOTH the models.ini preset (reasoning = off) and the request's "
            "chat_template_kwargs (enable_thinking: false); never cache a blank summary."
        )
    return content_str.strip()


def generate(
    base_url: str,
    prompt: str,
    *,
    model: str,
    system: Optional[str] = None,
    options: Optional[Mapping[str, Any]] = None,
    response_format: Optional[Mapping[str, Any]] = None,
    think: Optional[bool] = None,
    timeout: float = 180.0,
) -> str:
    """Post one no-thinking chat request to the local model server; return text.

    Raises the provider layer's structured errors: a non-2xx answer is
    :class:`.provider.LocalModelHTTPError` (404 included, so the summary ladder
    can report ``local_client_unsupported``), no HTTP answer is
    :class:`.provider.LocalModelUnreachable`, a reasoning-only reply is
    :class:`.provider.ReasoningOnlyResponseError`, and a 200 whose body is
    cut short or is not JSON is :class:`.provider.MalformedResponseError`.
    """
    body = chat_request_body(
        model, prompt=prompt, system=system, options=options,
        response_format=response_format, think=think,
    )
    from vco_lib.local_model_server.api_key import auth_headers_for
    from vco_lib.service_probe_http import open_no_redirect

    url = chat_url(base_url)
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        # v0.2.111 NETX: the server's key (a missing key raises, never an
        # unauthenticated request).
        headers={"Content-Type": "application/json", **auth_headers_for(url)},
        method="POST",
    )
    try:
        with open_no_redirect(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 — the body is best-effort context only
            text = ""
        raise http_error(exc.code, text, model=model, path=CHAT_PATH) from exc
    except urllib.error.URLError as exc:
        raise LocalModelUnreachable(
            f"llama-server {CHAT_PATH} network error: {exc.reason}",
            timed_out=isinstance(exc.reason, (socket.timeout, TimeoutError)),
        ) from exc
    except (OSError, TimeoutError) as exc:
        raise LocalModelUnreachable(
            f"llama-server {CHAT_PATH} network error: {exc}",
            timed_out=isinstance(exc, (socket.timeout, TimeoutError)),
        ) from exc
    except http.client.HTTPException as exc:
        # After the OSError clause on purpose: RemoteDisconnected (no answer
        # at all) is an OSError too and stays "unreachable". What is left is
        # an answer that broke off — IncompleteRead, a 200 short of its
        # Content-Length.
        raise MalformedResponseError(
            f"llama-server {CHAT_PATH} returned an incomplete body for model {model}: {exc!r:.200}"
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError as exc:  # UnicodeDecodeError is a ValueError too
        raise MalformedResponseError(
            f"llama-server {CHAT_PATH} returned a 200 that is not JSON for model {model}: {raw[:200]!r}"
        ) from exc
    return parse_chat_response(payload, model=model)
