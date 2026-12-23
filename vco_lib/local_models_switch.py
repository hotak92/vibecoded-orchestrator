# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The switch of an Ollama-era install to the local model server (v0.2.111 P7).

v0.2.111 renamed the local model service ``ollama`` → ``local_models`` and its
container ``vco_ollama`` → ``vco_local_models`` (``vco_lib.containers``;
``vco_ollama`` is the first historical alias). An install that ran an earlier
release still has ``vco_ollama`` — the Ollama image, holding the embedding
model blobs in its ``/root/.ollama`` store. Only ``python install.py --update``
replaces it (step ``[5d/10]``, :func:`switch_over`); every automatic path (the
session hooks' compose, the hub watchdog's heal, a port move) refuses while it
exists and touches nothing (:func:`held_by_ollama_era` — read by
:func:`vco_lib.data_identity.compose_name_conflict` and
:func:`vco_lib.service_lifecycle.migrate_managed_service`).

The order is binding: nothing is stopped before the new container's files are
in place, the old container is STOPPED (never removed) before the compose, and
removed only after the new one is verified through the production clients.
Any failure after the stop rolls back: ``vco_local_models`` is removed (it
holds no data — ``/models`` is a host directory, the store is mounted
read-only), ``vco_ollama`` is started again BY NAME and the row is restored.

1. the container-session lock (:func:`vco_lib.service_lifecycle.session_lock_path`);
2. the watchdog pause marker under BOTH names (``ollama`` for a hub older than
   this release, ``local_models``) — removed at the end unless the user had
   the service paused (:mod:`vco_lib.watchdog_pause`);
3. the data mount recorded through :func:`vco_lib.data_identity.guard_recreate`
   (only ``vco_ollama`` probed): the row now carries the live ``/root/.ollama``
   mount, and compose would mount exactly it — else stop, nothing touched;
4. the row's ``container_name`` → ``vco_local_models`` (``commit_rows``:
   ``write_rows`` + ``apply_change``);
5. the plan's model files provisioned with no server up — an EMBEDDING model
   missing stops here, before anything is stopped; a chat model is not
   load-bearing;
6. ``<runtime> stop vco_ollama``;
7. ``compose up local_models`` (:func:`vco_lib.service_lifecycle.up_services`,
   only ``vco_local_models`` probed);
8. ``/v1/models`` answers, then verify (:func:`verify`);
9. ``<runtime> rm vco_ollama`` (the container only — never its data or image),
   ``app_state[local_models.switched_from]``.

A ``vco_ollama`` another compose project made (the legacy ``vibecoded`` home
in ``claude_mcp_servers/``), or one with no compose labels, is never touched:
the step refuses with ``local_models_switch_owed``. A container named only
``ollama`` / ``ollama_claude`` is never stopped (a user's own container may
carry those names): step 5's guard refuses composing beside it, with the same
row (:func:`held_reason`). Idempotent: after a switch no ``vco_ollama`` exists
(``not_needed``); after a rollback it exists again and the next update repeats
the step.

