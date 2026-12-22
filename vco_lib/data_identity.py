# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""vco_lib.data_identity — prove a recreate keeps the service's data.

v0.2.100 (AD-4; review L1-F01/F08/F20/F21/F24, U11/U12/U19). A container
recreate (``compose up --force-recreate``, a zombie ``rm`` + ``up``, a port
move) replaces the container; its data survives only when the NEW container
mounts the same host path / named volume at the service's data destination
(``/var/lib/weaviate``, ``/root/.ollama``, ``/cache``). Compose decides that
mount from ``infrastructure/.env``'s data-source knobs, which are projected
from the ``service_endpoints`` row's ``data_mount``; a row whose mount was
NULL made the knob vanish, and the next recreate re-homed the service onto
compose's EMPTY default volume (on the owner's machine: 110 GB of Ollama
models nearly orphaned).

This module is the ONE home of that proof, called by every recreate path —
install.py step 5 (:func:`guard_compose_set`), the session hooks' zombie
branch and missing-container create (``python -m vco_lib.service_lifecycle
up``), and ``service_lifecycle.migrate_managed_service``:

* :func:`capture_live_mount` — the running container's data mount (inspect,
  read-only), telling "no such container" apart from "could not look";
* :func:`effective_compose_mount` — the mount compose WOULD give the service
  (``compose config``, read-only — the provider's own render);
* :func:`recreate_preserves_data` — the pure verdict;
* :func:`guard_recreate` — capture, RECORD the captured mount on the row and
  project it into ``infrastructure/.env`` (so compose sees it), then compare
  with the effective mount. It records BEFORE it can answer ``PRESERVES``.

Verdicts: ``PRESERVES`` (compose mounts exactly the data), ``NOTHING_TO_LOSE``
(no container and no recorded mount), ``REFUSE_UNKNOWN`` (something could not
be read), ``REFUSE_DIFFERENT`` (compose would mount something else, or the
recorded mount is not the live one), ``REFUSE_RAFT`` (no raft snapshot for a
Weaviate move) and ``REFUSE_VERSION`` (v0.2.107: the recreate would change the
Weaviate version a live container runs — only
:mod:`vco_lib.container_upgrade`'s protected move does that). A refusal is never followed by an
``rm``: the caller leaves the container alone and records
``service_recreate_refused_data_unknown``.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from vco_lib import compose_mounts as _cm
from vco_lib import containers as _containers
from vco_lib import service_adoption as _sa
from vco_lib import service_endpoints as _se
from vco_lib import tool_search_dirs as _tsd
from vco_lib.deferral_report import DeferralEntry
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "PRESERVES",
    "NOTHING_TO_LOSE",
    "REFUSE_UNKNOWN",
    "REFUSE_DIFFERENT",
    "REFUSE_RAFT",
    "REFUSE_VERSION",
    "CID_RECREATE_REFUSED",
    "LiveMount",
    "Effective",
    "GuardResult",
    "capture_live_mount",
    "effective_compose_mount",
    "render_mount",
    "recreate_preserves_data",
    "guard_recreate",
    "guard_compose_set",
    "mount_key",
    "compose_name_conflict",
]

PRESERVES = "preserves"
NOTHING_TO_LOSE = "nothing_to_lose"
REFUSE_UNKNOWN = "refuse_unknown"
REFUSE_DIFFERENT = "refuse_different"
#: v0.2.106: the recreate would move Weaviate data onto a release with the
#: 1.37 orphan drop without a raft snapshot (vco_lib.weaviate_raft_guard).
REFUSE_RAFT = "refuse_raft_snapshot"
#: v0.2.107: the recreate would change the Weaviate version a live container
#: runs; only vco_lib.container_upgrade's protected move makes that change.
REFUSE_VERSION = "refuse_version_move"

CID_RECREATE_REFUSED = "service_recreate_refused_data_unknown"

LIVE_PRESENT = "present"
LIVE_ABSENT = "absent"
LIVE_UNKNOWN = "unknown"

RunFn = Callable[..., "subprocess.CompletedProcess[str]"]
LogFn = Callable[[str], None]


def destination(service: str) -> str:
    """The container-side data path of *service*."""
    return _sa.CONTAINER_MOUNT_TARGETS[service]


def _raw_mount(mount: Any) -> Optional[tuple[str, str, str]]:
    """``(kind, source, destination)`` exactly as stated (no normalisation)."""
    if mount is None:
        return None
    if isinstance(mount, Mapping):
        return (str(mount.get("kind") or ""), str(mount.get("source") or ""),
                str(mount.get("destination") or ""))
    return (str(mount.kind), str(mount.source), str(mount.destination))


#: ``C:\\x`` / ``c:/x`` — a Windows drive path (compose's render on Windows).
_WIN_DRIVE = re.compile(r"^([A-Za-z]):[\\/](.*)$", re.DOTALL)
#: Where a runtime REPORTS a Windows drive in a bind's live ``Source``:
#: Docker Desktop's WSL2 backend (``/run/desktop/mnt/host/c/…``), its older
#: Hyper-V backend (``/host_mnt/c/…``), and a WSL2 distro's drvfs mount of the
#: drive (``/mnt/c/…``). Followed by ONE drive letter and ``/`` or the end.
# Parsed at build time by launcher/src-tauri/vct-launcher-core (container_runtime.rs) — keep this
# assignment on ONE line; a unit test there fails if it is reformatted.
_DRIVE_MOUNT_PREFIXES = ("/run/desktop/mnt/host/", "/host_mnt/", "/mnt/")
_DRIVE_TAIL = re.compile(r"^([A-Za-z])(?:/(.*))?$", re.DOTALL)


def _bind_identity(source: str) -> str:
    """One spelling per host directory, for COMPARISON only (never stored).

    A Windows drive path and the forms a runtime reports it in (above) map
    to ``<drive>:/<rest>`` with ``/`` separators and a lower-case drive
    letter; a trailing separator is dropped. Nothing else is folded — in
    particular not the case of the path body: two spellings that differ only
    there compare DIFFERENT, so an uncertain match refuses rather than
    proving a mount it cannot prove."""
    m = _WIN_DRIVE.match(source)
    if m:
        rest = m.group(2).replace("\\", "/").rstrip("/")
        return f"{m.group(1).lower()}:/{rest}"
    for prefix in _DRIVE_MOUNT_PREFIXES:
        if source.startswith(prefix):
            t = _DRIVE_TAIL.match(source[len(prefix):])
            if t:
                return f"{t.group(1).lower()}:/{(t.group(2) or '').rstrip('/')}"
    return source.rstrip("/") or source


def mount_key(mount: Any) -> Optional[tuple[str, str, str]]:
    """``(kind, source, destination)`` of a row mount (dict) or a
    :class:`~vco_lib.service_adoption.MountSpec` — the data identity (an
    SELinux relabel option is not part of it). A bind's source is compared
    through :func:`_bind_identity` (Windows / WSL2 / Docker Desktop spell one
    host directory several ways — review W2R-04)."""
    raw = _raw_mount(mount)
    if raw is None:
        return None
    kind, source, dest = raw
    return (kind, _bind_identity(source) if kind == "bind" else source, dest)


def describe(mount: Any) -> str:
    raw = _raw_mount(mount)
    return "no data mount" if raw is None else f"{raw[0]} {raw[1]}"


def _as_row_mount(mount: Any) -> Optional[dict]:
    raw = _raw_mount(mount)
    return None if raw is None else {"kind": raw[0], "source": raw[1], "destination": raw[2]}


# ─── the live mount ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class LiveMount:
    """What the runtime says is mounted at the service's data destination.
    ``state``: ``present`` (a container exists — ``mount`` is its data mount,
    ``None`` when it has none), ``absent`` (no container under any of the
    names), ``unknown`` (the runtime could not be asked)."""

    state: str
    ref: str = ""
    mount: Optional[dict] = None
    detail: str = ""


def container_names(service: str, row: Optional[_se.EndpointRow] = None) -> list[str]:
    """Every container that can hold *service*'s data: the row's container,
    then the name VCO's compose creates, then the historical aliases
    (``containers.all_known_names`` — the same set
    ``service_lifecycle._find_container`` probes; review W2R-05). A live
    container under an alias is PRESENT, never "nothing to lose"."""
    names: list[str] = []
    for name in ((row.container_name if row is not None else None) or "",
                 *_containers.all_known_names(service)):
        if name and name not in names:
            names.append(name)
    return names


def capture_live_mount(service: str, runtime: str, *, run: Optional[RunFn] = None,
                       names: Optional[Sequence[str]] = None) -> LiveMount:
    """The data mount of *service*'s existing container (inspect, read-only)."""
    _run = run or _tsd.run
    dest = destination(service)
    unknown: list[str] = []
    for name in names or container_names(service):
        # v0.2.105: the ONE shared lookup (vco_lib.containers). The old
        # `{{.Id}}` probe worked on podman too; the move is for the ONE
        # home — and the tri-state verdict, which keeps ABSENT and UNKNOWN
        # apart exactly as before.
        _entry, verdict, detail = _containers.inspect_container_entry(
            name, runtime, run=_run)
        if verdict == "exists":
            raw = _sa._inspect_json(name, "{{json .Mounts}}", runtime, _run)
            if not isinstance(raw, list):
                return LiveMount(LIVE_UNKNOWN, name, None,
                                 f"the mounts of container '{name}' could not be read")
            for entry in raw:
                spec = _sa.mount_from_inspect(entry)
                if spec is not None and spec.destination == dest:
                    return LiveMount(LIVE_PRESENT, name, _as_row_mount(spec))
            return LiveMount(LIVE_PRESENT, name, None)
        if verdict == "not_found":
            continue  # no such container under this name
        # v0.2.105 (review LOW): the UNKNOWN entry keeps the probe's own
        # diagnostic (daemon down, permission denied) — the detail
        # inspect_container_entry extracts — instead of a bare "inspect
        # error", exactly as the pre-refactor code recorded the stderr tail.
        unknown.append(f"{name}: inspect {verdict}"
                       + (f" — {detail}" if detail else ""))
    if unknown:
        return LiveMount(LIVE_UNKNOWN, detail="; ".join(unknown))
    return LiveMount(LIVE_ABSENT)


# ─── the effective compose mount ────────────────────────────────────────


@dataclass(frozen=True)
class Effective:
    """The mount compose would give the service. ``error`` non-empty: the
    render could not be read (``mount`` is then meaningless)."""

    mount: Optional[dict] = None
    error: str = ""
    argv: tuple[str, ...] = ()


#: The base compose file, by precedence: the installer's, then the names a
#: legacy compose home (``claude_mcp_servers/``) uses.
_BASE_NAMES = ("docker-compose.yml", "compose.yaml", "compose.yml")


def compose_files(infra_dir: Path) -> list[Path]:
    """The ``-f`` chain VCO's compose runs: the base file plus every override
    present (``install_services_guard.override_f_chain`` — an explicit chain
    disables compose's own override auto-load, so the overrides must be named)."""
    from vco_lib import install_services_guard as _guard  # noqa: PLC0415

    infra = Path(infra_dir)
    base = next((infra / n for n in _BASE_NAMES if (infra / n).is_file()), infra / _BASE_NAMES[0])
    chain = _guard.override_f_chain(infra)
    return [base, *(Path(chain[i + 1]) for i in range(0, len(chain), 2))]


def effective_compose_mount(infra_dir: Path, service: str, compose_argv: Sequence[str], *,
                            files: Optional[Sequence[Path]] = None,
                            project: Optional[str] = None,
                            run: Optional[RunFn] = None) -> Effective:
    """``<compose> -f … -p <project> --profile gpu config`` (read-only) and the
    data mount it renders for *service*."""
    infra = Path(infra_dir)
    chain: list[str] = []
    for path in (files if files is not None else compose_files(infra)):
        chain += ["-f", str(path)]
    proj = project if project is not None else _containers.own_compose_project(infra.parent)
    argv = [*compose_argv, *chain, *(["-p", proj] if proj else []), "--profile", "gpu", "config"]
    _run = run or _tsd.run
    try:
        from vco_lib.compose_env import compose_process_env

        res = _run(argv, capture_output=True, **_text_kwargs(), timeout=120, cwd=str(infra),
                   env=compose_process_env())
    except (subprocess.TimeoutExpired, OSError) as exc:
        return Effective(error=f"`compose config` could not run: {exc}", argv=tuple(argv))
    if res.returncode != 0:
        tail = (res.stderr or "").strip().splitlines()
        return Effective(error="`compose config` failed: "
                         + (tail[-1] if tail else f"exit {res.returncode}"), argv=tuple(argv))
    try:
        import yaml  # noqa: PLC0415 — venv-time only (see service_adoption's header)
    except ImportError:
        return Effective(error="PyYAML is not importable in this interpreter (venv not active?)",
                         argv=tuple(argv))
    try:
        doc = yaml.safe_load(res.stdout or "")
    except yaml.YAMLError as exc:
        return Effective(error=f"`compose config` output is not YAML: {exc}", argv=tuple(argv))
    if not isinstance(doc, dict):
        return Effective(error="`compose config` printed no configuration", argv=tuple(argv))
    mount, error = render_mount(doc, service, infra_dir=infra, project=proj or None)
    if error:
        return Effective(error=f"`compose config` render not understood: {error}",
                         argv=tuple(argv))
    return Effective(mount, argv=tuple(argv))


_RenderShape = _cm.MountShapeError


def _type_name(value: Any) -> str:
    return "null" if value is None else type(value).__name__


def _render_entry(entry: Any, where: str, dest: str) -> Optional[tuple[str, str]]:
    """``(kind, source)`` of one ``services.<svc>.volumes`` entry that targets
    *dest*; ``None`` for an entry that targets something else. The shape is
    read by :func:`vco_lib.compose_mounts.parse_mount_entry` (the ONE parser
    the adoption's ``config_mounts`` also uses); this function adds the
    recreate guard's STRICT policy — at the data destination only a ``bind``
    or a ``volume`` with a source is understood. Raises :class:`_RenderShape`
    naming the field for anything else."""
    parsed = _cm.parse_mount_entry(entry, where)
    if parsed is None or parsed.target != dest:
        return None
    if isinstance(entry, str):
        if not parsed.source:
            raise _RenderShape(f"{where} is an anonymous volume at {dest} ({entry!r}) — "
                               "compose would create a fresh, empty volume there")
        return parsed.kind, parsed.source
    if parsed.kind not in ("bind", "volume"):
        raise _RenderShape(f"{where} mounts {dest} with type {entry.get('type')!r} — only "
                           "`bind` and `volume` are understood")
    if not parsed.source:
        raise _RenderShape(f"{where} ({parsed.kind} at {dest}) has no `source` — an anonymous "
                           "volume, i.e. a fresh, empty one")
    return parsed.kind, parsed.source


def _volume_name(doc: Mapping[str, Any], key: str, where: str, project: Optional[str]) -> str:
    """The real name of the top-level volume *key* (what ``inspect`` reports
    as the live mount's ``Name``) — :func:`vco_lib.compose_mounts.volume_real_name`."""
    return _cm.volume_real_name(doc.get("volumes"), key, where, project)


def render_mount(doc: Mapping[str, Any], service: str, *, infra_dir: Optional[Path] = None,
                 project: Optional[str] = None) -> tuple[Optional[dict], str]:
    """``(mount, error)``: the data mount a ``compose config`` render *doc*
    gives *service* at its data destination (``mount`` ``None`` = compose
    mounts nothing there).

    Strict, and proven against a corpus of the engines' render shapes
    (``tests/fixtures/compose_config_render_corpus.json``, review W2R-04):
    docker compose v2's long syntax, podman-compose's short strings and
    top-level volume map (explicit ``name:``, ``external``, or none →
    ``<project>_<key>``), Windows drive binds. A relative bind source is
    resolved against *infra_dir* (compose resolves it against the project
    directory). Anything else FAILS CLOSED: ``error`` names the field and
    the service, and the caller refuses the recreate."""
    dest = destination(service)
    services = doc.get("services")
    if not isinstance(services, dict):
        return None, f"the render has no `services` map (it is a {_type_name(services)})"
    service_cfg = services.get(service)
    if not isinstance(service_cfg, dict):
        return None, f"the render has no {service} service"
    entries = service_cfg.get("volumes")
    if entries is None:
        return None, ""
    if not isinstance(entries, list):
        return None, (f"services.{service}.volumes is a {_type_name(entries)}, not a list")
    hits: list[tuple[str, str, str]] = []
    try:
        for i, entry in enumerate(entries):
            where = f"services.{service}.volumes[{i}]"
            found = _render_entry(entry, where, dest)
            if found is not None:
                hits.append((where, *found))
        if not hits:
            return None, ""
        if len(hits) > 1:
            return None, (f"{len(hits)} entries of services.{service}.volumes target {dest} "
                          f"({', '.join(h[0] for h in hits)})")
        where, kind, source = hits[0]
        if kind == "volume":
            source = _volume_name(doc, source, where, project)
        elif source.startswith("~"):
            source = os.path.expanduser(source)
        elif source.startswith(".") and infra_dir is not None:
            source = os.path.normpath(str(Path(infra_dir) / source))
        elif source.startswith("."):
            return None, (f"{where} binds the relative path {source!r} and the compose "
                          "directory is not known")
    except _RenderShape as exc:
        return None, str(exc)
    return {"kind": kind, "source": source, "destination": dest}, ""


# ─── the verdict (pure) ─────────────────────────────────────────────────


def _identity(service: str, row: Optional[_se.EndpointRow],
              live: LiveMount) -> tuple[Optional[str], str, Optional[dict]]:
    """``(early verdict or None, reason, the mount that must survive)``."""
    dest = destination(service)
    recorded = _as_row_mount(row.data_mount) if row is not None and row.data_mount else None
    if live.state == LIVE_UNKNOWN:
        return REFUSE_UNKNOWN, (f"the {service} container could not be inspected "
                                f"({live.detail or 'runtime did not answer'})"), None
    if live.state == LIVE_PRESENT:
        if live.mount is None:
            return REFUSE_UNKNOWN, (f"container '{live.ref}' has no {dest} mount — its data "
                                    "lives inside the container and a recreate would drop it"), None
        if recorded is not None and mount_key(recorded) != mount_key(live.mount):
            return REFUSE_DIFFERENT, (
                f"launcher.db records {describe(recorded)} at {dest}, but container "
                f"'{live.ref}' mounts {describe(live.mount)} — which one holds the data is "
                "not known"), None
        return None, "", dict(live.mount)
    if recorded is not None:
        return None, "", recorded
    return NOTHING_TO_LOSE, (f"no {service} container and no recorded data mount — "
                             "nothing to lose"), None


def recreate_preserves_data(service: str, row: Optional[_se.EndpointRow], live: LiveMount,
                            effective: Optional[Effective]) -> tuple[str, str]:
    """``(verdict, reason)`` for recreating *service* (module doc). Pure."""
    early, why, target = _identity(service, row, live)
    if early is not None:
        return early, why
    dest = destination(service)
    if effective is None or effective.error:
        return REFUSE_UNKNOWN, ((effective.error if effective else "the effective compose "
                                 "config was not read") + f" — the {dest} mount compose would "
                                f"use is not known (the data is {describe(target)})")
    if mount_key(effective.mount) != mount_key(target):
        return REFUSE_DIFFERENT, (f"`compose config` would mount {describe(effective.mount)} at "
                                  f"{dest}, not {describe(target)} where the data is")
    return PRESERVES, f"compose mounts {describe(target)} at {dest} — the data comes along"


# ─── the guard ──────────────────────────────────────────────────────────


@dataclass
class GuardResult:
    service: str
    verdict: str
    reason: str
    live: LiveMount = field(default_factory=lambda: LiveMount(LIVE_ABSENT))
    mount: Optional[dict] = None
    effective: Optional[Effective] = None
    #: the captured mount was written to launcher.db by this guard
    recorded: bool = False
    notes: list[str] = field(default_factory=list)
    #: the row AS THIS GUARD LEFT IT — the caller's row with ``data_mount``
    #: set to the mount that must survive (what was projected into
    #: ``infrastructure/.env``). A batch threads it into the rows it projects
    #: for the NEXT service (review W2R-01); ``None`` when there was no row.
    row: Optional[_se.EndpointRow] = None
    #: the container runtime the guard asked (``podman`` / ``docker``)
    runtime: str = ""
    #: v0.2.106: the ledger row of a refusal that is not about the data
    #: location (:data:`REFUSE_RAFT`); ``deferral_entry`` returns it.
    entry: Optional[DeferralEntry] = None

    @property
    def ok(self) -> bool:
        return self.verdict in (PRESERVES, NOTHING_TO_LOSE)

    def deferral_entry(self, *, manual_cmd: str = "python install.py --update",
                       runtime: Optional[str] = None) -> DeferralEntry:
        """The ledger row for this refusal: :attr:`entry` when the guard set
        one (v0.2.106: the raft guard's ``weaviate_upgrade_snapshot_refused``
        row, :data:`REFUSE_RAFT`), else the
        ``service_recreate_refused_data_unknown`` row. Its inspect recipe
        names the runtime the guard asked (*runtime* overrides; a guard that
        never learned one prints the placeholder, never a guess — review
        W2R-10)."""
        if self.entry is not None:
            return self.entry
        rt = runtime or self.runtime or "<podman|docker>"
        return DeferralEntry(
            condition_id=CID_RECREATE_REFUSED,
            title=f"{self.service}: recreate refused — its data location is not proven",
            detected=f"{self.service}: {self.reason}.",
            why_deferred=("Recreating the container could start it on a different (possibly "
                          "empty) volume and orphan the data; VCO did not remove or recreate it."),
            command_to_apply=(
                "python -m vco_lib.service_endpoints show\n"
                f"{rt} inspect --format '{{{{json .Mounts}}}}' {self.live.ref or '<container>'}\n"
                "# make infrastructure/.env's data knob name the mount that holds the data "
                "(`python -m vco_lib.service_endpoints reconcile --phase update` records a "
                f"running container's mount), then re-run:\n{manual_cmd}"),
            severity="warning",
        )


Recorder = Callable[[_se.EndpointRow], Any]
EnvWriter = Callable[[Path, Mapping[str, _se.EndpointRow]], Any]


def _default_record(db_path: Optional[Path]) -> Recorder:
    def record(row: _se.EndpointRow) -> Any:
        return _se.write_rows([row], db_path=db_path)
    return record


def _default_write_env(runtime: str) -> EnvWriter:
    def write(infra: Path, rows: Mapping[str, _se.EndpointRow]) -> Any:
        from vco_lib import compose_env as _compose_env  # noqa: PLC0415

        return _compose_env.write_service_keys(infra, rows, runtime=runtime)
    return write


def guard_recreate(
    service: str,
    *,
    runtime: str,
    infra_dir: Path,
    compose_argv: "Sequence[str] | Callable[[], Sequence[str]]",
    row: Optional[_se.EndpointRow] = None,
    rows: Optional[Mapping[str, _se.EndpointRow]] = None,
    record_row: Optional[_se.EndpointRow] = None,
    record: Optional[Recorder] = None,
    write_env: Optional[EnvWriter] = None,
    db_path: Optional[Path] = None,
    run: Optional[RunFn] = None,
    compose_run: Optional[RunFn] = None,
    names: Optional[Sequence[str]] = None,
    files: Optional[Sequence[Path]] = None,
    project: Optional[str] = None,
    protected_move: bool = False,
) -> GuardResult:
    """May *service*'s container be (re)created without losing its data?

    *row* is the row compose will realise (its ports, and its ``data_mount``
    = the recorded mount); *record_row* the row the captured mount is stamped
    on (default *row*); *rows* the other services' rows for the ``.env``
    projection. Order: capture → early verdict → RECORD the live mount when
    the row lacks it → project the knob into ``infrastructure/.env`` →
    ``compose config`` → verdict. Nothing is removed here; the one thing
    that is stopped (and started again) is a Weaviate whose recreate would
    move its data onto a release with the 1.37 orphan drop, for the raft
    snapshot :func:`_raft_upgrade_guard` takes with its own image first.
    *compose_argv* may be a callable: it is resolved only when ``compose
    config`` actually has to run. *protected_move*: the caller is
    :func:`vco_lib.container_upgrade.protect_weaviate_move` (the one caller
    that may change the Weaviate version; every other one gets
    :data:`REFUSE_VERSION` for such a recreate)."""
    infra = Path(infra_dir)
    live = capture_live_mount(service, runtime, run=run, names=names or container_names(service, row))
    early, why, target = _identity(service, row, live)
    result = GuardResult(service, early or "", why, live=live, mount=target, runtime=runtime,
                         row=row)
    if early is not None:
        if early == NOTHING_TO_LOSE and service == "weaviate":
            # v0.2.106: no container names the data, but compose may still
            # mount a folder an older Weaviate wrote — look before creating
            # (the installer's Python merge of the compose files; read only
            # when the raft guard needs it).
            from vco_lib import weaviate_raft_guard as _rg  # noqa: PLC0415

            _raft_upgrade_guard(result, infra, runtime, run or _tsd.run,
                                lambda: _rg.compose_data_mount(infra.parent),
                                protected_move=protected_move)
        return result
    if row is not None:
        result.row = replace(row, data_mount=target)
    notes = result.notes
    if row is not None and live.mount is not None and mount_key(row.data_mount) != mount_key(live.mount):
        stamped = replace(record_row or row, data_mount=dict(live.mount), source="live_reconcile")
        try:
            (record or _default_record(db_path))(stamped)
            result.recorded = True
        except _se.ServiceRegistryUnavailable as exc:
            notes.append(f"the data mount could not be recorded in launcher.db ({exc})")
        except _se.InvalidEndpointRow as exc:
            result.verdict, result.reason = REFUSE_UNKNOWN, f"the {service} row is invalid: {exc}"
            return result
    # The knob is projected whenever the row has a mount to state — for an
    # adopted container too (item 2): compose substitutes
    # ${VCT_*_DATA_SOURCE:-<empty volume>} on ANY recreate, so an adopted
    # Ollama whose bind was never projected would be re-pointed at the empty
    # named volume by the deferral's printed command. A vco_managed row with
    # NO recorded mount still writes, to carry the file's existing knob
    # (v0.2.100 W2R-01).
    states_mount = result.row is not None and bool(result.row.data_mount)
    if row is not None and (row.mode == "vco_managed" or states_mount):
        projected = {**dict(rows or {}), service: result.row}
        try:
            (write_env or _default_write_env(runtime))(infra, projected)
        except (OSError, ValueError) as exc:
            result.verdict, result.reason = REFUSE_UNKNOWN, (
                f"infrastructure/.env could not carry the {service} data knob: {exc}")
            return result
    argv = compose_argv() if callable(compose_argv) else compose_argv
    result.effective = effective_compose_mount(infra, service, argv, files=files,
                                               project=project, run=compose_run or run)
    effective_row = replace(row, data_mount=target) if row is not None else None
    if effective_row is None:
        # No row (registry unavailable): the target is the live mount itself.
        effective_row = _se.EndpointRow(service=service, mode="vco_managed", port=_se.DEFAULT_PORTS[service],
                                        source="live_reconcile", data_mount=target,
                                        grpc_port=_se.DEFAULT_WEAVIATE_GRPC_PORT
                                        if service == "weaviate" else None)
    result.verdict, result.reason = recreate_preserves_data(service, effective_row, live,
                                                            result.effective)
    _raft_upgrade_guard(result, infra, runtime, run or _tsd.run, target,
                        protected_move=protected_move)
    return result


def _raft_upgrade_guard(result: GuardResult, infra: Path, runtime: str, run: RunFn,
                        data_mount: "Optional[dict] | Callable[[], Optional[dict]]",
                        *, protected_move: bool = False) -> None:
    """v0.2.106: a Weaviate recreate that would MOVE the data onto a release
    with the 1.37 orphan drop first gets a raft snapshot taken by the old
    image, or is refused (:func:`vco_lib.weaviate_raft_guard.upgrade_check`;
    the old container is stopped and started again for the snapshot, never
    removed). Turns a passing verdict into :data:`REFUSE_RAFT` — or, v0.2.107,
    into :data:`REFUSE_VERSION` when the recreate would change the version a
    live container runs and the caller is not the protected move."""
    if result.service != "weaviate" or not result.ok:
        return
    import sys  # noqa: PLC0415

    from vco_lib import weaviate_raft_guard as _rg  # noqa: PLC0415

    target_image = _rg.pinned_target(infra.parent)
    verdict = _rg.upgrade_check(
        service=result.service, live_state=result.live.state, ref=result.live.ref,
        target_image=target_image, data_mount=data_mount, runtime=runtime, run=run,
        log=lambda m: print(m, file=sys.stderr), protected_move=protected_move)
    if verdict.ok:
        return
    if verdict.status == _rg.VERSION_MOVE:
        from vco_lib import container_upgrade as _cu  # noqa: PLC0415

        result.verdict, result.reason = REFUSE_VERSION, verdict.reason
        result.entry = _cu.version_move_refused_entry(result.live.ref, verdict.move,
                                                      verdict.reason)
        return
    result.verdict, result.reason = REFUSE_RAFT, verdict.reason
    result.entry = _rg.refusal_entry(result.service, result.live.ref, verdict.reason,
                                     runtime=runtime, target_image=target_image)


def guard_compose_set(
    services: Iterable[str],
    *,
    runtime: str,
    infra_dir: Path,
    compose_argv: "Sequence[str] | Callable[[], Sequence[str]]",
    rows: Mapping[str, _se.EndpointRow],
    compose_file: Optional[Path] = None,
    deferral_report: Any = None,
    log_event: Optional[Callable[..., None]] = None,
    run: Optional[RunFn] = None,
    out: LogFn = print,
    db_path: Optional[Path] = None,
    during_update: bool = False,
) -> set[str]:
    """install.py step 5: the services of *services* compose may NOT touch.
    One :func:`guard_recreate` per named service (``--force-recreate`` applies
    to every named service, and compose recreates a stopped one whose config
    changed); each refusal prints why, is ledgered and logged."""
    refused: set[str] = set()
    project = _containers.compose_project_of(compose_file) if compose_file else None
    # Each guard projects infrastructure/.env from the WHOLE map, so the map
    # must carry every mount an earlier guard of this batch recorded — else
    # service B's projection is built from A's stale (NULL) row (W2R-01).
    # The caller's mapping is never mutated.
    current: dict[str, _se.EndpointRow] = dict(rows)
    for service in dict.fromkeys(services):
        g = guard_recreate(service, runtime=runtime, infra_dir=infra_dir,
                           compose_argv=compose_argv, row=current.get(service), rows=current,
                           run=run, project=project, db_path=db_path)
        if g.row is not None:
            current[service] = g.row
        compose_name_conflict(g, will_remove=False, during_update=during_update)
        for note in g.notes:
            out(f"  [data] {service}: {note}")
        if g.ok:
            if g.recorded:
                out(f"  [data] {service}: recorded its live data mount ({describe(g.mount)})")
            continue
        refused.add(service)
        out(f"  [refuse-recreate] {service}: {g.reason}. Left as it is — nothing removed.")
        if deferral_report is not None:
            deferral_report.add_entry(g.deferral_entry())
        if log_event is not None:
            log_event("5/10", "refuse-recreate", g.reason,
                      data={"service": service, "verdict": g.verdict})
    return refused


def compose_name_conflict(result: GuardResult, *, will_remove: bool,
                          during_update: bool = False) -> bool:
    """A live container under a name VCO's compose does not create (a
    historical alias, W2R-05) holds the data: compose would create the
    canonical container BESIDE it, on the same data. Unless the caller
    removes the alias first (*will_remove*), turn a passing verdict into
    ``REFUSE_UNKNOWN`` with that reason. Returns ``True`` when it refused.

    v0.2.111 P7: an Ollama-era container of the local model service gets its
    own reason and the ``local_models_switch_owed`` row
    (:mod:`vco_lib.local_models_switch` — only ``install.py --update`` makes
    that switch)."""
    live = result.live
    if not result.ok or live.state != LIVE_PRESENT or not live.ref or will_remove:
        return False
    if live.ref == _containers.canonical_name(result.service):
        return False
    from vco_lib import local_models_switch as _lms  # noqa: PLC0415

    if _lms.held_by_ollama_era(result.service, live.ref):
        result.verdict, result.reason = REFUSE_UNKNOWN, _lms.held_reason(
            live.ref, during_update=during_update)
        result.entry = _lms.switch_owed_entry(
            f"{result.service}: recreate refused — {result.reason}.")
        return True
    result.verdict, result.reason = REFUSE_UNKNOWN, (
        f"the {result.service} data is held by container '{live.ref}', a name VCO's compose "
        f"does not manage — composing {_containers.canonical_name(result.service)} beside it "
        "would run two containers on one data location")
    return True
