# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Win32 half of ``vco_lib.heavy_run``: Job Objects, slot locks, suspended start.

Only ``ctypes`` (no new dependency). Every kernel32 call is bound lazily, so
importing this module is safe on every OS; the pure helpers
(:func:`windows_command`) and the seam-driven classes are tested off Windows,
and ``tests/test_heavy_run.py`` runs the real calls on windows-latest CI.

Slot locks use ``LockFileEx`` on handles opened with ``FILE_FLAG_OVERLAPPED``:
a wait on several slots issues one overlapped lock request per slot and
blocks in ``WaitForMultipleObjects`` on their events plus a cancel event that
a console Ctrl-C handler sets. No helper processes, no polling, and Ctrl-C
interrupts the wait (a synchronous ``LockFileEx`` cannot be interrupted).
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Union

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200  # winnt.h; 0x100 is PROCESS_MEMORY
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_FILE_FLAG_OVERLAPPED = 0x40000000
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_ERROR_LOCK_VIOLATION = 33
_ERROR_IO_PENDING = 997
_ERROR_OPERATION_ABORTED = 995
_WAIT_OBJECT_0 = 0
_WAIT_FAILED = 0xFFFFFFFF
_INFINITE = 0xFFFFFFFF
#: WaitForMultipleObjects' limit; the largest RAM row needs 44 slots + 1 cancel.
MAXIMUM_WAIT_OBJECTS = 64
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_CTRL_C_EVENT = 0
_CTRL_BREAK_EVENT = 1
_FORMAT_MESSAGE_FROM_SYSTEM = 0x00001000
_FORMAT_MESSAGE_IGNORE_INSERTS = 0x00000200
#: INVALID_HANDLE_VALUE as ctypes returns it for a HANDLE (c_void_p) restype.
_INVALID_HANDLE = ctypes.c_void_p(-1).value

Handle = int

#: PHANDLER_ROUTINE for SetConsoleCtrlHandler (WINFUNCTYPE exists only on Windows).
_HANDLER_ROUTINE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(ctypes.c_int, ctypes.c_uint32)


