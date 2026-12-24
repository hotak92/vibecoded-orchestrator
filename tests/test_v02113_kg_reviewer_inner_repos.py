# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The KG commit reviewer reviews the commit that was made, wherever inside
the project it was made.

Field: a project folder holding knowledge/ and nine repositories was never
reviewed. The hook read HEAD of the project folder (which had no commit),
wrote "unknown" as the last reviewed commit, and from then on skipped every
commit as already reviewed. Real git repositories throughout; ``claude`` is
always faked."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.test_v02102_w6n_kg_reviewer_fixes import (  # noqa: E402
    _hook_cmd, _install_chain)
from tests.test_v02103_kg_reviewer_safety import _FAKE_REVIEWER  # noqa: E402
from tests import test_v02105_kg_reviewer_queue as _queue_tests  # noqa: E402
from vco_lib import kg_reviewer_commit as kc  # noqa: E402
from vco_lib import kg_reviewer_guard as guard  # noqa: E402
from vco_lib import kg_reviewer_prompt as prompt_mod  # noqa: E402
from vco_lib import kg_reviewer_queue as q  # noqa: E402
from vco_lib.git_commit_gate import command_commit_dirs  # noqa: E402

SIBLINGS = [
    pytest.param("sh", marks=pytest.mark.skipif(
        sys.platform == "win32",
        reason="bash .sh leg; Windows runs the .ps1 sibling: this test's [ps1] param")),
    "ps1",
]
APP = "Code/app"
#: The backend with every model faked (that module's fixture).
chain = _queue_tests.chain


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, text: str = "x\n", *extra: str) -> str:
    """Commit one file; what git printed."""
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "--", name)
    return _git(repo, "commit", *extra, "-m", f"feat: {name}")


