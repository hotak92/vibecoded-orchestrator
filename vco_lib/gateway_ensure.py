# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""ONE home for "is the model gateway registered, runnable, and running?".

v0.2.95, R5c. The sibling of :mod:`vco_lib.hub_ensure`, deliberately shaped
like it (same subcommand style, same ``--json`` / ``--shell`` output, the same
"1 and 2 are not ours" exit-code convention) so the SessionStart hook that
already ensures the hub can ensure this too without learning a second contract.
That hook is the ONE caller a session goes through — ruling R20 — and the
gateway rides it rather than getting a second ensure of its own.

What makes this different from the hub's ensure, and why each difference is
deliberate:

* **The gateway is OPT-IN.** The hub is ensured on every machine; the gateway
  is a login-time daemon holding an OAuth passthrough, so nothing here may
  create a registration. "Not registered" is a silent, successful no-op — the
  user's decision, already made.
* **A parked unit must be un-parked first.** The shipped systemd unit bounds a
  crash loop (``StartLimitIntervalSec=600`` / ``StartLimitBurst=5``). That is
  what stops a 1442-restart night, and it is also why a plain ``start`` on a
  unit in ``failed`` does nothing at all: ``reset-failed`` comes first, or the
  ensure is a no-op exactly when it is needed. macOS and Windows have no
  equivalent park — see :func:`vco_lib.boot_service.ensure_commands`.
* **The daemon owns its single instance.** It claims an ``O_CREAT|O_EXCL``
  pid file (plus a ``/health`` identity check), and a start that finds a live
  gateway exits 0. This module READS that pid file, the same way
  ``hub_ensure.is_running`` reads ``hub.pid``, so "already running" is an
  honest answer rather than an opaque "started". What it adds is spawn-ONCE:
  the read and the start run under the shared ensure lock
  (:mod:`vco_lib.ensure_lock`), so two session starts in the same instant
  request one start, not two.
* **"Registered but unrunnable" is its own state.** The eight hours of
  2026-09-10 were exactly that: a unit whose ``ExecStart`` named an interpreter
  which cannot import ``model_router``, enabled, failing, with the launcher
  toggle reporting "registered". Starting it again cannot help, so this module
  does not — it reports, and records a deferral row, and stops.

CLI
---
``python -m vco_lib.gateway_ensure status [--json|--shell]``
    Report the state. Never starts anything, never writes anything. The
    ``--json`` payload also carries ``machine_signal`` (v0.2.100, AD-7):
    :func:`machine_gateway_signal`, the machine-level "gateway configured"
    answer.

``python -m vco_lib.gateway_ensure ensure [--json|--shell] [--folder DIR]``
    Start a REGISTERED gateway that is not running. ``--folder`` is the
    managed project whose ledger gets the ``gateway_registered_but_unrunnable``
    row when the registration cannot run; without it nothing is written.

Exit codes (``1`` and ``2`` are avoided for the reasons
:mod:`vco_lib.hub_ensure` documents — an unhandled exception and argparse own
them):

======  ===================================================================
``0``   ``running`` / ``started`` / ``not_registered`` / ``disabled_by_env``
``3``   ``registered_but_unrunnable`` — loud, named, action required.
``4``   ``start_failed`` — registered and runnable, but no way to start it.
======  ===================================================================
"""

from __future__ import annotations

import argparse
import platform
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Sequence

from vco_lib import boot_service
from vco_lib.paths import vct_root_dir

__all__ = [
    "ENSURE_EXIT_CODES",
    "GATEWAY_SETTLE_S",
    "GatewayState",
    "GatewayEnsureResult",
    "ensure_running",
    "gateway_pid",
    "gateway_status",
    "is_running",
    "machine_gateway_signal",
    "MachineGatewaySignal",
    "main",
]


class GatewayState(str, Enum):
    """What the gateway's boot registration is, right now."""

    #: The pid file names a live process — the daemon's own guard says yes.
    RUNNING = "running"
    #: A start was requested through the init system.
    STARTED = "started"
    #: No unit / plist / task. The opt-in was never taken: nothing to do.
    NOT_REGISTERED = "not_registered"
    #: Registered and runnable, but nothing is serving. What ``status``
    #: reports and what ``ensure`` acts on — the two must not share a word,
    #: or "I looked" and "I started it" become indistinguishable in a log.
    REGISTERED_NOT_RUNNING = "registered_not_running"
    #: Registered, but its baked entry point does not answer ``--version``.
    REGISTERED_BUT_UNRUNNABLE = "registered_but_unrunnable"
    #: Registered and runnable, but no init tool could be invoked.
    START_FAILED = "start_failed"
    #: ``VCT_DISABLE_BOOT_SERVICE=1`` — the user starts VCO daemons by hand.
    DISABLED_BY_ENV = "disabled_by_env"


