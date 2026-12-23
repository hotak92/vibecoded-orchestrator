# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""An update never leaves the user's local changes in a stash without a word.

Real git in temp dirs. The clone starts where a real update leaves it: `git
pull --autostash` merged, could not re-apply the user's edits because
`.git/index.lock` was held, kept them as a stash entry, and exited 0 with no
unmerged file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from tests.common.child_env import child_env

from vco_lib import doctor, update_autostash as ua
from vco_lib.deferral_report import DeferralReport

REPO = Path(__file__).resolve().parents[1]
LINES = [f"line {i}\n" for i in range(1, 21)]
FAST = (0.01, 0.01, 0.01)


def git(cwd: Path, *args: str, ok: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
    res = subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=cwd, env=env,
                         capture_output=True, text=True, encoding="utf-8")
    assert not ok or res.returncode == 0, (args, res.stdout, res.stderr)
    return res


def write(path: Path, lines) -> None:
    path.write_text("".join(lines), encoding="utf-8", newline="")


def edited(at: int, text: str) -> list[str]:
    out = list(LINES)
    out[at - 1] = text + "\n"
    return out


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    up = tmp_path / "up"
    up.mkdir()
    git(up, "init", "-q", "-b", "main")
    for repo_cfg in (("user.name", "t"), ("user.email", "t@example.invalid"),
                     ("core.autocrlf", "false")):
        git(up, "config", *repo_cfg)
    for name in ("a.txt", "b.txt", "gone.txt", "up.txt"):
        write(up / name, LINES)
    git(up, "add", ".")
    git(up, "commit", "-qm", "base")
    local = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "-o", ua.UPDATE_REMOTE, str(up), str(local))
    for repo_cfg in (("user.name", "t"), ("user.email", "t@example.invalid"),
                     ("core.autocrlf", "false")):
        git(local, "config", *repo_cfg)
    write(up / "up.txt", edited(3, "UPSTREAM"))
    git(up, "commit", "-qam", "release")
    (local / "mine.txt").write_text("committed locally\n", encoding="utf-8")
    git(local, "add", "mine.txt")
    git(local, "commit", "-qm", "local")
    return local


def lock(repo: Path) -> Path:
    return repo / ".git" / "index.lock"


def pull(repo: Path, *, held: bool = True) -> str:
    """The update's own pull; `held` = another process owns index.lock at the
    moment git re-applies the autostash (a hook takes it after the merge)."""
    hook = repo / ".git" / "hooks" / "post-merge"
    if held:
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\n: > .git/index.lock\n", encoding="utf-8")
        hook.chmod(0o755)
    res = git(repo, "pull", "--no-rebase", "--no-edit", "--autostash", ua.UPDATE_REMOTE, "main")
    hook.unlink(missing_ok=True)
    out = res.stdout + res.stderr
    assert git(repo, "merge-base", "--is-ancestor", f"{ua.UPDATE_REMOTE}/main", "HEAD")
    return out


def dirty(repo: Path) -> None:
    write(repo / "a.txt", edited(5, "MINE a"))
    write(repo / "b.txt", LINES[:4] + LINES[8:])
    (repo / "gone.txt").unlink()


def assert_mine_is_back(repo: Path) -> None:
    assert (repo / "a.txt").read_text(encoding="utf-8") == "".join(edited(5, "MINE a"))
    assert (repo / "b.txt").read_text(encoding="utf-8") == "".join(LINES[:4] + LINES[8:])
    assert not (repo / "gone.txt").exists()
    assert "UPSTREAM" in (repo / "up.txt").read_text(encoding="utf-8")


def stashes(repo: Path) -> list[str]:
    return git(repo, "stash", "list", "--format=%H").stdout.split()


def created(output: str) -> str:
    return output.split("Created autostash: ", 1)[1].split()[0]


def ledger(repo: Path) -> bool:
    return DeferralReport.read(repo).has_condition(ua.CID_KEPT)


