# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""One rule finds the bash for a VCO script, and it is never WSL's.

``vco_lib/windows_bash.py`` and ``templates/hooks/_lib/tool-bash.ps1`` are run
on the same table. The callers are run too: the OpenAI key's file store, the
``review`` guard, install's Git Bash warning.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS
from vco_lib import claude_api_run, openai_key, windows_bash

REPO = Path(__file__).resolve().parent.parent
TOOL_BASH = REPO / "templates" / "hooks" / "_lib" / "tool-bash.ps1"
PWSH = shutil.which("pwsh") or shutil.which("powershell")


def _exe(path: Path) -> Path:
    """An executable file ``shutil.which`` finds by its bare name on any OS."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def machine(tmp_path):
    """A Windows machine with WSL, Git for Windows and a standalone bash.

    ``which`` appends ``.exe`` only on Windows, so elsewhere each program also
    exists without the suffix."""
    names = {"wsl": "Windows/System32/bash", "alias": "AppData/WindowsApps/bash",
             "git": "Git/cmd/git", "gitbash": "Git/bin/bash", "other": "cygwin/bin/bash"}
    found = {}
    for key, rel in names.items():
        found[key] = _exe(tmp_path / (rel + ".exe"))
        if os.name != "nt":
            _exe(tmp_path / rel)
    return found


def _same(found, expected: Path) -> bool:
    return found is not None and Path(found).with_suffix("") == expected.with_suffix("")


CASES = [
    # (folders on PATH, pinned, the bash that must be chosen)
    (["wsl", "git"], None, "gitbash"),
    (["wsl", "alias"], None, None),
    (["wsl", "alias", "other"], None, "other"),
    (["other", "git"], None, "gitbash"),
    (["wsl", "git"], "other", "other"),
    ([], None, None),
]


@pytest.mark.parametrize("on_path,pinned,expected", CASES)
def test_the_python_rule(machine, on_path, pinned, expected):
    env = {"PATH": os.pathsep.join(str(machine[k].parent) for k in on_path)}
    if pinned:
        env["CLAUDE_CODE_GIT_BASH_PATH"] = str(machine[pinned])
    found = windows_bash.find_bash(env, windows=True)
    assert found is None if expected is None else _same(found, machine[expected]), found


@pytest.mark.skipif(PWSH is None, reason="no PowerShell")
@pytest.mark.parametrize("on_path,pinned,expected", CASES)
def test_the_powershell_rule_agrees(machine, tmp_path, on_path, pinned, expected):
    def quoted(path):
        # The rule matches Windows separators; a bash that exists is what counts.
        return "'" + str(path).replace("'", "''") + "'"

    bashes = ",".join(quoted(machine[k]) for k in on_path if k != "git")
    script = tmp_path / "probe.ps1"
    script.write_text(
        f". '{TOOL_BASH}'\n"
        f"$found = Select-VcoWindowsBash -Pinned {quoted(machine[pinned]) if pinned else chr(39) * 2} "
        f"-GitExe {quoted(machine['git']) if 'git' in on_path else chr(39) * 2} "
        f"-BashOnPath @({bashes})\n"
        "[Console]::Out.Write($found)\n", encoding="utf-8")
    done = subprocess.run([str(PWSH), *PWSH_BASE_FLAGS, "-File", str(script)],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    if expected is None:
        assert done.stdout == ""
    else:
        assert _same(done.stdout, machine[expected]), done.stdout


def test_off_windows_it_is_the_bash_on_path(machine):
    env = {"PATH": str(machine["wsl"].parent)}
    assert _same(windows_bash.find_bash(env, windows=False), machine["wsl"])


def test_the_key_store_never_starts_the_wsl_bash(machine, monkeypatch):
    """Red before: `shutil.which("bash")` gave WSL's bash, `vct set` failed and
    the OpenAI key was not stored when the hub was down."""
    real = windows_bash.find_bash
    monkeypatch.setattr(windows_bash, "find_bash", lambda: real(windows=True))
    monkeypatch.delenv("CLAUDE_CODE_GIT_BASH_PATH", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join(
        str(machine[k].parent) for k in ("wsl", "git")))
    argv = openai_key._vct_cli()
    assert argv is not None and _same(argv[0], machine["gitbash"]), argv


def test_the_review_guard_refuses_a_machine_with_only_wsl(machine):
    assert not claude_api_run.windows_hook_shell_is_bash(
        {"PATH": str(machine["wsl"].parent)})


#: Every shipped PowerShell script, tests excluded.
_PS1 = [p for top in ("templates", "scripts") for p in (REPO / top).rglob("*.ps1")]


def test_no_powershell_script_starts_bash_by_its_bare_name():
    bare = re.compile(r"^(?!\s*#).*(?:&\s*bash\s|Get-Command\s+bash\s+-ErrorAction)", re.M)
    offenders = [p.relative_to(REPO).as_posix() for p in _PS1
                 if bare.search(p.read_text(encoding="utf-8-sig"))]
    assert offenders == [], "use Get-VcoToolBash (templates/hooks/_lib/tool-bash.ps1)"