ENSURE_EXIT_CODES: dict[GatewayState, int] = {
    GatewayState.RUNNING: 0,
    GatewayState.STARTED: 0,
    GatewayState.NOT_REGISTERED: 0,
    GatewayState.REGISTERED_NOT_RUNNING: 0,
    GatewayState.DISABLED_BY_ENV: 0,
    GatewayState.REGISTERED_BUT_UNRUNNABLE: 3,
    GatewayState.START_FAILED: 4,
}

#: How long :func:`ensure_running` keeps the ensure lock after a start while it
#: waits for the daemon to claim its pid file (an interpreter start plus the
#: router's imports).
GATEWAY_SETTLE_S = 10.0

#: The deferral condition this module and the doctor both emit. Declared in
#: ``vco_lib/deferral_conditions.toml``; cleared by
#: ``deferral_probes.gateway_exec_still_unrunnable``.
CID_GATEWAY_UNRUNNABLE = "gateway_registered_but_unrunnable"


@dataclass(frozen=True)
class GatewayEnsureResult:
    """What was found, what was done, and why."""

    state: GatewayState
    #: Always populated — every state is NAMED, including the silent ones.
    reason: str = ""
    pid: Optional[int] = None
    #: The argv read back from the INSTALLED artefact (``()`` when absent).
    argv: tuple[str, ...] = ()
    #: The artefact's path, for a report that has to tell the user where.
    unit_path: Optional[str] = None
    #: The secret scope the installed artefact pins (R5b), or ``None``.
    secret_project: Optional[str] = None
    #: Commands actually invoked, for the report and the tests.
    commands: tuple[tuple[str, ...], ...] = ()

    @property
    def exit_code(self) -> int:
        return ENSURE_EXIT_CODES[self.state]

    @property
    def registered(self) -> bool:
        return self.state is not GatewayState.NOT_REGISTERED

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "registered": self.registered,
            "running": self.state is GatewayState.RUNNING,
            "runnable": (
                False if self.state is GatewayState.REGISTERED_BUT_UNRUNNABLE
                else (True if self.registered and self.argv else None)
            ),
            "reason": self.reason,
            "pid": self.pid,
            "argv": list(self.argv),
            "unit_path": self.unit_path,
            "secret_project": self.secret_project,
            "commands": [list(c) for c in self.commands],
        }


# ---------------------------------------------------------------------------
# Reading the daemon's OWN single-instance guard (never a second one)
# ---------------------------------------------------------------------------


def gateway_pid(state_dir: Optional[Path] = None) -> Optional[int]:
    """The pid recorded by the running daemon, or ``None``.

    Same reading as ``hub_ensure.hub_pid``: first line, trimmed, positive int.
    The FILE is the daemon's, written under ``O_CREAT|O_EXCL`` by
    ``model_router.__main__._acquire_single_instance``; this is a read of that
    guard, not a second one.
    """
    from vco_lib.intfile import read_int_line

    root = state_dir if state_dir is not None else vct_root_dir()
    return read_int_line(root / boot_service.GATEWAY_PID_BASENAME, minimum=1)


def is_running(state_dir: Optional[Path] = None) -> bool:
    """True when the recorded pid is still alive.

    A stale pid file (the crash case) reads as NOT running, so the ensure
    starts a fresh daemon. A REUSED pid still reads as running here;
    :func:`gateway_status` is where that is told apart.
    """
    pid = gateway_pid(state_dir)
    if pid is None:
        return False
    from vco_lib.deferral_probes import pid_is_alive

    return pid_is_alive(pid)


#: A process that started this much later than the pid file was written did
#: not write it (the daemon writes it within moments of its own start).
_REUSED_PID_SLACK_S = 5.0


