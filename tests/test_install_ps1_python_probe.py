# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The Windows bootstrap must skip a broken Microsoft Store Python alias."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.common.pwsh import PWSH_BASE_FLAGS

REPO = Path(__file__).resolve().parents[1]
INSTALL_PS1 = REPO / "install.ps1"


def _find_python_function() -> str:
    source = INSTALL_PS1.read_text(encoding="utf-8-sig")
    start = source.index("function Find-Python {")
    end = source.index("\n# Manual install hint", start)
    return source[start:end].rpartition("\n}")[0] + "\n}"


def _fake_python(bin_dir: Path, name: str, body_posix: str, body_windows: str) -> None:
    if os.name == "nt":
        (bin_dir / f"{name}.cmd").write_text(body_windows, encoding="ascii")
    else:
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body_posix}\n", encoding="ascii")
        path.chmod(0o755)


@pytest.mark.parametrize("stub_exit", [0, 1], ids=["empty-output", "nonzero-exit"])
def test_find_python_skips_a_failed_candidate(tmp_path: Path, stub_exit: int) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("pwsh/powershell not on PATH — covered by Windows CI")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_python(bin_dir, "python3", f"exit {stub_exit}", f"@exit /b {stub_exit}")
    _fake_python(bin_dir, "python", "printf 3.12", "@echo 3.12")

    harness = tmp_path / "probe.ps1"
    harness.write_text(
        "\n".join(
            [
                "$ErrorActionPreference = 'Stop'",
                "if ($PSVersionTable.PSVersion.Major -ge 7) {",
                "    $PSNativeCommandUseErrorActionPreference = $true",
                "}",
                "function Get-Command {",
                "    [CmdletBinding()] param([Parameter(Position=0)][string]$Name)",
                "    if ($Name -eq 'python3' -or $Name -eq 'python') {",
                "        return [pscustomobject]@{ Name = $Name }",
                "    }",
                "}",
                _find_python_function(),
                "$result = Find-Python",
                "if ($null -eq $result) { exit 42 }",
                "[Console]::WriteLine($result.Cmd)",
            ]
        )
        + "\n",
        encoding="utf-8-sig",
    )
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    proc = subprocess.run(
        [pwsh, *PWSH_BASE_FLAGS, "-NonInteractive", "-File", str(harness)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
    )
    assert proc.returncode == 0, (
        f"Find-Python aborted instead of trying python: {proc.stderr!r}"
    )
    assert proc.stdout.strip().splitlines()[-1] == "python"
