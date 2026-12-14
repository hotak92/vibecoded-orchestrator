# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The PLANNING half of model provisioning (v0.2.111, P3 of the llama.cpp
migration) — it looks, it never writes.

:mod:`vco_lib.local_model_server.provision` places a registry row's GGUF in
VCO's model directory; this module decides, per row, WHAT that will be. The
split is the one the design asks for: everything here only reads (the file at
the target, the Ollama store's manifest and blob sizes) and opens no network
connection, so a dry run is this module alone and touches nothing.

One row of ``model_registry.toml`` lists its ``sources`` in order; each
candidate has its own ``sha256`` and ``size_bytes`` and a location of one of
two kinds:

* ``ollama-blob:<ollama tag>`` — the exact file is already an Ollama blob.
  :func:`resolve_blob` reads the tag's manifest
  (``<store>/manifests/registry.ollama.ai/<namespace>/<name>/<tag>``), takes
  its ONE layer of type ``application/vnd.ollama.image.model`` and accepts the
  blob only when that layer's digest IS the candidate's ``sha256`` and its
  size the candidate's ``size_bytes``. A different digest means the store
  holds other bytes than VCO pins: the blob is not used. The store is read,
  never written.
* ``hf:<repo>/<file>`` — the file is downloaded from huggingface.co and kept
  only when its sha256 and size are the candidate's.

The candidates of a row are tried first to last (:class:`PlanStep.attempts`),
and the next one is used only when the one before it was not. They are all
the SAME model — never a different model in the row's place: an
``ollama-blob`` candidate must name the row's own tag (:func:`parse_source`)
and the registry reader refuses a location or digest shared by two rows.

An unknown location kind, a candidate naming another model's tag, and a row
whose ``file`` is not a plain file name are a broken install: the row fails
before any candidate is tried. Nothing is guessed.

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
from vco_lib.local_model_server.registry import Candidate, ModelSpec

__all__ = [
    "ACTION_DOWNLOAD",
    "ACTION_FAIL",
    "ACTION_LINK_OR_COPY",
    "ACTION_PRESENT",
    "MODEL_LAYER_TYPE",
    "NO_STORE_GIVEN",
    "OLLAMA_REGISTRY_HOST",
    "Attempt",
    "PlanStep",
    "ProvisionError",
    "Source",
    "blob_path",
    "inspect_target",
    "manifest_path",
    "parse_source",
    "plan",
    "resolve_blob",
    "sources_failed_text",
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
#: Why an ``ollama-blob`` candidate is not used when :func:`plan` is given no
#: store — the command line's wording; a caller that knows WHY it has none
#: (the install's store is a container volume) says so instead.
NO_STORE_GIVEN = "no Ollama store was given (--ollama-store)"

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
class Attempt:
    """One candidate source of a row, as planned. ``action`` is
    :data:`ACTION_LINK_OR_COPY`, :data:`ACTION_DOWNLOAD`, or
    :data:`ACTION_FAIL` when it is already known it cannot be used
    (``reason`` says why)."""

    source: Source
    sha256: str
    size_bytes: int
    action: str
    #: The Ollama blob to link (an ``ollama-blob`` candidate that will be used).
    blob: Optional[Path] = None
    reason: str = ""


@dataclass(frozen=True)
class PlanStep:
    """What will be done for one registry row (see the ``ACTION_*`` constants)."""

    model_id: str
    role: str
    target: Path
    action: str
    #: The row's candidates in order (empty when nothing will be placed).
    attempts: tuple[Attempt, ...] = ()
    #: True when a file with the WRONG digest sits at ``target`` and will be
    #: replaced — only ever with an explicit ``replace``.
    replaces: bool = False
    #: Why ``action`` is :data:`ACTION_FAIL`.
    reason: str = ""

    @property
    def chosen(self) -> Optional[Attempt]:
        """The first candidate the plan expects to use (``None``: none is usable)."""
        return next((a for a in self.attempts if a.action != ACTION_FAIL), None)


def _broken(spec: ModelSpec, why: str) -> ProvisionError:
    return ProvisionError(f"model {spec.id!r}: {why} — broken install (the table ships with VCO)")


def _tag_parts(text: str) -> tuple[str, str, str]:
    """``(namespace, name, tag)`` of an Ollama tag as Ollama stores it: no
    namespace is ``library``'s, no tag is ``latest``."""
    name, _, tag = text.rpartition(":")
    if not name:
        name, tag = text, "latest"
    namespace, _, short = name.rpartition("/")
    if not namespace:
        namespace, short = "library", name
    return namespace, short, tag


def sources_failed_text(model_id: str, file: str, reasons: Sequence[tuple[Source, str]]) -> str:
    """Why a row got no file: the one candidate's reason as it is, or every
    candidate tried, in order, each with its own reason."""
    if len(reasons) == 1:
        return reasons[0][1]
    tried = "; ".join(f"[{n}] {source}: {why}" for n, (source, why) in enumerate(reasons, 1))
    return f"model {model_id!r}: none of its {len(reasons)} sources provided {file} — {tried}"


def parse_source(source: str, spec: ModelSpec) -> Source:
    """One of the row's source locations, validated (raises :class:`ProvisionError`).

    An Ollama tag without a namespace is ``library``'s, as Ollama stores it;
    one without a tag is ``latest``. An ``ollama-blob`` location must be the
    tag of THIS row (its id or an alias): a row's sources are its own model,
    never another one. Anything else is refused."""
    kind, sep, rest = source.partition(":")
    if kind == "ollama-blob" and sep:
        namespace, short, tag = _tag_parts(rest)
        if not all(_SEGMENT.fullmatch(part) for part in (tag, namespace, short)):
            raise _broken(spec, f"malformed source {source!r} (expected 'ollama-blob:[namespace/]name[:tag]')")
        if (namespace, short, tag) not in {_tag_parts(name) for name in (spec.id, *spec.aliases)}:
            raise _broken(spec, f"source {source!r} is not this model's Ollama tag (its id or an alias) — "
                                "a row's sources are its own model, never a different one")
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


def _not_used(model_id: str, sha256: str, what: str) -> ProvisionError:
    return ProvisionError(
        f"model {model_id!r}: {what} — the blob is NOT used (the source pins sha256 {sha256})"
    )


def resolve_blob(store: Path, source: Source, model_id: str, candidate: Candidate) -> Path:
    """The blob an ``ollama-blob`` candidate reuses, accepted only when the
    tag's manifest pins exactly the candidate's ``sha256`` and ``size_bytes``.

    Raises :class:`ProvisionError` — naming the row, the digest the store has
    and the one the candidate pins — for a missing or malformed manifest, a
    manifest with no (or more than one) model layer, a different digest, a
    different size or a blob file the store does not have. Only the bytes' own
    digest is left to the acting half, which verifies it before the file is
    put in place."""
    sha, want = candidate.sha256, candidate.size_bytes
    manifest = manifest_path(store, source)
    tag = source.ollama_tag
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _not_used(model_id, sha, f"the Ollama store has no readable manifest for {tag} "
                                       f"(looked at {manifest}): {exc}") from exc
    except ValueError as exc:
        raise _not_used(model_id, sha, f"{manifest} is not JSON ({exc})") from exc
    layers = data.get("layers") if isinstance(data, dict) else None
    found = [layer for layer in layers if isinstance(layer, dict) and layer.get("mediaType") == MODEL_LAYER_TYPE] \
        if isinstance(layers, list) else []
    if len(found) != 1:
        raise _not_used(model_id, sha, f"the manifest of {tag} names {len(found)} layers of type "
                                       f"{MODEL_LAYER_TYPE} (exactly one expected)")
    digest = str(found[0].get("digest") or "").removeprefix("sha256:")
    if digest != sha:
        raise _not_used(model_id, sha, f"the manifest of {tag} pins sha256 {digest}, other bytes than VCO serves")
    size = found[0].get("size")
    if size != want:
        raise _not_used(model_id, sha, f"the manifest of {tag} says {size} bytes, the source says {want}")
    blob = blob_path(store, sha)
    if not blob.is_file():
        raise _not_used(model_id, sha, f"the manifest of {tag} pins the source's digest but the Ollama store "
                                       f"has no such blob ({blob})")
    on_disk = blob.stat().st_size
    if on_disk != want:
        raise _not_used(model_id, sha, f"the blob {blob.name} is {on_disk} bytes on disk, the source says {want}")
    return blob


def inspect_target(target: Path, spec: ModelSpec) -> tuple[str, str]:
    """``("absent" | "present" | "wrong" | "other", why)`` for ``target``.

    ``present`` means its sha256 IS one the row's sources pin (whichever
    candidate placed it). ``wrong`` is a file with other bytes (or one that
    cannot be read): never overwritten unless the caller asked for a replace.
    ``other`` is anything that is not a regular file — a directory, a device —
    and is never touched at all."""
    if not target.exists():
        return "absent", ""
    if not target.is_file():
        return "other", f"{target} exists and is not a regular file"
    try:
        digest = sha256_file(target, _CHUNK)
    except OSError as exc:
        return "wrong", f"{target} exists but cannot be read ({exc})"
    pins = list(dict.fromkeys(c.sha256 for c in spec.sources))
    if digest in pins:
        return "present", ""
    return "wrong", f"{target} exists with sha256 {digest}, the registry pins {' or '.join(pins)}"


def _plan_attempt(spec: ModelSpec, source: Source, candidate: Candidate,
                  store: Optional[Path], no_store: str) -> Attempt:
    attempt = Attempt(source, candidate.sha256, candidate.size_bytes, ACTION_FAIL)
    if source.kind == "hf":
        return dataclasses.replace(attempt, action=ACTION_DOWNLOAD)
    if store is None:
        return dataclasses.replace(attempt, reason=(
            f"model {spec.id!r}: reuses the Ollama blob of {source.ollama_tag} but {no_store}"
        ))
    try:
        blob = resolve_blob(store, source, spec.id, candidate)
    except ProvisionError as exc:
        return dataclasses.replace(attempt, reason=str(exc))
    return dataclasses.replace(attempt, action=ACTION_LINK_OR_COPY, blob=blob)


def _plan_one(spec: ModelSpec, dest: Path, store: Optional[Path], replace: bool, no_store: str) -> PlanStep:
    step = PlanStep(spec.id, spec.role, dest / spec.file, ACTION_FAIL)
    try:
        if not _SEGMENT.fullmatch(spec.file):
            raise _broken(spec, f"file {spec.file!r} must be a plain file name")
        # Every candidate is validated before any is used: a broken table
        # fails the row, it never falls through to the next candidate.
        sources = [parse_source(c.location, spec) for c in spec.sources]
    except ProvisionError as exc:
        return dataclasses.replace(step, reason=str(exc))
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
    attempts = tuple(_plan_attempt(spec, source, candidate, store, no_store)
                     for source, candidate in zip(sources, spec.sources))
    step = dataclasses.replace(step, attempts=attempts)
    chosen = step.chosen
    if chosen is None:
        return dataclasses.replace(step, reason=sources_failed_text(
            spec.id, spec.file, [(a.source, a.reason) for a in attempts]))
    return dataclasses.replace(step, action=chosen.action)


def plan(specs: Sequence[ModelSpec], *, dest: Path, ollama_store: Optional[Path] = None,
         replace: bool = False, no_store: str = NO_STORE_GIVEN) -> tuple[PlanStep, ...]:
    """What :func:`vco_lib.local_model_server.provision.provision` will do for
    ``specs`` in ``dest``. Reads the target files and the Ollama store, writes
    nothing, opens no connection. ``replace`` lets a file with the wrong digest
    be replaced; without it such a row is :data:`ACTION_FAIL`. ``no_store`` is
    why an ``ollama-blob`` candidate is not used when ``ollama_store`` is
    ``None``."""
    store = Path(ollama_store) if ollama_store is not None else None
    return tuple(_plan_one(spec, Path(dest), store, replace, no_store) for spec in specs)
