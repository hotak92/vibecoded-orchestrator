# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A live child process whose executable FILE has a chosen name.

What tells vct-hub from another program is the executable's name, so a test
needs a real process with that name. POSIX: a copy of the shell, blocked in its
own ``read``. Not a copy of ``sleep``: where coreutils is one multi-call
binary, a renamed copy finds no program of its name and exits at once.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

#: macOS kills a renamed copy of a signed platform binary.
posix_copy = pytest.mark.skipif(
    sys.platform == "darwin", reason="macOS kills a renamed copy of a signed platform binary")


def spawn_named(directory: Path, name: str) -> subprocess.Popen:
    """Start it; the caller kills and waits for it."""
    if sys.platform == "win32":
        exe = directory / f"{name}.exe"
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", exe)
        return subprocess.Popen([str(exe), "-n", "120", "127.0.0.1"], stdout=subprocess.DEVNULL)
    exe = directory / name
    shutil.copy(os.path.realpath("/bin/sh"), exe)
    exe.chmod(0o755)
    return subprocess.Popen(["sh", "-c", "read _"], executable=str(exe), stdin=subprocess.PIPE)
