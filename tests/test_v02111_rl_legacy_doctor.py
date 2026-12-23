# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111: the doctor names the leftovers of the pre-container RL servers
(``vco_lib.rl_legacy``) — and never acts on them.

* stale ``RL_SERVER_URL`` / ``RL_SERVER_PORT`` pins in a project's settings env
  → ``rl_server_env_pin_stale`` (action_required, self-resolving), each key +
  file named; a pin to a protocol-2 server is the user's choice (not named);
* login-time services that run an RL server → named with stop/disable
  commands, never stopped;
* the legacy RL corpus → named as kept (never deleted, not auto-imported);
* launcher MCP rows whose bundled server runs a foreign interpreter → named,
  never rewritten.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _p in (str(REPO), str(REPO / "claude_mcp_servers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.common.launcher_db_fixture import insert_rows, make_launcher_db  # noqa: E402
from vco_lib import doctor, rl_legacy  # noqa: E402
from vco_lib.deferral_probes import PROBES as CLEAR_PROBES, ProbeContext  # noqa: E402

LEGACY = {"ok": True, "model": "RLModel loaded"}
GOOD = {"ok": True, "protocol_version": 2}


def _project(root: Path, name: str, settings: dict | None = None,
             local: dict | None = None) -> Path:
    folder = root / name
    (folder / ".claude").mkdir(parents=True)
    if settings is not None:
        (folder / ".claude" / "settings.json").write_text(
            json.dumps({"env": settings}), encoding="utf-8")
    if local is not None:
        (folder / ".claude" / "settings.local.json").write_text(
            json.dumps({"env": local}), encoding="utf-8")
    return folder


def _health(table: dict):
    return lambda url: table.get(url)


def _stale(pairs, table: dict) -> list:
    pins = rl_legacy.find_stale_pins(pairs, _health(table))
    assert pins is not None
    return pins


# --------------------------------------------------------------------------
# env pins
# --------------------------------------------------------------------------


def test_a_pin_to_a_legacy_server_is_named_with_every_key_and_file(tmp_path):
    gamma = _project(tmp_path, "Gamma", {"RL_SERVER_PORT": "11444"},
                   {"RL_SERVER_URL": "http://localhost:11444"})
    pins = _stale([("Gamma", gamma)], {"http://localhost:11444": LEGACY})
    assert len(pins) == 1
    pin = pins[0]
    assert pin.url == "http://localhost:11444" and pin.why == "pre-protocol-2 server"
    assert pin.keys == (("RL_SERVER_PORT", ".claude/settings.json"),
                        ("RL_SERVER_URL", ".claude/settings.local.json"))
    remedy = rl_legacy.pin_remedy(pins)
    assert f'remove "RL_SERVER_PORT" from the "env" block of {gamma / ".claude/settings.json"}' in remedy
    assert f'remove "RL_SERVER_URL" from the "env" block of {gamma / ".claude/settings.local.json"}' in remedy


def test_a_pin_nothing_answers_is_named(tmp_path):
    beta = _project(tmp_path, "Beta", {"RL_SERVER_PORT": "11441"})
    pins = _stale([("Beta", beta)], {})
    assert [p.why for p in pins] == ["no answer"]
    assert pins[0].url == "http://127.0.0.1:11441"


def test_leave_alone_a_pin_to_a_protocol_2_server_and_an_unpinned_project(tmp_path):
    mine = _project(tmp_path, "Mine", {"RL_SERVER_URL": "http://10.0.0.5:9000"})
    plain = _project(tmp_path, "Plain", {"KG_COLLECTION": "X"})
    pins = _stale([("Mine", mine), ("Plain", plain)], {"http://10.0.0.5:9000": GOOD})
    assert pins == []


def test_the_scan_never_writes_a_settings_file(tmp_path):
    gamma = _project(tmp_path, "Gamma", {"RL_SERVER_PORT": "11444"})
    path = gamma / ".claude" / "settings.json"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    _stale([("Gamma", gamma)], {})
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def _run(res: doctor.DoctorResolvers, folder: Path, probe: str):
    fn, _scopes = doctor.PROBES[probe]
    return fn(folder, res, {})


def test_doctor_emits_then_clears_the_condition(tmp_path):
    gamma = _project(tmp_path, "Gamma", {"RL_SERVER_PORT": "11444"})
    stale = _stale([("Gamma", gamma)], {})
    res = doctor.DoctorResolvers(rl_stale_pins=lambda f: stale)
    [finding] = _run(res, tmp_path, "rl_server_env_pins")
    assert finding.is_problem and finding.condition_id == rl_legacy.CID_ENV_PIN_STALE
    report = doctor.DoctorReport(folder=tmp_path, scope=doctor.SCOPE_FULL, findings=[finding])
    [entry] = doctor.deferral_entries_for(report)
    assert entry.condition_id == "rl_server_env_pin_stale"
    assert entry.disposition == "action_required"
    assert entry.dismiss_fields == {"pins": ["Gamma:RL_SERVER_PORT@.claude/settings.json"]}
    assert "settings.json" in entry.command_to_apply

    clean = doctor.DoctorResolvers(rl_stale_pins=lambda f: [])
    [ok] = _run(clean, tmp_path, "rl_server_env_pins")
    assert ok.status == doctor.STATUS_OK
    report = doctor.DoctorReport(folder=tmp_path, scope=doctor.SCOPE_FULL, findings=[ok])
    assert doctor.healthy_condition_ids(report) == ["rl_server_env_pin_stale"]

    unknown = doctor.DoctorResolvers(rl_stale_pins=lambda f: None)
    assert _run(unknown, tmp_path, "rl_server_env_pins") == []


def test_the_clear_probe_reads_the_same_scan(tmp_path, monkeypatch):
    gamma = _project(tmp_path, "Gamma", {"RL_SERVER_PORT": "11444"})
    probe = CLEAR_PROBES["rl_server_env_pin_still_stale"]
    monkeypatch.setattr(rl_legacy, "fetch_health", lambda url, timeout=1.5: None)
    # The project list = the registry (none under the suite's redirect) + ctx.folder.
    assert probe(ProbeContext(folder=gamma)) is True
    (gamma / ".claude" / "settings.json").write_text(json.dumps({"env": {}}), encoding="utf-8")
    assert probe(ProbeContext(folder=gamma)) is False


# --------------------------------------------------------------------------
# RL-server units
# --------------------------------------------------------------------------


def _unit(home: Path, name: str, execstart: str) -> Path:
    d = home / ".config" / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(f"[Service]\nExecStart={execstart}\n", encoding="utf-8")
    return p


def test_rl_server_units_are_named_with_their_commands_and_left_alone(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "vco"
    foreign = _unit(home, "rl-server-claude.service",
                    "/m/.venv/bin/python -m orchestrator.context.rl_server --port 11439")
    ours = _unit(home, "rl-server-vcodev.service",
                 f"{root.as_posix()}/.venv/bin/python -m rl_server.rl_server --port 11442")
    other = _unit(home, "vct-hub.service", "/x/vct-hub --foreground")
    before = {p: p.read_bytes() for p in (foreign, ours, other)}
    units = rl_legacy.find_rl_units(home=home, install_root=root, platform="linux")
    assert [(u.name, u.vco_root) for u in units] == [
        ("rl-server-claude.service", False), ("rl-server-vcodev.service", True)]
    res = doctor.DoctorResolvers(rl_units=lambda: units)
    [finding] = _run(res, tmp_path, "rl_server_units")
    assert finding.is_problem and finding.condition_id == ""
    assert "systemctl --user disable --now rl-server-claude.service" in finding.command
    assert "systemctl --user disable --now rl-server-vcodev.service" in finding.command
    assert "pre-container VCO RL server module" in finding.command
    assert all(p.read_bytes() == b for p, b in before.items())


@pytest.mark.parametrize("execstart", [
    "/opt/lab/.venv/bin/python -m mylab.rl_server --port 9000",
    "/usr/bin/python3 /opt/lab/rl_server.py",
    "/usr/bin/python3 -m rl_server",
])
def test_unit_not_identified_as_vco_is_described_without_a_stop_command(tmp_path, execstart):
    """v0.2.111 B5-M2 leave-alone: ``rl_server`` is a generic name. A unit VCO
    cannot positively identify as one of its own legacy RL servers (not under
    this install, not one of VCO's RL server modules) is described only — no
    systemctl / launchctl / schtasks command is printed for it."""
    home = tmp_path / "home"
    root = tmp_path / "vco"
    path = _unit(home, "lab-rl.service", execstart)
    before = path.read_bytes()
    units = rl_legacy.find_rl_units(home=home, install_root=root, platform="linux")
    assert [(u.name, u.vco_legacy) for u in units] == [("lab-rl.service", False)]
    assert units[0].stop_commands() == []
    [finding] = _run(doctor.DoctorResolvers(rl_units=lambda: units), tmp_path, "rl_server_units")
    assert not finding.is_problem
    assert finding.command == ""
    assert "systemctl" not in finding.summary and "disable" not in finding.summary
    assert "lab-rl.service" in finding.summary and "left alone" in finding.summary
    assert path.read_bytes() == before


def test_mixed_units_only_the_vco_one_gets_commands(tmp_path):
    """Act + leave-alone in one run: the legacy VCO unit is a problem with
    its commands; the foreign one is a separate, command-free note."""
    home = tmp_path / "home"
    root = tmp_path / "vco"
    _unit(home, "rl-server-vcodev.service",
          f"{root.as_posix()}/.venv/bin/python -m rl_server.rl_server --port 11442")
    _unit(home, "lab-rl.service", "/opt/lab/.venv/bin/python -m mylab.rl_server")
    units = rl_legacy.find_rl_units(home=home, install_root=root, platform="linux")
    findings = _run(doctor.DoctorResolvers(rl_units=lambda: units), tmp_path, "rl_server_units")
    problem = [f for f in findings if f.is_problem]
    note = [f for f in findings if not f.is_problem]
    assert len(problem) == 1 and len(note) == 1
    assert "disable --now rl-server-vcodev.service" in problem[0].command
    assert "lab-rl.service" not in problem[0].command
    assert note[0].command == "" and "lab-rl.service" in note[0].summary


def _unit_text(home: Path, name: str, body: str) -> Path:
    d = home / ".config" / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(body, encoding="utf-8")
    return p


def test_r4_l2_a_foreign_generic_rl_server_module_is_left_alone(tmp_path):
    """v0.2.111 R4-L2 leave-alone: ``-m rl_server.rl_server`` is what any
    project with its own ``rl_server/rl_server.py`` runs. Without a VCO marker
    (an ``rl-server-<slug>`` name, a VCO RL port, this install's path) it is
    described only — no disable command is printed."""
    home = tmp_path / "home"
    root = tmp_path / "vco"
    path = _unit_text(home, "lab-rl.service",
                      "[Service]\nEnvironment=PORT=8000 MODE=train\n"
                      "ExecStart=/opt/lab/.venv/bin/python -m rl_server.rl_server --port 8000\n")
    before = path.read_bytes()
    units = rl_legacy.find_rl_units(home=home, install_root=root, platform="linux")
    assert [(u.name, u.vco_legacy) for u in units] == [("lab-rl.service", False)]
    assert units[0].stop_commands() == []
    [finding] = _run(doctor.DoctorResolvers(rl_units=lambda: units), tmp_path, "rl_server_units")
    assert not finding.is_problem and finding.command == ""
    assert "disable" not in finding.summary and "left alone" in finding.summary
    assert path.read_bytes() == before


@pytest.mark.parametrize("name, body", [
    # the name older VCO gave the unit
    ("rl-server-acme.service",
     "[Service]\nExecStart=/elsewhere/.venv/bin/python -m rl_server.rl_server\n"),
    # a VCO RL port on the command line
    ("lab.service",
     "[Service]\nExecStart=/elsewhere/.venv/bin/python -m rl_server.rl_server --port 11439\n"),
    # a per-project window port in the environment
    ("lab.service",
     "[Service]\nEnvironment=\"RL_SERVER_PORT=11533\"\n"
     "ExecStart=/elsewhere/.venv/bin/python -m rl_server.rl_server\n"),
])
def test_r4_l2_vco_legacy_generic_module_with_a_marker_is_recognised(tmp_path, name, body):
    home = tmp_path / "home"
    _unit_text(home, name, body)
    units = rl_legacy.find_rl_units(home=home, install_root=tmp_path / "vco", platform="linux")
    assert [(u.name, u.vco_root, u.vco_legacy) for u in units] == [(name, False, True)]
    assert units[0].stop_commands()[-1] == f"systemctl --user disable --now {name}"


@pytest.mark.parametrize("cmd, env, hit", [
    ("-m rl_server.rl_server --port 114390", "", False),
    ("-m rl_server.rl_server --port=11442", "", True),
    ("-m rl_server.rl_server --host 0.0.0.0:11900", "", True),
    ("-m rl_server.rl_server", "RL_SERVER_URL=http://localhost:11438", True),
    ("-m rl_server.rl_server", "RL_SERVER_PORT=11901", False),
    ("-m rl_server.rl_server --port 11440", "", False),
])
def test_r4_l2_port_marker(cmd, env, hit):
    assert rl_legacy.RLUnit("systemd", "lab.service", cmd, env=env).vco_legacy is hit


def test_no_rl_unit_no_finding(tmp_path):
    res = doctor.DoctorResolvers(rl_units=lambda: [])
    assert _run(res, tmp_path, "rl_server_units") == []


def test_launchd_and_schtasks_shapes(tmp_path):
    import plistlib

    home = tmp_path / "home"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "rl.plist").write_bytes(plistlib.dumps(
        {"Label": "local.rl", "ProgramArguments": ["/py", "-m", "rl_server.rl_server"],
         "EnvironmentVariables": {"RL_SERVER_PORT": "11533"}}))
    (agents / "other.plist").write_bytes(plistlib.dumps(
        {"Label": "local.other", "ProgramArguments": ["/bin/true"]}))
    units = rl_legacy.find_rl_units(home=home, install_root=tmp_path, platform="darwin")
    assert [u.name for u in units] == ["local.rl"]
    assert units[0].stop_commands()[0].startswith("launchctl bootout gui/$(id -u) ")

    csv = ('"HostName","TaskName","Task To Run"\r\n'
           '"PC","\\RL server","C:\\py\\python.exe -m rl_server.rl_server --port 11439"\r\n'
           '"PC","\\Other","C:\\x.exe"\r\n')
    units = rl_legacy.find_rl_units(home=home, install_root=tmp_path, platform="win32",
                                    schtasks=lambda argv: csv)
    assert [u.name for u in units] == ["\\RL server"]
    assert units[0].stop_commands() == ['schtasks /End /TN "\\RL server"',
                                        'schtasks /Change /TN "\\RL server" /DISABLE']


@pytest.mark.parametrize("cmd,hit", [
    ("/v/python -m orchestrator.context.rl_server --port 11439", True),
    ("/v/python -m rl_server.rl_server --port 11442", True),
    ("python /a/rl_server.py", True),
    ("python -m foo --log /tmp/rl_server.log", False),
    ("python -m rl_server_tools", False),
])
def test_runs_rl_server(cmd, hit):
    assert rl_legacy.runs_rl_server(cmd) is hit


# --------------------------------------------------------------------------
# legacy corpus
# --------------------------------------------------------------------------


def test_the_legacy_corpus_is_named_as_kept_with_the_import_command(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    data = claude / "retrieval_rl_data"
    data.mkdir(parents=True)
    (data / "rl_events.jsonl").write_text('{"x": 1}\n', encoding="utf-8")
    (data / "rl_model_1024.pt").write_bytes(b"\0" * 10)
    (data / "notes.txt").write_text("n", encoding="utf-8")
    monkeypatch.setenv("VCT_CLAUDE_DIR", str(claude))
    files = rl_legacy.legacy_corpus()
    assert [f for f, _n in files] == ["rl_events.jsonl", "rl_model_1024.pt"]
    before = {p.name: p.read_bytes() for p in data.iterdir()}
    [finding] = _run(doctor.DoctorResolvers(rl_legacy_corpus=lambda: files), tmp_path,
                     "rl_legacy_corpus")
    assert finding.status == doctor.STATUS_OK
    assert "never deletes it" in finding.summary
    importer = REPO / "claude_mcp_servers" / "scripts" / "migrate_rl_jsonl_to_db.py"
    assert f"{importer} --dry-run" in finding.summary
    assert importer.is_file()  # the printed command exists
    assert {p.name: p.read_bytes() for p in data.iterdir()} == before


def test_an_imported_corpus_says_so(tmp_path):
    files = [("rl_events.jsonl.pre-db-migration.bak", 5)]
    [finding] = _run(doctor.DoctorResolvers(rl_legacy_corpus=lambda: files), tmp_path,
                     "rl_legacy_corpus")
    assert "imported into launcher.db earlier" in finding.summary


def test_no_corpus_no_finding(tmp_path):
    assert _run(doctor.DoctorResolvers(rl_legacy_corpus=lambda: []), tmp_path,
                "rl_legacy_corpus") == []


# --------------------------------------------------------------------------
# launcher MCP rows with a foreign interpreter
# --------------------------------------------------------------------------


def _db(path: Path, rows: list[tuple]) -> Path:
    """A real-schema launcher.db (the shared fixture) with one project and one
    MCP row per tuple."""
    db = make_launcher_db(path, projects=[
        {"project_id": pid, "name": name, "folder_path": folder}
        for pid, name, folder, *_ in rows
    ])
    insert_rows(db, "project_mcp_servers", [
        {"project_id": pid, "mcp_name": mcp, "is_user_added": int(source == "user"),
         "source": source, "source_file": sf, "enabled": 1, "command": cmd,
         "config_json": "{}", "installed_at": 0, "updated_at": 0}
        for pid, _name, _folder, mcp, source, cmd, sf in rows
    ])
    return db


def test_foreign_interpreter_rows_are_named_and_own_rows_left_alone(tmp_path):
    root = tmp_path / "vco"
    db = _db(tmp_path / "launcher.db", [
        ("p1", "Beta", "/w/Beta", "weaviate-kg", "bundled",
         "/w/Claude/claude_mcp_servers/.venv/bin/python", ".claude/settings.json"),
        ("p2", "Own", "/w/Own", "weaviate-kg", "bundled", f"{root}/.venv/bin/python", None),
        ("p3", "Self", "/w/Self", "ollama", "bundled", "/w/Self/.venv/bin/python", None),
        ("p4", "User", "/w/User", "weaviate-kg", "user", "/elsewhere/bin/python", None),
        ("p5", "Npx", "/w/Npx", "playwright", "bundled", "/usr/bin/npx", None),
    ])
    before = db.read_bytes()
    rows = rl_legacy.find_foreign_mcp_rows(db, install_root=root)
    assert rows is not None
    assert [(r.project, r.mcp) for r in rows] == [("Beta", "weaviate-kg")]
    [finding] = _run(doctor.DoctorResolvers(foreign_mcp_rows=lambda: rows), tmp_path,
                     "mcp_rows_foreign_interpreter")
    assert finding.is_problem and str(Path("/w/Beta/.claude/settings.json")) in finding.command
    assert db.read_bytes() == before


def test_a_venv_python_that_links_to_the_system_one_is_still_ours(tmp_path):
    """What every POSIX venv looks like: `.venv/bin/python` is a link out of the
    install. Where the link lives decides, not where it leads."""
    system = tmp_path / "usr" / "bin" / "python3"
    system.parent.mkdir(parents=True)
    system.write_text("")
    pythons = {}
    for name in ("vco", "Own", "Else"):
        pythons[name] = tmp_path / name / ".venv" / "bin" / "python"
        pythons[name].parent.mkdir(parents=True)
        try:
            pythons[name].symlink_to(system)
        except OSError:  # Windows without the right to link: a venv holds a real python.exe there
            pythons[name].write_text("")
    db = _db(tmp_path / "launcher.db", [
        ("p1", "Root", str(tmp_path / "vco"), "weaviate-kg", "bundled", str(pythons["vco"]), None),
        ("p2", "Own", str(tmp_path / "Own"), "weaviate-kg", "bundled", str(pythons["Own"]), None),
        ("p3", "Third", "/w/Third", "weaviate-kg", "bundled", str(pythons["Else"]), None),
    ])
    rows = rl_legacy.find_foreign_mcp_rows(db, install_root=tmp_path / "vco")
    assert rows is not None
    assert [r.project for r in rows] == ["Third"]


def test_an_unreadable_db_is_no_verdict(tmp_path):
    assert rl_legacy.find_foreign_mcp_rows(tmp_path / "missing.db") is None
    assert _run(doctor.DoctorResolvers(foreign_mcp_rows=lambda: None), tmp_path,
                "mcp_rows_foreign_interpreter") == []
