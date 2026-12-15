# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Machine-wide, RAM-sized slots and per-OS memory limits for heavy jobs.

The public entry point is ``python -m vco_lib.heavy_run CAP COMMAND...``; the
shipped bash and PowerShell wrappers only resolve VCO's interpreter. Slot waits
use OS locks, never retry/sleep loops. POSIX uses ``flock``; Windows uses
``LockFileEx``. When one of several eligible slots must win, short-lived lock
helper processes block on those same locks and the parent releases the losers.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence

from vco_lib.paths import vct_root_dir

GIB = 1024**3
LIGHT_CAP_MAX = 4 * GIB
DOUBLE_HEAVY_CAP_MIN = 8 * GIB

#: ONE data table: minimum physical RAM, heavy slots, light slots. Between
#: rows the lower row applies; the first row covers every machine below 8 GiB.
RAM_SLOT_TABLE: tuple[tuple[int, int, int], ...] = (
    (0, 1, 1),
    (8 * GIB, 1, 2),
    (16 * GIB, 2, 2),
    (32 * GIB, 2, 4),
    (64 * GIB, 3, 5),
    (128 * GIB, 5, 10),
    (256 * GIB, 12, 32),
)

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_ERROR_LOCK_VIOLATION = 33
_ERROR_IO_PENDING = 997

_USAGE = "usage: vco-heavy-run <cap> <command...> (cap examples: 4G, 8G, 4096M)"
_CAP_RE = re.compile(r"^((?:\d+(?:\.\d*)?|\.\d+))\s*([KMGT]?)(?:I?B)?$", re.IGNORECASE)
_SUFFIXES = {"": 1, "K": 1024, "M": 1024**2, "G": GIB, "T": 1024**4}


class UsageError(ValueError):
    """A missing, malformed, or non-positive memory cap."""


@dataclass(frozen=True)
class SlotCounts:
    heavy: int
    light: int


@dataclass(frozen=True)
class JobPlan:
    cap_bytes: int
    slot_names: tuple[str, ...]
    required: int
    exceeds_ram: bool
    swap_allowed: bool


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


_KERNEL32: Any = None


def _kernel32() -> Any:
    """Load and signature-pin Win32 only on Windows (64-bit handles included)."""
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    windll = getattr(ctypes, "WinDLL")
    kernel = windll("kernel32", use_last_error=True)
    kernel.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    kernel.LockFileEx.restype = wintypes.BOOL
    kernel.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    kernel.UnlockFileEx.restype = wintypes.BOOL
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    kernel.GlobalMemoryStatusEx.restype = wintypes.BOOL
    _KERNEL32 = kernel
    return kernel


def _windows_error() -> OSError:
    error = getattr(ctypes, "get_last_error")()
    return OSError(error, os.strerror(error))


class _WindowsJobAPI:
    """Method-shaped adapter so the Job Object contract is testable off Windows."""

    def __init__(self) -> None:
        self.kernel = _kernel32()

    def CreateJobObjectW(self, attrs: Any, name: Any) -> int:  # noqa: N802 - Win32 API
        return int(self.kernel.CreateJobObjectW(attrs, name))

    def SetInformationJobObject(  # noqa: N802 - Win32 API
        self, handle: int, info_class: int, info: Any, size: int,
    ) -> bool:
        return bool(self.kernel.SetInformationJobObject(handle, info_class, info, size))

    def AssignProcessToJobObject(self, job: int, process: int) -> bool:  # noqa: N802
        return bool(self.kernel.AssignProcessToJobObject(job, process))

    def CloseHandle(self, handle: int) -> bool:  # noqa: N802 - Win32 API
        return bool(self.kernel.CloseHandle(handle))


