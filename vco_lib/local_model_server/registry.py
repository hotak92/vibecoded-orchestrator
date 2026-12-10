# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Reader for ``model_registry.toml`` — the one table of locally served models.

Stdlib only: ``vco_lib.ollama_embed_body`` (and through it install's compose
writer, which runs before the venv exists) resolves request bodies from here.

The table maps VCO's model id (byte-identical to the Ollama-era tag, so every
stored vector, slot and per-collection record keeps its key) to how the local
model server serves it: the router's model name, the GGUF file and its sha256,
the served window, pooling and normalisation, and the machine tier. Later
phases build on the same rows — the server preset (P2), provisioning by
sha256 (P3), the chat body (P4) — so none of them keeps a second copy.

A malformed table is a broken install: :func:`load_registry` raises, it never
returns a partial table.
"""

from __future__ import annotations

import functools
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

__all__ = [
    "REGISTRY_PATH",
    "ModelSpec",
    "chat_models",
    "context_window",
    "embedding_models",
    "load_registry",
    "lookup",
    "model_id_for_served_name",
    "served_name",
    "unloadable_on_pinned_build",
]

#: The committed rule table, shipped beside this module.
REGISTRY_PATH = Path(__file__).with_name("model_registry.toml")

_ROLES = ("embed", "chat")
_POOLINGS = ("last", "mean", "cls")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ModelSpec:
    """One row of the registry (see the column notes in the TOML file)."""

    id: str
    role: str
    served_as: str
    file: str
    sha256: str
    size_bytes: int
    source: str
    context: int
    tier: str
    aliases: tuple[str, ...] = ()
    dim: Optional[int] = None
    slot: Optional[str] = None
    ubatch: Optional[int] = None
    batch: Optional[int] = None
    pooling: Optional[str] = None
    embd_normalize: Optional[int] = None
    reasoning: Optional[str] = None
    sampling: Mapping[str, float] = field(default_factory=dict)
    finalise: Optional[str] = None
    #: False when the pinned llama.cpp build is known NOT to load the file
    #: (measured): never reported present, and its load failure is a model
    #: problem, never a crashed server (see the column notes in the table).
    loads_on_pinned_build: bool = True

    @property
    def is_embedding(self) -> bool:
        return self.role == "embed"


def _fail(path: Path, why: str) -> RuntimeError:
    return RuntimeError(f"{path}: {why} — broken install (the table ships with VCO)")


def _int(row: Mapping[str, Any], key: str, path: Path, *, required: bool) -> Optional[int]:
    value = row.get(key)
    if value is None:
        if required:
            raise _fail(path, f"row {row.get('id')!r} has no {key}")
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _fail(path, f"row {row.get('id')!r}: {key} must be a positive integer")
    return value


def _str(row: Mapping[str, Any], key: str, path: Path, *, required: bool) -> Optional[str]:
    value = row.get(key)
    if value is None:
        if required:
            raise _fail(path, f"row {row.get('id')!r} has no {key}")
        return None
    if not isinstance(value, str) or not value.strip():
        raise _fail(path, f"row {row.get('id')!r}: {key} must be a non-empty string")
    return value


def _spec(row: Mapping[str, Any], path: Path) -> ModelSpec:
    model_id = _str(row, "id", path, required=True)
    role = _str(row, "role", path, required=True)
    if role not in _ROLES:
        raise _fail(path, f"row {model_id!r}: role must be one of {_ROLES}")
    sha = _str(row, "sha256", path, required=True)
    if not _SHA256.match(sha or ""):
        raise _fail(path, f"row {model_id!r}: sha256 must be 64 lowercase hex digits")
    embed = role == "embed"
    pooling = _str(row, "pooling", path, required=embed)
    if pooling is not None and pooling not in _POOLINGS:
        raise _fail(path, f"row {model_id!r}: pooling must be one of {_POOLINGS}")
    context = _int(row, "context", path, required=True)
    ubatch = _int(row, "ubatch", path, required=embed)
    batch = _int(row, "batch", path, required=embed)
    if embed and ubatch is not None and context is not None and ubatch < context:
        raise _fail(path, f"row {model_id!r}: an embedding ubatch below its context refuses inputs that fit the window")
    if batch is not None and ubatch is not None and batch < ubatch:
        raise _fail(path, f"row {model_id!r}: batch below ubatch — llama.cpp clamps ubatch to batch, "
                          "so the served window would silently shrink to the batch")
    aliases = row.get("aliases", [])
    if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
        raise _fail(path, f"row {model_id!r}: aliases must be a list of strings")
    sampling = row.get("sampling", {})
    if not isinstance(sampling, dict):
        raise _fail(path, f"row {model_id!r}: sampling must be a table")
    loads = row.get("loads_on_pinned_build", True)
    if not isinstance(loads, bool):
        raise _fail(path, f"row {model_id!r}: loads_on_pinned_build must be true or false")
    return ModelSpec(
        id=model_id or "",
        role=role or "",
        served_as=_str(row, "served_as", path, required=True) or "",
        file=_str(row, "file", path, required=True) or "",
        sha256=sha or "",
        size_bytes=_int(row, "size_bytes", path, required=True) or 0,
        source=_str(row, "source", path, required=True) or "",
        context=context or 0,
        tier=_str(row, "tier", path, required=True) or "",
        aliases=tuple(aliases),
        dim=_int(row, "dim", path, required=embed),
        slot=_str(row, "slot", path, required=embed),
        ubatch=ubatch,
        batch=batch,
        pooling=pooling,
        embd_normalize=_int(row, "embd_normalize", path, required=embed),
        reasoning=_str(row, "reasoning", path, required=False),
        sampling=dict(sampling),
        finalise=_str(row, "finalise", path, required=False),
        loads_on_pinned_build=loads,
    )


def parse_registry(data: Mapping[str, Any], path: Path = REGISTRY_PATH) -> tuple[ModelSpec, ...]:
    """Validate a parsed table and return its rows (raises on any defect)."""
    if data.get("schema") != 1:
        raise _fail(path, "unknown schema (expected schema = 1)")
    rows = data.get("model")
    if not isinstance(rows, list) or not rows:
        raise _fail(path, "no [[model]] rows")
    specs = tuple(_spec(row, path) for row in rows)
    names: dict[str, str] = {}
    served: dict[str, str] = {}
    for spec in specs:
        for name in (spec.id, *spec.aliases):
            if name in names:
                raise _fail(path, f"model name {name!r} is claimed by {names[name]!r} and {spec.id!r}")
            names[name] = spec.id
        if spec.served_as in served:
            raise _fail(path, f"served_as {spec.served_as!r} is used by {served[spec.served_as]!r} and {spec.id!r}")
        served[spec.served_as] = spec.id
    return specs


@functools.lru_cache(maxsize=1)
def load_registry() -> tuple[ModelSpec, ...]:
    """The shipped registry, parsed once per process."""
    try:
        with REGISTRY_PATH.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise _fail(REGISTRY_PATH, f"unreadable ({exc})") from exc
    return parse_registry(data)


def lookup(model_id: str) -> Optional[ModelSpec]:
    """The row whose id or alias is exactly ``model_id`` (None when unregistered).

    Exact match only: a model VCO does not ship (a user's own embedder) is not
    guessed onto a registered row by substring."""
    for spec in load_registry():
        if model_id == spec.id or model_id in spec.aliases:
            return spec
    return None


def served_name(model_id: str) -> str:
    """The router model name for ``model_id`` — the registry's ``served_as``,
    or ``model_id`` unchanged for a model the registry does not list."""
    spec = lookup(model_id)
    return spec.served_as if spec is not None else model_id


def model_id_for_served_name(name: str) -> str:
    """Reverse of :func:`served_name` (a name the registry does not list is
    returned unchanged)."""
    for spec in load_registry():
        if spec.served_as == name:
            return spec.id
    return name


def unloadable_on_pinned_build(model_id: str) -> bool:
    """Whether VCO's table marks ``model_id`` (an id, alias or served name)
    as a file the pinned llama.cpp build cannot load."""
    spec = lookup(model_id) or lookup(model_id_for_served_name(model_id))
    return spec is not None and not spec.loads_on_pinned_build


def context_window(model_id: str) -> Optional[int]:
    """The served window for ``model_id`` (None when unregistered)."""
    spec = lookup(model_id)
    return spec.context if spec is not None else None


def embedding_models() -> tuple[ModelSpec, ...]:
    return tuple(s for s in load_registry() if s.role == "embed")


def chat_models() -> tuple[ModelSpec, ...]:
    return tuple(s for s in load_registry() if s.role == "chat")
