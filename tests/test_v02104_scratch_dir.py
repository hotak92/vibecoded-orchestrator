# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.104 — the sanctioned per-project scratch dir (``vco_lib.scratch_dir``).

Covers: path creation + perms, name resolution, the TTL knob, the sweep (old
removed, new kept, never leaves the root, never follows a symlink — at the
lane level AND inside a lane), the doctor report, the CLI, the Windows ACL arm
(reusing the tee lib's S5 block), the shipped wrapper pair and the
SessionStart trigger. All fixtures are synthetic and live under ``tmp_path``.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS
from vco_lib import doctor, scratch_dir
from vco_lib.scratch_dir import ScratchError

REPO = Path(__file__).resolve().parents[1]
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only primitive (mode bits / unprivileged symlinks)")
DAY = 86400.0


def _project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    return proj


def _age(path: Path, seconds: float) -> None:
    """Back-date ``path`` and everything under it (lstat times, no follow)."""
    stamp = time.time() - seconds
    nofollow = os.utime in os.supports_follow_symlinks
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in dirnames + filenames:
            entry = os.path.join(dirpath, name)
            if nofollow:
                os.utime(entry, (stamp, stamp), follow_symlinks=False)
            elif not os.path.islink(entry):
                os.utime(entry, (stamp, stamp))
    os.utime(path, (stamp, stamp))


# ---------------------------------------------------------------------------
# Path creation, permissions, naming
# ---------------------------------------------------------------------------


@POSIX_ONLY
def test_path_is_created_owner_only_under_the_state_dir(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "lane-a")
    assert lane == proj / ".claude" / "state" / "scratch" / "lane-a"
    assert lane.is_dir()
    for p in (lane, lane.parent):
        assert stat.S_IMODE(p.stat().st_mode) == 0o700, oct(p.stat().st_mode)


@POSIX_ONLY
def test_a_preexisting_loose_dir_is_tightened(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    loose = proj / ".claude" / "state" / "scratch" / "lane-a"
    loose.mkdir(parents=True)
    os.chmod(loose, 0o755)
    os.chmod(loose.parent, 0o755)
    scratch_dir.scratch_path(proj, "lane-a")
    assert stat.S_IMODE(loose.stat().st_mode) == 0o700
    assert stat.S_IMODE(loose.parent.stat().st_mode) == 0o700


def test_default_name_is_the_sanitised_session_id(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    env = {"CLAUDE_CODE_SESSION_ID": "abc-123"}
    assert scratch_dir.scratch_path(proj, env=env).name == "abc-123"
    # Legacy name honoured when the harness one is absent.
    assert scratch_dir.lane_name(env={"CLAUDE_SESSION_ID": "s_9"}) == "s_9"
    # A hostile id never composes a path.
    assert scratch_dir.lane_name(env={"CLAUDE_CODE_SESSION_ID": "../x"}) == "default"
    assert scratch_dir.lane_name(env={}) == "default"


@pytest.mark.parametrize("bad", ["", ".", "..", ".hidden", "a/b", "a\\b", "x" * 129,
                                 "lane.", "CON", "nul", "Com1", "LPT9.txt", "aux.log"])
def test_an_unsafe_name_is_a_usage_error(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        scratch_dir.scratch_path(_project(tmp_path), bad)


def test_dotted_lane_names_are_allowed(tmp_path: Path) -> None:
    assert scratch_dir.scratch_path(_project(tmp_path), "v0.2.104-scratch").is_dir()


@POSIX_ONLY
def test_a_symlinked_state_dir_is_refused_and_nothing_is_created(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (proj / ".claude" / "state").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ScratchError):
        scratch_dir.scratch_path(proj, "lane")
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------------------
# TTL knob
# ---------------------------------------------------------------------------


def test_ttl_env_wins_then_claude_env_then_default(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    assert scratch_dir.resolve_ttl_hours(proj, env={}) == 168
    (proj / ".claude" / "env").write_text("export VCO_SCRATCH_TTL_HOURS=\"24\"\n", encoding="utf-8")
    assert scratch_dir.resolve_ttl_hours(proj, env={}) == 24
    assert scratch_dir.resolve_ttl_hours(proj, env={"VCO_SCRATCH_TTL_HOURS": "0"}) == 0
    for bad in ("abc", "-5", "1.5", ""):
        assert scratch_dir.resolve_ttl_hours(proj, env={"VCO_SCRATCH_TTL_HOURS": bad}) == 168


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


def test_sweep_removes_old_lanes_and_keeps_new_ones(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    old = scratch_dir.scratch_path(proj, "old")
    (old / "sub").mkdir()
    (old / "sub" / "big.bin").write_bytes(b"x" * 1000)
    _age(old, 10 * DAY)
    new = scratch_dir.scratch_path(proj, "new")
    (new / "f.txt").write_text("fresh", encoding="utf-8")

    res = scratch_dir.sweep(proj, ttl_hours=168)

    assert res.removed == ["old"] and res.kept == ["new"] and not res.errors
    assert not old.exists() and (new / "f.txt").exists()


def test_a_lane_with_one_fresh_file_deep_inside_is_kept(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "busy")
    (lane / "a" / "b").mkdir(parents=True)
    (lane / "a" / "b" / "old.txt").write_text("x", encoding="utf-8")
    _age(lane, 10 * DAY)
    fresh = lane / "a" / "b" / "fresh.txt"
    fresh.write_text("y", encoding="utf-8")
    old_t = time.time() - 10 * DAY
    os.utime(lane / "a" / "b", (old_t, old_t))  # parent stays old

    res = scratch_dir.sweep(proj, ttl_hours=1)

    assert res.kept == ["busy"] and fresh.exists()


def test_ttl_zero_keeps_everything(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "old")
    _age(lane, 400 * DAY)
    res = scratch_dir.sweep(proj, ttl_hours=0)
    assert res.removed == [] and res.kept == ["old"] and lane.exists()


def test_sweep_reads_the_ttl_knob_when_not_given(tmp_path: Path, monkeypatch) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "two-days")
    _age(lane, 2 * DAY)
    monkeypatch.setenv("VCO_SCRATCH_TTL_HOURS", "72")
    assert scratch_dir.sweep(proj).kept == ["two-days"]
    monkeypatch.setenv("VCO_SCRATCH_TTL_HOURS", "24")
    assert scratch_dir.sweep(proj).removed == ["two-days"]


def test_sweep_without_a_scratch_root_is_a_noop(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    res = scratch_dir.sweep(proj, ttl_hours=1)
    assert res.removed == [] and res.kept == []
    assert not (proj / ".claude" / "state").exists()


def test_sweep_never_touches_siblings_of_the_scratch_root(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "old")
    sibling = proj / ".claude" / "state" / "lean-ctx-tee"
    sibling.mkdir()
    (sibling / "keep.log").write_text("x", encoding="utf-8")
    _age(sibling, 30 * DAY)
    _age(lane, 30 * DAY)

    scratch_dir.sweep(proj, ttl_hours=1)

    assert not lane.exists()
    assert (sibling / "keep.log").exists()


@POSIX_ONLY
def test_symlink_arm_1_a_lane_entry_that_is_a_symlink_is_unlinked_not_followed(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    scratch_dir.scratch_path(proj, "real")
    outside = tmp_path / "outside-precious"
    outside.mkdir()
    (outside / "data.txt").write_text("precious", encoding="utf-8")
    _age(outside, 30 * DAY)  # an old TARGET must not make anything deletable
    link = proj / ".claude" / "state" / "scratch" / "evil"
    link.symlink_to(outside, target_is_directory=True)
    old_t = time.time() - 30 * DAY
    os.utime(link, (old_t, old_t), follow_symlinks=False)

    res = scratch_dir.sweep(proj, ttl_hours=1)

    assert "evil" in res.removed
    assert not os.path.lexists(link)
    assert (outside / "data.txt").read_text(encoding="utf-8") == "precious"


@POSIX_ONLY
def test_symlink_arm_1b_a_fresh_link_to_an_old_target_is_kept(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    outside = tmp_path / "outside-old"
    outside.mkdir()
    _age(outside, 30 * DAY)
    scratch_dir.scratch_path(proj, "x")
    link = proj / ".claude" / "state" / "scratch" / "fresh-link"
    link.symlink_to(outside, target_is_directory=True)
    res = scratch_dir.sweep(proj, ttl_hours=1)
    assert "fresh-link" in res.kept and outside.is_dir()


@POSIX_ONLY
def test_symlink_arm_2_a_symlink_inside_an_old_lane_is_not_descended(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "old")
    outside = tmp_path / "outside-precious"
    outside.mkdir()
    (outside / "data.txt").write_text("precious", encoding="utf-8")
    (lane / "nested").mkdir()
    (lane / "nested" / "to-outside").symlink_to(outside, target_is_directory=True)
    (lane / "file-link").symlink_to(outside / "data.txt")
    _age(lane, 30 * DAY)
    # The target is FRESH: following the link would wrongly keep the lane.
    os.utime(outside / "data.txt")

    res = scratch_dir.sweep(proj, ttl_hours=1)

    assert res.removed == ["old"] and not lane.exists()
    assert (outside / "data.txt").read_text(encoding="utf-8") == "precious"


@POSIX_ONLY
def test_a_symlinked_scratch_root_is_refused_before_any_deletion(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    outside = tmp_path / "outside-root"
    (outside / "victim").mkdir(parents=True)
    (outside / "victim" / "data.txt").write_text("precious", encoding="utf-8")
    _age(outside, 30 * DAY)
    (proj / ".claude" / "state").mkdir()
    (proj / ".claude" / "state" / "scratch").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ScratchError):
        scratch_dir.sweep(proj, ttl_hours=1)
    assert (outside / "victim" / "data.txt").exists()


@POSIX_ONLY
def test_a_lane_swapped_for_a_symlink_after_the_scan_is_left_alone(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "old")
    _age(lane, 30 * DAY)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("precious", encoding="utf-8")
    root = proj / ".claude" / "state" / "scratch"
    info = scratch_dir.LaneInfo("old", "dir", 0.0, 0)
    shutil.rmtree(lane)
    lane.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        scratch_dir._remove_lane(root, info)
    assert (outside / "data.txt").exists()


# ---------------------------------------------------------------------------
# Report + doctor
# ---------------------------------------------------------------------------


def test_report_counts_sizes_and_names_the_oldest(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    a = scratch_dir.scratch_path(proj, "a")
    (a / "f").write_bytes(b"x" * 2048)
    _age(a, 3 * DAY)
    b = scratch_dir.scratch_path(proj, "b")
    (b / "g").write_bytes(b"y" * 1024)

    rep = scratch_dir.report(proj)

    assert rep["count"] == 2 and rep["total_bytes"] == 3072
    assert rep["oldest_name"] == "a" and 71.0 <= rep["oldest_age_hours"] <= 73.0
    assert rep["exists"] is True


def test_doctor_registers_the_probe_full_scope_only() -> None:
    fn, scopes = doctor.PROBES["scratch_dir"]
    assert fn is doctor.probe_scratch_dir
    assert scopes == (doctor.SCOPE_FULL,)


def test_doctor_probe_reports_ok_with_the_numbers(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "lane")
    (lane / "f").write_bytes(b"z" * 10)
    [finding] = doctor.probe_scratch_dir(proj, doctor.DoctorResolvers(), {})
    assert finding.probe == "scratch_dir" and finding.status == doctor.STATUS_OK
    assert finding.detail["count"] == 1 and finding.detail["total_bytes"] == 10
    assert "1 entry" in finding.summary and "lane" in finding.summary


def test_doctor_probe_on_an_empty_project_says_empty(tmp_path: Path) -> None:
    [finding] = doctor.probe_scratch_dir(_project(tmp_path), doctor.DoctorResolvers(), {})
    assert finding.status == doctor.STATUS_OK and "empty" in finding.summary


@POSIX_ONLY
def test_doctor_probe_is_unknown_for_a_redirected_root(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    (proj / ".claude" / "state").mkdir()
    (proj / ".claude" / "state" / "scratch").symlink_to(tmp_path, target_is_directory=True)
    [finding] = doctor.probe_scratch_dir(proj, doctor.DoctorResolvers(), {})
    assert finding.status == doctor.STATUS_UNKNOWN


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = scratch_dir.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def test_cli_path_prints_and_creates(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    code, out, _ = _cli("path", "--project", str(proj), "--name", "lane-x")
    assert code == 0
    assert Path(out.strip()) == proj / ".claude" / "state" / "scratch" / "lane-x"
    assert Path(out.strip()).is_dir()


def test_cli_bad_name_exits_2(tmp_path: Path) -> None:
    code, out, err = _cli("path", "--project", str(_project(tmp_path)), "--name", "../x")
    assert code == 2 and out == "" and "invalid scratch name" in err


def test_cli_sweep_json_and_report_json(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "old")
    _age(lane, 30 * DAY)
    code, out, _ = _cli("sweep", "--project", str(proj), "--ttl-hours", "1", "--json")
    assert code == 0 and json.loads(out)["removed"] == ["old"]
    code, out, _ = _cli("report", "--project", str(proj), "--json")
    assert code == 0 and json.loads(out)["count"] == 0


def test_cli_negative_ttl_is_a_usage_error(tmp_path: Path) -> None:
    code, _, _ = _cli("sweep", "--project", str(_project(tmp_path)), "--ttl-hours", "-1")
    assert code == 2


@POSIX_ONLY
def test_cli_refusal_exits_1(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    (proj / ".claude" / "state").mkdir()
    (proj / ".claude" / "state" / "scratch").symlink_to(tmp_path, target_is_directory=True)
    code, _, err = _cli("sweep", "--project", str(proj))
    assert code == 1 and "symlink" in err


def test_cli_without_project_uses_claude_project_dir(tmp_path: Path, monkeypatch) -> None:
    proj = _project(tmp_path)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(proj))
    code, out, _ = _cli("path", "--name", "n")
    assert code == 0 and Path(out.strip()).parent.parent.parent.parent == proj


# ---------------------------------------------------------------------------
# Windows owner-only ACL arm (reuses the tee lib's S5 block)
# ---------------------------------------------------------------------------


def test_windows_arm_refuses_when_the_acl_cannot_be_applied(tmp_path: Path, monkeypatch) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(scratch_dir, "_is_windows", lambda: True)
    monkeypatch.setattr(scratch_dir, "ACL_RUNNER", lambda p: calls.append(p) or False)
    with pytest.raises(ScratchError, match="owner-only"):
        scratch_dir.scratch_path(_project(tmp_path), "lane")
    assert calls and calls[0].name == "scratch"


def test_windows_arm_applies_the_acl_to_root_and_lane(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(scratch_dir, "_is_windows", lambda: True)
    monkeypatch.setattr(scratch_dir, "ACL_RUNNER", lambda p: calls.append(p.name) or True)
    lane = scratch_dir.scratch_path(_project(tmp_path), "lane")
    assert lane.is_dir() and calls == ["scratch", "lane"]


def test_the_acl_script_is_the_tee_libs_one_home_block() -> None:
    lib = REPO.joinpath(*scratch_dir.ACL_LIB_REL)
    text = lib.read_text(encoding="utf-8-sig")
    script = scratch_dir._owner_only_acl_script(text)
    begin = text.index(scratch_dir.ACL_BEGIN)
    end = text.index(scratch_dir.ACL_END)
    assert script.startswith(text[begin:end])
    assert "Set-OwnerOnlyAcl $env:VCO_SCRATCH_ACL_PATH -Directory" in script


def test_a_lib_without_the_block_is_a_broken_install() -> None:
    with pytest.raises(ScratchError, match="broken install"):
        scratch_dir._owner_only_acl_script("# nothing here\n")


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_the_composed_acl_script_runs_under_pwsh(tmp_path: Path) -> None:
    # On a non-Windows host Set-OwnerOnlyAcl's platform gate returns $true, so
    # this proves the extracted block + trailer parse and exit 0 end-to-end.
    target = tmp_path / "d"
    target.mkdir()
    assert scratch_dir._default_acl_runner(target) is True


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
@pytest.mark.parametrize("second,private", [("", True), ("throw 'Access is denied.'", False)])
def test_a_second_try_that_works_makes_the_folder_private(
        tmp_path: Path, monkeypatch, capsys, second: str, private: bool) -> None:
    real = scratch_dir._owner_only_acl_script

    def script(text: str) -> str:
        block, end, trailer = real(text).rpartition("\nif (Set-OwnerOnlyAcl ")
        assert end
        return (block + "\nfunction Set-OwnerOnlyAcl([string]$Path, [switch]$Directory) { return $false }\n"
                "function New-OwnerOnlyAcl([switch]$Directory) { return 1 }\n"
                "function Write-OwnerOnlyAcl([string]$Path, $Acl, [switch]$Directory) { " + second + " }" + end + trailer)

    monkeypatch.setattr(scratch_dir, "_owner_only_acl_script", script)
    assert scratch_dir._default_acl_runner(tmp_path) is private
    assert ("Access is denied." in capsys.readouterr().err) is not private


# ---------------------------------------------------------------------------
# Shipped wrapper pair + the SessionStart trigger
# ---------------------------------------------------------------------------


def _venv_env(**extra: str) -> dict:
    """``VCT_VENV`` names THIS interpreter directly (a ladder tier on both
    OSes) with the checkout first on ``PYTHONPATH`` — never an installed,
    possibly stale, vco_lib."""
    return _min_env(VCT_VENV=sys.executable, PYTHONPATH=str(REPO), **extra)


def _min_env(**extra: str) -> dict:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.home()),
           "WEAVIATE_URL": "http://127.0.0.1:9"}
    env.update(extra)
    return env


@pytest.mark.skipif(sys.platform == "win32", reason="bash .sh leg; Windows runs the .ps1 sibling: tests/test_v02104_scratch_dir.py::test_ps1_wrapper_matches_the_bash_one")
def test_bash_wrapper_prints_the_lane_dir_of_the_project_it_ships_in(tmp_path: Path) -> None:
    from tests.common.wrapper_staging import stage_scripts

    proj = _project(tmp_path)
    scripts = stage_scripts(proj / ".claude" / "scripts", "vco-scratch")
    proc = subprocess.run(
        ["bash", str(scripts / "vco-scratch"), "path", "--name", "w1"],
        capture_output=True, text=True, timeout=120, cwd=str(tmp_path),
        env=_venv_env(),
    )
    assert proc.returncode == 0, proc.stderr
    assert Path(proc.stdout.strip()) == (proj / ".claude" / "state" / "scratch" / "w1").resolve()
    # No subcommand defaults to `path` with the session id as the lane.
    proc = subprocess.run(
        ["bash", str(scripts / "vco-scratch")], capture_output=True, text=True, timeout=120,
        env=_venv_env(CLAUDE_CODE_SESSION_ID="sid1"),
    )
    assert proc.returncode == 0 and proc.stdout.strip().endswith("/scratch/sid1"), proc.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_ps1_wrapper_matches_the_bash_one(tmp_path: Path) -> None:
    from tests.common.wrapper_staging import stage_scripts

    proj = _project(tmp_path)
    scripts = stage_scripts(proj / ".claude" / "scripts", "vco-scratch.ps1")
    proc = subprocess.run(
        ["pwsh", *PWSH_BASE_FLAGS, "-File", str(scripts / "vco-scratch.ps1"), "path",
         "--name", "w2"],
        capture_output=True, text=True, timeout=120, cwd=str(tmp_path),
        env=_venv_env(),
    )
    assert proc.returncode == 0, proc.stderr
    assert Path(proc.stdout.strip()) == (proj / ".claude" / "state" / "scratch" / "w2").resolve()


HOOK_SH = REPO / "templates" / "hooks" / "session-start-kg-loader.sh"
HOOK_PS1 = REPO / "templates" / "hooks" / "session-start-kg-loader.ps1"


def _hook_argv(flavour: str) -> list[str]:
    if flavour == "sh":
        return ["bash", str(HOOK_SH)]
    return ["pwsh", *PWSH_BASE_FLAGS, "-File", str(HOOK_PS1)]


def _wait_for(predicate, timeout: float = 60.0) -> bool:
    """The hook DETACHES the sweep, so its effect lands after the hook exits:
    wait (bounded) for it instead of asserting at once."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


_FLAVOURS = [
    pytest.param("sh", marks=pytest.mark.skipif(
        sys.platform == "win32",
        reason="bash .sh leg; Windows runs the .ps1 sibling: this test's [ps1] param")),
    pytest.param("ps1", marks=pytest.mark.skipif(
        shutil.which("pwsh") is None, reason="pwsh not installed")),
]


@pytest.mark.parametrize("flavour", _FLAVOURS)
def test_session_start_hook_sweeps_old_lanes_and_precreates_private_lanes(
    tmp_path: Path, flavour: str,
) -> None:
    proj = _project(tmp_path)
    old = scratch_dir.scratch_path(proj, "old")
    _age(old, 30 * DAY)
    keep = scratch_dir.scratch_path(proj, "new")
    proc = subprocess.run(
        _hook_argv(flavour), capture_output=True, text=True, timeout=120, input="",
        env=_venv_env(CLAUDE_PROJECT_DIR=str(proj), VCO_SCRATCH_TTL_HOURS="24"),
    )
    assert proc.returncode == 0, proc.stderr
    assert "path --name LANE" in proc.stdout
    gui = proj / ".claude" / "state" / "scratch" / "vct-gui-report"
    assert _wait_for(lambda: not old.exists() and gui.is_dir()), proc.stderr
    assert keep.exists()
    if sys.platform != "win32":
        assert stat.S_IMODE(gui.stat().st_mode) == 0o700


@POSIX_ONLY  # a #!/bin/sh fake interpreter
@pytest.mark.parametrize("flavour", _FLAVOURS)
def test_a_slow_sweep_never_delays_the_hook_listing(tmp_path: Path, flavour: str) -> None:
    """A1: the sweep is detached AFTER the listing, so even an interpreter that
    takes 20 s cannot hold the hook (10 s budget) or lose its output.
    Red-proof: run the sweep synchronously and this fails on the elapsed time."""
    proj = _project(tmp_path)
    slow = tmp_path / "slow-python"
    slow.write_text("#!/bin/sh\nexec sleep 20\n", encoding="utf-8")
    slow.chmod(0o755)
    start = time.monotonic()
    proc = subprocess.run(
        _hook_argv(flavour), capture_output=True, text=True, timeout=120, input="",
        env=_min_env(CLAUDE_PROJECT_DIR=str(proj), VCT_VENV=str(slow)),
    )
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stderr
    assert "KG Resources Available" in proc.stdout or "Knowledge Graph Resources" in proc.stdout
    assert elapsed < 10, f"hook waited {elapsed:.1f}s for the sweep"


@pytest.mark.skipif(sys.platform == "win32", reason="bash .sh leg; Windows runs the .ps1 sibling: tests/test_v02104_scratch_dir.py::test_session_start_hook_sweeps_old_lanes_and_precreates_private_lanes[ps1]")
def test_session_start_hook_leaves_scratch_alone_under_disable_hooks(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    old = scratch_dir.scratch_path(proj, "old")
    _age(old, 30 * DAY)
    subprocess.run(
        ["bash", str(HOOK_SH)], capture_output=True, text=True, timeout=120, input="",
        env=_venv_env(CLAUDE_PROJECT_DIR=str(proj), VCO_SCRATCH_TTL_HOURS="24",
                     VCT_DISABLE_HOOKS="1"),
    )
    gui = proj / ".claude" / "state" / "scratch" / "vct-gui-report"
    assert not _wait_for(gui.exists, timeout=3.0)
    assert old.exists()


# ---------------------------------------------------------------------------
# Transience: git + code graph (verified, not re-implemented)
# ---------------------------------------------------------------------------


def test_scratch_is_git_excluded_and_transient_to_the_code_graph() -> None:
    from vco_lib.codegraph_row_classify import TRANSIENT_STATE_MARKER
    from vco_lib.git_exclude import VCO_RUNTIME_EXCLUDES

    assert "/.claude/state/" in VCO_RUNTIME_EXCLUDES
    rel = "/".join(scratch_dir.SCRATCH_REL) + "/lane/x.py"
    assert TRANSIENT_STATE_MARKER in rel


# ---------------------------------------------------------------------------
# Review R14B fix round (A2-A8)
# ---------------------------------------------------------------------------


def test_reserved_name_lookalikes_are_still_allowed(tmp_path: Path) -> None:
    for ok in ("console", "CON1", "nullable", "a", "lane.v2", "COM10"):
        assert scratch_dir.lane_name(ok) == ok


def test_sweep_walks_each_lane_once(tmp_path: Path, monkeypatch) -> None:
    """A2: one tree walk per lane (newest mtime and size together).
    Red-proof: a second walk for the size makes the count 2."""
    proj = _project(tmp_path)
    for name in ("a", "b"):
        lane = scratch_dir.scratch_path(proj, name)
        (lane / "d").mkdir()
        (lane / "d" / "f").write_text("x", encoding="utf-8")
    real_walk = os.walk
    seen: list[str] = []

    def counting_walk(top, *args, **kwargs):
        seen.append(os.path.basename(os.fspath(top)))
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(scratch_dir.os, "walk", counting_walk)
    scratch_dir.sweep(proj, ttl_hours=1)
    assert sorted(seen) == ["a", "b"]


def test_every_shipped_text_names_the_lane() -> None:
    """A3: subagents share the parent's session id, so every shipped call of
    the wrapper passes --name. Red-proof: drop `--name <lane>` from any agent."""
    shipped = list((REPO / "templates" / "agents").rglob("*.md")) + [
        REPO / "templates" / "CLAUDE.md.template",
        REPO / "templates" / "ORCHESTRATOR-CLAUDE.md.template",
    ]
    offenders = []
    users = 0
    for path in shipped:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "vco-scratch path" in line or "vco-scratch.ps1 path" in line:
                users += 1
                if "--name" not in line:
                    offenders.append(f"{path.relative_to(REPO)}:{n}")
    assert users >= 7 and not offenders, offenders


def test_gui_tester_lane_is_a_precreated_private_lane(tmp_path: Path) -> None:
    """A4: the shell-less gui-tester saves in a lane VCO pre-creates 0700.
    Red-proof: drop the lane from PRECREATED_LANES and both halves fail."""
    text = (REPO / "templates" / "agents" / "free" / "gui-tester.md").read_text(encoding="utf-8")
    assert ".claude/state/scratch/vct-gui-report/" in text
    assert "vct-gui-report" in scratch_dir.PRECREATED_LANES
    assert "do NOT create it" in text
    proj = _project(tmp_path)
    assert scratch_dir.ensure_precreated(proj) == []
    gui = proj / ".claude" / "state" / "scratch" / "vct-gui-report"
    assert gui.is_dir()
    if sys.platform != "win32":
        assert stat.S_IMODE(gui.stat().st_mode) == 0o700


def test_cli_sweep_ensure_precreated_recreates_after_removal(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    scratch_dir.ensure_precreated(proj)
    gui = proj / ".claude" / "state" / "scratch" / "vct-gui-report"
    _age(gui, 30 * DAY)
    code, out, _ = _cli("sweep", "--project", str(proj), "--ttl-hours", "1", "--json",
                        "--ensure-precreated")
    assert code == 0 and json.loads(out)["removed"] == ["vct-gui-report"]
    assert gui.is_dir()  # recreated fresh in the same run


@pytest.fixture
def stuck_lane(tmp_path: Path):
    """An old lane holding a directory the sweep cannot empty (mode 000)."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses the mode-000 directory this fixture relies on")
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "locked")
    sub = lane / "sub"
    sub.mkdir()
    (sub / "f").write_text("x", encoding="utf-8")
    _age(lane, 30 * DAY)
    os.chmod(sub, 0o000)
    try:
        yield proj, lane
    finally:
        if sub.exists():
            os.chmod(sub, 0o700)


@POSIX_ONLY  # mode-000 directory
def test_a_lane_that_cannot_be_removed_is_recorded_logged_and_named_by_doctor(
    stuck_lane, tmp_path: Path,
) -> None:
    """A5. Red-proof: skip record_sweep in the CLI and the log line, the state
    and the doctor problem all disappear."""
    proj, lane = stuck_lane
    code, _, err = _cli("sweep", "--project", str(proj), "--ttl-hours", "24")
    assert code == 0 and "cannot remove lane locked" in err
    assert lane.exists()
    log = proj.joinpath(*scratch_dir.SWEEP_LOG_REL).read_text(encoding="utf-8")
    assert log.count("\n") == 1 and "could not remove 1 lane(s)" in log and "locked:" in log
    last = scratch_dir.last_sweep(proj)
    assert last is not None and "locked" in last["errors"]

    [finding] = doctor.probe_scratch_dir(proj, doctor.DoctorResolvers(), {})
    assert finding.status == doctor.STATUS_PROBLEM
    assert "could not be removed" in finding.summary and "locked" in finding.summary
    assert "Permission denied" in finding.summary
    assert "python -m vco_lib.scratch_dir sweep --project" in finding.command
    assert finding.detail["stuck"].keys() == {"locked"}


@POSIX_ONLY  # mode-000 directory
def test_a_clean_sweep_clears_the_stuck_report(stuck_lane) -> None:
    proj, lane = stuck_lane
    _cli("sweep", "--project", str(proj), "--ttl-hours", "24")
    os.chmod(lane / "sub", 0o700)
    code, _, _ = _cli("sweep", "--project", str(proj), "--ttl-hours", "24")
    assert code == 0 and not lane.exists()
    [finding] = doctor.probe_scratch_dir(proj, doctor.DoctorResolvers(), {})
    assert finding.status == doctor.STATUS_OK


def test_an_overdue_lane_no_sweep_tried_is_due_not_a_problem(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    lane = scratch_dir.scratch_path(proj, "aged")
    _age(lane, 30 * DAY)
    [finding] = doctor.probe_scratch_dir(proj, doctor.DoctorResolvers(), {})
    assert finding.status == doctor.STATUS_OK
    assert "1 lane(s) due for removal" in finding.summary


def test_a_successful_sweep_writes_no_log_line(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    _age(scratch_dir.scratch_path(proj, "old"), 30 * DAY)
    _cli("sweep", "--project", str(proj), "--ttl-hours", "1")
    assert not proj.joinpath(*scratch_dir.SWEEP_LOG_REL).exists()
    last = scratch_dir.last_sweep(proj)
    assert last is not None and last["removed"] == ["old"]


@POSIX_ONLY
def test_a_symlinked_dot_claude_gets_nothing_created_through_it(tmp_path: Path) -> None:
    """A8: the symlink check runs BEFORE any mkdir.
    Red-proof: move the check after `state.mkdir` and `state/` appears."""
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (proj / ".claude").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ScratchError):
        scratch_dir.scratch_path(proj, "lane")
    assert list(outside.iterdir()) == []


def test_the_acl_block_is_self_contained() -> None:
    """A7: scratch_dir RUNS the S5 block on its own, so every command it
    invokes must be defined inside it or be a built-in cmdlet, and it must
    not dot-source or read script-scope state. Red-proof: make
    Set-OwnerOnlyAcl call a helper defined elsewhere in the tee lib."""
    import re

    text = REPO.joinpath(*scratch_dir.ACL_LIB_REL).read_text(encoding="utf-8-sig")
    block = text[text.index(scratch_dir.ACL_BEGIN):text.index(scratch_dir.ACL_END)]
    code = "\n".join(line.split("#", 1)[0] for line in block.splitlines())
    defined = set(re.findall(r"^\s*function\s+([A-Za-z]+-[A-Za-z]+)", code, re.M))
    builtins: set[str] = set()
    invoked = set(re.findall(r"(?<![\w.:\[$-])([A-Z][a-z]+-[A-Z][A-Za-z]+)\b", code))
    assert defined == {"New-OwnerOnlyAcl", "Write-OwnerOnlyAcl", "Set-OwnerOnlyAcl"}
    assert invoked - defined - builtins == set(), invoked - defined - builtins
    assert "$script:" not in code and "$global:" not in code
    assert not re.search(r"^\s*\.\s", code, re.M), "the block must not dot-source"


@pytest.mark.skipif(os.name != "nt", reason="Windows access rules")
@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
def test_windows_the_folder_ends_with_one_rule_for_this_user(tmp_path: Path, monkeypatch, shell) -> None:
    exe = shutil.which(shell)
    if exe is None:
        pytest.skip(f"{shell} not installed")
    monkeypatch.setattr(scratch_dir.shutil, "which", lambda name: exe)
    target = tmp_path / "d"
    target.mkdir()
    assert scratch_dir._default_acl_runner(target) is True
    done = subprocess.run(["icacls", str(target)], capture_output=True, text=True, timeout=60)
    rules = [ln for ln in done.stdout.splitlines() if "(F)" in ln or "(I)" in ln]
    assert len(rules) == 1 and "(I)" not in rules[0], done.stdout


@pytest.mark.skipif(shutil.which("pwsh") is None or os.name == "nt", reason="pwsh on POSIX")
def test_a_refused_folder_says_why(tmp_path: Path, monkeypatch, capsys) -> None:
    lib = REPO.joinpath(*scratch_dir.ACL_LIB_REL)
    gate = "[System.PlatformID]::Win32NT) { return $true }"
    real = scratch_dir._owner_only_acl_script
    monkeypatch.setattr(scratch_dir, "_owner_only_acl_script",
                        lambda text: real(text).replace(gate, "'never') { return $true }").replace("-ne 'never'", "-eq 'never'"))
    assert gate in lib.read_text(encoding="utf-8-sig")
    assert scratch_dir._default_acl_runner(tmp_path) is False
    assert "scratch_dir: Windows says: " in capsys.readouterr().err
