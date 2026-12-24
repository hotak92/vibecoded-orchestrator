# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""vco_lib.update_autostash — the user's local changes after an update's ``--autostash``.

``git pull --autostash`` (and ``git rebase --autostash``) puts the user's
uncommitted changes in a commit, merges, then applies that commit again. When
the re-apply fails, git KEEPS the commit as a stash entry whose reflog subject
is exactly ``autostash``, prints a line whose wording depends on the git
version (2.43 calls every failure a conflict) and exits 0. Two states:

* a real conflict leaves unmerged index entries — the launcher's autostash-pop
  modal resolves those;
* a held ``.git/index.lock`` (any other git command in the clone), or a file
  written between the merge and the re-apply, leaves NO unmerged entry and
  nothing applied. Until v0.2.113 the launcher read that state as "restored"
  and the user's edits were gone from the working tree without a word.

So the authority is the stash itself: an autostash entry that this git
operation created and that is still listed was NOT restored. One that is not
listed was applied, unless its edits are missing from the files: then git could
not even store it (``refs/stash`` held by another process), and the changes
exist only as an unreferenced commit. This module is
the one home of what follows from that, for the launcher (through
``services/vco_lib_bridge.rs``), the doctor and the user's terminal:

* :func:`settle` — put exactly that entry back: ``git stash apply <sha>`` with
  bounded retries, then file by file (:func:`restore_files`, which needs no
  index lock); drop the entry, found by sha, only after every file was read
  again and no other git command holds the index (it could still undo the
  write). Otherwise the entry stays and the user is told.
* :func:`restore` — the command that ledger entry prints.
* :func:`probe` / :func:`still_kept` — report entries left by an EARLIER
  update. Those are never applied automatically: they may be old.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "CID_KEPT", "KeptStash", "SettleResult", "drop_entry", "kept_entries",
    "probe", "doctor_entry", "restore", "restore_files", "settle", "still_kept",
    "main",
]

CID_KEPT = "update_local_changes_in_stash"

#: The reflog subject git itself gives an autostash it had to keep. A user's
#: ``git stash push -m autostash`` reads "On <branch>: autostash" instead.
AUTOSTASH_SUBJECT = "autostash"

#: The launcher's update remote; its name in HEAD's reflog is what ties an
#: autostash to a VCO update (``self_update.rs`` ``VCO_UPSTREAM_REMOTE``).
UPDATE_REMOTE = "vco_upstream"

#: Waits before the 2nd, 3rd, … ``git stash apply``. A lock held by another git
#: command clears in well under this; a stale one never does, and then
#: :func:`restore_files` takes over.
RETRY_DELAYS_S: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)

#: One git step. Long on purpose: an apply killed part-way is worse than a slow one.
GIT_TIMEOUT_S = 600

#: How many files a one-line message names.
_NAMED_FILES = 8

#: VCO's own refs. They hold a set-aside commit that is in no stash entry, so
#: git never garbage-collects it. ``git push`` does not send them by default.
PIN_REFS = "refs/vco/autostash/"

_SYMLINK = "120000"
_GITLINK = "160000"


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------


def _env() -> dict:
    # The messages below are matched in English; an inherited index/dir would
    # point git at another repository.
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env["LC_ALL"] = "C"
    return env


def _git(folder: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["git", *args], cwd=str(folder), env=_env(), stdin=subprocess.DEVNULL,
        capture_output=True, timeout=GIT_TIMEOUT_S, **_text_kwargs())


def _git_bytes(folder: Path, *args: str) -> "subprocess.CompletedProcess[bytes]":
    return subprocess.run(
        ["git", *args], cwd=str(folder), env=_env(), stdin=subprocess.DEVNULL,
        capture_output=True, timeout=GIT_TIMEOUT_S)


class GitError(RuntimeError):
    """A git step this module needs an answer from gave none."""


def _out(folder: Path, *args: str) -> str:
    res = _git(folder, *args)
    if res.returncode != 0:
        raise GitError(f"`git {' '.join(args)}` failed: {_last_line(res.stderr)}")
    return res.stdout


def _last_line(text: Optional[str]) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else "no error text"


def _stash_list(folder: Path) -> list[tuple[str, str]]:
    """``(sha, reflog subject)`` of every entry, newest first (index = ``n``
    of ``stash@{n}``; ``%gd`` is not used, ``log.date`` rewrites it)."""
    rows = []
    for line in _out(folder, "stash", "list", "--format=%H%x09%gs").splitlines():
        sha, _, subject = line.partition("\t")
        if sha:
            rows.append((sha, subject))
    return rows


