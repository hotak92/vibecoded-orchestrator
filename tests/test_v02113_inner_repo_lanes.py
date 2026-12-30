# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 - isolated agents in a project whose code lives in inner repositories.

A repository inside the project (or inside an enabled code folder) can be
reserved for a lane; its worktree is made outside the project, the reaper
removes the recorded directory, and a launch without a reservation says which
repositories the worktree does not contain, to the agent and to the coordinator.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

from tests.test_v02102_w6aa_lane_reservation import (  # noqa: F401 — fixtures
    _PS, _env, _git, _guard, _hook, _Hub, _record, _repo, _reserve, _stop, hub as hub)
from vco_lib import agent_alerts, codegraph_ignore_file, inner_repos
from vco_lib import lane_reservation as lr

REPO_ROOT = Path(__file__).resolve().parents[1]

FLAVOURS = [
    pytest.param("sh", id="sh", marks=pytest.mark.skipif(
        sys.platform == "win32",
        reason="bash .sh leg; Windows runs the .ps1 sibling: this test's [ps1] param")),
    pytest.param("ps1", id="ps1", marks=pytest.mark.skipif(_PS is None, reason="no pwsh on PATH")),
]


@pytest.fixture
def project(tmp_path: Path, hub: _Hub) -> Path:  # noqa: F811
    """A project repository with no code, and the code in ``code/api``."""
    p = _repo(tmp_path / "proj")
    _repo(p / "code" / "api", commits=2)
    hub.project_path = str(p)
    return p


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"this account cannot create symlinks: {exc}")


# ── what may be reserved ────────────────────────────────────────────────────


def test_inner_repo_is_reserved_outside_the_project(project: Path) -> None:
    rec = lr.reserve(project, project / "code" / "api", "HEAD", "lane/x", res_id="r1")
    assert rec["repo_toplevel"] == lr.norm(project / "code" / "api")
    lanes = project.parent / "proj.vco-lanes" / "code__api"
    assert rec["path"] == str(Path(lr.norm(project.parent)) / "proj.vco-lanes" / "code__api" / "lane-x-r1")
    assert rec["lanes_parent"] == lr.norm(lanes)


def test_a_folder_inside_a_repo_names_that_repo(project: Path) -> None:
    (project / "code" / "api" / "src").mkdir()
    (project / "docs").mkdir()
    inner = lr.reserve(project, project / "code" / "api" / "src", "HEAD", "b1")
    outer = lr.reserve(project, project / "docs", "HEAD", "b2")
    assert inner["repo_toplevel"] == lr.norm(project / "code" / "api")
    assert outer["repo_toplevel"] == lr.norm(project)


def test_inner_repo_of_a_code_folder(project: Path, tmp_path: Path, hub: _Hub) -> None:  # noqa: F811
    folder = tmp_path / "libs"
    _repo(folder / "one")
    with pytest.raises(lr.ReservationError, match="not allowed"):
        lr.reserve(project, folder / "one", "HEAD", "b")
    hub.extras = [{"path": str(folder), "enabled": True}]
    rec = lr.reserve(project, folder / "one", "HEAD", "b", res_id="i")
    assert rec["path"] == str(Path(lr.norm(tmp_path)) / "libs.vco-lanes" / "one" / "b-i")


def test_a_code_folder_inside_the_project_keeps_its_lanes_outside(project: Path, hub: _Hub) -> None:  # noqa: F811
    """An inner repository the user added as a code folder: beside IT is inside the project."""
    hub.extras = [{"path": str(project / "code" / "api"), "enabled": True}]
    rec = lr.reserve(project, project / "code" / "api", "HEAD", "b", res_id="i")
    assert Path(lr.norm(project)) not in Path(rec["path"]).parents


def test_dotdot_and_symlink_escapes_are_refused(project: Path, tmp_path: Path) -> None:
    other = _repo(tmp_path / "elsewhere" / "deep")
    with pytest.raises(lr.ReservationError, match="not allowed"):
        lr.reserve(project, project / ".." / "elsewhere" / "deep", "HEAD", "b")
    _symlink(project / "link", other)
    with pytest.raises(lr.ReservationError, match="not allowed"):
        lr.reserve(project, project / "link", "HEAD", "b")


def test_dotdot_after_a_symlink_is_judged_where_git_goes(project: Path, tmp_path: Path) -> None:
    """``proj/link/..`` reads as the project, but is the parent of the target."""
    outside = _repo(tmp_path / "outside")
    (outside / "sub").mkdir()
    _symlink(project / "link", outside / "sub")
    typed = str(project / "link") + os.sep + ".."
    if os.path.normcase(os.path.realpath(typed)) == lr.norm(project):
        pytest.skip("this OS resolves the text first, so git does too")
    with pytest.raises(lr.ReservationError, match="not allowed"):
        lr.reserve(project, typed, "HEAD", "b")


def test_core_worktree_leading_out_is_refused(project: Path, tmp_path: Path) -> None:
    out = tmp_path / "outside"
    out.mkdir()
    _git(project / "code" / "api", "config", "core.worktree", str(out))
    with pytest.raises(lr.ReservationError, match="not allowed"):
        lr.reserve(project, project / "code" / "api", "HEAD", "b")


