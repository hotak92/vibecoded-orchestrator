# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Tests for templates/hooks/session-stop-telemetry-upload.{sh,ps1} (v0.2.111).

The Stop hook is the ONE trigger of the telemetry upload. It must be:

  * nearly free for everyone who did not opt in: the VCT_TELEMETRY switch is
    decided in shell BEFORE any interpreter starts (process env, else the
    orchestrator's .env, where install.py writes it);
  * never failing, blocking or delaying the turn: always exit 0, the upload
    spawned detached (`python -m VCThelpers.telemetry`), even when it fails;
  * a .sh / .ps1 pair making the same decisions.

The .sh side runs for real under bash against a fake orchestrator root, a
fake VCO venv and interpreter shims on PATH that record any start. The .ps1
side runs the same scenarios under pwsh when it is installed, and is always
checked structurally.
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

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "templates" / "hooks"
HOOK_SH = HOOKS / "session-stop-telemetry-upload.sh"
HOOK_PS1 = HOOKS / "session-stop-telemetry-upload.ps1"

posix_only = pytest.mark.skipif(os.name != "posix", reason="runs the bash hook with #! stubs")


# ── registration + structure ─────────────────────────────────────────────


def test_both_hook_files_exist():
    assert HOOK_SH.is_file() and HOOK_PS1.is_file()


@posix_only
def test_sh_hook_is_executable():
    assert os.access(HOOK_SH, os.X_OK), "chmod +x templates/hooks/session-stop-telemetry-upload.sh"


@pytest.mark.parametrize("flavour,needle", [
    ("linux", "session-stop-telemetry-upload.sh"),
    ("windows", "session-stop-telemetry-upload.ps1"),
])
def test_registered_on_stop_async_in_both_templates(flavour, needle):
    doc = json.loads((REPO_ROOT / "templates" / f"settings.json.{flavour}.template").read_text(encoding="utf-8"))
    found = []
    for event, groups in doc["hooks"].items():
        for group in groups:
            for hook in group["hooks"]:
                text = hook.get("command", "") + " " + " ".join(hook.get("args", []))
                if needle in text:
                    found.append((event, hook))
    assert [e for e, _ in found] == ["Stop"], found
    hook = found[0][1]
    assert hook.get("async") is True
    assert hook.get("timeout", 0) <= 10  # the hook only decides and spawns


@pytest.mark.parametrize("path", [HOOK_SH, HOOK_PS1])
def test_pair_makes_the_same_decisions(path):
    """Structural parity: both siblings gate on the same switch, the same
    truthy set, the same .env line rule (run case by case against the
    resolver by tests/test_v0111_telemetry_master_switch.py), the queue file,
    and spawn the same one-shot with the resolved value and the orchestrator
    root."""
    text = path.read_text(encoding="utf-8")
    sibling = HOOK_PS1.name if path == HOOK_SH else HOOK_SH.name
    assert f"Parity: kept in step with {sibling}" in text
    for needle in (
        "VCT_DISABLE_HOOKS", "VCT_TELEMETRY", "VIBECODED_TELEMETRY",
        "telemetry_master_switch_cases.json", '".env"', "last_wins=True",
        "telemetry.db", "VCThelpers/telemetry/__main__.py", "VCThelpers.telemetry",
        "PYTHONPATH", "telemetry_upload.log", "exit 0",
    ):
        assert needle in text, f"{path.name} lacks {needle!r}"
    if path == HOOK_SH:
        assert "true|1|yes|on)" in text
    else:
        assert "@('true', '1', 'yes', 'on')" in text


# ── the bash hook, run ───────────────────────────────────────────────────


def _sandbox(tmp_path: Path, *, env_file: str | None, queue: bool = True, venv: bool = True):
    """An installed project (hooks copied into <proj>/.claude/hooks, so the
    clone-relative venv tiers cannot reach this checkout's own .venv) + a
    fake orchestrator root + venv + home + interpreter shims."""
    marks = tmp_path / "marks"
    marks.mkdir()
    root = tmp_path / "orch"
    (root / "VCThelpers" / "telemetry").mkdir(parents=True)
    (root / "VCThelpers" / "telemetry" / "__main__.py").write_text("# fake\n", encoding="utf-8")
    if env_file is not None:
        (root / ".env").write_text(env_file, encoding="utf-8")
    home = tmp_path / "home"
    (home / ".vibecoded").mkdir(parents=True)
    if queue:
        (home / ".vibecoded" / "telemetry.db").write_bytes(b"")
    project = tmp_path / "proj"
    hooks = project / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    shutil.copytree(HOOKS / "_lib", hooks / "_lib")
    shutil.copy2(HOOK_SH, hooks / HOOK_SH.name)
    shutil.copy2(HOOK_PS1, hooks / HOOK_PS1.name)

    venv_dir = tmp_path / "venv"
    if venv:
        (venv_dir / "bin").mkdir(parents=True)
        py = venv_dir / "bin" / "python"
        # The "upload" records its argv + env, then FAILS: the hook must
        # still exit 0 (it never waits for it anyway). venv.done is written
        # last, so a test waiting on it reads complete files.
        py.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$@\" > '{marks}/venv.args'\n"
            f"printf '%s' \"$VCT_TELEMETRY\" > '{marks}/venv.telemetry'\n"
            f"printf '%s' \"$PYTHONPATH\" > '{marks}/venv.pythonpath'\n"
            f"touch '{marks}/venv.done'\n"
            "exit 1\n",
            encoding="utf-8",
        )
        py.chmod(0o755)

    shims = tmp_path / "shims"
    shims.mkdir()
    for name in ("python", "python3", "py"):
        shim = shims / name
        shim.write_text(f"#!/bin/sh\ntouch '{marks}/path.{name}'\nexit 0\n", encoding="utf-8")
        shim.chmod(0o755)

    env = {k: v for k, v in os.environ.items()
           if k not in ("VCT_DISABLE_HOOKS", "VCT_TELEMETRY", "VIBECODED_TELEMETRY",
                        "VCT_ORCHESTRATOR_ROOT", "VCT_VENV", "PYTHONPATH")}
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CLAUDE_PROJECT_DIR": str(project),
        "VCT_INSTALL_ROOT": str(root),
        "PATH": f"{shims}{os.pathsep}{env.get('PATH', '')}",
    })
    if venv:
        env["VCT_VENV"] = str(venv_dir)
    return env, marks, root, project


