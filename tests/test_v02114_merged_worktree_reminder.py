# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.114 — the SessionStart reminder about merged git worktrees.

The reminder (``vco_lib/merged_worktrees.py`` + the two thin hook wrappers
``templates/hooks/merged-worktree-reminder.{sh,ps1}``) never deletes anything
and never uses the network. Pinned here with real git repositories in
``tmp_path``:

  * merged and clean is listed with the exact quoted commands;
  * NOT listed: just created, unmerged, dirty, untracked file, locked,
    detached, default branch, owned by VCO's own sweep, in use by a process,
    or containing the session's cwd;
  * an ignored ``.env`` is named, with no remove command; ignored build
    output alone still gets the remove command;
  * a path with a space is quoted; nothing to say prints nothing; the hub
    unreachable still reports the project root;
  * the ``.sh`` hook and the ``.ps1`` hook (through the repo's pwsh test
    helper) emit ``additionalContext`` and stay silent under
    ``VCT_DISABLE_HOOKS``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.common.pwsh import PWSH_BASE_FLAGS

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import merged_worktrees as mw  # noqa: E402

HOOKS = REPO_ROOT / "templates" / "hooks"
_PS = shutil.which("pwsh") or shutil.which("powershell")
_BASH = shutil.which("bash")
_LEAK = ("CLAUDE_PROJECT_DIR", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
         "CLAUDE_CONFIG_DIR")


# ── helpers ──────────────────────────────────────────────────────────────


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _LEAK}
    env.update(GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.com",
               GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.com",
               GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, env=env, check=False)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _repo(base: Path, name: str = "proj") -> Path:
    repo = base / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".env\ntarget/\n", encoding="utf-8")
    _git(repo, "add", "a.txt", ".gitignore")
    _git(repo, "commit", "-qm", "init")
    return repo


def _worktree_with_commit(base: Path, repo: Path, name: str, branch: str,
                          merged: bool = True) -> Path:
    wt = base / name
    _git(repo, "worktree", "add", "-q", "-b", branch, str(wt), "main")
    (wt / "work.txt").write_text(f"work on {branch}\n", encoding="utf-8")
    _git(wt, "add", "work.txt")
    _git(wt, "commit", "-qm", f"work on {branch}")
    if merged:
        _git(repo, "merge", "-q", "--no-edit", branch)
    return wt


def _env(project: Path, **extra: str) -> dict[str, str]:
    base = child_env(
        CLAUDE_PROJECT_DIR=str(project),
        HOME=str(project.parent / "fakehome"),
        VCT_HUB_PORT="9",
        VCT_VENV="",
        WEAVIATE_URL="http://127.0.0.1:9",
    )
    base.update(extra)
    return base


def _run_cli(project: Path, *args: str, **env_extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "vco_lib.merged_worktrees", "report",
         "--project", str(project), *args],
        capture_output=True, text=True, env=child_env(_env(project, **env_extra)),
        cwd=str(project.parent), timeout=60,
    )


def _report(project: Path) -> str:
    proc = _run_cli(project)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


# ── pure decisions ───────────────────────────────────────────────────────


def test_verdict_is_tri_state():
    from dataclasses import replace

    wt = mw.Worktree(path="/w", branch="feat", head="a" * 40)
    base = mw.WorktreeFacts(has_own_commits=True, merged=True, clean=True, in_use=False)
    assert mw.verdict(wt, base) is True
    assert mw.verdict(wt, mw.WorktreeFacts(has_own_commits=True)) is None
    assert mw.verdict(wt, replace(base, in_use=True)) is False
    assert mw.verdict(wt, replace(base, merged=False)) is False
    assert mw.verdict(wt, replace(base, has_own_commits=None)) is None
    assert mw.verdict(wt, replace(base, default_branches=frozenset({"feat"}))) is False
    assert mw.verdict(mw.Worktree(path="/w", branch="feat", head="a" * 40, locked=True),
                      base) is False


def test_generated_table_separates_build_output_from_unknown_ignored():
    patterns = mw.parse_generated_patterns(
        "# comment\n__pycache__/\ntarget/\n*.pyc\n.env\n")
    assert mw.is_generated("target/", patterns)
    assert mw.is_generated("pkg/__pycache__/", patterns)
    assert mw.is_generated("a/b/mod.pyc", patterns)
    assert not mw.is_generated('"quoted path"', patterns)
    assert mw.classify_ignored(
        [".env", "target/", "secrets/", "debug.log", "pkg/__pycache__/"],
        mw.parse_generated_patterns("__pycache__/\ntarget/\n")) == [
            ".env", "secrets/", "debug.log"]


