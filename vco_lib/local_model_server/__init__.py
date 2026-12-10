# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""VCO's local model server — the ONE home for local model serving (v0.2.111).

VCO serves its local models (embeddings now; chat, idle unload and health in
later phases) through upstream llama.cpp ``llama-server`` in router mode.

* :mod:`.provider` — the provider protocol, result types and the structured
  error tree every backend raises.
* :mod:`.registry` — the reader for ``model_registry.toml``, the one table of
  served models (VCO id ↔ served name ↔ GGUF file/sha256 ↔ role ↔ slot ↔ dim
  ↔ window ↔ pooling/normalise ↔ tier).
* :mod:`.llamacpp` — the llama-server backend and its wire helpers.

Importing the package needs no third-party module (install's bootstrap path
builds request bodies from it before the venv exists); only
:meth:`.llamacpp.LlamaServerBackend.embed` and its probes import ``requests``.
"""

from vco_lib.local_model_server.llamacpp import LlamaServerBackend
from vco_lib.local_model_server.provider import (
    EmbeddingProvider,
    EmbedResult,
    InvalidEmbeddingError,
    LocalModelError,
    LocalModelHTTPError,
    LocalModelUnreachable,
    MalformedResponseError,
    ServedModel,
    validated_embedding,
)
from vco_lib.local_model_server.registry import (
    ModelSpec,
    context_window,
    lookup,
    served_name,
)

__all__ = [
    "EmbedResult",
    "EmbeddingProvider",
    "InvalidEmbeddingError",
    "LlamaServerBackend",
    "LocalModelError",
    "LocalModelHTTPError",
    "LocalModelUnreachable",
    "MalformedResponseError",
    "ModelSpec",
    "ServedModel",
    "context_window",
    "lookup",
    "served_name",
    "validated_embedding",
]
