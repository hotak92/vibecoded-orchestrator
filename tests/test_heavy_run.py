# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Contract tests for the machine-wide RAM-sized heavy-job runner.

Three layers:
- pure policy (RAM table, thresholds, cap parsing, command resolution);
- lock behaviour with real lock files in ``tmp_path`` and threads;
- real processes: on POSIX the runner is started as a subprocess (user systemd
  forced off) and killed / interrupted; on Windows the real Job Object,
  ``LockFileEx`` and suspended-create calls run (``skipif`` elsewhere). CI runs
  this file on windows-latest and macos-latest (installer-smoke.yml).
"""
from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from tests.common.child_env import child_env
from tests.common.wrapper_staging import stage_scripts
from vco_lib import heavy_run

GIB = 1024**3
REPO = Path(__file__).resolve().parent.parent
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX runner semantics")
WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="real Win32 calls")


# --------------------------------------------------------------------------- #
# Pure policy                                                                  #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("ram", "heavy", "light"),
    [
        (1, 1, 1),
        (6 * GIB, 1, 1),
        (8 * GIB, 1, 2),
        (16 * GIB, 2, 2),
        (32 * GIB, 2, 4),
        (64 * GIB, 3, 5),
        (128 * GIB, 5, 10),
        (256 * GIB, 12, 32),
        (512 * GIB, 12, 32),
    ],
)
def test_ram_table_rows_at_nominal_sizes(ram: int, heavy: int, light: int) -> None:
    counts = heavy_run.slots_for_ram(ram)
    assert (counts.heavy, counts.light) == (heavy, light)


@pytest.mark.parametrize(
    ("reported_gib", "heavy", "light"),
    [
        # What real machines report: firmware/kernel reservations keep the OS
        # figure below the nominal DIMM size, and the owner's table is nominal.
        (7.6, 1, 2),
        (15.5, 2, 2),
        (31.2, 2, 4),
        (61.88, 3, 5),
        (125.7, 5, 10),
        (251, 12, 32),
        # Clearly below a row (more than 10 % short) stays on the lower row.
        (7.0, 1, 1),
        (14.0, 1, 2),
        (57.0, 2, 4),
    ],
)
def test_reported_ram_maps_to_the_nominal_row(reported_gib: float, heavy: int, light: int) -> None:
    counts = heavy_run.slots_for_ram(int(reported_gib * GIB))
    assert (counts.heavy, counts.light) == (heavy, light)


def test_cap_above_reported_ram_counts_as_exceeding_ram() -> None:
    # A 64G cap on a "64 GB" machine reporting 61.88 GiB cannot fit in RAM;
    # it is deliberately planned as an above-RAM job (all heavy slots, swap).
    plan = heavy_run.plan_job(64 * GIB, int(61.88 * GIB))
    assert plan.exceeds_ram and plan.swap_allowed
    assert plan.slot_names == ("heavy-1", "heavy-2", "heavy-3")
    assert plan.required == 3


@pytest.mark.parametrize(
    ("cap", "ram", "expected_slots", "required", "exceeds"),
    [
        (4 * GIB, 32 * GIB, ("light-1", "light-2", "light-3", "light-4", "heavy-1", "heavy-2"), 1, False),
        (4 * GIB + 1, 32 * GIB, ("heavy-1", "heavy-2"), 1, False),
        (8 * GIB, 32 * GIB, ("heavy-1", "heavy-2"), 1, False),
        (8 * GIB + 1, 32 * GIB, ("heavy-1", "heavy-2"), 2, False),
        (8 * GIB + 1, 12 * GIB, ("heavy-1",), 1, False),
        (33 * GIB, 32 * GIB, ("heavy-1", "heavy-2"), 2, True),
        (129 * GIB, 128 * GIB, ("heavy-1", "heavy-2", "heavy-3", "heavy-4", "heavy-5"), 5, True),
    ],
)
def test_cap_thresholds_and_slot_choice(
    cap: int, ram: int, expected_slots: tuple[str, ...], required: int, exceeds: bool,
) -> None:
    plan = heavy_run.plan_job(cap, ram)
    assert plan.slot_names == expected_slots
    assert plan.required == required
    assert plan.exceeds_ram is exceeds
    assert plan.swap_allowed is exceeds


@pytest.mark.parametrize(
    ("text", "expected"),
    [("4G", 4 * GIB), ("4096M", 4 * GIB), ("4GiB", 4 * GIB), ("4gb", 4 * GIB), ("1.5G", 3 * GIB // 2),
     ("1T", 1024 * GIB), ("2097152K", 2 * GIB)],
)
def test_cap_parser_accepts_binary_memory_sizes(text: str, expected: int) -> None:
    assert heavy_run.parse_cap(text) == expected


@pytest.mark.parametrize(
    "text",
    # A unitless cap is ambiguous (bytes? the reference read it as bytes, so a
    # dropped unit became an instant OOM): it is a usage error.
    ["", "nope", "-1G", "0G", "1.2.3G", "NaN", "4P", "4096", "8", "1073741824", "4B"],
)
def test_cap_parser_rejects_missing_unitless_or_unparseable_values(text: str) -> None:
    with pytest.raises(heavy_run.UsageError):
        heavy_run.parse_cap(text)


@pytest.mark.parametrize("argv", [[], ["4G"], ["bad", "true"], ["8", "cargo", "build"]])
def test_usage_errors_exit_2_with_a_clear_message(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert heavy_run.main(argv) == 2
    err = capsys.readouterr().err
    assert "usage: vco-heavy-run <cap>" in err
    assert "vco-heavy-run:" in err


def test_unitless_cap_message_names_the_missing_unit(capsys: pytest.CaptureFixture[str]) -> None:
    assert heavy_run.main(["4096", "true"]) == 2
    assert "unit" in capsys.readouterr().err


def test_there_is_no_public_lock_hold_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The old helper mode locked any path a caller named; it no longer exists.
    assert heavy_run.main(["--lock-hold", str(tmp_path / "x.lock")]) == 2
    assert not (tmp_path / "x.lock").exists()


# --------------------------------------------------------------------------- #
# Lock behaviour (real lock files, threads; deterministic events, no timing)  #
# --------------------------------------------------------------------------- #

class _Notices:
    """notify() sink that signals an Event so tests wait on it, not on time."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.event = threading.Event()

    def __call__(self, line: str) -> None:
        self.lines.append(line)
        self.event.set()

    def wait(self) -> None:
        assert self.event.wait(timeout=20), "the runner never reported that it is waiting"