def test_build_report_honours_the_character_cap():
    long_dir = "/" + ("x" * 120)
    candidates = [mw.Candidate(path=f"{long_dir}/wt-{i}", branch=f"branch-{i}",
                               main=f"{long_dir}/main") for i in range(7)]
    text = mw.build_report(candidates)
    assert len(text) <= mw.MAX_CHARS
    assert "more merged worktree(s) not shown" in text
    assert mw.build_report([]) == ""


# ── listed and not listed (real git) ─────────────────────────────────────


def test_merged_and_clean_worktree_is_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-merged", "feature")
    out = _report(repo)
    assert wt.as_posix() in out
    assert "branch feature" in out
    assert f"git -C {repo.as_posix()} worktree remove {wt.as_posix()}" in out
    assert f"git -C {repo.as_posix()} branch -d feature" in out
    assert "Never use --force" in out
    assert len(out) <= mw.MAX_CHARS


def test_just_created_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = tmp_path / "wt-fresh"
    _git(repo, "worktree", "add", "-q", "-b", "fresh", str(wt), "main")
    assert _report(repo) == ""


def test_unmerged_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _worktree_with_commit(tmp_path, repo, "wt-unmerged", "unmerged", merged=False)
    assert _report(repo) == ""


def test_dirty_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-dirty", "dirty")
    (wt / "a.txt").write_text("changed\n", encoding="utf-8")
    assert _report(repo) == ""


def test_untracked_file_in_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-untracked", "untracked")
    (wt / "extra.txt").write_text("new\n", encoding="utf-8")
    assert _report(repo) == ""


def test_locked_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-locked", "locked")
    _git(repo, "worktree", "lock", str(wt))
    assert _report(repo) == ""


def test_detached_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    det = tmp_path / "wt-detached"
    _git(repo, "worktree", "add", "-q", "--detach", str(det), sha)
    assert _report(repo) == ""


def test_default_branch_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "dev")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", head)
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    wt = tmp_path / "wt-on-main"
    _git(repo, "worktree", "add", "-q", str(wt), "main")
    assert _report(repo) == ""


def test_worktree_owned_by_vco_sweep_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-agent", "swept")
    rec_dir = repo / ".claude" / "state" / "worktree-guard"
    rec_dir.mkdir(parents=True)
    (rec_dir / "wt-agent-a1.json").write_text(
        json.dumps({"name": "agent-a1", "path": str(wt), "status": "kept"}),
        encoding="utf-8")
    assert _report(repo) == ""


def test_where_use_cannot_be_asked_the_folder_is_not_touched_and_it_says_so(tmp_path, monkeypatch) -> None:
    """Windows: the only probe renames the folder; a reminder must not do that."""
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-win", "feat-win")
    _git(repo, "merge", "-q", "--no-edit", "feat-win")
    monkeypatch.setattr(mw, "_can_probe", lambda: False)
    monkeypatch.setattr(mw, "_probe_in_use", lambda *_a: pytest.fail("probed"))
    monkeypatch.setattr(mw, "_allowed_repo_roots", lambda p: [str(p)])
    text = mw.report(repo, session_cwd=str(tmp_path))
    assert Path(wt).name in text and "not known whether a program has it open" in text


@pytest.mark.skipif(sys.platform == "win32",
                    reason="the shared in-use probe reads /proc or lsof")
def test_in_use_worktree_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-busy", "busy")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(120)"],
        cwd=str(wt), stdout=subprocess.PIPE, text=True, env=child_env())
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        assert _report(repo) == ""
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_worktree_containing_session_cwd_is_not_listed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-cwd", "cwdwork")
    assert _run_cli(repo, "--cwd", str(wt)).stdout == ""
    sub = wt / "sub"
    sub.mkdir()
    assert _run_cli(repo, "--cwd", str(sub)).stdout == ""


# ── ignored files, quoting, empty, cap, hub ─────────────────────────────


