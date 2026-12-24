# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A file or folder this user may not read or write, on every OS (v0.2.113).

``chmod 000`` has no effect on Windows, so tests that used it were skipped or
failed there. The same state on Windows is an access rule that denies reading.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
from pathlib import Path
from typing import Iterator

import pytest

#: "Everyone", by id: the name is translated on a non-English Windows.
_EVERYONE = "*S-1-1-0"


def _icacls(path: Path, *args: str) -> None:
    subprocess.run(["icacls", str(path), *args], check=True, capture_output=True, timeout=60)


@contextlib.contextmanager
def _held(path: Path) -> Iterator[None]:
    """``path`` open in this process and shared with nobody."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    generic_read, open_existing, normal = 0x80000000, 3, 0x80
    handle = kernel32.CreateFileW(str(path), generic_read, 0, None, open_existing, normal, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def _still_reads(path: Path) -> bool:
    try:
        if path.is_dir():
            os.listdir(path)
        else:
            path.read_bytes()
    except OSError:
        return False
    return True


@contextlib.contextmanager
def _refused(path: Path, rights: str, bits: int) -> Iterator[None]:
    if os.name == "nt":
        folder = path.is_dir()
        # Git Bash started by an administrator (every CI runner) uses the backup
        # privilege and reads past access rules; nobody reads past a file
        # another process holds for itself. (Taken before the rule, which would
        # refuse this open too; changing a rule needs no access to the data.)
        with _held(path) if rights == "RD" and not folder else contextlib.nullcontext():
            # /T: what is already inside gets the rule too.
            _icacls(path, "/deny", f"{_EVERYONE}:{'(OI)(CI)' if folder else ''}({rights})", *["/T"] * folder)
            try:
                if rights == "RD" and _still_reads(path):
                    pytest.skip("this account reads past access rules (backup privilege)")
                yield
            finally:
                _icacls(path, "/remove:d", _EVERYONE, *["/T"] * folder)
        return
    if os.geteuid() == 0:
        pytest.skip("running as root: permission bits stop nothing")
    mode = path.stat().st_mode & 0o777
    path.chmod(bits)
    try:
        yield
    finally:
        path.chmod(mode)


def unreadable(path: Path) -> contextlib.AbstractContextManager[None]:
    """``path`` cannot be read (a folder: not listed) inside the block."""
    return _refused(path, "RD", 0)


def unwritable(folder: Path) -> contextlib.AbstractContextManager[None]:
    """Nothing in ``folder`` can be created, replaced or removed inside the block."""
    return _refused(folder, "WD,AD,DC,DE", 0o500)
