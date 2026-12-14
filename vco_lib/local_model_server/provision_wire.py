# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Provisioning wired into the model check (v0.2.111, P3 of the llama.cpp
migration): WHERE the model files go on the host, and the ``provision``
callable :func:`vco_lib.ollama_pull.ensure` hands a missing model to.

Where each row's file is read inside VCO's local model container
(:func:`vco_lib.local_model_server.preset.container_model_path`) decides
where it is provisioned on the host:

* ``hf:<repo>/<file>`` rows (the chat GGUFs, arctic) are read from
  ``/models/<file>``. The compose file mounts ``/models`` read-only from
  ``${VCT_LOCAL_MODELS_SOURCE:-local_models}``; install writes that key into
  ``infrastructure/.env`` as a HOST directory (:func:`default_local_models_dir`
  unless the key already carries one), so the files are downloaded straight
  into the directory the container reads. A named volume is not used for
  them: Docker keeps its volumes under a root-owned directory the installer
  cannot write.
* ``ollama-blob:<tag>`` rows (the embedders VCO used under Ollama) are read
  from the Ollama store's blob of the SAME bytes, mounted read-only at
  ``/root/.ollama``. Nothing is copied or linked for them: "provisioning"
  such a row is checking — read-only, through
  :func:`vco_lib.local_model_server.provision_plan.resolve_blob` — that the
  MOUNTED store holds the blob the row pins. VCO never writes into the store,
  so a blob that is only in ANOTHER store (a native Ollama's
  ``~/.ollama/models``) fails the row loudly, naming that store and the knob
  that points the container at it.

A failed row raises :class:`vco_lib.ollama_pull.PullFailed` with the row's
reason; :func:`vco_lib.ollama_pull.ensure` records it, and raises for a
knowledge-graph embedder. There is no fallback from one source to another.

Stdlib only.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from vco_lib.local_model_server import registry
from vco_lib.local_model_server.provision import (
    Result,
    STATUS_FAILED,
    STATUS_PRESENT,
    default_ollama_store,
    provision as _provision,
)
from vco_lib.local_model_server.provision_plan import (
    ProvisionError,
    blob_path,
    parse_source,
    resolve_blob,
)
from vco_lib.local_model_server.registry import ModelSpec

__all__ = [
    "LOCAL_MODELS_SOURCE_KEY",
    "LOCAL_MODELS_VOLUME",
    "OLLAMA_DATA_SOURCE_KEY",
    "ModelProvisioner",
    "configured_source",
    "default_local_models_dir",
    "is_host_path",
    "local_models_dir",
    "machine_provisioner",
    "mounted_ollama_store",
]

#: The compose knob of the ``/models`` mount's SOURCE (a host path → a bind).
#: MUST MATCH ``infrastructure/docker-compose.yml`` (pinned by
#: ``tests/test_v02111_local_model_provision_wire.py``).
LOCAL_MODELS_SOURCE_KEY = "VCT_LOCAL_MODELS_SOURCE"
#: The compose default when the knob is unset: a named volume nothing on the
#: host writes, so the router serves the embedders and lists the ``hf`` rows
#: without a file until install has run (which sets the knob).
LOCAL_MODELS_VOLUME = "vco_local_models_data"
#: The compose knob of the Ollama store mount's SOURCE (``/root/.ollama``).
OLLAMA_DATA_SOURCE_KEY = "VCT_OLLAMA_DATA_SOURCE"

#: A Windows absolute path (``C:\\`` / ``C:/``) or a UNC path — compose binds
#: these like a POSIX absolute path.
_WINDOWS_ABS = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def default_local_models_dir() -> Path:
    """The host directory install points ``/models`` at when nothing else is
    configured: ``<vct root>/local-models`` (``~/.vct/local-models``)."""
    from vco_lib.paths import vct_root_dir

    return vct_root_dir() / "local-models"


