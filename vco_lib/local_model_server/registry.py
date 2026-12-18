# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Reader for ``model_registry.toml`` — the one table of locally served models.

Stdlib only: ``vco_lib.local_models_embed_body`` (and through it install's compose
writer, which runs before the venv exists) resolves request bodies from here.

The table maps VCO's model id (byte-identical to the Ollama-era tag, so every
stored vector, slot and per-collection record keeps its key) to how the local
model server serves it: the router's model name, the GGUF file and the ordered
sources it is obtained from (each with its own sha256 and size), the served
window, pooling and normalisation, and the machine tier. Later phases build on
the same rows — the server preset (P2), provisioning by sha256 (P3), the chat
body (P4) — so none of them keeps a second copy.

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
    "Candidate",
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
#: The keys of one ``sources`` entry — all required, nothing else allowed.
_CANDIDATE_KEYS = frozenset({"location", "sha256", "size_bytes"})
#: Row-level columns of the one-source table shape: each candidate in
#: ``sources`` carries them now, so a row still spelling them is refused
#: rather than silently ignored.
_RETIRED_COLUMNS = ("source", "sha256", "size_bytes")


@dataclass(frozen=True)
class Candidate:
    """One source of a row's file and the bytes it must deliver.

    ``location`` is ``"ollama-blob:<tag>"`` or ``"hf:<repo>/<file>"``
    (validated by :func:`vco_lib.local_model_server.provision_plan.parse_source`);
    ``sha256`` / ``size_bytes`` are what the file obtained from it must be."""

    location: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class ModelSpec:
    """One row of the registry (see the column notes in the TOML file)."""

    id: str
    role: str
    served_as: str
    file: str
    #: Where the file can be obtained, first to last: the first candidate
    #: whose bytes verify is placed. Never empty; every candidate is this
    #: row's model (the reader refuses one shared with another row).
    sources: tuple[Candidate, ...]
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

    @property
    def size_bytes(self) -> int:
        """The model file's size as shown to the user (memory and disk
        estimates): its first source's. A row's sources are one model, so
        their sizes differ by a few bytes at most. Placement never uses this —
        each candidate is verified against its own size."""
        return self.sources[0].size_bytes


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


def _candidate(entry: Any, model_id: Optional[str], n: int, path: Path) -> Candidate:
    where = f"row {model_id!r}: sources[{n}]"
    if not isinstance(entry, dict) or set(entry) != _CANDIDATE_KEYS:
        raise _fail(path, f"{where} must be a table of exactly {sorted(_CANDIDATE_KEYS)}")
    location, sha, size = entry["location"], entry["sha256"], entry["size_bytes"]
    if not isinstance(location, str) or not location.strip():
        raise _fail(path, f"{where}: location must be a non-empty string")
    if not isinstance(sha, str) or not _SHA256.match(sha):
        raise _fail(path, f"{where}: sha256 must be 64 lowercase hex digits")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise _fail(path, f"{where}: size_bytes must be a positive integer")
    return Candidate(location=location, sha256=sha, size_bytes=size)


def _sources(row: Mapping[str, Any], path: Path) -> tuple[Candidate, ...]:
    model_id = row.get("id")
    stale = [key for key in _RETIRED_COLUMNS if key in row]
    if stale:
        raise _fail(path, f"row {model_id!r} has {', '.join(stale)} at row level — each entry of "
                          "`sources` carries its own location, sha256 and size_bytes")
    raw = row.get("sources")
    if not isinstance(raw, list) or not raw:
        raise _fail(path, f"row {model_id!r}: sources must be a non-empty list of "
                          "{ location, sha256, size_bytes } tables")
    candidates = tuple(_candidate(entry, model_id, n, path) for n, entry in enumerate(raw))
    locations = [c.location for c in candidates]
    if len(set(locations)) != len(locations):
        raise _fail(path, f"row {model_id!r}: sources names one location twice")
    return candidates


def _spec(row: Mapping[str, Any], path: Path) -> ModelSpec:
    model_id = _str(row, "id", path, required=True)
    role = _str(row, "role", path, required=True)
    if role not in _ROLES:
        raise _fail(path, f"row {model_id!r}: role must be one of {_ROLES}")
    sources = _sources(row, path)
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
        sources=sources,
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
    # A row's candidates are that row's model, never another's: a location or
    # a digest one row pins may not be a candidate of a second row (it would
    # place the other model's bytes under this row's name).
    pinned: dict[str, str] = {}
    for spec in specs:
        for name in (spec.id, *spec.aliases):
            if name in names:
                raise _fail(path, f"model name {name!r} is claimed by {names[name]!r} and {spec.id!r}")
            names[name] = spec.id
        if spec.served_as in served:
            raise _fail(path, f"served_as {spec.served_as!r} is used by {served[spec.served_as]!r} and {spec.id!r}")
        served[spec.served_as] = spec.id
        for candidate in spec.sources:
            for pin in (candidate.location, candidate.sha256):
                owner = pinned.setdefault(pin, spec.id)
                if owner != spec.id:
                    raise _fail(path, f"source {pin!r} is a candidate of {owner!r} and of {spec.id!r} — "
                                      "a row's sources must all be that row's model")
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
