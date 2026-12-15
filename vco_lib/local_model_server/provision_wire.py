# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Provisioning wired into the model check (v0.2.111, P3 of the llama.cpp
migration): WHERE the model files go on the host, and the ``provision``
callable :func:`vco_lib.local_models_ops.ensure` hands a missing model to.

Every row's file is read inside VCO's local model container at
``/models/<file>`` (:func:`vco_lib.local_model_server.preset.container_model_path`),
whatever source placed it. The compose file mounts ``/models`` read-only from
``${VCT_LOCAL_MODELS_SOURCE:-local_models}``; install writes that key into
``infrastructure/.env`` as a HOST directory (:func:`default_local_models_dir`
unless the key already carries one), so every file is placed straight into
the directory the container reads. A named volume is not used for it: Docker
keeps its volumes under a root-owned directory the installer cannot write.

A row's ``sources`` are tried in order by
:func:`vco_lib.local_model_server.provision.provision`:

* an ``ollama-blob:<tag>`` candidate (the embedders VCO used under Ollama) is
  read from the Ollama store the compose file mounts read-only at
  ``/root/.ollama`` — through the HOST path of that mount
  (:func:`mounted_ollama_store`) — and hardlinked into ``/models`` (free), or
  copied where the disk layout refuses the link. The store is never written.
  A store that is a named volume cannot be read from the host, so the
  candidate is not used and the next one is tried;
* an ``hf:<repo>/<file>`` candidate is downloaded by sha256.

Each placement prints one line saying how the file was obtained, what it
cost (nothing for a hardlink, the bytes written for a copy or a download) and
why every earlier candidate was not used.

A row whose every candidate failed raises
:class:`vco_lib.local_models_ops.PullFailed` naming each candidate and its reason;
:func:`vco_lib.local_models_ops.ensure` records it, and raises for a
knowledge-graph embedder. A row's candidates are the same model: a row never
falls back to a different one.

Stdlib only.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from vco_lib.local_model_server import registry
from vco_lib.local_model_server.preset import OLLAMA_STORE_MOUNT
from vco_lib.local_model_server.provision import (
    Result,
    STATUS_COPIED,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_PRESENT,
    STATUS_REUSED,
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
    "LOCAL_MODELS_VOLUME_KEY",
    "NO_READABLE_STORE",
    "OLLAMA_DATA_SOURCE_KEY",
    "ModelProvisioner",
    "configured_source",
    "bind_path_refusals",
    "compose_volume_name",
    "default_local_models_dir",
    "host_path_overlap",
    "OVERLAP_UNKNOWN",
    "installed_source",
    "is_host_path",
    "local_models_dir",
    "machine_provisioner",
    "models_dir_as_installed",
    "models_mount",
    "overlap_refusal",
    "mounted_ollama_store",
    "placed_line",
]

#: The compose knob of the ``/models`` mount's SOURCE (a host path → a bind).
#: MUST MATCH ``infrastructure/docker-compose.yml`` (pinned by
#: ``tests/test_v02111_local_model_provision_wire.py``).
LOCAL_MODELS_SOURCE_KEY = "VCT_LOCAL_MODELS_SOURCE"
#: The compose default when the knob is unset: a named volume nothing on the
#: host writes, so the router lists the models without a file until install
#: has run (which sets the knob).
LOCAL_MODELS_VOLUME = "vco_local_models_data"
#: The compose file's top-level volume KEY whose ``name:`` is
#: :data:`LOCAL_MODELS_VOLUME` — the knob's default
#: (``${VCT_LOCAL_MODELS_SOURCE:-local_models}``). MUST MATCH
#: ``infrastructure/docker-compose.yml``; the launcher's copy of the volume
#: name (``storage_ux::LOCAL_MODELS_VOLUME_NAME``) is pinned to both by
#: ``storage_ux``'s parity test.
LOCAL_MODELS_VOLUME_KEY = "local_models"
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
    every row's file must be placed. Raises :class:`ProvisionError` when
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


def installed_source(infra_dir: Path, environ: Optional[Mapping[str, str]] = None) -> str:
    """The ``/models`` source once install has run: the one already
    configured (:func:`configured_source` — a user's choice is kept), else the
    directory install states (:func:`default_local_models_dir`). The ONE rule
    both :func:`vco_lib.compose_env.compose_substitution_env` (which writes
    the knob) and the launcher's storage guard (``models-mount
    --as-installed``) follow, so the guard protects the directory install
    WILL mount even before install has written it (a fresh machine: no
    ``infrastructure/.env`` and no venv yet)."""
    return (configured_source(LOCAL_MODELS_SOURCE_KEY, infra_dir, environ)
            or str(default_local_models_dir()))


