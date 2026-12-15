# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Machine-wide, RAM-sized slots and per-OS memory limits for heavy jobs.

The public entry point is ``python -m vco_lib.heavy_run CAP COMMAND...``; the
shipped bash and PowerShell wrappers only resolve VCO's interpreter.

Slot lifetime follows the JOB, not this runner:

- POSIX: the runner takes its slot locks (``flock``), then ``exec``s the job
  (through ``systemd-run --scope`` / ``nice``) with the held lock fds
  inherited. The kernel releases a slot only when the last process sharing
  that open file (the job and every descendant that kept it) exits, so a
  SIGKILL of the runner cannot free a slot under a running job, Ctrl-C and
  SIGTERM reach the job directly (exactly once), and its exit code is the
  runner's. ``systemd-run --scope`` keeps inherited fds open.
- Windows: there is no exec, so the runner stays the job's parent and holds
  the locks; the job runs in a Job Object with KILL_ON_JOB_CLOSE, so it dies
  with the runner and never outlives its slots (``vco_lib.heavy_run_win32``).

Waits block on the locks themselves, never on sleep loops: POSIX waits for
"any of N slots" with one thread per slot blocked in ``flock`` (``exec``
discards the losers), Windows with overlapped ``LockFileEx`` requests and
``WaitForMultipleObjects``.
"""
from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence, Union

from vco_lib import heavy_run_win32 as _win
from vco_lib.heavy_run_win32 import (
    BELOW_NORMAL_PRIORITY_CLASS,
    CREATE_SUSPENDED,
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_JOB_MEMORY,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    CommandNotFound,
    windows_command,
)
from vco_lib.console_text import harden_stdio
from vco_lib.paths import vct_root_dir

__all__ = [
    "BELOW_NORMAL_PRIORITY_CLASS", "CREATE_SUSPENDED", "JOB_OBJECT_EXTENDED_LIMIT_INFORMATION",
    "JOB_OBJECT_LIMIT_JOB_MEMORY", "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE", "CommandNotFound",
    "JobPlan", "Launch", "SlotCounts", "UsageError", "acquire_slots", "announce_plan", "exec_posix",
    "heavy_run_lock_dir", "main", "parse_cap", "physical_ram_bytes", "plan_job", "posix_argv",
    "prepare_launch", "run_windows", "slots_for_ram", "windows_command",
]

GIB = 1024**3
LIGHT_CAP_MAX = 4 * GIB
SINGLE_HEAVY_CAP_MAX = 8 * GIB

#: ONE data table (owner's rows): NOMINAL physical RAM in GiB, heavy slots,
#: light slots. Between rows the lower row applies; the first row covers every
#: machine below 8 GiB.
RAM_SLOT_TABLE: tuple[tuple[int, int, int], ...] = (
    (0, 1, 1),
    (8, 1, 2),
    (16, 2, 2),
    (32, 2, 4),
    (64, 3, 5),
    (128, 5, 10),
    (256, 12, 32),
)
#: The OS reports less than the nominal DIMM size (firmware and kernel
#: reservations: a "64 GB" machine reports ~61.9 GiB, an "8 GB" one ~7.6 GiB).
#: A row applies once reported RAM reaches this fraction of its nominal size.
NOMINAL_RAM_FRACTION = 0.9

#: Lock taken by every job that needs more than one slot (see _acquire).
GATE_NAME = "multi-slot-gate"

_USAGE = "usage: vco-heavy-run <cap> <command...> (cap with a unit: 512M, 4G, 8G, 1.5T)"
_CAP_RE = re.compile(r"^((?:\d+(?:\.\d*)?|\.\d+))\s*([KMGT])(?:I?B)?$", re.IGNORECASE)
_UNITLESS_RE = re.compile(r"^(?:\d+(?:\.\d*)?|\.\d+)\s*B?$", re.IGNORECASE)
_SUFFIXES = {"K": 1024, "M": 1024**2, "G": GIB, "T": 1024**4}


class UsageError(ValueError):
    """A missing, malformed, unitless or non-positive memory cap."""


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


@dataclass(frozen=True)
class Launch:
    """How the job starts: ``posix`` execs ``argv``; ``win32`` runs ``windows_spec``."""

    kind: str
    argv: Optional[tuple[str, ...]]
    windows_spec: Union[list[str], str, None]


# --------------------------------------------------------------------------- #
# Policy                                                                       #
# --------------------------------------------------------------------------- #

def parse_cap(text: str) -> int:
    """Parse a positive binary size with a unit: K/M/G/T, optional ``B``/``iB``.

    A bare number is refused: ``8`` could mean bytes (an instant OOM under
    ``MemoryMax``) or a dropped ``G``; the caller must say which.
    """
    stripped = text.strip()
    if _UNITLESS_RE.fullmatch(stripped):
        raise UsageError(
            f"memory cap {text!r} has no unit; write it with K, M, G or T, for example 4G or 512M",
        )
    match = _CAP_RE.fullmatch(stripped)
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
    """The highest table row whose nominal size this machine's reported RAM reaches."""
    row = RAM_SLOT_TABLE[0]
    for candidate in RAM_SLOT_TABLE:
        if ram_bytes < candidate[0] * GIB * NOMINAL_RAM_FRACTION:
            break
        row = candidate
    return SlotCounts(heavy=row[1], light=row[2])