def _lock_worker(
    directory: Path, plan: Any, acquired: queue.Queue[tuple[str, ...]], release: threading.Event,
    notify: Callable[[str], None],
) -> None:
    with heavy_run.acquire_slots(directory, plan, notify=notify) as held:
        acquired.put(held)
        assert release.wait(timeout=30), "test worker was not released"


def _start_worker(
    directory: Path, plan: Any, acquired: queue.Queue[tuple[str, ...]], release: threading.Event,
    notify: Callable[[str], None] = lambda _line: None,
) -> threading.Thread:
    thread = threading.Thread(
        target=_lock_worker, args=(directory, plan, acquired, release, notify), daemon=True,
    )
    thread.start()
    return thread


def _join(*threads: threading.Thread) -> None:
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()


def test_two_concurrent_light_jobs_take_two_light_slots(tmp_path: Path) -> None:
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    plan = heavy_run.plan_job(4 * GIB, 32 * GIB)
    threads = [_start_worker(tmp_path, plan, acquired, release) for _ in range(2)]
    first = acquired.get(timeout=20)
    second = acquired.get(timeout=20)
    assert {first, second} == {("light-1",), ("light-2",)}
    release.set()
    _join(*threads)


def test_third_light_job_uses_a_heavy_slot_when_lights_are_full(tmp_path: Path) -> None:
    plan = heavy_run.plan_job(4 * GIB, 16 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    with heavy_run.acquire_slots(tmp_path, plan), heavy_run.acquire_slots(tmp_path, plan):
        thread = _start_worker(tmp_path, plan, acquired, release)
        assert acquired.get(timeout=20) == ("heavy-1",)
    release.set()
    _join(thread)


def test_light_job_blocks_on_all_eligible_locks_until_a_heavy_slot_frees(tmp_path: Path) -> None:
    light_plan = heavy_run.plan_job(4 * GIB, 8 * GIB)
    heavy_plan = heavy_run.plan_job(6 * GIB, 8 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    notices = _Notices()
    with heavy_run.acquire_slots(tmp_path, light_plan), heavy_run.acquire_slots(tmp_path, light_plan):
        with heavy_run.acquire_slots(tmp_path, heavy_plan):
            thread = _start_worker(tmp_path, light_plan, acquired, release, notices)
            notices.wait()
            # Every eligible slot is held by this test, so nothing can be acquired.
            assert acquired.empty()
            assert any("light or heavy" in line and "waiting" in line for line in notices.lines)
        assert acquired.get(timeout=20) == ("heavy-1",)
        release.set()
        _join(thread)


def test_large_job_waits_then_takes_two_heavy_slots_in_order(tmp_path: Path) -> None:
    one_heavy = heavy_run.plan_job(6 * GIB, 32 * GIB)
    two_heavy = heavy_run.plan_job(9 * GIB, 32 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    notices = _Notices()
    with heavy_run.acquire_slots(tmp_path, one_heavy):
        thread = _start_worker(tmp_path, two_heavy, acquired, release, notices)
        notices.wait()
        assert acquired.empty()
        assert any("2 heavy slots" in line and "waiting" in line for line in notices.lines)
    assert acquired.get(timeout=20) == ("heavy-1", "heavy-2")
    release.set()
    _join(thread)


def test_two_large_jobs_do_not_deadlock(tmp_path: Path) -> None:
    plan = heavy_run.plan_job(9 * GIB, 32 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    threads = [_start_worker(tmp_path, plan, acquired, release) for _ in range(2)]
    assert acquired.get(timeout=20) == ("heavy-1", "heavy-2")
    release.set()
    assert acquired.get(timeout=20) == ("heavy-1", "heavy-2")
    _join(*threads)


def test_above_ram_job_waits_for_all_heavy_slots(tmp_path: Path) -> None:
    ordinary = heavy_run.plan_job(9 * GIB, 64 * GIB)
    huge = heavy_run.plan_job(65 * GIB, 64 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    notices = _Notices()
    with heavy_run.acquire_slots(tmp_path, ordinary):
        thread = _start_worker(tmp_path, huge, acquired, release, notices)
        notices.wait()
        assert acquired.empty()
    assert acquired.get(timeout=20) == ("heavy-1", "heavy-2", "heavy-3")
    release.set()
    _join(thread)


def test_single_heavy_job_does_not_overtake_a_waiting_multi_slot_job(tmp_path: Path) -> None:
    """L1: while a multi-slot job waits, a new heavy job may not take a free heavy slot."""
    ram = 64 * GIB  # 3 heavy slots
    single = heavy_run.plan_job(6 * GIB, ram)
    huge = heavy_run.plan_job(65 * GIB, ram)
    big_acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    late_acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    big_release, late_release, x_release = threading.Event(), threading.Event(), threading.Event()
    x_acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    # X runs on heavy-2 (heavy-1 is held by the test while X starts).
    with heavy_run.acquire_slots(tmp_path, single) as first:
        assert first == ("heavy-1",)
        x = _start_worker(tmp_path, single, x_acquired, x_release)
        assert x_acquired.get(timeout=20) == ("heavy-2",)
    big_notices = _Notices()
    big = _start_worker(tmp_path, huge, big_acquired, big_release, big_notices)
    big_notices.wait()  # holds heavy-1, blocked on heavy-2; heavy-3 is free
    late_notices = _Notices()
    late = _start_worker(tmp_path, single, late_acquired, late_release, late_notices)
    late_notices.wait()  # the late job must queue behind the multi-slot job
    assert late_acquired.empty()
    x_release.set()
    assert big_acquired.get(timeout=20) == ("heavy-1", "heavy-2", "heavy-3")
    assert late_acquired.empty()
    big_release.set()
    assert late_acquired.get(timeout=20) in {("heavy-1",), ("heavy-2",), ("heavy-3",)}
    late_release.set()
    _join(x, big, late)


def test_light_job_does_not_take_a_heavy_slot_a_multi_slot_job_waits_for(tmp_path: Path) -> None:
    """L1: with every light slot busy and a multi-slot job waiting, a light job waits for a light slot."""
    ram = 64 * GIB  # 3 heavy, 5 light
    light = heavy_run.plan_job(GIB, ram)
    single = heavy_run.plan_job(6 * GIB, ram)
    huge = heavy_run.plan_job(65 * GIB, ram)
    x_acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    big_acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    l_acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    x_release, big_release, l_release = threading.Event(), threading.Event(), threading.Event()
    with heavy_run.acquire_slots(tmp_path, single) as first:
        assert first == ("heavy-1",)
        x = _start_worker(tmp_path, single, x_acquired, x_release)
        assert x_acquired.get(timeout=20) == ("heavy-2",)
    lights = [heavy_run.acquire_slots(tmp_path, light) for _ in range(5)]
    held = [cm.__enter__() for cm in lights]
    assert sorted(held) == [(f"light-{i}",) for i in range(1, 6)]
    big_notices = _Notices()
    big = _start_worker(tmp_path, huge, big_acquired, big_release, big_notices)
    big_notices.wait()
    l_notices = _Notices()
    late = _start_worker(tmp_path, light, l_acquired, l_release, l_notices)
    l_notices.wait()
    assert l_acquired.empty()  # heavy-3 is free, but reserved for the waiting multi-slot job
    x_release.set()
    assert big_acquired.get(timeout=20) == ("heavy-1", "heavy-2", "heavy-3")
    lights[2].__exit__(None, None, None)
    assert l_acquired.get(timeout=20) == ("light-3",)
    for index, cm in enumerate(lights):
        if index != 2:
            cm.__exit__(None, None, None)
    big_release.set()
    l_release.set()
    _join(x, big, late)


def test_locks_live_under_the_shared_vct_state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    assert heavy_run.heavy_run_lock_dir() == tmp_path / "locks" / "heavy-run"


def test_a_crashing_job_releases_its_slot(tmp_path: Path) -> None:
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    with pytest.raises(RuntimeError, match="job crashed"):
        with heavy_run.acquire_slots(tmp_path, plan) as held:
            assert held == ("heavy-1",)
            raise RuntimeError("job crashed")
    with heavy_run.acquire_slots(tmp_path, plan) as held:
        assert held == ("heavy-1",)


# --------------------------------------------------------------------------- #
# POSIX launch argv and real-process lifetime                                 #
# --------------------------------------------------------------------------- #

def test_linux_systemd_argv_enforces_cap_and_zero_swap() -> None:
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    argv = heavy_run.posix_argv(["tool", "arg"], plan, platform_name="linux", systemd_available=lambda: True)
    assert argv == [
        "systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={6 * GIB}",
        "-p", "MemorySwapMax=0", "nice", "-n", "10", "tool", "arg",
    ]


def test_linux_above_ram_allows_swap() -> None:
    plan = heavy_run.plan_job(33 * GIB, 32 * GIB)
    argv = heavy_run.posix_argv(["tool"], plan, platform_name="linux", systemd_available=lambda: True)
    assert f"MemoryMax={33 * GIB}" in argv
    assert "MemorySwapMax=0" not in argv


def test_above_ram_job_prints_one_swap_line(capsys: pytest.CaptureFixture[str]) -> None:
    heavy_run.announce_plan(heavy_run.plan_job(33 * GIB, 32 * GIB))
    err = capsys.readouterr().err
    assert "exceeds physical RAM" in err and "may swap" in err
    assert len(err.splitlines()) == 1
    heavy_run.announce_plan(heavy_run.plan_job(GIB, 32 * GIB))
    assert capsys.readouterr().err == ""


def test_linux_without_user_systemd_runs_niced_but_uncapped(capsys: pytest.CaptureFixture[str]) -> None:
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    argv = heavy_run.posix_argv(["tool"], plan, platform_name="linux", systemd_available=lambda: False)
    assert argv == ["nice", "-n", "10", "tool"]
    err = capsys.readouterr().err
    assert "cap is not enforced" in err
    assert len(err.splitlines()) == 1


def test_macos_runs_slots_only_at_nice_10(capsys: pytest.CaptureFixture[str]) -> None:
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    assert heavy_run.posix_argv(["tool"], plan, platform_name="darwin") == ["nice", "-n", "10", "tool"]
    assert "cap is not enforced" in capsys.readouterr().err


def test_exec_posix_hands_the_held_lock_fds_to_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fd = os.open(tmp_path / "slot.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0))
    calls: list[tuple[str, list[str], bool]] = []
    # Record (never apply) the signal resets: applying SIGPIPE=SIG_DFL here
    # would let a later test's broken pipe kill the whole pytest process.
    resets: list[tuple[int, Any]] = []
    monkeypatch.setattr(heavy_run.signal, "signal", lambda signum, handler: resets.append((signum, handler)))

    def fake_exec(file: str, argv: list[str]) -> None:
        calls.append((file, argv, os.get_inheritable(fd)))

    try:
        assert not os.get_inheritable(fd)
        heavy_run.exec_posix(["nice", "-n", "10", "tool"], [fd], execvp=fake_exec)
        assert calls == [("nice", ["nice", "-n", "10", "tool"], True)]
        if hasattr(signal, "SIGPIPE"):
            assert (signal.SIGPIPE, signal.SIG_DFL) in resets
    finally:
        os.close(fd)


class _FakeRun:
    def __init__(self, returncode: int) -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode

    def __call__(self, argv: list[str], **_kwargs: Any) -> Any:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode)


def _cgroup_root(tmp_path: Path, uid: int, controllers: str) -> Path:
    service = tmp_path / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
    service.mkdir(parents=True)
    (service / "cgroup.controllers").write_text(controllers + "\n", encoding="utf-8")
    return tmp_path


def test_systemd_probe_runs_true_from_path_and_requires_the_memory_controller(tmp_path: Path) -> None:
    run = _FakeRun(0)
    root = _cgroup_root(tmp_path / "ok", 1000, "cpu memory pids")
    assert heavy_run._systemd_user_available(
        which=lambda _name: "/usr/bin/systemd-run", run=run, cgroup_root=root, uid=1000,
    )
    assert run.calls == [["/usr/bin/systemd-run", "--user", "--scope", "--quiet", "true"]]
    no_memory = _cgroup_root(tmp_path / "nomem", 1000, "cpu pids")
    assert not heavy_run._systemd_user_available(
        which=lambda _name: "/usr/bin/systemd-run", run=_FakeRun(0), cgroup_root=no_memory, uid=1000,
    )
    assert not heavy_run._systemd_user_available(
        which=lambda _name: "/usr/bin/systemd-run", run=_FakeRun(0), cgroup_root=tmp_path / "missing", uid=1000,
    )
    assert not heavy_run._systemd_user_available(
        which=lambda _name: "/usr/bin/systemd-run", run=_FakeRun(1), cgroup_root=root, uid=1000,
    )
    assert not heavy_run._systemd_user_available(
        which=lambda _name: None, run=_FakeRun(0), cgroup_root=root, uid=1000,
    )


_DRIVER = (
    "import sys\n"
    "from vco_lib import heavy_run as h\n"
    "h._systemd_user_available = lambda *a, **k: False\n"
    "sys.exit(h.main(sys.argv[1:]))\n"
)


def _start_runner(state_dir: Path, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - test driver
        [sys.executable, "-c", _DRIVER, *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=child_env(VCT_STATE_DIR=str(state_dir), PYTHONUNBUFFERED="1"),
        start_new_session=True,
    )


def _readline(stream: Any, *, contains: str, timeout: float = 30) -> str:
    """Read lines until one contains the text; fail (not hang) after the timeout."""
    out: queue.Queue[str] = queue.Queue()

    def pump() -> None:
        for line in stream:
            out.put(line)
            if contains in line:
                return
        out.put("")

    threading.Thread(target=pump, daemon=True).start()
    seen: list[str] = []
    while True:
        try:
            line = out.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(f"no line containing {contains!r}; saw {seen!r}") from None
        if not line:
            raise AssertionError(f"stream ended without {contains!r}; saw {seen!r}")
        seen.append(line)
        if contains in line:
            return line


def _try_lock(path: Path) -> bool:
    import fcntl  # noqa: PLC0415 - POSIX only

    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    os.close(fd)
    return True


def _becomes_free_within(path: Path, timeout: float) -> bool:
    import fcntl  # noqa: PLC0415 - POSIX only

    got = threading.Event()

    def take() -> None:
        fd = os.open(path, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            got.set()
        finally:
            os.close(fd)

    threading.Thread(target=take, daemon=True).start()
    return got.wait(timeout=timeout)


class _HeldLocks:
    """Hold named slot locks from the test process (independent of the module)."""

    def __init__(self, directory: Path, names: tuple[str, ...]) -> None:
        import fcntl  # noqa: PLC0415 - POSIX only

        directory.mkdir(parents=True, exist_ok=True)
        self.fds: dict[str, int] = {}
        for name in names:
            fd = os.open(directory / f"{name}.lock", os.O_RDWR | os.O_CREAT)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.fds[name] = fd

    def release(self, name: str) -> None:
        os.close(self.fds.pop(name))

    def release_all(self) -> None:
        for name in list(self.fds):
            self.release(name)


def _children(pid: int) -> list[int]:
    """Direct children of ``pid`` (Linux /proc; elsewhere ``ps``)."""
    task_dir = Path(f"/proc/{pid}/task")
    if task_dir.is_dir():
        found: list[int] = []
        for task in task_dir.iterdir():
            text = (task / "children").read_text(encoding="utf-8").split()
            found.extend(int(child) for child in text)
        return sorted(found)
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=True).stdout
    return sorted(int(cpid) for cpid, ppid in (line.split() for line in out.splitlines()) if int(ppid) == pid)


@pytest.fixture
def lock_state(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    state = tmp_path / "state"
    yield state, state / "locks" / "heavy-run"


def _kill_quietly(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@POSIX_ONLY
def test_job_exit_code_is_returned(lock_state: tuple[Path, Path]) -> None:
    state, _locks = lock_state
    proc = _start_runner(state, "1G", "sh", "-c", "exit 7")
    proc.communicate(timeout=60)
    assert proc.returncode == 7


@POSIX_ONLY
def test_slot_stays_held_while_the_job_lives_even_if_the_runner_is_sigkilled(
    lock_state: tuple[Path, Path],
) -> None:
    """M1: the lock belongs to the job (inherited fd), not to the runner."""
    state, locks = lock_state
    proc = _start_runner(state, "1G", "sh", "-c", 'sleep 120 & echo "child $!"; wait')
    child = int(_readline(proc.stdout, contains="child").split()[1])
    try:
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        assert not _try_lock(locks / "light-1.lock"), "slot freed while the job's process still runs"
    finally:
        _kill_quietly(child)
    assert _becomes_free_within(locks / "light-1.lock", 30)


@POSIX_ONLY
def test_ctrl_c_while_waiting_exits_130_without_tracebacks(lock_state: tuple[Path, Path]) -> None:
    """M2: a terminal Ctrl-C (SIGINT to the whole group) while waiting is quiet."""
    state, locks = lock_state
    plan = heavy_run.plan_job(GIB, heavy_run.physical_ram_bytes())
    held = _HeldLocks(locks, plan.slot_names)
    try:
        proc = _start_runner(state, "1G", "true")
        _readline(proc.stderr, contains="waiting")
        # The line is printed just before the wait starts; let every waiter
        # (thread or helper process) reach its blocking call. The outcome must
        # not depend on this delay, it only makes the interrupt land mid-wait.
        time.sleep(1.0)
        # L2/L3: the wait spawns no helper processes (no interpreter per slot,
        # nothing left to orphan if the runner is killed).
        assert _children(proc.pid) == []
        os.killpg(proc.pid, signal.SIGINT)
        _out, err = proc.communicate(timeout=60)
    finally:
        held.release_all()
    assert proc.returncode == 130
    assert "Traceback" not in err and "KeyboardInterrupt" not in err


@POSIX_ONLY
def test_ctrl_c_does_not_release_the_slot_while_the_job_still_runs(lock_state: tuple[Path, Path]) -> None:
    """M2: after a group SIGINT the slot stays held until the job itself ends."""
    state, locks = lock_state
    plan = heavy_run.plan_job(GIB, heavy_run.physical_ram_bytes())
    held = _HeldLocks(locks, plan.slot_names)
    proc = _start_runner(state, "1G", "sh", "-c", "trap '' INT; echo started; sleep 120")
    try:
        _readline(proc.stderr, contains="waiting")
        freed = plan.slot_names[0]
        held.release(freed)
        _readline(proc.stdout, contains="started")
        os.killpg(proc.pid, signal.SIGINT)
        assert not _becomes_free_within(locks / f"{freed}.lock", 1.0)
        assert proc.poll() is None
    finally:
        held.release_all()
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=60)


@POSIX_ONLY
def test_ctrl_c_reaches_the_job_exactly_once(lock_state: tuple[Path, Path]) -> None:
    """L8: the tty delivers SIGINT to the job; the runner must not add a second one."""
    state, _locks = lock_state
    job = (
        "import signal, time\n"
        "count = [0]\n"
        "signal.signal(signal.SIGINT, lambda *_: count.__setitem__(0, count[0] + 1))\n"
        "print('started', flush=True)\n"
        "time.sleep(1.5)\n"
        "print('count', count[0], flush=True)\n"
    )
    proc = _start_runner(state, "1G", sys.executable, "-c", job)
    _readline(proc.stdout, contains="started")
    os.killpg(proc.pid, signal.SIGINT)
    out, _err = proc.communicate(timeout=60)
    assert "count 1" in out, out


# --------------------------------------------------------------------------- #
# Windows (seams everywhere; real Win32 calls under WINDOWS_ONLY)             #
# --------------------------------------------------------------------------- #

class FakeProcess:
    def __init__(self, returncode: int = 0, handle: int = 456, pid: int = 4242) -> None:
        self.returncode = returncode
        self._handle = handle
        self.pid = pid
        self.killed = False

    def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


class _Recorder:
    def __init__(self) -> None:
        self.events: list[Any] = []


class FakeWindowsJob:
    def __init__(self, recorder: _Recorder) -> None:
        self.recorder = recorder
        self.cap = 0
        self.closed = False

    def assign(self, process: FakeProcess) -> None:
        self.recorder.events.append(("assign", process.pid))

    def close(self) -> None:
        self.closed = True
        self.recorder.events.append(("close",))


def _windows_seams(recorder: _Recorder, returncode: int = 0) -> dict[str, Any]:
    job = FakeWindowsJob(recorder)

    def job_factory(cap: int) -> FakeWindowsJob:
        job.cap = cap
        recorder.events.append(("job", cap))
        return job

    process = FakeProcess(returncode)

    def popen(spec: Any, **kwargs: Any) -> FakeProcess:
        recorder.events.append(("popen", spec, kwargs.get("creationflags")))
        return process

    def resume(proc: FakeProcess) -> None:
        recorder.events.append(("resume", proc.pid))

    return {"job_factory": job_factory, "popen": popen, "resume": resume, "job": job, "process": process}


def test_windows_creates_suspended_assigns_then_resumes() -> None:
    """M3: no window in which the job (or a child it spawns) runs outside the Job Object."""
    recorder = _Recorder()
    seams = _windows_seams(recorder, returncode=5)
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    rc = heavy_run.run_windows(
        ["C:\\tools\\tool.exe", "arg"], plan,
        popen=seams["popen"], job_factory=seams["job_factory"], resume=seams["resume"],
    )
    assert rc == 5
    flags = heavy_run.BELOW_NORMAL_PRIORITY_CLASS | heavy_run.CREATE_SUSPENDED
    assert recorder.events == [
        ("job", 6 * GIB),
        ("popen", ["C:\\tools\\tool.exe", "arg"], flags),
        ("assign", 4242),
        ("resume", 4242),
        ("close",),
    ]


def test_windows_kills_the_suspended_process_when_assignment_fails() -> None:
    recorder = _Recorder()
    seams = _windows_seams(recorder)

    def failing_assign(_process: FakeProcess) -> None:
        raise OSError(5, "Access is denied")

    seams["job"].assign = failing_assign
    plan = heavy_run.plan_job(GIB, 32 * GIB)
    with pytest.raises(OSError):
        heavy_run.run_windows(
            ["tool.exe"], plan, popen=seams["popen"], job_factory=seams["job_factory"], resume=seams["resume"],
        )
    assert seams["process"].killed
    assert ("resume", 4242) not in recorder.events
    assert seams["job"].closed


def _which_from(table: dict[str, str]) -> Callable[[str], str | None]:
    return lambda name: table.get(name)


def test_windows_command_resolution_uses_pathext_and_cmd_for_batch_files() -> None:
    """M5: npm/npx (.cmd) and *.bat start through cmd.exe; .exe starts directly."""
    which = _which_from({
        "npm": "C:\\node\\npm.CMD",
        "build.bat": "C:\\repo\\build.bat",
        "cargo": "C:\\cargo\\bin\\cargo.exe",
    })
    comspec = "C:\\Windows\\System32\\cmd.exe"
    assert heavy_run.windows_command(["cargo", "test"], which=which, comspec=comspec) == [
        "C:\\cargo\\bin\\cargo.exe", "test",
    ]
    assert heavy_run.windows_command(["npm", "run", "a b"], which=which, comspec=comspec) == (
        '"C:\\Windows\\System32\\cmd.exe" /d /s /c ""C:\\node\\npm.CMD" run "a b""'
    )
    assert heavy_run.windows_command(["build.bat"], which=which, comspec=comspec) == (
        '"C:\\Windows\\System32\\cmd.exe" /d /s /c ""C:\\repo\\build.bat""'
    )
    with pytest.raises(heavy_run.CommandNotFound):
        heavy_run.windows_command(["nosuchtool"], which=which, comspec=comspec)


def test_command_not_found_exits_127(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def not_found(_command: Any, _plan: Any) -> Any:
        raise heavy_run.CommandNotFound("nosuchtool")

    monkeypatch.setattr(heavy_run, "prepare_launch", not_found)
    assert heavy_run.main(["1G", "nosuchtool"]) == 127
    assert "command not found: nosuchtool" in capsys.readouterr().err


class _FakeKernel:
    def __init__(self, create_result: Any) -> None:
        self.create_result = create_result

    def CreateJobObjectW(self, _attrs: Any, _name: Any) -> Any:  # noqa: N802 - Win32 spelling
        return self.create_result


def test_create_job_object_failure_is_an_oserror_not_a_type_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """M4: CreateJobObjectW returns NULL (None through ctypes) on failure."""
    from vco_lib import heavy_run_win32  # noqa: PLC0415

    monkeypatch.setattr(heavy_run_win32, "_last_error", lambda: 1455)
    api = heavy_run_win32._WindowsJobAPI(kernel=_FakeKernel(None))
    assert api.CreateJobObjectW(None, None) == 0
    with pytest.raises(OSError, match="Job Object"):
        heavy_run_win32.WindowsJob(GIB, api=api)


def test_job_object_failure_reaches_the_user_as_one_error_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    from vco_lib import heavy_run_win32  # noqa: PLC0415

    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(heavy_run_win32, "_last_error", lambda: 1455)

    def failing_launch(_command: Any, _plan: Any) -> Any:
        return heavy_run.Launch(kind="win32", argv=None, windows_spec=["tool.exe"])

    def failing_run(spec: Any, plan: Any, **_kwargs: Any) -> int:
        api = heavy_run_win32._WindowsJobAPI(kernel=_FakeKernel(None))
        heavy_run_win32.WindowsJob(plan.cap_bytes, api=api)
        return 0

    monkeypatch.setattr(heavy_run, "prepare_launch", failing_launch)
    monkeypatch.setattr(heavy_run, "run_windows", failing_run)
    assert heavy_run.main(["1G", "tool"]) == 1
    err = capsys.readouterr().err
    assert "vco-heavy-run: ERROR - " in err and "Job Object" in err
    assert "Traceback" not in err


class FakeJobAPI:
    def __init__(self) -> None:
        self.info: Any = None
        self.assigned: tuple[int, int] | None = None
        self.closed: list[int] = []

    def CreateJobObjectW(self, _attrs: Any, _name: Any) -> int:  # noqa: N802 - Win32 spelling
        return 123

    def SetInformationJobObject(self, _handle: int, info_class: int, info: Any, _size: int) -> bool:  # noqa: N802
        assert info_class == heavy_run.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION
        self.info = info._obj
        return True

    def AssignProcessToJobObject(self, job: int, process: int) -> bool:  # noqa: N802
        self.assigned = (job, process)
        return True

    def CloseHandle(self, handle: int) -> bool:  # noqa: N802
        self.closed.append(handle)
        return True


def test_windows_job_object_sets_job_memory_and_kill_on_close_through_seam() -> None:
    from vco_lib import heavy_run_win32  # noqa: PLC0415

    api = FakeJobAPI()
    job = heavy_run_win32.WindowsJob(GIB, api=api)
    process = FakeProcess(handle=789)
    job.assign(process)
    assert api.info.JobMemoryLimit == GIB
    assert api.info.BasicLimitInformation.LimitFlags == (
        heavy_run.JOB_OBJECT_LIMIT_JOB_MEMORY | heavy_run.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    assert api.assigned == (123, 789)
    job.close()
    assert api.closed == [123]


def test_windows_error_carries_the_win32_message(monkeypatch: pytest.MonkeyPatch) -> None:
    from vco_lib import heavy_run_win32  # noqa: PLC0415

    monkeypatch.setattr(heavy_run_win32, "_last_error", lambda: 5)
    monkeypatch.setattr(
        heavy_run_win32, "_format_win32_message", lambda code: "Access is denied." if code == 5 else "?",
    )
    error = heavy_run_win32.win_error("LockFileEx")
    assert error.errno == 5 or getattr(error, "winerror", None) == 5
    assert "Access is denied." in str(error) and "LockFileEx" in str(error)


@WINDOWS_ONLY
def test_real_job_object_reports_its_memory_limit() -> None:
    from vco_lib import heavy_run_win32  # noqa: PLC0415

    job = heavy_run_win32.WindowsJob(512 * 1024**2)
    try:
        flags, limit = job.query_limits()
    finally:
        job.close()
    assert limit == 512 * 1024**2
    assert flags & heavy_run.JOB_OBJECT_LIMIT_JOB_MEMORY
    assert flags & heavy_run.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE


_IN_JOB_CHECK = (
    "import ctypes, sys\n"
    "from vco_lib import heavy_run_win32 as w\n"
    "flags, limit = w.query_current_job_limits()\n"
    "sys.exit(0 if limit == int(sys.argv[1]) else 3)\n"
)


@WINDOWS_ONLY
def test_real_suspended_launch_puts_the_job_and_its_first_child_in_the_job_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M3 on real Windows: a child spawned as the job's FIRST action is inside the job."""
    monkeypatch.setenv("PYTHONPATH", str(REPO) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    cap = 768 * 1024**2
    parent = (
        "import subprocess, sys\n"
        f"child = subprocess.run([sys.executable, '-c', {_IN_JOB_CHECK!r}, '{cap}'])\n"
        "from vco_lib import heavy_run_win32 as w\n"
        "_flags, limit = w.query_current_job_limits()\n"
        f"sys.exit(child.returncode or (0 if limit == {cap} else 3))\n"
    )
    plan = heavy_run.plan_job(cap, 32 * GIB)
    # The base interpreter: a venv's python.exe puts its child in a job of its own.
    python = getattr(sys, "_base_executable", sys.executable)
    parent = parent.replace("sys.executable", repr(python))
    assert heavy_run.run_windows([python, "-c", parent], plan) == 0


@WINDOWS_ONLY
def test_real_batch_file_starts_through_cmd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """M5 on real Windows: a bare name resolves through PATH + PATHEXT to a .cmd file."""
    (tmp_path / "vcohrtool.cmd").write_text("@echo off\r\nexit /b 7\r\n", encoding="ascii")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    spec = heavy_run.windows_command(["vcohrtool", "x y"])
    assert isinstance(spec, str) and "/d /s /c" in spec
    plan = heavy_run.plan_job(GIB, 32 * GIB)
    assert heavy_run.run_windows(spec, plan) == 7


@WINDOWS_ONLY
def test_real_lockfileex_wait_can_be_cancelled(tmp_path: Path) -> None:
    """L9 on real Windows: a blocked slot wait returns on the cancel event (Ctrl-C path)."""
    from vco_lib import heavy_run_win32 as w  # noqa: PLC0415

    path = tmp_path / "slot.lock"
    holder = w.open_lock_handle(path)
    waiter = w.open_lock_handle(path)
    cancel = w.create_event()
    try:
        assert w.try_lock(holder)
        assert not w.try_lock(waiter)
        timer = threading.Timer(0.2, w.set_event, args=(cancel,))
        timer.start()
        with pytest.raises(KeyboardInterrupt):
            w.wait_any([waiter], cancel_event=cancel)
        timer.join()
        w.unlock(holder)
        assert w.wait_any([waiter], cancel_event=None) == 0
        w.unlock(waiter)
    finally:
        w.close_handle(holder)
        w.close_handle(waiter)
        w.close_handle(cancel)


@WINDOWS_ONLY
def test_real_physical_ram_is_positive() -> None:
    assert heavy_run.physical_ram_bytes() > 512 * 1024**2


# --------------------------------------------------------------------------- #
# Wrapper and shipped guidance                                                #
# --------------------------------------------------------------------------- #

@POSIX_ONLY
def test_bash_wrapper_forwards_to_the_python_ssot(tmp_path: Path) -> None:
    scripts = stage_scripts(tmp_path / ".claude" / "scripts", "vco-heavy-run")
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    python = venv / "bin" / "python"
    python.write_text(
        "#!/bin/sh\nif [ \"$1\" = \"-c\" ]; then exit 0; fi\nprintf '%s\\n' \"$@\"\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    env = {**os.environ, "VCT_VENV": str(venv)}
    proc = subprocess.run(
        ["bash", str(scripts / "vco-heavy-run"), "4G", "echo", "hello world"],
        capture_output=True, text=True, env=env, timeout=30, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["-m", "vco_lib.heavy_run", "4G", "echo", "hello world"]


def test_shipped_guidance_covers_caps_light_heavy_and_above_ram() -> None:
    for name in ("CLAUDE.md.template", "ORCHESTRATOR-CLAUDE.md.template"):
        text = (REPO / "templates" / name).read_text(encoding="utf-8")
        start = text.index("**Heavy commands use the shared job-slot runner.**")
        section = text[start: text.index("\n\n", start)]
        # Worktrees have no .claude/scripts/: the path is the main checkout's.
        assert "<project>/.claude/scripts/vco-heavy-run <cap> <command" in section
        assert "main checkout's absolute path" in section
        assert "LIGHT" in section and "HEAVY" in section
        assert "above physical RAM" in section and "may swap" in section
        # Exceeding the cap kills the job; the agent raises the cap.
        assert "killed" in section and "raise the cap" in section
        # Two heavy slots above 8G only where the machine has two.
        assert "one heavy slot" in section and "only one" in section
        assert "Job Object" in section
        assert len(section.splitlines()) <= 12


def test_job_object_constants_match_the_windows_sdk() -> None:
    """winnt.h values. 0x100 is JOB_OBJECT_LIMIT_PROCESS_MEMORY: passing it with only
    JobMemoryLimit filled made SetInformationJobObject fail with ERROR_INVALID_PARAMETER
    (87) on every real Windows host (v0.2.111 PR CI, windows-latest)."""
    from vco_lib import heavy_run_win32  # noqa: PLC0415 - importable on every OS

    assert heavy_run_win32.JOB_OBJECT_LIMIT_JOB_MEMORY == 0x00000200
    assert heavy_run_win32.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x00002000
    assert heavy_run_win32.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION == 9
    assert heavy_run_win32.CREATE_SUSPENDED == 0x00000004
    assert heavy_run_win32.BELOW_NORMAL_PRIORITY_CLASS == 0x00004000