def _pid_was_reused(pid: int, state_dir: Optional[Path]) -> bool:
    """Did ``pid`` start only after the pid file naming it was written — a
    reboot or a crash, then another program under the same number?

    The two times come from one clock at different moments, so a clock stepped
    forward looks the same; the program the pid runs settles it (asked only
    then: reading it spawns a process on Windows and macOS). Cannot tell →
    ``False``."""
    from vco_lib.update_lock import process_start_time

    root = state_dir if state_dir is not None else vct_root_dir()
    started = process_start_time(pid)
    try:
        written = (root / boot_service.GATEWAY_PID_BASENAME).stat().st_mtime
    except OSError:
        return False
    if started is None or started <= written + _REUSED_PID_SLACK_S:
        return False
    from vco_lib import uninstall_quiesce as _uq

    try:
        proc = _uq._stdlib_identity(pid)
        return proc is not None and bool(proc.cmdline) and not _uq.is_vco_gateway(
            proc, boot_service.gateway_exec_candidates())
    except Exception:  # noqa: BLE001 — cannot look: cannot tell
        return False


# ---------------------------------------------------------------------------
# Status — read-only, starts nothing
# ---------------------------------------------------------------------------


def gateway_status(
    *,
    home: Optional[Path] = None,
    system: Optional[str] = None,
    state_dir: Optional[Path] = None,
    verify: bool = True,
    runner=None,
) -> GatewayEnsureResult:
    """The three states the launcher toggle and the doctor both need.

    ``verify=False`` skips the ``--version`` run (the artefact is still read
    back), for a caller that must not spawn — nothing on the request path of
    anything does, but a boot-scope probe might.
    """
    os_name = system or platform.system()
    spec = boot_service.gateway_names_spec(os_name, state_dir=state_dir)
    facts = boot_service.installed_gateway_facts(
        home=home, system=os_name, state_dir=state_dir,
    )
    if boot_service.status(spec, home=home, system=os_name) is (
        boot_service.BootStatus.NOT_INSTALLED
    ):
        return GatewayEnsureResult(
            state=GatewayState.NOT_REGISTERED,
            reason=(
                "the model gateway is not registered to start at login "
                "(opt-in: `vct-model-gateway --register-boot`, or the "
                "launcher's gateway toggle)"
            ),
            unit_path=str(facts.path) if facts.path else None,
        )

    pid = gateway_pid(state_dir)
    running = (
        pid is not None and is_running(state_dir) and not _pid_was_reused(pid, state_dir)
    )
    if running:
        return GatewayEnsureResult(
            state=GatewayState.RUNNING,
            reason=f"the model gateway is already running (pid {pid})",
            pid=pid,
            argv=facts.argv,
            unit_path=str(facts.path) if facts.path else None,
            secret_project=facts.secret_project,
        )

    if not facts.argv:
        return GatewayEnsureResult(
            state=GatewayState.REGISTERED_BUT_UNRUNNABLE,
            reason=(
                f"the registration at {facts.path} names no entry point "
                f"({facts.parse_error or 'it could not be read'})"
            ),
            unit_path=str(facts.path) if facts.path else None,
            secret_project=facts.secret_project,
        )

    if verify:
        ok, detail = boot_service.verify_gateway_exec(facts.argv, runner=runner)
        if not ok:
            return GatewayEnsureResult(
                state=GatewayState.REGISTERED_BUT_UNRUNNABLE,
                reason=(
                    "the registered entry point cannot run: "
                    f"`{' '.join(facts.argv)}` → {detail}. Re-run "
                    "`python install.py --update` from the orchestrator root; "
                    "it re-renders this registration from the install venv and "
                    "verifies it before writing."
                ),
                argv=facts.argv,
                unit_path=str(facts.path) if facts.path else None,
                secret_project=facts.secret_project,
            )

    return GatewayEnsureResult(
        state=GatewayState.REGISTERED_NOT_RUNNING,
        reason="registered and runnable, but nothing is serving",
        argv=facts.argv,
        unit_path=str(facts.path) if facts.path else None,
        secret_project=facts.secret_project,
    )


# ---------------------------------------------------------------------------
# Machine signal — "is a model gateway configured on THIS machine?"
# ---------------------------------------------------------------------------

#: :attr:`MachineGatewaySignal.panel` values.
PANEL_POINTED = "pointed"
PANEL_NOT_POINTED = "not_pointed"
PANEL_UNKNOWN = "unknown"
PANEL_NOT_CHECKED = "not_checked"