def plan_job(cap_bytes: int, ram_bytes: int) -> JobPlan:
    """Choose eligible slots and swap policy without touching the filesystem.

    "Exceeds RAM" compares the cap with the RAM the OS reports (not the
    nominal row size): a 64G cap on a machine reporting 61.9 GiB cannot fit in
    memory, so it runs exclusively with swap allowed.
    """
    counts = slots_for_ram(ram_bytes)
    heavy = tuple(f"heavy-{index}" for index in range(1, counts.heavy + 1))
    light = tuple(f"light-{index}" for index in range(1, counts.light + 1))
    exceeds = cap_bytes > ram_bytes
    if exceeds:
        names, required = heavy, counts.heavy
    elif cap_bytes <= LIGHT_CAP_MAX:
        names, required = light + heavy, 1
    elif cap_bytes <= SINGLE_HEAVY_CAP_MAX:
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
    """Total physical RAM as the OS reports it, not the cgroup allowance of the caller."""
    if os.name == "nt":
        return _win.physical_ram_bytes()
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError) as exc:
        raise RuntimeError("cannot determine physical RAM on this platform") from exc
    if pages <= 0 or page_size <= 0:
        raise RuntimeError("the operating system reported invalid physical RAM")
    return int(pages * page_size)


# --------------------------------------------------------------------------- #
# Slot locks                                                                   #
# --------------------------------------------------------------------------- #

class _Lock:
    """One open slot lock file. POSIX: an O_CLOEXEC fd; Windows: an overlapped handle."""

    def __init__(self, directory: Path, name: str) -> None:
        self.name = name
        path = directory / f"{name}.lock"
        if os.name == "nt":
            self.handle = _win.open_lock_handle(path)
        else:
            self.handle = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        self.locked = False

    def try_lock(self) -> bool:
        if os.name == "nt":
            self.locked = _win.try_lock(self.handle)
            return self.locked
        import fcntl  # noqa: PLC0415 - POSIX only

        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise
        self.locked = True
        return True

    def lock_blocking(self) -> None:
        """Block until locked; Ctrl-C raises KeyboardInterrupt on every OS."""
        if os.name == "nt":
            _win.wait_any([self.handle])
        else:
            import fcntl  # noqa: PLC0415 - POSIX only

            fcntl.flock(self.handle, fcntl.LOCK_EX)  # EINTR -> KeyboardInterrupt (PEP 475)
        self.locked = True

    def release(self) -> None:
        """Unlock (if held) and close. Closing alone also releases on POSIX."""
        try:
            if self.locked:
                if os.name == "nt":
                    _win.unlock(self.handle)
                else:
                    import fcntl  # noqa: PLC0415 - POSIX only

                    fcntl.flock(self.handle, fcntl.LOCK_UN)
        except OSError:
            pass  # closing below is the kernel-backed release even after an unlock error
        finally:
            self.locked = False
            if os.name == "nt":
                _win.close_handle(self.handle)
            else:
                os.close(self.handle)