def models_dir_as_installed(infra_dir: Path,
                            environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """The HOST directory ``/models`` is (or, after install, will be) mounted
    from; ``None`` when the knob names a container volume. Stdlib only: this
    is what a storage step running BEFORE the venv exists asks."""
    source = installed_source(infra_dir, environ)
    return _host_path(source, infra_dir) if is_host_path(source) else None


def _substitution_env(infra_dir: Path, environ: Optional[Mapping[str, str]]) -> dict:
    """What compose substitutes ``${VAR}`` from: ``<infra_dir>/.env`` (the
    last assignment of a key wins), with the shell environment over it
    (compose's own precedence)."""
    from vco_lib.envfile import parse_env_lines

    env: dict[str, str] = {}
    try:
        text = (Path(infra_dir) / ".env").read_text(encoding="utf-8")
    except OSError:
        text = ""
    for key, value in parse_env_lines(text):
        env[key] = value
    env.update(os.environ if environ is None else environ)
    return env


def compose_volume_name(infra_dir: Path, key: str,
                        environ: Optional[Mapping[str, str]] = None) -> str:
    """The real name of the compose volume KEY ``key`` — what the runtime
    lists and inspects — as VCO's compose chain declares it: the base file
    plus every override present (:func:`vco_lib.data_identity.compose_files`),
    ``${VAR}`` substituted, the key's ``name:`` / ``external`` read by
    :func:`vco_lib.compose_mounts.volume_real_name` (else
    ``<project>_<key>``). A launcher alias (``<key>: {external: true, name:
    X}`` in ``compose.override.yaml``) therefore answers ``X``, and
    ``ollama_data`` answers ``vco_ollama_data``.

    Raises :class:`ProvisionError` when a file of the chain cannot be read
    (PyYAML missing, invalid YAML) or the key is not declared — compose itself
    refuses an undeclared volume, and the caller must not guess a name."""
    from vco_lib import compose_mounts, containers
    from vco_lib.data_identity import compose_files
    from vco_lib.service_adoption import load_compose_doc

    infra = Path(infra_dir)
    env = _substitution_env(infra, environ)
    volumes: dict = {}
    for path in compose_files(infra):
        if not path.is_file():
            raise ProvisionError(f"{path} does not exist, so the volume {key!r} that "
                                 f"{LOCAL_MODELS_SOURCE_KEY} names cannot be resolved")
        doc = load_compose_doc(path, env)
        if doc is None:
            raise ProvisionError(f"{path} could not be read (invalid YAML, or PyYAML is not "
                                 f"importable), so the volume {key!r} that {LOCAL_MODELS_SOURCE_KEY} "
                                 "names cannot be resolved")
        declared = doc.get("volumes") or {}
        if not isinstance(declared, dict):
            raise ProvisionError(f"{path}: the top-level `volumes` is not a map")
        for name, spec in declared.items():
            # compose merges a later file's declaration INTO the earlier one
            # (an override's `driver_opts` keeps the base file's `name:`).
            prior = volumes.get(name)
            if isinstance(prior, dict) and isinstance(spec, dict):
                volumes[name] = {**prior, **spec}
            else:
                volumes[name] = spec
    try:
        return compose_mounts.volume_real_name(
            volumes, key, f"{LOCAL_MODELS_SOURCE_KEY}={key}",
            containers.own_compose_project(infra.parent) or None)
    except compose_mounts.MountShapeError as exc:
        raise ProvisionError(f"the /models mount cannot be resolved: {exc}") from exc


def models_mount(infra_dir: Path, environ: Optional[Mapping[str, str]] = None, *,
                 as_installed: bool = False) -> dict:
    """Where the container's ``/models`` comes from, as compose resolves it —
    the ONE answer the launcher's storage pages DISPLAY and guard (they never
    act on it: no move, no alias, no delete).

    * ``{"kind": "bind", "path": <host dir>}`` when the knob names a host
      directory (every installed machine: install sets it, default
      :func:`default_local_models_dir`);
    * ``{"kind": "volume", "volume_key": <compose key>, "volume": <name>}``
      otherwise: the knob's value is a compose volume KEY (unset: the
      default key :data:`LOCAL_MODELS_VOLUME_KEY`), and ``volume`` is the
      real volume it names (:func:`compose_volume_name`) — the name the
      runtime lists, which is what a storage guard must compare.

    ``as_installed``: answer for the knob install states
    (:func:`installed_source`) — what the storage guard protects, so a choice
    made before install has run cannot land inside the directory install is
    about to mount. Read-only: nothing is created or checked on disk."""
    if as_installed:
        source = installed_source(infra_dir, environ)
    else:
        source = configured_source(LOCAL_MODELS_SOURCE_KEY, infra_dir, environ)
    if is_host_path(source):
        return {"kind": "bind", "path": str(_host_path(source, infra_dir))}
    key = source or LOCAL_MODELS_VOLUME_KEY
    return {"kind": "volume", "volume_key": key,
            "volume": compose_volume_name(infra_dir, key, environ)}


#: :func:`host_path_overlap`'s answers.
OVERLAP_SAME = "same"
OVERLAP_INSIDE = "inside"
OVERLAP_CONTAINS = "contains"
#: A path that could not be resolved: the overlap cannot be decided — refused.
OVERLAP_UNKNOWN = "unknown"


def _resolved(path: "str | Path") -> Path:
    """``path`` with every symlink resolved IN ORDER — a ``..`` applies to
    the link target before it, the kernel's rule (``Path.resolve``), so
    ``<link>/../x`` is compared where it really lands. A tail that does not
    exist yet is kept as written. Raises :class:`OSError` when the path
    cannot be resolved (an unreadable ancestor, a symlink loop): there is no
    lexical fallback — ``abspath`` would collapse ``<link>/..`` the way the
    kernel does not (Kimi R3-L1)."""
    p = Path(os.path.expanduser(str(path)))
    return p.resolve()


def host_path_overlap(candidate: "str | Path", models_dir: "str | Path", *,
                      platform: Optional[str] = None) -> str:
    """How a host folder relates to the local model files directory: ``""``
    (apart), :data:`OVERLAP_SAME`, :data:`OVERLAP_INSIDE` (the candidate lies
    in it), :data:`OVERLAP_CONTAINS` (the models directory lies in the
    candidate) or :data:`OVERLAP_UNKNOWN` (a side cannot be resolved — every
    caller refuses it, fail closed). Both sides resolved (:func:`_resolved`), then compared
    component-wise with this host's case rule
    (:func:`vco_lib.project_move.paths_equal` / ``is_ancestor``: Windows and
    macOS fold case, also for a tail that does not exist yet). ``platform``
    overrides the host's case rule for tests (``sys.platform`` shape)."""
    from vco_lib.project_move import is_ancestor, paths_equal

    try:
        cand, models = _resolved(candidate), _resolved(models_dir)
    except (OSError, RuntimeError):  # RuntimeError: a symlink loop on older Pythons
        return OVERLAP_UNKNOWN
    if paths_equal(cand, models, platform=platform):
        return OVERLAP_SAME
    if is_ancestor(models, cand, platform=platform):
        return OVERLAP_INSIDE
    if is_ancestor(cand, models, platform=platform):
        return OVERLAP_CONTAINS
    return ""


def overlap_refusal(candidate: "str | Path", relation: str, models_dir: "str | Path") -> str:
    """The refusal text for a :func:`host_path_overlap` answer (``""`` when
    apart) — one wording for the launcher, install and the env writer."""
    if not relation:
        return ""
    how = {
        OVERLAP_SAME: "is the local model files directory",
        OVERLAP_INSIDE: "lies inside the local model files directory",
        OVERLAP_CONTAINS: "contains the local model files directory",
        OVERLAP_UNKNOWN: "could not be checked against the local model files directory "
                         "(the path, or one of its parent folders, cannot be resolved)",
    }[relation]
    return (f"{candidate} {how} {models_dir}. Service data and the local model files must not "
            "share a folder: choose a path outside it.")


def bind_path_refusals(infra_dir: Path, paths: Sequence["str | Path"],
                       environ: Optional[Mapping[str, str]] = None) -> list[str]:
    """One refusal per host folder of ``paths`` that overlaps the models
    directory install mounts (:func:`models_dir_as_installed`); empty when
    none does, or when ``/models`` is a container volume. Stdlib only."""
    models = models_dir_as_installed(infra_dir, environ)
    if models is None:
        return []
    out = []
    for path in paths:
        refusal = overlap_refusal(path, host_path_overlap(path, models), models)
        if refusal:
            out.append(refusal)
    return out


def mounted_ollama_store(infra_dir: Path,
                         environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """The HOST directory holding the ``manifests/`` and ``blobs/`` the
    compose file mounts at ``/root/.ollama/models`` — where the provisioner
    reads the blobs it links into ``/models``: ``<data source>/models`` when
    the store is a bind mount; ``None`` when it is a named volume (whose files
    the host does not read)."""
    source = configured_source(OLLAMA_DATA_SOURCE_KEY, infra_dir, environ)
    if not is_host_path(source):
        return None
    return _host_path(source, infra_dir) / "models"


def _spec(model: str) -> Optional[ModelSpec]:
    return registry.lookup(model) or registry.lookup(registry.model_id_for_served_name(model))


#: Why an ``ollama-blob`` candidate is not used when the mounted store is not
#: a host directory (:func:`mounted_ollama_store` returned ``None``).
NO_READABLE_STORE = (
    f"the Ollama store the local model container mounts at {OLLAMA_STORE_MOUNT} is a container "
    f"volume ({OLLAMA_DATA_SOURCE_KEY} is unset or names a volume), which the host cannot read"
)


def _size(path: str) -> str:
    try:
        n = Path(path).stat().st_size
    except OSError:
        return "the file"
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:,.0f} MB"


def placed_line(result: Result) -> str:
    """The install log's line for one placed row: how the file was obtained,
    what that cost, and (in the result's detail) why each earlier source of
    the row was not used."""
    if result.status == STATUS_PRESENT:
        how = "already in place, sha256 verified"
    elif result.status == STATUS_REUSED:
        how = "hardlinked from the Ollama store (free: nothing copied or downloaded)"
    elif result.status == STATUS_COPIED:
        how = f"copied from the Ollama store ({_size(result.path)} written: the disk layout refused a hardlink)"
    elif result.status == STATUS_DOWNLOADED:
        how = f"downloaded {_size(result.path)}"
    else:
        how = result.status
    tail = f": {result.detail}" if result.detail else ""
    return f"{result.model_id}: {how} -> {result.path}{tail}"


@dataclass
class ModelProvisioner:
    """The ``provision`` callable of :func:`vco_lib.local_models_ops.ensure`:
    ``provisioner(model)`` returns once ``model``'s file is in the directory
    the container reads as ``/models`` — from the first of the row's sources
    that verifies — else raises ``PullFailed`` naming every source and why it
    was not used. It never contacts the model server, so it can run with no
    server up.

    ``dest`` is the host directory of ``/models`` — a path, or a callable
    resolving it (raising :class:`ProvisionError`, which fails the row with
    that reason). ``ollama_store`` is the host path of the MOUNTED Ollama
    store (``None``: a named volume, which the host cannot read — a row's
    ``ollama-blob`` source is then not used); ``hint_store`` another store to
    name when it holds a blob the mounted one did not provide (default:
    :func:`default_ollama_store`). ``out`` receives one line per placed row
    (:func:`placed_line`). ``results`` keeps every row's :class:`Result`, for
    the caller's report."""

    dest: "Path | Callable[[], Path]"
    ollama_store: Optional[Path] = None
    hint_store: Optional[Path] = None
    hf_base_url: Optional[str] = None
    provision_fn: Callable[..., Sequence[Result]] = _provision
    out: Callable[[str], None] = print
    results: dict[str, Result] = field(default_factory=dict)

    def __call__(self, model: str) -> None:
        from vco_lib.local_models_ops import PullFailed

        try:
            result, hint = self._place(model)
        except (ProvisionError, OSError) as exc:
            # OSError: the directory or the store changed under the run —
            # still THIS row's failure, never an exception that hides the others.
            why = str(exc) if isinstance(exc, ProvisionError) else f"model {model!r}: {exc}"
            self.results[model] = Result(model, STATUS_FAILED, "", why)
            raise PullFailed(why) from exc
        self.results[model] = result
        self.out(f"    {placed_line(result)}{hint}")

    def _dest(self) -> Path:
        return Path(self.dest() if callable(self.dest) else self.dest)

    def _place(self, model: str) -> tuple[Result, str]:
        spec = _spec(model)
        if spec is None:
            raise ProvisionError(f"{model} is not in VCO's model table, so VCO has no file to provision for it")
        if not spec.loads_on_pinned_build:
            from vco_lib.local_model_server.health import unloadable_text

            raise ProvisionError(unloadable_text(spec.id))
        results = tuple(self.provision_fn([spec], dest=self._dest(), ollama_store=self.ollama_store,
                                          hf_base_url=self.hf_base_url, no_store=NO_READABLE_STORE))
        if len(results) != 1:
            raise ProvisionError(f"model {spec.id!r}: provisioning returned {len(results)} results for one row")
        result = results[0]
        if not result.ok:
            raise ProvisionError((result.detail or f"model {spec.id!r}: provisioning failed") + self._hint(spec))
        # A download a blob elsewhere on this machine could have saved: say where.
        return result, self._hint(spec) if result.status == STATUS_DOWNLOADED else ""

    def _hint(self, spec: ModelSpec) -> str:
        """Another store on this machine that holds one of the row's blobs,
        when the mounted store did not provide it ("" when none does)."""
        other = Path(self.hint_store if self.hint_store is not None else default_ollama_store())
        if self.ollama_store is not None and other == Path(self.ollama_store):
            return ""
        for candidate in spec.sources:
            try:
                source = parse_source(candidate.location, spec)
                if source.kind != "ollama-blob":
                    continue
                resolve_blob(other, source, spec.id, candidate)
            except (ProvisionError, OSError):
                continue
            return (f". The Ollama store at {other} holds the blob "
                    f"({blob_path(other, candidate.sha256).name}): point the container's store "
                    f"({OLLAMA_DATA_SOURCE_KEY}) at {other.parent} to reuse it")
        return ""


def machine_provisioner(install_root: Path,
                        environ: Optional[Mapping[str, str]] = None) -> ModelProvisioner:
    """The provisioner for this install: ``/models`` and the Ollama store as
    ``<install_root>/infrastructure``'s compose mounts them."""
    infra = Path(install_root) / "infrastructure"
    return ModelProvisioner(
        dest=lambda: local_models_dir(infra, environ),
        ollama_store=mounted_ollama_store(infra, environ),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m vco_lib.local_model_server.provision_wire models-mount
    --infra-dir DIR [--as-installed] [--check PATH]... --json``: print
    :func:`models_mount` as ``{"ok": true, ...}`` (the launcher's Preferences
    -> Volume location and every storage guard read it). Each ``--check``
    folder gets one ``checks`` row ``{"path", "relation", "refusal"}``
    (:func:`host_path_overlap`; empty answers when ``/models`` is a volume).
    A mount that cannot be resolved prints ``{"ok": false, "error":
    "models_mount_unresolved", "message": ...}`` and exits 1 — the guard then
    refuses, never guesses.

    Stdlib only while ``/models`` is a host directory, so a storage step that
    runs before the venv exists can ask it with the interpreter running
    install."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Where VCO's local model files live.")
    sub = parser.add_subparsers(dest="command", required=True)
    mount = sub.add_parser("models-mount", help="where the container's /models comes from")
    mount.add_argument("--infra-dir", type=Path, required=True)
    mount.add_argument("--as-installed", action="store_true",
                       help="answer for the knob install states (what a storage guard protects)")
    mount.add_argument("--check", action="append", default=[], metavar="PATH",
                       help="a host folder to compare with the models directory (repeatable)")
    mount.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        reply = {"ok": True, **models_mount(args.infra_dir, as_installed=args.as_installed)}
    except ProvisionError as exc:
        reply = {"ok": False, "error": "models_mount_unresolved", "message": str(exc)}
        print(json.dumps(reply) if args.json else reply["message"])
        return 1
    if args.check:
        checks = []
        for path in args.check:
            relation = (host_path_overlap(path, reply["path"]) if reply["kind"] == "bind" else "")
            checks.append({"path": path, "relation": relation,
                           "refusal": overlap_refusal(path, relation, reply.get("path", ""))})
        reply["checks"] = checks
    if args.json:
        print(json.dumps(reply))
    elif reply["kind"] == "bind":
        print(reply["path"])
    else:
        print(f"volume {reply['volume']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