@dataclass(frozen=True)
class MachineGatewaySignal:
    """The ONE answer to "does this machine route its panel through VCO's gateway?".

    v0.2.100 (AD-7, U20). The gateway is configured MACHINE-wide — a login
    registration plus the VS Code panel's base URL in the editor's GLOBAL
    settings — so the signal that decides machine-level behaviour (today: the
    delivery of ``templates/agents/module-gateway/``) is read from exactly
    those two places. The launcher's Services page reads this same answer
    through ``python -m vco_lib.module_gated_delivery status --json``; it
    does not recompute it (rule A, one home).

    ``configured`` is TRI-STATE on purpose: ``None`` means "could not ask"
    (a settings file that does not parse, a registration that cannot run, an
    exception while reading), and a caller that feeds a reconcile-with-delete
    must carry the previous state forward on ``None`` rather than read it as
    ``False``.
    """

    configured: Optional[bool]
    #: :class:`GatewayState` value of the registration read, or ``"error"``.
    registration: str
    #: One of :data:`PANEL_POINTED` / :data:`PANEL_NOT_POINTED` /
    #: :data:`PANEL_UNKNOWN` / :data:`PANEL_NOT_CHECKED`.
    panel: str
    reason: str
    #: Settings files whose panel base URL is this machine's VCO gateway.
    panel_paths: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "registration": self.registration,
            "panel": self.panel,
            "reason": self.reason,
            "panel_paths": list(self.panel_paths),
        }


def _gateway_has_run_here(state_dir: Optional[Path]) -> bool:
    """True when the gateway's host-token file EXISTS (it is created on the
    first run). Existence only — the credential is never read here."""
    try:
        from vco_lib.gateway_package import ensure_importable

        ensure_importable()  # install.py runs under the system interpreter
        from model_router.config import (  # pyright: ignore[reportMissingImports]
            token_path,
        )
    except ImportError as exc:  # a broken install: say so, then "no evidence"
        print(f"gateway_ensure: {exc}", file=sys.stderr)
        return False
    except Exception:  # noqa: BLE001 — any other failure ⇒ no evidence
        return False
    path = Path(token_path())
    if state_dir is not None:
        path = state_dir / path.name
    try:
        return path.is_file()
    except OSError:
        return False


def machine_gateway_signal(
    *,
    home: Optional[Path] = None,
    system: Optional[str] = None,
    state_dir: Optional[Path] = None,
    settings_paths: Optional[Sequence[Path]] = None,
) -> MachineGatewaySignal:
    """Read the machine signal. Starts nothing, writes nothing, never raises.

    Two legs, BOTH required for ``configured=True``:

    1. **The gateway is set up here** — registered at login and runnable
       (:func:`gateway_status` with ``verify=False``: no spawn on a bundle
       path that runs once per project), OR running right now, OR its host
       token exists (it has run on this machine; a gateway stopped for the
       afternoon is still this machine's gateway). A registration that names
       no entry point is "could not ask" (``None``), not "no": the install is
       broken and will be repaired, and a delete driven by it would churn.
    2. **The panel points at it** — some VS Code-family GLOBAL settings file
       (:func:`vco_lib.vscode_settings.detect_targets`, per-OS paths and
       variants included) whose ``ANTHROPIC_BASE_URL`` is this machine's VCO
       gateway (:func:`vco_lib.vscode_settings.inspect_target`, read-only).
       If none points at it and at least one file could not be parsed, the
       answer is ``None`` — the unparseable file may be the one that does.

    ``settings_paths`` overrides discovery (tests; a caller that already
    holds the list).
    """
    try:
        reg = gateway_status(
            home=home, system=system, state_dir=state_dir, verify=False,
        )
    except Exception as exc:  # noqa: BLE001 — a signal answers, it never raises
        return MachineGatewaySignal(
            configured=None, registration="error", panel=PANEL_NOT_CHECKED,
            reason=f"the gateway registration could not be read: {exc}",
        )
    if reg.state is GatewayState.REGISTERED_BUT_UNRUNNABLE:
        return MachineGatewaySignal(
            configured=None, registration=reg.state.value,
            panel=PANEL_NOT_CHECKED,
            reason=f"the gateway is registered but cannot run ({reg.reason})",
        )
    set_up = reg.state in (
        GatewayState.RUNNING, GatewayState.REGISTERED_NOT_RUNNING,
    ) or is_running(state_dir) or _gateway_has_run_here(state_dir)
    if not set_up:
        return MachineGatewaySignal(
            configured=False, registration=reg.state.value,
            panel=PANEL_NOT_CHECKED,
            reason=(
                "no model gateway is set up on this machine (not registered "
                "at login, not running, never run)"
            ),
        )

    try:
        from vco_lib import vscode_settings as _vs

        if settings_paths is None:
            paths = [Path(t.path) for t in _vs.detect_targets(home=home)]
        else:
            paths = [Path(p) for p in settings_paths]
        pointed: list[str] = []
        unreadable: list[str] = []
        for path in paths:
            probe = _vs.inspect_target(path)
            if probe.get("parseable") is False:
                unreadable.append(str(path))
            elif probe.get("points_at_vco_gateway"):
                pointed.append(str(path))
    except Exception as exc:  # noqa: BLE001
        return MachineGatewaySignal(
            configured=None, registration=reg.state.value, panel=PANEL_UNKNOWN,
            reason=f"the VS Code panel settings could not be read: {exc}",
        )
    if pointed:
        return MachineGatewaySignal(
            configured=True, registration=reg.state.value, panel=PANEL_POINTED,
            reason=(
                "the model gateway is set up on this machine and the VS Code "
                f"panel points at it ({', '.join(pointed)})"
            ),
            panel_paths=tuple(pointed),
        )
    if unreadable:
        return MachineGatewaySignal(
            configured=None, registration=reg.state.value, panel=PANEL_UNKNOWN,
            reason=(
                "no readable VS Code settings file points the panel at the "
                "gateway, and these could not be parsed: "
                f"{', '.join(unreadable)}"
            ),
        )
    return MachineGatewaySignal(
        configured=False, registration=reg.state.value,
        panel=PANEL_NOT_POINTED,
        reason=(
            "the model gateway is set up on this machine but no VS Code panel "
            "points at it (Services → Model gateway → Point panel at gateway)"
        ),
    )