@pytest.fixture()
def proj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``proj/`` (repository: notes only) holding ``Code/app`` and ``Code/lib``."""
    for k, v in {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                 "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@example.invalid"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    p = tmp_path / "proj"
    (p / "knowledge").mkdir(parents=True)
    (p / "knowledge" / "app.md").write_text(
        f"---\ntitle: App\n---\n\nSee {APP}/src/main.py and src/main.py.\n",
        encoding="utf-8")
    (p / ".gitignore").write_text("/Code/app/\n/Code/lib/\n.claude/\n", encoding="utf-8")
    (p / ".claude").mkdir()
    (p / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
    _git(p, "init", "-q", "--initial-branch=main")
    _git(p, "add", ".gitignore", "knowledge")
    _git(p, "commit", "-q", "-m", "notes")
    for name in (APP, "Code/lib"):
        (p / name).mkdir(parents=True)
        _git(p / name, "init", "-q", "--initial-branch=main")
        _commit(p / name, "src/main.py")
    return p


def _payload(command: str, out: str = "", cwd: "Path | str" = "",
             tool: str = "Bash") -> str:
    return json.dumps({"tool_name": tool, "tool_input": {"command": command},
                       "tool_response": {"stdout": out, "stderr": ""},
                       "cwd": str(cwd)})


def _take(p: Path, command: str, out: str = "", cwd: "Path | str" = "",
          tool: str = "Bash") -> "tuple[Optional[tuple[str, str]], List[str]]":
    lines: List[str] = []
    got = kc.take(p, _payload(command, out, cwd or p, tool), log=lines.append)
    return (None if got is None else (got.repo, got.sha)), lines


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


# ── where the text says the commit runs ─────────────────────────────────────


@pytest.mark.parametrize("command, dirs", [
    ("git commit -m x", [""]),
    ("cd a/b && git add . && git commit -m 'x; y'", ["a/b"]),
    ("git -C a commit -m x && git -C b commit -m x", ["a", "b"]),
    ("cd a && git -C ../b commit -m x", ["b"]),
    ("(cd a && git commit -m x) && git commit -m y", ["a", ""]),
    ("cd a && cd .. && git commit -m y", [""]),
    ("cd /abs/r\ngit commit -m \"$(cat <<'EOF'\nsub (a)\n\ncd elsewhere\nEOF\n)\"", ["/abs/r"]),
    ("cd \"$R\" && git commit -m x", [None]),
    ("cd \"$R\" && cd /abs && git commit", ["/abs"]),
    ("git --git-dir=x/.git commit -m x", [None]),
    ("if true; then git commit -m x; fi", [""]),
    ("echo 'cd a && git commit'", []),
    ("git status", []),
])
def test_the_command_names_the_directory(command, dirs):
    assert command_commit_dirs(command) == dirs


def test_a_powershell_command_names_the_directory():
    assert command_commit_dirs("Set-Location a; git commit -m x", "PowerShell") == ["a"]


# ── which commit, in which repository ───────────────────────────────────────


@pytest.mark.parametrize("shape", ["cd", "-C", "session cwd", "after the cd"])
@pytest.mark.parametrize("quiet", [False, True], ids=["printed", "quiet"])
def test_a_commit_in_an_inner_repository_is_found(proj, shape, quiet):
    app = proj / APP
    out = _commit(app, "b.py", "y\n", *(["-q"] if quiet else []))
    assert quiet == (out == "")
    command, cwd = {
        "cd": (f"cd {APP} && git commit -m x", proj),
        "-C": (f"git -C {app.as_posix()} commit -m x", proj),
        "session cwd": ("git commit -m x", app),
        # the harness may report the directory the command ENDED in
        "after the cd": (f"cd {APP} && git commit -m x", app)}[shape]
    assert _take(proj, command, out, cwd) == ((APP, _head(app)), [])


def test_the_projects_own_commit_is_found_and_only_once(proj):
    out = _commit(proj, "knowledge/n.md")
    assert _take(proj, "git commit -m x", out) == (("", _head(proj)), [])
    assert _take(proj, "git commit -m x", out) == (None, [])


def test_two_repositories_do_not_share_a_debounce(proj):
    """The same object can exist in two repositories (a clone)."""
    _git(proj, "clone", "-q", str(proj / APP), "Code/twin")
    sha = _head(proj / APP)
    assert _head(proj / "Code/twin") == sha
    assert _take(proj, f"git -C {APP} commit", "")[0] == (APP, sha)
    assert _take(proj, "git -C Code/twin commit", "")[0] == ("Code/twin", sha)
    assert _take(proj, f"git -C {APP} commit", "") == (None, [])


@pytest.mark.parametrize("state", ["unknown", "short"])
def test_the_state_file_of_an_earlier_version_keeps_working(proj, state):
    """RED before: "unknown" matched every later commit for ever."""
    out = _commit(proj, "knowledge/n.md")
    last = proj / ".claude" / "logs" / ".last_reviewed_commit"
    last.parent.mkdir(parents=True)
    last.write_text(("unknown" if state == "unknown" else _head(proj)[:7]) + "\n")
    got, lines = _take(proj, "git commit", out)
    assert got == (("", _head(proj)) if state == "unknown" else None) and lines == []


def test_several_commits_of_one_command_are_all_covered(proj):
    app, lib = proj / APP, proj / "Code/lib"
    outs = [_commit(app, "b.py"), _commit(app, "c.py"), _commit(lib, "d.py")]
    first, second = _git(app, "rev-parse", "HEAD~1"), _head(app)
    got, lines = _take(proj, f"cd {APP} && git commit && git commit; "
                             f"git -C {lib.as_posix()} commit", "\n".join(outs))
    assert got == ("Code/lib", _head(lib)) and lines == []
    assert [(i.repo, i.sha) for i in q.peek(proj) or []] == [(APP, first), (APP, second)]


@pytest.mark.parametrize("command, cwd", [
    ("cd {outside} && git commit -m x", "proj"),
    ("cd {scratch} && git commit -m x", "proj"),
])
def test_a_commit_outside_the_project_is_one_log_line(proj, tmp_path, command, cwd):
    outside, scratch = tmp_path / "other", proj / ".claude" / "state" / "scratch" / "r"
    for r in (outside, scratch):
        r.mkdir(parents=True)
        _git(r, "init", "-q")
    where = outside if "outside" in command else scratch
    out = _commit(where, "a.py")
    got, lines = _take(proj, command.format(outside=outside.as_posix(), scratch=scratch.as_posix()), out)
    assert got is None and len(lines) == 1 and "outside this project" in lines[0]
    assert not list((proj / ".claude").glob("logs/.last_reviewed_commit*"))


@pytest.mark.parametrize("out", ["[main 0123abc] x", ""], ids=["printed", "quiet"])
def test_a_commit_that_cannot_be_resolved_leaves_no_trace_but_a_line(
        proj, out, monkeypatch):
    monkeypatch.setattr(kc, "QUIET_MAX_AGE_S", -1)
    got, lines = _take(proj, 'cd "$R" && git commit -m x', out)
    assert got is None and len(lines) == 1 and "could not be determined" in lines[0]
    assert not list((proj / ".claude").glob("logs/.last_reviewed_commit*"))
    assert q.peek(proj) == []


def test_an_unnamed_quiet_commit_is_the_session_repositorys_fresh_head(proj):
    app = proj / APP
    _commit(app, "b.py", "y\n", "-q")
    assert _take(proj, 'cd "$R" && git commit -q', "", app)[0] == (APP, _head(app))


@pytest.mark.parametrize("of", ["", APP], ids=["project", "inner"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
def test_a_worktree_commit_waits_for_its_merge(proj, tmp_path, of, named):
    main = proj / of if of else proj
    wt = tmp_path / "lane"
    _git(main, "worktree", "add", "-q", "-b", "lane", str(wt))
    assert _take(proj, f"git -C {main.as_posix()} commit", "")[0] == (of, _head(main))
    out = _commit(wt, "new.py")
    command = f"cd {wt.as_posix()} && git commit" if named else 'cd "$W" && git commit'
    cwd = proj if named else main
    assert _take(proj, command, out, cwd) == (None, [])
    # merged: the next worktree commit finds main's HEAD moved
    _git(main, "merge", "-q", "lane")
    merged = _head(main)
    out = _commit(wt, "newer.py")
    assert _take(proj, command, out, cwd) == ((of, merged), [])


def test_a_project_inside_a_larger_repository_is_that_repositorys(tmp_path, proj):
    mono = tmp_path / "mono"
    sub = mono / "apps" / "foo"
    sub.mkdir(parents=True)
    _git(mono, "init", "-q")
    out = _commit(mono, "apps/foo/a.py")
    assert _take(sub, "git commit", out)[0] == ("", _head(mono))


# ── what the reviewer is shown ──────────────────────────────────────────────


def test_every_path_of_an_inner_commit_is_the_projects(proj):
    app = proj / APP
    _commit(app, "old.py", "".join(f"line {i}\n" for i in range(40)))
    (app / "lib").mkdir()
    _git(app, "mv", "old.py", "lib/new.py")
    (app / "src/main.py").write_text("changed\nrename from zzz\n", encoding="utf-8")
    _git(app, "add", "-A")
    _git(app, "-c", "diff.noprefix=true", "commit", "-q", "-m", "feat: move")
    c = prompt_mod.collect_commit(proj, "HEAD", APP)
    assert (c.repo, c.subject) == (APP, "feat: move")
    assert f"diff --git a/{APP}/src/main.py b/{APP}/src/main.py" in c.diff
    assert f"rename from {APP}/old.py\nrename to {APP}/lib/new.py" in c.diff
    assert "\n+rename from zzz" in c.diff, "the file's own text is untouched"
    assert f" {APP}/old.py => {APP}/lib/new.py " in c.stat, c.stat
    assert f" {APP}/src/main.py " in c.stat and "2 files changed" in c.stat
    assert sorted(prompt_mod.changed_paths(proj, c.sha, repo=APP)) == [
        f"{APP}/lib/new.py", f"{APP}/old.py", f"{APP}/src/main.py"]
    text = prompt_mod.build_prompt(c, proj)
    assert f"- `{APP}/src/main.py`: `knowledge/app.md`" in text
    assert f"made in `{APP}/`" in text


def test_a_brace_rename_in_the_stat_gets_the_prefix_once():
    assert prompt_mod._project_stat(
        " src/{a => b}/c.py | 2 +-\n bin.png | Bin 0 -> 5 bytes\n 2 files changed", "r"
    ) == " r/src/{a => b}/c.py | 2 +-\n r/bin.png | Bin 0 -> 5 bytes\n 2 files changed"


@pytest.mark.parametrize("bad", ["../other", "/etc", "Code/../.."])
def test_a_repository_outside_the_project_is_never_read(proj, bad):
    with pytest.raises(ValueError):
        prompt_mod.repo_dir(proj, bad)


# ── queue and passes ────────────────────────────────────────────────────────


def _run(mod, p: Path, tmp_path: Path, repo: str, sha: str) -> int:
    return mod.main(["run", "--project-root", str(p), "--commit", sha,
                     "--log", str(tmp_path / "r.log"),
                     *(["--repo", repo] if repo else [])])


def test_one_pass_covers_one_repository(chain, proj, tmp_path):
    app, lib = proj / APP, proj / "Code/lib"
    for n in ("b.py", "c.py"):
        _commit(app, n)
    _commit(lib, "d.py")
    a2, a1, own = _head(app), _git(app, "rev-parse", "HEAD~1"), _head(proj)
    q.enqueue(proj, a1, repo=APP)
    q.enqueue(proj, _head(lib), repo="Code/lib")
    q.enqueue(proj, a2, repo=APP)
    assert _run(chain, proj, tmp_path, "", own) == 0
    log = (tmp_path / "r.log").read_text()
    assert len(chain.prompts) == 3, log
    assert f"{APP}/b.py" in chain.prompts[1] and f"{APP}/c.py" in chain.prompts[1]
    assert "Code/lib/d.py" not in chain.prompts[1]
    assert "Code/lib/d.py" in chain.prompts[2]
    assert q.peek(proj) == [] and "dropped" not in log


def test_the_same_sha_in_two_repositories_is_two_queue_entries(proj):
    sha = _head(proj / APP)
    for repo in ("", APP, APP):
        q.enqueue(proj, sha, repo=repo)
    assert [i.repo for i in q.peek(proj) or []] == ["", APP]
    q.ack(proj, [q.commit_key(APP, sha)])
    assert [(i.repo, i.sha) for i in q.peek(proj) or []] == [("", sha)]


def test_a_queue_file_of_an_earlier_version_is_read(proj):
    q.queue_path(proj).parent.mkdir(parents=True)
    q.queue_path(proj).write_text(json.dumps(
        {"v": 1, "items": [{"sha": "a" * 40, "attempts": 1, "queued": 5.0}]}))
    assert q.peek(proj) == [q.QueueItem("a" * 40, 1, 5.0, "")]


def test_the_successor_is_told_the_repository(chain, proj, tmp_path,
                                              monkeypatch):
    seen: "list[tuple[str, str]]" = []
    monkeypatch.setattr(chain, "_spawn_successor",
                        lambda args, log, root, sha, repo="": seen.append((repo, sha)) or True)
    monkeypatch.setattr(chain, "MAX_PASSES_PER_RUN", 1)
    q.enqueue(proj, _head(proj / APP), repo=APP)
    assert _run(chain, proj, tmp_path, "", _head(proj)) == 0
    assert seen == [(APP, _head(proj / APP))]


# ── a review the model refuses on quota ─────────────────────────────────────


def _refusing(mod, monkeypatch, text: str) -> None:
    def run(cmd, prompt, env, cwd, timeout_s, *, direct_rung, log):
        mod.prompts.append(prompt)
        return mod.ReviewRun("", text, 1, ("", text, 1))
    monkeypatch.setattr(mod, "run_with_quota_fallback", run)


@pytest.mark.parametrize("queued", [False, True], ids=["own", "coalesced"])
@pytest.mark.parametrize("text, owed", [
    ("API Error: Request rejected (429) - This request would exceed your "
     "account's rate limit. Please try again later.", True),
    ("Error: 401 authentication_error", False),
    ("Error: 503 overloaded", False),
    ("Error: something broke", False)])
def test_a_quota_refusal_leaves_the_commit_owed_any_other_failure_does_not(
        chain, proj, tmp_path, monkeypatch, text, owed, queued):
    assert (chain._sb.classify_backend_failure(text=text)[0] == "quota") == owed
    sha = _head(proj / APP)
    own = (APP, sha)
    if queued:
        q.enqueue(proj, sha, repo=APP)
        own = ("", _head(proj))
        real = chain.run_with_quota_fallback
        _refusing(chain, monkeypatch, text)
        refuse = chain.run_with_quota_fallback
        answers = [real, refuse]
        monkeypatch.setattr(chain, "run_with_quota_fallback",
                            lambda *a, **k: answers.pop(0)(*a, **k))
    else:
        _refusing(chain, monkeypatch, text)
    assert _run(chain, proj, tmp_path, *own) == (0 if owed else 1)
    items = [(i.repo, i.sha, i.attempts) for i in q.peek(proj) or []]
    if owed:
        assert items == [(APP, sha, 0)], "queued, and no failed pass counted"
        assert "the model refused on quota" in (tmp_path / "r.log").read_text()
    else:
        assert items == ([(APP, sha, 1)] if queued else [])
    assert chain.spawned == [] and not q.lock_path(proj).exists()


# ── the guard in a project without a usable repository ──────────────────────


def test_a_project_in_no_repository_keeps_its_notes_uncommitted(tmp_path, proj):
    p = tmp_path / "bare"
    (p / "knowledge").mkdir(parents=True)
    (p / "mine.txt").write_text("user\n", encoding="utf-8")
    snap, lines = guard.take_snapshot(p), []
    try:
        node = "knowledge/n.md"
        (p / node).write_text("---\ntitle: N\n---\nF.\n", encoding="utf-8")
        t0 = time.monotonic()
        assert guard.commit_reviewer_changes(
            snap, [node], reviewer_bytes={node: (p / node).read_bytes()}, short="a",
            subject="s", model="m", attributed=True, log=lines.append) is None
        assert time.monotonic() - t0 < 10, "no wait for a git operation"
        assert "in no git repository" in lines[-1]
        # a user's file outside knowledge/ existed: never "did not exist"
        assert snap.pre_bytes("mine.txt") == (False, None)
    finally:
        snap.cleanup()


def test_a_file_of_an_inner_repository_is_never_taken_for_a_new_one(proj):
    """Reverting a write to a file that "did not exist" deletes it."""
    (proj / ".gitignore").write_text("", encoding="utf-8")  # not even ignored
    snap = guard.take_snapshot(proj)
    try:
        assert snap.pre_bytes(f"{APP}/src/main.py") == (False, None)
        assert snap.pre_bytes("brand-new.txt") == (True, None)
    finally:
        snap.cleanup()


def test_the_reviewer_never_makes_a_repositorys_first_commit(tmp_path, proj):
    p = tmp_path / "unborn"
    (p / "knowledge").mkdir(parents=True)
    _git(p, "init", "-q")
    snap, lines = guard.take_snapshot(p), []
    try:
        (p / "knowledge/n.md").write_text("n\n", encoding="utf-8")
        assert guard.commit_reviewer_changes(
            snap, ["knowledge/n.md"], reviewer_bytes={"knowledge/n.md": b"n\n"},
            short="a", subject="s", model="m", attributed=True, log=lines.append) is None
    finally:
        snap.cleanup()
    assert "has no commit yet" in lines[-1] and _git(p, "for-each-ref") == ""
    assert _git(p, "ls-files") == ""


# ── both hooks, end to end ──────────────────────────────────────────────────


def _hook_env(tmp_path: Path, proj: Path) -> dict:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text(_FAKE_REVIEWER, encoding="utf-8")
    fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if k not in ("VCT_DISABLE_HOOKS", "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
                        "VCO_KG_REVIEW_MODEL", "VCT_LAUNCHER_DB_PATH")}
    env.update({"PATH": f"{bindir}{os.pathsep}{env.get('PATH', '')}",
                "CLAUDE_PROJECT_DIR": str(proj),
                "VCT_STATE_DIR": str(tmp_path / "state"),
                "STDERR_CAP_DISABLE": "1"})
    _install_chain(proj, env)
    return env


def _rows(p: Path) -> "list[dict]":
    f = p / ".claude" / "logs" / "kg-commit-reviews.jsonl"
    return ([json.loads(x) for x in f.read_text(encoding="utf-8-sig").splitlines()
             if x.strip()] if f.exists() else [])


def _fire(sibling: str, env: dict, p: Path, payload: str) -> None:
    proc = subprocess.run(_hook_cmd(sibling), cwd=p, env=env, input=payload,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert "broken install" not in proc.stderr, proc.stderr


@pytest.mark.parametrize("sibling", SIBLINGS)
def test_hook_reviews_an_inner_commit_into_the_projects_repository(
        proj, tmp_path, sibling):
    """RED before: HEAD of the project folder was reviewed instead."""
    env = _hook_env(tmp_path, proj)
    app = proj / APP
    subject_out = _commit(app, "b à.py")
    app_head, proj_head = _head(app), _head(proj)
    # a session whose folder says nothing: the command names the repository
    _fire(sibling, env, proj, _payload(f"cd {APP} && git commit -m x", subject_out, proj))
    log = proj / ".claude" / "logs" / "kg-commit-review.log"
    deadline = time.monotonic() + 90
    text = ""
    while time.monotonic() < deadline and "committed " not in text:
        time.sleep(0.3)
        text = log.read_text(encoding="utf-8-sig") if log.exists() else ""
    assert "committed " in text, text
    assert _head(app) == app_head, "nothing is committed in the inner repository"
    assert _head(proj) != proj_head
    short = _git(app, "rev-parse", "--short", app_head)
    assert _git(proj, "log", "-1", "--format=%s") == f"kg-sync: {short} feat: b à.py"
    assert f"for {short} of {APP}." in _git(proj, "log", "-1", "--format=%b")
    assert _git(proj, "show", "--format=", "--name-only", "HEAD") == "knowledge/hook-node.md"
    row = _rows(proj)[-1]
    assert list(row) == ["timestamp", "commit", "message", "repo", "pid"]
    assert (row["commit"], row["repo"], row["message"]) == (short, APP, "feat: b à.py")
    # fired again: already reviewed, nothing new
    _fire(sibling, env, proj, _payload(f"cd {APP} && git commit -m x", subject_out, proj))
    assert len(_rows(proj)) == 1


@pytest.mark.parametrize("sibling", SIBLINGS)
def test_hook_with_an_unresolvable_commit_writes_one_line_only(proj, tmp_path, sibling):
    env = _hook_env(tmp_path, proj)
    _fire(sibling, env, proj, _payload('cd "$R" && git commit', "[main 0123abc] x", proj))
    logs = proj / ".claude" / "logs"
    lines = (logs / "kg-commit-review.log").read_text(encoding="utf-8-sig").splitlines()
    assert len([ln for ln in lines if ln.strip()]) == 1 and "could not be determined" in lines[0]
    assert _rows(proj) == [] and not list(logs.glob(".last_reviewed_commit*"))


@pytest.mark.parametrize("sibling", SIBLINGS)
def test_hook_whose_chain_fails_says_broken_install(proj, tmp_path, sibling):
    env = _hook_env(tmp_path, proj)
    (proj / ".claude" / "scripts" / "kg_reviewer_backend.py").write_text(
        "import sys\nprint('no vco_lib here', file=sys.stderr)\nraise SystemExit(3)\n")
    proc = subprocess.run(_hook_cmd(sibling), cwd=proj, env=env,
                          input=_payload("git commit", "", proj),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0 and "exit 3" in proc.stderr
    text = (proj / ".claude/logs/kg-commit-review.log").read_text(encoding="utf-8-sig")
    assert "no vco_lib here" in text
    row = _rows(proj)[-1]
    assert "exit 3" in row["broken_install"] and row["pid"] is None
    assert row["commit"] == _git(proj, "rev-parse", "--short", "HEAD")