def _unmerged(folder: Path) -> list[str]:
    raw = _out(folder, "diff", "--name-only", "--diff-filter=U", "-z")
    return [p for p in raw.split("\0") if p]


def _head_reflog(folder: Path) -> list[tuple[str, str]]:
    """``(sha, subject)`` of HEAD's reflog, newest first; empty when there is
    none (disabled or expired)."""
    res = _git(folder, "reflog", "show", "--format=%H%x09%gs", "HEAD")
    if res.returncode != 0:
        return []
    rows = []
    for line in res.stdout.splitlines():
        sha, _, subject = line.partition("\t")
        rows.append((sha, subject))
    return rows


# ---------------------------------------------------------------------------
# Restoring file by file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Side:
    """One version of one path: ``None`` data = the path does not exist."""

    mode: str = ""
    data: Optional[bytes] = None

    def same_as(self, other: "_Side") -> bool:
        if self.data is None or other.data is None:
            return self.data is other.data
        if (self.mode == _SYMLINK) != (other.mode == _SYMLINK):
            return False
        return self.data == other.data


@dataclass(frozen=True)
class _Change:
    path: str
    base: _Side
    kept: _Side


def _blob(folder: Path, mode: str, oid: str, path: str) -> _Side:
    if set(oid) == {"0"}:
        return _Side()
    if mode == _GITLINK:
        return _Side(mode, b"")
    # --filters: the bytes a checkout would write (line endings, filters), so
    # they compare with the file on disk.
    args = (("cat-file", "blob", oid) if mode == _SYMLINK
            else ("cat-file", "--filters", f"--path={path}", oid))
    res = _git_bytes(folder, *args)
    if res.returncode != 0:
        raise GitError(f"could not read the kept version of {path}")
    return _Side(mode, res.stdout)


def _changes(folder: Path, sha: str) -> list[_Change]:
    """Every tracked change the stash commit holds against its base."""
    res = _git_bytes(folder, "diff-tree", "-r", "-z", "--no-renames", "--raw",
                     "--full-index", f"{sha}^1", sha)
    if res.returncode != 0:
        raise GitError(f"could not read stash entry {sha}")
    fields = res.stdout.split(b"\0")
    out = []
    for meta, raw_path in zip(fields[0::2], fields[1::2]):
        old_mode, new_mode, old, new, _status = meta.decode("ascii").lstrip(":").split(" ")
        path = os.fsdecode(raw_path)
        out.append(_Change(path, _blob(folder, old_mode, old, path),
                           _blob(folder, new_mode, new, path)))
    return out


def _on_disk(target: Path) -> Optional[_Side]:
    """The file as it is now; ``None`` when it is neither a file, a link nor
    absent (a directory took its place)."""
    if target.is_symlink():
        return _Side(_SYMLINK, os.fsencode(os.readlink(target)))
    if not target.exists():
        return _Side()
    if not target.is_file():
        return None
    return _Side("100644", target.read_bytes())


def _merge(folder: Path, now: bytes, base: bytes, kept: bytes) -> Optional[bytes]:
    """Three-way merge of the file as it is with the kept edit; ``None`` when
    they touch the same lines (or the file is binary)."""
    with tempfile.TemporaryDirectory(prefix="vco-autostash-") as tmp:
        names = []
        for name, data in (("now", now), ("base", base), ("kept", kept)):
            p = Path(tmp) / name
            p.write_bytes(data)
            names.append(str(p))
        res = _git_bytes(folder, "merge-file", "-p", "--quiet", *names)
    return res.stdout if res.returncode == 0 else None


def _wanted(folder: Path, change: _Change, now: _Side) -> Optional[_Side]:
    """What the file must hold for the kept edit to be back, given what it
    holds ``now``; ``None`` = only a person can decide."""
    if _GITLINK in (change.base.mode, change.kept.mode):
        return None
    if now.same_as(change.kept):
        return now
    if now.same_as(change.base):
        return change.kept
    if None in (now.data, change.base.data, change.kept.data):
        return None
    if _SYMLINK in (now.mode, change.base.mode, change.kept.mode):
        return None
    assert now.data is not None and change.base.data is not None  # narrowed above
    assert change.kept.data is not None
    merged = _merge(folder, now.data, change.base.data, change.kept.data)
    return None if merged is None else _Side(change.kept.mode, merged)


def _inside(folder: Path, target: Path) -> bool:
    try:
        target.parent.resolve().relative_to(folder.resolve())
        return True
    except (OSError, ValueError):
        return False


def _write(target: Path, side: _Side) -> None:
    from vco_lib.atomic import atomic_write_bytes

    if side.data is None:
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if side.mode == _SYMLINK:
        target.unlink(missing_ok=True)
        os.symlink(os.fsdecode(side.data), target)
        return
    mode = target.stat().st_mode & 0o777 if target.is_file() else 0o644
    if target.is_symlink():
        target.unlink()
    atomic_write_bytes(target, side.data, mode=mode)