Imports the stdlib and ``vco_lib`` only — install.py runs this in its own
interpreter, which is never re-exec'd into the venv, so the shipped clients of
:func:`production_clients` (they need ``requests``) run as children of the
root venv's interpreter; every engine call goes through the injectable ``run``.
"""
from __future__ import annotations

import contextlib
import math
import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import (Any, Callable, ContextManager, Iterator, Mapping, MutableMapping, Optional,
                    Sequence)

from vco_lib import containers as _containers
from vco_lib import watchdog_pause as _pause
from vco_lib.deferral_report import DeferralEntry
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "CID_INCOMPLETE",
    "CID_OWED",
    "NEW_CONTAINER",
    "OLD_CONTAINER",
    "STEP",
    "Clients",
    "SwitchResult",
    "held_by_ollama_era",
    "held_reason",
    "install_step",
    "prepare_models_mount",
    "production_clients",
    "switch_over",
    "switch_owed_entry",
    "verify",
]

SERVICE = "local_models"
#: The Ollama-era container the step replaces (the first historical alias).
OLD_CONTAINER = "vco_ollama"
NEW_CONTAINER = _containers.canonical_name(SERVICE)
#: install.py's step label and resume-ledger key ("5c/10" is the secrets README).
STEP = "5d/10"
CID_INCOMPLETE = "local_models_migration_incomplete"
CID_OWED = "local_models_switch_owed"
#: Written on success: ``ollama@<UTC iso>``.
SWITCHED_FROM_KEY = "local_models.switched_from"
#: The pause marker names held for the switch: a hub older than this release
#: reads ``ollama``, the current one ``local_models``.
PAUSED_SERVICES = (SERVICE,)

NOT_NEEDED = "not_needed"
SWITCHED = "switched"
#: Nothing was stopped, started, removed or composed (``local_models_switch_owed``).
REFUSED = "refused"
#: Stopped before ``vco_ollama`` was stopped; the row is as it was.
NOT_ATTEMPTED = "not_attempted"
ROLLED_BACK = "rolled_back"

LOCK_WAIT_S = 120.0
STOP_TIMEOUT_S = 120
RM_TIMEOUT_S = 60
#: How long a rolled-back ``vco_ollama`` gets to answer ``/v1/models`` again.
ROLLBACK_READY_S = 60.0
SAMPLE_EMBED_TEXT = "VibeCoded Orchestrator: verifying the local model server after the switch."

_WHAT_IS_OFF = ("v0.2.111 clients speak only to the local model server: knowledge-graph search, "
                "embeddings and local summaries stay off until `python install.py --update` "
                "completes the switch.")

RunFn = Callable[..., Any]
LogFn = Callable[[str], None]


# ─── the Ollama-era container, for every automatic path ────────────────────


def held_by_ollama_era(service: str, ref: str) -> bool:
    """True when *ref* — the live container holding *service*'s data — is an
    Ollama-era container of the local model service (one of its historical
    aliases). Every automatic path then refuses and touches nothing."""
    return service == SERVICE and bool(ref) and ref in _containers.HISTORICAL_ALIASES[SERVICE]


def held_reason(ref: str, *, during_update: bool = False) -> str:
    """Why composing the local model service is refused while *ref* holds its
    data (``ref`` per :func:`held_by_ollama_era`). An update already running
    names the step that did not finish, not the command the user just ran."""
    if during_update:
        # Step 5d replaces only vco_ollama, and skips entirely when the rows
        # are pinned: name what holds the location, never "5d did not complete"
        # for a container 5d never acts on.
        if ref == OLD_CONTAINER:
            return (f"the Ollama-era container '{ref}' still holds the data location: the switch "
                    "to the local model server (step 5d) did not replace it in this run, so "
                    "step 5 cannot compose its replacement; the local_models_migration_incomplete "
                    "entry in UPDATE_DEFERRED.md says why when step 5d ran")
        return (f"the container '{ref}' (a name Ollama-era installs used) holds the data location; "
                "VCO never stops a container under that name, which may be your own — stop or "
                "remove it yourself")
    if ref == OLD_CONTAINER:
        return (f"the Ollama-era container '{ref}' still holds the data location; the switch is "
                "made only by `python install.py --update`")
    return (f"the container '{ref}' (a name Ollama-era installs used) holds the data location; VCO "
            "never stops a container under that name, which may be your own — stop or remove it "
            "yourself, then run `python install.py --update`")


def switch_owed_entry(detected: str) -> DeferralEntry:
    return DeferralEntry(
        condition_id=CID_OWED,
        title="The switch to the local model server is owed",
        detected=detected,
        why_deferred=("The local model server was not composed, because an Ollama-era container "
                      "holds its data location; nothing was started, removed or composed. "
                      + _WHAT_IS_OFF),
        command_to_apply="python install.py --update",
        severity="warning",
    )


def _incomplete_entry(detected: str) -> DeferralEntry:
    return DeferralEntry(
        condition_id=CID_INCOMPLETE,
        title="The switch to the local model server did not complete",
        detected=detected,
        why_deferred=(f"install.py step [{STEP}] stopped and left the Ollama-era container "
                      f"'{OLD_CONTAINER}' with its data untouched. " + _WHAT_IS_OFF),
        command_to_apply="python install.py --update",
        severity="warning",
    )


# ─── results and clients ───────────────────────────────────────────────────


@dataclass
class SwitchResult:
    outcome: str
    detail: str = ""
    entries: list = field(default_factory=list)
    #: the ``local_models`` row a switch left recorded (``None``: unchanged)
    row: Any = None


@dataclass
class Clients:
    """The production clients the verification speaks through (install.py
    wires them; tests pass fakes).

    ``embed(model)``: one real embedding of :data:`SAMPLE_EMBED_TEXT` by that
    model (``LlamaServerBackend``); ``kg_query()`` / ``summary()``:
    ``(passed, detail)`` of ONE knowledge-graph query on the orchestrator
    root's collection and ONE local-tier summary — ``summary`` is ``None``
    when this machine has no local summary model; ``http``: the
    ``/v1/models`` layer of :mod:`vco_lib.local_models_ops` (``None``: urllib)."""

    embed: Callable[[str], Sequence[float]]
    kg_query: Callable[[], "tuple[bool, str]"]
    summary: Optional[Callable[[], "tuple[bool, str]"]] = None
    http: Any = None


# ─── engine helpers ────────────────────────────────────────────────────────


def _engine(run: RunFn, runtime: str, *args: str, timeout: int) -> "tuple[bool, str]":
    """``(ok, stderr tail)`` of one ``<runtime> <args…>`` call."""
    try:
        res = run([runtime, *args], capture_output=True, **_text_kwargs(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    tail = " ".join(((getattr(res, "stderr", "") or "").strip().splitlines() or [""])[-1:])
    return getattr(res, "returncode", 1) == 0, tail


def _compose_identity(entry: Mapping[str, Any]) -> Optional["_containers.ComposeIdentity"]:
    """The compose identity in an inspect entry's labels (``None``: no project
    label — not created by compose)."""
    labels = ((entry.get("Config") or {}).get("Labels") or {}) if isinstance(entry, Mapping) else {}
    project = str(labels.get(_containers.COMPOSE_PROJECT_LABEL) or "").strip()
    if not project:
        return None
    return _containers.ComposeIdentity(
        project=project,
        working_dir=str(labels.get(_containers.COMPOSE_WORKING_DIR_LABEL) or ""),
        config_files=str(labels.get(_containers.COMPOSE_CONFIG_FILES_LABEL) or ""),
    )


def publishers(port: int, runtime: str, *, run: RunFn) -> Optional[list[str]]:
    """The running containers that publish host *port* (``None``: the engine
    could not list them)."""
    try:
        res = run([runtime, "ps", "--format", "{{.Names}}\t{{.Ports}}"],
                  capture_output=True, **_text_kwargs(), timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if getattr(res, "returncode", 1) != 0:
        return None
    needle = f":{port}->"
    out: list[str] = []
    for line in (getattr(res, "stdout", "") or "").splitlines():
        name, _, ports = line.partition("\t")
        if needle in ports and name.strip():
            out.append(name.strip())
    return out


@contextlib.contextmanager
def _session_lock(wait_s: float = LOCK_WAIT_S) -> Iterator[str]:
    """Hold the container-session lock the session hooks take:
    ``acquired`` | ``timeout`` | ``unsupported`` (no ``fcntl`` — run
    unlocked, as the hook runner does)."""
    from vco_lib import service_lifecycle as _sl  # noqa: PLC0415

    with open(_sl.session_lock_path(), "a", encoding="utf-8") as fh:
        yield _sl.acquire_session_lock_fd(fh.fileno(), wait_s)


# ─── verification (step 8) ─────────────────────────────────────────────────


def _vector_problem(model: str, vector: Sequence[float]) -> Optional[str]:
    from vco_lib.local_model_server import registry  # noqa: PLC0415

    values = list(vector or ())
    if not values:
        return f"{model}: the embedding is empty"
    if not all(math.isfinite(v) for v in values):
        return f"{model}: the embedding has non-finite values"
    if math.sqrt(sum(v * v for v in values)) == 0.0:
        return f"{model}: the embedding has a zero norm"
    spec = registry.lookup(model)
    if spec is not None and spec.dim and len(values) != spec.dim:
        return f"{model}: the embedding has {len(values)} dimensions, not {spec.dim}"
    return None


def verify(base_url: str, *, readable: Sequence[str], embedders: Sequence[str], clients: Clients,
           port: int, runtime: str, run: RunFn) -> list[str]:
    """Every reason the new server is not proven, ``[]`` when it is:
    ``/v1/models`` lists every provisioned model readable; ONE real embed per
    embedding model (finite, non-zero, the registry's dimension); ONE KG
    query; ONE local summary (when this machine has the tier); exactly
    ``vco_local_models`` publishes the service port."""
    from vco_lib import local_models_ops as _op  # noqa: PLC0415

    problems: list[str] = []
    try:
        _present, missing = _op.verify_present(base_url, readable, http=clients.http)
    except (OSError, ValueError) as exc:
        missing, problems = [], [f"/v1/models could not be read ({exc})"]
    if missing:
        problems.append("/v1/models does not list as readable: " + ", ".join(missing))
    for model in embedders:
        try:
            why = _vector_problem(model, clients.embed(model))
        except Exception as exc:  # noqa: BLE001 — any client failure is a failed check
            why = f"{model}: the embed failed ({type(exc).__name__}: {exc})"
        if why:
            problems.append(why)
    checks = [("the knowledge-graph query", clients.kg_query)]
    if clients.summary is not None:
        checks.append(("the local summary", clients.summary))
    for label, check in checks:
        try:
            ok, detail = check()
        except Exception as exc:  # noqa: BLE001 — any client failure is a failed check
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        if not ok:
            problems.append(f"{label} failed ({detail})")
    who = publishers(port, runtime, run=run)
    if who != [NEW_CONTAINER]:
        problems.append(f"port {port} is published by "
                        + ("an unknown set of containers (the engine did not list them)"
                           if who is None else (", ".join(who) or "no container"))
                        + f", not by {NEW_CONTAINER} alone")
    return problems


# ─── the step ──────────────────────────────────────────────────────────────


def _native_result(rows: Mapping[str, Any]) -> Optional[SwitchResult]:
    """``NOT_NEEDED`` when the recorded ``local_models`` row is native: a
    native process the hub supervises has no container to switch, so no
    container is inspected, locked, stopped, removed or composed and no state
    is written. ``None`` for a container-backed (or absent) row."""
    row = rows.get(SERVICE)
    if row is None or getattr(row, "backend", "container") != "native":
        return None
    return SwitchResult(NOT_NEEDED, f"the {SERVICE} row is native (a process the hub "
                                    "supervises, not a container) — no container to switch")


def switch_over(
    root: Path,
    *,
    runtime: str,
    rows: Mapping[str, Any],
    compose_argv: "Sequence[str] | Callable[[], Sequence[str]]",
    plan: Any,
    clients: Clients,
    ready_timeout_s: float,
    run: Optional[RunFn] = None,
    db_path: Optional[Path] = None,
    vct_root: Optional[Path] = None,
    commit: Optional[Callable[[Sequence[Any]], Any]] = None,
    guard: Optional[Callable[[Any, Mapping[str, Any]], Any]] = None,
    compose: Optional[Callable[[Mapping[str, Any]], Any]] = None,
    provisioner: Optional[Callable[[str], None]] = None,
    lock: Optional[Callable[[], ContextManager[str]]] = None,
    out: LogFn = print,
) -> SwitchResult:
    """Step ``[5d/10]`` (module doc). *rows*: step [5b]'s rows; *plan*: the
    machine's :class:`~vco_lib.embedding_pull_plan.PullPlan` (``embedding``
    are load-bearing, ``inference`` not); *compose_argv* may be a callable,
    resolved only once there is a switch to make. The seams default to production:
    ``commit`` → ``commit_rows`` without a second MCP registration,
    ``guard`` → ``guard_recreate`` probing only ``vco_ollama``, ``compose`` →
    ``up_services`` probing only ``vco_local_models``, ``provisioner`` →
    ``provision_wire.machine_provisioner``, ``lock`` → the session lock."""
    from vco_lib import tool_search_dirs as _tsd  # noqa: PLC0415

    native = _native_result(rows)
    if native is not None:
        return native
    root = Path(root)
    _run: RunFn = run or _tsd.run
    entry, verdict, detail = _containers.inspect_container_entry(OLD_CONTAINER, runtime, run=_run)
    if verdict == "not_found":
        return SwitchResult(NOT_NEEDED, f"no {OLD_CONTAINER} container")
    if verdict != "exists" or entry is None:
        return _not_attempted(out, f"container '{OLD_CONTAINER}' could not be inspected "
                                   f"({detail or verdict})")
    foreign = _containers.foreign_compose_identity(_compose_identity(entry),
                                                   _containers.own_compose_project(root))
    if foreign is not None:
        why = (f"container '{OLD_CONTAINER}' {foreign} — VCO does not stop, remove or compose over "
               "a container another compose project made")
        out(f"  [{STEP}] refused: {why}. Nothing was stopped, started, removed or composed.")
        return SwitchResult(REFUSED, why, [switch_owed_entry(
            f"{why}. Stop it with the compose project that made it (or remove it yourself), "
            "then run `python install.py --update`.")])
    row = rows.get(SERVICE)
    if row is None or getattr(row, "mode", None) != "vco_managed":
        return _not_attempted(out, f"the {SERVICE} row is "
                                   + ("not recorded" if row is None else f"{row.mode}")
                                   + " — the switch needs VCO's own row")
    with (lock or _session_lock)() as held:
        if held == "timeout":
            return _not_attempted(out, "another VCO session holds the container-session lock "
                                       f"after {LOCK_WAIT_S:.0f}s")
        paused_before = {n: _pause.is_service_paused(n, vct_root) for n in PAUSED_SERVICES}
        try:
            for name in PAUSED_SERVICES:
                _pause.create_pause_marker(name, vct_root)
        except OSError as exc:
            _unpause(paused_before, vct_root, out)
            return _not_attempted(out, f"the watchdog pause marker could not be written ({exc})")
        try:
            argv = compose_argv() if callable(compose_argv) else compose_argv
            return _Switch(root, runtime, dict(rows), row, argv, plan, clients,
                           ready_timeout_s, _run, db_path, commit, guard, compose, provisioner,
                           out).execute()
        finally:
            _unpause(paused_before, vct_root, out)


def _unpause(paused_before: Mapping[str, bool], vct_root: Optional[Path], out: LogFn) -> None:
    for name, was in paused_before.items():
        if was:
            continue  # the user paused it: theirs to lift
        try:
            _pause.remove_pause_marker(name, vct_root)
        except OSError as exc:
            out(f"  [{STEP}] WARNING: the watchdog pause marker '{name}' could not be removed "
                f"({exc}); delete {_pause.pause_marker_path(name, vct_root)} by hand")


_UPDATE_RERUN_ADVICE = re.compile(
    r"\s+Run `python install\.py --update`: it points /models at .*? and places the model files there"
    r"|\s+and re-run `python install\.py --update`")


def _update_reason(reason: str) -> str:
    """The cause for the update's own output (printed lines, the log event and
    the incomplete-switch row's ``detected``), without the advice to re-run the
    update that is printing it. The row's ``command_to_apply`` keeps the rerun
    remedy, and automatic paths keep their original text."""
    return _UPDATE_RERUN_ADVICE.sub("", reason).rstrip()


def _not_attempted(out: LogFn, why: str) -> SwitchResult:
    why = _update_reason(why).rstrip(".")
    out(f"  [{STEP}] not done: {why}. {OLD_CONTAINER} was not stopped.")
    return SwitchResult(NOT_ATTEMPTED, why, [_incomplete_entry(
        f"{why}. The switch stopped there: {OLD_CONTAINER} was not stopped.")])


class _Switch:
    """Steps 3–10 under the lock and the pause markers."""

    def __init__(self, root: Path, runtime: str, rows: dict, row: Any, compose_argv: Sequence[str],
                 plan: Any, clients: Clients, ready_timeout_s: float, run: RunFn,
                 db_path: Optional[Path], commit: Optional[Callable[[Sequence[Any]], Any]],
                 guard: Optional[Callable[[Any, Mapping[str, Any]], Any]],
                 compose: Optional[Callable[[Mapping[str, Any]], Any]],
                 provisioner: Optional[Callable[[str], None]], out: LogFn) -> None:
        from vco_lib import service_endpoints as _se  # noqa: PLC0415
        from vco_lib import service_lifecycle as _sl  # noqa: PLC0415

        self.root, self.runtime, self.rows, self.original = root, runtime, rows, row
        self.compose_argv, self.plan, self.clients = list(compose_argv), plan, clients
        self.ready_timeout_s, self.run, self.db_path, self.out = ready_timeout_s, run, db_path, out
        self.infra = root / "infrastructure"
        self.base_url = _se.render_url(SERVICE, row)
        self.commit = commit or _sl.commit_without_mcp_registration(root, db_path)
        self.guard = guard or self._guard
        self.compose = compose or self._compose
        self.provisioner = provisioner
        self.written: Any = None

    # the production seams
    def _guard(self, row: Any, rows: Mapping[str, Any]) -> Any:
        from vco_lib import data_identity as _di  # noqa: PLC0415

        return _di.guard_recreate(SERVICE, runtime=self.runtime, infra_dir=self.infra,
                                  compose_argv=self.compose_argv, row=row, rows=rows,
                                  db_path=self.db_path, run=self.run, names=[OLD_CONTAINER])

    def _compose(self, rows: Mapping[str, Any]) -> bool:
        from vco_lib import service_lifecycle as _sl  # noqa: PLC0415

        up = _sl.up_services([SERVICE], compose_dir=self.infra, compose_argv=self.compose_argv,
                             runtime=self.runtime, rows=rows, names=[NEW_CONTAINER],
                             db_path=self.db_path, run=self.run, out=self.out)
        return up.composed is True and SERVICE not in up.refused

    def execute(self) -> SwitchResult:
        from vco_lib import data_identity as _di  # noqa: PLC0415
        from vco_lib import service_endpoints as _se  # noqa: PLC0415

        g = self.guard(self.original, self.rows)
        if g.verdict != _di.PRESERVES or g.mount is None or g.row is None:
            return _not_attempted(self.out, f"the data location of '{OLD_CONTAINER}' is not "
                                            f"proven: {g.reason}")
        self.out(f"  [{STEP}] {OLD_CONTAINER} keeps its data at {_di.describe(g.mount)} — "
                 f"{NEW_CONTAINER} mounts the same location")
        written = replace(g.row, container_name=NEW_CONTAINER)
        try:
            self.commit([written])
        except (_se.ServiceRegistryUnavailable, _se.InvalidEndpointRow) as exc:
            return _not_attempted(self.out, f"the {SERVICE} row could not be written ({exc})")
        self.written = written
        self.rows[SERVICE] = written

        embedders = list(dict.fromkeys(getattr(self.plan, "embedding", ()) or ()))
        chat = [m for m in dict.fromkeys(getattr(self.plan, "inference", ()) or ())
                if m not in embedders]
        provision = self.provisioner or self._machine_provisioner()
        missing: dict[str, str] = {}
        readable: list[str] = []
        for model in [*embedders, *chat]:
            try:
                provision(model)
                readable.append(model)
            except Exception as exc:  # noqa: BLE001 — PullFailed, or any failure placing THIS row
                if model in embedders:
                    missing[model] = str(exc)
                else:
                    # Not load-bearing: the switch goes on, and the local
                    # summary (which needs this model) is not a check.
                    self.clients = replace(self.clients, summary=None)
                    self.out(f"  [{STEP}] the chat model {model} could not be placed ({exc}); "
                             "not load-bearing — the switch continues without it")
        if missing:
            note = self._restore_row()
            return _not_attempted(self.out, "the embedding model file(s) could not be placed: "
                                  + "; ".join(f"{m}: {why}" for m, why in missing.items()) + note)

        ok, why = _engine(self.run, self.runtime, "stop", OLD_CONTAINER, timeout=STOP_TIMEOUT_S)
        if not ok:
            return self._rollback(f"`{self.runtime} stop {OLD_CONTAINER}` failed ({why})")
        self.out(f"  [{STEP}] stopped {OLD_CONTAINER} (kept, not removed)")
        try:
            failure = self._bring_up_and_verify(written, readable, embedders)
        except Exception as exc:  # noqa: BLE001 — past the stop, every failure rolls back
            failure = f"the switch raised {type(exc).__name__}: {exc}"
        if failure:
            return self._rollback(failure)
        return self._succeed()

    def _bring_up_and_verify(self, written: Any, readable: Sequence[str],
                             embedders: Sequence[str]) -> str:
        """Steps 7–8: ``""`` when the new server is up and verified, else why not."""
        from vco_lib import local_models_ops as _op  # noqa: PLC0415

        if not self.compose(self.rows):
            return f"`compose up {SERVICE}` did not bring up {NEW_CONTAINER}"
        try:
            _op.wait_ready(self.base_url, timeout_s=self.ready_timeout_s, http=self.clients.http)
        except _op.OllamaNotReadyError as exc:
            return str(exc)
        problems = verify(self.base_url, readable=readable, embedders=embedders,
                          clients=self.clients, port=int(written.port), runtime=self.runtime,
                          run=self.run)
        return ("the new server did not verify: " + "; ".join(problems)) if problems else ""

    def _machine_provisioner(self) -> Callable[[str], None]:
        from vco_lib.local_model_server import provision_wire  # noqa: PLC0415

        return provision_wire.machine_provisioner(self.root)

    def _restore_row(self) -> str:
        """The row's ``container_name`` back to what it was; ``""`` or a note."""
        from vco_lib import service_endpoints as _se  # noqa: PLC0415

        if self.written is None:
            return ""
        try:
            self.commit([replace(self.written, container_name=self.original.container_name)])
        except (_se.ServiceRegistryUnavailable, _se.InvalidEndpointRow) as exc:
            return (f"; the {SERVICE} row could NOT be restored to container "
                    f"'{self.original.container_name or OLD_CONTAINER}' ({exc})")
        return ""

    def _rollback(self, reason: str) -> SwitchResult:
        from vco_lib import local_models_ops as _op  # noqa: PLC0415

        self.out(f"  [{STEP}] {reason} — rolling back")
        done: list[str] = []
        _e, exists, _d = _containers.inspect_container_entry(NEW_CONTAINER, self.runtime, run=self.run)
        if exists == "exists":
            ok, why = _engine(self.run, self.runtime, "rm", "--force", NEW_CONTAINER,
                              timeout=RM_TIMEOUT_S)
            done.append(f"removed {NEW_CONTAINER}" if ok
                        else f"{NEW_CONTAINER} could NOT be removed ({why})")
        started, why = _engine(self.run, self.runtime, "start", OLD_CONTAINER, timeout=STOP_TIMEOUT_S)
        if started:
            try:
                _op.wait_ready(self.base_url, timeout_s=ROLLBACK_READY_S, http=self.clients.http)
                done.append(f"started {OLD_CONTAINER} again by name; it answers at {self.base_url}")
            except _op.OllamaNotReadyError:
                done.append(f"started {OLD_CONTAINER} again by name, but it did not answer at "
                            f"{self.base_url} within {ROLLBACK_READY_S:.0f}s")
        else:
            done.append(f"starting {OLD_CONTAINER} again FAILED (`{self.runtime} start "
                        f"{OLD_CONTAINER}`: {why}) — nothing serves the local model port; run that "
                        "command")
        note = self._restore_row()
        if not note:
            done.append(f"the {SERVICE} row names {self.original.container_name or OLD_CONTAINER} "
                        "again")
        detected = f"{reason}. Rolled back: " + "; ".join(done) + note + "."
        self.out(f"  [{STEP}] " + "; ".join(done) + note)
        return SwitchResult(ROLLED_BACK, detected, [_incomplete_entry(detected)])

    def _succeed(self) -> SwitchResult:
        from vco_lib.launcher_db_writer import write_app_state_key  # noqa: PLC0415
        from vco_lib.paths import launcher_db_path  # noqa: PLC0415

        ok, why = _engine(self.run, self.runtime, "rm", OLD_CONTAINER, timeout=RM_TIMEOUT_S)
        if not ok:
            self.out(f"  [{STEP}] WARNING: the stopped {OLD_CONTAINER} could not be removed ({why}); "
                     f"remove it with `{self.runtime} rm {OLD_CONTAINER}` (its data and image stay)")
        stamp = datetime.fromtimestamp(time.time(), tz=timezone.utc).isoformat(timespec="seconds")
        write_app_state_key(Path(self.db_path) if self.db_path else launcher_db_path(),
                            SWITCHED_FROM_KEY, f"ollama@{stamp}")
        detail = f"switched {OLD_CONTAINER} → {NEW_CONTAINER} (verified)"
        self.out(f"  [{STEP}] {detail}")
        return SwitchResult(SWITCHED, detail, row=self.written)