def _posix_wait_any(locks: list[_Lock]) -> _Lock:
    """Block until one of ``locks`` is ours; every other lock is closed or abandoned.

    One daemon thread per lock blocks in ``flock`` (which releases the GIL).
    The first to succeed wins; a later success gives its lock straight back.
    A thread still blocked when the runner execs the job vanishes with the
    old process image and its O_CLOEXEC fd closes, so nothing leaks into the
    job. The main thread's wait is interruptible: Ctrl-C raises
    KeyboardInterrupt here.
    """
    import fcntl  # noqa: PLC0415 - POSIX only

    guard = threading.Lock()
    done = threading.Event()
    state: dict[str, Any] = {"winner": None, "closed": False, "failures": 0, "error": None}

    def wait_for(lock: _Lock) -> None:
        try:
            fcntl.flock(lock.handle, fcntl.LOCK_EX)
        except OSError as exc:
            with guard:
                state["failures"] += 1
                state["error"] = exc
                if state["failures"] == len(locks):
                    done.set()
            os.close(lock.handle)
            return
        with guard:
            if state["winner"] is None and not state["closed"]:
                lock.locked = True
                state["winner"] = lock
                done.set()
                return
        os.close(lock.handle)  # a loser that got its lock late: give it straight back

    for lock in locks:
        threading.Thread(target=wait_for, args=(lock,), name=f"heavy-run-{lock.name}", daemon=True).start()
    try:
        done.wait()
    except BaseException:
        with guard:
            state["closed"] = True
            winner = state["winner"]
        if winner is not None:  # won in the race with Ctrl-C: give it back
            winner.release()
        raise
    with guard:
        state["closed"] = True
        winner = state["winner"]
    if winner is None:
        raise OSError(f"no heavy-run slot lock could be taken: {state['error']}")
    return winner


def _wait_any(locks: list[_Lock]) -> _Lock:
    if os.name == "nt":
        index = _win.wait_any([lock.handle for lock in locks])
        winner = locks[index]
        winner.locked = True
        for lock in locks:
            if lock is not winner:
                lock.release()
        return winner
    if len(locks) == 1:
        try:
            locks[0].lock_blocking()
        except BaseException:
            locks[0].release()
            raise
        return locks[0]
    return _posix_wait_any(locks)


def _default_notify(line: str) -> None:
    print(f"vco-heavy-run: {line}", file=sys.stderr, flush=True)


def _open(directory: Path, names: Sequence[str]) -> list[_Lock]:
    opened: list[_Lock] = []
    try:
        for name in names:
            opened.append(_Lock(directory, name))
    except BaseException:
        for lock in opened:
            lock.release()
        raise
    return opened


def _first_free(locks: list[_Lock]) -> Optional[_Lock]:
    """Take the first free lock without blocking; close every other one."""
    winner: Optional[_Lock] = None
    for lock in locks:
        if winner is None and lock.try_lock():
            winner = lock
        else:
            lock.release()
    return winner


def _gate_is_free(directory: Path) -> bool:
    gate = _Lock(directory, GATE_NAME)
    try:
        return gate.try_lock()
    finally:
        gate.release()


def _pass_gate(directory: Path, notify: Callable[[str], None]) -> None:
    """Wait until no multi-slot job is assembling its set, then go on (holding nothing)."""
    gate = _Lock(directory, GATE_NAME)
    try:
        if not gate.try_lock():
            notify("waiting for a job that needs several heavy slots to start first")
            gate.lock_blocking()
    finally:
        gate.release()


