# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Uninstall step [3] stops the native local model server (v0.2.111 PN-5).

On Windows and macOS the local model server is ``llama-server`` run by vct-hub
as its child. The hub stops it on a graceful shutdown; a server left behind (a
hub ended hard — ``vct-hub --stop`` on Windows is ``TerminateProcess``) would
keep VCO's runtime root open while uninstall removes it. So quiesce stops,
after the hub, every process whose executable lies INSIDE that root — and
nothing else.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vco_lib import hook_supervisor as hs  # noqa: E402
from vco_lib import uninstall_quiesce as uq  # noqa: E402
from vco_lib.local_model_server import launch  # noqa: E402


def test_uninstall_windows_taskkill_uses_the_absolute_system32_path(monkeypatch):
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(sys, "platform", "win32")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: calls.append(list(argv)) or
                        subprocess.CompletedProcess(argv, 0))
    assert uq._signal_stdlib(42, force=True)
    assert calls[-1][0] == r"C:\Windows\System32\taskkill.exe"


def test_hook_supervisor_windows_taskkill_uses_the_absolute_system32_path(monkeypatch):
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    calls = []

    class Child:
        def __init__(self):
            self.pid = 43
            self.running = True

        def poll(self):
            return None if self.running else 0

        def terminate(self):
            self.running = False

        def kill(self):
            self.running = False

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(hs.os, "name", "nt")
    monkeypatch.setattr(hs.subprocess, "Popen", Child)
    child = Child()
    assert hs.stop_process_group(child, grace_s=0.01, run=lambda argv, **kwargs:
                                 calls.append(list(argv)) or subprocess.CompletedProcess(argv, 0)) == ""
    assert calls[-1][0] == r"C:\Windows\System32\taskkill.exe"
    assert calls[-1][1:] == ["/T", "/F", "/PID", "43"]


def test_the_runtime_root_and_pid_file_come_from_the_launch_module(tmp_path):
    assert launch.runtime_root(tmp_path) == tmp_path / "local-models-runtime"
    assert launch.pid_path(tmp_path) == tmp_path / "state" / "local-models.pid"
    assert launch.launch_path(tmp_path / "m") == tmp_path / "m" / launch.LAUNCH_FILENAME