def _installed(env: dict, hook: Path) -> str:
    return str(Path(env["CLAUDE_PROJECT_DIR"]) / ".claude" / "hooks" / hook.name)


def _run_sh(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", _installed(env, HOOK_SH)], env=env, input="{}",
                          capture_output=True, text=True, timeout=20)


def _wait_for(path: Path, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def _no_interpreter_started(marks: Path, settle: float = 1.0) -> list:
    time.sleep(settle)  # a detached spawn would have landed by now
    return sorted(p.name for p in marks.iterdir())


@posix_only
def test_switch_on_in_the_orchestrator_env_spawns_the_one_shot_and_exits_0(tmp_path):
    """The installer writes VCT_TELEMETRY to the orchestrator's .env, never
    into the session env: the hook must read it there. The upload FAILS
    (stub exits 1) and the hook still exits 0."""
    env, marks, root, project = _sandbox(tmp_path, env_file="OTHER=1\nVCT_TELEMETRY=false\nexport VCT_TELEMETRY=\"TRUE\"\n")
    result = _run_sh(env)
    assert result.returncode == 0, result.stderr
    assert _wait_for(marks / "venv.done"), "the upload one-shot was not spawned"
    assert (marks / "venv.args").read_text().split() == ["-m", "VCThelpers.telemetry"]
    assert (marks / "venv.telemetry").read_text() == "true"  # the resolved value, last wins
    assert (marks / "venv.pythonpath").read_text() == str(root)
    assert (project / ".claude" / "logs").is_dir()
    assert not any(p.name.startswith("path.") for p in marks.iterdir())  # only the venv ran


@pytest.mark.parametrize("env_file,proc_env", [
    (None, {}),                                    # no .env, nothing set: default OFF
    ("VCT_TELEMETRY=false\n", {}),                 # the installer's default
    ("VCT_TELEMETRY=off # opted out\n", {}),       # anything else is off
    ("VCT_TELEMETRY=true\n", {"VCT_TELEMETRY": "false"}),  # process env wins
    ("VCT_TELEMETRY=true\n", {"VCT_TELEMETRY": "0"}),
])
@posix_only
def test_switch_off_starts_no_interpreter(tmp_path, env_file, proc_env):
    env, marks, _root, _project = _sandbox(tmp_path, env_file=env_file)
    env.update(proc_env)
    result = _run_sh(env)
    assert result.returncode == 0, result.stderr
    assert _no_interpreter_started(marks) == []


@posix_only
def test_alias_in_process_env_turns_it_on(tmp_path):
    env, marks, _root, _project = _sandbox(tmp_path, env_file=None)
    env["VIBECODED_TELEMETRY"] = "yes"
    assert _run_sh(env).returncode == 0
    assert _wait_for(marks / "venv.done")
    assert (marks / "venv.telemetry").read_text() == "yes"


@posix_only
def test_no_queue_file_starts_no_interpreter(tmp_path):
    env, marks, _root, _project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n", queue=False)
    assert _run_sh(env).returncode == 0
    assert _no_interpreter_started(marks) == []


@posix_only
def test_disable_hooks_flag_exits_before_anything(tmp_path):
    env, marks, _root, _project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n")
    env["VCT_DISABLE_HOOKS"] = "1"
    assert _run_sh(env).returncode == 0
    assert _no_interpreter_started(marks) == []


@posix_only
def test_missing_venv_is_logged_and_exits_0(tmp_path):
    env, marks, _root, project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n", venv=False)
    # No VCT_VENV and the fake root has no .venv: nothing resolves.
    result = _run_sh(env)
    assert result.returncode == 0, result.stderr
    log = project / ".claude" / "logs" / "telemetry_upload.log"
    assert "telemetry upload skipped: the VCO venv not found" in log.read_text(encoding="utf-8")
    assert _no_interpreter_started(marks, settle=0.2) == []


# ── the PowerShell hook, run (when pwsh exists) ──────────────────────────


def _pwsh() -> str | None:
    return shutil.which("pwsh")


def _run_ps1(env: dict) -> subprocess.CompletedProcess:
    from tests.common.pwsh import PWSH_BASE_FLAGS

    pwsh = _pwsh()
    assert pwsh is not None, "the PowerShell hook tests run only where pwsh is installed"
    return subprocess.run(
        [pwsh, *PWSH_BASE_FLAGS, "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", _installed(env, HOOK_PS1)],
        env=env, input="{}", capture_output=True, text=True, timeout=60,
    )


@pytest.mark.skipif(_pwsh() is None or sys.platform == "win32",
                    reason="pwsh not installed (the .ps1 is checked structurally above)")
@pytest.mark.parametrize("env_file,proc_env,spawns", [
    ("VCT_TELEMETRY=true\n", {}, True),
    ("VCT_TELEMETRY=false\n", {}, False),
    ("VCT_TELEMETRY=true\n", {"VCT_TELEMETRY": "off"}, False),
    (None, {}, False),
])
def test_ps1_makes_the_same_decision(tmp_path, env_file, proc_env, spawns):
    env, marks, root, _project = _sandbox(tmp_path, env_file=env_file)
    env.update(proc_env)
    result = _run_ps1(env)
    assert result.returncode == 0, result.stderr
    if spawns:
        assert _wait_for(marks / "venv.done"), result.stderr
        assert (marks / "venv.args").read_text().split() == ["-m", "VCThelpers.telemetry"]
        assert (marks / "venv.telemetry").read_text() == "true"
        assert (marks / "venv.pythonpath").read_text() == str(root)
    else:
        assert _no_interpreter_started(marks) == []