def is_host_path(source: str) -> bool:
    """Whether compose mounts ``source`` as a BIND (a host path) rather than a
    named volume: it starts with ``/``, ``.``, ``~`` or is a Windows absolute
    path (compose's own short-syntax rule)."""
    s = source.strip()
    return bool(s) and (s.startswith(("/", ".", "~")) or bool(_WINDOWS_ABS.match(s)))


def _host_path(source: str, infra_dir: Path) -> Path:
    """A bind source as the host path compose mounts (``~`` expanded, a
    relative source taken from the compose project directory)."""
    p = Path(os.path.expanduser(source.strip()))
    return p if p.is_absolute() else Path(infra_dir) / p


def configured_source(key: str, infra_dir: Path,
                      environ: Optional[Mapping[str, str]] = None) -> str:
    """The value compose substitutes for ``key``: the process environment
    first (compose's shell env wins over ``.env``), else the LAST assignment
    in ``<infra_dir>/.env`` (the line grammar of :mod:`vco_lib.envfile`).
    ``""`` when neither sets it."""
    from vco_lib.envfile import env_value

    env = os.environ if environ is None else environ
    value = (env.get(key) or "").strip()
    if value:
        return value
    try:
        text = (Path(infra_dir) / ".env").read_text(encoding="utf-8")
    except OSError:
        return ""
    return (env_value(text, key, last_wins=True) or "").strip()


def local_models_dir(infra_dir: Path, environ: Optional[Mapping[str, str]] = None) -> Path:
    """The HOST directory the container's ``/models`` is mounted from — where
    an ``hf`` row's file must be placed. Raises :class:`ProvisionError` when
    ``/models`` is not a host directory (the knob unset, or a volume name):
    VCO cannot place a file the container would see, and says how to fix it."""
    source = configured_source(LOCAL_MODELS_SOURCE_KEY, infra_dir, environ)
    if not source:
        raise ProvisionError(
            f"{LOCAL_MODELS_SOURCE_KEY} is not set in {Path(infra_dir) / '.env'}, so the local model "
            f"container reads /models from the volume {LOCAL_MODELS_VOLUME}, which VCO does not write "
            f"from the host. Run `python install.py --update`: it points /models at "
            f"{default_local_models_dir()} and places the model files there"
        )
    if not is_host_path(source):
        raise ProvisionError(
            f"{LOCAL_MODELS_SOURCE_KEY}={source} names a container volume, not a host directory: "
            "VCO places model files only in a host directory it can write. Set it to a directory "
            f"(for example {default_local_models_dir()}) and re-run `python install.py --update`"
        )
    return _host_path(source, infra_dir)