def _acquire_several(directory: Path, plan: JobPlan, notify: Callable[[str], None]) -> list[_Lock]:
    """Multi-slot jobs (above 8G, or above RAM).

    Why a gate: with ``flock`` there is no "take these N locks at once", and
    waiting for the set without holding part of it would need polling. So a
    multi-slot job takes the gate lock first (one such job at a time), then
    blocks on its slots in ascending order, holding the ones it already has.
    While it holds the gate, single-slot heavy jobs pass the gate before
    touching a heavy slot, and light jobs leave heavy slots alone, so no new
    job refills a slot the multi-slot job is waiting for. Its partial set is
    therefore held idle only until the jobs already running on the rest
    finish, instead of indefinitely (flock is not FIFO). Deadlock-free: every
    multi-slot job takes gate then slots in the same order, and single-slot
    jobs never hold a slot while waiting on the gate or another slot.
    """
    gate = _Lock(directory, GATE_NAME)
    held: list[_Lock] = []
    try:
        notified = False
        if not gate.try_lock():
            notify(f"waiting for {plan.required} heavy slots")
            notified = True
            gate.lock_blocking()
        for name in plan.slot_names[: plan.required]:
            lock = _Lock(directory, name)
            if not lock.try_lock():
                if not notified:
                    notify(f"waiting for {plan.required} heavy slots")
                    notified = True
                try:
                    lock.lock_blocking()
                except BaseException:
                    lock.release()
                    raise
            held.append(lock)
        return held
    except BaseException:
        for lock in reversed(held):
            lock.release()
        raise
    finally:
        gate.release()


def _acquire_one(directory: Path, plan: JobPlan, notify: Callable[[str], None]) -> _Lock:
    light = tuple(name for name in plan.slot_names if name.startswith("light-"))
    heavy = tuple(name for name in plan.slot_names if name.startswith("heavy-"))
    if light:
        slot = _first_free(_open(directory, light))
        if slot is not None:
            return slot
        # Heavy slots are a light job's fallback only while no multi-slot job
        # is assembling its set (see _acquire_several).
        if _gate_is_free(directory):
            slot = _first_free(_open(directory, heavy))
            eligible, slot_class = light + heavy, "light or heavy"
        else:
            eligible, slot_class = light, "light"
    else:
        _pass_gate(directory, notify)
        slot = _first_free(_open(directory, heavy))
        eligible, slot_class = heavy, "heavy"
    if slot is not None:
        return slot
    notify(f"waiting for a {slot_class} slot")
    return _wait_any(_open(directory, eligible))


def _acquire(directory: Path, plan: JobPlan, notify: Callable[[str], None]) -> list[_Lock]:
    directory.mkdir(parents=True, exist_ok=True)
    if plan.required > 1:
        return _acquire_several(directory, plan, notify)
    return [_acquire_one(directory, plan, notify)]


def _release(held: Sequence[_Lock]) -> None:
    for lock in reversed(held):
        lock.release()


@contextlib.contextmanager
def acquire_slots(
    directory: Path, plan: JobPlan, *, notify: Callable[[str], None] = _default_notify,
) -> Iterator[tuple[str, ...]]:
    """Acquire the plan's slots for the block and release them on every exit."""
    held = _acquire(directory, plan, notify)
    try:
        yield tuple(lock.name for lock in held)
    finally:
        _release(held)


# --------------------------------------------------------------------------- #
# Launch                                                                       #
# --------------------------------------------------------------------------- #

def _note(line: str) -> None:
    print(f"vco-heavy-run: {line}", file=sys.stderr, flush=True)


def announce_plan(plan: JobPlan) -> None:
    if plan.exceeds_ram:
        _note("cap exceeds physical RAM; the job will still run and may swap.")


