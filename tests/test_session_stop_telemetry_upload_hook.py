# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Tests for templates/hooks/session-stop-telemetry-upload.{sh,ps1} (v0.2.111).

The Stop hook is the ONE trigger of the telemetry upload. It must be:

  * nearly free for everyone who did not opt in: the VCT_TELEMETRY switch is
    decided in shell BEFORE any interpreter starts (process env and the
    orchestrator's .env, where install.py writes it; an explicit off in
    either wins), and nothing starts while no event is pending (the queue's
    ``telemetry.pending`` marker);
  * never failing, blocking or delaying the turn: always exit 0, the upload
    spawned detached (`python -m VCThelpers.telemetry`) holding none of the
    hook's stdio, even when it fails or runs long;
  * truthful to the launcher: an explicit off in the hook's environment while
    the .env says on is recorded in ``~/.vibecoded/telemetry_upload.status``;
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


def _hook_text(hook: dict) -> str:
    return hook.get("command", "") + " " + " ".join(hook.get("args", []))


@pytest.mark.parametrize("flavour,needle", [
    ("linux", "session-stop-telemetry-upload.sh"),
    ("windows", "session-stop-telemetry-upload.ps1"),
])
def test_an_existing_project_receives_the_hook_when_its_bundle_is_updated(flavour, needle):
    """L9: a project installed before v0.2.111 has every shipped registration
    but this one. The bundle update's hooks merge (the one tests/
    test_install_bundle.py::SmartMergeSettingsTests::test_new_vco_hook_appended
    drives) adds it — once, on Stop — and leaves every other registration as
    it was."""
    import copy

    from vco_lib import project_init

    template = json.loads(
        (REPO_ROOT / "templates" / f"settings.json.{flavour}.template").read_text(encoding="utf-8")
    )["hooks"]
    before: dict = {}
    for event, groups in copy.deepcopy(template).items():
        kept = []
        for group in groups:
            inner = [h for h in group["hooks"] if needle not in _hook_text(h)]
            if inner:
                kept.append({**group, "hooks": inner})
        if kept:
            before[event] = kept

    def registrations(hooks: dict) -> list:
        return sorted((event, _hook_text(h)) for event, groups in hooks.items()
                      for group in groups for h in group["hooks"])

    merged = project_init._merge_hooks_for_bundle(copy.deepcopy(before), template)
    added = [r for r in registrations(merged) if needle in r[1]]
    assert [event for event, _ in added] == ["Stop"], added
    assert [r for r in registrations(merged) if needle not in r[1]] == registrations(before)


