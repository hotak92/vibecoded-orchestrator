# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The telemetry master switch ``VCT_TELEMETRY`` (v0.2.111): one home (the
orchestrator root's ``.env``), one resolver and one writer
(``vco_lib/telemetry_switch.py``), and the Stop hook's shell read of it locked
to the resolver by a shared case table.

  * ``tests/fixtures/telemetry_master_switch_cases.json`` runs through
    :func:`resolve`, the bash hook and, where ``pwsh`` exists, the PowerShell
    hook — so the hot-path shell read cannot drift from the resolver the
    launcher and ``vct-cli telemetry`` use;
  * the writer changes the ONE line that wins (or appends it) and no other
    byte, keeps the mode, leaves no temp or backup file, writes nothing when
    the switch already reads as asked, and never prints the file's content;
  * the CLI the launcher bridge and the hub run answers one JSON object.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.common.child_env import child_env  # noqa: E402
from tests.test_session_stop_telemetry_upload_hook import (  # noqa: E402
    _pwsh,
    _run_ps1,
    _run_sh,
    _sandbox,
    _wait_for,
)
from vco_lib import telemetry_switch as ts  # noqa: E402
from vco_lib.envfile import set_assignment  # noqa: E402

TABLE = json.loads(
    (REPO_ROOT / "tests" / "fixtures" / "telemetry_master_switch_cases.json").read_text(encoding="utf-8")
)
CASES = TABLE["cases"]
FILE_CASES = [c for c in CASES if c["file"] is not None and not c["env"]]

posix_only = pytest.mark.skipif(os.name != "posix", reason="runs the bash hook with #! stubs")


def _write(path: Path, text: str) -> None:
    # Bytes, so a CRLF case reaches the file as CRLF on every OS.
    path.write_bytes(text.encode("utf-8"))


# ── the shared case table: resolver, bash hook, PowerShell hook ───────────


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_resolver_matches_the_table(tmp_path, case):
    if case["file"] is not None:
        _write(tmp_path / ".env", case["file"])
    state = ts.resolve(tmp_path, environ=case["env"])
    assert (state.on, state.source) == (case["on"], case["source"])


@pytest.mark.parametrize("case", [c for c in CASES if c["file"] is None], ids=lambda c: c["name"])
def test_the_environment_half_matches_the_table(case):
    """``environ_allows`` — what the uploader and the collector apply to their
    own environment (no .env to read) — is the table's rule for the cases
    with no .env."""
    assert ts.environ_allows(case["env"]) is case["on"]


def test_explicit_off_anywhere_wins_over_every_on():
    """L2: no source can outvote an explicit off."""
    for env in ({"VCT_TELEMETRY": "true", "VIBECODED_TELEMETRY": "false"},
                {"VCT_TELEMETRY": "nope", "VIBECODED_TELEMETRY": "yes"}):
        assert ts.environ_allows(env) is False
    assert ts.vote("  ") is None and ts.vote("") is None and ts.vote(None) is None
    assert ts.vote(" On ") is True and ts.vote("enabled") is False


def _hook_passed_the_gate(env: dict, marks: Path, project: Path) -> bool:
    """The hook creates `.claude/logs` only after the switch read as on (the
    pending marker exists in the sandbox), synchronously, before it spawns —
    so an off case needs no wait for a detached child that never comes."""
    passed = (project / ".claude" / "logs").is_dir()
    if passed:
        assert _wait_for(marks / "venv.done"), "the gate passed but the one-shot was not spawned"
        assert ts.is_on((marks / "venv.telemetry").read_text()), "the child got a value the resolver reads as off"
    else:
        assert not any(marks.iterdir()), sorted(p.name for p in marks.iterdir())
    return passed


def _hook_case_sandbox(tmp_path: Path, case: dict):
    env, marks, root, project = _sandbox(tmp_path, env_file=None)
    if case["file"] is not None:
        _write(root / ".env", case["file"])
    env.update(case["env"])
    return env, marks, project


@posix_only
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not on PATH")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_bash_hook_matches_the_table(tmp_path, case):
    env, marks, project = _hook_case_sandbox(tmp_path, case)
    result = _run_sh(env)
    assert result.returncode == 0, result.stderr
    assert _hook_passed_the_gate(env, marks, project) is case["on"]


@pytest.mark.skipif(_pwsh() is None or sys.platform == "win32",
                    reason="pwsh not installed (the .ps1 is checked structurally in "
                           "tests/test_session_stop_telemetry_upload_hook.py)")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_ps1_hook_matches_the_table(tmp_path, case):
    env, marks, project = _hook_case_sandbox(tmp_path, case)
    result = _run_ps1(env)
    assert result.returncode == 0, result.stderr
    assert _hook_passed_the_gate(env, marks, project) is case["on"]


# ── the writer ───────────────────────────────────────────────────────────


