# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Leftovers of the pre-container RL servers — detection and doctor findings
(v0.2.111, read-only).

THE CONTEXT. The RL reranker is a free, bundled part of VCO: ONE global
``vct-rl-reranker`` container (host port 11450, per-project models routed by
the ``X-VCT-Project-ID`` header) that vct-hub starts and keeps running. Before
it, RL ran as per-project host processes (``python -m rl_server.rl_server`` on
a per-project port, under a ``rl-server-<project>`` user unit or a launcher
script the SessionStart hook ran). Those servers answer ``/health`` without a
``protocol_version``, so the RL client refuses them (``MIN_SERVER_PROTOCOL``).
Machines that ran them keep four kinds of leftover, none of which VCO may
delete or rewrite on its own:

* **env pins** — ``RL_SERVER_URL`` / ``RL_SERVER_PORT`` in a project's
  ``.claude/settings.json`` / ``settings.local.json`` ``env``. A pin outranks
  the hub's answer, so a pinned project never reached the container. The
  client now drops a pin that does not answer or answers without protocol v2
  (``rl_client.client.RLClient.negotiate``); this module NAMES each such pin
  with the exact removal (key + file) through the ``rl_server_env_pin_stale``
  condition (``action_required``, self-resolving). A pin to a valid
  protocol-2 server is the user's choice and is not reported. VCO never
  edits a user's settings for this.
* **service units** that run an RL server (systemd user units on Linux,
  LaunchAgents on macOS, Scheduled Tasks on Windows). A unit an older VCO
  created whose entrypoint is gone is retired by the update's
  ``vco_lib.unit_reconcile`` (backup-move, never delete). A unit positively
  identified as a legacy VCO RL server is NAMED here with the stop/disable
  commands; any other unit that runs something called ``rl_server`` is only
  described. Nothing is stopped.
* **the legacy corpus** under ``vco_lib.paths.legacy_claude_rl_data_dir`` —
  RL events (JSONL) and model checkpoints (``.pt``) from that era. It is
  kept byte-identical; the update does not import it (see
  :func:`probe_legacy_corpus` for why) and nothing VCO ships deletes it.
* **launcher.db MCP rows** whose bundled-name server runs an interpreter
  outside this VCO install (copied from a project's own MCP config in an
  older era). Named, never rewritten.

Readers: the doctor probes (full scope) ``rl_server_env_pins``,
``rl_server_units``, ``rl_legacy_corpus`` and ``mcp_rows_foreign_interpreter``
(:func:`probe_env_pins`, :func:`probe_units`, :func:`probe_legacy_corpus`,
:func:`probe_mcp_rows`), the ledger entry builder :func:`doctor_entry`, and
the registry clear probe ``rl_server_env_pin_still_stale``
(:func:`still_stale`).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs
from vco_lib.service_probe_http import open_no_redirect

#: The condition id (registered in ``vco_lib/deferral_conditions.toml``).
CID_ENV_PIN_STALE = "rl_server_env_pin_stale"

#: Seconds one ``/health`` probe of a pinned URL may take.
HEALTH_TIMEOUT_S = 1.5

#: A command that runs an RL server: ``-m <pkg>.rl_server``, ``rl_server.py``,
#: ``-m rl_server[.rl_server]`` — the pre-container per-project servers and
#: any hand-run copy of the module.
_RL_SERVER_CMD = re.compile(
    r"(?:-m\s+(?:\S+\.)?rl_server(?:\.\w+)*(?=$|\s))"
    r"|(?:(?:^|[\s/\\\"'])rl_server\.py(?=$|[\s\"']))"
)

#: The NAMESPACED module paths VCO's own pre-container RL servers ran as on
#: the host (the orchestrator-era ``-m orchestrator.context.rl_server``; the
#: in-repo module run outside its container). A unit running one of these is
#: POSITIVELY a legacy VCO RL server; a unit merely running "something called
#: rl_server" (any reinforcement-learning project may) is not, and is never
#: handed a stop/disable command (v0.2.111 B5-M2). VCO's current reranker is
#: the ``vct-rl-reranker`` container, which no login-time unit runs.
_VCO_LEGACY_RL_MODULE = re.compile(
    r"-m\s+(?:orchestrator\.context\.rl_server"
    r"|claude_mcp_servers\.rl_reranker\.rl_server)(?=$|\s)"
)

