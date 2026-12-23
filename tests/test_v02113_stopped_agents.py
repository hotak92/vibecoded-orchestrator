# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 — a subagent that died on a provider error leaves a record.

``StopFailure`` (never ``SubagentStop``) is what such an agent fires; its
payload names the CHAT's transcript and the agent's id and type (measured
shape, identifiers replaced). The record must reach the coordinating chat at
once, come back after a compaction and in a new session, and close by itself
when the agent answers again.
"""
from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.test_v02102_w6c2_subagent_hook_census import (
    FLAVOURS,
    _hooks_copy_without,
    _need,
    _project,
    _run_hook,
    _venv_env,
)
from vco_lib import agent_alerts, agent_stopped
from vco_lib.settings_merge import smart_merge_settings

ROOT = Path(__file__).resolve().parent.parent
SESSION = "3f1c8a52-6d0e-4c1b-9a77-2b5d1e9c4f10"
AGENT = "a2091ce159d6b22fe"


def _stamp(offset_s: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).isoformat()


def _answer(offset_s: float, *, error: bool) -> dict:
    row = {"type": "assistant", "timestamp": _stamp(offset_s), "message": {"content": []}}
    return {**row, "error": "rate_limit", "isApiErrorMessage": True} if error else row


class Lane:
    """One subagent as the harness leaves it on disk."""

    def __init__(self, tmp_path: Path, project: Path, agent: str = AGENT) -> None:
        self.project, self.agent = project, agent
        self.chat = tmp_path / "transcripts" / f"{SESSION}.jsonl"
        self.transcript = self.chat.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        self.transcript.with_suffix(".meta.json").write_text(json.dumps({
            "agentType": "example-reviewer", "description": "Review the parser",
            "worktreePath": "/work/tree-1"}), encoding="utf-8")
        self.say(_answer(-5, error=False), _answer(-1, error=True))

    def say(self, *rows: dict) -> None:
        with open(self.transcript, "a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)

    def payload(self, event: str = "StopFailure") -> dict:
        return {
            "session_id": SESSION, "transcript_path": str(self.chat),
            "cwd": "/home/user/project", "agent_id": self.agent,
            "agent_type": "example-reviewer", "hook_event_name": event,
            "error": "rate_limit",
            "last_assistant_message": "API Error: Request rejected (429) quota exhausted",
        }

    def die(self) -> None:
        assert agent_stopped.record(str(self.project), self.payload())


@pytest.fixture()
def lane(tmp_path: Path) -> Lane:
    return Lane(tmp_path, _project(tmp_path))


def _context(project: Path, event: str, session: str = SESSION, **extra) -> str:
    out = agent_alerts.deliver_for_payload(
        str(project), {"hook_event_name": event, "session_id": session, **extra})
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def test_the_record_says_who_what_why_where(lane: Lane) -> None:
    lane.die()
    text = _context(lane.project, "UserPromptSubmit")
    for part in ("example-reviewer " + AGENT, '"Review the parser"', "rate_limit",
                 "quota exhausted", "/work/tree-1", "UNFINISHED"):
        assert part in text
    assert "another chat" not in text


def test_it_is_told_once_per_prompt_but_again_after_compaction_and_restart(lane: Lane) -> None:
    lane.die()
    assert AGENT in _context(lane.project, "PostToolUse", tool_name="Read")
    assert _context(lane.project, "UserPromptSubmit") == ""
    for source, session in (("compact", SESSION), ("startup", "another-session")):
        text = _context(lane.project, "SessionStart", session, source=source)
        assert AGENT in text
        assert ("another chat" in text) == (session != SESSION)


def test_a_resumed_agent_leaves_the_list_and_a_second_death_returns_it(lane: Lane) -> None:
    lane.die()
    lane.say({"type": "user", "timestamp": _stamp(1)})
    assert AGENT in _context(lane.project, "SessionStart")  # asked, not answered yet
    lane.say(_answer(2, error=False))
    assert _context(lane.project, "UserPromptSubmit") == ""  # the news is void too
    assert _context(lane.project, "SessionStart") == ""
    assert not agent_stopped.stopped_file(str(lane.project)).exists()
    lane.say(_answer(3, error=True))
    lane.die()
    assert AGENT in _context(lane.project, "SessionStart")


def test_an_answer_older_than_the_death_closes_nothing(lane: Lane) -> None:
    """The error row may reach the transcript after the hook has run."""
    lane.transcript.write_text(json.dumps(_answer(-5, error=False)) + "\n", encoding="utf-8")
    lane.die()
    assert AGENT in _context(lane.project, "SessionStart")


def test_a_normal_stop_closes_it_only_past_the_error(lane: Lane) -> None:
    lane.die()
    stop = lane.payload("SubagentStop")
    agent_stopped.finished(str(lane.project), stop)  # a late job of an earlier stop
    assert AGENT in _context(lane.project, "SessionStart")
    lane.transcript.unlink()
    agent_stopped.finished(str(lane.project), stop)
    assert _context(lane.project, "SessionStart") == ""


def test_the_main_chats_own_failure_is_not_a_stopped_agent(lane: Lane) -> None:
    payload = lane.payload()
    del payload["agent_id"]
    assert agent_stopped.record(str(lane.project), payload)
    assert not agent_stopped.stopped_file(str(lane.project)).exists()


@pytest.mark.parametrize(("error", "said"), [
    ("rate_limit", "provider error rate_limit: API Error"),
    ("max_turns", ": max_turns: API Error"),
    ("unknown", "reason not stated: API Error"),
])
def test_the_line_names_the_real_reason(lane: Lane, error: str, said: str) -> None:
    assert agent_stopped.record(str(lane.project), {**lane.payload(), "error": error})
    text = _context(lane.project, "SessionStart")
    assert said in text
    assert "ended on a provider error" not in text
    assert ("provider error " + error in text) == (error == "rate_limit")


@pytest.mark.parametrize("error", ["aborted", "user_interrupt", "request-cancelled"])
def test_a_stop_on_purpose_is_not_recorded(lane: Lane, error: str) -> None:
    assert agent_stopped.record(str(lane.project), {**lane.payload(), "error": error})
    assert not agent_stopped.stopped_file(str(lane.project)).exists()


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_another_agents_stop_starts_no_interpreter_for_the_list(
        lane: Lane, tmp_path: Path, flavour: str) -> None:
    """The venv is made unresolvable: the hook complains only if it needs it."""
    _need(flavour)
    lane.die()
    env = {**_venv_env(lane.project, VCO_SUBAGENT_RECONCILE_INLINE="1",
                       VCT_STATE_DIR=str(tmp_path / "vct"))}
    hooks = _hooks_copy_without(tmp_path, ["resolve-vco-venv.sh", "resolve-vco-venv.ps1"])
    for agent, asked in ((AGENT, True), ("b777", False)):
        payload = {**lane.payload("SubagentStop"), "agent_id": agent}
        r = _run_hook("subagent-stop-reconcile", flavour, payload, lane.project,
                      env=env, hooks_dir=hooks)
        assert ("stopped subagent's record was NOT updated" in r.stderr) == asked, r.stderr


def test_a_subagent_and_a_headless_reviewer_are_not_told(lane: Lane, monkeypatch) -> None:
    lane.die()
    assert _context(lane.project, "SessionStart", agent_id="x1") == ""
    monkeypatch.setenv("VCO_RL_NO_TRANSCRIPT", "1")
    assert _context(lane.project, "SessionStart") == ""


def test_the_list_is_bounded_in_number_and_age(tmp_path: Path, monkeypatch) -> None:
    project = _project(tmp_path)
    monkeypatch.setattr(agent_stopped, "MAX_RECORDS", 12)
    for i in range(14):
        Lane(tmp_path, project, f"a{i:03d}").die()
    rows = agent_stopped.open_records(str(project))
    assert [r["agent_id"] for r in rows] == [f"a{i:03d}" for i in range(2, 14)]
    text = agent_stopped.format_records(str(project), rows, SESSION)
    assert "a013" in text and "a002" not in text and "and 2 older ones" in text
    now = time.time()
    monkeypatch.setattr(agent_stopped.time, "time", lambda: now + agent_stopped.MAX_AGE_S + 60)
    assert agent_stopped.open_records(str(project)) == []


def test_one_row_per_agent_and_other_alerts_still_arrive(lane: Lane) -> None:
    lane.die()
    lane.die()
    agent_alerts.append_alert(str(lane.project), SESSION, "b1", "coder", "credential", "cred here")
    text = _context(lane.project, "UserPromptSubmit")
    assert text.count("Review the parser") == 1
    assert "cred here" in text


def test_the_printed_command_takes_it_off_the_list(lane: Lane) -> None:
    lane.die()
    command = _context(lane.project, "SessionStart").rsplit("): ", 1)[1]
    argv = shlex.split(command, posix=sys.platform != "win32")
    argv = [a.strip('"') for a in argv]
    assert argv[0] == sys.executable
    done = subprocess.run(argv, capture_output=True, text=True, timeout=120, cwd=str(ROOT))
    assert done.returncode == 0 and AGENT in done.stdout, done.stderr
    assert _context(lane.project, "SessionStart") == ""
    again = subprocess.run(argv, capture_output=True, text=True, timeout=120, cwd=str(ROOT))
    assert again.returncode == 0 and "nothing to do" in again.stdout


@pytest.mark.parametrize("shell", ["Bash", "PowerShell"])
def test_the_command_windows_prints_runs_in_either_shell_tool(
        tmp_path: Path, monkeypatch, shell: str) -> None:
    """A quoted program path needs `&` in PowerShell, and Git Bash drops the
    backslashes of an unquoted one: Windows gets a line for each tool."""
    if shell == "PowerShell":
        _need("ps1")
    elif not shutil.which("bash"):
        pytest.skip("bash not installed")
    project = _project(tmp_path / "it's a test")
    Lane(tmp_path, project, AGENT).die()
    monkeypatch.setattr("vco_lib.remedy_shell.is_windows", lambda: True)
    text = agent_stopped.format_records(
        str(project), agent_stopped.open_records(str(project)), SESSION)
    line = next(ln for ln in text.splitlines() if f"{shell}: " in ln).split(f"{shell}: ", 1)[1]
    argv = ["bash", "-c", line] if shell == "Bash" else ["pwsh", "-NoProfile", "-Command", line]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=120, cwd=str(ROOT))
    assert done.returncode == 0 and AGENT in done.stdout, done.stderr
    assert agent_stopped.open_records(str(project)) == []


# ── the hooks ──────────────────────────────────────────────────────────────
def _run(name: str, flavour: str, payload: dict, project: Path, tmp_path: Path, *args: str):
    _need(flavour)
    env = _venv_env(project, VCO_STOP_FAILURE_NOTIFY="0", VCO_SUBAGENT_RECONCILE_INLINE="1",
                    VCT_STATE_DIR=str(tmp_path / "vct"))
    if not args:
        return _run_hook(name, flavour, payload, project, env=env)
    from tests.common.pwsh import PWSH_BASE_FLAGS

    script = str(ROOT / "templates" / "hooks" / f"{name}.{flavour}")
    argv = ["bash", script] if flavour == "sh" else ["pwsh", *PWSH_BASE_FLAGS, "-File", script]
    return subprocess.run([*argv, *args], input=json.dumps(payload), capture_output=True,
                          text=True, env=env, cwd=str(project), timeout=120)


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_the_hooks_record_repeat_and_close(lane: Lane, tmp_path: Path, flavour: str) -> None:
    r = _run("stop-failure-notify", flavour, lane.payload(), lane.project, tmp_path)
    assert r.returncode == 0, r.stderr
    start = {"hook_event_name": "SessionStart", "source": "compact", "session_id": SESSION}
    r = _run("agent-alerts-deliver", flavour, start, lane.project, tmp_path, "session-start")
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart" and AGENT in out["additionalContext"]
    # The ordinary path delivers the news once and leaves the record alone.
    prompt = {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt": "go"}
    assert AGENT in _run("agent-alerts-deliver", flavour, prompt, lane.project, tmp_path).stdout
    assert _run("agent-alerts-deliver", flavour, prompt, lane.project, tmp_path).stdout == ""
    lane.say(_answer(5, error=False))
    r = _run("subagent-stop-reconcile", flavour, lane.payload("SubagentStop"), lane.project, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not agent_stopped.stopped_file(str(lane.project)).exists()
    r = _run("agent-alerts-deliver", flavour, start, lane.project, tmp_path, "session-start")
    assert (r.returncode, r.stdout) == (0, "")


@pytest.mark.parametrize("os_name", ["linux", "windows"])
def test_an_installed_project_gets_both_registrations_by_the_update(os_name: str) -> None:
    # The old shapes that let the update change a timeout live in ONE table,
    # ``hook_retirements``. On the v0.2.113 integration branch that table is the
    # hook-timeouts branch's version; this test reads only the merge's result.
    template = json.loads((ROOT / "templates" / f"settings.json.{os_name}.template")
                          .read_text(encoding="utf-8"))
    installed = json.loads(json.dumps(template))  # v0.2.112: neither change
    installed["hooks"]["SessionStart"] = [
        g for g in installed["hooks"]["SessionStart"] if g.get("matcher") != "startup|clear|compact"]
    installed["hooks"]["StopFailure"][0]["hooks"][0]["timeout"] = 5
    merged = smart_merge_settings(installed, template)["hooks"]
    assert merged["StopFailure"] == template["hooks"]["StopFailure"]
    assert [g for g in merged["SessionStart"] if g.get("matcher") == "startup|clear|compact"] == [
        g for g in template["hooks"]["SessionStart"] if g.get("matcher") == "startup|clear|compact"]
    # A timeout the user chose is theirs.
    installed["hooks"]["StopFailure"][0]["hooks"][0]["timeout"] = 9
    kept = smart_merge_settings(installed, template)["hooks"]["StopFailure"][0]["hooks"]
    assert [h["timeout"] for h in kept] == [9]