def test_submodule_is_refused_with_the_reason(project: Path, tmp_path: Path, hub: _Hub) -> None:  # noqa: F811
    src = _repo(tmp_path / "src")
    _git(project, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(src), "mod")
    with pytest.raises(lr.ReservationError, match="submodule"):
        lr.reserve(project, project / "mod", "HEAD", "b")
    # A folder that is itself an allowed one stays allowed, as before.
    hub.extras = [{"path": str(project / "mod"), "enabled": True}]
    assert lr.reserve(project, project / "mod", "HEAD", "b")["repo_toplevel"] == lr.norm(project / "mod")


def test_linked_worktree_is_refused_with_the_reason(project: Path) -> None:
    _git(project / "code" / "api", "worktree", "add", "-q", "-b", "w", str(project / "wt"))
    with pytest.raises(lr.ReservationError, match="linked worktree"):
        lr.reserve(project, project / "wt", "HEAD", "b")


def test_git_folder_that_is_a_link_is_refused(project: Path, tmp_path: Path) -> None:
    other = _repo(tmp_path / "other")
    (project / "fake").mkdir()
    _symlink(project / "fake" / ".git", other / ".git")
    with pytest.raises(lr.ReservationError, match="is a link to"):
        lr.reserve(project, project / "fake", "HEAD", "b")


def test_repos_under_dot_claude_are_refused(project: Path) -> None:
    scratch = _repo(project / ".claude" / "state" / "scratch" / "x")
    with pytest.raises(lr.ReservationError, match="not project code"):
        lr.reserve(project, scratch, "HEAD", "b")


def test_a_code_folder_enabled_meanwhile_never_gets_a_lane_inside(
        project: Path, tmp_path: Path, hub: _Hub) -> None:  # noqa: F811
    lr.reserve(project, project / "code" / "api", "HEAD", "b", res_id="i")
    hub.extras = [{"path": str(tmp_path), "enabled": True}]
    from vco_lib import project_config
    project_config._test_clear_cache()
    with pytest.raises(lr.ReservationError, match="reserve again"):
        lr.consume(project, "agent-a1")
    assert not (tmp_path / "proj.vco-lanes").exists()


# ── the guard and the reaper, in the real order ─────────────────────────────


@pytest.mark.parametrize("flavour", FLAVOURS)
@pytest.mark.parametrize("merged", [False, True], ids=["unchanged", "merged"])
def test_guard_creates_and_reaper_removes_the_recorded_dirs(
        flavour: str, merged: bool, project: Path, hub: _Hub) -> None:  # noqa: F811
    env = _env(hub, project)
    api = project / "code" / "api"
    _reserve(project, api, "HEAD", "lane-a", env, "--id", "la")
    proc = _guard(flavour, "agent-in1", project, env)
    assert proc.returncode == 0, proc.stderr
    wt = Path(proc.stdout.strip().splitlines()[-1])
    lanes = project.parent / "proj.vco-lanes"
    assert os.path.samefile(wt.parent, lanes / "code__api") and (wt / "f.txt").is_file()
    assert _record(project, "agent-in1")["lanes_parent"] == str(wt.parent)
    assert _git(project, "status", "--porcelain", "--", "code").stdout.strip() == "?? code/"
    if merged:
        (wt / "new.txt").write_text("x\n", encoding="utf-8")
        _git(wt, "add", "new.txt")
        _git(wt, "commit", "-q", "-m", "work")
        _git(api, "merge", "-q", "lane-a")
    _stop(flavour, project, "in1", env)
    assert _record(project, "agent-in1")["status"] == "removed"
    assert not lanes.exists()


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_reaper_keeps_a_neighbour_lane(flavour: str, project: Path, hub: _Hub) -> None:  # noqa: F811
    env = _env(hub, project)
    _reserve(project, project / "code" / "api", "HEAD", "lane-a", env, "--id", "la")
    _guard(flavour, "agent-in1", project, env)
    other = project.parent / "proj.vco-lanes" / "other"
    other.mkdir()
    _stop(flavour, project, "in1", env)
    assert other.is_dir() and not (other.parent / "code__api").exists()


# ── launched without a reservation ──────────────────────────────────────────