class WindowsJob:
    """A per-process Job Object memory ceiling, killed when its handle closes."""

    def __init__(self, cap_bytes: int, *, api: Any = None) -> None:
        self._api = api if api is not None else _WindowsJobAPI()
        self._handle: Optional[int] = self._api.CreateJobObjectW(None, None)
        if not self._handle:
            raise _windows_error()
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
                raise _windows_error()
        except BaseException:
            self.close()
            raise

    def assign(self, process: Any) -> None:
        if self._handle is None:
            raise RuntimeError("Windows job is already closed")
        process_handle = int(getattr(process, "_handle"))
        if not self._api.AssignProcessToJobObject(self._handle, process_handle):
            raise _windows_error()

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            self._api.CloseHandle(handle)


def parse_cap(text: str) -> int:
    """Parse a positive binary size (bare bytes, K/M/G/T, optional [i]B)."""
    match = _CAP_RE.fullmatch(text.strip())
    if match is None:
        raise UsageError(f"invalid memory cap {text!r}; use a positive size such as 4G or 4096M")
    try:
        value = Decimal(match.group(1)) * _SUFFIXES[match.group(2).upper()]
    except InvalidOperation as exc:
        raise UsageError(f"invalid memory cap {text!r}") from exc
    if not value.is_finite() or value <= 0 or value != value.to_integral_value():
        raise UsageError(f"invalid memory cap {text!r}; the cap must be a positive whole number of bytes")
    return int(value)


def slots_for_ram(ram_bytes: int) -> SlotCounts:
    """Return the highest table row not above this machine's physical RAM."""
    row = RAM_SLOT_TABLE[0]
    for candidate in RAM_SLOT_TABLE:
        if ram_bytes < candidate[0]:
            break
        row = candidate
    return SlotCounts(heavy=row[1], light=row[2])


def plan_job(cap_bytes: int, ram_bytes: int) -> JobPlan:
    """Choose eligible slots and swap policy without touching the filesystem."""
    counts = slots_for_ram(ram_bytes)
    heavy = tuple(f"heavy-{index}" for index in range(1, counts.heavy + 1))
    light = tuple(f"light-{index}" for index in range(1, counts.light + 1))
    exceeds = cap_bytes > ram_bytes
    if exceeds:
        names, required = heavy, counts.heavy
    elif cap_bytes <= LIGHT_CAP_MAX:
        names, required = light + heavy, 1
    elif cap_bytes <= DOUBLE_HEAVY_CAP_MIN:
        names, required = heavy, 1
    else:
        names, required = heavy, min(2, counts.heavy)
    return JobPlan(
        cap_bytes=cap_bytes, slot_names=names, required=required,
        exceeds_ram=exceeds, swap_allowed=exceeds,
    )


def heavy_run_lock_dir(root: Optional[Path] = None) -> Path:
    """The per-user, machine-wide slot directory shared by every VCO project."""
    return (root if root is not None else vct_root_dir()) / "locks" / "heavy-run"


def physical_ram_bytes() -> int:
    """Total physical RAM, not the cgroup allowance of the invoking job."""
    if os.name == "nt":
        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if not _kernel32().GlobalMemoryStatusEx(ctypes.byref(status)):
            raise _windows_error()
        return int(status.ullTotalPhys)
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError) as exc:
        raise RuntimeError("cannot determine physical RAM on this platform") from exc
    if pages <= 0 or page_size <= 0:
        raise RuntimeError("the operating system reported invalid physical RAM")
    return int(pages * page_size)


def _lock_handle(handle: Any, *, blocking: bool) -> bool:
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415 - Windows only

        overlapped = _OVERLAPPED()
        flags = _LOCKFILE_EXCLUSIVE_LOCK | (0 if blocking else _LOCKFILE_FAIL_IMMEDIATELY)
        if _kernel32().LockFileEx(
            msvcrt.get_osfhandle(handle.fileno()), flags, 0, 1, 0, ctypes.byref(overlapped),
        ):
            return True
        error = getattr(ctypes, "get_last_error")()
        if not blocking and error in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
            return False
        raise _windows_error()
    import fcntl  # noqa: PLC0415 - POSIX only

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return True
    except OSError as exc:
        if not blocking and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return False
        raise