def test_the_measured_state_is_a_kept_stash_without_unmerged_files(clone):
    dirty(clone)
    pull(clone)  # exited 0; what it prints about the stash varies by git version
    assert git(clone, "stash", "list", "--format=%gs").stdout.strip() == ua.AUTOSTASH_SUBJECT
    assert git(clone, "diff", "--name-only", "--diff-filter=U").stdout == ""
    assert (clone / "gone.txt").exists() and len(stashes(clone)) == 1


def test_a_lock_released_later_restores_edits_and_deletions(clone):
    dirty(clone)
    out = pull(clone)
    released = threading.Timer(0.3, lambda: lock(clone).unlink())
    released.start()
    result = ua.settle(clone, created=created(out), delays=(0.2, 0.4, 0.8, 1.6))
    released.join()
    assert (result.status, result.dropped) == ("restored", True)
    assert_mine_is_back(clone)
    assert stashes(clone) == [] and not ledger(clone)


def test_a_lock_never_released_still_restores_file_by_file(clone):
    dirty(clone)
    out = pull(clone)
    result = ua.settle(clone, created=created(out), delays=FAST)
    assert lock(clone).exists()
    assert result.status == "restored"
    assert_mine_is_back(clone)
    # The git command that holds the index could still undo this: the entry
    # stays, the user is told, and the same command removes it afterwards.
    assert not result.dropped and stashes(clone) == [result.sha]
    assert "A copy is still kept in the git stash" in result.message
    [finding] = _doctor(clone)
    assert "already hold these changes" in finding.summary
    assert "not in your files" not in finding.summary
    lock(clone).unlink()
    assert ua.restore(clone, result.sha).dropped
    assert stashes(clone) == [] and not ledger(clone)


@pytest.mark.parametrize("verb", ["settle", "restore"])
def test_a_git_command_that_undoes_the_write_never_costs_the_entry(clone, monkeypatch, verb):
    """Review A1: another git rewrites the tree while the files are written."""
    dirty(clone)
    out = pull(clone)
    [sha] = stashes(clone)
    real, done = ua._write, []

    def racing(target, side):
        real(target, side)
        done.append(target)
        if len(done) == 1:
            lock(clone).unlink()
            git(clone, "checkout", "-q", "--", ".")

    if verb == "restore":
        lock(clone).unlink()
        write(clone / ".git" / "index.lock", [])
    monkeypatch.setattr(ua, "_write", racing)
    result = (ua.settle(clone, created=created(out), delays=FAST) if verb == "settle"
              else ua.restore(clone, sha))
    assert (result.status, result.files) == ("kept", ["a.txt"])
    assert stashes(clone) == [sha]


def test_a_renamed_file_is_not_said_to_conflict_on_the_same_lines(clone):
    up = clone.parent / "up"
    git(up, "mv", "a.txt", "moved.txt")
    git(up, "commit", "-qam", "rename")
    write(clone / "a.txt", edited(5, "MINE a"))
    out = pull(clone)
    result = ua.settle(clone, created=created(out), delays=FAST)
    assert (result.status, result.files) == ("kept", ["a.txt"])
    assert "or was moved, removed or replaced" in result.message


@pytest.mark.parametrize("held", [True, False])
def test_a_new_file_comes_back_staged_or_the_user_is_told(clone, held):
    (clone / "new.txt").write_text("new\n", encoding="utf-8")
    git(clone, "add", "new.txt")
    write(clone / "a.txt", edited(5, "MINE a"))
    out = pull(clone)
    if not held:  # released, but git refuses: a file it must touch is dirty
        lock(clone).unlink()
        write(clone / "a.txt", edited(15, "ANOTHER CHAT"))
    result = ua.settle(clone, created=created(out), delays=FAST)
    assert result.status == "restored" and (clone / "new.txt").exists()
    tracked = git(clone, "ls-files", "new.txt").stdout.strip()
    assert (tracked == "") is held
    assert ("no longer staged: new.txt" in result.message) is held


