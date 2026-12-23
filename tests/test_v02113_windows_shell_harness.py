# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The Windows test harness (tests/common/windows_shell.py) keeps its promises:
it changes only what a TEST starts, and its fakes really run."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common import windows_shell as ws
from tests.common.child_env import child_env


@pytest.fixture
def git_bash(tmp_path, monkeypatch):
    bash = tmp_path / "Git" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_bytes(b"")
    bash.with_name("sh.exe").write_bytes(b"")
    monkeypatch.setattr(ws, "find_bash", lambda: str(bash))
    return bash


def test_bash_is_git_bash_and_the_script_path_has_slashes(git_bash):
    argv = ws.windows_argv(["bash", "-e", "C:\\x\\hook.sh", "C:\\kept\\as is"])
    assert argv == [str(git_bash), "-e", "C:/x/hook.sh", "C:\\kept\\as is"]
    assert ws.windows_argv(["/bin/sh", "-c", "echo C:\\x"]) == [
        str(git_bash.with_name("sh.exe")), "-c", "echo C:\\x"]


def test_a_shebang_file_starts_through_its_interpreter(git_bash, tmp_path):
    script = tmp_path / "tool"
    script.write_bytes(b"#!/usr/bin/env python3\n")
    assert ws.windows_argv([str(script), "a"]) == [sys.executable, str(script), "a"]
    other = tmp_path / "data"
    other.write_bytes(b"no shebang")
    assert ws.windows_argv([str(other)]) == [str(other)]


def test_a_sandboxed_child_env_stays_a_windows_env(monkeypatch):
    monkeypatch.setitem(os.environ, "SystemRoot", "C:\\Windows")
    env = ws.windows_env({"HOME": "/sandbox", "PATH": "x"})
    assert env["SystemRoot"] == "C:\\Windows" and env["USERPROFILE"] == "/sandbox"
    assert env["PATH"] == "x"
    assert ws.windows_env({"systemroot": "kept"}).get("SystemRoot") is None


def test_a_test_home_replaces_the_copied_user_profile(monkeypatch):
    monkeypatch.setenv("HOME", "/real")
    monkeypatch.setenv("USERPROFILE", "/real")
    assert ws.windows_env({**os.environ, "HOME": "/mine"})["USERPROFILE"] == "/mine"
    assert ws.windows_env(dict(os.environ))["USERPROFILE"] == "/real"
    assert ws.windows_env({"HOME": "/mine", "USERPROFILE": "/other"})["USERPROFILE"] == "/other"


def test_a_ps1_hook_gets_this_python_unless_the_test_names_an_install(tmp_path):
    here = str(Path(__file__).resolve().parents[1])
    hook = ["pwsh", "-File", "x.ps1"]
    assert ws._with_vco_python(hook, {"VCT_INSTALL_ROOT": here})["VCT_VENV"] == sys.executable
    assert "VCT_VENV" not in ws._with_vco_python(hook, {"VCT_INSTALL_ROOT": str(tmp_path)})
    assert "VCT_VENV" not in ws._with_vco_python(["bash", "x.sh"], {})


def test_only_a_call_written_in_tests_is_changed(tmp_path):
    """A product call must meet the real Windows, or its bare `bash` would pass."""
    assert ws.called_from_a_test()
    product = tmp_path / "product.py"
    product.write_text("def ask(probe):\n    return probe()\n", encoding="utf-8")
    scope: dict = {}
    exec(compile(product.read_text(encoding="utf-8"), str(product), "exec"), scope)
    assert scope["ask"](ws.called_from_a_test) is False


def test_the_relay_runs_the_fake_with_its_arguments_and_exit_code(tmp_path, monkeypatch):
    """The part after the launcher is a zip Python runs on every OS."""
    monkeypatch.setattr(ws, "_console_launcher", lambda: b"MZ launcher ")
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_bytes(b"#!/usr/bin/env python3\nimport sys\nprint(sys.argv[1:])\nsys.exit(7)\n")
    twin = ws.add_windows_twin(fake)
    assert twin == fake.with_name("docker.exe")
    done = subprocess.run([sys.executable, str(twin), "a b", "c&d"], env=child_env(),
                          capture_output=True, text=True, encoding="utf-8")
    assert (done.returncode, done.stdout.strip()) == (7, "['a b', 'c&d']"), done.stderr


def test_a_fake_venv_python_lands_where_windows_has_it(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "_console_launcher", lambda: b"MZ")
    fake = tmp_path / ".venv" / "bin" / "python"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(b"#!/bin/sh\n")
    assert ws.add_windows_twin(fake) == Path(tmp_path / ".venv" / "Scripts" / "python.exe")
    assert ws._venv_python(tmp_path / "tools" / "bin" / "python") is None


def test_an_npm_program_stays_a_cmd(tmp_path):
    fake = tmp_path / "claude"
    fake.write_bytes(b"#!/bin/sh\n")
    assert ws.add_windows_twin(fake) == tmp_path / "claude.cmd"