def _wanted_mode(target: Path, change: _Change) -> Optional[int]:
    """The mode the file needs for an executable-bit change the kept edit holds
    (POSIX), or ``None`` when it needs no change."""
    if os.name == "nt" or target.is_symlink() or not target.is_file():
        return None
    if change.kept.mode == change.base.mode or change.kept.mode not in ("100644", "100755"):
        return None
    mode = target.stat().st_mode & 0o777
    wanted = mode | 0o111 if change.kept.mode == "100755" else mode & ~0o111
    # git records one bit, the owner's.
    return wanted if (wanted ^ mode) & 0o100 else None


def _exec_bit_missing(target: Path, change: _Change) -> bool:
    return _wanted_mode(target, change) is not None


def _fix_exec_bit(target: Path, change: _Change) -> None:
    wanted = _wanted_mode(target, change)
    if wanted is not None:
        target.chmod(wanted)


def restore_files(folder: Path, sha: str) -> tuple[list[str], list[str]]:
    """Put each change of stash entry *sha* back on its own.

    Returns ``(restored, remaining)``. A file whose kept edit is already there
    is neither. A file that changed on the same lines since is left exactly as
    it is and reported in ``remaining``. Never touches the index, so a held
    ``index.lock`` does not stop it; running it again is a no-op.
    """
    folder = Path(folder)
    restored: list[str] = []
    remaining: list[str] = []
    for change in _changes(folder, sha):
        target = folder / change.path
        try:
            now = _on_disk(target) if _inside(folder, target) else None
            wanted = None if now is None else _wanted(folder, change, now)
            if now is None or wanted is None:
                remaining.append(change.path)
                continue
            if not wanted.same_as(now):
                if _on_disk(target) != now:  # written while we merged
                    remaining.append(change.path)
                    continue
                _write(target, wanted)
                restored.append(change.path)
            _fix_exec_bit(target, change)
        except OSError:
            remaining.append(change.path)
    return restored, remaining


def _left_out(folder: Path, sha: str) -> list[str]:
    """Of :func:`missing_files`, those that are exactly as committed: nobody has
    worked on them since, so the edit is plainly absent, not built upon."""
    out = []
    for path in missing_files(folder, sha):
        now = _on_disk(folder / path)
        if now is not None and now.same_as(_head_side(folder, path)):
            out.append(path)
    return out


def _head_side(folder: Path, path: str) -> _Side:
    row = _out(folder, "ls-tree", "-z", "HEAD", "--", f":(literal){path}").split("\0")[0]
    if not row:
        return _Side()
    mode, _kind, oid = row.split("\t", 1)[0].split(" ")
    return _blob(folder, mode, oid, path)


def _is_in(folder: Path, change: _Change, now: _Side, head: _Side) -> bool:
    """Whether *change* is in a file holding *now*, *head* being what the
    update left there."""
    return any(side is not None and side.same_as(now)
               for side in (_wanted(folder, change, head), _wanted(folder, change, now)))


def _in_a_renamed_file(folder: Path, change: _Change, others: Sequence[str]) -> bool:
    """The update renamed the file: git put the edit into the new name."""
    for path in others:
        now = _on_disk(folder / path)
        head = _head_side(folder, path)
        if now is not None and not now.same_as(head) and _is_in(folder, change, now, head):
            return True
    return False


def missing_files(folder: Path, sha: str) -> list[str]:
    """The files that do not hold their change of the set-aside commit *sha*,
    read from disk now."""
    folder = Path(folder)
    changes = _changes(folder, sha)
    own = {c.path for c in changes}
    others: Optional[list[str]] = None
    missing: list[str] = []
    for change in changes:
        target = folder / change.path
        now = _on_disk(target)
        if now is None or _GITLINK in (change.base.mode, change.kept.mode):
            missing.append(change.path)
            continue
        head = _head_side(folder, change.path)
        if now.data is None and head.data is None and change.kept.data is not None:
            if others is None:
                raw = _out(folder, "diff", "--name-only", "-z", "HEAD")
                others = [p for p in raw.split("\0") if p and p not in own]
            if not _in_a_renamed_file(folder, change, others):
                missing.append(change.path)
        elif not _is_in(folder, change, now, head) or _exec_bit_missing(target, change):
            missing.append(change.path)
    return missing


# ---------------------------------------------------------------------------
# Keeping a commit git did not store, and dropping
# ---------------------------------------------------------------------------


