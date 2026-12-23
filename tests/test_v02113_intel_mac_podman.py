# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: the installer never tells an Intel Mac to run a Podman command
that cannot work there.

Podman 6 dropped Intel Macs and Homebrew's ``podman`` formula requires arm64
(``podman-compose`` depends on it), so both ``brew install`` hints fail.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import install
from vco_lib import compose_prereq, intel_mac

REPO_ROOT = Path(__file__).resolve().parent.parent
_ABSENT = {"cmd": None, "version": None, "ok": False, "machine_running": None}


def _system() -> dict:
    return {
        "os": "macos", "brew": {"ok": True}, "podman": dict(_ABSENT), "docker": dict(_ABSENT),
        "python": {"version": "3.12.0", "wheel_support_ok": True}, "compose": None,
        "node": {"ok": True}, "git": {"ok": True}, "lean_ctx": {"ok": True},
        "container_runtime_chosen": None, "gpu": {"vendor": "none"},
    }


def _runtime_row() -> dict:
    rows = install._bootstrap_compute_missing_prereqs(_system())
    return next(r for r in rows if r["name"] == "container_runtime")


def test_intel_mac_gets_the_5_8_installer_not_brew(monkeypatch):
    monkeypatch.setattr(intel_mac, "is_intel_mac", lambda: True)
    advice = install._bootstrap_package_manager_advice(_system(), None)
    assert advice["install_podman"] == []
    assert not any("brew" in c for c in advice["install_compose"])
    hint = _runtime_row()["install_hint"]
    assert "podman-installer-macos-amd64.pkg" in hint and "5.8" in hint
    remedy = compose_prereq.remediation("podman", "macos")
    assert "brew install" not in remedy and "pip install podman-compose" in remedy


def test_apple_silicon_keeps_the_brew_commands(monkeypatch):
    monkeypatch.setattr(intel_mac, "is_intel_mac", lambda: False)
    advice = install._bootstrap_package_manager_advice(_system(), None)
    assert advice["install_podman"][0] == "brew install podman"
    assert advice["install_compose"] == ["brew install podman-compose"]
    assert "GETTING_STARTED" in _runtime_row()["install_hint"]


def test_install_missing_does_not_install_a_compose_without_a_podman(monkeypatch, capsys):
    monkeypatch.setattr(intel_mac, "is_intel_mac", lambda: True)
    ran: list = []
    monkeypatch.setattr(install.subprocess, "run", lambda c, **_k: ran.append(c))
    env = {"missing_prereqs": [_runtime_row()],
           "package_manager_advice": install._bootstrap_package_manager_advice(_system(), None)}
    install._bootstrap_install_missing(env, no_prompt=True)
    assert ran == []
    assert "No install advice for container_runtime" in capsys.readouterr().out


def test_the_console_hint_on_an_intel_mac(monkeypatch, capsys):
    monkeypatch.setattr(intel_mac, "is_intel_mac", lambda: True)
    intel_mac.print_podman_install_hint()
    out = capsys.readouterr().out
    assert "podman-installer-macos-amd64.pkg" in out and "brew install podman" not in out


@pytest.mark.parametrize("system,machine,arm_key,want", [
    ("Darwin", "x86_64", "", True),
    ("Darwin", "x86_64", "1", False),  # an x86_64 Python under Rosetta
    ("Darwin", "arm64", "1", False),
    ("Linux", "x86_64", "", False),
    ("Windows", "AMD64", "", False),
])
def test_what_counts_as_an_intel_mac(monkeypatch, system, machine, arm_key, want):
    monkeypatch.setattr(intel_mac.platform, "system", lambda: system)
    monkeypatch.setattr(intel_mac.platform, "machine", lambda: machine)
    monkeypatch.setattr(intel_mac.subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess(
        [], 0 if arm_key else 1, stdout=arm_key + "\n", stderr=""))
    assert intel_mac.is_intel_mac() is want


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="install.sh is POSIX")
@pytest.mark.parametrize("machine,brew", [("x86_64", False), ("arm64", True)])
def test_install_sh_hint(tmp_path, machine, brew):
    text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    fns = [text[text.index(f"\n{n}() {{"):].split("\n}\n", 1)[0] + "\n}\n"
           for n in ("is_intel_mac", "print_podman_manual_hint")]
    res = subprocess.run(
        ["bash", "-c", "".join(fns) + f"\nuname() {{ echo {machine}; }}; sysctl() {{ return 1; }}\n"
                       "print_podman_manual_hint"],
        capture_output=True, text=True, timeout=30, env={**os.environ, "OSTYPE": "darwin24"})
    assert ("brew install podman" in res.stderr) is brew, res.stderr
    assert ("podman-installer-macos-amd64.pkg" in res.stderr) is not brew