def _systemd_user_available(
    *, which: Callable[[str], Optional[str]] = shutil.which, run: Callable[..., Any] = subprocess.run,
    cgroup_root: Path = Path("/sys/fs/cgroup"), uid: Optional[int] = None,
) -> bool:
    """User systemd can start a scope AND the user manager has the memory controller.

    Without ``memory`` delegated to ``user@UID.service`` (cgroup v1 hosts,
    restrictive delegation) a scope starts but ``MemoryMax`` is silently not
    applied, which must be reported as "not enforced". ``true`` is looked up
    on PATH by systemd-run (``/bin/true`` does not exist everywhere, NixOS).
    """
    executable = which("systemd-run")
    if executable is None:
        return False
    uid = os.getuid() if uid is None else uid
    controllers = cgroup_root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service" / "cgroup.controllers"
    try:
        if "memory" not in controllers.read_text(encoding="utf-8").split():
            return False
    except OSError:
        return False
    try:
        probe = run(  # noqa: S603 - fixed executable and fixed trivial command
            [executable, "--user", "--scope", "--quiet", "true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def posix_argv(
    command: Sequence[str], plan: JobPlan, *, platform_name: Optional[str] = None,
    systemd_available: Optional[Callable[[], bool]] = None,
) -> list[str]:
    """The argv the runner execs on Linux/macOS (prints the one-line notes)."""
    platform_name = sys.platform if platform_name is None else platform_name
    if platform_name == "darwin":
        _note("memory cap is not enforced on macOS; slot limits still apply.")
        return ["nice", "-n", "10", *command]
    available = systemd_available if systemd_available is not None else _systemd_user_available
    if available():
        argv = ["systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={plan.cap_bytes}"]
        if not plan.swap_allowed:
            argv.extend(["-p", "MemorySwapMax=0"])
        argv.extend(["nice", "-n", "10", *command])
        return argv
    _note("user systemd (with the memory controller) is unavailable; memory cap is not enforced; "
          "slot limits still apply.")
    return ["nice", "-n", "10", *command]


def prepare_launch(command: Sequence[str], plan: JobPlan) -> Launch:
    """Everything that may fail or probe BEFORE a slot is taken."""
    if sys.platform == "win32":
        return Launch(kind="win32", argv=None, windows_spec=windows_command(command))
    return Launch(kind="posix", argv=tuple(posix_argv(command, plan)), windows_spec=None)


def exec_posix(
    argv: Sequence[str], held_fds: Sequence[int], *, execvp: Callable[[str, list[str]], Any] = os.execvp,
) -> None:
    """Replace the runner with the job; the held slot fds stay open in the job."""
    for fd in held_fds:
        os.set_inheritable(fd, True)
    # Python ignores SIGPIPE (and SIGXFSZ); an ignored disposition survives
    # exec, so give the job the defaults a shell would.
    for name in ("SIGPIPE", "SIGXFSZ"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, signal.SIG_DFL)
    sys.stdout.flush()
    sys.stderr.flush()
    execvp(argv[0], list(argv))


def _wait_windows(process: Any) -> int:
    """Wait for the job. Console Ctrl-C reaches the job directly (once); the runner ignores it."""
    previous: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGINT", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is not None:
                previous[signum] = signal.signal(signum, lambda *_args: None)
    try:
        return int(process.wait())
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run_windows(
    spec: Union[list[str], str], plan: JobPlan, *, popen: Any = None,
    job_factory: Optional[Callable[[int], Any]] = None, resume: Optional[Callable[[Any], None]] = None,
) -> int:
    """Start suspended, put into the memory-limited Job Object, then resume.

    No instruction of the job (or a child it would spawn) runs before it is in
    the job, so nothing escapes the cap or kill-on-close.
    """
    popen = subprocess.Popen if popen is None else popen
    factory = _win.WindowsJob if job_factory is None else job_factory
    resume = _win.resume_suspended_process if resume is None else resume
    job = factory(plan.cap_bytes)
    process = None
    try:
        process = popen(spec, creationflags=BELOW_NORMAL_PRIORITY_CLASS | CREATE_SUSPENDED)
        job.assign(process)
        resume(process)
        return _wait_windows(process)
    except BaseException:
        if process is not None:
            process.kill()
            process.wait()
        raise
    finally:
        job.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    harden_stdio()
    args = list(sys.argv[1:] if argv is None else argv)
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
    command = args[1:]
    try:
        plan = plan_job(cap, physical_ram_bytes())
        announce_plan(plan)
        launch = prepare_launch(command, plan)
        held = _acquire(heavy_run_lock_dir(), plan, _default_notify)
        try:
            if launch.kind == "posix" and launch.argv is not None:
                exec_posix(launch.argv, [lock.handle for lock in held])
                raise OSError(f"exec of {launch.argv[0]} returned")  # pragma: no cover - exec never returns
            if launch.windows_spec is None:
                raise RuntimeError(f"no launch for platform kind {launch.kind!r}")
            return run_windows(launch.windows_spec, plan)
        finally:
            _release(held)
    except CommandNotFound as exc:
        print(f"vco-heavy-run: command not found: {exc.name}", file=sys.stderr)
        return 127
    except KeyboardInterrupt:
        return 130
    except FileNotFoundError as exc:
        print(f"vco-heavy-run: ERROR - {exc}", file=sys.stderr)
        return 127
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"vco-heavy-run: ERROR - {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
