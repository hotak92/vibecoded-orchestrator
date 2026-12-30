# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""What VCO may do to the containers behind its three core services.

The launcher.db ``service_endpoints`` rows (``vco_lib.service_endpoints``)
say, per service, whether VCO's compose OWNS it (``vco_managed``), whether it
is somebody else's container VCO only starts and stops BY NAME
(``adopted_container``), or a URL with no lifecycle at all
(``adopted_external``). This module turns those rows into the lifecycle
decisions every caller acts on — the one home for them (A>B>C tier A: the
session hooks, the boot wrapper and install.py call it; the Rust watchdog and
launcher read the same rows):

* :func:`compose_services` — the ONLY services a compose invocation may name
  (plan invariant I1: a bare ``up -d`` does not exist anywhere, and an
  adopted service is never composed, recreated or removed);
* :func:`container_policies` / :func:`zombie_action` — per container, what to
  do when it is missing, stopped, or a podman zombie (running with a dead
  PID). A zombie ``vco_managed`` container is removed and re-created — by
  :func:`up_services` (the hooks' ``up`` verb), only after
  :func:`vco_lib.data_identity.guard_recreate` proved compose mounts its live
  data (v0.2.100 AD-4; a refusal removes nothing); a zombie
  ADOPTED container — or one whose service has NO row yet (ownership
  unknown) — only gets its orphan runtime state cleaned and a ``start`` —
  never ``rm``, because a compose re-create would bring it back on the
  installer's default (empty) volume;
* :func:`compose_up_args` — the ``up`` argv for an explicit service list
  (``--no-deps`` always: code_embed's ``depends_on: ollama`` must never create
  an Ollama-era container);
* :func:`migrate_managed_service` — a ``vco_managed`` service re-created
  WITH its data (plan invariant I2): code-embed's migration, and the port
  ``move`` of VCO's own Weaviate / local model server / code-embed. The live data mount
  is recorded in the row, projected into ``infrastructure/.env`` as the
  data-source knob, verified in the effective config (Python merge AND
  ``compose config``) before anything is stopped, and verified again on the
  new container after the up (same mount, the row's ports, the service
  answering — the same data inventory as before the recreate: Weaviate's
  class list, the local model server's model list); a mismatch refuses, or
  rolls back under the previous owner. :func:`migrate_code_embed` is its
  code-embed wrapper (install.py's entry).

CLI (the hooks and the boot wrapper)::

    python -m vco_lib.service_lifecycle plan --shell|--json [--required "a b"]
    python -m vco_lib.service_lifecycle compose-args --services "a b"
        [--build] [--gpu-mode gpu|cpu|unknown] --shell|--json
    python -m vco_lib.service_lifecycle up --services "a b" --compose-dir DIR
        [--recreate "a"] [--build] [--guard-only] [--compose-cmd CMD] [--runtime R] [--shell]
    python -m vco_lib.service_lifecycle session-reconcile [--timeout S] [--if-stale S] [--require-fresh]
    python -m vco_lib.service_lifecycle session-lock-path
    python -m vco_lib.service_lifecycle with-session-lock [--wait S] [--busy LINE] -- CMD...
    python -m vco_lib.service_lifecycle try-lock-fd FD
    python -m vco_lib.service_lifecycle supervise -- CMD...
    python -m vco_lib.service_lifecycle run-detached --hook H [--lock-wait S] [--busy LINE] -- CMD...
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from vco_lib import service_endpoints as _se
from vco_lib.local_model_server.api_key import LocalModelsKeyError
from vco_lib.loopback_address import CONNECT_LOOPBACK
from vco_lib.service_probe_http import open_probe
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "CACHE_DESTINATION",
    "ContainerPolicy",
    "MigrationResult",
    "compose_services",
    "compose_up_args",
    "container_policies",
    "lifecycle_plan",
    "migrate_code_embed",
    "migrate_managed_service",
    "run_session_hook_detached",
    "run_with_session_lock",
    "session_lock_path",
    "session_reconcile_fresh",
    "up_services",
    "zombie_action",
]

#: code_embed's model cache inside the container (the compose stanza's mount).
CACHE_DESTINATION = "/cache"

#: ``on_missing`` / ``on_zombie`` / ``on_stopped`` vocabularies.
MISSING_ACTIONS = ("compose", "report", "ignore")
ZOMBIE_ACTIONS = ("recreate", "start", "ignore")
STOPPED_ACTIONS = ("start", "ignore")

#: Every ``up`` VCO issues carries these, so a named service never pulls an
#: unnamed one in through ``depends_on``.
_UP_BASE = ("up", "-d")

RunFn = Callable[..., "subprocess.CompletedProcess[str]"]
LogFn = Callable[[str], None]
#: ``(url, timeout) -> parsed JSON body of a 200 answer, else None``.
FetchJsonFn = Callable[[str, float], Optional[dict]]


# ─── the compose service list (I1) ──────────────────────────────────────


def code_embed_out_of_stack(infra_dir: "Path | None" = None) -> bool:
    """v0.2.102 W6-B2: True when install's ``CODE_EMBED_IN_STACK`` marker
    (``infrastructure/.env``) says the code_embed container is NOT part of
    this install — no code graph uses CodeSage, or no GPU (the ONE decision,
    ``vco_lib.code_embed_serving.code_embed_in_stack``). An absent marker (a
    pre-v0.2.102 install) keeps the old behaviour: False."""
    from vco_lib.compose_env import read_code_embed_in_stack  # noqa: PLC0415

    if infra_dir is None:
        from vco_lib.python_exe import resolve_install_root  # noqa: PLC0415

        root = resolve_install_root()
        if root is None:
            return False
        infra_dir = root / "infrastructure"
    return read_code_embed_in_stack(infra_dir) is False


def compose_services(rows: Mapping[str, "_se.EndpointRow"]) -> list[str]:
    """The compose services VCO may bring up: ``vco_managed`` + ``enabled``
    rows, plus services with NO row (before the first reconcile, VCO's own
    stack is the default). Never an ``adopted_*`` service. Order: weaviate,
    ollama, code_embed. code_embed only when it is part of this install
    (:func:`code_embed_out_of_stack`)."""
    services = list(_se.plan(rows)["managed_services"])
    if "code_embed" in services and code_embed_out_of_stack():
        services.remove("code_embed")
    return services


def _enables_gpu_profile(argv: Sequence[str]) -> bool:
    """Does *argv* already enable the ``gpu`` compose profile
    (``--profile gpu`` or ``--profile=gpu``)?"""
    tokens = [str(t) for t in argv]
    for i, token in enumerate(tokens):
        if token == "--profile=gpu":
            return True
        if token == "--profile" and i + 1 < len(tokens) and tokens[i + 1] == "gpu":
            return True
    return False


def compose_up_args(
    services: Sequence[str],
    *,
    build: bool = False,
    force_recreate: bool = False,
    gpu_mode: str = "unknown",
    prefix: Sequence[str] = (),
) -> tuple[list[str], list[str]]:
    """``(args, dropped)``: the argv AFTER the compose prefix and ``-f``
    chain that brings up exactly *services*, and the services it had to drop.

    ``[]`` when nothing is left — the caller then runs NO compose command
    (an empty list must never become a bare ``up -d``). ``--no-deps`` is
    always present. code_embed is gated by the ``gpu`` compose profile, so
    naming it adds ``--profile gpu`` (podman-compose drops a profiled
    service it is not told to enable, even when named) — unless *prefix*,
    the argv these args will be appended to, already enables it (install.py
    adds it with the GPU overlay), so the profile appears exactly once. With
    ``gpu_mode="cpu"`` (the boot wrapper's CDI-timeout degrade) code_embed
    is dropped instead, as the whole-stack ``up`` without the profile always
    did. A name that is not a VCO service raises ``ValueError``."""
    if gpu_mode not in ("gpu", "cpu", "unknown"):
        raise ValueError(f"gpu_mode must be gpu|cpu|unknown, got {gpu_mode!r}")
    chosen: list[str] = []
    dropped: list[str] = []
    for service in services:
        if service not in _se.SERVICES:
            raise ValueError(f"{service!r} is not a VCO compose service ({', '.join(_se.SERVICES)})")
        if service in chosen:
            continue
        if service == "code_embed" and gpu_mode == "cpu":
            dropped.append(service)
            continue
        chosen.append(service)
    if not chosen:
        return [], dropped
    args: list[str] = []
    if "code_embed" in chosen and not _enables_gpu_profile(prefix):
        args += ["--profile", "gpu"]
    args += list(_UP_BASE)
    if build:
        args.append("--build")
    if force_recreate:
        args.append("--force-recreate")
    args.append("--no-deps")
    args += chosen
    return args, dropped


# ─── per-container policy (the zombie-recovery gate) ────────────────────


@dataclass(frozen=True)
class ContainerPolicy:
    """What lifecycle code may do to ONE container.

    ``service`` is ``""`` for a container named only by the user's
    ``VCT_REQUIRED_CONTAINERS`` that no row describes. ``mode`` is the row
    mode, or ``"unlisted"`` for such a container."""

    container: str
    service: str
    mode: str
    on_missing: str
    on_zombie: str
    on_stopped: str

    def to_json(self) -> dict[str, str]:
        return dataclasses.asdict(self)


_IGNORE = ("ignore", "ignore", "ignore")


def _policy_for(mode: str, enabled: bool, autostart: bool,
                present: bool = True) -> tuple[str, str, str]:
    if not present:
        # NO row (`service_registry_unavailable`, the window before the root
        # update records the rows, hooks rendered before install.py ran):
        # ownership is UNKNOWN — the container may be the legacy compose
        # project's, on a bind the installer's compose does not mount. A
        # missing one may be created (nothing exists to lose); an existing
        # one is at most STARTED by name — a zombie gets orphan-state cleanup
        # + start, never `rm` + re-create onto the installer's default volume.
        return ("compose", "start", "start")
    if mode == "vco_managed":
        return ("compose", "recreate", "start") if enabled else _IGNORE
    if mode == "adopted_container":
        # Started by name when VCO needs it; a zombie gets orphan-state
        # cleanup + start, NEVER rm; a missing one is reported, never
        # re-created (it is somebody else's).
        return ("report", "start", "start") if autostart else _IGNORE
    return _IGNORE


def container_policies(
    rows: Mapping[str, "_se.EndpointRow"],
    required: Optional[Sequence[str]] = None,
) -> list[ContainerPolicy]:
    """Every container lifecycle code looks at, with its policy.

    Without *required*: one entry per service that has a container (an
    ``adopted_external`` row has none). With *required* (the user's
    ``VCT_REQUIRED_CONTAINERS``): exactly those names, in that order — a
    name matching a service's container takes that service's policy; any
    other name is ``unlisted`` and is only ever STARTED (a missing one is
    reported), because VCO cannot know which compose service, if any, it
    belongs to."""
    p = _se.plan(rows)
    known: list[ContainerPolicy] = []
    for service in _se.SERVICES:
        entry = p["services"][service]
        container = str(entry.get("container") or "")
        if not container:
            continue
        on_missing, on_zombie, on_stopped = _policy_for(
            entry["mode"], bool(entry["enabled"]), bool(entry["autostart"]),
            bool(entry["present"]),
        )
        if service == "code_embed" and code_embed_out_of_stack():
            # Not part of this install (W6-B2): VCO neither creates nor
            # restarts it — a leftover container is left exactly as it is.
            on_missing = on_zombie = on_stopped = "ignore"
        known.append(ContainerPolicy(container, service, entry["mode"],
                                     on_missing, on_zombie, on_stopped))
    if required is None:
        return known
    by_name = {pol.container: pol for pol in known}
    out: list[ContainerPolicy] = []
    for name in required:
        name = name.strip()
        if not name or any(pol.container == name for pol in out):
            continue
        out.append(by_name.get(name) or ContainerPolicy(
            name, "", "unlisted", "report", "start", "start"))
    return out


def zombie_action(rows: Mapping[str, "_se.EndpointRow"], service: str) -> str:
    """``recreate`` | ``start`` | ``ignore`` for *service*'s zombie container."""
    for pol in container_policies(rows):
        if pol.service == service:
            return pol.on_zombie
    return "ignore"


def lifecycle_plan(
    rows: Mapping[str, "_se.EndpointRow"],
    required: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """:func:`vco_lib.service_endpoints.plan` plus the compose service list
    and the per-container policies — everything the hooks act on, from ONE
    read of the rows."""
    out = dict(_se.plan(rows))
    out["compose_services"] = compose_services(rows)
    out["containers"] = [pol.to_json() for pol in container_policies(rows, required)]
    return out


def lifecycle_shell_lines(p: Mapping[str, Any]) -> list[str]:
    """:func:`lifecycle_plan` as bash assignments: SE-1's POSIX lines, then
    ``VCO_COMPOSE_SERVICES`` and one bash ARRAY per policy column
    (``VCO_LC_CONTAINER`` / ``_SERVICE`` / ``_MODE`` / ``_ON_MISSING`` /
    ``_ON_ZOMBIE`` / ``_ON_STOPPED``, index-aligned; ``-`` for no service)."""
    lines = _se.plan_shell_lines(p)
    lines.append(f"VCO_COMPOSE_SERVICES={shlex.quote(' '.join(p['compose_services']))}")
    columns = ("container", "service", "mode", "on_missing", "on_zombie", "on_stopped")
    for column in columns:
        values = [str(c[column]) or "-" for c in p["containers"]]
        lines.append(f"VCO_LC_{column.upper()}=({' '.join(shlex.quote(v) for v in values)})")
    return lines


# ─── recreate a vco_managed service WITH its data (I2) ──────────────────


@dataclass
class MigrationResult:
    """What :func:`migrate_managed_service` did.

    ``status``: ``migrated`` (re-created under the installer project on the
    same data mount, answering on the row's port), ``not_needed`` (no
    container to re-create), ``refused`` (nothing was stopped — ``reason``
    says why), ``failed`` (something was stopped and the recreate did not
    verify; ``reason`` includes the rollback outcome)."""

    status: str = "not_needed"
    reason: str = ""
    mount: Optional[dict] = None
    lines: list[str] = field(default_factory=list)
    argv_log: list[list[str]] = field(default_factory=list)
    #: ledger rows the compose recovery owes (a refused heal), for the caller
    entries: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in ("migrated", "not_needed")


#: ``(host, port, timeout) -> bool`` — is a TCP port accepting connections.
TcpOpenFn = Callable[[str, int, float], bool]


def _default_fetch_json(url: str, timeout: float) -> Optional[dict]:
    try:
        with open_probe(url, timeout) as resp:  # a redirect is an error, never followed
            if int(resp.status) != 200:
                return None
            body = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except LocalModelsKeyError:
        raise  # v0.2.111 NETX: a missing key is a broken install, never "not answering"
    except Exception:  # noqa: BLE001 — every failure is "not answering (yet)"
        return None
    return body if isinstance(body, dict) else None


def _find_container(row: "_se.EndpointRow", runtime: str, run: RunFn) -> Optional[str]:
    """The row's service container that exists: the row's name, then every
    known name (canonical + historical aliases). Probed through *run*."""
    from vco_lib import containers as _containers  # noqa: PLC0415

    names: list[str] = []
    for name in [row.container_name or "", *_containers.all_known_names(row.service)]:
        if name and name not in names:
            names.append(name)
    for name in names:
        # v0.2.105: the ONE shared lookup (vco_lib.containers.container_id)
        # — the old `{{.Id}}` probe worked on podman too; the move is for
        # the one home, not a bug fix.
        if _containers.container_id(name, runtime, run=run) is not None:
            return name
    return None


def _mount_at(state: Any, destination: str) -> Any:
    for mount in getattr(state, "mounts", ()) or ():
        if mount.destination == destination:
            return mount
    return None


def _bind_holds_data(source: str) -> bool:
    path = Path(source)
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _compose_chain(infra: Path, need_gpu: bool, overlay: Optional[str]) -> list[Path]:
    """The ``-f`` chain the INSTALLER's compose runs for this migration (base +
    the GPU overlay when needed + present overrides). The mount that chain
    gives the service is NOT read here: :func:`vco_lib.data_identity.guard_recreate`
    asks the provider's own ``compose config`` render (one home for that
    question since v0.2.100 F-W2-13 — the Python merge this function used to
    re-read it from was a second, divergent answer)."""
    from vco_lib import service_adoption as _sa  # noqa: PLC0415

    env = _sa.infrastructure_env_for_substitution(infra)
    files, _cfg = _sa._compose_entrypoints(need_gpu, overlay, infra, env)
    return files


def _describe_mount(mount: Any, destination: str = CACHE_DESTINATION) -> str:
    if mount is None:
        return f"no {destination} mount"
    return f"{mount.kind} {mount.source}"


def _weaviate_classes(port: int, fetch: FetchJsonFn) -> Optional[frozenset[str]]:
    """The class names ``/v1/schema`` lists on *port*; ``None`` when it
    cannot be read (not answering, not JSON, no class list)."""
    body = fetch(f"http://{CONNECT_LOOPBACK}:{port}/v1/schema", 5.0)
    if not isinstance(body, dict):
        return None
    classes = body.get("classes")
    if classes is None:
        classes = []  # an empty schema
    if not isinstance(classes, list):
        return None
    return frozenset(str(c["class"]) for c in classes if isinstance(c, dict) and c.get("class"))


#: The local model server's model listing — the ONE constant (review round 2,
#: L1-L3), from the wire home.
from vco_lib.local_model_server.llamacpp import MODELS_LIST_PATH as _MODELS_LIST_PATH  # noqa: E402


def _ollama_models(port: int, fetch: FetchJsonFn) -> Optional[frozenset[str]]:
    """The VCO model ids the local model server on *port* lists AND can read
    (:func:`vco_lib.local_model_server.health.readable_models` — a preset
    model whose file the server cannot open does not count, so a recreate
    that lost the model store shows up as a changed list); ``None`` when it
    cannot be read (not answering, not JSON, no model list)."""
    from vco_lib.local_model_server.health import readable_models  # noqa: PLC0415

    return readable_models(fetch(f"http://{CONNECT_LOOPBACK}:{port}{_MODELS_LIST_PATH}", 5.0))


#: What proves a recreate kept the data, per service: the set of names it
#: lists before the recreate must be the set it lists after (the "same
#: inventory before/after" check — Weaviate's classes, the local model
#: server's readable models; code-embed's proof is the health window instead).
_INVENTORY_LABEL: dict[str, str] = {"weaviate": "class list", "local_models": "model list"}
#: Who the inventory belongs to, as a message names it.
_INVENTORY_OWNER: dict[str, str] = {"weaviate": "Weaviate", "local_models": "The local model server"}
_INVENTORY_PATH: dict[str, str] = {"weaviate": "/v1/schema", "local_models": _MODELS_LIST_PATH}


def _service_inventory(service: str, port: int, fetch: FetchJsonFn) -> Optional[frozenset[str]]:
    """:func:`_weaviate_classes` / :func:`_ollama_models` behind one name —
    the inventory a recreate of *service* must keep; ``None`` for code_embed
    (not applicable) or when it cannot be read."""
    if service == "weaviate":
        return _weaviate_classes(port, fetch)
    if service == "local_models":
        return _ollama_models(port, fetch)
    return None


def _inventory_problem(service: str, port: int, before: Optional[frozenset[str]],
                       fetch: FetchJsonFn) -> str:
    """``""`` when *service*'s inventory on *port* is readable and unchanged
    since *before*; else why it is not."""
    after = _service_inventory(service, port, fetch)
    if after is None:
        return (f"{_INVENTORY_OWNER[service]}'s {_INVENTORY_LABEL[service]} "
                f"({_INVENTORY_PATH[service]} on :{port}) could not be read")
    if before is not None and after != before:
        missing = ", ".join(sorted(before - after)) or "none"
        added = ", ".join(sorted(after - before)) or "none"
        return (f"{_INVENTORY_OWNER[service]}'s {_INVENTORY_LABEL[service]} changed across the "
                f"recreate (missing: {missing}; new: {added})")
    return ""


def _answer_problem(row: "_se.EndpointRow", fetch: FetchJsonFn, tcp_open: TcpOpenFn,
                    inventory_before: Optional[frozenset[str]]) -> str:
    """Why *row*'s service does not (yet) answer as itself on the row's
    port — ``""`` when it does. Weaviate: ready, gRPC reachable, and the
    SAME class list as before the recreate. The local model server:
    ``/v1/models`` answering AND the same readable models as before.
    code-embed: ``/health`` with the model
    loaded (an EMPTY cache would still be downloading — the window is the
    proof the cache came along)."""
    service, port = row.service, row.port
    base = f"http://{CONNECT_LOOPBACK}:{port}"
    if service == "weaviate":
        if fetch(f"{base}/v1/.well-known/ready", 2.0) is None:
            return f"Weaviate did not answer /v1/.well-known/ready on :{port}"
        grpc = _se.render_grpc_port(row)
        if not tcp_open(CONNECT_LOOPBACK, grpc, 2.0):
            return f"Weaviate's gRPC port :{grpc} is not reachable"
        return _inventory_problem(service, port, inventory_before, fetch)
    if service == "local_models":
        if fetch(f"{base}{_MODELS_LIST_PATH}", 2.0) is None:
            return f"the local model server did not answer {_MODELS_LIST_PATH} on :{port}"
        return _inventory_problem(service, port, inventory_before, fetch)
    body = fetch(f"{base}/health", 2.0)
    if isinstance(body, dict) and body.get("status") == "ok" and body.get("model_loaded", True):
        return ""
    return f"/health on :{port} did not report the model loaded"


def _wait_answering(row: "_se.EndpointRow", fetch: FetchJsonFn, tcp_open: TcpOpenFn,
                    inventory_before: Optional[frozenset[str]], timeout_s: float,
                    interval_s: float) -> str:
    """:func:`_answer_problem`, polled until it clears or *timeout_s* ends."""
    deadline = time.monotonic() + timeout_s
    while True:
        problem = _answer_problem(row, fetch, tcp_open, inventory_before)
        if not problem:
            return ""
        if time.monotonic() >= deadline:
            return f"{problem} within {int(timeout_s)} s"
        time.sleep(interval_s)


def _published_problem(row: "_se.EndpointRow", state: Any) -> str:
    """Does the container publish the row's port (and Weaviate's gRPC
    port)? ``""`` when it does."""
    from vco_lib import service_adoption as _sa  # noqa: PLC0415

    http = _sa.live_http_host_port(row.service, state)
    if http != str(row.port):
        return f"the new container publishes :{http or 'nothing'}, not :{row.port}"
    if row.service == "weaviate":
        grpc = str((getattr(state, "host_ports", None) or {}).get(_sa.WEAVIATE_GRPC_CONTAINER_PORT, ""))
        if grpc != str(_se.render_grpc_port(row)):
            return (f"the new container publishes gRPC :{grpc or 'nothing'}, "
                    f"not :{_se.render_grpc_port(row)}")
    return ""


def _default_commit(root: Path, db_path: Optional[Path]) -> Callable[[Sequence["_se.EndpointRow"]], Any]:
    def commit(rows: Sequence["_se.EndpointRow"]) -> Any:
        return _se.commit_rows(rows, orchestrator_root=root, db_path=db_path)
    return commit


def commit_without_mcp_registration(
    root: Path, db_path: Optional[Path] = None
) -> Callable[[Sequence["_se.EndpointRow"]], Any]:
    """A ``commit`` for a caller that registers the MCPs from the rows ITSELF.

    The installer's step [5b] seam: the run's own step-11 registration
    (unless ``--skip-mcp-registration``) is the only one, so the row commits
    a migration triggers must not spawn a second
    ``--register-default-mcps`` — the default registrar fires at
    ``commit_rows``'s ``apply_change`` step, twice per migration, rewriting
    ``~/.claude.json`` mid-step and logging failures on a first install
    where no launcher binary exists yet (v0.2.97 F6). Everything ELSE in
    the follow-up chain (infra ``.env``, re-projection) still runs. The
    reconcile shim passes the same seam via ``apply_kwargs``.
    """
    def commit(rows: Sequence["_se.EndpointRow"]) -> Any:
        return _se.commit_rows(
            rows, orchestrator_root=root, db_path=db_path,
            register_mcps=lambda _root: True)
    return commit


def migrate_managed_service(
    root: Path,
    row: "_se.EndpointRow",
    *,
    runtime: str = "podman",
    run: Optional[RunFn] = None,
    fetch: Optional[FetchJsonFn] = None,
    log: Optional[LogFn] = None,
    resolution: Optional[Any] = None,
    db_path: Optional[Path] = None,
    commit: Optional[Callable[[Sequence["_se.EndpointRow"]], Any]] = None,
    build: bool = True,
    health_timeout_s: float = 90.0,
    health_interval_s: float = 2.0,
    tcp_open: Optional[TcpOpenFn] = None,
) -> MigrationResult:
    """Re-create a ``vco_managed`` service under the installer's compose
    project, on the SAME data mount, answering where *row* says (plan §4c,
    §4g, invariant I2). The one home for every such recreate: code-embed's
    migration (foreign owner, stale image, port move) and the port move of
    VCO's own Weaviate / local model server.

    *row* is the service's row AS IT SHOULD END: its ``port`` (and, for
    Weaviate, ``grpc_port``) is where the new container must answer.

    1. The live container's data mount (``/var/lib/weaviate``,
       ``/root/.ollama``, ``/cache``) is read (inspect). No container →
       ``not_needed``. A code-embed rebuild that would not fit on the drive
       the engine stores images on
       (:func:`vco_lib.compose_image_prepull.build_space_shortfall`, v0.2.108)
       → ``refused``. No data mount, or a bind whose host path is
       missing/empty → ``refused``. The data inventory is read too (Weaviate's
       class list ``/v1/schema``, the local model server's ``/v1/models``);
       unreadable → ``refused``. The data proof is
       :func:`vco_lib.data_identity.guard_recreate` (v0.2.100 AD-4, the one
       home for every recreate): the live mount is recorded in the CURRENT
       row (``commit``; default ``service_endpoints.commit_rows``) when that
       row did not carry it (a recorded mount that differs from the live one
       refuses), and ``infrastructure/.env`` gets the data-source knob and
       *row*'s port keys (``compose_env.write_service_keys``).
    2. BEFORE anything is stopped: the provider's own ``compose config``
       (the guard) AND the installer's effective config (Python merge of the
       files on disk + ``.env``) must both mount that same ``(kind, source,
       destination)``. Anything else → ``refused``, ``.env`` restored,
       nothing touched.
    3. A container owned by another compose project: code-embed goes
       through ``service_adoption.adopt_services(services=("code_embed",))``
       (stop → rm the container only → up under the installer → verify →
       rollback under the owning invocation) — on its CURRENT port only (the
       adoption keeps the live port, so a port change is ``refused`` until
       it runs under the installer); a Weaviate is ``refused``
       (taking it over is the explicit ``hand-to-vco`` step, owner ruling
       Q2). One the installer already owns is re-created in
       place: ``up -d --force-recreate --no-deps <service>`` (``--build``
       for code-embed only — the others run images), through
       :func:`vco_lib.compose_recovery.compose_up_with_recovery` (a refused
       heal lands in ``MigrationResult.entries``).
    4. AFTER the up: the container carries the installer's project label,
       its data-mount key tuple is unchanged, it publishes *row*'s port(s),
       and the service answers as itself within *health_timeout_s*
       (Weaviate: ready + gRPC reachable + the SAME class list; the local
       model server: ``/v1/models`` answering with the SAME readable models; code-embed:
       ``/health`` with the model loaded). A
       failure restores ``infrastructure/.env`` and rolls back under the
       previous owner (the owning invocation for an adopted container; for
       an installer-owned one a re-up on the restored ``.env`` —
       ``--force-recreate`` when the ports moved, so it returns to them) and
       returns ``failed``.
    5. Only a verified recreate commits *row* (``commit``), which runs the
       ``apply_change`` follow-up chain (infra ``.env``, re-projection, MCP
       registration).
    """
    if row.backend == "native":
        raise ValueError(
            "migrate_managed_service takes a container-backed vco_managed row; "
            "native local_models has no container lifecycle"
        )
    from vco_lib import compose_env as _compose_env  # noqa: PLC0415
    from vco_lib import compose_provider as _cp  # noqa: PLC0415
    from vco_lib import compose_recovery as _cr  # noqa: PLC0415
    from vco_lib import containers as _containers  # noqa: PLC0415
    from vco_lib import data_identity as _di  # noqa: PLC0415
    from vco_lib import service_adoption as _sa  # noqa: PLC0415

    service = row.service
    if service not in _se.SERVICES or row.mode != "vco_managed":
        raise ValueError("migrate_managed_service takes a vco_managed row")
    run = run or subprocess.run  # type: ignore[assignment]
    fetch = fetch or _default_fetch_json
    if tcp_open is None:
        from vco_lib.service_detection import default_tcp_open as tcp_open  # noqa: PLC0415
    probe_tcp: TcpOpenFn = tcp_open
    say: LogFn = log or print
    root = Path(root)
    infra = root / "infrastructure"
    destination = _sa.CONTAINER_MOUNT_TARGETS[service]
    rebuild = bool(build) and service == "code_embed"
    tag = f"  [{service}]"
    result = MigrationResult()
    env_state: dict[str, Any] = {"restore": None}

    def restore_env() -> str:
        """``infrastructure/.env`` back to the rows as they were: *row*'s
        ports were written for the recreate and must not outlive a refusal
        or a rollback."""
        rows_before = env_state["restore"]
        if rows_before is None:
            return ""
        try:
            _compose_env.write_service_keys(infra, rows_before, runtime=runtime)
        except (OSError, ValueError) as exc:
            return f"; infrastructure/.env could NOT be restored ({exc})"
        return ""

    def refuse(why: str) -> MigrationResult:
        result.status, result.reason = "refused", why + restore_env()
        say(f"{tag} migration refused — nothing was stopped: {result.reason}")
        return result

    # 1. identity capture ---------------------------------------------------
    ref = _find_container(row, runtime, run)
    if ref is None:
        result.lines.append(f"{tag} no container to migrate; the next compose up creates it.")
        return result
    from vco_lib import local_models_switch as _lms  # noqa: PLC0415

    if _lms.held_by_ollama_era(service, ref):
        # v0.2.111 P7: a port move would remove the Ollama-era container and
        # compose an unprovisioned, unverified replacement — the switch is
        # install.py's. Refused before anything is written or stopped.
        return refuse(_lms.held_reason(ref))
    if rebuild:
        # v0.2.108 (A-021 for builds): the rebuild must fit on the drive the
        # engine stores images on — the one estimate, shared with install
        # step 5. It does not fit → refused before anything is written or
        # stopped: the container keeps its image, port and project. Unknown
        # (no readable size / free space) → the build runs as before.
        from vco_lib import compose_image_prepull as _pp  # noqa: PLC0415

        short = _pp.build_space_shortfall(service, runtime, run=run)
        if short is not None:
            return refuse(_pp.no_space_line(short, "building", runtime=runtime,
                                            then="try again"))
    live = _sa.live_service_state(ref, runtime, run)
    if live is None:
        return refuse(f"could not positively read container '{ref}' (inspect failed)")
    data = _mount_at(live, destination)
    if data is not None and data.kind == "bind" and not _bind_holds_data(data.source):
        return refuse(f"the data bind {data.source} is missing or empty on this host")
    inventory_before: Optional[frozenset[str]] = None
    live_port = _sa.live_http_host_port(service, live)
    if data is not None and service in ("weaviate", "local_models"):
        inventory_before = (_service_inventory(service, int(live_port), fetch)
                            if live_port.isdecimal() else None)
        if inventory_before is None:
            return refuse(
                f"{_INVENTORY_OWNER[service]}'s {_INVENTORY_LABEL[service]} could not be read on "
                f":{live_port or '?'} — without it the recreate could not be verified"
            )
    canonical = _containers.canonical_name(service)
    try:
        db_rows = dict(_se.load_rows(db_path))
    except Exception:  # noqa: BLE001 — unreadable ⇒ no recorded rows this run
        db_rows = {}
    prior = db_rows.get(service)
    recorded_mount = prior.data_mount if prior is not None else row.data_mount
    if prior is None:
        # No recorded row: the CURRENT endpoint is what the container
        # publishes — never *row*'s target port (that is what a refusal or a
        # rollback must restore away from).
        prior = row
        live_grpc = str(live.host_ports.get(_sa.WEAVIATE_GRPC_CONTAINER_PORT, ""))
        if live_port.isdecimal():
            prior = dataclasses.replace(prior, port=int(live_port))
        if service == "weaviate" and live_grpc.isdecimal():
            prior = dataclasses.replace(prior, grpc_port=int(live_grpc))
    commit_fn = commit or _default_commit(root, db_path)
    moved = live_port != str(row.port) or (
        service == "weaviate"
        and str(live.host_ports.get(_sa.WEAVIATE_GRPC_CONTAINER_PORT, ""))
        != str(_se.render_grpc_port(row)))

    # 2. pre-checks (nothing stopped yet) -----------------------------------
    if resolution is None:
        # The compose invocation + FORM decide the GPU overlay file; a caller
        # that did not resolve them gets the one resolver's answer (an
        # unresolvable runtime leaves it None: a GPU container then refuses).
        try:
            resolution = _containers.resolve()
        except Exception:  # noqa: BLE001 — a probe never fails the migration
            resolution = None
    compose_form = getattr(resolution, "compose_form", None) if resolution is not None else None
    compose_argv = [str(p) for p in (getattr(resolution, "compose", None) or [runtime, "compose"])]
    overlay = None
    if live.has_devices:
        # The overlay FILE follows the compose that parses it — the DETECTED
        # provider, never the bare form (v0.2.100 F-W1-13 / L1-F10); the
        # VENDOR follows the live devices, then the host's card (v0.2.104
        # R2 M2 — one rule, service_adoption.choose_gpu_vendor). A container
        # whose devices name BOTH vendors is refused: one chain carries one
        # overlay, and either would drop the other vendor's devices (R3 M1).
        vendor, vendor_refusal = _sa.choose_gpu_vendor(live.vendor_evidence())
        if vendor is None:
            return refuse(vendor_refusal)
        overlay = _cp.overlay_for_provider(
            _cp.detect(runtime, argv=compose_argv, run=run)
            or _cp.provider_from_form(compose_form, runtime=runtime), vendor, infra)
    if live.has_devices and (overlay is None or not (infra / overlay).is_file()):
        return refuse(
            f"the running service uses GPU devices but no GPU overlay matches the compose "
            f"'{compose_form}' — refusing rather than dropping the GPUs"
        )
    files = _compose_chain(infra, live.has_devices, overlay)
    if not files:
        return refuse(f"no usable compose file in {infra}")
    own_project = _containers.own_compose_project(root)
    chain: list[str] = []
    for path in files:
        chain += ["-f", str(path)]
    # The data proof — capture, record, project into .env, `compose config` —
    # is vco_lib.data_identity's (v0.2.100 AD-4: one home for every recreate).
    identity_base = dataclasses.replace(prior, container_name=prior.container_name or canonical)
    env_state["restore"] = {**db_rows, service: identity_base}
    guard = _di.guard_recreate(
        service, runtime=runtime, infra_dir=infra, compose_argv=compose_argv,
        row=dataclasses.replace(row, data_mount=recorded_mount,
                                container_name=row.container_name or canonical),
        rows=db_rows, record_row=identity_base, record=lambda r: commit_fn([r]),
        run=run, names=[ref], files=files, project=own_project)
    if guard.effective is not None and guard.effective.argv:
        result.argv_log.append(list(guard.effective.argv))
    for note in guard.notes:
        say(f"{tag} WARNING: {note}; projecting it into infrastructure/.env for this run")
    if guard.verdict == _di.NOTHING_TO_LOSE:
        result.lines.append(f"{tag} no container to migrate; the next compose up creates it.")
        return result
    if identity_base.data_mount is None and guard.live.mount is not None:
        # The live mount was just observed (and projected into .env): a
        # restore must never write the NULL row back over it (W2R-01).
        env_state["restore"] = {**db_rows, service: dataclasses.replace(
            identity_base, data_mount=dict(guard.live.mount))}
    if guard.verdict != _di.PRESERVES:
        return refuse(guard.reason)
    mount = dict(guard.mount or {})
    result.mount = mount
    data_key = _di.mount_key(mount)
    new_row = dataclasses.replace(row, data_mount=mount,
                                  container_name=row.container_name or canonical)
    env_state["restore"] = {**db_rows, service: dataclasses.replace(identity_base, data_mount=mount)}
    identity = _containers.compose_identity_of(ref, runtime, run=run)
    foreign = _containers.foreign_compose_identity(identity, own_project)
    if foreign is not None and service != "code_embed":
        return refuse(
            f"container '{ref}' {foreign} — re-creating it would take it over; "
            f"`python -m vco_lib.service_endpoints hand-to-vco --service {service}` is that "
            "explicit step"
        )
    if foreign is not None and moved:
        # The adoption keeps the live host port (its override pins it), so a
        # foreign container cannot be taken over AND moved in one recreate.
        return refuse(
            f"container '{ref}' {foreign} — it is first re-created under the installer on its "
            "current port (`python install.py --update` does that, with its cache); move it after"
        )
    described = _di.describe(mount)

    def after_problem() -> str:
        after = _sa.live_service_state(ref, runtime, run)
        if after is None:
            return f"could not re-read container '{ref}' after the up"
        after_data = _mount_at(after, destination)
        if _di.mount_key(after_data) != data_key:
            return (f"the new container mounts {_describe_mount(after_data, destination)} at "
                    f"{destination}, not {described}")
        return (_published_problem(new_row, after)
                or _wait_answering(new_row, fetch, probe_tcp, inventory_before,
                                   health_timeout_s, health_interval_s))

    def commit_final() -> MigrationResult:
        final = dataclasses.replace(new_row, verified_at=int(time.time() * 1000))
        try:
            commit_fn([final])
        except (_se.ServiceRegistryUnavailable, _se.InvalidEndpointRow) as exc:
            say(f"{tag} WARNING: re-created and verified on :{final.port}, but launcher.db could "
                f"not record it ({exc}); the next `python install.py --update` records it from "
                "the running container")
        result.status = "migrated"
        result.lines.append(f"{tag} re-created under '{own_project}' on {described}, "
                            f"answering on :{final.port}.")
        return result

    # 3. recreate ----------------------------------------------------------
    if foreign is not None:  # code_embed only (see above)
        say(f"{tag} {ref} {foreign}; moving it under '{own_project}' on the same {destination}")

        def fetch_status(url: str, timeout: float) -> Optional[int]:
            return 200 if fetch(url, timeout) is not None else None

        def verify_adopted(adopted_service: str, _host_port: str) -> str:
            return after_problem() if adopted_service == service else ""

        adoption = _sa.adopt_services(
            root, services=(service,), runtime=runtime, run=run, fetch=fetch_status,
            resolution=resolution, log=say,
            build_services=(service,) if rebuild else (),
            extra_verify=verify_adopted, commit_rows=commit, db_path=db_path,
        )
        result.argv_log.extend(adoption.argv_log)
        if isinstance(getattr(adoption, "entries", None), list):
            result.entries.extend(adoption.entries)
        if service in adoption.adopted:
            return commit_final()
        if service in adoption.failed:
            result.status = "failed"
            result.reason = adoption.failed[service] + restore_env()
            return result
        return refuse(adoption.refused.get(service, "the adoption did not run"))

    args, _dropped = compose_up_args([service], build=rebuild, force_recreate=True)
    up = [*compose_argv, *chain, "-p", own_project, *args]
    say(f"{tag} re-creating under '{own_project}' on {described} (:{new_row.port})")
    result.argv_log.append(list(up))
    problem = ""
    try:
        # The ONE compose-up-with-recovery home (v0.2.100 AD-3, F-W1-13):
        # first stderr kept, non-destructive drift healed, a refused heal
        # ledgered in result.entries.
        up_res = _cr.compose_up_with_recovery(
            up, cwd=str(infra), timeout=1800, runtime=runtime,
            provider=_cp.detect(runtime, argv=compose_argv, run=run),
            run=run, compose_run=run, log=say)
        result.entries.extend(_cr.deferral_entries(
            up_res, manual_cmd=_compose_env.manual_compose_command(up, cwd=infra)))
        if up_res.timed_out:
            problem = "compose up could not run: timed out"
        elif not up_res.ok:
            tail = (up_res.first_stderr or up_res.stderr or "").strip().splitlines()
            problem = "compose up failed: " + (tail[-1] if tail else f"exit {up_res.returncode}")
    except OSError as exc:
        problem = f"compose up could not run: {exc}"
    if not problem:
        after_identity = _containers.compose_identity_of(ref, runtime, run=run)
        if after_identity is None or after_identity.project != own_project:
            problem = f"container '{ref}' is not labelled project '{own_project}' after the up"
        else:
            problem = after_problem()
    if not problem:
        return commit_final()
    # Roll back under the previous owner — the installer itself — on the
    # restored .env, so the service is never left absent. When the ports
    # moved, --force-recreate brings it back to them (a provider that only
    # starts an existing container would otherwise leave it on the new port).
    env_note = restore_env()
    back_args, _ = compose_up_args([service], force_recreate=moved)
    back = [*compose_argv, *chain, "-p", own_project, *back_args]
    result.argv_log.append(list(back))
    try:
        from vco_lib.compose_env import compose_process_env

        res = run(back, capture_output=True, **_text_kwargs(), timeout=600, cwd=str(infra),
                  env=compose_process_env())
        rollback = "re-up under the installer project " + ("done" if res.returncode == 0 else "FAILED")
    except (subprocess.TimeoutExpired, OSError) as exc:
        rollback = f"re-up under the installer project could not run: {exc}"
    result.status, result.reason = "failed", f"{problem}; {rollback}{env_note}"
    say(f"{tag} migration FAILED: {result.reason}")
    return result


def migrate_code_embed(
    root: Path,
    row: "_se.EndpointRow",
    *,
    runtime: str = "podman",
    run: Optional[RunFn] = None,
    fetch: Optional[FetchJsonFn] = None,
    log: Optional[LogFn] = None,
    resolution: Optional[Any] = None,
    db_path: Optional[Path] = None,
    commit: Optional[Callable[[Sequence["_se.EndpointRow"]], Any]] = None,
    build: bool = True,
    health_timeout_s: float = 90.0,
    health_interval_s: float = 2.0,
) -> MigrationResult:
    """code-embed re-created with its cache (plan §4c) — install.py's entry
    when code-embed is foreign-owned or its image is stale. A thin wrapper:
    :func:`migrate_managed_service` is the one implementation."""
    if row.service != "code_embed" or row.mode != "vco_managed":
        raise ValueError("migrate_code_embed takes the code_embed row (always vco_managed)")
    return migrate_managed_service(
        root, row, runtime=runtime, run=run, fetch=fetch, log=log, resolution=resolution,
        db_path=db_path, commit=commit, build=build, health_timeout_s=health_timeout_s,
        health_interval_s=health_interval_s,
    )


# ─── `up`: the hooks' ONE guarded compose path (v0.2.100 AD-3/AD-4) ─────


@dataclass
class UpVerbResult:
    """What :func:`up_services` did. ``cleared``: services the data guard let
    through (and, unless ``guard_only``, composed); ``refused``: services
    left alone (never removed); ``composed``: ``True`` when compose ran and
    succeeded (``None`` when it did not run)."""

    cleared: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    composed: Optional[bool] = None
    entries: list = field(default_factory=list)

    @property
    def returncode(self) -> int:
        if self.composed is False:
            return 1
        return 3 if self.refused else 0


def up_services(
    services: Sequence[str],
    *,
    compose_dir: Path,
    compose_argv: Sequence[str],
    runtime: str,
    recreate: Sequence[str] = (),
    build: bool = False,
    guard_only: bool = False,
    protected_move: bool = False,
    rows: Optional[Mapping[str, "_se.EndpointRow"]] = None,
    db_path: Optional[Path] = None,
    run: Optional[RunFn] = None,
    out: LogFn = print,
    names: Optional[Sequence[str]] = None,
) -> UpVerbResult:
    """Bring up EXACTLY *services* from *compose_dir*, each one first cleared
    by :func:`vco_lib.data_identity.guard_recreate` (the recreate data proof).
    *recreate*: zombie containers VCO manages — removed (``rm --force``) only
    AFTER their guard passed, and only when the container holding the data is
    the service's CANONICAL one (v0.2.111 P7: one found under a historical
    alias is never removed — the guard's refusal stands), then re-created by
    the same compose call. *names*: the container names the guard probes
    (default: the row's, the canonical one and the aliases) — the switch-over
    of an Ollama-era install (:mod:`vco_lib.local_models_switch`) is the one
    caller that composes while the set-aside alias exists. A
    refused service is never removed, never composed. The compose call goes
    through :func:`vco_lib.compose_recovery.compose_up_with_recovery` (the one
    retry/heal home: ``--build`` is dropped only on positive "unsupported"
    evidence, a build failure is reported, a refused heal is ledgered).
    ``guard_only``: guard (and remove cleared zombies), but leave the compose
    call to the caller (the CDI-wait wrapper).

    v0.2.108: with *build*, a code_embed whose rebuild would not fit on the
    drive the engine stores images on
    (:func:`vco_lib.compose_image_prepull.build_space_shortfall`, the estimate
    install step 5 uses) is refused before its guard: never removed, never
    composed, one line naming need / free / where, and a
    ``service_image_no_disk_space`` entry. Unknown → it builds as before.

    v0.2.107 (audit C-1): a Weaviate whose recreate would change the version
    its live container runs is refused by the guard
    (``data_identity.REFUSE_VERSION``) — the container is never removed and
    never composed; it is STARTED BY NAME instead (a zombie the hook cleaned
    up runs again on its own version). The version changes only through
    :mod:`vco_lib.container_upgrade`, whose guard call alone passes
    *protected_move*. No ledger row from here: the update that owns the move
    records why it was not made (or the user switched it off)."""
    from vco_lib import code_embed_image as _cei  # noqa: PLC0415
    from vco_lib import compose_env as _compose_env  # noqa: PLC0415
    from vco_lib import compose_image_prepull as _pp  # noqa: PLC0415
    from vco_lib import compose_provider as _cp  # noqa: PLC0415
    from vco_lib import compose_recovery as _cr  # noqa: PLC0415
    from vco_lib import containers as _containers  # noqa: PLC0415
    from vco_lib import data_identity as _di  # noqa: PLC0415
    from vco_lib import tool_search_dirs as _tsd  # noqa: PLC0415

    _run = run or _tsd.run  # finds the runtime outside PATH too (v0.2.97 R9 H5)
    infra = Path(compose_dir)
    registry_error = ""
    if rows is None:
        try:
            rows = _se.load_rows(db_path)
        except Exception as exc:  # noqa: BLE001 — no rows: ownership is unknown (below)
            rows, registry_error = {}, str(exc) or type(exc).__name__
    files = _di.compose_files(infra)
    project = _containers.compose_project_of(files[0])
    result = UpVerbResult()
    # The batch map carries each guard's recorded mount into the NEXT
    # service's .env projection (W2R-01); the caller's mapping is not mutated.
    current: dict[str, "_se.EndpointRow"] = dict(rows)
    for service in dict.fromkeys(services):
        row = current.get(service)
        if row is not None and row.backend == "native":
            out(f"  [{service}] native endpoint — never composed or container-policed")
            result.refused.append(service)
            continue
        if row is not None and row.mode != "vco_managed":
            out(f"  [{service}] not VCO-managed ({row.mode}) — never composed")
            result.refused.append(service)
            continue
        if build and service in _pp.BUILT_SERVICES:
            # v0.2.108 (A-021 for builds): the same estimate as install step
            # 5. Does not fit → not built, not removed, not composed: the
            # container keeps running on its current image. Unknown → builds.
            short = _pp.build_space_shortfall(service, runtime, run=_run)
            if short is not None:
                out(f"  [{service}] " + _pp.no_space_line(
                    short, "building", runtime=runtime, then="run `python install.py --update`"))
                result.refused.append(service)
                result.entries.append(_pp.no_space_entry(
                    [short], runtime=runtime, rerun="python install.py --update"))
                continue
        g = _di.guard_recreate(service, runtime=runtime, infra_dir=infra, compose_argv=compose_argv,
                               row=row, rows=current, db_path=db_path, run=_run, files=files,
                               project=project, protected_move=protected_move, names=names)
        if g.row is not None:
            current[service] = g.row
        if registry_error and g.ok and g.live.state == _di.LIVE_PRESENT:
            # Ownership could not be read, and a container exists: whether VCO
            # may recreate it is not known — do nothing (W2R-09). A service
            # with no container at all may still be created.
            out(f"  [{service}] launcher.db could not be read ({registry_error}) and container "
                f"'{g.live.ref}' exists — whether VCO manages it is not known; left as it is.")
            result.refused.append(service)
            continue
        _di.compose_name_conflict(
            g, will_remove=service in recreate
            and g.live.ref == _containers.canonical_name(service))
        for note in g.notes:
            out(f"  [{service}] {note}")
        if g.verdict == _di.REFUSE_VERSION:
            name = g.live.ref
            try:
                started = _run([runtime, "start", name], capture_output=True, **_text_kwargs(),
                               timeout=120).returncode == 0
            except (subprocess.TimeoutExpired, OSError):
                started = False
            out(f"  [{service}] {name} is not recreated — a version move is made only by "
                "`python install.py --update`; "
                + ("started it by name instead." if started
                   else f"starting it by name failed too (`{runtime} start {name}`); fix that "
                        "(or check it with its owner), then run `python install.py --update` — "
                        "VCO recreates it only through that protected move."))
            result.refused.append(service)
            continue
        if not g.ok:
            out(f"  [{service}] recreate refused — {g.reason}. Left as it is; nothing removed.")
            result.refused.append(service)
            result.entries.append(g.deferral_entry())
            continue
        if g.recorded:
            out(f"  [{service}] recorded its live data mount ({_di.describe(g.mount)})")
        if service in recreate:
            name = g.live.ref or (row.container_name if row is not None else None) \
                or _containers.canonical_name(service)
            try:
                rm = _run([runtime, "rm", "--force", name], capture_output=True, **_text_kwargs(),
                          timeout=60)
                removed = rm.returncode == 0
            except (subprocess.TimeoutExpired, OSError):
                removed = False
            if not removed:
                out(f"  [{service}] could not remove the zombie container '{name}' — "
                    "manual cleanup required")
                result.refused.append(service)
                continue
            result.removed.append(name)
        result.cleared.append(service)
    if guard_only or not result.cleared:
        return result
    args, _dropped = compose_up_args(result.cleared, build=build)
    if not args:
        return result
    chain: list[str] = []
    for path in files:
        chain += ["-f", str(path)]
    argv = [*compose_argv, *chain, *(["-p", project] if project else []), *args]
    manual = _compose_env.manual_compose_command(argv, cwd=infra)
    up = _cr.compose_up_with_recovery(
        argv, cwd=str(infra), timeout=900, runtime=runtime,
        provider=_cp.detect(runtime, argv=compose_argv, run=_run),
        run=_run, compose_run=_run, log=out)
    result.entries.extend(_cr.deferral_entries(up, manual_cmd=manual))
    result.composed = up.ok
    if up.ok:
        out(f"Ran '{shlex.join(up.argv)}' in {infra}")
        if up.build_dropped:
            for line in _cei.build_rejected_lines(up.failure, _compose_env.manual_compose_command(up.argv), infra):
                out(line)
        return result
    shown = up.final_failure or up.failure
    if up.timed_out:
        out("  compose up timed out")
    for line in (up.first_stderr or up.stderr or "").strip().splitlines()[-5:]:
        out(f"  {line}")
    if shown is not None:
        out(f"  Cause: {shown.label}. {shown.remedy}")
    out(f"  Manual: {manual}")
    return result


def _cli_up(args: argparse.Namespace) -> int:
    services = _split_names(args.services) or []
    unknown = [s for s in services if s not in _se.SERVICES]
    if unknown:
        print(f"service_lifecycle: not VCO compose services: {' '.join(unknown)}", file=sys.stderr)
        return 2
    runtime = args.runtime
    # Split on whitespace exactly like the bash hooks' $COMPOSE_CMD word-splitting
    # — a Windows path keeps its backslashes. (This verb is also why the .ps1
    # hooks' own splitter `_lib/compose-invocation.ps1` was retired in v0.2.100:
    # they hand the whole string here instead of splatting it themselves.)
    compose_argv = (args.compose_cmd or "").split()
    if not runtime or not compose_argv:
        from vco_lib import containers as _containers  # noqa: PLC0415

        try:
            res = _containers.resolve()
        except Exception as exc:  # noqa: BLE001 — reported, nothing composed
            print(f"service_lifecycle up: no container runtime resolved ({exc})")
            return 1
        runtime = runtime or res.runtime
        compose_argv = compose_argv or [str(a) for a in (res.compose or [])]
    if not runtime or not compose_argv:
        print("service_lifecycle up: no container runtime / compose resolved; nothing composed")
        return 1
    result = up_services(
        services, compose_dir=Path(args.compose_dir), compose_argv=compose_argv,
        runtime=runtime, recreate=_split_names(args.recreate) or [], build=args.build,
        guard_only=args.guard_only, db_path=args.db_path)
    if result.entries:
        try:
            from vco_lib.deferral_emit import emit_entries  # noqa: PLC0415

            emit_entries(Path(args.compose_dir).resolve().parent, result.entries)
        except Exception as exc:  # noqa: BLE001 — the ledger is best-effort here; said
            print(f"  (UPDATE_DEFERRED.md not written: {exc})")
    if args.shell:
        for key, values in (("CLEARED", result.cleared), ("REFUSED", result.refused),
                            ("REMOVED", result.removed)):
            print(f"vco_up_{key.lower()}={shlex.quote(' '.join(values))}")
    return result.returncode


# ─── the session reconcile, bounded (the session hooks' emit site) ──────

#: The whole budget the session hook gives ``reconcile --phase session``.
#: The hook itself is registered ``async`` with a 15 s timeout; the plan,
#: the inspects and any compose call must still fit after this.
SESSION_RECONCILE_TIMEOUT_S = 8.0
#: TEST-ONLY seam: a JSON argv list that replaces the reconcile command.
#: Session reconcile PROBES the canonical ports (8081, 11435, …) — a hook
#: test that ran the real one would touch whatever service listens there,
#: so the suite pins this (tests/conftest.py) to a fake.
SESSION_RECONCILE_ARGV_ENV = "VCO_SESSION_RECONCILE_ARGV"


def session_reconcile_argv() -> list[str]:
    """``python -m vco_lib.service_endpoints reconcile --phase session
    --json`` with this interpreter — or the test seam's argv."""
    override = os.environ.get(SESSION_RECONCILE_ARGV_ENV, "").strip()
    if override:
        parsed = json.loads(override)
        if not (isinstance(parsed, list) and parsed and all(isinstance(t, str) for t in parsed)):
            raise ValueError(f"{SESSION_RECONCILE_ARGV_ENV} must be a JSON list of strings")
        return parsed
    return [sys.executable, "-m", "vco_lib.service_endpoints", "reconcile", "--phase", "session",
            "--json"]


# ─── the session-start serialisation (R7a F10) ──────────────────────────
#
# Two SessionStart hooks act on containers: `ensure-containers` (reconcile →
# plan → start / zombie recovery) and `verify-container-ports` (port-binding
# watchdog → zombie recovery). Both are `async`, so they ran CONCURRENTLY, and
# the watchdog read the plan without the reconcile that corrects it: it could
# `rm -f` + re-create a container on a stale row, or race ensure-containers'
# own recovery of the same zombie. Now both take ONE per-user lock around
# "reconcile → plan → act", and the reconcile runs once per window (a stamp),
# whichever hook gets there first.
#
# The lock is an OS advisory lock on a file under the VCT state dir. The bash
# hooks re-run themselves under `with-session-lock` (this module holds
# `flock(2)` on a NON-inheritable descriptor and runs the hook as its child —
# a descriptor the child inherited would outlive the hook in every `conmon` a
# `podman start` spawns); the PowerShell hooks hold a `FileShare.None`
# FileStream (.NET implements it with the same flock on Unix, a share-mode
# lock on Windows; its handle is not inherited either). The path is decided
# here only (:func:`session_lock_path`).
#
# The lock is released only after the work it guards has ended (R8 G3). The
# hook runner kills a hook at its registered `timeout`, and a first-session
# `compose up` outlives any budget a session hook can have — so the lock
# holder must never be the process that timeout reaches. `run-detached`
# starts the locked part DETACHED (`vco_lib.hook_supervisor.relay_detached`)
# and relays its output for at most SESSION_HOOK_RELAY_BUDGET_S[hook] —
# inside the registered timeout, whatever the lock wait, the reconcile and the
# compose cost — then leaves it running with the lock it holds. The holder
# (`with-session-lock` / `supervise`) runs the hook in its own process group
# (`hook_supervisor.run_supervised`): a SIGTERM / SIGINT / SIGHUP it does
# receive goes to that whole group, and the lock is released only after the
# child has exited (SIGKILL on the group after the grace). A hung child is
# bounded by SESSION_LOCK_MAX_RUN_S the same way.

#: Seconds a session reconcile's result stays fresh: a second hook (or a
#: second session) inside this window reads the rows it just corrected.
SESSION_RECONCILE_FRESH_S = 60.0
#: `session-reconcile --require-fresh`: the rows are NOT known to be current.
SESSION_RECONCILE_EXIT_STALE = 5
#: `try-lock-fd`: another process holds the lock. Its own code (EX_TEMPFAIL),
#: so a crashed interpreter (exit 1) never reads as "busy".
LOCK_FD_BUSY_EXIT = 75
#: Set for the hook re-run under `with-session-lock` (the hook's cue that it
#: holds the lock and must not re-run itself again).
SESSION_LOCK_HELD_ENV = "VCO_SESSION_LOCK_HELD"
#: Set for a hook re-run DETACHED by `run-detached` (the PowerShell hooks'
#: cue: take the lock in-process and act, never detach again).
SESSION_DETACHED_ENV = "VCO_SESSION_DETACHED"
#: Seconds each session hook's relay forwards the detached work's output
#: before it returns. Each is the hook's registered `timeout`
#: (`templates/settings.json.*.template`) minus room for what the hook does
#: in the foreground before it detaches (interpreter start-up; the watchdog's
#: unlocked detection pass) — a test holds every template to it.
SESSION_HOOK_RELAY_BUDGET_S: dict[str, float] = {
    "ensure-containers": 10.0,
    "verify-container-ports": 20.0,
}
#: The ceiling on the work run under the session lock: a hung `compose up`
#: must not hold the lock (and so every later session's recovery) forever.
#: Long enough for a first-session image build.
SESSION_LOCK_MAX_RUN_S = 3600.0


def session_lock_path() -> Path:
    """The per-user file both container hooks lock (created, with its
    directory, if missing)."""
    from vco_lib.paths import vct_root_dir  # noqa: PLC0415

    path = vct_root_dir() / "locks" / "container-session.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    return path


def session_stamp_path() -> Path:
    from vco_lib.paths import vct_root_dir  # noqa: PLC0415

    return vct_root_dir() / "locks" / "session-reconcile.stamp"


def acquire_session_lock_fd(fd: int, wait_s: float, *,
                            sleep: Callable[[float], None] = time.sleep,
                            clock: Callable[[], float] = time.monotonic) -> str:
    """``flock(LOCK_EX)`` on descriptor *fd*, polling for up to *wait_s*:
    ``acquired`` | ``timeout`` | ``unsupported`` (no ``fcntl`` — Windows,
    whose hooks lock in PowerShell)."""
    try:
        import fcntl  # noqa: PLC0415
    except ImportError:
        return "unsupported"
    deadline = clock() + max(0.0, wait_s)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "acquired"
        except BlockingIOError:
            if clock() >= deadline:
                return "timeout"
            sleep(0.2)
        except OSError:
            return "unsupported"


def run_with_session_lock(command: Sequence[str], *, wait_s: float, busy: str = "",
                          max_run_s: Optional[float] = SESSION_LOCK_MAX_RUN_S,
                          supervise: Optional[Callable[..., int]] = None,
                          out: LogFn = print) -> int:
    """Run *command* (a hook re-running itself) holding the session lock; the
    child gets ``VCO_SESSION_LOCK_HELD=1``. The lock descriptor is not
    inherited (PEP 446), so nothing the hook spawns can keep it, and it is
    released only after the child has exited: the child runs under
    :func:`vco_lib.hook_supervisor.run_supervised` (signals forwarded to its
    process group, bounded wait, *max_run_s* ceiling). Lock busy past
    *wait_s* → *busy* is printed and the hook is NOT run (exit 0: the other
    hook is acting on the same containers, and a session-start hook never
    fails the session). No ``fcntl`` → the hook runs unlocked."""
    from vco_lib.hook_supervisor import run_supervised  # noqa: PLC0415

    lock = session_lock_path()
    with open(lock, "a", encoding="utf-8") as fh:
        verdict = acquire_session_lock_fd(fh.fileno(), wait_s)
        if verdict == "timeout":
            if busy:
                out(busy)
            return 0
        env = dict(os.environ)
        env[SESSION_LOCK_HELD_ENV] = "1"
        return int((supervise or run_supervised)(list(command), env=env, max_run_s=max_run_s))


def detached_session_hook_argv(command: Sequence[str], *, lock_wait_s: Optional[float],
                               busy: str = "") -> list[str]:
    """What `run-detached` starts detached: *command* under the session lock
    (``with-session-lock``, the bash hooks) when *lock_wait_s* is given, else
    under the supervisor alone (``supervise``: the PowerShell hooks take the
    lock in-process)."""
    if lock_wait_s is None:
        return [sys.executable, "-m", "vco_lib.service_lifecycle", "supervise",
                "--", *command]
    return [sys.executable, "-m", "vco_lib.service_lifecycle", "with-session-lock",
            "--wait", f"{lock_wait_s:g}", "--busy", busy, "--", *command]


def run_session_hook_detached(hook: str, command: Sequence[str], *,
                              lock_wait_s: Optional[float], busy: str = "",
                              relay: Optional[Callable[..., int]] = None) -> int:
    """The foreground half of a session hook (R8 G3): start its locked part
    detached and relay the output for SESSION_HOOK_RELAY_BUDGET_S[*hook*]."""
    from vco_lib.hook_supervisor import relay_detached  # noqa: PLC0415

    if hook not in SESSION_HOOK_RELAY_BUDGET_S:
        raise ValueError(f"unknown session hook {hook!r} "
                         f"(known: {', '.join(sorted(SESSION_HOOK_RELAY_BUDGET_S))})")
    return int((relay or relay_detached)(
        detached_session_hook_argv(command, lock_wait_s=lock_wait_s, busy=busy),
        name=hook, budget_s=SESSION_HOOK_RELAY_BUDGET_S[hook],
        extra_env={SESSION_DETACHED_ENV: "1"},
    ))


def session_reconcile_fresh(max_age_s: float = SESSION_RECONCILE_FRESH_S, *,
                            now: Optional[float] = None) -> bool:
    """Did a session reconcile complete within *max_age_s*?"""
    try:
        mtime = session_stamp_path().stat().st_mtime
    except OSError:
        return False
    return (time.time() if now is None else now) - mtime <= max_age_s


def _stamp_session_reconcile() -> None:
    try:
        path = session_stamp_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{time.time():.3f}\n", encoding="utf-8")
    except OSError:
        pass  # best-effort: without a stamp the next hook simply reconciles again


def run_session_reconcile(
    *,
    timeout_s: float = SESSION_RECONCILE_TIMEOUT_S,
    argv: Optional[Sequence[str]] = None,
    run: Optional[RunFn] = None,
    on_complete: Optional[Callable[[], None]] = None,
) -> list[str]:
    """Run the session reconcile as a CHILD PROCESS with a hard time bound,
    and return the lines the session should see (usually none).

    A child, not an in-process call, because the bound must be enforceable:
    detection probes and ``podman ps`` can hang, and a thread cannot be
    stopped. On timeout only the direct child is killed (a grandchild — the
    MCP-registration refresh — finishes on its own). Soft-fail throughout:
    a timeout, a crash or unreadable output is one line, never an exception,
    and never blocks the hook. The reconcile itself writes its deferral
    entries (``service_endpoint_unreachable`` & co.) to UPDATE_DEFERRED.md;
    this only tells the session they exist."""
    try:
        command = list(argv) if argv is not None else session_reconcile_argv()
    except ValueError as exc:
        return [f"ensure-containers: service_endpoints reconcile not run: {exc}"]
    try:
        proc = (run or subprocess.run)(
            command, capture_output=True, **_text_kwargs(), timeout=timeout_s,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return [f"ensure-containers: service_endpoints reconcile did not finish within "
                f"{timeout_s:g} s — skipped this session; the next session retries it"]
    except OSError as exc:
        return [f"ensure-containers: service_endpoints reconcile could not run: {exc}"]
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-2:]
        return [f"ensure-containers: service_endpoints reconcile exited {proc.returncode}"
                + (": " + " / ".join(tail) if tail else "")]
    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError:
        return ["ensure-containers: service_endpoints reconcile printed no readable JSON"]
    if on_complete is not None:
        on_complete()  # the rows are now current (the stamp: R7a F10)
    entries = [str(e) for e in (payload.get("entries") or [])] if isinstance(payload, dict) else []
    if not entries:
        return []
    return [f"ensure-containers: service endpoints need attention: {', '.join(sorted(set(entries)))}"
            " — see UPDATE_DEFERRED.md in the orchestrator root"]


# ─── CLI ────────────────────────────────────────────────────────────────


def _cli_session_reconcile(args: argparse.Namespace) -> int:
    if args.if_stale is None or not session_reconcile_fresh(args.if_stale):
        for line in run_session_reconcile(timeout_s=args.timeout,
                                          on_complete=_stamp_session_reconcile):
            print(line)
    if args.require_fresh and not session_reconcile_fresh(
            args.if_stale if args.if_stale is not None else SESSION_RECONCILE_FRESH_S):
        return SESSION_RECONCILE_EXIT_STALE
    return 0


def _cli_session_lock_path(_args: argparse.Namespace) -> int:
    print(session_lock_path())
    return 0


def _cli_command(args: argparse.Namespace) -> list[str]:
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print(f"service_lifecycle {args.verb}: no command", file=sys.stderr)
    return command


def _cli_with_session_lock(args: argparse.Namespace) -> int:
    command = _cli_command(args)
    if not command:
        return 2
    return run_with_session_lock(command, wait_s=args.wait, busy=args.busy)


def _cli_try_lock_fd(args: argparse.Namespace) -> int:
    """``flock`` belongs to the open file, not to the process that asked for
    it, so the lock taken here stays with the calling shell's descriptor after
    this process exits. That is ``flock -n FD`` for a system that ships no
    ``flock`` command (macOS)."""
    busy = acquire_session_lock_fd(args.fd, 0.0) == "timeout"
    return LOCK_FD_BUSY_EXIT if busy else 0


def _cli_supervise(args: argparse.Namespace) -> int:
    from vco_lib.hook_supervisor import run_supervised  # noqa: PLC0415

    command = _cli_command(args)
    if not command:
        return 2
    return run_supervised(command, max_run_s=SESSION_LOCK_MAX_RUN_S)


def _cli_run_detached(args: argparse.Namespace) -> int:
    command = _cli_command(args)
    if not command:
        return 2
    return run_session_hook_detached(args.hook, command, lock_wait_s=args.lock_wait,
                                     busy=args.busy)


def _split_names(raw: Optional[str]) -> Optional[list[str]]:
    if raw is None:
        return None
    return [n for n in raw.split() if n]


def _cli_plan(args: argparse.Namespace) -> int:
    p = lifecycle_plan(_se.load_rows(args.db_path), _split_names(args.required))
    if args.json:
        print(json.dumps(p, indent=2, sort_keys=True))
    else:
        print("\n".join(lifecycle_shell_lines(p)))
    return 0


def _cli_compose_args(args: argparse.Namespace) -> int:
    try:
        up, dropped = compose_up_args(
            _split_names(args.services) or [], build=args.build, gpu_mode=args.gpu_mode,
        )
    except ValueError as exc:
        print(f"service_lifecycle: {exc}", file=sys.stderr)
        return 2
    for service in dropped:
        print(f"service_lifecycle: {service} dropped (gpu mode {args.gpu_mode})", file=sys.stderr)
    if args.json:
        print(json.dumps({"args": up, "dropped": dropped}))
    else:
        print(" ".join(shlex.quote(a) for a in up))
    return 0


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.service_lifecycle",
        description="What VCO may do to the containers behind its core services (from launcher.db rows).",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    p_plan = sub.add_parser("plan", help="compose service list + per-container policies")
    fmt = p_plan.add_mutually_exclusive_group(required=True)
    fmt.add_argument("--shell", action="store_true", help="bash assignments (arrays)")
    fmt.add_argument("--json", action="store_true")
    p_plan.add_argument("--required", default=None,
                        help="space-separated container names (VCT_REQUIRED_CONTAINERS)")
    p_plan.add_argument("--db-path", type=Path, default=None)
    p_plan.set_defaults(handler=_cli_plan)

    p_up = sub.add_parser("compose-args", help="the `up` argv for an explicit service list")
    fmt2 = p_up.add_mutually_exclusive_group(required=True)
    fmt2.add_argument("--shell", action="store_true", help="one shell-quoted line")
    fmt2.add_argument("--json", action="store_true")
    p_up.add_argument("--services", required=True, help="space-separated compose service names")
    p_up.add_argument("--build", action="store_true")
    p_up.add_argument("--gpu-mode", default="unknown", choices=("gpu", "cpu", "unknown"))
    p_up.set_defaults(handler=_cli_compose_args)

    p_upv = sub.add_parser(
        "up", help="bring up EXACTLY the named services, each cleared by the data-identity "
                   "guard first (zombies in --recreate removed only after it); exit 0 ok, "
                   "1 compose failed, 3 some refused")
    p_upv.add_argument("--services", required=True, help="space-separated compose service names")
    p_upv.add_argument("--recreate", default=None,
                       help="space-separated services whose (zombie) container is removed first")
    p_upv.add_argument("--build", action="store_true")
    p_upv.add_argument("--guard-only", action="store_true",
                       help="guard (and remove cleared zombies) only; the caller composes")
    p_upv.add_argument("--compose-dir", required=True, type=Path,
                       help="the orchestrator's infrastructure/ directory")
    p_upv.add_argument("--compose-cmd", default=None, help="the compose command (e.g. 'podman compose')")
    p_upv.add_argument("--runtime", default=None, choices=("podman", "docker"))
    p_upv.add_argument("--shell", action="store_true",
                       help="end with vco_up_cleared/refused/removed shell assignments")
    p_upv.add_argument("--db-path", type=Path, default=None)
    p_upv.set_defaults(handler=_cli_up)

    p_rec = sub.add_parser(
        "session-reconcile",
        help="`service_endpoints reconcile --phase session --json`, time-bounded; exits 0 "
             "(or 5 with --require-fresh when the rows are not known to be current)")
    p_rec.add_argument("--timeout", type=float, default=SESSION_RECONCILE_TIMEOUT_S)
    p_rec.add_argument("--if-stale", type=float, default=None, metavar="SECONDS",
                       help="skip when a session reconcile completed within SECONDS")
    p_rec.add_argument("--require-fresh", action="store_true",
                       help="exit 5 unless a session reconcile completed within the window")
    p_rec.set_defaults(handler=_cli_session_reconcile)

    p_lp = sub.add_parser("session-lock-path",
                          help="the per-user file the container session hooks lock")
    p_lp.set_defaults(handler=_cli_session_lock_path)

    p_lock = sub.add_parser(
        "with-session-lock",
        help="run a container hook holding the per-user session lock (busy past --wait: "
             "print --busy and run nothing)")
    p_lock.add_argument("--wait", type=float, default=20.0)
    p_lock.add_argument("--busy", default="", help="the line printed when the lock stays busy")
    p_lock.add_argument("command", nargs=argparse.REMAINDER)
    p_lock.set_defaults(handler=_cli_with_session_lock)

    p_fd = sub.add_parser(
        "try-lock-fd",
        help="lock the calling shell's open descriptor FD without waiting; "
             f"exit {LOCK_FD_BUSY_EXIT} = another process holds it, 0 = held (or "
             "this system has no such lock)")
    p_fd.add_argument("fd", type=int)
    p_fd.set_defaults(handler=_cli_try_lock_fd)

    p_sup = sub.add_parser(
        "supervise",
        help="run a command in its own process group, forwarding SIGTERM/SIGINT/SIGHUP to it "
             "and returning only once it has exited")
    p_sup.add_argument("command", nargs=argparse.REMAINDER)
    p_sup.set_defaults(handler=_cli_supervise)

    p_det = sub.add_parser(
        "run-detached",
        help="a session hook's foreground half: start CMD detached (under the session lock "
             "with --lock-wait) and relay its output within the hook's budget")
    p_det.add_argument("--hook", required=True, choices=sorted(SESSION_HOOK_RELAY_BUDGET_S))
    p_det.add_argument("--lock-wait", type=float, default=None, metavar="SECONDS",
                       help="take the session lock (waiting up to SECONDS) around CMD")
    p_det.add_argument("--busy", default="", help="the line printed when the lock stays busy")
    p_det.add_argument("command", nargs=argparse.REMAINDER)
    p_det.set_defaults(handler=_cli_run_detached)

    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":  # pragma: no cover - CLI entry
    sys.exit(_main())
