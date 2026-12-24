# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which ``bash`` runs a VCO bash script on this machine: the one home.

On Windows a bare ``bash`` is the WSL launcher whenever WSL is installed:
``CreateProcess`` searches ``System32`` before ``PATH``, and ``shutil.which``
finds the same file through ``PATH``. That bash runs in another machine's
filesystem and cannot open ``C:\\...``. VCO needs Git for Windows' bash, looked
up the way Claude Code does: ``CLAUDE_CODE_GIT_BASH_PATH``, else
``bin\\bash.exe`` of the Git that ``git.exe`` belongs to, else a ``bash`` on
``PATH`` that is not the WSL launcher.

Must match ``templates/hooks/_lib/tool-bash.ps1`` (a hook decides this before
any Python runs); ``tests/test_v02113_windows_bash.py`` runs both on one table.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Mapping, Optional

__all__ = ["find_bash", "is_wsl_launcher"]


def is_wsl_launcher(path: str) -> bool:
    """Whether *path* is Windows' WSL ``bash.exe`` (``System32`` or the
    ``WindowsApps`` alias folder)."""
    low = str(path).replace("/", "\\").lower()
    return "\\windows\\system32\\" in low or "\\windowsapps\\" in low


def _every_bash_on_path(path: Optional[str]) -> "list[str]":
    if path is None:
        path = os.environ.get("PATH", "")
    found = (shutil.which("bash", path=entry) for entry in path.split(os.pathsep) if entry)
    return [bash for bash in found if bash]


def find_bash(env: Optional[Mapping[str, str]] = None, *,
              windows: Optional[bool] = None) -> Optional[str]:
    """The bash to start for a VCO bash script, or ``None``.

    ``env`` is the environment to search (default: this process's).
    ``windows`` is for tests; it defaults to the running system.
    """
    env = os.environ if env is None else env
    path = env.get("PATH")
    if not (sys.platform == "win32" if windows is None else windows):
        return shutil.which("bash", path=path)
    pinned = (env.get("CLAUDE_CODE_GIT_BASH_PATH") or "").strip()
    if pinned and Path(pinned).is_file():
        return pinned
    git = shutil.which("git", path=path)
    if git:
        # <git>\cmd\git.exe, <git>\bin\git.exe or <git>\mingw64\bin\git.exe
        for root in list(Path(git).resolve().parents)[1:3]:
            bash = root / "bin" / "bash.exe"
            if bash.is_file():
                return str(bash)
    return next((b for b in _every_bash_on_path(path) if not is_wsl_launcher(b)), None)
