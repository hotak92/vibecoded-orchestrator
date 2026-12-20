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


def _run_probe_harness(
    tmp_path: Path,
    candidates: dict[str, tuple[str, str]],
    *,
    commands: tuple[str, ...] = ("python3", "python"),
    declarations: str = "",
) -> subprocess.CompletedProcess:
    """Run ``Find-Python`` with fake interpreters; return the harness output.

    *candidates* are fake executables on PATH. *declarations* is extra
    PowerShell prepended to the harness (a function standing in for a
    command); *commands* are the names the ``Get-Command`` stub answers for.
    """
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("pwsh/powershell not on PATH — covered by Windows CI")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, (body_posix, body_windows) in candidates.items():
        _fake_python(bin_dir, name, body_posix, body_windows)

    harness = tmp_path / "probe.ps1"
    harness.write_text(
        "\n".join(
            [
                "$ErrorActionPreference = 'Stop'",
                # On Windows PowerShell 5.1 a native command's stderr is a
                # terminating error under "Stop" (and 7 also makes a
                # non-zero exit one with this switch).
                "if ($PSVersionTable.PSVersion.Major -ge 7) {",
                "    $PSNativeCommandUseErrorActionPreference = $true",
                "}",
                declarations,
                "function Get-Command {",
                "    [CmdletBinding()] param([Parameter(Position=0)][string]$Name)",
                "    if ($Name -in @(" + ", ".join(f"'{c}'" for c in commands) + ")) {",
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
    return subprocess.run(
        [pwsh, *PWSH_BASE_FLAGS, "-NonInteractive", "-File", str(harness)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
    )


_HEALTHY = ("printf 3.12", "@echo 3.12")

# (posix body, Windows body) of the FIRST candidate, python3.
_CANDIDATES = {
    # Guards: a candidate with no output or a non-zero exit is skipped.
    "empty-output": ("printf ''", "@echo."),  # exits 0, prints nothing
    "nonzero-exit": ("exit 1", "@exit /b 1"),
    # A Microsoft Store alias: a line on stderr, exit 9009.
    "stub-stderr": ("echo stub >&2\nexit 9009", "@echo stub 1>&2\r\n@exit /b 9009"),
    # A healthy interpreter whose startup prints a note to stderr is
    # ACCEPTED. Real-process form: on Windows PowerShell 5.1 that note is a
    # terminating error under "Stop"; on PowerShell 7 it is not, so here
    # this case guards the behaviour without proving it — the two
    # "terminating-error" cases below do.
    "healthy-stderr": ("echo note >&2\nprintf 3.12", "@echo note 1>&2\r\n@echo 3.12"),
}


@pytest.mark.parametrize("case", sorted(_CANDIDATES))
def test_find_python_judges_a_candidate_by_exit_code_and_stdout(
    tmp_path: Path, case: str
) -> None:
    proc = _run_probe_harness(tmp_path, {"python3": _CANDIDATES[case], "python": _HEALTHY})
    assert proc.returncode == 0, (
        f"Find-Python aborted instead of trying python: {proc.stderr!r}"
    )
    # One line on stdout: the chosen command, and nothing the first
    # candidate wrote to stderr.
    assert proc.stdout.strip().splitlines() == [
        "python3" if case == "healthy-stderr" else "python"
    ]


# A command whose "stderr line" is an error record on the error stream —
# what Windows PowerShell 5.1 makes of a native stderr line. Under "Stop"
# (the harness's and install.ps1's preference) it terminates the call;
# the probe must not judge a candidate by it.
_STDERR_NOTE = "Write-Error 'sitecustomize: note'"


def test_find_python_accepts_a_candidate_whose_stderr_is_a_terminating_error(
    tmp_path: Path,
) -> None:
    """Regression: a healthy interpreter that prints a startup note to
    stderr was skipped (caught, next candidate) under Windows PowerShell
    5.1's ``$ErrorActionPreference = "Stop"``.

    MUTATION: drop the relaxed preference around the native call in the
    candidate loop of ``Find-Python`` — red (``exit 42``, no candidate).
    """
    proc = _run_probe_harness(
        tmp_path,
        {"python": _HEALTHY},
        commands=("python3", "python"),
        declarations=(
            "function global:python3 { $global:LASTEXITCODE = 0; "
            f"{_STDERR_NOTE}; '3.13' }}"
        ),
    )
    assert proc.returncode == 0, (
        f"Find-Python skipped a healthy interpreter that wrote to stderr: "
        f"{proc.stderr!r}"
    )
    assert proc.stdout.strip().splitlines() == ["python3"]


def test_py_launcher_accepts_a_version_whose_stderr_is_a_terminating_error(
    tmp_path: Path,
) -> None:
    """Same regression for the ``py`` launcher branch.

    MUTATION: drop the relaxed preference around the native call in the
    ``py`` loop of ``Find-Python`` — red (``exit 42``, no candidate).
    """
    proc = _run_probe_harness(
        tmp_path,
        {},
        commands=("py",),
        declarations=(
            "function global:py { $global:LASTEXITCODE = 0; "
            f"{_STDERR_NOTE}; '3.13' }}"
        ),
    )
    assert proc.returncode == 0, (
        f"Find-Python skipped a healthy py launcher version that wrote to "
        f"stderr: {proc.stderr!r}"
    )
    assert proc.stdout.strip().splitlines() == ["py"]