def _code(text: str) -> str:
    """The hook without its comment lines: a needle only a comment carries
    proves nothing."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().lstrip("﻿").startswith("#"))


@pytest.mark.parametrize("path", [HOOK_SH, HOOK_PS1])
def test_pair_names_the_same_files_and_one_shot_in_code(path):
    """Structural parity, in CODE only: both siblings read the same
    variables and files and spawn the same one-shot. The DECISIONS are proven
    by running both hooks: the shared case table
    (tests/test_v0111_telemetry_master_switch.py) and the scenarios below."""
    text = path.read_text(encoding="utf-8")
    sibling = HOOK_PS1.name if path == HOOK_SH else HOOK_SH.name
    assert f"Parity: kept in step with {sibling}" in text
    code = _code(text)
    for needle in (
        "VCT_DISABLE_HOOKS", "VCT_TELEMETRY", "VIBECODED_TELEMETRY", '".env"',
        ".vibecoded/telemetry.pending", ".vibecoded/telemetry_upload.status", "environment_off",
        "VCThelpers/telemetry/__main__.py", "VCThelpers.telemetry",
        "PYTHONPATH", "telemetry_upload.log", "exit 0",
    ):
        assert needle in code, f"{path.name} lacks {needle!r} outside its comments"
    # The gate is the pending marker, never the queue database itself.
    assert "telemetry.db" not in code


def test_hook_file_names_match_their_python_homes():
    """The marker and status file names the hooks test are the ones the
    queue writes and the resolver documents (the launcher reads the status
    file by the same name: telemetry_cmd.rs)."""
    from VCThelpers.telemetry import queue, uploader
    from vco_lib import telemetry_switch

    assert queue.PENDING_MARKER_NAME == "telemetry.pending"
    assert telemetry_switch.STATUS_FILE_NAME == uploader._STATUS_FILE == "telemetry_upload.status"
    assert telemetry_switch.STATUS_ENVIRONMENT_OFF == "environment_off"
    rust = (REPO_ROOT / "launcher" / "src-tauri" / "src" / "commands" / "telemetry_cmd.rs").read_text(encoding="utf-8")
    assert '"telemetry_upload.status"' in rust and '"environment_off"' in rust


# ── the bash hook, run ───────────────────────────────────────────────────


#: How long the slow stand-in upload runs (test_the_hook_returns_at_once...).
SLOW_UPLOAD_SECONDS = 6


def _sandbox(tmp_path: Path, *, env_file: str | None, pending: bool = True, venv: bool = True,
             slow: bool = False):
    """An installed project (hooks copied into <proj>/.claude/hooks, so the
    clone-relative venv tiers cannot reach this checkout's own .venv) + a
    fake orchestrator root + venv + home (a queue database, and the pending
    marker unless ``pending=False``) + interpreter shims. ``slow``: the
    stand-in upload sleeps SLOW_UPLOAD_SECONDS before it finishes."""
    marks = tmp_path / "marks"
    marks.mkdir()
    root = tmp_path / "orch"
    (root / "VCThelpers" / "telemetry").mkdir(parents=True)
    (root / "VCThelpers" / "telemetry" / "__main__.py").write_text("# fake\n", encoding="utf-8")
    if env_file is not None:
        (root / ".env").write_text(env_file, encoding="utf-8")
    home = tmp_path / "home"
    (home / ".vibecoded").mkdir(parents=True)
    (home / ".vibecoded" / "telemetry.db").write_bytes(b"")
    if pending:
        (home / ".vibecoded" / "telemetry.pending").write_bytes(b"")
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
            + (f"touch '{marks}/venv.started'\nsleep {SLOW_UPLOAD_SECONDS}\n" if slow else "")
            + f"touch '{marks}/venv.done'\n"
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
    ("VCT_TELEMETRY=true\n", {"VCT_TELEMETRY": "false"}),  # an explicit off in the env wins
    ("VCT_TELEMETRY=true\n", {"VCT_TELEMETRY": "0"}),
    ("VCT_TELEMETRY=false\n", {"VCT_TELEMETRY": "true"}),  # ... and so does one in the .env
    (None, {"VCT_TELEMETRY": "true", "VIBECODED_TELEMETRY": "off"}),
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
    assert (marks / "venv.telemetry").read_text() == "true"  # the resolved value


@posix_only
def test_no_pending_marker_starts_no_interpreter(tmp_path):
    """The queue database exists but nothing is pending: no interpreter."""
    env, marks, _root, _project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n", pending=False)
    assert _run_sh(env).returncode == 0
    assert _no_interpreter_started(marks) == []


@posix_only
def test_the_hook_returns_at_once_with_its_pipes_released_while_the_upload_runs(tmp_path):
    """A DETACHED child: the stand-in upload sleeps SLOW_UPLOAD_SECONDS, and
    `_run_sh` captures through pipes, so subprocess.run returns only once
    every holder of the hook's stdout/stderr has closed them. Under a second
    means the child holds none of them (stderr-cap.sh's process substitution
    included)."""
    env, marks, _root, _project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n", slow=True)
    started = time.monotonic()
    result = _run_sh(env)
    elapsed = time.monotonic() - started
    finished_already = (marks / "venv.done").exists()
    assert result.returncode == 0, result.stderr
    assert _wait_for(marks / "venv.started"), "the upload one-shot was not spawned"
    assert elapsed < 1.0, f"the hook held its caller for {elapsed:.1f} s"
    assert not finished_already  # it really was still running


def _status(env: dict) -> Path:
    return Path(env["HOME"]) / ".vibecoded" / "telemetry_upload.status"


@pytest.mark.parametrize("proc_env,line", [
    ({"VCT_TELEMETRY": "false"}, "environment_off VCT_TELEMETRY\n"),
    ({"VIBECODED_TELEMETRY": "0"}, "environment_off VIBECODED_TELEMETRY\n"),
])
@posix_only
def test_an_environment_off_over_an_env_file_on_is_recorded_for_the_launcher(tmp_path, proc_env, line):
    env, marks, _root, _project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n")
    env.update(proc_env)
    assert _run_sh(env).returncode == 0
    assert _status(env).read_text(encoding="utf-8") == line
    assert _no_interpreter_started(marks, settle=0.3) == []
    # The environment no longer turns it off: the record goes, the upload runs.
    for key in proc_env:
        env.pop(key)
    assert _run_sh(env).returncode == 0
    assert not _status(env).exists()
    assert _wait_for(marks / "venv.done")


@pytest.mark.parametrize("env_file,proc_env", [
    ("VCT_TELEMETRY=false\n", {"VCT_TELEMETRY": "false"}),  # the .env is off too: nothing to explain
    ("VCT_TELEMETRY=false\n", {}),
    (None, {"VCT_TELEMETRY": "off"}),
])
@posix_only
def test_no_status_is_recorded_unless_the_env_file_says_on(tmp_path, env_file, proc_env):
    env, _marks, _root, _project = _sandbox(tmp_path, env_file=env_file)
    _status(env).write_text("environment_off VCT_TELEMETRY\n", encoding="utf-8")  # a stale one
    env.update(proc_env)
    assert _run_sh(env).returncode == 0
    assert not _status(env).exists()


@posix_only
def test_a_missing_required_lib_ends_the_sh_hook_quietly(tmp_path):
    env, marks, _root, project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n")
    (project / ".claude" / "hooks" / "_lib" / "resolve-vco-venv.sh").unlink()
    result = _run_sh(env)
    assert (result.returncode, result.stderr) == (0, "")
    assert _no_interpreter_started(marks, settle=0.3) == []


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


needs_pwsh = pytest.mark.skipif(
    _pwsh() is None or sys.platform == "win32",
    reason="pwsh not installed (the .ps1 is checked structurally above)",
)


@needs_pwsh
@pytest.mark.parametrize("env_file,proc_env,pending,spawns", [
    ("VCT_TELEMETRY=true\n", {}, True, True),
    ("VCT_TELEMETRY=false\n", {}, True, False),
    ("VCT_TELEMETRY=true\n", {"VCT_TELEMETRY": "off"}, True, False),
    ("VCT_TELEMETRY=false\n", {"VCT_TELEMETRY": "true"}, True, False),
    (None, {}, True, False),
    ("VCT_TELEMETRY=true\n", {}, False, False),  # nothing pending
])
def test_ps1_makes_the_same_decision(tmp_path, env_file, proc_env, pending, spawns):
    env, marks, root, _project = _sandbox(tmp_path, env_file=env_file, pending=pending)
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


@needs_pwsh
def test_ps1_records_an_environment_off_over_an_env_file_on(tmp_path):
    env, marks, _root, _project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n")
    env["VIBECODED_TELEMETRY"] = "false"
    assert _run_ps1(env).returncode == 0
    assert _status(env).read_text(encoding="utf-8") == "environment_off VIBECODED_TELEMETRY\n"
    env.pop("VIBECODED_TELEMETRY")
    assert _run_ps1(env).returncode == 0
    assert not _status(env).exists()
    assert _wait_for(marks / "venv.done")


@needs_pwsh
@pytest.mark.parametrize("lib", [
    "resolve-vco-venv.ps1", "metrics-dir.ps1", "strip-one-quote-pair.ps1", "resolve-powershell.ps1",
])
def test_a_missing_required_lib_ends_the_ps1_hook_quietly(tmp_path, lib):
    """The .ps1 checks every lib it dot-sources: a missing one ends the hook
    with exit 0 and no error output, as the .sh's `command -v ... || exit 0`."""
    env, marks, _root, project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n")
    (project / ".claude" / "hooks" / "_lib" / lib).unlink()
    result = _run_ps1(env)
    assert (result.returncode, result.stderr.strip()) == (0, "")
    assert _no_interpreter_started(marks, settle=0.3) == []


@needs_pwsh
def test_the_ps1_hook_returns_with_its_pipes_released_while_the_upload_runs(tmp_path):
    """As the .sh test above, through Start-VcoDetachedProcess's POSIX branch
    (pwsh's own start-up is excluded: the bound is measured from a run of the
    same hook that spawns nothing)."""
    env, marks, _root, _project = _sandbox(tmp_path, env_file="VCT_TELEMETRY=true\n", slow=True)
    quiet = dict(env, VCT_TELEMETRY="false")
    started = time.monotonic()
    _run_ps1(quiet)
    baseline = time.monotonic() - started
    started = time.monotonic()
    result = _run_ps1(env)
    elapsed = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert _wait_for(marks / "venv.started"), result.stderr
    assert elapsed < baseline + 1.0, f"the hook held its caller {elapsed - baseline:.1f} s longer"