def _pins(folder: Path) -> list[str]:
    return _out(folder, "for-each-ref", "--format=%(objectname)", PIN_REFS).split()


def _unpin(folder: Path, sha: str) -> None:
    if sha in _pins(folder):
        _git(folder, "update-ref", "-d", PIN_REFS + sha, sha)


def _held_by_operation(folder: Path) -> bool:
    """A stopped merge or rebase still holds its autostash."""
    if _git(folder, "rev-parse", "--verify", "--quiet", "MERGE_AUTOSTASH").returncode == 0:
        return True
    git_dir = folder / _out(folder, "rev-parse", "--git-dir").strip()
    return any((git_dir / d / "autostash").is_file() for d in ("rebase-merge", "rebase-apply"))


def _unstored(folder: Path, created: str) -> Optional[str]:
    """The full id of an autostash git neither applied nor stored."""
    if _held_by_operation(folder):
        return None
    res = _git(folder, "rev-parse", "--verify", "--quiet", f"{created}^{{commit}}")
    sha = res.stdout.strip()
    if res.returncode != 0 or not sha:
        return None
    return sha if _unmerged(folder) or missing_files(folder, sha) else None


def _store(folder: Path, sha: str, delays: Sequence[float],
           sleep: Callable[[float], None]) -> bool:
    """Do git's own last step again: list *sha* as an ``autostash`` entry. It
    is pinned first and unpinned once listed, so at no point can it be lost."""
    _git(folder, "update-ref", PIN_REFS + sha, sha)
    for wait in (0.0, *delays):
        if wait:
            sleep(wait)
        _git(folder, "stash", "store", "-m", AUTOSTASH_SUBJECT, sha)
        if any(s == sha for s, _ in _stash_list(folder)):
            _unpin(folder, sha)
            return True
    return False


def _index_held(folder: Path) -> bool:
    """Another git command is running in the clone (or left its lock)."""
    path = _out(folder, "rev-parse", "--git-path", "index.lock").strip()
    return (folder / path).exists()


def _drop_if_safe(folder: Path, sha: str, sleep: Callable[[float], None]) -> bool:
    """Drop the entry unless a running git command could still undo what was
    just written: a checkout or stash that holds the index rewrites files after
    us, and the entry would be the only copy left."""
    return not _index_held(folder) and drop_entry(folder, sha, sleep=sleep)


def _track_new_files(folder: Path, sha: str) -> list[str]:
    """A new file the user had already added comes back added, as ``git stash
    apply`` does it. Returns those that could not be (the index is held)."""
    left = []
    for change in _changes(folder, sha):
        if change.base.data is not None or not (folder / change.path).is_file():
            continue
        spec = f":(literal){change.path}"
        if _out(folder, "ls-files", "--", spec).strip():
            continue
        if _git(folder, "add", "-f", "--", spec).returncode != 0:
            left.append(change.path)
    return left


