# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The kept name for VCO's local-model GENERATION request body (v0.2.102 W4-G;
v0.2.111 P4 moved it to llama.cpp).

Owner rule (2026-10-08): projects share ONE copy of each model. Under Ollama a
request whose LOAD-TIME options differed from the resident runner's loaded a
SECOND runner; W4-G made every ``/api/generate`` caller build one body here so
the window was identical across callers. v0.2.111 (P4) moved the local summary
client to upstream llama.cpp ``llama-server``: the body is now the registry's
``/v1/chat/completions`` body, built by the ONE chat home
(:func:`vco_lib.local_model_server.chat.chat_request_body`). The one-copy rule
holds a fortiori — the served window is the server preset's ``c`` (the registry
row's ``context``), one value per model that no request can diverge from, and
the sampling is the same registry row the preset renders.

This module keeps its public names because callers and tests import them:

* :func:`generate_request_body` — delegates to the chat home (signature kept:
  ``process_documents`` and the summary ladder reach it through
  ``summary_backends.call_ollama``).
* :data:`GENERATE_NUM_CTX_DEFAULT` — the shared generation window the registry's
  chat rows are pinned equal to (``tests/test_v02111_local_model_server.py``).
* :data:`LOAD_TIME_OPTIONS` — re-exported from the chat home (the load-time keys
  a caller may pass that are dropped, never sent on the wire).

The former machine-wide window override ``$VCO_OLLAMA_GENERATE_NUM_CTX`` is
RETIRED: llama-server has no per-request window, so the knob changed nothing
once the chat client moved. :func:`generate_num_ctx` returns the shared default
and says so once on stderr when the retired variable is set. No ``keep_alive``
is sent any more — no llama-server route reads one; the hub owns unloading.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Mapping, Optional

from vco_lib.local_model_server.chat import LOAD_TIME_OPTIONS as LOAD_TIME_OPTIONS
from vco_lib.local_model_server.chat import chat_request_body

#: The shared generation window. v0.2.103 (8c): ONE value is required (a
#: per-caller window loaded a second Ollama runner); it is the SMALLEST that
#: fits every generation prompt VCO sends — the largest is a single body
#: truncated at 4 000 characters (~1.3k tokens) + the system prompt + the
#: 1 024-token output budget ≈ 3k tokens, and 8 192 leaves 2× headroom. The one
#: prompt that does NOT fit — the code-summary batch envelope, up to 48 000
#: chars — is kept off the local tier BY CONSTRUCTION
#: (``summary_backends.call_llm(..., forbid=("ollama",))`` raises instead of
#: descending, and the caller splits to per-entity prompts that fit).
#: v0.2.111 (P4): this is the value the registry's chat rows' ``context`` (the
#: llama-server preset's ``c``) MUST MATCH — the served window is the preset's,
#: not a per-request option, so the constant is the parity anchor, not a field.
GENERATE_NUM_CTX_DEFAULT = 8192

#: The RETIRED machine-wide window override (kept named so the retirement note
#: and the tests can refer to it). It changed Ollama's ``num_ctx``; no
#: llama-server route reads a per-request window, so it changes no body now.
GENERATE_NUM_CTX_ENV = "VCO_OLLAMA_GENERATE_NUM_CTX"

_warned: set[str] = set()


def generate_num_ctx() -> int:
    """The one shared generation window the registry's chat rows match.

    v0.2.111 (P4): the served window is the llama-server preset's ``c`` (the
    registry row's ``context``), not a per-request option. The former override
    :data:`GENERATE_NUM_CTX_ENV` is retired — setting it changes no request, and
    this reader says so once on stderr (never half-applied).
    """
    raw = (os.environ.get(GENERATE_NUM_CTX_ENV) or "").strip()
    if raw:
        _note(f"{GENERATE_NUM_CTX_ENV} is retired: the served window is the registry "
              f"row's context (the llama-server preset's c), not a per-request option; "
              f"using {GENERATE_NUM_CTX_DEFAULT}")
    return GENERATE_NUM_CTX_DEFAULT


def _note(msg: str) -> None:
    if msg in _warned:
        return
    _warned.add(msg)
    print(f"[vco ollama-generate] {msg}", file=sys.stderr)


def generate_request_body(
    model: str,
    *,
    prompt: str,
    system: Optional[str] = None,
    options: Optional[Mapping[str, Any]] = None,
    think: Optional[bool] = None,
    stream: bool = False,
) -> dict[str, Any]:
    """The local model server's ``/v1/chat/completions`` body for *model*.

    Delegates to the ONE chat home
    (:func:`vco_lib.local_model_server.chat.chat_request_body`): the registry
    row supplies the served name, the sampling and the reasoning-off flag;
    ``options`` carries the caller's sampling overrides (load-time keys dropped,
    ``num_predict`` → ``max_tokens``); ``system`` only when given; ``think``
    explicitly forces the template's ``enable_thinking`` (None → the row
    decides). The signature is the pre-P4 one so every existing caller keeps
    working.
    """
    return chat_request_body(
        model, prompt=prompt, system=system, options=options,
        think=think, stream=stream,
    )