def test_set_master_turns_the_line_on_and_changes_no_other_byte(tmp_path):
    env = tmp_path / ".env"
    _write(env, "# VCO\nOPENAI_API_KEY=sk-secret\r\nVCT_TELEMETRY=false\nZ=1")
    assert ts.set_master(tmp_path, True) == "set"
    assert env.read_bytes() == b"# VCO\nOPENAI_API_KEY=sk-secret\r\nVCT_TELEMETRY=true\nZ=1"
    assert ts.resolve(tmp_path, environ={}).on is True
    assert ts.set_master(tmp_path, False) == "set"
    assert env.read_bytes() == b"# VCO\nOPENAI_API_KEY=sk-secret\r\nVCT_TELEMETRY=false\nZ=1"


def test_set_master_rewrites_the_line_that_wins_not_the_first(tmp_path):
    env = tmp_path / ".env"
    _write(env, "VCT_TELEMETRY=true\nA=1\r\n  export VCT_TELEMETRY='yes'\r\nB=2\r\n")
    assert ts.set_master(tmp_path, False) == "set"
    assert env.read_bytes() == b"VCT_TELEMETRY=true\nA=1\r\n  export VCT_TELEMETRY=false\r\nB=2\r\n"
    assert ts.resolve(tmp_path, environ={}).on is False


def test_set_master_appends_when_no_line_assigns_it(tmp_path):
    env = tmp_path / ".env"
    _write(env, "A=1\r\n# VCT_TELEMETRY=true\r\n")
    assert ts.set_master(tmp_path, True) == "set"
    assert env.read_bytes() == b"A=1\r\n# VCT_TELEMETRY=true\r\nVCT_TELEMETRY=true\r\n"
    _write(env, "A=1")
    ts.set_master(tmp_path, True)
    assert env.read_bytes() == b"A=1\nVCT_TELEMETRY=true"


@pytest.mark.parametrize("text,on", [
    ("VCT_TELEMETRY=\"TRUE\"\n", True),
    ("VCT_TELEMETRY=true\nVCT_TELEMETRY= Yes \n", True),
    ("VCT_TELEMETRY=false\n", False),
    ("VCT_TELEMETRY=nope\n", False),
])
def test_set_master_leaves_a_file_that_already_reads_as_asked_alone(tmp_path, text, on):
    env = tmp_path / ".env"
    _write(env, text)
    os.utime(env, ns=(1_000_000_000, 1_000_000_000))
    assert ts.set_master(tmp_path, on) == "unchanged"
    assert env.read_bytes() == text.encode("utf-8")
    assert env.stat().st_mtime_ns == 1_000_000_000


@pytest.mark.parametrize("case", FILE_CASES, ids=lambda c: c["name"])
@pytest.mark.parametrize("on", [True, False])
def test_after_set_master_the_resolver_reads_what_was_asked(tmp_path, case, on):
    _write(tmp_path / ".env", case["file"])
    ts.set_master(tmp_path, on)
    assert ts.resolve(tmp_path, environ={}) == ts.MasterState(on, "env_file")


def test_set_master_keeps_the_mode_and_leaves_no_temp_or_backup(tmp_path):
    env = tmp_path / ".env"
    _write(env, "VCT_TELEMETRY=false\n")
    env.chmod(0o640)  # POSIX: group-readable; Windows keeps only the write bit
    mode = stat.S_IMODE(env.stat().st_mode)
    (tmp_path / "other").write_text("x")
    before = sorted(p.name for p in tmp_path.iterdir())
    ts.set_master(tmp_path, True)
    assert stat.S_IMODE(env.stat().st_mode) == mode
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def _refuse_replace(monkeypatch, failures: int) -> list:
    """`atomic_rewrite_text` refusing the rename `failures` times (a Windows
    sharing violation), then writing for real."""
    import vco_lib.atomic as atomic

    real, calls = atomic.atomic_rewrite_text, []

    def flaky(path, text, **kw):
        calls.append(path)
        if len(calls) <= failures:
            raise PermissionError(13, "The process cannot access the file")
        return real(path, text, **kw)

    monkeypatch.setattr(atomic, "atomic_rewrite_text", flaky)
    monkeypatch.setattr(ts, "_REPLACE_BACKOFF_S", 0)
    return calls


def test_a_brief_sharing_violation_is_retried_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, "_RETRY_SHARING_VIOLATIONS", True)
    calls = _refuse_replace(monkeypatch, failures=2)
    _write(tmp_path / ".env", "VCT_TELEMETRY=false\n")
    assert ts.set_master(tmp_path, True) == "set"
    assert len(calls) == 3
    assert (tmp_path / ".env").read_bytes() == b"VCT_TELEMETRY=true\n"