# ─── install.py's step ─────────────────────────────────────────────────────

#: The fixed KG query (any populated collection answers it with ≥ 1 hit).
KG_QUERY = "knowledge graph"
#: The fixed local-tier summary prompt.
SUMMARY_PROMPT = ("Summarize in one sentence: VibeCoded Orchestrator keeps each project's "
                  "knowledge as nodes in a knowledge graph and finds them again by semantic search.")
#: Runs the shipped summary ladder's LOCAL tier once (argv: scripts dir, prompt).
_SUMMARY_PROBE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import summary_backends as sb\n"
    "reply = sb.call_ollama(sys.argv[2])\n"
    "print(json.dumps({'non_answer': sb.is_non_answer(reply), 'reply': (reply or '')[:200]}))\n"
)
#: One embed through the shipped ``LlamaServerBackend`` (argv: orchestrator
#: root, base URL, model, text, timeout); prints the vector as JSON. A child,
#: because the backend needs ``requests`` and install.py's own interpreter is
#: the one that launched it — a fresh clone's system Python has no venv packages
#: (tests/test_v0297_install_post_venv_third_party.py).
_EMBED_PROBE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import requests\n"
    "from vco_lib.local_model_server.llamacpp import LlamaServerBackend\n"
    "with requests.Session() as session:\n"
    "    result = LlamaServerBackend(sys.argv[2], session, timeout=float(sys.argv[5])).embed(\n"
    "        sys.argv[3], [sys.argv[4]])\n"
    "print(json.dumps([float(v) for v in (result.vectors[0] if result.vectors else [])]))\n"
)
CLIENT_TIMEOUT_S = 300


