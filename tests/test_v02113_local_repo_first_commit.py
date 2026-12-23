# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""VCO's one commit in the local-only repository it created: knowledge notes
and .gitignore, nothing else, and only when the repository is provably VCO's
and still empty. Real git repositories, a real-schema launcher.db; and the
isolated-agent hook (both flavours) keeps giving agents the project's code
while HEAD holds only those notes."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from tests.common.launcher_db_fixture import make_launcher_db
from tests.test_v02102_worktree_guard_no_head import (
    FLAVOURS, _guard, _log_rows, _notice)
from vco_lib import local_repo_first_commit as fc

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_BLOCK = ("\n# --- VCO local-only repo guard (created by VCO) ---\n"
               "/Code/app/\n.claude/state/\n")

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@pytest.fixture(autouse=True)
def _no_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A machine where git knows no user."""
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{who}_NAME", raising=False)
        monkeypatch.delenv(f"GIT_{who}_EMAIL", raising=False)
    for key in ("EMAIL", "GIT_DIR", "GIT_INDEX_FILE", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(key, raising=False)
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tuseConfigOnly = true\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=check,
                          capture_output=True, text=True).stdout.strip()


def _project(tmp: Path, *, init: bool = True) -> Path:
    p = tmp / "proj"
    (p / "knowledge" / "concepts").mkdir(parents=True)
    (p / "knowledge" / "concepts" / "note à.md").write_text("# N\n", encoding="utf-8")
    (p / "knowledge" / "top.md").write_text("# T\n", encoding="utf-8")
    (p / "knowledge" / ".node_formats.json").write_text("{}", encoding="utf-8")
    (p / "main.py").write_text("print('code')\n", encoding="utf-8")
    (p / "README.md").write_text("mine\n", encoding="utf-8")
    (p / ".gitignore").write_text(GUARD_BLOCK, encoding="utf-8")
    if init:
        _git(p, "init", "-q", "--initial-branch=main")
    return p


def _db(tmp: Path, folder: Path, mode: Optional[str] = "local_init") -> Path:
    return make_launcher_db(
        tmp, projects=[{"project_id": "p1", "name": "P", "folder_path": folder}],
        module_settings=[("p1", "orchestrator-core", "worktree_repo_mode",
                          json.dumps(mode))] if mode else [])


NOTES = [".gitignore", "knowledge/concepts/note à.md", "knowledge/top.md"]


def _head_files(p: Path) -> "list[str]":
    return sorted(f for f in _git(p, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0") if f)


def test_the_first_commit_holds_only_the_notes_and_the_gitignore(tmp_path):
    p, lines = _project(tmp_path), []
    db = _db(tmp_path, p)
    state, sha = fc.make_first_commit(p, log=lines.append, db_path=db)
    assert (state, sha) == ("committed", _git(p, "rev-parse", "HEAD")), lines
    assert _head_files(p) == NOTES
    assert _git(p, "symbolic-ref", "HEAD") == "refs/heads/main"
    # the user's files are neither tracked nor staged, the notes are clean
    status = _git(p, "status", "--porcelain", "-uall").splitlines()
    assert status == ["?? README.md", "?? knowledge/.node_formats.json", "?? main.py"]
    assert _git(p, "log", "-1", "--format=%an <%ae>|%cn") == "VCO <vco@vco.invalid>|VCO"
    assert _git(p, "config", "--local", "--get-regexp", "user", check=False) == ""
    # once: the next bundle update leaves it alone, silently
    lines.clear()
    assert fc.make_first_commit(p, log=lines.append, db_path=db) == ("not_applicable", "")
    assert _git(p, "rev-parse", "HEAD") == sha and lines == []


def test_the_users_identity_is_used_and_no_git_hook_runs(tmp_path):
    p = _project(tmp_path)
    _git(p, "config", "user.name", "Ada")
    _git(p, "config", "user.email", "ada@example.invalid")
    _git(p, "config", "commit.gpgsign", "true")
    for name in ("pre-commit", "commit-msg", "post-commit"):
        hook = p / ".git" / "hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\ntouch hook-ran\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
    assert fc.make_first_commit(p, db_path=_db(tmp_path, p))[0] == "committed"
    assert _git(p, "log", "-1", "--format=%an <%ae>") == "Ada <ada@example.invalid>"
    assert not (p / "hook-ran").exists()


def _remote(p: Path) -> None:
    _git(p, "remote", "add", "origin", "https://example.invalid/x.git")


def _staged(p: Path) -> None:
    _git(p, "add", "main.py")


def _other_branch(p: Path) -> None:
    _git(p, "-c", "user.name=u", "-c", "user.email=u@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "mine")
    _git(p, "symbolic-ref", "HEAD", "refs/heads/empty")


def _no_guard(p: Path) -> None:
    (p / ".gitignore").write_text("mine\n", encoding="utf-8")


def _merging(p: Path) -> None:
    (p / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")


def _enclosed(p: Path) -> None:
    shutil.rmtree(p / ".git")
    _git(p.parent, "init", "-q")


@pytest.mark.parametrize("spoil, why", [
    (_remote, "remote"), (_staged, "staged"), (_other_branch, "another branch"),
    (_no_guard, "guard block"), (_merging, "in progress"),
    (_enclosed, "top level")])
def test_any_doubt_changes_nothing_and_is_one_log_line(tmp_path, spoil, why):
    p, lines = _project(tmp_path), []
    db = _db(tmp_path, p)
    spoil(p)
    before = (_git(p, "for-each-ref"), _git(p, "ls-files", "-s"))
    state, detail = fc.make_first_commit(p, log=lines.append, db_path=db)
    assert state == "skipped" and why in detail
    assert len(lines) == 1 and why in lines[0]
    assert (_git(p, "for-each-ref"), _git(p, "ls-files", "-s")) == before
    assert _git(p, "rev-parse", "--verify", "-q", "HEAD", check=False) == ""


@pytest.mark.parametrize("mode", [None, "use_existing", "no_repo",
                                  "use_existing_remote"])
def test_a_repository_vco_did_not_create_is_left_alone(tmp_path, mode):
    p, lines = _project(tmp_path), []
    assert fc.make_first_commit(p, log=lines.append, db_path=_db(tmp_path, p, mode)
                                ) == ("not_applicable", "")
    assert lines == [] and _git(p, "for-each-ref") == ""


def test_an_unreadable_launcher_db_is_a_doubt(tmp_path):
    p = _project(tmp_path)
    db = tmp_path / "launcher.db"
    db.write_bytes(b"not a database")
    assert fc.make_first_commit(p, db_path=db)[0] in ("skipped", "not_applicable")
    assert _git(p, "for-each-ref") == ""


def test_a_commit_made_meanwhile_wins(tmp_path, monkeypatch):
    p = _project(tmp_path)
    real = fc._identity_env

    def race(folder: Path) -> "dict[str, str]":
        _git(p, "-c", "user.name=u", "-c", "user.email=u@example.invalid",
             "commit", "-q", "--allow-empty", "-m", "mine")
        return real(folder)

    monkeypatch.setattr(fc, "_identity_env", race)
    assert fc.make_first_commit(p, db_path=_db(tmp_path, p))[0] == "skipped"
    assert _git(p, "log", "--format=%s") == "mine"
    assert _git(p, "ls-files") == ""


def test_a_users_commit_of_the_same_notes_meanwhile_stays_as_it_is(tmp_path, monkeypatch):
    p = _project(tmp_path)
    real = fc._identity_env

    def race(folder: Path) -> "dict[str, str]":
        _git(p, "add", "knowledge/top.md")
        _git(p, "-c", "user.name=u", "-c", "user.email=u@example.invalid",
             "commit", "-q", "-m", "mine")
        return real(folder)

    monkeypatch.setattr(fc, "_identity_env", race)
    assert fc.make_first_commit(p, db_path=_db(tmp_path, p))[0] == "skipped"
    assert _git(p, "ls-files") == "knowledge/top.md"
    assert _git(p, "diff", "--cached", "--name-only") == ""


def _killed_at(monkeypatch, step: str) -> None:
    """The process dies right before its git *step* (nothing after it runs)."""
    real = fc._run

    def run(folder, args, **kw):
        if step in args:
            raise KeyboardInterrupt
        return real(folder, args, **kw)

    monkeypatch.setattr(fc, "_run", run)


@pytest.mark.parametrize("step", ["update-ref", "--index-info"])
@pytest.mark.parametrize("staged_since", [False, True])
def test_a_run_killed_between_its_two_writes(tmp_path, monkeypatch, step, staged_since):
    p = _project(tmp_path)
    db = _db(tmp_path, p)
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        _killed_at(m, step)
        fc.make_first_commit(p, db_path=db)
    status = _git(p, "status", "--porcelain")
    assert not re.search(r"^.?D", status, re.M), status
    (p / "knowledge" / "top.md").write_text("# T, edited since\n", encoding="utf-8")
    if staged_since:
        _git(p, "add", "main.py")
        before = _git(p, "ls-files", "-s")
        state, why = fc.make_first_commit(p, db_path=db)
        assert state == "skipped" and "staged" in why
        assert _git(p, "ls-files", "-s") == before
        return
    assert fc.make_first_commit(p, db_path=db)[0] == "committed"
    assert _head_files(p) == NOTES
    assert _git(p, "show", "HEAD:knowledge/top.md") == "# T, edited since"
    assert _git(p, "diff", "--cached", "--name-only") == ""
    assert not (p / ".git" / fc._RUN_MARKER).exists()


# (update-ref, unedited) is no case: the run already staged that very content.
@pytest.mark.parametrize("step,edited", [
    ("update-ref", True), ("--index-info", True), ("--index-info", False)])
def test_a_note_staged_after_a_killed_run_stays_staged(tmp_path, monkeypatch, step, edited):
    """A note the user stages looks like one of the run's own; only the exact
    index the run wrote is taken back."""
    p = _project(tmp_path)
    db = _db(tmp_path, p)
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        _killed_at(m, step)
        fc.make_first_commit(p, db_path=db)
    if edited:
        (p / "knowledge" / "top.md").write_text("# T, mine\n", encoding="utf-8")
    _git(p, "add", "knowledge/top.md")
    before = _git(p, "ls-files", "-s")
    state, why = fc.make_first_commit(p, db_path=db)
    assert (state, "staged" in why) == ("skipped", True)
    assert _git(p, "ls-files", "-s") == before
    assert not (p / ".git" / fc._RUN_MARKER).exists()


def test_the_users_own_first_commit_ends_a_killed_run(tmp_path, monkeypatch):
    p = _project(tmp_path)
    db = _db(tmp_path, p)
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        _killed_at(m, "update-ref")
        fc.make_first_commit(p, db_path=db)
    _git(p, "-c", "user.name=U", "-c", "user.email=u@example.invalid",
         "commit", "-q", "-m", "mine")
    head = _git(p, "rev-parse", "HEAD")
    assert fc.make_first_commit(p, db_path=db) == (fc.NOT_APPLICABLE, "")
    assert not (p / ".git" / fc._RUN_MARKER).exists()
    assert _git(p, "rev-parse", "HEAD") == head


def test_notes_the_user_staged_are_not_taken_for_a_killed_run(tmp_path):
    p = _project(tmp_path)
    _git(p, "add", "knowledge/top.md")
    assert fc.make_first_commit(p, db_path=_db(tmp_path, p))[0] == "skipped"
    assert _git(p, "ls-files") == "knowledge/top.md"


def test_the_guard_marker_is_the_one_the_launcher_writes():
    rust = (REPO_ROOT / "launcher/src-tauri/src/commands/worktree_repo_mode.rs"
            ).read_text(encoding="utf-8")
    m = re.search(r'const MARKER_PREFIX: &str = "([^"]+)"', rust)
    assert m and m.group(1) == fc.GUARD_MARKER


def test_every_bundle_run_makes_it(tmp_path, monkeypatch):
    from vco_lib import project_init

    p = _project(tmp_path)
    monkeypatch.setenv("VCT_LAUNCHER_DB_PATH", str(_db(tmp_path, p)))
    orch = tmp_path / "orch"
    (orch / "templates").mkdir(parents=True)
    result = project_init.install_project_bundle(p, orchestrator_root=orch, dry_run=True)
    assert "local_repo_first_commit" not in result and _git(p, "for-each-ref") == ""
    result = project_init.install_project_bundle(p, orchestrator_root=orch,
                                                 update_mode=True)
    assert result["local_repo_first_commit"]["state"] == "committed", result
    assert _head_files(p) == NOTES
    log = (p / ".claude/logs/bundle-install.log").read_text(encoding="utf-8")
    assert log.count("NOTE first commit of the local git repository") == 1, log


# ── isolated agents while HEAD holds only the notes ─────────────────────────


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_an_isolated_agent_still_gets_the_projects_code(flavour, tmp_path):
    p = _project(tmp_path)
    assert fc.make_first_commit(p, db_path=_db(tmp_path, p))[0] == "committed"
    head = _git(p, "rev-parse", "HEAD")
    proc = _guard(flavour, "agent-notes", p)
    assert proc.returncode == 0, proc.stderr
    wt = Path(proc.stdout.strip().splitlines()[-1])
    assert (wt / "main.py").read_text(encoding="utf-8") == "print('code')\n"
    assert _log_rows(p)[-1]["reason"] == "worktree_add_snapshot_notes_only"
    text = _notice(p, "agent-notes").read_text(encoding="utf-8")
    assert "only knowledge notes committed" in text
    assert _git(p, "rev-parse", "HEAD") == head and _git(p, "ls-files", "-z") != ""
    # the printed way back works on a notes-only HEAD too
    (wt / "main.py").write_text("print('v2')\n", encoding="utf-8")
    cmd = text.split("brings your changes back: ", 1)[1].strip()
    run = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert (p / "main.py").read_text(encoding="utf-8") == "print('v2')\n"


@pytest.mark.parametrize("flavour", FLAVOURS)
@pytest.mark.parametrize("case", ["code committed", "nothing but notes"])
def test_a_head_that_is_enough_is_used(flavour, case, tmp_path):
    p = _project(tmp_path)
    assert fc.make_first_commit(p, db_path=_db(tmp_path, p))[0] == "committed"
    if case == "code committed":
        _git(p, "add", "main.py")
        _git(p, "-c", "user.name=u", "-c", "user.email=u@example.invalid",
             "commit", "-q", "-m", "code")
    else:
        (p / "main.py").unlink()
        (p / "README.md").unlink()
        with (p / ".git" / "info" / "exclude").open("a", encoding="utf-8") as fh:
            fh.write(".claude/\n")
    proc = _guard(flavour, "agent-head", p)
    assert proc.returncode == 0, proc.stderr
    assert _log_rows(p)[-1]["reason"] == "worktree_add_detached_head"
    assert not _notice(p, "agent-head").exists()
    assert os.path.isdir(proc.stdout.strip().splitlines()[-1])