@pytest.mark.parametrize("flavour", FLAVOURS)
@pytest.mark.parametrize("outer", ["repo", "no_commit", "no_repo"])
def test_unreserved_launch_tells_agent_and_coordinator(
        flavour: str, outer: str, tmp_path: Path) -> None:
    p = tmp_path / "proj"
    if outer == "repo":
        _repo(p)
    else:
        p.mkdir()
        if outer == "no_commit":
            _git(p, "init", "-q")
    (p / ".claude").mkdir()
    (p / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    _repo(p / "code" / "my api")
    env = _env(None, p)
    proc = _hook("worktree-guard", flavour, {
        "hook_event_name": "WorktreeCreate", "name": "agent-n1", "cwd": str(p),
        "session_id": "sess"}, p, env)
    assert proc.returncode == 0, proc.stderr
    start = _hook("subagent-start-isolation-check", flavour, {
        "hook_event_name": "SubagentStart", "agent_id": "n1", "agent_type": "x"}, p, env)
    told = json.loads(start.stdout)["hookSpecificOutput"]["additionalContext"]
    repo = (p / "code" / "my api").as_posix()
    command = f'-m vco_lib.lane_reservation reserve --project {p.as_posix()} --repo "{repo}" --base HEAD --branch '
    rows = [json.loads(line) for f in (p / ".claude" / "state").glob("agent_alerts_*.jsonl")
            for line in f.read_text(encoding="utf-8").splitlines()]
    assert [r["session_id"] for r in rows] == ["sess"]
    for text in (told, rows[0]["message"]):
        assert "code/my api" in text and command in text
    assert ("isolation is OFF" in told) == (outer == "no_repo")
    assert ("SNAPSHOT" in told) == (outer == "no_commit")


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_no_inner_repo_no_message(flavour: str, tmp_path: Path) -> None:
    p = _repo(tmp_path / "proj")
    proc = _guard(flavour, "agent-n1", p, _env(None, p))
    assert proc.returncode == 0, proc.stderr
    state = p / ".claude" / "state"
    assert not list(state.glob("agent_alerts_*")) and not list(state.glob("worktree-guard/notice-*"))


def test_the_printed_command_works(project: Path) -> None:
    text = inner_repos.launch_notice(project)
    line = next(ln for ln in text.splitlines() if "lane_reservation reserve" in ln)
    args = re.sub(r"^.*lane_reservation ", "", line).replace('"', "").split()
    assert lr.main(args) == 0
    assert lr.list_pending(project)[0]["repo_toplevel"] == lr.norm(project / "code" / "api")


def test_walk_leaves_out_what_no_lane_can_take(project: Path) -> None:
    _repo(project / "node_modules" / "dep")
    _repo(project / ".claude" / "state" / "x")
    (project / "empty").mkdir()
    _git(project / "empty", "init", "-q")
    _git(project / "code" / "api", "worktree", "add", "-q", "-b", "w", str(project / "wt"))
    assert inner_repos.find_inner_repos(project) == [project / "code" / "api"]


def _count_walks(monkeypatch) -> list:
    walks: list = []
    real = inner_repos._walk
    monkeypatch.setattr(inner_repos, "_walk", lambda *a: walks.append(1) or real(*a))
    return walks


def test_the_answer_is_kept_until_a_folder_changes(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "a" / "b" / "c" / "d" / "e" / "f").mkdir(parents=True)
    api = project / "code" / "api"
    (project / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    walks = _count_walks(monkeypatch)
    # Folders changed a moment ago are looked at again (v0.2.114): a repository
    # made in the same clock tick as the walk would otherwise stay unseen.
    assert inner_repos.find_inner_repos(project) == [api]
    assert inner_repos.find_inner_repos(project) == [api]
    assert len(walks) == 2
    for current, _dirs, _files in os.walk(project):
        os.utime(current, ns=(10**18, 10**18))
    walks.clear()
    for _ in range(3):
        assert inner_repos.find_inner_repos(project) == [api]
    assert len(walks) == 1
    deepest = project / "a" / "b" / "c" / "d" / "e" / "f"  # the last level looked at
    _git(deepest, "init", "-q")
    _git(deepest, "commit", "-q", "--allow-empty", "-m", "x")
    assert inner_repos.find_inner_repos(project) == [api, deepest]
    (project / ".vcoignore").write_text("code/\n", encoding="utf-8")
    codegraph_ignore_file._CACHE.clear()
    assert inner_repos.find_inner_repos(project) == [deepest]
    assert len(walks) == 3


def test_a_walk_out_of_time_is_not_repeated_at_every_launch(
        project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    walks = _count_walks(monkeypatch)
    for _ in range(2):
        assert inner_repos.find_inner_repos(project, budget_s=-1.0) == []
    assert len(walks) == 1
    real = inner_repos.time.time
    monkeypatch.setattr(inner_repos.time, "time", lambda: real() + inner_repos._UNCHECKED_CACHE_S + 1)
    assert inner_repos.find_inner_repos(project) == [project / "code" / "api"]


def test_a_plain_worktree_name_is_not_an_agent(project: Path, capsys: pytest.CaptureFixture) -> None:
    assert inner_repos._main(["--project", str(project), "--name", "mine"]) == 0
    assert capsys.readouterr().out == ""
    assert not agent_alerts.alert_file(str(project), "", "mine").exists()  # type: ignore[union-attr]


def test_depth_matches_the_launcher_walk() -> None:
    rs = (REPO_ROOT / "launcher/src-tauri/src/commands/worktree_repo_mode.rs").read_text(encoding="utf-8")
    m = re.search(r"const MAX_NESTED_SCAN_DEPTH: usize = (\d+);", rs)
    assert m and int(m.group(1)) == inner_repos.MAX_DEPTH
