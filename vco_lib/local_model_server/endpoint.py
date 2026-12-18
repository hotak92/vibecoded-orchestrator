# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE Python reader of the local model server's URL from the projected
transport env (v0.2.111 P7 lane D).

Every Python client that reaches the local model server through the env a
project process carries (``.claude/settings*.json`` ``env``, ``.claude/env``,
``~/.claude.json`` MCP env, install.py's pinned process env) calls
:func:`base_url`. Resolution order — first non-empty value wins, whitespace
counts as unset:

1. ``LOCAL_MODELS_URL`` — the name the projection writes since v0.2.111;
2. ``OLLAMA_URL`` — the pre-v0.2.111 name, read for ONE release so a project
   whose files still carry only the old key keeps reaching the server until
   its next projection writes the new one. v0.2.112 deletes this fallback;
3. :data:`DEFAULT_URL` — VCO's own server on its canonical host port.

The same order is implemented by the code_embed container's server
(``claude_mcp_servers/code_embedding_service/server.py``, which cannot import
``vco_lib``); ``tests/test_v02111_local_models_env.py`` pins the two against
one case table.

Stdlib only: install's bootstrap imports this package before the venv exists.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

__all__ = [
    "DEFAULT_PORT",
    "DEFAULT_URL",
    "ENV_URL",
    "ENV_PORT",
    "LEGACY_ENV_URL",
    "base_url",
    "stated_url",
]

#: The projected transport names (``vco_lib.service_endpoints.transport_env``).
ENV_URL = "LOCAL_MODELS_URL"
ENV_PORT = "LOCAL_MODELS_PORT"
#: Read-only fallback for values written before v0.2.111. Deleted in v0.2.112.
LEGACY_ENV_URL = "OLLAMA_URL"
#: MUST MATCH ``vco_lib.service_endpoints.DEFAULT_PORTS["local_models"]``.
DEFAULT_PORT = 11435
DEFAULT_URL = f"http://localhost:{DEFAULT_PORT}"


def stated_url(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The URL the env STATES — ``LOCAL_MODELS_URL``, else ``OLLAMA_URL``
    (one-release fallback, removed in v0.2.112) — or ``None`` when neither is
    set. For the one caller that consults a config file between the env and
    the compiled default (``templates/scripts/query_code_graph.py``)."""
    env = os.environ if environ is None else environ
    for name in (ENV_URL, LEGACY_ENV_URL):
        value = (env.get(name) or "").strip()
        if value:
            return value
    return None


def base_url(environ: Optional[Mapping[str, str]] = None) -> str:
    """The local model server's base URL from *environ* (default
    ``os.environ``): ``LOCAL_MODELS_URL``, else ``OLLAMA_URL`` (one-release
    fallback, removed in v0.2.112), else :data:`DEFAULT_URL`."""
    return stated_url(environ) or DEFAULT_URL
