# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Is the pid in ``hub.pid`` really vct-hub? — and the forced stop behind it.

``hub.pid`` survives a crash or a power cut, and after a reboot its pid can
belong to any other process of the same user, so a live pid is not enough to
kill it, nor to say that the hub runs. Python twin of ``vct_launcher_core::services::hub_identity``, which
states the rule and what each answer means; it exists because ``install.py``
must be able to stop a hub with no hub binary on disk to ask. MUST MATCH that
file — both run ``tests/fixtures/hub_exe_name_cases.json``.

Standard library only: ``install.py`` runs it on whatever interpreter
launched it.
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Optional

__all__ = ["HUB", "NOT_HUB", "UNREADABLE", "KILLED", "SURVIVED", "hub_exe_name_match",
           "hub_identity", "pid_is_hub", "force_kill_hub", "remove_lockfile_naming"]

#: :func:`hub_identity` answers.
HUB, NOT_HUB, UNREADABLE = "hub", "not_hub", "unreadable"
#: :func:`force_kill_hub` outcomes, beside NOT_HUB and UNREADABLE.
KILLED, SURVIVED = "killed", "survived"

_SET_ASIDE = re.compile(r"\.old-[0-9]+\Z")


def hub_exe_name_match(name: str, *, windows: Optional[bool] = None) -> bool:
    """Is ``name`` the file name of a hub executable? The whole name, never a
    substring; a running hub whose file was replaced (`` (deleted)``, Linux)
    or set aside by an update (``.old-<pid>``) still counts."""
    if windows is None:
        windows = sys.platform == "win32"
    name = _SET_ASIDE.sub("", name.removesuffix(" (deleted)"))
    return name.lower() in ("vct-hub", "vct-hub.exe") if windows else name == "vct-hub"


def _windows_exe(pid: int) -> Optional[Path]:
    """The executable of ``pid`` through the Win32 API: "is the hub running?"
    is asked in polling loops, where a PowerShell per look costs seconds."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return Path(buf.value) if buf.value else None
    finally:
        k32.CloseHandle(handle)


def _read_exe(pid: int) -> Optional[Path]:
    if sys.platform == "win32":
        return _windows_exe(pid)
    from vco_lib.uninstall_quiesce import _stdlib_identity

    proc = _stdlib_identity(pid)
    return proc.exe if proc is not None else None


def hub_identity(pid: int) -> "tuple[str, Optional[Path]]":
    """``(HUB | NOT_HUB | UNREADABLE, executable)`` of the process ``pid``."""
    try:
        exe = _read_exe(pid)
    except Exception:  # noqa: BLE001 — cannot look: cannot tell
        exe = None
    if exe is None or not exe.name:
        return UNREADABLE, None
    return (HUB if hub_exe_name_match(exe.name) else NOT_HUB), exe


def pid_is_hub(pid: int) -> bool:
    """Does a running hub own ``pid``? Alive is not enough: a reused pid taken
    for the hub would keep every hub from starting. UNREADABLE is a no — the
    hub is this user's process, whose executable is readable."""
    from vco_lib.deferral_probes import pid_is_alive

    return pid_is_alive(pid) and hub_identity(pid)[0] == HUB


def remove_lockfile_naming(pid_file: Path, pid: int) -> None:
    """Remove ``hub.pid`` only while its first line still names ``pid``: a hub
    started since then wrote its own pid there. Soft-fail."""
    try:
        if pid_file.read_text(encoding="utf-8").splitlines()[0].strip() == str(pid):
            pid_file.unlink()
    except (OSError, ValueError, IndexError):
        pass


def force_kill_hub(pid: int, *, alive: Callable[[int], bool], grace: float = 2.0) -> str:
    """Force-terminate ``pid`` only while it is the hub (SIGKILL;
    ``TerminateProcess`` on Windows). ``KILLED`` when it is gone afterwards
    (or already was), ``SURVIVED`` when it is not; ``NOT_HUB`` /
    ``UNREADABLE`` when nothing was signalled. Never raises."""
    if sys.platform == "win32":
        return _force_kill_windows(pid, alive, grace)
    verdict, _exe = hub_identity(pid)
    if verdict != HUB:
        return verdict if alive(pid) else KILLED
    import signal

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return KILLED
    except OSError:
        return SURVIVED if alive(pid) else KILLED
    return _wait_gone(pid, alive, grace)


def _force_kill_windows(pid: int, alive: Callable[[int], bool], grace: float) -> str:
    """The handle is opened BEFORE the identity is read: while it is open the
    pid cannot be given to another process."""
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        try:
            verdict, _exe = hub_identity(pid)
            if verdict != HUB:
                return verdict if alive(pid) else KILLED
            if not handle or not k32.TerminateProcess(handle, 1):
                return SURVIVED if alive(pid) else KILLED
        finally:
            if handle:
                k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 — soft-fail: the caller reports it
        return SURVIVED if alive(pid) else KILLED
    return _wait_gone(pid, alive, grace)


def _wait_gone(pid: int, alive: Callable[[int], bool], grace: float) -> str:
    deadline = time.monotonic() + grace
    while alive(pid):
        if time.monotonic() >= deadline:
            return SURVIVED
        time.sleep(0.05)
    return KILLED
