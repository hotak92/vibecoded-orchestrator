"""v0.2.113 (A-066): the PowerShell half of the lean-ctx wrapper runs a
Bash-tool command in bash, on every OS; without a bash nothing is wrapped."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.common.pwsh import PWSH_BASE_FLAGS
from tests.test_v02101_lean_ctx_allowlist_tee import _mark_project

LIB = Path(__file__).resolve().parents[1] / "templates" / "hooks" / "_lib"
HOOK = LIB.parent / "lean-ctx-rewrite.ps1"
PWSH = shutil.which("pwsh") or ""
WINDOWS = sys.platform == "win32"
pytestmark = pytest.mark.skipif(not PWSH, reason="pwsh not installed")


def _pwsh(*args: str, **kw) -> "subprocess.CompletedProcess[str]":
    return subprocess.run([PWSH, *PWSH_BASE_FLAGS, *args], capture_output=True, text=True,
                          encoding="utf-8", timeout=120, **kw)


@pytest.mark.parametrize("cmd, code, out", [
    ("FOO='a b' bash -c 'echo \"$FOO\"'", 0, "a b"),
    ("X=1 bash -c 'exit 7'", 7, ""),
    ("printf '%s|' \"two words\" $((1 + 1))", 0, "two words|2|"),
])
def test_the_command_means_what_bash_makes_of_it(cmd, code, out, tmp_path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "run.cmd").write_text(cmd, encoding="utf-8")
    # No such compressor: the wrapper then prints the raw output.
    res = _pwsh("-File", str(LIB / "lean-ctx-tee.ps1"), str(tmp_path / "none"), str(raw),
                str(raw / "run.cmd"), "168", cwd=tmp_path, env=child_env())
    assert res.returncode == code, res.stderr
    (log,) = raw.glob("*.log")
    assert log.read_text(encoding="utf-8").strip() == out


@pytest.mark.parametrize("bash", [True, False])
def test_a_command_is_wrapped_only_when_there_is_a_bash_to_run_it(bash, tmp_path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / ("lean-ctx.bat" if WINDOWS else "lean-ctx")
    fake.write_text("exit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    env = child_env(PATH=str(bin_dir))
    for key in ("VCT_DISABLE_HOOKS", "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_GIT_BASH_PATH"):
        env.pop(key, None)
    if not WINDOWS:
        for tool in ("sh", "chmod", *(["bash"] if bash else [])):
            os.symlink(str(shutil.which(tool)), bin_dir / tool)
    elif bash:
        (tmp_path / "bash.exe").write_text("", encoding="utf-8")
        env["CLAUDE_CODE_GIT_BASH_PATH"] = str(tmp_path / "bash.exe")
    project = tmp_path / "proj"
    _mark_project(project)
    res = _pwsh("-File", str(HOOK), cwd=project, env=env, input=json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "npm install"}}))
    assert res.returncode == 0, res.stderr
    assert ("lean-ctx-tee.ps1" in res.stdout) is bash, res.stdout + res.stderr


def test_which_bash_on_windows(tmp_path) -> None:
    """The pinned one, else Git's own, else PATH — never the WSL launcher."""
    git = tmp_path / "Git"
    for rel in ("cmd/git.exe", "mingw64/bin/git.exe", "bin/bash.exe", "pinned.exe"):
        (git / rel).parent.mkdir(parents=True, exist_ok=True)
        (git / rel).write_text("", encoding="utf-8")
    wsl, other = r"C:\Windows\System32\bash.exe", r"D:\msys\bash.exe"
    pinned, git_exe = str(git / "pinned.exe"), str(git / "cmd" / "git.exe")
    cases = [
        (pinned, git_exe, [wsl], pinned),
        ("", git_exe, [wsl], str(git / "bin" / "bash.exe")),
        (str(tmp_path / "gone.exe"), str(git / "mingw64" / "bin" / "git.exe"), [wsl],
         str(git / "bin" / "bash.exe")),
        ("", "", [wsl, other], other),
        ("", "", [wsl], ""),
    ]
    script = tmp_path / "ask.ps1"
    script.write_text(f". '{LIB / 'tool-bash.ps1'}'\n" + "\n".join(
        "'[' + (Select-VcoWindowsBash -Pinned '{}' -GitExe '{}' -BashOnPath @({})) + ']'".format(
            p, g, ", ".join(f"'{b}'" for b in on_path))
        for p, g, on_path, _want in cases), encoding="utf-8-sig")
    res = _pwsh("-File", str(script))
    assert res.stdout.splitlines() == [f"[{want}]" for *_x, want in cases], res.stderr