def production_clients(root: Path, base_url: str, *, python: str, env: Mapping[str, str],
                       kg_collection: Callable[[], str], local_summary: bool,
                       run: RunFn = subprocess.run) -> Clients:
    """The clients :func:`verify` speaks through, as shipped, each a child of
    *python* (the venv's interpreter — never this process, which may lack the
    venv packages): the embed via ``LlamaServerBackend`` (:data:`_EMBED_PROBE`),
    the KG query through ``templates/scripts/search_knowledge.py`` on the
    orchestrator root's collection, the local summary through
    ``templates/scripts/summary_backends.py``'s local tier (``local_summary``:
    the machine's plan has a text-generation model)."""
    import json  # noqa: PLC0415
    import re  # noqa: PLC0415

    scripts = Path(root) / "templates" / "scripts"

    def embed(model: str) -> Sequence[float]:
        res = run([python, "-c", _EMBED_PROBE, str(root), base_url, model, SAMPLE_EMBED_TEXT,
                   str(CLIENT_TIMEOUT_S)],
                  capture_output=True, **_text_kwargs(), timeout=CLIENT_TIMEOUT_S + 30, cwd=str(root),
                  env=dict(env))
        lines = (res.stdout or "").strip().splitlines()
        if res.returncode != 0 or not lines:
            tail = " ".join(((res.stderr or "").strip().splitlines() or [""])[-1:])
            raise RuntimeError(f"the embed child exited {res.returncode}{': ' + tail if tail else ''}")
        vector = json.loads(lines[-1])
        if not isinstance(vector, list):
            raise RuntimeError("the embed child printed no vector")
        return [float(v) for v in vector]

    def kg_query() -> "tuple[bool, str]":
        name = kg_collection()
        if not name:
            return False, "the orchestrator root's KG collection could not be decided"
        res = run([python, str(scripts / "search_knowledge.py"), "search", KG_QUERY,
                   "--collection", name, "--limit", "1", "--detail", "summary"],
                  capture_output=True, **_text_kwargs(), timeout=CLIENT_TIMEOUT_S, cwd=str(root),
                  env={**env, "KG_COLLECTION": name, "VCT_ORCHESTRATOR_ROOT": str(root)})
        found = re.search(r"Found (\d+) results", res.stdout or "")
        hits = int(found.group(1)) if found else 0
        if res.returncode != 0 or hits < 1:
            lines = [ln for ln in (res.stderr or res.stdout or "").strip().splitlines()
                     if ln.strip() and set(ln.strip()) != {"="}]
            tail = lines[-1].strip() if lines else ""
            return False, f"{name}: {hits} hit(s), exit {res.returncode}{': ' + tail if tail else ''}"
        return True, f"{name}: {hits} hit(s)"

    def summary() -> "tuple[bool, str]":
        res = run([python, "-c", _SUMMARY_PROBE, str(scripts), SUMMARY_PROMPT],
                  capture_output=True, **_text_kwargs(), timeout=CLIENT_TIMEOUT_S, cwd=str(root),
                  env=dict(env))
        lines = (res.stdout or "").strip().splitlines()
        try:
            doc = json.loads(lines[-1]) if res.returncode == 0 and lines else None
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            tail = " ".join(((res.stderr or "").strip().splitlines() or [""])[-1:])
            return False, f"exit {res.returncode}{': ' + tail if tail else ''}"
        if doc.get("non_answer"):
            return False, f"a non-answer: {doc.get('reply', '')!r}"
        return True, "answered"

    return Clients(embed=embed, kg_query=kg_query, summary=summary if local_summary else None)