def mounted_ollama_store(infra_dir: Path,
                         environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """The HOST directory holding the ``manifests/`` and ``blobs/`` the
    container reads at ``/root/.ollama/models`` — ``<data source>/models``
    when the store is a bind mount; ``None`` when it is a named volume
    (whose files the host does not read)."""
    source = configured_source(OLLAMA_DATA_SOURCE_KEY, infra_dir, environ)
    if not is_host_path(source):
        return None
    return _host_path(source, infra_dir) / "models"


def _spec(model: str) -> Optional[ModelSpec]:
    return registry.lookup(model) or registry.lookup(registry.model_id_for_served_name(model))


@dataclass
class ModelProvisioner:
    """The ``provision`` callable of :func:`vco_lib.ollama_pull.ensure`:
    ``provisioner(model)`` returns once ``model``'s file is where the
    container reads it, else raises ``PullFailed`` naming why.

    ``dest`` is the host directory of ``/models`` — a path, or a callable
    resolving it (raising :class:`ProvisionError`) so a misconfigured mount
    fails the ``hf`` rows that need it and not the embedders that do not.
    ``ollama_store`` is the host path of the MOUNTED Ollama store (``None``: a
    named volume); ``hint_store`` another store to name in a failure
    (default: :func:`default_ollama_store`). ``results`` keeps every row's
    :class:`Result`, for the caller's report."""

    dest: "Path | Callable[[], Path]"
    ollama_store: Optional[Path] = None
    hint_store: Optional[Path] = None
    hf_base_url: Optional[str] = None
    provision_fn: Callable[..., Sequence[Result]] = _provision
    results: dict[str, Result] = field(default_factory=dict)

    def __call__(self, model: str) -> None:
        from vco_lib.ollama_pull import PullFailed

        try:
            self.results[model] = self._place(model)
        except (ProvisionError, OSError) as exc:
            # OSError: the store changed under the read-only check — still
            # THIS row's failure, never an exception that hides the others.
            why = str(exc) if isinstance(exc, ProvisionError) else f"model {model!r}: {exc}"
            self.results[model] = Result(model, STATUS_FAILED, "", why)
            raise PullFailed(why) from exc

    def _dest(self) -> Path:
        return Path(self.dest() if callable(self.dest) else self.dest)

    def _place(self, model: str) -> Result:
        spec = _spec(model)
        if spec is None:
            raise ProvisionError(f"{model} is not in VCO's model table, so VCO has no file to provision for it")
        if not spec.loads_on_pinned_build:
            from vco_lib.local_model_server.health import unloadable_text

            raise ProvisionError(unloadable_text(spec.id))
        source = parse_source(spec.source, spec)
        if source.kind == "ollama-blob":
            return self._check_blob(spec)
        results = tuple(self.provision_fn([spec], dest=self._dest(), ollama_store=None,
                                          hf_base_url=self.hf_base_url))
        if len(results) != 1:
            raise ProvisionError(f"model {spec.id!r}: provisioning returned {len(results)} results for one row")
        result = results[0]
        if not result.ok:
            raise ProvisionError(result.detail or f"model {spec.id!r}: provisioning failed")
        return result

    def _check_blob(self, spec: ModelSpec) -> Result:
        """An ``ollama-blob`` row: the container reads the blob in the
        MOUNTED store; checked read-only, never copied or linked."""
        source = parse_source(spec.source, spec)
        if self.ollama_store is None:
            raise ProvisionError(
                f"model {spec.id!r}: the local model container reads its file from the Ollama store "
                f"mounted at /root/.ollama (a container volume, read-only; VCO never writes into it) "
                f"and could not read the blob sha256-{spec.sha256} there{self._hint(spec)}"
            )
        try:
            blob = resolve_blob(self.ollama_store, source, spec)
        except ProvisionError as exc:
            raise ProvisionError(
                f"{exc}. The local model container reads it from the Ollama store at "
                f"{self.ollama_store} (read-only; VCO never writes into it){self._hint(spec)}"
            ) from exc
        return Result(spec.id, STATUS_PRESENT, str(blob), "read from the mounted Ollama store")

    def _hint(self, spec: ModelSpec) -> str:
        """Where else the blob IS, when another store has it."""
        other = self.hint_store if self.hint_store is not None else default_ollama_store()
        if self.ollama_store is not None and Path(other) == Path(self.ollama_store):
            return ""
        try:
            resolve_blob(Path(other), parse_source(spec.source, spec), spec)
        except (ProvisionError, OSError):
            return (f". Fetch it into that store with an Ollama that uses it "
                    f"(`ollama pull {parse_source(spec.source, spec).ollama_tag}`)")
        return (f". The Ollama store at {other} holds that blob "
                f"({blob_path(Path(other), spec.sha256).name}): point the container's store "
                f"({OLLAMA_DATA_SOURCE_KEY}) at {Path(other).parent}")


def machine_provisioner(install_root: Path,
                        environ: Optional[Mapping[str, str]] = None) -> ModelProvisioner:
    """The provisioner for this install: ``/models`` and the Ollama store as
    ``<install_root>/infrastructure``'s compose mounts them."""
    infra = Path(install_root) / "infrastructure"
    return ModelProvisioner(
        dest=lambda: local_models_dir(infra, environ),
        ollama_store=mounted_ollama_store(infra, environ),
    )