# ---------------------------------------------------------------------------
# Ensure — the SessionStart action
# ---------------------------------------------------------------------------


def ensure_running(
    *,
    home: Optional[Path] = None,
    system: Optional[str] = None,
    state_dir: Optional[Path] = None,
    folder: Optional[Path] = None,
    verify: bool = True,
    runner=None,
    command_runner=None,
    settle_s: Optional[float] = None,
) -> GatewayEnsureResult:
    """Start a REGISTERED gateway that is not running. Idempotent.

    The leave-alone cases come first and each is silent-and-successful: the
    kill switch, an unregistered gateway, and one that is already serving.
    Only a registration that is present, runnable and idle is started.

    The status read and the start run under the ``gateway`` ensure lock
    (:func:`vco_lib.ensure_lock.spawn_lock`), held after a start until the
    daemon's pid file names a live process or ``settle_s`` (default
    :data:`GATEWAY_SETTLE_S`) expires, so concurrent session starts request
    ONE start and the others answer ``running``.
    """
    if boot_service.boot_registration_disabled():
        return GatewayEnsureResult(
            state=GatewayState.DISABLED_BY_ENV,
            reason=(
                f"{boot_service.DISABLE_ENV}=1 — VCO daemons are started by "
                "hand in this environment"
            ),
        )

    from vco_lib.ensure_lock import spawn_lock, wait_until_up

    bound = GATEWAY_SETTLE_S if settle_s is None else settle_s
    with spawn_lock("gateway", settle_s=bound, root=state_dir):
        result = _ensure_locked(
            home=home, system=system, state_dir=state_dir, folder=folder,
            verify=verify, runner=runner, command_runner=command_runner,
        )
        if result.state is GatewayState.STARTED:
            wait_until_up(lambda: is_running(state_dir), bound_s=bound)
        return result


def _ensure_locked(
    *,
    home: Optional[Path],
    system: Optional[str],
    state_dir: Optional[Path],
    folder: Optional[Path],
    verify: bool,
    runner,
    command_runner,
) -> GatewayEnsureResult:
    """The body of :func:`ensure_running`, run under the ensure lock."""
    found = gateway_status(
        home=home, system=system, state_dir=state_dir, verify=verify,
        runner=runner,
    )
    if found.state in (
        GatewayState.NOT_REGISTERED,
        GatewayState.RUNNING,
    ):
        return found
    if found.state is GatewayState.REGISTERED_BUT_UNRUNNABLE:
        # No start, and no retry: the init system is already retrying this on
        # its own schedule and every attempt fails the same way. What is owed
        # is a report the user will actually see.
        _record_unrunnable(folder, found)
        return found
    if found.state is not GatewayState.REGISTERED_NOT_RUNNING:  # pragma: no cover
        # Defensive: a state added to the enum without a decision here must
        # leave the machine alone rather than fall through into a start.
        return found

    os_name = system or platform.system()
    spec = boot_service.gateway_names_spec(os_name, state_dir=state_dir)
    started, commands, why = boot_service.start_if_registered(
        spec, home=home, system=os_name, runner=command_runner,
    )
    if not started:
        return GatewayEnsureResult(
            state=GatewayState.START_FAILED,
            reason=why,
            argv=found.argv,
            unit_path=found.unit_path,
            secret_project=found.secret_project,
        )
    return GatewayEnsureResult(
        state=GatewayState.STARTED,
        reason=(
            "start requested for the registered model gateway "
            "(a start that finds one already serving exits 0 — the daemon's "
            "own pid/port guard, not a second one here)"
        ),
        argv=found.argv,
        unit_path=found.unit_path,
        secret_project=found.secret_project,
        commands=tuple(tuple(c) for c in commands),
    )