def _unlock_handle(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415 - Windows only

        overlapped = _OVERLAPPED()
        _kernel32().UnlockFileEx(
            msvcrt.get_osfhandle(handle.fileno()), 0, 1, 0, ctypes.byref(overlapped),
        )
    else:
        import fcntl  # noqa: PLC0415 - POSIX only

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class _HeldSlot:
    name: str

    def release(self) -> None:
        raise NotImplementedError


class _FileSlot(_HeldSlot):
    def __init__(self, name: str, handle: Any) -> None:
        self.name = name
        self.handle = handle

    @classmethod
    def acquire(cls, directory: Path, name: str, *, blocking: bool) -> Optional["_FileSlot"]:
        handle = open(directory / f"{name}.lock", "a+b")  # noqa: SIM115 - released on close
        try:
            if not _lock_handle(handle, blocking=blocking):
                handle.close()
                return None
            return cls(name, handle)
        except BaseException:
            handle.close()
            raise

    def release(self) -> None:
        try:
            _unlock_handle(self.handle)
        except OSError:
            pass  # close below is the kernel-backed release even after an unlock error
        self.handle.close()


class _HelperSlot(_HeldSlot):
    def __init__(self, name: str, process: subprocess.Popen[bytes]) -> None:
        self.name = name
        self.process = process

    def release(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def _terminate_helper(process: subprocess.Popen[bytes]) -> None:
    if process.stdin is not None:
        try:
            process.stdin.close()
        except OSError:
            pass
    try:
        process.terminate()
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _helper_announces_lock(
    name: str, process: subprocess.Popen[bytes], ready: queue.Queue[tuple[str, subprocess.Popen[bytes], bool]],
) -> None:
    try:
        acquired = process.stdout is not None and process.stdout.read(1) == b"1"
    except OSError:
        acquired = False
    ready.put((name, process, acquired))


def _acquire_any(directory: Path, names: tuple[str, ...]) -> _HeldSlot:
    """Block on all eligible locks at once; cancel every losing helper."""
    ready: queue.Queue[tuple[str, subprocess.Popen[bytes], bool]] = queue.Queue()
    processes: list[subprocess.Popen[bytes]] = []
    try:
        for name in names:
            process = subprocess.Popen(  # noqa: S603 - fixed interpreter/module, data-only lock path
                [sys.executable, "-m", "vco_lib.heavy_run", "--lock-hold", str(directory / f"{name}.lock")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            processes.append(process)
            threading.Thread(
                target=_helper_announces_lock, args=(name, process, ready), daemon=True,
            ).start()
        failures = 0
        while failures < len(names):
            name, process, acquired = ready.get()
            if acquired:
                for other in processes:
                    if other is not process:
                        _terminate_helper(other)
                return _HelperSlot(name, process)
            failures += 1
        raise OSError("no heavy-run lock helper could acquire a slot")
    except BaseException:
        for process in processes:
            _terminate_helper(process)
        raise


def _default_notify(line: str) -> None:
    print(f"vco-heavy-run: {line}", file=sys.stderr, flush=True)


@contextlib.contextmanager
def acquire_slots(
    directory: Path, plan: JobPlan, *, notify: Callable[[str], None] = _default_notify,
) -> Iterator[tuple[str, ...]]:
    """Acquire the plan's slots and release them on every exit, crash included."""
    directory.mkdir(parents=True, exist_ok=True)
    held: list[_HeldSlot] = []
    try:
        if plan.required == 1:
            for name in plan.slot_names:
                slot = _FileSlot.acquire(directory, name, blocking=False)
                if slot is not None:
                    held.append(slot)
                    break
            if not held:
                slot_class = "light or heavy" if plan.slot_names[0].startswith("light-") else "heavy"
                notify(f"waiting for a {slot_class} slot")
                held.append(_acquire_any(directory, plan.slot_names))
        else:
            notified = False
            for name in plan.slot_names[: plan.required]:
                slot = _FileSlot.acquire(directory, name, blocking=False)
                if slot is None:
                    if not notified:
                        notify(f"waiting for {plan.required} heavy slots")
                        notified = True
                    slot = _FileSlot.acquire(directory, name, blocking=True)
                if slot is not None:
                    held.append(slot)
        yield tuple(slot.name for slot in held)
    finally:
        for slot in reversed(held):
            slot.release()


def _lock_hold(path: Path) -> int:
    """Internal helper: hold one lock until the parent closes our stdin."""
    slot = _FileSlot.acquire(path.parent, path.name.removesuffix(".lock"), blocking=True)
    if slot is None:  # pragma: no cover - a blocking take either holds or raises
        return 1
    try:
        try:
            sys.stdout.buffer.write(b"1")
            sys.stdout.buffer.flush()
            sys.stdin.buffer.read()
        except (BrokenPipeError, OSError):
            pass
        return 0
    finally:
        slot.release()


def _systemd_user_available() -> bool:
    executable = shutil.which("systemd-run")
    if executable is None:
        return False
    try:
        probe = subprocess.run(  # noqa: S603 - fixed executable and fixed trivial command
            [executable, "--user", "--scope", "--quiet", "/bin/true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _wait_for_process(process: Any) -> int:
    """Wait for the job and forward Ctrl-C/SIGTERM instead of abandoning it."""
    previous: dict[int, Any] = {}

    def forward(signum: int, _frame: Any) -> None:
        try:
            process.send_signal(signum)
        except (OSError, ValueError):
            pass

    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, forward)
    try:
        returncode = int(process.wait())
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return 128 - returncode if returncode < 0 else returncode


def launch_job(
    command: Sequence[str], plan: JobPlan, *, platform_name: Optional[str] = None,
    popen_factory: Any = None, systemd_available: Optional[Callable[[], bool]] = None,
    windows_job_factory: Optional[Callable[[int], Any]] = None,
) -> int:
    """Launch through the active OS's memory-cap mechanism and return its code."""
    platform_name = sys.platform if platform_name is None else platform_name
    popen = subprocess.Popen if popen_factory is None else popen_factory
    if plan.exceeds_ram:
        print(
            "vco-heavy-run: cap exceeds physical RAM; the job will still run and may swap.",
            file=sys.stderr, flush=True,
        )
    if platform_name == "win32":
        factory = WindowsJob if windows_job_factory is None else windows_job_factory
        job = factory(plan.cap_bytes)
        process = None
        try:
            process = popen(list(command), creationflags=BELOW_NORMAL_PRIORITY_CLASS)
            job.assign(process)
            return _wait_for_process(process)
        except BaseException:
            if process is not None:
                process.kill()
                process.wait()
            raise
        finally:
            job.close()
    if platform_name == "darwin":
        print(
            "vco-heavy-run: memory cap is not enforced on macOS; slot limits still apply.",
            file=sys.stderr, flush=True,
        )
        argv = ["nice", "-n", "10", *command]
    else:
        available = _systemd_user_available if systemd_available is None else systemd_available
        if available():
            argv = [
                "systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={plan.cap_bytes}",
            ]
            if not plan.swap_allowed:
                argv.extend(["-p", "MemorySwapMax=0"])
            argv.extend(["nice", "-n", "10", *command])
        else:
            print(
                "vco-heavy-run: user systemd is unavailable; memory cap is not enforced; slot limits still apply.",
                file=sys.stderr, flush=True,
            )
            argv = ["nice", "-n", "10", *command]
    return _wait_for_process(popen(argv))


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--lock-hold"]:
        if len(args) != 2:
            return 2
        return _lock_hold(Path(args[1]))
    if len(args) < 2:
        print(_USAGE, file=sys.stderr)
        print("vco-heavy-run: a memory cap and a command are required", file=sys.stderr)
        return 2
    try:
        cap = parse_cap(args[0])
    except UsageError as exc:
        print(_USAGE, file=sys.stderr)
        print(f"vco-heavy-run: {exc}", file=sys.stderr)
        return 2
    try:
        plan = plan_job(cap, physical_ram_bytes())
        with acquire_slots(heavy_run_lock_dir(), plan):
            return launch_job(args[1:], plan)
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"vco-heavy-run: ERROR - {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