#: ``-m rl_server.rl_server`` — what the ``rl-server-<project>`` units ran,
#: but NOT namespaced: any project with its own ``rl_server/rl_server.py``
#: runs the same command. On its own it proves nothing (v0.2.111 R4-L2); it
#: counts as VCO's only with a VCO marker (:func:`_has_vco_rl_marker`).
_GENERIC_RL_MODULE = re.compile(r"-m\s+rl_server\.rl_server(?=$|\s)")

#: The unit / task / agent name older VCO gave a per-project RL server:
#: ``rl-server-<project slug>`` (``.service`` stripped first).
_VCO_RL_UNIT_NAME = re.compile(r"(?:^|[\\/.])rl-server-[A-Za-z0-9][\w.-]*$", re.IGNORECASE)

#: The host ports VCO's pre-container RL servers listened on, as a whole
#: port token in the command or the unit's environment: 11438 (a bare
#: ``rl_server`` run until v0.2.110), 11439 (the legacy ``RL_SERVER_URL``
#: default), 11442 (``ORCHESTRATOR_ROOT_RL_PORT``), 11443 (the RL module's
#: earlier listen port) and the per-project window 11500-11900
#: (``RL_PORT_RANGE_LO``/``_HI`` in ``module_service.rs``).
_VCO_RL_PORT = re.compile(
    r"(?:^|[\s:=\"'])(?:1143[89]|1144[23]|11[5-8][0-9]{2}|11900)(?![0-9])"
)

#: MCP names VCO ships (the launcher's ``BUNDLED_MCP_NAMES`` family): a row
#: of one of these whose command is an interpreter outside the install is a
#: leftover worth naming. MUST MATCH the names
#: ``vct_launcher_core::db::project_mcp_servers::is_bundled_mcp`` accepts for
#: the Python servers (others are npx-launched and never carry a venv path).
_PYTHON_BUNDLED_MCPS = ("weaviate-kg", "ollama")


# ---------------------------------------------------------------------------
# env pins
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StalePin:
    """One project whose RL env pin does not reach a protocol-2 server."""

    project: str
    folder: str
    url: str
    #: ``"no answer"`` or ``"pre-protocol-2 server"``.
    why: str
    #: ``(key, file-relative-to-folder)`` for EVERY pin key the project's two
    #: settings files carry (removing only the winning key would leave the
    #: other one in force).
    keys: tuple[tuple[str, str], ...]

    @property
    def ids(self) -> list[str]:
        """Stable identities for the dismissal key: ``project:key@file``."""
        return [f"{self.project}:{k}@{f}" for k, f in self.keys]


def _rl_client():
    from claude_mcp_servers.rl_client import client as rlc  # noqa: PLC0415

    return rlc