def test_a_copy_that_could_not_be_dropped_is_not_called_missing(clone):
    dirty(clone)
    out = pull(clone)
    lock(clone).unlink()
    stash_lock(clone).write_text("", encoding="utf-8")
    result = ua.settle(clone, created=created(out), delays=FAST)
    assert result.status == "restored" and not result.dropped
    assert "This checks your files and then removes the copy" in result.message
    assert "already hold these changes" in _doctor(clone)[0].summary


def test_a_clean_pop_and_a_clean_tree_leave_nothing_to_do(clone):
    dirty(clone)
    out = pull(clone, held=False)
    assert_mine_is_back(clone)
    assert ua.settle(clone, created=created(out), before_tip="none").status == "none"


def test_a_file_written_between_merge_and_pop_keeps_both_edits(clone):
    dirty(clone)
    out = pull(clone)
    lock(clone).unlink()
    write(clone / "a.txt", edited(15, "ANOTHER CHAT"))
    result = ua.settle(clone, created=created(out), delays=FAST)
    assert result.status == "restored"
    text = (clone / "a.txt").read_text(encoding="utf-8")
    assert "MINE a" in text and "ANOTHER CHAT" in text
    assert not (clone / "gone.txt").exists() and stashes(clone) == []


def test_the_same_line_written_meanwhile_is_kept_and_reported(clone):
    dirty(clone)
    out = pull(clone)
    lock(clone).unlink()
    write(clone / "a.txt", edited(5, "ANOTHER CHAT"))
    result = ua.settle(clone, created=created(out), delays=FAST)
    assert (result.status, result.files) == ("kept", ["a.txt"])
    # the concurrent edit is untouched, the other files are back
    assert "ANOTHER CHAT" in (clone / "a.txt").read_text(encoding="utf-8")
    assert not (clone / "gone.txt").exists()
    [sha] = stashes(clone)
    entry = next(e for e in DeferralReport.read(clone).entries if e.condition_id == ua.CID_KEPT)
    assert "a.txt" in entry.detected and "left by a VCO update" in entry.detected
    assert sha in entry.command_to_apply and entry.dismiss_fields == {"stashes": [sha]}


def test_the_printed_command_restores_drops_and_clears_the_entry(clone):
    dirty(clone)
    out = pull(clone)
    lock(clone).unlink()
    write(clone / "a.txt", edited(5, "ANOTHER CHAT"))
    ua.settle(clone, created=created(out), delays=FAST)
    entry = next(e for e in DeferralReport.read(clone).entries if e.condition_id == ua.CID_KEPT)
    [line] = [ln for ln in entry.command_to_apply.splitlines() if " restore " in ln]

    def run() -> subprocess.CompletedProcess:
        return subprocess.run(line, shell=True, cwd=REPO, env=child_env(),
                              capture_output=True, text=True, encoding="utf-8")

    still = run()
    assert still.returncode == 1 and "a.txt" in still.stdout and stashes(clone)
    write(clone / "a.txt", LINES)
    done = run()
    assert done.returncode == 0, done.stderr
    assert_mine_is_back(clone)
    assert stashes(clone) == [] and not ledger(clone)


def test_a_users_own_stash_is_never_applied_or_dropped(clone):
    write(clone / "a.txt", edited(9, "MY OLD STASH"))
    git(clone, "stash", "push", "-qm", "autostash")
    [mine] = stashes(clone)
    dirty(clone)
    out = pull(clone)
    # and one pushed by another session after the pull, now on top
    lock(clone).unlink()
    write(clone / "up.txt", LINES)
    git(clone, "stash", "push", "-qm", "later", "--", "up.txt")
    later = stashes(clone)[0]
    result = ua.settle(clone, created=created(out), before_tip=mine, delays=FAST)
    assert result.status == "restored"
    assert_mine_is_back(clone)
    assert stashes(clone) == [later, mine]


def test_without_an_entry_of_this_pull_older_ones_are_left_alone(clone):
    dirty(clone)
    pull(clone)
    lock(clone).unlink()
    [old] = stashes(clone)
    assert ua.settle(clone, before_tip=old).status == "none"
    assert ua.settle(clone, before_tip="0" * 40).status == "none"  # tip gone: cannot say
    assert ua.settle(clone).status == "none"
    assert stashes(clone) == [old] and (clone / "gone.txt").exists()


