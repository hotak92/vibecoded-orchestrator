# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A pid named by ``hub.pid`` is force-stopped only while it is vct-hub.

Every process signalled here is a child of the test.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import install
from vco_lib import hub_process

REPO_ROOT = Path(__file__).resolve().parent.parent
CASES = json.loads(
    (REPO_ROOT / "tests/fixtures/hub_exe_name_cases.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c['name']}|win={c['windows']}")
def test_the_shared_name_table_holds(case):
    assert hub_process.hub_exe_name_match(case["name"], windows=case["windows"]) is case["hub"]


@pytest.fixture
def spawn(tmp_path):
    """Start a sleeper whose executable FILE is called ``name``."""
    children: list = []

    def start(name: str) -> subprocess.Popen:
        if sys.platform == "win32":
            exe = tmp_path / f"{name}.exe"
            shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", exe)
            argv = [str(exe), "-n", "120", "127.0.0.1"]
            child = subprocess.Popen(argv, stdout=subprocess.DEVNULL)
        else:
            exe = tmp_path / name
            source = shutil.which("sleep")
            assert source
            shutil.copy(os.path.realpath(source), exe)
            exe.chmod(0o755)
            # argv0 stays "sleep": a multi-call binary picks its applet by it.
            child = subprocess.Popen(["sleep", "120"], executable=str(exe))
        children.append(child)
        deadline = time.monotonic() + 10
        while hub_process._read_exe(child.pid) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child.poll() is None, "fixture: the sleeper must be running"
        return child

    yield start
    for child in children:
        child.kill()
        child.wait()


def _alive(child):
    """Reaps, so an exited child does not read as alive."""
    return lambda _pid: child.poll() is None


posix_copy = pytest.mark.skipif(
    sys.platform == "darwin", reason="macOS kills a renamed copy of a signed platform binary")


@posix_copy
def test_a_live_hub_is_force_killed(spawn):
    child = spawn("vct-hub")
    assert hub_process.hub_identity(child.pid)[0] == hub_process.HUB
    assert hub_process.force_kill_hub(child.pid, alive=_alive(child), grace=10) == hub_process.KILLED
    assert child.poll() is not None


@posix_copy
def test_a_live_process_that_is_not_the_hub_is_left_alone(spawn):
    child = spawn("editor")
    assert hub_process.force_kill_hub(child.pid, alive=_alive(child)) == hub_process.NOT_HUB
    time.sleep(0.3)
    assert child.poll() is None, "a process that is not the hub was killed"


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="Linux names a replaced binary this way")
def test_a_hub_whose_binary_was_replaced_on_disk_is_still_the_hub(spawn, tmp_path):
    child = spawn("vct-hub")
    (tmp_path / "vct-hub").unlink()
    verdict, exe = hub_process.hub_identity(child.pid)
    assert exe is not None and exe.name == "vct-hub (deleted)"
    assert verdict == hub_process.HUB


@posix_copy
def test_an_unreadable_identity_kills_nothing(spawn, monkeypatch):
    child = spawn("vct-hub")

    def refuse(_pid):
        raise OSError("no process table")

    monkeypatch.setattr(hub_process, "_read_exe", refuse)
    assert hub_process.force_kill_hub(child.pid, alive=_alive(child)) == hub_process.UNREADABLE
    time.sleep(0.3)
    assert child.poll() is None


@posix_copy
def test_the_update_clears_a_stale_lockfile_and_leaves_its_process_alone(
        spawn, tmp_path, monkeypatch, capsys):
    """install.py end to end: no ``--stop``, no signal, the update goes on."""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("VCT_STATE_DIR", str(state))
    child = spawn("editor")
    pid_file = state / "hub.pid"
    pid_file.write_text(f"{child.pid}\n0.2.112\n", encoding="utf-8")
    ran: list = []
    monkeypatch.setattr(install.subprocess, "run", lambda cmd, **_k: ran.append(cmd))
    binary = tmp_path / "hub-binary"
    binary.write_text("", encoding="utf-8")
    if sys.platform == "win32":  # the identity reader itself runs PowerShell
        exe = tmp_path / "editor.exe"
        monkeypatch.setattr(hub_process, "_read_exe", lambda _pid: exe)

    assert install._stop_running_vct_hub_for_update(binary) is False
    assert ran == []
    assert not pid_file.exists()
    assert child.poll() is None
    assert "not vct-hub" in capsys.readouterr().out


def test_an_unreadable_identity_leaves_the_lockfile_and_says_what_to_do(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    pid_file = tmp_path / "hub.pid"
    pid_file.write_text("4242\n", encoding="utf-8")
    monkeypatch.setattr(install, "_pid_is_alive_for_deferral", lambda _pid: True)
    monkeypatch.setattr(hub_process, "hub_identity", lambda _pid: (hub_process.UNREADABLE, None))
    clock = iter(range(1000, 100000, 100))
    monkeypatch.setattr(install.time, "time", lambda: float(next(clock)))
    # Fail loudly rather than signal a pid this test did not spawn.
    monkeypatch.setattr(os, "kill", lambda *_a: pytest.fail("signalled an unidentified pid"))

    assert install._stop_running_vct_hub_for_update(None) is False
    assert pid_file.exists()
    assert "delete" in capsys.readouterr().out


def test_only_the_lockfile_that_names_the_pid_is_removed(tmp_path):
    pid_file = tmp_path / "hub.pid"
    for other in ("77\n0.2.112\n", "junk\n", ""):
        pid_file.write_text(other, encoding="utf-8")
        hub_process.remove_lockfile_naming(pid_file, 42)
        assert pid_file.read_text(encoding="utf-8") == other
    pid_file.write_text("42\n0.2.112\n", encoding="utf-8")
    hub_process.remove_lockfile_naming(pid_file, 42)
    assert not pid_file.exists()
    hub_process.remove_lockfile_naming(pid_file, 42)  # already gone is fine


# ── "is the hub running?" ────────────────────────────────────────────────
@posix_copy
def test_only_a_live_hub_reads_as_running(spawn, tmp_path, monkeypatch):
    """A reused pid taken for the hub would keep every hub from starting."""
    from vco_lib import hub_ensure

    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "state"))
    pid_file = hub_ensure.hub_pid_file()
    pid_file.parent.mkdir(parents=True)
    hub, other = spawn("vct-hub"), spawn("editor")
    pid_file.write_text(f"{hub.pid}\n0.2.112\n", encoding="utf-8")
    assert hub_ensure.is_running() is True
    pid_file.write_text(f"{other.pid}\n0.2.112\n", encoding="utf-8")
    assert hub_ensure.is_running() is False
    hub.kill()
    hub.wait()
    pid_file.write_text(f"{hub.pid}\n0.2.112\n", encoding="utf-8")
    assert hub_ensure.is_running() is False


def test_the_executable_of_a_live_process_is_read_on_this_os():
    """Runs the per-OS reader for real (Win32 API, /proc, ps)."""
    exe = hub_process._read_exe(os.getpid())
    assert exe is not None and exe.name
    assert hub_process.pid_is_hub(os.getpid()) is False
