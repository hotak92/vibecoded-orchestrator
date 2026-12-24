# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A script that restarts itself gets a PowerShell that can be started
(``templates/hooks/_lib/powershell-host.ps1``): not the Store package's file."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
LIB = TEMPLATES / "hooks" / "_lib" / "powershell-host.ps1"
STORE = r"C:\Program Files\WindowsApps\Microsoft.PowerShell_7.5.4.0_x64__8wekyb3d8bbwe\pwsh.exe"
OWN_PATH = re.compile(r"GetCurrentProcess\(\)\.MainModule|Get-Process\s+-Id\s+\$PID\)?\.Path", re.I)


def _host(tmp_path: Path, args: str) -> str:
    exe = shutil.which("pwsh")
    if exe is None:
        pytest.skip("pwsh required")
    script = tmp_path / "ask.ps1"
    # Set inside the script: PowerShell itself needs the real SystemRoot to start.
    script.write_text(f"$env:LOCALAPPDATA = '{tmp_path / 'Local'}'\n$env:SystemRoot = '{tmp_path / 'Windows'}'\n"
                      f". '{LIB}'\nGet-VcoPowerShellHost {args}\n", encoding="utf-8-sig")
    done = subprocess.run([exe, *PWSH_BASE_FLAGS, "-File", str(script)],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_an_ordinary_powershell_is_used_by_its_own_path(tmp_path):
    path = r"C:\Program Files\PowerShell\7\pwsh.exe"
    assert _host(tmp_path, f"-RunningPath '{path}'") == path


def test_without_an_argument_it_is_the_running_powershell(tmp_path):
    answer = Path(_host(tmp_path, ""))
    assert answer.is_file() and answer.stem.lower() == "pwsh"


def test_the_store_package_is_started_through_its_alias(tmp_path):
    alias = tmp_path / "Local" / "Microsoft" / "WindowsApps" / "pwsh.exe"
    alias.parent.mkdir(parents=True)
    alias.write_text("", encoding="utf-8")
    assert Path(_host(tmp_path, f"-RunningPath '{STORE}'")) == alias


def test_without_the_alias_windows_powershell_runs(tmp_path):
    expected = tmp_path / "Windows" / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    assert Path(_host(tmp_path, f"-RunningPath '{STORE}'")) == expected


def test_no_script_restarts_itself_by_its_own_process_path():
    offenders = [str(p.relative_to(TEMPLATES)) for p in TEMPLATES.rglob("*.ps1") if p != LIB
                 and OWN_PATH.search(p.read_text(encoding="utf-8-sig"))]
    assert offenders == [], "use Get-VcoPowerShellHost (templates/hooks/_lib/powershell-host.ps1)"