def _record_unrunnable(folder: Optional[Path], result: GatewayEnsureResult) -> None:
    """Write the ledger row for an unrunnable registration. Best-effort.

    Only into a folder that is already a managed project — a session-start
    hook must never create ``.claude/`` somewhere the user did not ask for.
    "Managed" is the marked-project rule (``vco_lib.project_root``:
    ``.claude/settings.json`` or ``.claude/env``); a bare ``.claude/`` — such
    as a stray ``<sub>/.claude/state`` — does not qualify (v0.2.102 W6-W).
    """
    if folder is None:
        return
    root = Path(folder)
    from vco_lib.project_root import looks_like_vco_project  # noqa: PLC0415

    if not looks_like_vco_project(root):
        return
    try:
        from vco_lib.deferral_emit import emit
        from vco_lib.deferral_report import DeferralEntry

        emit(root, DeferralEntry(
            condition_id=CID_GATEWAY_UNRUNNABLE,
            title="The model gateway is registered to start at login, but cannot run",
            detected=result.reason,
            why_deferred=(
                "Starting it again cannot help: the entry point baked into the "
                "registration is the thing that fails, and the init system is "
                "already retrying it. Re-rendering the registration is what "
                "fixes it, and that happens in an install/update run."
            ),
            command_to_apply=(
                "python install.py --update   # from the orchestrator root"
            ),
            severity="warning",
            disposition="action_required",
        ))
    except Exception:  # noqa: BLE001 — a report must never break a session start
        return


# ---------------------------------------------------------------------------
# CLI — the cross-language call surface (class A of the A>B>C rule)
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m vco_lib.gateway_ensure",
        description=(
            "Report, and optionally start, the model gateway's login-time "
            "registration (the ONE home; the SessionStart hook and the "
            "launcher call this instead of mirroring the logic)."
        ),
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, help_text in (
        ("status", "Report the state. Starts nothing, writes nothing."),
        (
            "ensure",
            "Start a registered gateway that is not running. "
            "0=ok, 3=registered but unrunnable, 4=could not start.",
        ),
    ):
        s = sub.add_parser(name, help=help_text)
        s.add_argument(
            "--json", action="store_true",
            help="Print the result as JSON on stdout.",
        )
        s.add_argument(
            "--shell", action="store_true",
            help="Print `VCO_GATEWAY_*` assignments for a bash `eval` (the .sh "
                 "hook); the .ps1 hook uses --json + ConvertFrom-Json.",
        )
        s.add_argument(
            "--no-verify", action="store_true",
            help="Do not run the registered entry point with --version. "
                 "Faster, and blind to the one failure this exists to catch.",
        )
        if name == "ensure":
            s.add_argument(
                "--folder", default=None, metavar="DIR",
                help="Managed project whose deferral ledger records an "
                     "unrunnable registration. Omitted: nothing is written.",
            )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    import json
    import shlex

    args = _build_arg_parser().parse_args(argv)
    verify = not args.no_verify
    if args.cmd == "status":
        res = gateway_status(verify=verify)
    else:
        res = ensure_running(
            folder=Path(args.folder) if args.folder else None, verify=verify,
        )

    if args.json:
        payload = res.to_dict()
        if args.cmd == "status":
            payload["machine_signal"] = machine_gateway_signal().to_dict()
        print(json.dumps(payload, sort_keys=True))
    elif args.shell:
        print(f"VCO_GATEWAY_STATE={shlex.quote(res.state.value)}")
        print(f"VCO_GATEWAY_PID={shlex.quote(str(res.pid) if res.pid else '')}")
        print(f"VCO_GATEWAY_REASON={shlex.quote(res.reason)}")
    else:
        print(f"{res.state.value}: {res.reason}")

    # Every non-success path is LOUD: the reason also goes to stderr so a
    # caller that only forwards stderr still says what happened.
    if res.exit_code != 0:
        print(f"[vct] gateway_ensure: {res.reason}", file=sys.stderr)
    return res.exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