def test_without_an_id_a_new_entry_is_reported_never_taken(clone):
    """Review E4: another session's autostash looks exactly like ours."""
    write(clone / "a.txt", edited(5, "ANOTHER SESSION"))
    theirs = git(clone, "stash", "create", "autostash").stdout.strip()
    git(clone, "checkout", "-q", "--", ".")
    git(clone, "stash", "store", "-m", "autostash", theirs)
    result = ua.settle(clone, before_tip="none", delays=FAST)
    assert (result.status, result.sha, result.files) == ("kept", theirs, ["a.txt"])
    assert "cannot tell" in result.message and " restore " in result.message
    assert (clone / "a.txt").read_text(encoding="utf-8") == "".join(LINES)
    assert stashes(clone) == [theirs] and ledger(clone)


def test_an_autostash_of_another_worktree_is_not_ours(clone, tmp_path):
    other = tmp_path / "lane"
    git(clone, "worktree", "add", "-q", "-b", "lane", str(other))
    write(other / "a.txt", edited(1, "LANE"))
    git(other, "commit", "-qam", "lane work")
    write(other / "b.txt", edited(1, "LANE WIP"))
    kept = git(other, "stash", "create", "autostash").stdout.strip()
    git(other, "stash", "store", "-m", "autostash", kept)
    assert ua.settle(clone, before_tip="none").status == "none"
    assert stashes(clone) == [kept]


def test_a_real_conflict_is_left_to_the_modal(clone):
    write(clone / "up.txt", edited(3, "MINE"))
    out = pull(clone, held=False)
    result = ua.settle(clone, created=created(out), delays=FAST)
    assert (result.status, result.files) == ("conflict", ["up.txt"])
    assert "<<<<<<<" in (clone / "up.txt").read_text(encoding="utf-8")
    assert len(stashes(clone)) == 1 and not ledger(clone)
    assert ua.probe(clone, None, {}) == []  # the pop-conflict condition owns this


def test_a_conflict_the_lock_had_hidden_becomes_a_real_conflict(clone):
    write(clone / "up.txt", edited(3, "MINE"))
    out = pull(clone)
    lock(clone).unlink()
    assert ua.settle(clone, created=created(out), delays=FAST).status == "conflict"
    assert len(stashes(clone)) == 1


def test_drop_puts_back_an_entry_removed_by_a_race(clone, monkeypatch):
    dirty(clone)
    pull(clone)
    lock(clone).unlink()
    [ours] = stashes(clone)
    write(clone / "up.txt", LINES)
    real = ua._stash_list
    pushed = []

    def racing(folder):
        rows = real(folder)
        if not pushed:  # another session pushes right after we looked
            git(clone, "stash", "push", "-qm", "race", "--", "up.txt")
            pushed.append(stashes(clone)[0])
        return rows

    monkeypatch.setattr(ua, "_stash_list", racing)
    assert ua.drop_entry(clone, ours, sleep=lambda _s: None)
    assert stashes(clone) == pushed


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes and links")
def test_modes_links_and_new_files_come_back(clone):
    (clone / "a.txt").chmod(0o755)
    (clone / "b.txt").unlink()
    (clone / "b.txt").symlink_to("up.txt")
    (clone / "new.txt").write_bytes(b"\x00new\xff")
    git(clone, "add", "-N", "new.txt")
    git(clone, "add", "new.txt")
    out = pull(clone)
    assert ua.settle(clone, created=created(out), delays=FAST).status == "restored"
    assert os.access(clone / "a.txt", os.X_OK)
    assert os.readlink(clone / "b.txt") == "up.txt"
    assert (clone / "new.txt").read_bytes() == b"\x00new\xff"