def drop_entry(folder: Path, sha: str, *, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Drop the stash entry whose commit is *sha*, and no other (and VCO's own
    ref to it, if any). True when it is no longer listed.

    ``git stash drop`` takes a position, and another session can push between
    the look-up and the drop — so the sha git says it dropped is checked, and
    an entry dropped by that race is stored back.
    """
    for attempt in range(3):
        if attempt:
            sleep(RETRY_DELAYS_S[attempt - 1])
        rows = _stash_list(folder)
        at = next((i for i, (s, _) in enumerate(rows) if s == sha), None)
        if at is None:
            _unpin(folder, sha)
            return True
        res = _git(folder, "stash", "drop", f"stash@{{{at}}}")
        if res.returncode != 0:
            continue
        dropped = res.stdout.rsplit("(", 1)[-1].split(")", 1)[0].strip()
        if dropped and dropped != sha:
            subject = dict(rows).get(dropped, "stash")
            _git(folder, "stash", "store", "-m", subject, dropped)
    return all(s != sha for s, _ in _stash_list(folder))


# ---------------------------------------------------------------------------
# Settling an update's own entry
# ---------------------------------------------------------------------------


@dataclass
class SettleResult:
    """``status``: ``none`` (nothing was kept), ``restored``, ``conflict``
    (unmerged files: the autostash-pop modal's case) or ``kept``."""

    status: str
    sha: str = ""
    #: ``conflict``: the unmerged files. ``kept``: the files still to restore.
    files: list[str] = field(default_factory=list)
    message: str = ""
    #: ``restored``: whether the entry was also removed from the stash.
    dropped: bool = False

    def to_dict(self) -> dict:
        return {"ok": True, "status": self.status, "sha": self.sha,
                "files": self.files, "message": self.message, "dropped": self.dropped}


#: Why a file cannot take its edit back, true for every such file.
_WHY_NOT = "the file has other edits on the same lines, or was moved, removed or replaced"


def _names(files: Sequence[str]) -> str:
    shown = ", ".join(files[:_NAMED_FILES])
    more = len(files) - _NAMED_FILES
    return f"{shown} and {more} more" if more > 0 else shown


def _own_entry(rows: list[tuple[str, str]], created: str) -> Optional[str]:
    """The entry the git operation created and kept, by its id (what git printed
    as "Created autostash: …", or held in ``MERGE_AUTOSTASH``)."""
    return next((s for s, _ in rows if s.startswith(created)), None)


def _new_autostashes(folder: Path, rows: list[tuple[str, str]],
                     before_tip: Optional[str]) -> list[str]:
    """``autostash`` entries above *before_tip* (the stash tip recorded before
    the operation, ``none`` for an empty stash) made from a commit this
    checkout's HEAD has been on. NOT proof that they are this operation's: the
    stash is shared with every session and worktree of the repository."""
    shas = [s for s, _ in rows]
    if before_tip == "none":
        new = rows
    elif before_tip in shas:
        new = rows[:shas.index(before_tip)]
    else:
        return []
    been_on = {s for s, _ in _head_reflog(folder)}
    return [s for s, subject in new if subject == AUTOSTASH_SUBJECT
            and _out(folder, "rev-parse", f"{s}^1").strip() in been_on]


def _report_unnamed(folder: Path, before_tip: Optional[str]) -> SettleResult:
    """Git named no autostash, so no entry can be proven ours: report only."""
    found = _new_autostashes(folder, _stash_list(folder), before_tip)
    missing = {s: files for s in found if (files := missing_files(folder, s))}
    if not missing:
        return SettleResult("none")
    _emit(folder)
    sha, files = next(iter(missing.items()))
    return SettleResult(
        "kept", sha, files,
        f"During the update, uncommitted changes to {_names(files)} went into the git stash "
        f"(entry {sha[:10]}). VCO cannot tell whether the update or another git command put them "
        f"there, so it did not touch them. If they are yours: {_restore_command(folder, sha)}")


def _settle_late(folder: Path, sha: Optional[str], created: str) -> SettleResult:
    """The operation was concluded earlier, perhaps by the user, who may have
    resolved, left out or dropped the changes on purpose: report, never apply.

    Listed: kept, with the command. Not listed: the user dropped it, or git lost
    it. Only when no file holds or builds on any of it, and it would have gone in
    cleanly (so git had no conflict to ask the user about), is it stored again.
    """
    unmerged = _unmerged(folder)
    if sha is not None:
        if unmerged:
            return SettleResult(
                "conflict", sha, unmerged,
                f"Your local changes conflict with the update in {_names(unmerged)}. They are "
                f"kept in the git stash (entry {sha[:10]}).")
        missing = missing_files(folder, sha)
        _emit(folder)
        state = (f"are not in your files, or only in part: {_names(missing)}. VCO did not put them "
                 "back, because that may have been your choice. If you want them" if missing else
                 "are in your files. To check that and remove the spare copy")
        return SettleResult(
            "kept", sha, missing,
            f"The local changes set aside before the merge {state}: "
            f"{_restore_command(folder, sha)}. They are kept in the git stash (entry {sha[:10]}).")
    lost = None if unmerged else _unstored(folder, created)
    if lost is None:
        return SettleResult("none")
    changes = _changes(folder, lost)
    left_out = _left_out(folder, lost)
    if len(left_out) < len(changes):
        return SettleResult("none")
    command = _restore_command(folder, lost)
    if any(_wanted(folder, c, _head_side(folder, c.path)) is None for c in changes):
        return SettleResult(
            "kept", lost, left_out,
            f"The local changes set aside before the merge ({_names(left_out)}) are neither in your "
            "files nor in the git stash. If you dropped them, there is nothing to do. If not, this "
            f"brings back what fits: {command}")
    listed = _store(folder, lost, RETRY_DELAYS_S[:2], time.sleep)
    _emit(folder)
    return SettleResult(
        "kept", lost, left_out,
        f"Local changes set aside before the merge are not in your files: {_names(left_out)}. VCO "
        "did not put them back, because leaving them out may have been your choice. They are kept "
        f"{'in the git stash as ' if listed else 'as '}commit {lost}. To put them back: {command}")


def settle(folder: Path, *, before_tip: Optional[str] = None, created: Optional[str] = None,
           late: bool = False, delays: Sequence[float] = RETRY_DELAYS_S,
           sleep: Callable[[float], None] = time.sleep) -> SettleResult:
    """Put the changes this update's git operation kept back in the working
    tree. See the module docstring; ``kept`` also writes the ledger entry.

    Only *created*, the id of this operation's own autostash, allows a write.
    Without it, entries above *before_tip* are reported (:func:`_report_unnamed`);
    with *late*, everything is (:func:`_settle_late`)."""
    folder = Path(folder)
    if not created:
        return _report_unnamed(folder, before_tip)
    sha = _own_entry(_stash_list(folder), created)
    if late:
        return _settle_late(folder, sha, created)
    listed = sha is not None
    if sha is None:
        sha = _unstored(folder, created)
        listed = sha is not None and _store(folder, sha, delays, sleep)
    if sha is None:
        return SettleResult("none")
    where = (f"in the git stash (entry {sha[:10]})" if listed else
             f"as commit {sha} (git could not list it in the stash)")
    unmerged = _unmerged(folder)
    applied = False
    if not unmerged:
        for wait in (0.0, *delays):
            if wait:
                sleep(wait)
            res = _git(folder, "stash", "apply", sha)
            applied = res.returncode == 0
            unmerged = _unmerged(folder)
            if applied or unmerged or "would be overwritten" in res.stderr:
                break
    if unmerged:
        return SettleResult(
            "conflict", sha, unmerged,
            f"Your local changes conflict with the update in {_names(unmerged)}. They are "
            f"kept {where}.")
    if not applied:
        restore_files(folder, sha)
    # The authority is what the files hold now, not what was written: another
    # git command may have rewritten them in between.
    remaining = missing_files(folder, sha)
    if not remaining:
        untracked = _track_new_files(folder, sha)
        dropped = _drop_if_safe(folder, sha, sleep)
        message = "Your local changes were put back."
        if untracked:
            message += (f" These new files are no longer staged: {_names(untracked)} "
                        "(`git add` them again).")
        if not dropped:
            message += (f" A copy is still kept {where}, because another git command was running or "
                        "left a lock. This checks your files and then removes the copy: "
                        + _restore_command(folder, sha))
        return SettleResult("restored", sha, dropped=dropped, message=message)
    _emit(folder)
    return SettleResult(
        "kept", sha, remaining,
        f"Your local changes to {_names(remaining)} could not be put back: {_WHY_NOT}. "
        f"Nothing is lost: they are kept {where}. To put them back later: "
        f"{_restore_command(folder, sha)}")


def _restore_command(folder: Path, sha: str) -> str:
    from vco_lib import remedy_shell

    return remedy_shell.command_line([sys.executable, "-m", "vco_lib.update_autostash", "restore",
                                      "--folder", folder, "--sha", sha])


def _find_set_aside(folder: Path, sha: str) -> Optional[str]:
    """The set-aside commit named *sha*: a stash entry, one VCO keeps, or a
    full id of a stash-shaped commit neither of them lists."""
    known = [s for s, _ in _stash_list(folder)] + _pins(folder)
    found = next((s for s in known if len(sha) >= 7 and s.startswith(sha)), None)
    if found is None and len(sha) >= 40:
        shaped = _git(folder, "rev-parse", "--verify", "--quiet", f"{sha}^2^{{commit}}")
        found = sha if shaped.returncode == 0 else None
    return found


def restore(folder: Path, sha: str) -> SettleResult:
    """The printed command: bring back whatever is still missing of *sha*, and
    drop the entry once nothing is."""
    folder = Path(folder)
    listed = _find_set_aside(folder, sha)
    if listed is None:
        return SettleResult("none", sha, message=f"The git stash of {folder} has no entry {sha}.")
    restored, _unplaced = restore_files(folder, listed)
    remaining = missing_files(folder, listed)
    restored = [p for p in restored if p not in remaining]
    if remaining:
        head = f"Put back: {_names(restored)}. " if restored else ""
        return SettleResult(
            "kept", listed, remaining,
            f"{head}Not put back, because {_WHY_NOT}: {_names(remaining)}. See your version of one with "
            f"`git show {listed[:10]}:<file>`, copy over what you want, then run this command "
            "again. Your set-aside version is kept.")
    untracked = _track_new_files(folder, listed)
    dropped = _drop_if_safe(folder, listed, time.sleep)
    refresh_ledger(folder)
    return SettleResult(
        "restored", listed, dropped=dropped,
        message=(f"Put back: {_names(restored)}." if restored
                 else "Every change in that entry is already in your files.")
        + (f" New files that are not staged any more: {_names(untracked)}." if untracked else "")
        + ("" if dropped else f" The copy {listed[:10]} is still there: another git command is "
           "running or left .git/index.lock. Run this command again afterwards."))


# ---------------------------------------------------------------------------
# Reporting what an earlier update left
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeptStash:
    sha: str
    when: str
    files: tuple[str, ...]
    #: HEAD's reflog shows a pull/rebase from ``vco_upstream`` starting at this
    #: entry's base commit. False = VCO cannot tell whose it is.
    from_update: bool
    #: False: no stash entry, only VCO's own ref (:data:`PIN_REFS`) holds it.
    listed: bool = True
    #: True: the files already hold every change; the entry is a spare copy.
    in_files: bool = False


def _is_update_subject(subject: str) -> bool:
    return subject.startswith(("pull ", "rebase")) and UPDATE_REMOTE in subject


def kept_entries(folder: Path) -> Optional[list[KeptStash]]:
    """Set-aside changes still in the clone's stash, or held by VCO's own ref
    because git could not store them there; ``None`` when that cannot
    be said (not a git clone with the update remote, or a stash conflict is
    being resolved — the autostash-pop condition owns that state)."""
    folder = Path(folder)
    if not (folder / ".git").exists():
        return None
    try:
        if _git(folder, "remote", "get-url", UPDATE_REMOTE).returncode != 0:
            return None
        stash = _stash_list(folder)
        rows = [s for s, subject in stash if subject == AUTOSTASH_SUBJECT]
        pins = [s for s in _pins(folder) if s not in dict(stash)]
        rows += pins
        if rows and _unmerged(folder):
            return None
        reflog = _head_reflog(folder) if rows else []
        update_bases = {before for (_, subject), (before, _) in zip(reflog, reflog[1:])
                        if _is_update_subject(subject)}
        out = []
        for sha in rows:
            base = _out(folder, "rev-parse", f"{sha}^1").strip()
            files = _out(folder, "diff-tree", "-r", "-z", "--no-renames", "--name-only",
                         f"{sha}^1", sha)
            out.append(KeptStash(
                sha, _out(folder, "show", "-s", "--format=%cs", sha).strip(),
                tuple(p for p in files.split("\0") if p), base in update_bases or sha in pins,
                sha not in pins, not missing_files(folder, sha)))
        return out
    except (GitError, OSError, subprocess.TimeoutExpired):
        return None


def _summary(kept: Sequence[KeptStash]) -> str:
    def one(k: KeptStash) -> str:
        whose = ("left by a VCO update" if k.from_update else
                 "VCO cannot tell whether an update or a git command of yours left it")
        name = k.sha[:10] if k.listed else f"commit {k.sha}, not listed in the stash,"
        state = ("your files already hold these changes, so this is a spare copy" if k.in_files
                 else "not in your files, or only in part")
        return (f"{name} ({k.when}, {len(k.files)} file(s): {_names(k.files)}; {state}; "
                f"{whose})")

    return ("Uncommitted local changes that `git --autostash` set aside are still in the git "
            "stash: " + "; ".join(one(k) for k in kept))


def _command(folder: Path, kept: Sequence[KeptStash]) -> str:
    from vco_lib import remedy_shell

    lines = []
    for k in kept:
        lines += [
            f"# {k.sha[:10]}, {k.when}. Look at the changes first:",
            remedy_shell.command_line(["git", "-C", folder, "stash", "show", "-p", k.sha]),
            ("# Remove the spare copy (it first checks that your files hold every change):"
             if k.in_files else
             "# Put them back (a file you have edited on the same lines since is left alone\n"
             "# and named; the stash entry is removed only when everything is back):"),
            _restore_command(folder, k.sha),
        ]
    lines += [
        "# You do not need them? Dismiss this entry; the stash is not touched:",
        remedy_shell.command_line([sys.executable, "-m", "vco_lib.project_init",
                                   "dismiss-deferral", "--folder", folder,
                                   "--condition-id", CID_KEPT]),
    ]
    return remedy_shell.steps(*lines)


def _dismiss_fields(kept: Sequence[KeptStash]) -> dict:
    return {"stashes": sorted(k.sha for k in kept)}


def _entry(folder: Path, kept: Sequence[KeptStash]):
    from vco_lib.deferral_report import DeferralEntry

    return DeferralEntry(
        condition_id=CID_KEPT,
        title="Local changes from before an update are still in the git stash",
        detected=_summary(kept),
        why_deferred=(
            "An update sets your uncommitted changes aside, merges, and puts them back. For "
            "these the last step did not succeed (another git command held the repository, or "
            "a file changed meanwhile). Nothing is lost: the stash entry holds them. VCO never "
            "applies an entry from an earlier run by itself, because it may be old and your "
            "files may have moved on. The entry clears itself once the stash no longer holds "
            "them."
        ),
        command_to_apply=_command(folder, kept),
        severity="warning",
        disposition="action_required",
        # A dismissal holds for THIS set of entries; a new one re-fires it.
        dismiss_fields=_dismiss_fields(kept),
        kg_node_refs=["docs/TROUBLESHOOTING.md"],
    )


def _emit(folder: Path) -> bool:
    from vco_lib.deferral_emit import emit

    kept = kept_entries(folder)
    return bool(kept) and emit(folder, _entry(folder, kept), keep_first_detected=True)


def refresh_ledger(folder: Path) -> Optional[list[KeptStash]]:
    """Write or clear the ledger entry from what the stash holds now."""
    from vco_lib.deferral_emit import resolve_conditions
    from vco_lib.deferral_report import DeferralReport

    kept = kept_entries(folder)
    if kept:
        _emit(folder)
    elif kept is not None and DeferralReport.read(folder).has_condition(CID_KEPT):
        resolve_conditions(folder, [CID_KEPT])
    return kept


def still_kept(folder: Path) -> Optional[bool]:
    """Clear probe of :data:`CID_KEPT`."""
    kept = kept_entries(folder)
    return None if kept is None else bool(kept)


def probe(folder: Path, _res: Any, _ctx: dict) -> list:
    """Doctor probe ``update_autostash`` (launcher start, end of an update,
    ``vco doctor``). Reports; never applies."""
    from vco_lib import doctor as d
    from vco_lib.deferral_dismissal import dismissal_suppresses

    folder = Path(folder)
    kept = kept_entries(folder)
    if kept is None:
        return []
    if not kept:
        return [d.Finding(
            probe="update_autostash", status=d.STATUS_OK,
            summary="no local changes from an update are left in the git stash",
            condition_id=CID_KEPT)]
    if dismissal_suppresses(folder, CID_KEPT, _dismiss_fields(kept)):
        return [d.Finding(
            probe="update_autostash", status=d.STATUS_OK,
            summary=f"{len(kept)} autostash entr(y/ies) in the git stash, dismissed by you")]
    return [d.Finding(
        probe="update_autostash", status=d.STATUS_PROBLEM, summary=_summary(kept),
        fix=d.FIX_DEFER, condition_id=CID_KEPT, command=_command(folder, kept),
        detail={"folder": str(folder), "stashes": [asdict(k) for k in kept]},
    )]


def doctor_entry(finding: Any):
    """The ledger entry of a problem finding (one builder: :func:`_entry`)."""
    return _entry(Path(finding.detail["folder"]),
                  [KeptStash(**row) for row in finding.detail["stashes"]])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m vco_lib.update_autostash",
        description="Local changes an update set aside in the git stash.")
    sub = ap.add_subparsers(dest="verb", required=True)

    def verb(name: str, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        p.add_argument("--folder", type=Path, required=True, help="the VCO clone")
        p.add_argument("--json", action="store_true", help="print one JSON object")
        return p

    p = verb("settle", "put back what THIS update's git operation kept (used by the launcher)")
    p.add_argument("--before-tip", help="stash tip before the operation, or `none`")
    p.add_argument("--created", help="the autostash commit git reported")
    p.add_argument("--late", action="store_true",
                   help="time has passed and the user may have acted: report, never apply")
    p = verb("restore", "put the changes of one stash entry back, then remove the entry")
    p.add_argument("--sha", required=True)
    p = verb("drop", "remove exactly one stash entry, by commit id (used by the launcher)")
    p.add_argument("--sha", required=True)
    verb("report", "list what earlier updates left, and refresh UPDATE_DEFERRED.md")
    args = ap.parse_args(argv)

    folder = args.folder.resolve()
    reply: dict
    code = 0
    try:
        if args.verb == "settle":
            reply = settle(folder, before_tip=args.before_tip, created=args.created,
                           late=args.late).to_dict()
        elif args.verb == "restore":
            result = restore(folder, args.sha)
            reply, code = result.to_dict(), 0 if result.status == "restored" else 1
        elif args.verb == "drop":
            gone = drop_entry(folder, args.sha)
            code = 0 if gone else 1
            reply = {"ok": True, "dropped": gone,
                     "message": "" if gone else f"stash entry {args.sha} is still listed"}
        else:
            kept = refresh_ledger(folder)
            reply = {"ok": True, "stashes": [k.sha for k in kept or []],
                     "message": _summary(kept) if kept else "Nothing is left in the git stash."}
    except (GitError, OSError, subprocess.TimeoutExpired) as exc:
        reply, code = {"ok": False, "error": "git_failed", "message": str(exc)}, 1
    print(json.dumps(reply) if args.json else reply["message"])
    return code


if __name__ == "__main__":
    sys.exit(main())