def test_the_paths_command_prints_the_native_paths_and_the_key_path(tmp_path, monkeypatch, capsys):
    import json

    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    assert launch.main(["paths", "--json"]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply == {"ok": True, "launch": str(tmp_path / "local-models" / "launch.json"),
                     "runtime_root": str(tmp_path / "local-models-runtime"),
                     "pid_file": str(tmp_path / "state" / "local-models.pid"),
                     # v0.2.111 NETX: the API key FILE every Rust client reads
                     "api_key": str(tmp_path / "keys" / "local-models.key")}


def test_only_executables_inside_the_runtime_root_are_the_native_server(tmp_path):
    root = tmp_path / "local-models-runtime"
    procs = [
        uq.ProcInfo(11, "llama-server", root / "cuda" / "llama-server"),
        uq.ProcInfo(12, "llama-server", tmp_path / "elsewhere" / "llama-server"),  # same name, not ours
        uq.ProcInfo(13, "llama-server", tmp_path / "local-models-runtime-old" / "llama-server"),  # prefix only
        uq.ProcInfo(14, "x", root),  # the root itself is not inside it
        uq.ProcInfo(15, "llama-server", None),  # exe unknown: never assumed
    ]
    found = uq.find_native_servers(root, lister=lambda: procs)
    assert [p.pid for p in found] == [11]


def test_quiesce_stops_the_native_server_after_the_hub_and_before_the_launcher(monkeypatch, tmp_path):
    """A fake hub (its stop recorded) and a fake process table holding a native
    server the hub left behind: the native stop runs after the hub's."""
    root = tmp_path / "local-models-runtime"
    server = uq.ProcInfo(41, "llama-server", root / "cpu" / "llama-server")
    order: list[str] = []
    table = {"native": True}
    monkeypatch.setattr(uq, "_default_runtime_root", lambda: root)
    monkeypatch.setattr(uq, "stop_gateway", lambda **k: order.append("gateway") or ["gw ok"])
    monkeypatch.setattr(uq, "stop_hub", lambda bins: order.append("hub") or ["hub ok"])
    monkeypatch.setattr(uq, "_default_lister", lambda: [server] if table["native"] else [])

    def stopper(pid, exe, *, force_immediately=False):
        # The native path forces at once (PN-7: the server holds no state to flush).
        assert force_immediately is True
        order.append(f"native {pid} {exe.name}")
        table["native"] = False
        return True

    monkeypatch.setattr(uq, "_default_stopper", stopper)
    monkeypatch.setattr(uq, "stop_launchers", lambda *a, **k: order.append("launcher") or ["l ok"])
    audit = uq.quiesce([tmp_path / "launcher"], [], interactive=False, confirm=lambda m: True)
    assert order == ["gateway", "hub", "native 41 llama-server", "launcher"]
    assert any(line.startswith("stopped the native local model server (pid 41") for line in audit)
    assert uq.still_running([], hub_running=lambda: False, gateway_reader=lambda: None,
                            gateway_candidates=[], runtime_root=root) == []


def test_quiesce_says_nothing_when_no_native_server_runs(monkeypatch, tmp_path):
    monkeypatch.setattr(uq, "_default_runtime_root", lambda: tmp_path / "local-models-runtime")
    monkeypatch.setattr(uq, "_default_lister", lambda: [])
    assert uq.stop_native_servers(report_idle=False) == []
    assert uq.stop_native_servers() == ["native local model server not running"]


def test_an_unreadable_process_table_is_reported_never_assumed_stopped(tmp_path):
    def broken():
        raise OSError("table unreadable")

    out = uq.stop_native_servers(runtime_root=tmp_path, lister=broken)
    assert out[0].startswith("WARN: could not check for the native local model server")
    busy = uq.still_running([], hub_running=lambda: False, lister=broken, gateway_reader=lambda: None,
                            gateway_candidates=[], runtime_root=tmp_path)
    assert any("native local model server" in b for b in busy)


def test_still_running_and_the_plan_name_a_native_server(tmp_path):
    root = tmp_path / "local-models-runtime"
    procs = [uq.ProcInfo(7, "llama-server", root / "metal" / "llama-server")]
    busy = uq.still_running([], hub_running=lambda: False, lister=lambda: procs,
                            gateway_reader=lambda: None, gateway_candidates=[], runtime_root=root)
    assert busy == [f"the native local model server (pid 7, {root / 'metal' / 'llama-server'})"]
    plan = uq.plan_lines([], hub_running=lambda: False, lister=lambda: procs, gateway_reader=lambda: None,
                         gateway_candidates=[], runtime_root=root)
    assert any("native local model server running: pid 7" in line for line in plan)


@pytest.mark.skipif(not Path("/proc/self").is_dir(), reason="needs /proc")
def test_a_real_native_server_process_is_stopped_and_a_bystander_is_not(tmp_path):
    """Real processes, all children of THIS test: a copy of the interpreter
    inside a scratch runtime root plays the server; the same binary outside it
    is the bystander a name match would wrongly hit. A copied ``sleep`` is not
    portable: Ubuntu's coreutils multicall build dispatches on argv[0] and exits
    when that copy is named llama-server."""
    interpreter = Path(sys.executable).resolve()
    root = tmp_path / "local-models-runtime"
    (root / "cpu").mkdir(parents=True)
    inside = root / "cpu" / "llama-server"
    shutil.copy2(interpreter, inside)
    outside = tmp_path / "elsewhere" / "llama-server"
    outside.parent.mkdir()
    shutil.copy2(interpreter, outside)
    server = subprocess.Popen([str(inside), "-c", "import time; time.sleep(60)"])
    bystander = subprocess.Popen([str(outside), "-c", "import time; time.sleep(60)"])
    try:
        deadline = time.monotonic() + 10
        while not uq.find_native_servers(root) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert [p.pid for p in uq.find_native_servers(root)] == [server.pid]
        audit = uq.stop_native_servers(runtime_root=root)
        assert audit == [f"stopped the native local model server (pid {server.pid}, {inside})"], audit
        assert server.wait(timeout=10) is not None
        assert bystander.poll() is None, "a same-named process outside the root is left alone"
        assert uq.find_native_servers(root) == []
    finally:
        for p in (server, bystander):
            if p.poll() is None:
                p.kill()
                p.wait()