def test_restore_never_writes_through_a_link_out_of_the_clone(clone, tmp_path):
    (clone / "d").mkdir()
    write(clone / "d" / "f.txt", LINES)
    git(clone, "add", "d")
    git(clone, "commit", "-qm", "d")
    write(clone / "d" / "f.txt", edited(2, "MINE"))
    kept = git(clone, "stash", "create", "autostash").stdout.strip()
    git(clone, "checkout", "-q", "--", "d")
    outside = tmp_path / "outside"
    (clone / "d").rename(outside)
    (clone / "d").symlink_to(outside, target_is_directory=True)
    assert ua.restore_files(clone, kept) == ([], ["d/f.txt"])
    assert (outside / "f.txt").read_text(encoding="utf-8") == "".join(LINES)


# --- git could not even store the entry ---------------------------------------


STASH_HELD = ": > .git/index.lock\n: > .git/refs/stash.lock\n"


def pull_unstored(repo: Path) -> str:
    """The update's pull while another process holds the index AND the stash
    ref: git can neither apply the autostash nor store it, and exits 0."""
    hook = repo / ".git" / "hooks" / "post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n" + STASH_HELD, encoding="utf-8")
    hook.chmod(0o755)
    res = git(repo, "pull", "--no-rebase", "--no-edit", "--autostash", ua.UPDATE_REMOTE, "main")
    hook.unlink()
    lock(repo).unlink()
    assert stashes(repo) == [] and (repo / "gone.txt").exists()
    return created(res.stdout + res.stderr)


def stash_lock(repo: Path) -> Path:
    return repo / ".git" / "refs" / "stash.lock"


def pins(repo: Path) -> list[str]:
    return git(repo, "for-each-ref", "--format=%(objectname)", ua.PIN_REFS).stdout.split()


@pytest.mark.parametrize("released", [True, False])
def test_changes_git_could_not_store_are_restored(clone, released):
    dirty(clone)
    sha = pull_unstored(clone)
    if released:
        stash_lock(clone).unlink()
    result = ua.settle(clone, created=sha, before_tip="none", delays=FAST)
    assert result.status == "restored"
    assert_mine_is_back(clone)
    assert stashes(clone) == [] and pins(clone) == [] and not ledger(clone)


def test_unstored_changes_become_an_ordinary_entry_when_the_ref_is_free(clone):
    dirty(clone)
    sha = pull_unstored(clone)
    stash_lock(clone).unlink()
    write(clone / "a.txt", edited(5, "ANOTHER CHAT"))
    result = ua.settle(clone, created=sha, delays=FAST)
    assert (result.status, result.files) == ("kept", ["a.txt"])
    assert git(clone, "stash", "list", "--format=%H %gs").stdout == f"{result.sha} autostash\n"
    assert pins(clone) == [] and ledger(clone)


def test_what_can_never_be_stored_is_pinned_named_and_restorable(clone):
    dirty(clone)
    sha = pull_unstored(clone)
    write(clone / "a.txt", edited(5, "ANOTHER CHAT"))
    result = ua.settle(clone, created=sha, delays=FAST)
    assert result.status == "kept" and len(result.sha) == 40
    assert result.sha in result.message and " restore " in result.message
    assert stashes(clone) == [] and pins(clone) == [result.sha]
    git(clone, "-c", "gc.reflogExpire=now", "gc", "-q", "--prune=now")
    git(clone, "cat-file", "-e", result.sha)
    [finding] = _doctor(clone)
    assert result.sha in finding.summary and result.sha in finding.command
    write(clone / "a.txt", LINES)
    assert ua.restore(clone, result.sha).status == "restored"
    assert_mine_is_back(clone)
    assert pins(clone) == [] and not ledger(clone)


def test_a_commit_neither_stored_nor_pinned_can_still_be_restored_by_id(clone):
    dirty(clone)
    sha = git(clone, "rev-parse", pull_unstored(clone)).stdout.strip()
    assert ua.restore(clone, sha).status == "restored"
    assert_mine_is_back(clone)
    base = git(clone, "rev-parse", f"{sha}^1").stdout.strip()
    assert ua.restore(clone, base).status == "none"  # an ordinary commit