def test_ignored_env_is_named_and_no_remove_command(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-env", "envwork")
    (wt / ".env").write_text("SECRET=1\n", encoding="utf-8")
    out = _report(repo)
    assert wt.as_posix() in out
    assert "ignored files not known build/dependency output: .env" in out
    assert "worktree remove" not in out
    assert "git -C" not in out


def test_ignored_build_output_only_still_gets_the_remove_command(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-build", "buildwork")
    (wt / "target").mkdir()
    (wt / "target" / "CACHEDIR.TAG").write_text("cache\n", encoding="utf-8")
    out = _report(repo)
    assert f"git -C {repo.as_posix()} worktree remove {wt.as_posix()}" in out
    assert "ignored files not known build/dependency output" not in out


def test_path_with_space_is_quoted(tmp_path: Path) -> None:
    base = tmp_path / "lanes dir"
    base.mkdir()
    repo = _repo(base, "proj dir")
    wt = _worktree_with_commit(base, repo, "wt with space", "feat-x")
    out = _report(repo)
    assert f"git -C '{repo.as_posix()}' worktree remove '{wt.as_posix()}'" in out
    assert f"git -C '{repo.as_posix()}' branch -d feat-x" in out


@pytest.mark.parametrize("value, posix, windows", [
    ("/a/b-1", "/a/b-1", "/a/b-1"), ("C:/x/w", "C:/x/w", "C:/x/w"), ("C:\\x\\w", "'C:\\x\\w'", "C:\\x\\w"),
    ("/a b", "'/a b'", "'/a b'"), ("/l/$old", "'/l/$old'", "'/l/$old'"), ("/l/`x`", "'/l/`x`'", "'/l/`x`'"),
    ("/it's", """'/it'"'"'s'""", '"/it\'s"'),
    ("/it\u2019s", "'/it\u2019s'", '"/it\u2019s"'),
    # Something in it would expand in double quotes: PowerShell form only.
    ("/it's $x", """'/it'"'"'s $x'""", "'/it''s $x'"),
])
def test_a_path_is_one_literal_argument_in_both_shells(value, posix, windows) -> None:
    assert mw._shell_word(value, windows=False) == posix
    assert mw._shell_word(value, windows=True) == windows


def test_nothing_to_say_prints_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    proc = _run_cli(repo)
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_hub_unreachable_still_reports_the_project_root(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-hub", "hubwork")
    # _env pins VCT_HUB_PORT=9: no hub answers for the project's code folders.
    out = _report(repo)
    assert wt.as_posix() in out
    assert f"git -C {repo.as_posix()} worktree remove {wt.as_posix()}" in out


def test_at_most_five_worktrees_plus_a_count(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for i in range(7):
        _worktree_with_commit(tmp_path, repo, f"wt-{i}", f"br-{i}")
    out = _report(repo)
    assert len(out) <= mw.MAX_CHARS
    listed = out.count("(branch br-")
    assert 1 <= listed <= mw.MAX_WORKTREES
    assert f"({7 - listed} more merged worktree(s) not shown.)" in out


# ── the hook wrappers ────────────────────────────────────────────────────


def _payload(project: Path) -> str:
    return json.dumps({"hook_event_name": "SessionStart", "source": "startup",
                       "cwd": str(project), "session_id": "s1"})


@pytest.mark.skipif(_BASH is None, reason="bash required")
def test_sh_hook_emits_additional_context(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-hook-sh", "hooksh")
    proc = subprocess.run([_BASH, str(HOOKS / "merged-worktree-reminder.sh")],
                          input=_payload(repo), capture_output=True, text=True,
                          env=_env(repo), cwd=str(repo), timeout=90)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    ctx = data["hookSpecificOutput"]["additionalContext"]
    assert wt.as_posix() in ctx
    assert f"git -C {repo.as_posix()} worktree remove {wt.as_posix()}" in ctx


@pytest.mark.skipif(_BASH is None, reason="bash required")
def test_sh_hook_is_silent_when_nothing_or_disabled(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    proc = subprocess.run([_BASH, str(HOOKS / "merged-worktree-reminder.sh")],
                          input=_payload(repo), capture_output=True, text=True,
                          env=_env(repo), cwd=str(repo), timeout=90)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    _worktree_with_commit(tmp_path, repo, "wt-hook-off", "hookoff")
    proc = subprocess.run([_BASH, str(HOOKS / "merged-worktree-reminder.sh")],
                          input=_payload(repo), capture_output=True, text=True,
                          env=_env(repo, VCT_DISABLE_HOOKS="1"), cwd=str(repo),
                          timeout=90)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


@pytest.mark.skipif(_PS is None, reason="pwsh/powershell required")
def test_ps1_hook_emits_additional_context(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wt = _worktree_with_commit(tmp_path, repo, "wt-hook-ps", "hookps")
    argv = [_PS, *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
            str(HOOKS / "merged-worktree-reminder.ps1")]
    proc = subprocess.run(argv, input=_payload(repo), capture_output=True,
                          text=True, env=_env(repo), cwd=str(repo), timeout=120)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    ctx = data["hookSpecificOutput"]["additionalContext"]
    assert wt.as_posix() in ctx
    assert f"git -C {repo.as_posix()} worktree remove {wt.as_posix()}" in ctx