def test_a_lasting_sharing_violation_is_reported_and_the_file_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, "_RETRY_SHARING_VIOLATIONS", True)
    calls = _refuse_replace(monkeypatch, failures=99)
    _write(tmp_path / ".env", "VCT_TELEMETRY=false\n")
    with pytest.raises(OSError, match="another program may have it open"):
        ts.set_master(tmp_path, True)
    assert len(calls) == ts._REPLACE_ATTEMPTS
    assert (tmp_path / ".env").read_bytes() == b"VCT_TELEMETRY=false\n"


def test_a_permission_error_on_posix_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, "_RETRY_SHARING_VIOLATIONS", False)
    calls = _refuse_replace(monkeypatch, failures=1)
    _write(tmp_path / ".env", "VCT_TELEMETRY=false\n")
    with pytest.raises(OSError, match="cannot replace"):
        ts.set_master(tmp_path, True)
    assert len(calls) == 1


def test_set_master_without_an_env_file_creates_nothing(tmp_path):
    with pytest.raises(FileNotFoundError, match="installer"):
        ts.set_master(tmp_path, True)
    assert list(tmp_path.iterdir()) == []


def test_set_master_refuses_a_file_that_is_not_utf8(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"A=\xff\nVCT_TELEMETRY=false\n")
    with pytest.raises(ValueError, match="UTF-8"):
        ts.set_master(tmp_path, True)
    assert env.read_bytes() == b"A=\xff\nVCT_TELEMETRY=false\n"


def test_set_assignment_first_and_last():
    text = "K=1\nexport K=2\n"
    assert set_assignment(text, "K", "x") == "K=x\nexport K=2\n"
    assert set_assignment(text, "K", "x", last=True) == "K=1\nexport K=x\n"
    assert set_assignment("", "K", "x", last=True) == "K=x\n"
    with pytest.raises(ValueError):
        set_assignment(text, "K", "a\nB=1", last=True)


# ── the CLI (what the launcher bridge and the hub run) ────────────────────


def _cli(*args: str, extra_env: "dict | None" = None) -> subprocess.CompletedProcess:
    env = child_env()
    for key in ("VCT_TELEMETRY", "VIBECODED_TELEMETRY"):
        env.pop(key, None)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, "-m", "vco_lib.telemetry_switch", *args],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


def test_cli_status_set_and_never_prints_the_files_content(tmp_path):
    _write(tmp_path / ".env", "OPENAI_API_KEY=sk-do-not-print\nVCT_TELEMETRY=false\n")
    out = _cli("status", "--root", str(tmp_path))
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {
        "ok": True, "on": False, "source": "env_file", "env_file": str(tmp_path / ".env"),
    }
    out = _cli("set", "--root", str(tmp_path), "--on")
    assert out.returncode == 0, out.stderr
    reply = json.loads(out.stdout)
    assert (reply["action"], reply["on"], reply["source"]) == ("set", True, "env_file")
    out = _cli("set", "--root", str(tmp_path), "--on")
    assert json.loads(out.stdout)["action"] == "unchanged"
    for stream in (out.stdout, out.stderr):
        assert "sk-do-not-print" not in stream


def test_cli_status_reports_a_process_env_override(tmp_path):
    _write(tmp_path / ".env", "VCT_TELEMETRY=true\n")
    out = _cli("status", "--root", str(tmp_path), extra_env={"VCT_TELEMETRY": "off"})
    reply = json.loads(out.stdout)
    assert (reply["on"], reply["source"]) == (False, "environment")


def test_cli_set_without_an_env_file_is_a_json_error(tmp_path):
    out = _cli("set", "--root", str(tmp_path), "--off")
    assert out.returncode == 4
    reply = json.loads(out.stdout)
    assert reply["ok"] is False and reply["error"] == "set_failed"
    assert "installer" in reply["message"]
    assert not (tmp_path / ".env").exists()


# ─── install.py's consent question (moved here from the installer monolith) ───


@pytest.mark.parametrize("answer,expected", [("y", True), (" YES ", True), ("", False), ("n", False),
                                             ("sure", False)])
def test_the_install_question_is_yes_only_for_an_explicit_yes(answer, expected):
    said: list = []
    asked: list = []

    def ask(prompt):
        asked.append(prompt)
        return answer

    assert ts.ask_at_install(ask=ask, say=said.append) is expected
    assert said == [ts.INSTALL_PROMPT] and asked == ["  Enable telemetry uploads? [y/N]: "]
    # The prompt says what is and is never uploaded, and that No is the default.
    for phrase in ("master switch (VCT_TELEMETRY in .env)", "Query and answer TEXT is never uploaded",
                   "Default: No."):
        assert phrase in ts.INSTALL_PROMPT


@pytest.mark.parametrize("interrupt", [EOFError, KeyboardInterrupt])
def test_an_interrupted_install_question_is_no(interrupt):
    def ask(_prompt):
        raise interrupt()

    assert ts.ask_at_install(ask=ask, say=lambda _t: None) is False