def prepare_models_mount(infra_dir: Path, embed_config: Optional[Mapping[str, Any]],
                         write_env: Callable[[Any], None]) -> Optional[bool]:
    """Write ``infrastructure/.env`` (install's ONE writer, *write_env*) before
    step 5d, so the provisioner finds the ``/models`` host directory that step
    5 would otherwise only write later. Returns whether the code_embed body
    template had drifted BEFORE this write — the write converges it, so step
    5's :func:`vco_lib.code_embed_image.plan_body_template_recreate` takes this
    answer instead of re-reading the file. ``None`` (nothing written) when the
    caller has no embed config."""
    if embed_config is None:
        return None
    from vco_lib.compose_env import code_embed_body_template_drifted  # noqa: PLC0415

    drifted = code_embed_body_template_drifted(Path(infra_dir), dict(embed_config))
    write_env(embed_config)
    return drifted


def install_step(root: Path, *, runtime: str,
                 compose_argv: "Sequence[str] | Callable[[], Sequence[str]]",
                 rows: MutableMapping[str, Any], report: Any, log_event: Callable[..., Any],
                 resumed: Callable[[Any], bool], python: str, env: Mapping[str, str],
                 kg_collection: Callable[[], str], ready_timeout_s: float,
                 run: Optional[RunFn] = None, out: LogFn = print) -> SwitchResult:
    """install.py step ``[5d/10]``, right after step [5b] recorded the rows
    and before step 5 composes. ``resumed(verifier)`` is install.py's resume
    check (``vco_lib.install_resume.local_models_switch_verifier``); every
    entry goes into the run's *report*; one ``5d/10`` event records the
    outcome (``ok`` when switched or not needed — the resume ledger keeps the
    latest phase per step). After a switch, *rows* (the run's step-[5b] rows)
    carries the new ``local_models`` row: steps 6–7 restart and reload the
    container it names (``local_models_ops._row_container``).

    Precondition: ``infrastructure/.env`` already names the ``/models`` host
    directory — install.py calls :func:`prepare_models_mount` first (a
    v0.2.110 ``.env`` never had the key, and step 5's own write comes later)."""
    from vco_lib import embedding_pull_plan as _epp  # noqa: PLC0415
    from vco_lib import install_resume as _ir  # noqa: PLC0415
    from vco_lib import service_endpoints as _se  # noqa: PLC0415
    from vco_lib import tool_search_dirs as _tsd  # noqa: PLC0415
    from vco_lib.python_exe import resolve_root_venv_python  # noqa: PLC0415

    _run: RunFn = run or _tsd.run
    native = _native_result(rows)
    if native is not None:
        log_event(STEP, "ok", native.detail, data={"outcome": native.outcome})
        return native
    if resumed(_ir.local_models_switch_verifier(
            lambda: _containers.inspect_container_entry(OLD_CONTAINER, runtime, run=_run)[1])):
        return SwitchResult(NOT_NEEDED, "verified, skipped")
    root = Path(root)
    # The clients need the venv packages; *python* (install.py's interpreter)
    # is only the fallback when the root has no venv.
    python = str(resolve_root_venv_python(root) or python)
    try:
        plan = _epp.plan_from_machine(root)
        clients = production_clients(root, _se.render_url(SERVICE, rows.get(SERVICE)),
                                     python=python, env=env, kg_collection=kg_collection,
                                     local_summary=bool(plan.inference))
        result = switch_over(root, runtime=runtime, rows=rows, compose_argv=compose_argv,
                             plan=plan, clients=clients, ready_timeout_s=ready_timeout_s,
                             run=_run, out=out)
    except Exception as exc:  # noqa: BLE001 — raised before the stop (later ones roll back inside)
        result = _not_attempted(out, f"the switch raised {type(exc).__name__}: {exc}")
    if report is not None:
        for entry in result.entries:
            report.add_entry(entry)
    if result.row is not None:
        rows[SERVICE] = result.row
    succeeded = result.outcome in (NOT_NEEDED, SWITCHED)
    detail = result.detail if succeeded else f"step 5d did not complete: {_update_reason(result.detail)}"
    log_event(STEP, "ok" if succeeded else "warn", detail, data={"outcome": result.outcome})
    return result
