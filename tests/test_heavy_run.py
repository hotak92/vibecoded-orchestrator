# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Contract tests for the machine-wide RAM-sized heavy-job runner."""
from __future__ import annotations

import os
import queue
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.common.wrapper_staging import stage_scripts
from vco_lib import heavy_run

GIB = 1024**3
REPO = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    ("ram", "heavy", "light"),
    [
        (1, 1, 1),
        (8 * GIB - 1, 1, 1),
        (8 * GIB, 1, 2),
        (16 * GIB - 1, 1, 2),
        (16 * GIB, 2, 2),
        (32 * GIB - 1, 2, 2),
        (32 * GIB, 2, 4),
        (64 * GIB - 1, 2, 4),
        (64 * GIB, 3, 5),
        (128 * GIB - 1, 3, 5),
        (128 * GIB, 5, 10),
        (256 * GIB - 1, 5, 10),
        (256 * GIB, 12, 32),
        (512 * GIB, 12, 32),
    ],
)
def test_ram_table_boundaries(ram: int, heavy: int, light: int) -> None:
    counts = heavy_run.slots_for_ram(ram)
    assert (counts.heavy, counts.light) == (heavy, light)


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
    [("4G", 4 * GIB), ("4096M", 4 * GIB), ("4GiB", 4 * GIB), ("1.5G", 3 * GIB // 2), ("1073741824", GIB)],
)
def test_cap_parser_accepts_binary_memory_sizes(text: str, expected: int) -> None:
    assert heavy_run.parse_cap(text) == expected


@pytest.mark.parametrize("text", ["", "nope", "-1G", "0", "1.2.3G", "NaN", "4P"])
def test_cap_parser_rejects_missing_or_unparseable_values(text: str) -> None:
    with pytest.raises(heavy_run.UsageError):
        heavy_run.parse_cap(text)


@pytest.mark.parametrize("argv", [[], ["4G"], ["bad", "true"]])
def test_usage_errors_exit_2_with_a_clear_message(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert heavy_run.main(argv) == 2
    err = capsys.readouterr().err
    assert "usage: vco-heavy-run <cap>" in err
    assert "vco-heavy-run:" in err


def _lock_worker(
    directory: Path,
    plan: Any,
    acquired: queue.Queue[tuple[str, ...]],
    release: threading.Event,
    notices: list[str] | None = None,
) -> None:
    with heavy_run.acquire_slots(
        directory, plan, notify=(notices.append if notices is not None else lambda _line: None)
    ) as held:
        acquired.put(held)
        assert release.wait(timeout=10), "test worker was not released"


def _start_worker(
    directory: Path,
    plan: Any,
    acquired: queue.Queue[tuple[str, ...]],
    release: threading.Event,
    notices: list[str] | None = None,
) -> threading.Thread:
    thread = threading.Thread(
        target=_lock_worker, args=(directory, plan, acquired, release, notices), daemon=True
    )
    thread.start()
    return thread


def test_two_concurrent_light_jobs_take_two_light_slots(tmp_path: Path) -> None:
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    plan = heavy_run.plan_job(4 * GIB, 32 * GIB)
    threads = [_start_worker(tmp_path, plan, acquired, release) for _ in range(2)]
    first = acquired.get(timeout=5)
    second = acquired.get(timeout=5)
    assert {first, second} == {("light-1",), ("light-2",)}
    release.set()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_third_light_job_uses_a_heavy_slot_when_lights_are_full(tmp_path: Path) -> None:
    plan = heavy_run.plan_job(4 * GIB, 16 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    with heavy_run.acquire_slots(tmp_path, plan), heavy_run.acquire_slots(tmp_path, plan):
        thread = _start_worker(tmp_path, plan, acquired, release)
        assert acquired.get(timeout=5) == ("heavy-1",)
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_light_job_blocks_on_all_eligible_locks_until_a_heavy_slot_frees(tmp_path: Path) -> None:
    light_plan = heavy_run.plan_job(4 * GIB, 8 * GIB)
    heavy_plan = heavy_run.plan_job(6 * GIB, 8 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    notices: list[str] = []
    with heavy_run.acquire_slots(tmp_path, light_plan), heavy_run.acquire_slots(tmp_path, light_plan):
        with heavy_run.acquire_slots(tmp_path, heavy_plan):
            thread = _start_worker(tmp_path, light_plan, acquired, release, notices)
            with pytest.raises(queue.Empty):
                acquired.get(timeout=0.15)
            assert any("light or heavy" in line and "waiting" in line for line in notices)
        assert acquired.get(timeout=5) == ("heavy-1",)
        release.set()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_large_job_waits_then_takes_two_heavy_slots_in_order(tmp_path: Path) -> None:
    one_heavy = heavy_run.plan_job(6 * GIB, 32 * GIB)
    two_heavy = heavy_run.plan_job(9 * GIB, 32 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    notices: list[str] = []
    with heavy_run.acquire_slots(tmp_path, one_heavy):
        thread = _start_worker(tmp_path, two_heavy, acquired, release, notices)
        with pytest.raises(queue.Empty):
            acquired.get(timeout=0.15)
        assert any("heavy" in line and "waiting" in line for line in notices)
    assert acquired.get(timeout=5) == ("heavy-1", "heavy-2")
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_two_large_jobs_do_not_deadlock(tmp_path: Path) -> None:
    plan = heavy_run.plan_job(9 * GIB, 32 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    threads = [_start_worker(tmp_path, plan, acquired, release) for _ in range(2)]
    assert acquired.get(timeout=5) == ("heavy-1", "heavy-2")
    release.set()
    assert acquired.get(timeout=5) == ("heavy-1", "heavy-2")
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_above_ram_job_waits_for_all_heavy_slots(tmp_path: Path) -> None:
    ordinary = heavy_run.plan_job(9 * GIB, 64 * GIB)
    huge = heavy_run.plan_job(65 * GIB, 64 * GIB)
    acquired: queue.Queue[tuple[str, ...]] = queue.Queue()
    release = threading.Event()
    with heavy_run.acquire_slots(tmp_path, ordinary):
        thread = _start_worker(tmp_path, huge, acquired, release)
        with pytest.raises(queue.Empty):
            acquired.get(timeout=0.15)
    assert acquired.get(timeout=5) == ("heavy-1", "heavy-2", "heavy-3")
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()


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


class FakeProcess:
    def __init__(self, returncode: int = 0, handle: int = 456) -> None:
        self.returncode = returncode
        self._handle = handle
        self.signals: list[int] = []

    def wait(self) -> int:
        return self.returncode

    def send_signal(self, signum: int) -> None:
        self.signals.append(signum)


class FakePopen:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.process = FakeProcess(returncode)

    def __call__(self, argv: list[str], **kwargs: Any) -> FakeProcess:
        self.calls.append((argv, kwargs))
        return self.process


def test_wait_for_process_forwards_ctrl_c_and_sigterm(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: dict[int, Any] = {}
    installed: list[tuple[int, Any]] = []

    def fake_signal(signum: int, handler: Any) -> Any:
        installed.append((signum, handler))
        handlers[signum] = handler
        return handler

    class SignalingProcess(FakeProcess):
        def wait(self) -> int:
            handlers[signal.SIGINT](signal.SIGINT, None)
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return 0

    monkeypatch.setattr(heavy_run.signal, "getsignal", lambda _signum: "original")
    monkeypatch.setattr(heavy_run.signal, "signal", fake_signal)
    process = SignalingProcess()
    assert heavy_run._wait_for_process(process) == 0
    assert process.signals == [signal.SIGINT, signal.SIGTERM]
    assert installed[-2:] == [(signal.SIGINT, "original"), (signal.SIGTERM, "original")]


def test_linux_systemd_argv_enforces_cap_and_zero_swap() -> None:
    popen = FakePopen(returncode=23)
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    rc = heavy_run.launch_job(
        ["tool", "arg"], plan, platform_name="linux", popen_factory=popen,
        systemd_available=lambda: True,
    )
    assert rc == 23
    argv, kwargs = popen.calls[0]
    assert argv == [
        "systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={6 * GIB}",
        "-p", "MemorySwapMax=0", "nice", "-n", "10", "tool", "arg",
    ]
    assert kwargs == {}


def test_linux_above_ram_allows_swap(capsys: pytest.CaptureFixture[str]) -> None:
    popen = FakePopen()
    plan = heavy_run.plan_job(33 * GIB, 32 * GIB)
    assert heavy_run.launch_job(
        ["tool"], plan, platform_name="linux", popen_factory=popen,
        systemd_available=lambda: True,
    ) == 0
    argv = popen.calls[0][0]
    assert f"MemoryMax={33 * GIB}" in argv
    assert "MemorySwapMax=0" not in argv
    assert "exceeds physical RAM" in capsys.readouterr().err


def test_linux_without_user_systemd_runs_niced_but_uncapped(capsys: pytest.CaptureFixture[str]) -> None:
    popen = FakePopen()
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    heavy_run.launch_job(
        ["tool"], plan, platform_name="linux", popen_factory=popen,
        systemd_available=lambda: False,
    )
    assert popen.calls[0][0] == ["nice", "-n", "10", "tool"]
    err = capsys.readouterr().err
    assert "cap is not enforced" in err
    assert len(err.splitlines()) == 1


def test_macos_runs_slots_only_at_nice_10(capsys: pytest.CaptureFixture[str]) -> None:
    popen = FakePopen()
    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    heavy_run.launch_job(["tool"], plan, platform_name="darwin", popen_factory=popen)
    assert popen.calls[0][0] == ["nice", "-n", "10", "tool"]
    assert "cap is not enforced" in capsys.readouterr().err


class FakeWindowsJob:
    def __init__(self) -> None:
        self.cap = 0
        self.assigned: list[FakeProcess] = []
        self.closed = False

    def assign(self, process: FakeProcess) -> None:
        self.assigned.append(process)

    def close(self) -> None:
        self.closed = True


def test_windows_uses_below_normal_process_in_a_memory_limited_job() -> None:
    popen = FakePopen()
    job = FakeWindowsJob()

    def job_factory(cap: int) -> FakeWindowsJob:
        job.cap = cap
        return job

    plan = heavy_run.plan_job(6 * GIB, 32 * GIB)
    heavy_run.launch_job(
        ["tool"], plan, platform_name="win32", popen_factory=popen,
        windows_job_factory=job_factory,
    )
    assert job.cap == 6 * GIB
    assert job.assigned == [popen.process]
    assert job.closed
    assert popen.calls[0][1]["creationflags"] == heavy_run.BELOW_NORMAL_PRIORITY_CLASS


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
    api = FakeJobAPI()
    job = heavy_run.WindowsJob(GIB, api=api)
    process = FakeProcess(handle=789)
    job.assign(process)
    assert api.info.JobMemoryLimit == GIB
    assert api.info.BasicLimitInformation.LimitFlags == (
        heavy_run.JOB_OBJECT_LIMIT_JOB_MEMORY | heavy_run.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    assert api.assigned == (123, 789)
    job.close()
    assert api.closed == [123]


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
        assert ".claude/scripts/vco-heavy-run <cap> <command" in text
        assert "LIGHT" in text and "HEAVY" in text
        assert "above physical RAM" in text and "may swap" in text
