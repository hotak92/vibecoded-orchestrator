# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111: the SessionStart KG-loader hook never starts an RL server.

Until v0.2.110 ``session-start-kg-loader.{sh,ps1}`` ran
``~/.claude/scripts/start-rl-server.{sh,ps1}`` (or ``$RL_SERVER_LAUNCHER``)
whenever it existed, as the "Pro-tier RL server" launcher. Nothing in VCO
ships that script; on the machines that had one it was hand-made and started
a server OUTSIDE the VCO root (a foreign project's venv) on a legacy port that
the RL client refuses anyway. SUPERSEDED: the RL reranker is the global
``vct-rl-reranker`` container, which the hub starts and keeps running
(``vct-hub`` ``resume_containers_on_startup`` / the module supervisor). The
hook launches nothing; a present launcher script must stay untouched.

Red-proof: on the pre-fix hook both legs run the launcher and the marker
file appears.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS

REPO = Path(__file__).resolve().parents[1]
HOOK_SH = REPO / "templates" / "hooks" / "session-start-kg-loader.sh"
HOOK_PS1 = REPO / "templates" / "hooks" / "session-start-kg-loader.ps1"

_FLAVOURS = [
    pytest.param("sh", marks=pytest.mark.skipif(
        sys.platform == "win32",
        reason="bash .sh leg; Windows runs the .ps1 sibling: this test's [ps1] param")),
    pytest.param("ps1", marks=pytest.mark.skipif(
        shutil.which("pwsh") is None, reason="pwsh not installed")),
]


def _launcher(path: Path, marker: Path, flavour: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if flavour == "sh":
        path.write_text(f"#!/bin/sh\necho started > '{marker}'\n", encoding="utf-8")
        path.chmod(0o755)
    else:
        path.write_text(f"Set-Content -Path '{marker}' -Value started\n", encoding="utf-8")


@pytest.mark.parametrize("flavour", _FLAVOURS)
@pytest.mark.parametrize("via", ["home", "env"])
def test_the_session_start_hook_never_runs_an_rl_server_launcher(
    tmp_path: Path, flavour: str, via: str,
) -> None:
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    marker = tmp_path / "launched.txt"
    ext = "sh" if flavour == "sh" else "ps1"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CLAUDE_PROJECT_DIR": str(proj),
        "WEAVIATE_URL": "http://127.0.0.1:9",
        # No VCO venv: the scratch sweep / account line are skipped, so the
        # only thing that could create the marker is the launcher.
        "VCT_VENV": str(tmp_path / "no-venv"),
    }
    if via == "home":
        _launcher(home / ".claude" / "scripts" / f"start-rl-server.{ext}", marker, flavour)
    else:
        script = tmp_path / f"custom-launcher.{ext}"
        _launcher(script, marker, flavour)
        env["RL_SERVER_LAUNCHER"] = str(script)
    argv = (["bash", str(HOOK_SH)] if flavour == "sh"
            else ["pwsh", *PWSH_BASE_FLAGS, "-File", str(HOOK_PS1)])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=120,
                          input="", env=env)
    assert proc.returncode == 0, proc.stderr
    assert "KG Resources Available" in proc.stdout or "Knowledge Graph Resources" in proc.stdout
    assert not marker.exists(), "the hook ran an RL server launcher"


@pytest.mark.parametrize("hook", [HOOK_SH, HOOK_PS1], ids=["sh", "ps1"])
def test_the_hook_no_longer_advertises_a_paid_rl_server(hook: Path) -> None:
    text = hook.read_text(encoding="utf-8")
    for retired in ("start-rl-server", "RL_SERVER_LAUNCHER", "Pro-tier"):
        assert retired not in text, f"{hook.name} still mentions {retired!r}"