def fetch_health(url: str, *, timeout: float = HEALTH_TIMEOUT_S) -> Optional[dict]:
    """``GET <url>/health`` → the JSON object, or ``None`` when nothing usable
    answers. No proxy (the pins are local services); never raises."""
    try:
        request = urllib.request.Request(f"{url.rstrip('/')}/health")
        with open_no_redirect(request, timeout) as resp:
            data = json.loads(resp.read(65536).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 — any failure is "does not answer"
        return None
    return data if isinstance(data, dict) else None


def pin_keys_on_disk(folder: Path) -> tuple[tuple[str, str], ...]:
    """Every RL pin key in the project's two settings files, as
    ``(key, rel)`` — in file order, then key order."""
    from vco_lib.claude_settings_env import SETTINGS_ENV_FILES, _env_block  # noqa: PLC0415

    keys = _rl_client().RL_PIN_ENV_KEYS
    out: list[tuple[str, str]] = []
    for rel in SETTINGS_ENV_FILES:
        env = _env_block(Path(folder) / rel)
        out.extend((k, rel) for k in keys if str(env.get(k, "") or "").strip())
    return tuple(out)


def stale_pin_for(name: str, folder: Path,
                  health: Optional[Callable[[str], Optional[dict]]] = None) -> Optional[StalePin]:
    """The project's stale pin, or ``None`` (no pin, or a pin that answers
    with protocol v2). The pin is the one Claude Code hands the MCP: the
    merged settings env through the client's own :func:`env_pin` rule."""
    from vco_lib.claude_settings_env import read_settings_env  # noqa: PLC0415

    rlc = _rl_client()
    url, _source, _raw = rlc.env_pin(read_settings_env(Path(folder)))
    if not url:
        return None
    payload = (health or fetch_health)(url)
    if rlc.health_speaks_protocol(payload):
        return None
    return StalePin(
        project=name, folder=str(folder), url=url,
        why="no answer" if payload is None else "pre-protocol-2 server",
        keys=pin_keys_on_disk(Path(folder)),
    )


def _project_folders(extra: Optional[Path] = None) -> Optional[list[tuple[str, Path]]]:
    """``(name, folder)`` for every registered project plus ``extra`` (the
    doctor's folder), de-duplicated by resolved path. ``None`` when neither
    the registry nor ``extra`` is available."""
    from vco_lib.launcher_db_reader import list_registered_projects  # noqa: PLC0415

    rows = list_registered_projects()
    pairs: list[tuple[str, Path]] = [(r.name, Path(r.folder)) for r in rows or []]
    if extra is not None:
        pairs.append((Path(extra).name, Path(extra)))
    if rows is None and extra is None:
        return None
    seen: set[str] = set()
    out: list[tuple[str, Path]] = []
    for name, folder in pairs:
        try:
            key = str(folder.resolve())
        except OSError:
            key = str(folder)
        if key in seen or not folder.is_dir():
            continue
        seen.add(key)
        out.append((name, folder))
    return out


def find_stale_pins(projects: Optional[Iterable[tuple[str, Path]]] = None,
                    health: Optional[Callable[[str], Optional[dict]]] = None,
                    folder: Optional[Path] = None) -> Optional[list[StalePin]]:
    """Every stale pin across ``projects`` (default: the registered projects
    plus ``folder``). ``None`` when the project list cannot be read."""
    pairs = list(projects) if projects is not None else _project_folders(folder)
    if pairs is None:
        return None
    out = [p for name, f in pairs if (p := stale_pin_for(name, f, health)) is not None]
    return sorted(out, key=lambda p: p.project.lower())


def pin_remedy(pins: Sequence[StalePin]) -> str:
    """Per pin: the key, the file, and that the hub's container is used
    meanwhile. One line per (key, file)."""
    lines = []
    for p in pins:
        for key, rel in p.keys:
            lines.append(f"remove \"{key}\" from the \"env\" block of {Path(p.folder) / rel}")
    lines.append("(until then the RL client ignores the pin and uses the VCO RL container; "
                 "keep a pin only if it points at a protocol-2 RL server you run yourself)")
    return "\n".join(lines)


def probe_env_pins(folder: Path, res: Any, ctx: dict) -> list:
    """Doctor probe ``rl_server_env_pins``. ``res.resolve_rl_stale_pins``
    answers (``None`` → nothing emitted: could not look). A clean reading is
    an OK finding carrying the cid, so the reading that emits the entry is the
    one that clears it."""
    from vco_lib import doctor as d  # noqa: PLC0415

    pins = res.resolve_rl_stale_pins(folder)
    if pins is None:
        return []
    if not pins:
        return [d.Finding(
            probe="rl_server_env_pins", status=d.STATUS_OK,
            summary="no project pins RL_SERVER_URL / RL_SERVER_PORT to a server that cannot rerank",
            condition_id=CID_ENV_PIN_STALE,
        )]
    names = ", ".join(f"{p.project} ({p.url}: {p.why})" for p in pins)
    return [d.Finding(
        probe="rl_server_env_pins", status=d.STATUS_PROBLEM,
        summary=(f"{len(pins)} project(s) pin the RL server to a URL that does not reach "
                 f"the VCO RL reranker: {names}"),
        fix=d.FIX_DEFER, condition_id=CID_ENV_PIN_STALE,
        command=pin_remedy(pins),
        detail={
            "pins": sorted(i for p in pins for i in p.ids),
            "projects": [{"project": p.project, "folder": p.folder, "url": p.url,
                          "why": p.why, "keys": [list(k) for k in p.keys]} for p in pins],
        },
    )]


def doctor_entry(finding: Any):
    """The ``rl_server_env_pin_stale`` ledger entry (one builder)."""
    from vco_lib.deferral_report import DeferralEntry  # noqa: PLC0415

    detail = getattr(finding, "detail", None) or {}
    return DeferralEntry(
        condition_id=CID_ENV_PIN_STALE,
        title="Project settings pin the RL server to a URL that cannot rerank",
        detected=finding.summary,
        why_deferred=(
            "Each listed project's Claude Code settings env sets RL_SERVER_URL "
            "and/or RL_SERVER_PORT. Those keys outrank the RL port vct-hub "
            "reports, and the URL they name does not answer, or answers as one "
            "of the per-project RL servers from before the bundled RL container "
            "(no protocol version), which cannot rerank. The RL client now "
            "ignores such a pin and uses the VCO RL container instead, so "
            "nothing is broken meanwhile; the pin is still a stale setting, and "
            "VCO never edits your settings files. Remove each listed key from "
            "the named file. A pin to an RL server that speaks the current "
            "protocol is your choice and is never reported. The entry clears "
            "itself once no project carries such a pin."
        ),
        command_to_apply=finding.command,
        severity="warning",
        disposition="action_required",
        # A dismissal holds for THIS set of pins; a new stale pin re-fires it
        # (registry dismiss_key = ["pins"]).
        dismiss_fields={"pins": sorted(str(i) for i in (detail.get("pins") or []))},
        kg_node_refs=["templates/knowledge/concepts/orchestrator-rl-retrieval.md"],
    )


def still_stale(folder: Optional[Path] = None) -> Optional[bool]:
    """Registry clear probe: True while any stale pin remains, False once none
    does, None when the project list cannot be read."""
    pins = find_stale_pins(folder=folder)
    if pins is None:
        return None
    return bool(pins)


# ---------------------------------------------------------------------------
# RL server units
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RLUnit:
    """A login-time service that runs an RL server."""

    #: ``systemd`` / ``launchd`` / ``schtasks``.
    kind: str
    name: str
    command: str
    #: The unit file (systemd / launchd); empty for a Scheduled Task.
    path: str = ""
    #: The command references this VCO install (an older VCO wrote it).
    vco_root: bool = False
    #: The unit's environment as text (systemd ``Environment=`` values,
    #: launchd ``EnvironmentVariables`` as ``K=V``); empty when it has none.
    env: str = ""

    @property
    def vco_legacy(self) -> bool:
        """Positively a legacy VCO RL server: it references this install, runs
        one of VCO's namespaced RL server modules, or runs the generic
        ``-m rl_server.rl_server`` WITH a VCO marker (its name or a VCO RL
        port — :func:`_has_vco_rl_marker`)."""
        if self.vco_root or is_vco_legacy_rl_command(self.command):
            return True
        return bool(_GENERIC_RL_MODULE.search(self.command or "")) and _has_vco_rl_marker(
            self.name, self.command, self.env)

    def stop_commands(self) -> list[str]:
        """The stop/disable commands — only for a unit positively identified
        as a legacy VCO RL server (:attr:`vco_legacy`); none otherwise."""
        if not self.vco_legacy:
            return []
        if self.kind == "systemd":
            return [f"systemctl --user cat {self.name}",
                    f"systemctl --user disable --now {self.name}"]
        if self.kind == "launchd":
            return [f"launchctl bootout gui/$(id -u) {shlex.quote(self.path)}"]
        return [f'schtasks /End /TN "{self.name}"', f'schtasks /Change /TN "{self.name}" /DISABLE']


def runs_rl_server(command: str) -> bool:
    """Does a service command start an RL server process?"""
    return bool(_RL_SERVER_CMD.search(command or ""))


def is_vco_legacy_rl_command(command: str) -> bool:
    """Does a service command run one of VCO's own pre-container RL server
    modules (:data:`_VCO_LEGACY_RL_MODULE`)?"""
    return bool(_VCO_LEGACY_RL_MODULE.search(command or ""))


def _has_vco_rl_marker(name: str, command: str, env: str) -> bool:
    """A VCO marker beside a generic ``-m rl_server.rl_server``: the unit is
    named ``rl-server-<slug>``, or a VCO RL port appears in its command or
    environment. (The third marker, this install's path, is
    :attr:`RLUnit.vco_root`.)"""
    stem = re.sub(r"\.service$", "", (name or "").strip(), flags=re.IGNORECASE)
    if _VCO_RL_UNIT_NAME.search(stem):
        return True
    return bool(_VCO_RL_PORT.search(f"{command or ''}\n{env or ''}"))


def _systemd_env_text(text: str) -> str:
    """Every ``Environment=`` value of a unit file, one per line."""
    return "\n".join(m.group(1) for m in re.finditer(r"^\s*Environment=(.*)$", text, re.MULTILINE))


def _systemd_units(home: Path, install_root: Path) -> list[RLUnit]:
    from vco_lib.unit_reconcile import _execstart_references_root, _parse_execstart  # noqa: PLC0415

    unit_dir = home / ".config" / "systemd" / "user"
    out: list[RLUnit] = []
    try:
        files = sorted(unit_dir.glob("*.service")) if unit_dir.is_dir() else []
    except OSError:
        return out
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        cmd = _parse_execstart(text)
        if cmd and runs_rl_server(cmd):
            out.append(RLUnit("systemd", path.name, cmd, str(path),
                              _execstart_references_root(cmd, install_root),
                              _systemd_env_text(text)))
    return out


def _launchd_units(home: Path, install_root: Path) -> list[RLUnit]:
    import plistlib  # noqa: PLC0415

    agent_dir = home / "Library" / "LaunchAgents"
    out: list[RLUnit] = []
    try:
        files = sorted(agent_dir.glob("*.plist")) if agent_dir.is_dir() else []
    except OSError:
        return out
    for path in files:
        try:
            data = plistlib.loads(path.read_bytes())
        except Exception:  # noqa: BLE001 — an unreadable plist is not ours to judge
            continue
        args = data.get("ProgramArguments") or ([data["Program"]] if data.get("Program") else [])
        cmd = " ".join(str(a) for a in args)
        if runs_rl_server(cmd):
            env = data.get("EnvironmentVariables")
            env_text = ("\n".join(f"{k}={v}" for k, v in env.items())
                        if isinstance(env, dict) else "")
            out.append(RLUnit("launchd", str(data.get("Label") or path.stem), cmd, str(path),
                              str(install_root) in cmd, env_text))
    return out


def _schtasks_units(runner: Callable[[Sequence[str]], str], install_root: Path) -> list[RLUnit]:
    import csv  # noqa: PLC0415
    import io  # noqa: PLC0415

    try:
        text = runner(["schtasks", "/Query", "/FO", "CSV", "/V"])
    except Exception:  # noqa: BLE001 — cannot list → nothing named
        return []
    out: list[RLUnit] = []
    seen: set[str] = set()
    for row in csv.DictReader(io.StringIO(text or "")):
        name = str(row.get("TaskName") or "").strip()
        cmd = str(row.get("Task To Run") or "").strip()
        if name and name not in seen and runs_rl_server(cmd):
            seen.add(name)
            out.append(RLUnit("schtasks", name, cmd, "", str(install_root).lower() in cmd.lower()))
    return out


def _schtasks_default(argv: Sequence[str]) -> str:
    return subprocess.run(list(argv), capture_output=True, **_text_kwargs(), timeout=20,
                          check=False).stdout


def find_rl_units(*, home: Optional[Path] = None, install_root: Optional[Path] = None,
                  platform: Optional[str] = None,
                  schtasks: Callable[[Sequence[str]], str] = _schtasks_default) -> list[RLUnit]:
    """Every login-time service on this machine that runs an RL server."""
    from vco_lib.unit_reconcile import _resolve_home  # noqa: PLC0415

    plat = platform or sys.platform
    root = Path(install_root) if install_root else _install_root()
    h = _resolve_home(home)
    if plat.startswith("linux"):
        return _systemd_units(h, root)
    if plat == "darwin":
        return _launchd_units(h, root)
    if plat.startswith("win"):
        return _schtasks_units(schtasks, root)
    return []


def probe_units(folder: Path, res: Any, ctx: dict) -> list:
    """Doctor probe ``rl_server_units``. Never acts. Nothing found → no finding.

    A unit positively identified as a legacy VCO RL server
    (:attr:`RLUnit.vco_legacy`) is a problem, named with its stop/disable
    commands. A unit that only runs something NAMED ``rl_server`` is described
    (status ok, no command): VCO did not create it and cannot confirm it is a
    leftover, so it prints nothing that would stop it (v0.2.111 B5-M2)."""
    from vco_lib import doctor as d  # noqa: PLC0415

    units = res.resolve_rl_units()
    if not units:
        return []

    def _detail(us: list) -> dict:
        return {"units": [{"kind": u.kind, "name": u.name, "command": u.command,
                           "path": u.path, "vco_root": u.vco_root,
                           "vco_legacy": u.vco_legacy} for u in us]}

    ours = [u for u in units if u.vco_legacy]
    others = [u for u in units if not u.vco_legacy]
    out: list = []
    if ours:
        lines: list[str] = []
        for u in ours:
            origin = ("an older VCO's per-project RL server; the update retires it "
                      "(disabled, unit file backed up) once its entrypoint is gone"
                      if u.vco_root else
                      "a pre-container VCO RL server module, from another checkout")
            lines.append(f"# {u.name} ({origin}): {u.command}")
            lines.extend(u.stop_commands())
        out.append(d.Finding(
            probe="rl_server_units", status=d.STATUS_PROBLEM,
            summary=(f"{len(ours)} login-time service(s) run a pre-container VCO RL "
                     "server (VCO's reranker is the vct-rl-reranker container; nothing "
                     "uses these): " + ", ".join(u.name for u in ours)),
            fix=d.FIX_DEFER, command="\n".join(lines), detail=_detail(ours),
        ))
    if others:
        out.append(d.Finding(
            probe="rl_server_units", status=d.STATUS_OK,
            summary=(f"{len(others)} login-time service(s) run a program named rl_server "
                     "that VCO did not create and does not use (left alone): "
                     + "; ".join(f"{u.name}: {u.command}" for u in others)),
            detail=_detail(others),
        ))
    return out


# ---------------------------------------------------------------------------
# the legacy corpus
# ---------------------------------------------------------------------------


def _install_root() -> Path:
    import vco_lib  # noqa: PLC0415

    return Path(vco_lib.__file__).resolve().parent.parent


def legacy_corpus(root: Optional[Path] = None) -> list[tuple[str, int]]:
    """``(name, bytes)`` for every RL event log and checkpoint in the legacy
    RL data dir (``.jsonl`` and its ``.bak`` siblings, ``.pt``). Read-only."""
    from vco_lib.paths import legacy_claude_rl_data_dir  # noqa: PLC0415

    base = Path(root) if root is not None else legacy_claude_rl_data_dir()
    out: list[tuple[str, int]] = []
    try:
        entries = sorted(base.iterdir()) if base.is_dir() else []
    except OSError:
        return out
    for p in entries:
        if p.is_file() and (".jsonl" in p.name or p.suffix == ".pt"):
            try:
                out.append((p.name, p.stat().st_size))
            except OSError:
                continue
    return out


def probe_legacy_corpus(folder: Path, res: Any, ctx: dict) -> list:
    """Doctor probe ``rl_legacy_corpus`` (informational).

    The legacy RL data is KEPT where it is and is NOT imported by the update:
    the importer (``claude_mcp_servers/scripts/migrate_rl_jsonl_to_db.py``)
    POSTs every line through the hub, which an update stops for the binary
    swap, and a corpus this size takes far longer than an update should; and
    whether events another program wrote belong in this machine's training
    store is the owner's decision. The finding says where the data is and the
    import command (dry run first)."""
    from vco_lib import doctor as d  # noqa: PLC0415

    files = res.resolve_rl_legacy_corpus()
    if not files:
        return []
    from vco_lib.paths import legacy_claude_rl_data_dir  # noqa: PLC0415

    base = legacy_claude_rl_data_dir()
    total = sum(n for _f, n in files)
    importer = _install_root() / "claude_mcp_servers" / "scripts" / "migrate_rl_jsonl_to_db.py"
    # The importer renames each log it imported to *.pre-db-migration*.bak:
    # imported = such a file exists and no plain event log is left.
    imported = (any(".pre-db-migration" in f for f, _n in files)
                and not any(f.endswith(".jsonl") for f, _n in files))
    return [d.Finding(
        probe="rl_legacy_corpus", status=d.STATUS_OK,
        summary=(f"legacy RL data kept at {base} ({len(files)} file(s), "
                 f"{total / 1_048_576:.0f} MB): VCO never deletes it"
                 + ("; its event log was imported into launcher.db earlier"
                    if imported else
                    "; it is not imported into launcher.db automatically — to import it "
                    f"(the hub must be running): {sys.executable} {importer} --dry-run, "
                    "then the same command without --dry-run")),
        detail={"dir": str(base), "files": [{"name": f, "bytes": n} for f, n in files],
                "importer": str(importer)},
    )]


# ---------------------------------------------------------------------------
# launcher.db MCP rows that run a foreign interpreter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ForeignMcpRow:
    project: str
    folder: str
    mcp: str
    command: str
    source_file: str


def find_foreign_mcp_rows(db_path: Optional[Path] = None,
                          install_root: Optional[Path] = None) -> Optional[list[ForeignMcpRow]]:
    """Rows of ``project_mcp_servers`` for a bundled Python MCP whose command
    is an absolute interpreter path outside this install (and outside the
    project). ``None`` when launcher.db cannot be read."""
    from vco_lib.launcher_db_reader import _open_db_readonly  # noqa: PLC0415

    root = Path(install_root) if install_root else _install_root()
    try:
        conn = _open_db_readonly(db_path)
    except Exception:  # noqa: BLE001
        return None
    if conn is None:
        return None
    try:
        rows = conn.execute(
            "SELECT p.name, p.folder_path, m.mcp_name, m.command, m.source_file "
            "FROM project_mcp_servers m JOIN projects p ON p.id = m.project_id "
            "WHERE m.source = 'bundled'").fetchall()
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()
    out: list[ForeignMcpRow] = []
    for name, folder, mcp, command, source_file in rows:
        cmd = str(command or "")
        if str(mcp) not in _PYTHON_BUNDLED_MCPS or not os.path.isabs(cmd):
            continue
        if "python" not in Path(cmd).name.lower():
            continue
        if _under(cmd, root) or (folder and _under(cmd, Path(str(folder)))):
            continue
        out.append(ForeignMcpRow(str(name or ""), str(folder or ""), str(mcp), cmd,
                                 str(source_file or "")))
    return sorted(out, key=lambda r: (r.project.lower(), r.mcp))


def _under(path: str, root: Path) -> bool:
    """Is this interpreter's own place below ``root``? The last link is not
    followed: a POSIX venv's python is one, to the system's python."""
    try:
        Path(path).parent.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def probe_mcp_rows(folder: Path, res: Any, ctx: dict) -> list:
    """Doctor probe ``mcp_rows_foreign_interpreter``: names launcher.db MCP
    rows whose bundled server runs an interpreter outside this VCO install.
    Never rewrites them (their content came from a project's own config)."""
    from vco_lib import doctor as d  # noqa: PLC0415

    rows = res.resolve_foreign_mcp_rows()
    if not rows:
        return []
    lines = []
    for r in rows:
        where = (f"{Path(r.folder) / r.source_file}" if r.source_file
                 else "no project file (an older registration)")
        lines.append(f"# {r.project} / {r.mcp}: {r.command} (mirrored from {where})")
    lines.append("VCO registers these servers in ~/.claude.json from this install. If the "
                 "named project file still carries such an entry, remove or repoint it "
                 "there; otherwise the row is a launcher record from an older registration")
    return [d.Finding(
        probe="mcp_rows_foreign_interpreter", status=d.STATUS_PROBLEM,
        summary=(f"{len(rows)} launcher MCP row(s) run a bundled server with an interpreter "
                 "outside this VCO install: "
                 + ", ".join(f"{r.project}/{r.mcp}" for r in rows)),
        fix=d.FIX_DEFER, command="\n".join(lines),
        detail={"rows": [r.__dict__ for r in rows]},
    )]


__all__ = [
    "CID_ENV_PIN_STALE", "ForeignMcpRow", "RLUnit", "StalePin", "doctor_entry",
    "fetch_health", "find_foreign_mcp_rows", "find_rl_units", "find_stale_pins",
    "legacy_corpus", "pin_keys_on_disk", "pin_remedy", "probe_env_pins",
    "probe_legacy_corpus", "probe_mcp_rows", "probe_units", "runs_rl_server",
    "stale_pin_for", "still_stale",
]