class CommandNotFound(LookupError):
    """The job's command does not resolve on PATH (exit 127, like a shell)."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class _OVERLAPPED(ctypes.Structure):
    _fields_ = (
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    )


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    )


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = (
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    )


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = (
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    )


class _THREADENTRY32(ctypes.Structure):
    _fields_ = (
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    )


_KERNEL32: Any = None


def _kernel32() -> Any:
    """Load and signature-pin kernel32 (64-bit handles included); Windows only."""
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    handle, dword, boolean = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    overlapped = ctypes.POINTER(_OVERLAPPED)
    signatures: dict[str, tuple[list[Any], Any]] = {
        "CreateFileW": ([wintypes.LPCWSTR, dword, dword, ctypes.c_void_p, dword, dword, handle], handle),
        "LockFileEx": ([handle, dword, dword, dword, dword, overlapped], boolean),
        "UnlockFileEx": ([handle, dword, dword, dword, overlapped], boolean),
        "GetOverlappedResult": ([handle, overlapped, ctypes.POINTER(dword), boolean], boolean),
        "CancelIoEx": ([handle, overlapped], boolean),
        "CreateEventW": ([ctypes.c_void_p, boolean, boolean, wintypes.LPCWSTR], handle),
        "SetEvent": ([handle], boolean),
        "WaitForMultipleObjects": ([dword, ctypes.POINTER(handle), boolean, dword], dword),
        "SetConsoleCtrlHandler": ([_HANDLER_ROUTINE, boolean], boolean),
        "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], handle),
        "SetInformationJobObject": ([handle, ctypes.c_int, ctypes.c_void_p, dword], boolean),
        "QueryInformationJobObject": (
            [handle, ctypes.c_int, ctypes.c_void_p, dword, ctypes.POINTER(dword)], boolean,
        ),
        "AssignProcessToJobObject": ([handle, handle], boolean),
        "CreateToolhelp32Snapshot": ([dword, dword], handle),
        "Thread32First": ([handle, ctypes.POINTER(_THREADENTRY32)], boolean),
        "Thread32Next": ([handle, ctypes.POINTER(_THREADENTRY32)], boolean),
        "OpenThread": ([dword, boolean, dword], handle),
        "ResumeThread": ([handle], dword),
        "CloseHandle": ([handle], boolean),
        "GlobalMemoryStatusEx": ([ctypes.POINTER(_MEMORYSTATUSEX)], boolean),
        "FormatMessageW": (
            [dword, ctypes.c_void_p, dword, dword, wintypes.LPWSTR, dword, ctypes.c_void_p], dword,
        ),
    }
    for name, (argtypes, restype) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = argtypes
        function.restype = restype
    _KERNEL32 = kernel
    return kernel


def _last_error() -> int:
    return int(getattr(ctypes, "get_last_error")())


def _format_win32_message(code: int) -> str:
    buffer = ctypes.create_unicode_buffer(512)
    length = _kernel32().FormatMessageW(
        _FORMAT_MESSAGE_FROM_SYSTEM | _FORMAT_MESSAGE_IGNORE_INSERTS, None, code, 0, buffer, len(buffer), None,
    )
    return buffer.value[:length].strip() or f"Windows error {code}"


def win_error(operation: str, code: Optional[int] = None) -> OSError:
    """An OSError carrying the Win32 code and its system message (not CRT text)."""
    code = _last_error() if code is None else code
    try:
        message = _format_win32_message(code)
    except (OSError, AttributeError):
        message = f"Windows error {code}"
    error = OSError(code, f"{operation} failed: {message}")
    error.winerror = code  # type: ignore[attr-defined]  # same attribute ctypes.WinError sets
    return error


def _handle_value(raw: Any) -> Handle:
    """A HANDLE restype yields None for NULL; normalise to 0 so failure checks hold."""
    return int(raw or 0)


# --------------------------------------------------------------------------- #
# Job Object                                                                   #
# --------------------------------------------------------------------------- #

class _WindowsJobAPI:
    """Method-shaped adapter over kernel32 so the Job Object contract is testable off Windows."""

    def __init__(self, kernel: Any = None) -> None:
        self.kernel = kernel if kernel is not None else _kernel32()

    def CreateJobObjectW(self, attrs: Any, name: Any) -> int:  # noqa: N802 - Win32 API
        return _handle_value(self.kernel.CreateJobObjectW(attrs, name))

    def SetInformationJobObject(  # noqa: N802 - Win32 API
        self, handle: int, info_class: int, info: Any, size: int,
    ) -> bool:
        return bool(self.kernel.SetInformationJobObject(handle, info_class, info, size))

    def QueryInformationJobObject(  # noqa: N802 - Win32 API
        self, handle: int, info_class: int, info: Any, size: int,
    ) -> bool:
        return bool(self.kernel.QueryInformationJobObject(handle, info_class, info, size, None))

    def AssignProcessToJobObject(self, job: int, process: int) -> bool:  # noqa: N802
        return bool(self.kernel.AssignProcessToJobObject(job, process))

    def CloseHandle(self, handle: int) -> bool:  # noqa: N802 - Win32 API
        return bool(self.kernel.CloseHandle(handle))


class WindowsJob:
    """A Job Object with a job-wide memory ceiling, killed when its handle closes.

    The runner holds the only handle: if the runner dies, the kernel closes it
    and KILL_ON_JOB_CLOSE ends the job, so the job can never outlive the slot
    locks the runner holds.
    """

    def __init__(self, cap_bytes: int, *, api: Any = None) -> None:
        self._api = api if api is not None else _WindowsJobAPI()
        self._handle: Optional[int] = self._api.CreateJobObjectW(None, None) or None
        if self._handle is None:
            raise win_error("CreateJobObjectW (memory-limited Job Object)")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_JOB_MEMORY | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        info.JobMemoryLimit = cap_bytes
        try:
            if not self._api.SetInformationJobObject(
                self._handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info),
            ):
                raise win_error("SetInformationJobObject (Job Object memory limit)")
        except BaseException:
            self.close()
            raise

    def assign(self, process: Any) -> None:
        if self._handle is None:
            raise RuntimeError("Windows job is already closed")
        process_handle = int(getattr(process, "_handle"))
        if not self._api.AssignProcessToJobObject(self._handle, process_handle):
            raise win_error("AssignProcessToJobObject")

    def query_limits(self) -> tuple[int, int]:
        """(LimitFlags, JobMemoryLimit) as the kernel reports them."""
        if self._handle is None:
            raise RuntimeError("Windows job is already closed")
        return _query_limits(self._api, self._handle)

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            self._api.CloseHandle(handle)


def _query_limits(api: Any, handle: Optional[int]) -> tuple[int, int]:
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    if not api.QueryInformationJobObject(
        handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info),
    ):
        raise win_error("QueryInformationJobObject")
    return int(info.BasicLimitInformation.LimitFlags), int(info.JobMemoryLimit)


def query_current_job_limits() -> tuple[int, int]:
    """Limits of the innermost job the CALLING process belongs to (NULL handle)."""
    return _query_limits(_WindowsJobAPI(), None)


def resume_suspended_process(process: Any) -> None:
    """Resume every thread of a process created with CREATE_SUSPENDED.

    ``subprocess.Popen`` closes the primary thread handle, so the thread is
    found through a Toolhelp snapshot (a freshly created suspended process has
    exactly one thread).
    """
    kernel = _kernel32()
    pid = int(process.pid)
    snapshot = _handle_value(kernel.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0))
    if snapshot in (0, _INVALID_HANDLE):
        raise win_error("CreateToolhelp32Snapshot")
    resumed = 0
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                thread = _handle_value(kernel.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID))
                if not thread:
                    raise win_error("OpenThread")
                try:
                    if kernel.ResumeThread(thread) == 0xFFFFFFFF:
                        raise win_error("ResumeThread")
                finally:
                    kernel.CloseHandle(thread)
                resumed += 1
            more = kernel.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    if resumed == 0:
        raise OSError(f"no thread found to resume for process {pid}")


def physical_ram_bytes() -> int:
    status = _MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(status)
    if not _kernel32().GlobalMemoryStatusEx(ctypes.byref(status)):
        raise win_error("GlobalMemoryStatusEx")
    return int(status.ullTotalPhys)


# --------------------------------------------------------------------------- #
# Command resolution                                                           #
# --------------------------------------------------------------------------- #

def windows_command(
    command: Sequence[str], *, which: Optional[Callable[[str], Optional[str]]] = None,
    comspec: Optional[str] = None,
) -> Union[list[str], str]:
    """Resolve the command the way a shell does (PATH + PATHEXT).

    ``CreateProcess`` only appends ``.exe`` when searching, so ``npm`` (really
    ``npm.cmd``) would not start. A batch file (``.bat``/``.cmd``) runs through
    ``cmd.exe /d /s /c "<line>"``: the explicit form of what Windows does
    implicitly, with cmd.exe semantics for the line, as in a terminal.
    """
    which = shutil.which if which is None else which
    resolved = which(command[0])
    if resolved is None:
        raise CommandNotFound(command[0])
    if resolved.lower().endswith((".bat", ".cmd")):
        shell = comspec or os.environ.get("ComSpec") or "cmd.exe"
        # The program path is always quoted so '&', '(' or spaces in it stay literal.
        line = " ".join([f'"{resolved}"', subprocess.list2cmdline(list(command[1:]))]).rstrip()
        return f'"{shell}" /d /s /c "{line}"'
    return [resolved, *command[1:]]


# --------------------------------------------------------------------------- #
# Slot locks (overlapped LockFileEx)                                           #
# --------------------------------------------------------------------------- #

def open_lock_handle(path: Path) -> Handle:
    handle = _handle_value(_kernel32().CreateFileW(
        str(path), _GENERIC_READ | _GENERIC_WRITE, _FILE_SHARE_ALL, None, _OPEN_ALWAYS,
        _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OVERLAPPED, None,
    ))
    if handle in (0, _INVALID_HANDLE):
        raise win_error(f"CreateFileW {path}")
    return handle


def create_event() -> Handle:
    event = _handle_value(_kernel32().CreateEventW(None, True, False, None))
    if not event:
        raise win_error("CreateEventW")
    return event


def set_event(event: Handle) -> None:
    _kernel32().SetEvent(event)


def close_handle(handle: Handle) -> None:
    _kernel32().CloseHandle(handle)


class _Request:
    """One outstanding overlapped lock request; owns its event and OVERLAPPED."""

    def __init__(self, handle: Handle) -> None:
        self.handle = handle
        self.event = create_event()
        self.overlapped = _OVERLAPPED()
        self.overlapped.hEvent = self.event
        self.pending = False

    def issue(self, flags: int) -> Optional[bool]:
        """True = locked now, False = refused now, None = pending."""
        if _kernel32().LockFileEx(self.handle, flags, 0, 1, 0, ctypes.byref(self.overlapped)):
            return True
        error = _last_error()
        if error == _ERROR_IO_PENDING:
            self.pending = True
            return None
        if error == _ERROR_LOCK_VIOLATION:
            return False
        raise win_error("LockFileEx", error)

    def result(self, *, wait: bool) -> bool:
        transferred = wintypes.DWORD(0)
        if _kernel32().GetOverlappedResult(
            self.handle, ctypes.byref(self.overlapped), ctypes.byref(transferred), wait,
        ):
            self.pending = False
            return True
        error = _last_error()
        if error in (_ERROR_LOCK_VIOLATION, _ERROR_OPERATION_ABORTED):
            self.pending = False
            return False
        raise win_error("GetOverlappedResult", error)

    def cancel(self) -> None:
        """Cancel a pending request; a lock granted meanwhile is given back."""
        if not self.pending:
            return
        # A failed CancelIoEx (ERROR_NOT_FOUND) means the request completed
        # already; the drain below tells granted from refused either way.
        _kernel32().CancelIoEx(self.handle, ctypes.byref(self.overlapped))
        try:
            granted = self.result(wait=True)
        except OSError:
            granted = False
        if granted:
            unlock(self.handle)

    def close(self) -> None:
        close_handle(self.event)


def try_lock(handle: Handle) -> bool:
    request = _Request(handle)
    try:
        state = request.issue(_LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY)
        if state is None:  # an overlapped handle may report pending even here
            state = request.result(wait=True)
        return state
    finally:
        request.close()


def unlock(handle: Handle) -> None:
    request = _Request(handle)
    try:
        if not _kernel32().UnlockFileEx(handle, 0, 1, 0, ctypes.byref(request.overlapped)):
            error = _last_error()
            if error == _ERROR_IO_PENDING:
                request.result(wait=True)
    finally:
        request.close()



def wait_any(handles: Sequence[Handle], *, cancel_event: Optional[Handle] = None) -> int:
    """Block until one handle's exclusive lock is granted; return its index.

    Every other request is cancelled (a lock granted in the race is given
    back). Ctrl-C / Ctrl-Break set the cancel event through a console handler
    and raise KeyboardInterrupt here; a caller-supplied ``cancel_event`` does
    the same (tests use it).
    """
    if not handles:
        raise ValueError("wait_any needs at least one handle")
    if len(handles) + 1 > MAXIMUM_WAIT_OBJECTS:
        raise ValueError(f"too many slots to wait on at once ({len(handles)})")
    kernel = _kernel32()
    own_cancel = cancel_event is None
    cancel = create_event() if cancel_event is None else cancel_event
    handler: Any = None
    if own_cancel:
        def on_console_event(event_type: int) -> bool:
            if event_type in (_CTRL_C_EVENT, _CTRL_BREAK_EVENT):
                kernel.SetEvent(cancel)
                return True  # handled: the wait below raises KeyboardInterrupt once
            return False

        handler = _HANDLER_ROUTINE(on_console_event)
        kernel.SetConsoleCtrlHandler(handler, True)
    requests: list[_Request] = []
    winner: Optional[int] = None
    try:
        for index, handle in enumerate(handles):
            request = _Request(handle)
            requests.append(request)
            if request.issue(_LOCKFILE_EXCLUSIVE_LOCK) is True:
                winner = index
                break
        if winner is None:
            events = (wintypes.HANDLE * (len(requests) + 1))(*[r.event for r in requests], cancel)
            outcome = kernel.WaitForMultipleObjects(len(requests) + 1, events, False, _INFINITE)
            if outcome == _WAIT_FAILED:
                raise win_error("WaitForMultipleObjects")
            index = outcome - _WAIT_OBJECT_0
            if index == len(requests):
                raise KeyboardInterrupt
            if not 0 <= index < len(requests):
                raise OSError(f"WaitForMultipleObjects returned {outcome:#x}")
            if not requests[index].result(wait=False):
                raise OSError("LockFileEx completed without granting the lock")
            winner = index
        if winner is None:  # pragma: no cover - both branches above set it
            raise OSError("no slot lock request was granted")
        return winner
    finally:
        for index, request in enumerate(requests):
            if index != winner:
                request.cancel()
            request.close()
        if own_cancel:
            kernel.SetConsoleCtrlHandler(handler, False)
            close_handle(cancel)
