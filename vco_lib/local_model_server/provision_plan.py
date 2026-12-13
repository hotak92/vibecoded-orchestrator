# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The PLANNING half of model provisioning (v0.2.111, P3 of the llama.cpp
migration) — it looks, it never writes.

:mod:`vco_lib.local_model_server.provision` places a registry row's GGUF in
VCO's model directory; this module decides, per row, WHAT that will be. The
split is the one the design asks for: everything here only reads (the file at
the target, the Ollama store's manifest and blob sizes) and opens no network
connection, so a dry run is this module alone and touches nothing.

One row of ``model_registry.toml`` has a ``source`` of one of two kinds:

* ``ollama-blob:<ollama tag>`` — the exact file is already an Ollama blob.
  :func:`resolve_blob` reads the tag's manifest
  (``<store>/manifests/registry.ollama.ai/<namespace>/<name>/<tag>``), takes
  its ONE layer of type ``application/vnd.ollama.image.model`` and accepts the
  blob only when that layer's digest IS the row's ``sha256`` and its size is
  the row's ``size_bytes``. A different digest means the store holds other
  bytes than VCO pins: the blob is not used and nothing is downloaded in its
  place. The store is read, never written.
* ``hf:<repo>/<file>`` — the file is downloaded from huggingface.co and kept
  only when its sha256 and size are the row's.

Anything else, and a row whose ``file`` is not a plain file name, is a broken
install: :func:`parse_source` raises. Nothing is guessed and nothing falls
back to another source.

:func:`plan` turns rows into :class:`PlanStep` objects; the acting half
carries them out. Stdlib only (install may run it before the venv exists).
"""

from __future__ import annotations

import json
import re
import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from vco_lib.hashing import sha256_file
from vco_lib.local_model_server.registry import ModelSpec

__all__ = [
    "ACTION_DOWNLOAD",
    "ACTION_FAIL",
    "ACTION_LINK_OR_COPY",
    "ACTION_PRESENT",
    "MODEL_LAYER_TYPE",
    "OLLAMA_REGISTRY_HOST",
    "PlanStep",
    "ProvisionError",
    "Source",
    "blob_path",
    "inspect_target",
    "manifest_path",
    "parse_source",
    "plan",
    "resolve_blob",
]

#: The target already holds the pinned bytes: nothing to do.
ACTION_PRESENT = "present"
#: Link the Ollama blob into the model directory (copy when the filesystem
#: refuses the link) — the acting half decides which.
ACTION_LINK_OR_COPY = "link_or_copy"
ACTION_DOWNLOAD = "download"
#: Nothing will be done; ``PlanStep.reason`` says why.
ACTION_FAIL = "fail"

#: The manifest layer type of an Ollama model's weights file.
MODEL_LAYER_TYPE = "application/vnd.ollama.image.model"
#: The registry host whose manifests sit under ``<store>/manifests/``.
OLLAMA_REGISTRY_HOST = "registry.ollama.ai"

#: A path segment of a tag, a repo or a file name: starts with a letter or a
#: digit and carries no separator, so ``..`` and a path can never be spelled.
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_CHUNK = 4 * 1024 * 1024


class ProvisionError(RuntimeError):
    """A row cannot be provisioned. The message names the row."""


@dataclass(frozen=True)
class Source:
    """A registry ``source`` after :func:`parse_source` (``kind`` is
    ``"ollama-blob"`` or ``"hf"``)."""

    kind: str
    namespace: str = ""
    name: str = ""
    tag: str = ""
    repo: str = ""
    file: str = ""

    @property
    def ollama_tag(self) -> str:
        """``<namespace>/<name>:<tag>`` — the tag as the manifest tree spells it."""
        return f"{self.namespace}/{self.name}:{self.tag}"

    def __str__(self) -> str:
        if self.kind == "ollama-blob":
            return f"ollama-blob:{self.ollama_tag}"
        return f"hf:{self.repo}/{self.file}"


@dataclass(frozen=True)
class PlanStep:
    """What will be done for one registry row (see the ``ACTION_*`` constants)."""

    model_id: str
    role: str
    target: Path
    action: str
    sha256: str = ""
    size_bytes: int = 0
    source: Optional[Source] = None
    #: The Ollama blob to link (``ollama-blob`` rows that will be placed).
    blob: Optional[Path] = None
    #: True when a file with the WRONG digest sits at ``target`` and will be
    #: replaced — only ever with an explicit ``replace``.
    replaces: bool = False
    #: Why ``action`` is :data:`ACTION_FAIL`.
    reason: str = ""


def _broken(spec: ModelSpec, why: str) -> ProvisionError:
    return ProvisionError(f"model {spec.id!r}: {why} — broken install (the table ships with VCO)")


def parse_source(source: str, spec: ModelSpec) -> Source:
    """The row's ``source``, validated (raises :class:`ProvisionError`).

    An Ollama tag without a namespace is ``library``'s, as Ollama stores it;
    one without a tag is ``latest``. Anything else is refused."""
    kind, sep, rest = source.partition(":")
    if kind == "ollama-blob" and sep:
        name, _, tag = rest.rpartition(":")
        if not name:
            name, tag = rest, "latest"
        namespace, _, short = name.rpartition("/")
        if not namespace:
            namespace, short = "library", name
        if not all(_SEGMENT.fullmatch(part) for part in (tag, namespace, short)):
            raise _broken(spec, f"malformed source {source!r} (expected 'ollama-blob:[namespace/]name[:tag]')")
        return Source("ollama-blob", namespace=namespace, name=short, tag=tag)
    if kind == "hf" and sep:
        repo, _, file = rest.rpartition("/")
        namespace, sep2, name = repo.partition("/")
        if not (sep2 and all(_SEGMENT.fullmatch(part) for part in (file, namespace, name))):
            raise _broken(spec, f"malformed source {source!r} (expected 'hf:<namespace>/<repo>/<file>')")
        return Source("hf", repo=repo, file=file)
    raise _broken(spec, f"unknown source {source!r} (expected 'ollama-blob:<tag>' or 'hf:<repo>/<file>')")


def manifest_path(store: Path, source: Source) -> Path:
    """Where the Ollama store keeps the manifest of an ``ollama-blob`` source."""
    return store / "manifests" / OLLAMA_REGISTRY_HOST / source.namespace / source.name / source.tag


def blob_path(store: Path, sha256: str) -> Path:
    """Where the Ollama store keeps the blob whose digest is ``sha256``."""
    return store / "blobs" / f"sha256-{sha256}"


def _not_used(spec: ModelSpec, what: str) -> ProvisionError:
    return ProvisionError(
        f"model {spec.id!r}: {what} — the blob is NOT used (the row pins sha256 {spec.sha256})"
    )


def resolve_blob(store: Path, source: Source, spec: ModelSpec) -> Path:
    """The blob an ``ollama-blob`` row reuses, accepted only when the tag's
    manifest pins exactly the row's ``sha256`` and ``size_bytes``.

    Raises :class:`ProvisionError` — naming the row, the digest the store has
    and the one the row pins — for a missing or malformed manifest, a manifest
    with no (or more than one) model layer, a different digest, a different
    size or a blob file the store does not have. Only the bytes' own digest is
    left to the acting half, which verifies it before the file is put in
    place."""
    manifest = manifest_path(store, source)
    tag = source.ollama_tag
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _not_used(spec, f"the Ollama store has no readable manifest for {tag} (looked at {manifest}): {exc}") from exc
    except ValueError as exc:
        raise _not_used(spec, f"{manifest} is not JSON ({exc})") from exc
    layers = data.get("layers") if isinstance(data, dict) else None
    found = [layer for layer in layers if isinstance(layer, dict) and layer.get("mediaType") == MODEL_LAYER_TYPE] \
        if isinstance(layers, list) else []
    if len(found) != 1:
        raise _not_used(spec, f"the manifest of {tag} names {len(found)} layers of type {MODEL_LAYER_TYPE} (exactly one expected)")
    digest = str(found[0].get("digest") or "").removeprefix("sha256:")
    if digest != spec.sha256:
        raise _not_used(spec, f"the manifest of {tag} pins sha256 {digest}, other bytes than VCO serves")
    size = found[0].get("size")
    if size != spec.size_bytes:
        raise _not_used(spec, f"the manifest of {tag} says {size} bytes, the row says {spec.size_bytes}")
    blob = blob_path(store, spec.sha256)
    if not blob.is_file():
        raise _not_used(spec, f"the manifest of {tag} pins the row's digest but the Ollama store has no such blob ({blob})")
    on_disk = blob.stat().st_size
    if on_disk != spec.size_bytes:
        raise _not_used(spec, f"the blob {blob.name} is {on_disk} bytes on disk, the row says {spec.size_bytes}")
    return blob


def inspect_target(target: Path, spec: ModelSpec) -> tuple[str, str]:
    """``("absent" | "present" | "wrong" | "other", why)`` for ``target``.

    ``present`` means its sha256 IS the row's. ``wrong`` is a file with other
    bytes (or one that cannot be read): never overwritten unless the caller
    asked for a replace. ``other`` is anything that is not a regular file — a
    directory, a device — and is never touched at all."""
    if not target.exists():
        return "absent", ""
    if not target.is_file():
        return "other", f"{target} exists and is not a regular file"
    try:
        digest = sha256_file(target, _CHUNK)
    except OSError as exc:
        return "wrong", f"{target} exists but cannot be read ({exc})"
    if digest == spec.sha256:
        return "present", ""
    return "wrong", f"{target} exists with sha256 {digest}, the registry pins {spec.sha256}"


def _plan_one(spec: ModelSpec, dest: Path, store: Optional[Path], replace: bool) -> PlanStep:
    step = PlanStep(spec.id, spec.role, dest / spec.file, ACTION_FAIL,
                    sha256=spec.sha256, size_bytes=spec.size_bytes)
    try:
        if not _SEGMENT.fullmatch(spec.file):
            raise _broken(spec, f"file {spec.file!r} must be a plain file name")
        source = parse_source(spec.source, spec)
    except ProvisionError as exc:
        return dataclasses.replace(step, reason=str(exc))
    step = dataclasses.replace(step, source=source)
    state, why = inspect_target(step.target, spec)
    if state == "present":
        return dataclasses.replace(step, action=ACTION_PRESENT)
    if state == "other":
        return dataclasses.replace(step, reason=f"{why} — left untouched; remove it by hand to provision this row")
    if state == "wrong":
        if not replace:
            return dataclasses.replace(step, reason=(
                f"{why} — left untouched; nothing is overwritten without an explicit replace (--replace)"
            ))
        step = dataclasses.replace(step, replaces=True)
    if source.kind == "hf":
        return dataclasses.replace(step, action=ACTION_DOWNLOAD)
    if store is None:
        return dataclasses.replace(step, reason=(
            f"reuses the Ollama blob of {source.ollama_tag} but no Ollama store was given (--ollama-store)"
        ))
    try:
        blob = resolve_blob(store, source, spec)
    except ProvisionError as exc:
        return dataclasses.replace(step, reason=str(exc))
    return dataclasses.replace(step, action=ACTION_LINK_OR_COPY, blob=blob)


def plan(specs: Sequence[ModelSpec], *, dest: Path, ollama_store: Optional[Path] = None,
         replace: bool = False) -> tuple[PlanStep, ...]:
    """What :func:`vco_lib.local_model_server.provision.provision` will do for
    ``specs`` in ``dest``. Reads the target files and the Ollama store, writes
    nothing, opens no connection. ``replace`` lets a file with the wrong digest
    be replaced; without it such a row is :data:`ACTION_FAIL`."""
    store = Path(ollama_store) if ollama_store is not None else None
    return tuple(_plan_one(spec, Path(dest), store, replace) for spec in specs)
