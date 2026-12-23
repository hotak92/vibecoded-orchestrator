# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — four kinds of agent worktree the SessionStart sweep never
removed (they piled up under ``<project>/.claude/worktrees/``):

1. ``kept`` with HEAD still at its base (kept at its stop for a file the
   agent left, never committed): neither the unchanged rule (it wants a
   candidate) nor the merged rule (it wants HEAD past base) could take it.
   Now: after the same 7 idle days, through the same unchanged-and-clean
   decision.
2. Generated caches (VCO's own py-compile hook writes ``__pycache__/``) made
   an untouched worktree "changed". Now ignored entries listed in
   ``templates/hooks/_lib/worktree-generated-paths.txt`` (one table, both
   shells parse it) do not count; real files still do.
3. A lane merged by cherry-pick / rebase is no ancestor of the main branch.
   Now ``git cherry`` with no ``+`` line counts as merged; a git failure
   still keeps it.
4. A ``created`` record (the session died before SubagentStop) was never
   swept, and the record prune dropped records whose worktree still existed.
   Now worktree-guard stores the launching session, the sweep takes such a
   record of ANOTHER session after 7 idle days when unchanged and clean, and
   the prune keeps a record while its worktree exists.

Every new branch is tested both ways (act + leave alone), on .sh and .ps1.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.test_v02102_worktree_guard_no_head import (
    FLAVOURS,
    HOOKS,
    _LEAK_ENV_KEYS,
    _committed_repo,
    _git,
    _record,
    _run,
)
from tests.test_v02107_reap_interim import (
    _CWD_SCAN,
    _IN_USE_REASON,
    _age,
    _idle_process,
    _kept_with_commit,
    _rec_file,
    _registered,
    _rows,
    _session,
    _stop,
    _win_session,
    _windows_hooks,
)

DAY = 86400.0


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in _LEAK_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def _launch_in(flavour: str, repo: Path, agent_id: str, sid: str = "s1",
               transcript: Path | None = None) -> Path:
    """worktree-guard with the real payload's session_id / transcript_path."""
    payload = {"hook_event_name": "WorktreeCreate", "name": f"agent-{agent_id}",
               "cwd": str(repo), "session_id": sid}
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    proc = _run("worktree-guard", flavour, payload, repo)
    assert proc.returncode == 0, proc.stderr
    return Path(proc.stdout.strip().splitlines()[-1])


def _sweep_rows(repo: Path) -> list[dict]:
    return _rows(repo, "session-worktree-reap")


# ── 1. kept, HEAD still at base ─────────────────────────────────────────────


def _kept_unchanged(flavour: str, repo: Path, agent_id: str) -> Path:
    """Kept at its stop for a leftover file, which is then cleaned up."""
    wt = _launch_in(flavour, repo, agent_id)
    leftover = wt / "scratch.py"
    leftover.write_text("x = 1\n", encoding="utf-8")
    _stop(flavour, agent_id, repo, sid="s1")
    rec = _record(repo, agent_id)
    assert (rec["status"], rec["status_reason"]) == ("kept", "has_changes")
    leftover.unlink()
    return wt


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_kept_unchanged_worktree_idle_seven_days_is_removed(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_unchanged(flavour, repo, "kpu001")
    _age(repo, "kpu001", 8)
    _session(flavour, "SessionStart", repo, "s2")
    assert not wt.exists() and not _registered(repo, wt)
    rec = _record(repo, "kpu001")
    assert (rec["status"], rec["status_reason"]) == ("removed", "clean")
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["agent_id"], row["resolved_path"]) == ("reap_removed", "kpu001", str(wt))


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_kept_unchanged_worktree_younger_than_seven_days_stays(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_unchanged(flavour, repo, "kpu002")
    _age(repo, "kpu002", 6)
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "kpu002")["status"] == "kept"
    assert _sweep_rows(repo) == []


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_kept_unchanged_worktree_still_dirty_stays_silently(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _launch_in(flavour, repo, "kpu003")
    (wt / "scratch.py").write_text("x = 1\n", encoding="utf-8")
    _stop(flavour, "kpu003", repo, sid="s1")
    _age(repo, "kpu003", 8)
    _session(flavour, "SessionStart", repo, "s2")
    assert (wt / "scratch.py").is_file() and _registered(repo, wt)
    rec = _record(repo, "kpu003")
    assert (rec["status"], rec["status_reason"]) == ("kept", "has_changes"), "record untouched"
    assert _sweep_rows(repo) == [], "a dirty kept worktree must not log a row at every session start"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_kept_unchanged_worktree_of_the_current_session_stays(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_unchanged(flavour, repo, "kpu004")
    _age(repo, "kpu004", 30)
    _session(flavour, "SessionStart", repo, "s1", source="compact")
    assert wt.is_dir() and _record(repo, "kpu004")["status"] == "kept"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_kept_unchanged_worktree_whose_git_fails_stays(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_unchanged(flavour, repo, "kpu005")
    _age(repo, "kpu005", 8)
    gitfile = wt / ".git"
    saved = gitfile.read_text(encoding="utf-8")
    gitfile.write_text("gitdir: /nonexistent/broken\n", encoding="utf-8")
    try:
        _session(flavour, "SessionStart", repo, "s2")
    finally:
        gitfile.write_text(saved, encoding="utf-8")
    assert wt.is_dir() and (wt / "app.py").is_file()
    assert _record(repo, "kpu005")["status"] == "kept"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_kept_unchanged_worktree_a_process_works_in_is_deferred(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_unchanged(flavour, repo, "kpu006")
    _age(repo, "kpu006", 8)
    (wt / "sub").mkdir()
    proc = _idle_process(wt / "sub")
    try:
        _session(flavour, "SessionStart", repo, "s2")
    finally:
        proc.kill()
        proc.wait()
    assert wt.is_dir() and _record(repo, "kpu006")["status"] == "kept"
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["reason"]) == ("reap_deferred", _IN_USE_REASON)


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_idle_removal_git_refuses_is_logged_as_deferred(
        flavour: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B2-L1: a refused `git worktree remove` under rule (c) was swallowed on
    Linux/macOS (no row, silent retry every session start)."""
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_unchanged(flavour, repo, "kpu007")
    _age(repo, "kpu007", 8)
    real = shutil.which("git")
    assert real
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "git").write_text(
        "#!/bin/sh\ncase \" $* \" in *\" worktree remove \"*) echo 'fatal: refused by test' >&2; exit 1;; esac\n"
        f'exec "{real}" "$@"\n', encoding="utf-8")
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _registered(repo, wt)
    rec = _record(repo, "kpu007")
    assert (rec["status"], rec["status_reason"]) == ("kept", "has_changes"), "record untouched"
    row = _sweep_rows(repo)[-1]
    assert row["decision"] == "reap_deferred"
    assert row["reason"].startswith("git_refused:") and "refused by test" in row["reason"]


# ── 2. generated caches do not make a worktree "changed" ────────────────────


def _repo_ignoring(root: Path, patterns: str) -> Path:
    repo = _committed_repo(root)
    (repo / ".gitignore").write_text(patterns, encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore")
    return repo


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_worktree_with_only_generated_caches_is_a_candidate_and_goes(flavour: str, tmp_path: Path) -> None:
    repo = _repo_ignoring(tmp_path / "proj", "build/\n__pycache__/\n*.pyc\nnode_modules/\n")
    wt = _launch_in(flavour, repo, "gen001")
    (wt / "pkg" / "__pycache__").mkdir(parents=True)
    (wt / "pkg" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\0")
    (wt / "café" / "__pycache__").mkdir(parents=True)  # git quotes this path by default
    (wt / "café" / "__pycache__" / "m.pyc").write_bytes(b"\0")
    (wt / "loose.pyc").write_bytes(b"\0")
    (wt / "node_modules" / "x").mkdir(parents=True)
    (wt / "node_modules" / "x" / "i.js").write_text("1\n", encoding="utf-8")
    _stop(flavour, "gen001", repo, sid="s1")
    assert _record(repo, "gen001")["status"] == "reap_candidate"
    _age(repo, "gen001", 8)
    _session(flavour, "SessionStart", repo, "s2")
    assert not wt.exists() and not _registered(repo, wt)
    assert _record(repo, "gen001")["status"] == "removed"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_ignored_file_that_is_not_generated_still_keeps(flavour: str, tmp_path: Path) -> None:
    repo = _repo_ignoring(tmp_path / "proj", "__pycache__/\n*.log\n")
    wt = _launch_in(flavour, repo, "gen002")
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "a.pyc").write_bytes(b"\0")
    (wt / "findings.log").write_text("the agent's output\n", encoding="utf-8")
    _stop(flavour, "gen002", repo, sid="s1")
    rec = _record(repo, "gen002")
    assert (rec["status"], rec["status_reason"]) == ("kept", "has_changes")


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_untracked_cache_that_git_does_not_ignore_still_keeps(flavour: str, tmp_path: Path) -> None:
    """Only IGNORED entries are filtered: an untracked one is a real file to
    git (and `git worktree remove` would refuse it anyway)."""
    repo = _committed_repo(tmp_path / "proj")  # ignores build/ only
    wt = _launch_in(flavour, repo, "gen003")
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "a.pyc").write_bytes(b"\0")
    _stop(flavour, "gen003", repo, sid="s1")
    assert _record(repo, "gen003")["status"] == "kept"


_FILTER_IN = [
    "!! pkg/__pycache__/",
    "!! a/b.pyc",
    "!! node_modules/x/y.js",
    "!! build/",
    "!! foo.egg-info/",
    "!! .coverage",
    "!! .coverage.4242",
    "!! cmake-build-debug/",
    "!! deep/target/release/app",
    "!! report.md",
    "!! src/build.py",
    "!! \"we ird/__pycache__/\"",
    "?? __pycache__/x.pyc",
    " M app.py",
]
_FILTER_OUT = [
    "!! report.md",
    "!! src/build.py",
    "!! \"we ird/__pycache__/\"",
    "?? __pycache__/x.pyc",
    " M app.py",
]


def _filter(flavour: str, lib: Path, lines: list[str]) -> subprocess.CompletedProcess:
    from tests.common.pwsh import PWSH_BASE_FLAGS
    from tests.test_v02102_worktree_guard_no_head import _PS
    env = child_env()
    env["WT_LIB"] = str(lib)
    env["WT_LINES"] = "\n".join(lines)
    if flavour == "sh":
        argv = ["bash", "-c", '. "$WT_LIB"; printf "%s\\n" "$WT_LINES" | _wtrec_drop_generated']
    else:
        argv = [_PS, *PWSH_BASE_FLAGS, "-Command",
                ". $env:WT_LIB; Select-WtrecNotGenerated ($env:WT_LINES -split \"`n\")"]
    return subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_generated_filter_reads_the_one_table_identically(flavour: str) -> None:
    out = _filter(flavour, HOOKS / "_lib" / f"worktree-records.{flavour}", _FILTER_IN)
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == _FILTER_OUT
    assert out.stderr == ""


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_missing_generated_table_is_loud_and_drops_nothing(flavour: str, tmp_path: Path) -> None:
    dst = tmp_path / "hooks"
    shutil.copytree(HOOKS, dst)
    (dst / "_lib" / "worktree-generated-paths.txt").unlink()
    out = _filter(flavour, dst / "_lib" / f"worktree-records.{flavour}", _FILTER_IN)
    assert out.stdout.splitlines() == _FILTER_IN
    assert "[VCO broken install]" in out.stderr and "worktree-generated-paths.txt" in out.stderr


def test_generated_table_ships_with_the_hook_libs() -> None:
    from vco_lib.bundle_globs import hook_lib_data_globs
    table = HOOKS / "_lib" / "worktree-generated-paths.txt"
    assert any(table.match(g) for g in hook_lib_data_globs())
    raw = table.read_bytes()
    assert b"\r" not in raw and raw.isascii()
    rows = [r.strip() for r in raw.decode().splitlines() if r.strip() and not r.startswith("#")]
    assert "__pycache__/" in rows and "*.pyc" in rows
    assert not any(c in r for r in rows for c in "[]\\"), "only * and ? wildcards are portable"


# ── 3. merged by cherry-pick / rebase ───────────────────────────────────────


def _cherry_pick_onto_main(repo: Path, wt: Path, count: int = 1) -> None:
    """Advance main first, then copy the lane's last `count` commits."""
    (repo / "other.py").write_text("O = 1\n", encoding="utf-8")
    _git(repo, "add", "other.py")
    _git(repo, "commit", "-qm", "main moves on")
    shas = _git(wt, "rev-list", "--reverse", f"-{count}", "HEAD").stdout.split()
    for sha in shas:
        _git(repo, "cherry-pick", sha)


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_cherry_picked_lane_is_removed(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_with_commit(flavour, repo, "chp001")
    _cherry_pick_onto_main(repo, wt)
    assert _git(repo, "merge-base", "--is-ancestor", _git(wt, "rev-parse", "HEAD").stdout.strip(),
                "HEAD", check=False).returncode == 1
    _session(flavour, "SessionStart", repo, "s2")
    assert not wt.exists() and not _registered(repo, wt)
    rec = _record(repo, "chp001")
    assert (rec["status"], rec["status_reason"]) == ("removed", "merged_equivalent")
    assert (repo / "feature.py").read_text(encoding="utf-8") == "F = 1\n"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_partly_cherry_picked_lane_stays_silently(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_with_commit(flavour, repo, "chp002")
    (wt / "second.py").write_text("S = 1\n", encoding="utf-8")
    _git(wt, "add", "second.py")
    _git(wt, "commit", "-qm", "second, not picked")
    # Pick only the FIRST lane commit.
    first = _git(wt, "rev-parse", "HEAD~1").stdout.strip()
    (repo / "other.py").write_text("O = 1\n", encoding="utf-8")
    _git(repo, "add", "other.py")
    _git(repo, "commit", "-qm", "main moves on")
    _git(repo, "cherry-pick", first)
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "chp002")["status"] == "kept"
    assert _sweep_rows(repo) == []


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_cherry_picked_lane_with_changes_is_kept(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_with_commit(flavour, repo, "chp003")
    _cherry_pick_onto_main(repo, wt)
    (wt / "notes.md").write_text("unmerged thought\n", encoding="utf-8")
    _session(flavour, "SessionStart", repo, "s2")
    assert (wt / "notes.md").is_file()
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["reason"]) == ("reap_deferred", "has_changes")


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_cherry_lookup_that_fails_keeps_the_lane(flavour: str, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _kept_with_commit(flavour, repo, "chp004")
    _cherry_pick_onto_main(repo, wt)
    real = shutil.which("git")
    assert real
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "git").write_text(
        "#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = cherry ] && exit 128; done\n"
        f'exec "{real}" "$@"\n', encoding="utf-8")
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "chp004")["status"] == "kept"
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["reason"]) == ("reap_deferred", "ancestry_unknown")


def _lane_with_merge(flavour: str, repo: Path, agent_id: str, evil: bool) -> Path:
    """A detached lane whose HEAD is a MERGE commit (lane commit + side
    commit), with both ordinary commits then cherry-picked onto main. With
    ``evil`` the merge commit carries a file of its own (a conflict
    resolution / evil merge) that exists nowhere else."""
    wt = _kept_with_commit(flavour, repo, agent_id)
    lane = _git(wt, "rev-parse", "HEAD").stdout.strip()
    base = _record(repo, agent_id)["base"]
    _git(wt, "switch", "-q", "--detach", base)
    (wt / "side.py").write_text("S = 1\n", encoding="utf-8")
    _git(wt, "add", "side.py")
    _git(wt, "commit", "-qm", "side work")
    side = _git(wt, "rev-parse", "HEAD").stdout.strip()
    _git(wt, "switch", "-q", "--detach", lane)
    _git(wt, "merge", "-q", "--no-ff", "--no-commit", side)
    if evil:
        (wt / "evil.py").write_text("E = 1  # only in the merge commit\n", encoding="utf-8")
        _git(wt, "add", "evil.py")
    _git(wt, "commit", "-qm", "merge side")
    assert _git(wt, "rev-list", "--merges", "-1", "HEAD").stdout.strip()
    (repo / "other.py").write_text("O = 1\n", encoding="utf-8")
    _git(repo, "add", "other.py")
    _git(repo, "commit", "-qm", "main moves on")
    _git(repo, "cherry-pick", lane)
    _git(repo, "cherry-pick", side)
    cherry = _git(repo, "cherry", "HEAD", _git(wt, "rev-parse", "HEAD").stdout.strip()).stdout
    assert cherry and all(x.startswith("- ") for x in cherry.splitlines()), cherry
    return wt


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_lane_whose_merge_commit_holds_unique_content_is_kept(flavour: str, tmp_path: Path) -> None:
    """B2-M1: `git cherry` skips merge commits, so the cherry rule alone read
    this lane as merged and removed the only copy of evil.py."""
    repo = _committed_repo(tmp_path / "proj")
    wt = _lane_with_merge(flavour, repo, "chp005", evil=True)
    _session(flavour, "SessionStart", repo, "s2")
    assert (wt / "evil.py").is_file() and _registered(repo, wt)
    assert _record(repo, "chp005")["status"] == "kept"
    assert _sweep_rows(repo) == [], "not provably merged: kept silently, like a `+` line"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_lane_whose_merge_commit_adds_nothing_of_its_own_is_removed(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _lane_with_merge(flavour, repo, "chp006", evil=False)
    _session(flavour, "SessionStart", repo, "s2")
    assert not wt.exists() and not _registered(repo, wt)
    rec = _record(repo, "chp006")
    assert (rec["status"], rec["status_reason"]) == ("removed", "merged_equivalent")


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_lane_with_a_merge_commit_whose_content_check_fails_is_deferred(
        flavour: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _lane_with_merge(flavour, repo, "chp007", evil=False)
    real = shutil.which("git")
    assert real
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "git").write_text(
        "#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = --merges ] && exit 128; done\n"
        f'exec "{real}" "$@"\n', encoding="utf-8")
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "chp007")["status"] == "kept"
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["reason"]) == ("reap_deferred", "ancestry_unknown")


# ── 4. created records of a session that died before SubagentStop ──────────


def _orphan(flavour: str, repo: Path, tmp_path: Path, agent_id: str,
            days: float = 8.0) -> tuple[Path, Path]:
    transcript = tmp_path / f"parent-{agent_id}.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    wt = _launch_in(flavour, repo, agent_id, sid="s1", transcript=transcript)
    _age(repo, agent_id, days, transcript)
    return wt, transcript


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_guard_records_the_launching_session(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    transcript = tmp_path / "parent.jsonl"
    _launch_in(flavour, repo, "org000", sid="sess-A", transcript=transcript)
    rec = _record(repo, "org000")
    assert (rec["status"], rec["launch_session"], rec["launch_transcript"]) == (
        "created", "sess-A", str(transcript))


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_orphaned_created_worktree_idle_seven_days_is_removed(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, _ = _orphan(flavour, repo, tmp_path, "org001")
    _session(flavour, "SessionStart", repo, "s2")
    assert not wt.exists() and not _registered(repo, wt)
    rec = _record(repo, "org001")
    assert (rec["status"], rec["status_reason"]) == ("removed", "clean")
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["agent_id"]) == ("reap_removed", "org001")


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_created_worktree_younger_than_seven_days_stays(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, _ = _orphan(flavour, repo, tmp_path, "org002", days=6)
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "org002")["status"] == "created"
    assert _sweep_rows(repo) == []


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_created_worktree_whose_launching_chat_still_moves_stays(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, transcript = _orphan(flavour, repo, tmp_path, "org003")
    os.utime(transcript, None)  # the parent chat wrote just now
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "org003")["status"] == "created"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_created_worktree_of_the_current_session_stays(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, _ = _orphan(flavour, repo, tmp_path, "org004", days=30)
    _session(flavour, "SessionStart", repo, "s1", source="resume")
    assert wt.is_dir() and _record(repo, "org004")["status"] == "created"


@pytest.mark.parametrize("flavour", FLAVOURS)
@pytest.mark.parametrize("change", ["untracked", "modified", "commit"])
def test_changed_created_worktree_stays_silently(flavour: str, change: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, _ = _orphan(flavour, repo, tmp_path, "org005")
    if change == "untracked":
        (wt / "notes.md").write_text("work\n", encoding="utf-8")
    elif change == "modified":
        (wt / "app.py").write_text("print('v2')\n", encoding="utf-8")
    else:
        (wt / "f.py").write_text("F = 1\n", encoding="utf-8")
        _git(wt, "add", "f.py")
        _git(wt, "commit", "-qm", "agent work")
    _age(repo, "org005", 8)
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _registered(repo, wt)
    assert _record(repo, "org005")["status"] == "created", "record untouched"
    assert _sweep_rows(repo) == []


def _legacy(flavour: str, repo: Path, tmp_path: Path, agent_id: str, days: float) -> Path:
    """A `created` record as worktree-guard wrote it before v0.2.111: no
    launch_session, no launch_transcript."""
    wt, transcript = _orphan(flavour, repo, tmp_path, agent_id, days=days)
    rec = _record(repo, agent_id)
    del rec["launch_session"]
    rec.pop("launch_transcript", None)
    _rec_file(repo, agent_id).write_text(json.dumps(rec), encoding="utf-8")
    _age(repo, agent_id, days, transcript)
    return wt


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_created_worktree_without_a_launch_session_stays_within_retention(
        flavour: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Records written before v0.2.111 carry no launch_session: nothing says
    whose they are, so they wait out the transcript retention (max(30,
    cleanupPeriodDays)) plus the 7 abandon days: 30 days is not enough."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    repo = _committed_repo(tmp_path / "proj")
    wt = _legacy(flavour, repo, tmp_path, "org006", days=30)
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "org006")["status"] == "created"
    assert _sweep_rows(repo) == []


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_legacy_created_worktree_past_retention_is_removed(
        flavour: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B2-L2: past retention no session can resume the agent; unchanged and
    clean, it goes through the same decision as rule (c)."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    repo = _committed_repo(tmp_path / "proj")
    wt = _legacy(flavour, repo, tmp_path, "org010", days=38)
    _session(flavour, "SessionStart", repo, "s2")
    assert not wt.exists() and not _registered(repo, wt)
    rec = _record(repo, "org010")
    assert (rec["status"], rec["status_reason"]) == ("removed", "clean")
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["agent_id"]) == ("reap_removed", "org010")


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_legacy_created_worktree_within_a_longer_cleanup_period_stays(
        flavour: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    repo = _committed_repo(tmp_path / "proj")
    (repo / ".claude").mkdir(exist_ok=True)
    (repo / ".claude" / "settings.local.json").write_text(
        json.dumps({"cleanupPeriodDays": 90}), encoding="utf-8")
    wt = _legacy(flavour, repo, tmp_path, "org011", days=38)
    _session(flavour, "SessionStart", repo, "s2")
    assert wt.is_dir() and _record(repo, "org011")["status"] == "created"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_legacy_created_worktree_with_changes_stays_silently(
        flavour: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    repo = _committed_repo(tmp_path / "proj")
    wt = _legacy(flavour, repo, tmp_path, "org012", days=38)
    (wt / "work.py").write_text("W = 1\n", encoding="utf-8")
    _age(repo, "org012", 38)
    _session(flavour, "SessionStart", repo, "s2")
    assert (wt / "work.py").is_file() and _record(repo, "org012")["status"] == "created"
    assert _sweep_rows(repo) == []


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_created_worktree_a_process_works_in_is_deferred(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, _ = _orphan(flavour, repo, tmp_path, "org007")
    (wt / "sub").mkdir()
    proc = _idle_process(wt / "sub")
    try:
        _session(flavour, "SessionStart", repo, "s2")
    finally:
        proc.kill()
        proc.wait()
    assert wt.is_dir() and _record(repo, "org007")["status"] == "created"
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["reason"]) == ("reap_deferred", _IN_USE_REASON)
    if _CWD_SCAN:
        _session(flavour, "SessionStart", repo, "s3")
        assert not wt.exists()


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_windows_orphaned_created_worktree_goes_once_windows_lets_it_go(
        flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, _ = _orphan(flavour, repo, tmp_path, "org008")
    _win_session(flavour, _windows_hooks(flavour, tmp_path), repo, "s2")
    assert not wt.exists() and _record(repo, "org008")["status"] == "removed"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_windows_orphaned_created_worktree_in_use_is_kept_whole(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt, _ = _orphan(flavour, repo, tmp_path, "org009")
    wt.parent.chmod(0o555)
    try:
        _win_session(flavour, _windows_hooks(flavour, tmp_path), repo, "s2")
    finally:
        wt.parent.chmod(0o755)
    assert (wt / "app.py").is_file() and _registered(repo, wt)
    assert _record(repo, "org009")["status"] == "created"
    row = _sweep_rows(repo)[-1]
    assert (row["decision"], row["reason"]) == ("reap_deferred", "in_use")


# ── 4b. the record prune never orphans a live worktree ──────────────────────


def _prune_via_guard(flavour: str, repo: Path) -> None:
    """worktree-guard prunes the record directory on every launch."""
    _launch_in(flavour, repo, "prn-trigger")


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_prune_keeps_a_record_whose_worktree_exists(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _launch_in(flavour, repo, "prn001")
    _stop(flavour, "prn001", repo, sid="s1")
    old = time.time() - 100 * DAY
    os.utime(_rec_file(repo, "prn001"), (old, old))
    _prune_via_guard(flavour, repo)
    assert wt.is_dir()
    assert _rec_file(repo, "prn001").is_file(), "the sweep's only pointer to a live worktree"


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_prune_drops_a_stale_record_whose_worktree_is_gone(flavour: str, tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path / "proj")
    wt = _launch_in(flavour, repo, "prn002")
    _git(repo, "worktree", "remove", str(wt))
    old = time.time() - 100 * DAY
    os.utime(_rec_file(repo, "prn002"), (old, old))
    _prune_via_guard(flavour, repo)
    assert not _rec_file(repo, "prn002").exists()


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_prune_still_drops_an_in_place_record(flavour: str, tmp_path: Path) -> None:
    """in_place records point at the user's own folder (always there) and are
    never reaped: they keep ageing out."""
    repo = _committed_repo(tmp_path / "proj")
    d = repo / ".claude" / "state" / "worktree-guard"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "wt-agent-prn003.json"
    p.write_text(json.dumps({"name": "agent-prn003", "mode": "in_place", "path": str(repo),
                             "base": "", "toplevel": "", "status": "created"}), encoding="utf-8")
    old = time.time() - 100 * DAY
    os.utime(p, (old, old))
    _prune_via_guard(flavour, repo)
    assert not p.exists()