def test_applied_changes_are_not_mistaken_for_lost_ones(clone):
    """The ordinary update: git applied the autostash, so it is not listed."""
    up = clone.parent / "up"
    write(up / "a.txt", edited(6, "UPSTREAM NEXT LINE"))
    write(up / "b.txt", LINES[:18] + ["UPSTREAM b\n"] + LINES[19:])
    git(up, "mv", "gone.txt", "renamed.txt")
    git(up, "commit", "-qam", "more")
    write(clone / "a.txt", edited(3, "MINE a"))
    write(clone / "b.txt", LINES[:4] + LINES[8:])
    write(clone / "gone.txt", edited(9, "MINE in a renamed file"))
    out = pull(clone, held=False)
    assert "MINE in a renamed" in (clone / "renamed.txt").read_text(encoding="utf-8")
    before = {p.name: p.read_bytes() for p in clone.glob("*.txt")}
    assert ua.missing_files(clone, created(out)) == []
    assert ua.settle(clone, created=created(out), before_tip="none").status == "none"
    assert {p.name: p.read_bytes() for p in clone.glob("*.txt")} == before
    assert stashes(clone) == [] and pins(clone) == []


def test_an_autostash_a_stopped_merge_still_holds_is_left_to_git(clone):
    write(clone / "up.txt", edited(3, "COMMITTED"))
    git(clone, "commit", "-qam", "conflicting")
    dirty(clone)
    res = git(clone, "pull", "--no-rebase", "--no-edit", "--autostash", ua.UPDATE_REMOTE, "main",
              ok=False)
    assert res.returncode != 0
    assert ua.settle(clone, created=created(res.stdout + res.stderr)).status == "none"
    assert stashes(clone) == [] and pins(clone) == []


def test_later_on_unlisted_changes_are_reported_not_applied(clone):
    dirty(clone)
    sha = pull_unstored(clone)
    stash_lock(clone).unlink()
    result = ua.settle(clone, created=sha, late=True, delays=FAST)
    assert (result.status, result.files) == ("kept", ["a.txt", "b.txt", "gone.txt"])
    assert (clone / "gone.txt").exists() and stashes(clone) == [result.sha]
    assert ledger(clone) and result.sha in result.message


@pytest.mark.parametrize("dropped", [True, False])
def test_later_on_a_conflict_the_user_resolved_stays_resolved(clone, dropped):
    """Review E1: resolved in a terminal in favour of the update, entry dropped
    as git suggests, or not yet."""
    write(clone / "up.txt", edited(3, "MINE"))
    out = pull(clone, held=False)
    [sha] = stashes(clone)
    git(clone, "checkout", "--ours", "--", "up.txt")
    git(clone, "add", "up.txt")
    if dropped:
        git(clone, "stash", "drop", "-q")
    resolved = (clone / "up.txt").read_bytes()
    result = ua.settle(clone, created=created(out), late=True, delays=FAST)
    assert result.status == "kept" and sha[:10] in result.message
    assert (clone / "up.txt").read_bytes() == resolved
    assert git(clone, "status", "--porcelain", "-uno").stdout == ""
    assert stashes(clone) == ([] if dropped else [sha])
    assert pins(clone) == [] and ledger(clone) is not dropped


def test_later_on_changes_put_back_by_hand_leave_only_a_spare_copy(clone):
    dirty(clone)
    out = pull(clone)
    lock(clone).unlink()
    git(clone, "stash", "apply", "-q")
    result = ua.settle(clone, created=created(out), late=True, delays=FAST)
    assert (result.status, result.files) == ("kept", [])
    assert "are in your files" in result.message and len(stashes(clone)) == 1


def test_later_on_an_unresolved_conflict_still_reaches_the_modal(clone):
    write(clone / "up.txt", edited(3, "MINE"))
    out = pull(clone, held=False)
    result = ua.settle(clone, created=created(out), late=True, delays=FAST)
    assert (result.status, result.files) == ("conflict", ["up.txt"])


def test_later_on_work_built_on_the_changes_is_not_reported(clone):
    dirty(clone)
    out = pull(clone, held=False)
    write(clone / "a.txt", edited(5, "MINE a, and more"))
    assert ua.settle(clone, created=created(out), late=True, delays=FAST).status == "none"
    assert stashes(clone) == [] and pins(clone) == [] and not ledger(clone)


# --- what an earlier update left --------------------------------------------


def _doctor(clone):
    return ua.probe(clone, None, {})


def test_a_leftover_of_an_earlier_update_is_reported_not_applied(clone):
    dirty(clone)
    pull(clone)
    lock(clone).unlink()
    git(clone, "commit", "-q", "--allow-empty", "-m", "later work")
    [finding] = _doctor(clone)
    assert finding.status == doctor.STATUS_PROBLEM and finding.condition_id == ua.CID_KEPT
    assert "left by a VCO update" in finding.summary
    assert (clone / "gone.txt").exists() and len(stashes(clone)) == 1
    json.dumps(finding.detail)
    report = doctor.DoctorReport(folder=clone, scope=doctor.SCOPE_BOOT, findings=[finding])
    [entry] = doctor.deferral_entries_for(report)
    assert entry.condition_id == ua.CID_KEPT and stashes(clone)[0] in entry.command_to_apply
    assert ua.still_kept(clone) is True


def test_an_autostash_that_cannot_be_tied_to_an_update_says_so(clone):
    write(clone / "a.txt", edited(5, "MINE a"))
    kept = git(clone, "stash", "create", "autostash").stdout.strip()
    git(clone, "stash", "store", "-m", "autostash", kept)
    [finding] = _doctor(clone)
    assert "VCO cannot tell" in finding.summary


def test_an_ordinary_stash_and_an_ordinary_repo_are_not_reported(clone):
    write(clone / "a.txt", edited(5, "MINE a"))
    git(clone, "stash", "push", "-qm", "autostash")
    [finding] = _doctor(clone)
    assert finding.status == doctor.STATUS_OK and finding.condition_id == ua.CID_KEPT
    assert ua.still_kept(clone) is False
    git(clone, "remote", "rename", ua.UPDATE_REMOTE, "origin")
    assert _doctor(clone) == [] and ua.still_kept(clone) is None


def test_a_dismissal_holds_for_that_entry_only(clone, monkeypatch):
    dirty(clone)
    pull(clone)
    lock(clone).unlink()
    seen = []

    def suppresses(folder, cid, fields, **_k):
        seen.append((cid, fields))
        return True

    monkeypatch.setattr("vco_lib.deferral_dismissal.dismissal_suppresses", suppresses)
    [finding] = _doctor(clone)
    assert finding.status == doctor.STATUS_OK and finding.condition_id == ""
    assert seen == [(ua.CID_KEPT, {"stashes": stashes(clone)})]


def test_the_doctor_runs_the_probe_at_launcher_start_too():
    _fn, scopes = doctor.PROBES["update_autostash"]
    assert set(scopes) == {doctor.SCOPE_FULL, doctor.SCOPE_BOOT}
    assert ua.CID_KEPT in doctor.DOCTOR_OWNED_CIDS
    assert ua.CID_KEPT in doctor.DOCTOR_SELF_RESOLVING_CIDS


def test_cli_speaks_one_json_object(clone):
    dirty(clone)
    out = pull(clone)
    lock(clone).unlink()
    res = subprocess.run(
        [sys.executable, "-m", "vco_lib.update_autostash", "settle", "--folder", str(clone),
         "--created", created(out), "--before-tip", "none", "--json"],
        cwd=REPO, env=child_env(), capture_output=True, text=True, encoding="utf-8")
    reply = json.loads(res.stdout)
    assert res.returncode == 0 and reply["ok"] and reply["status"] == "restored"
    bad = subprocess.run(
        [sys.executable, "-m", "vco_lib.update_autostash", "drop", "--folder", str(clone.parent),
         "--sha", "0" * 40, "--json"],
        cwd=REPO, env=child_env(), capture_output=True, text=True, encoding="utf-8")
    assert bad.returncode == 1 and json.loads(bad.stdout)["ok"] is False
