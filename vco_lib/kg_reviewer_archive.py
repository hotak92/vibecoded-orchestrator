# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The post-commit KG reviewer ARCHIVES superseded documents (v0.2.111).

Owner rulings 2026-12-10: archived documents in every monitored folder must
disappear from Weaviate; the maintainer agents archive superseded documents
and ACT DIRECTLY (no confirmation phase) — the main agent approves through
the commit; for ``knowledge/``: update > archive > delete, and delete only
when a node is completely superseded by a NAMED successor.

The reviewer itself cannot move or delete a file (its tools are Read / Glob /
Grep / hybrid_search and Write/Edit under ``knowledge/``; the shell is
denied — the v0.2.103 hardening stays). It ASKS, one line per file, in its
final answer (:func:`parse_directives`)::

    ARCHIVE: <project-relative path> | superseded by: <path or commit>
    DELETE: knowledge/<path> | successor: knowledge/<path>

and this module, run by ``kg_reviewer_backend.py`` after the guard, carries
each request out only when every check passes (:func:`execute`), each
refusal logged with its reason:

* the path is a regular file (not a symlink, no symlinked parent) inside
  the project, in a monitored folder — ``knowledge/**/*.md`` or a file the
  Development collection indexes (:func:`vco_lib.dev_doc_index.classify_rel`:
  ``docs/``, ``documents/``, ``.claude/context/``) — and not archived yet;
* it is not the user's work in progress: a TRACKED file the user had
  uncommitted changes on when the run started, or any file modified after
  the run started, is left alone;
* a LOCKED knowledge node (the guard's own :func:`lock_reason`) is never
  archived or deleted;
* ARCHIVE moves the file into the ``archive/`` subfolder of its own folder
  (same name) — never over an existing file;
* DELETE is for git-TRACKED ``knowledge/*.md`` nodes only, needs a
  successor node that exists, is not the node itself and is not archived,
  and copies the node's bytes to ``.claude/backups/kg-reviewer/<stamp>/``
  first (no backup, no delete). An untracked node is never deleted (no git
  trail would show it): the reviewer is told to archive it instead.

Every act is visible (v0.2.111 round 2):

* moves and deletions of git-tracked files are committed as ONE reviewer
  commit (``kg-sync: <short> archive …``, the recursion guard's prefix).
  The same "may the reviewer commit now?" check the node commit uses runs
  BEFORE any tracked file is touched; when it blocks, no tracked request is
  carried out, and a commit that fails afterwards is rolled back, so
  nothing is left staged in the user's index (when the roll-back itself
  cannot run — an ``index.lock`` blocks both — the staged paths are named
  to the session as such, never left silently);
* an untracked or ignored file (``.claude/context/`` usually is) cannot be
  committed, so it is moved and NOT committed;
* every request — done, moved-not-committed, refused (with its reason) or
  rolled back — is recorded in the reviewer's ledger
  (:func:`vco_lib.kg_reviewer_pending.record_archive_events`) and reaches
  the session once through the reviewer's alert row (the session-start line
  names it until then), besides the reviewer log.

The backend then re-syncs every touched path, so the archived file's rows —
under its old path too — leave Weaviate.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from vco_lib.kg_node_status import is_archived_content, is_archived_path

Log = Callable[[str], None]

ACTION_ARCHIVE = "ARCHIVE"
ACTION_DELETE = "DELETE"

_DIRECTIVE_RE = re.compile(
    r"^[ \t>*-]*`?(ARCHIVE|DELETE):[ \t]*`?([^|`\n]+?)`?[ \t]*\|[ \t]*"
    r"(?:superseded[ \t]+by|successor):[ \t]*`?([^`\n]*?)`?[ \t]*$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Directive:
    action: str
    rel: str
    #: ARCHIVE: what supersedes it (free text); DELETE: the successor node.
    because: str


@dataclass
class ArchiveOutcome:
    moved: List[Tuple[str, str]] = field(default_factory=list)
    deleted: List[str] = field(default_factory=list)
    refused: List[Tuple[str, str]] = field(default_factory=list)
    #: tracked paths whose move/delete was staged (the commit's pathspec).
    staged: List[str] = field(default_factory=list)
    #: moved files git does not track (moved, never committed).
    untracked: List[str] = field(default_factory=list)
    #: requests carried out and then undone because their commit failed.
    rolled_back: List[Tuple[str, str]] = field(default_factory=list)
    #: requests whose commit failed AND whose roll-back failed too (an
    #: index.lock blocks both): still staged, named to the session.
    left_staged: List[Tuple[str, str]] = field(default_factory=list)
    #: the bytes of each deleted node (to restore it on a failed commit).
    deleted_bytes: Dict[str, bytes] = field(default_factory=dict, repr=False)
    #: the reviewer commit that recorded the tracked moves, once made.
    commit_sha: str = ""

    def touched(self) -> List[str]:
        """Every path whose index rows must be re-synced."""
        out: List[str] = []
        for old, new in self.moved:
            out += [old, new]
        return out + list(self.deleted)

    def events(self, actions: Dict[str, str]) -> List[Dict[str, str]]:
        """One record per request for the session
        (:func:`vco_lib.kg_reviewer_pending.record_archive_events`).
        ``actions`` maps each requested path to its ACTION."""
        from vco_lib import kg_reviewer_pending as _p

        sha = self.commit_sha[:12]
        out: List[Dict[str, str]] = []
        for old, new in self.moved:
            if old in self.untracked:
                out.append({"action": ACTION_ARCHIVE, "rel": old,
                            "outcome": _p.ARCHIVE_UNCOMMITTED, "detail": f"-> {new}"})
            else:
                out.append({"action": ACTION_ARCHIVE, "rel": old,
                            "outcome": _p.ARCHIVE_DONE,
                            "detail": f"-> {new}, commit {sha}"})
        for rel in self.deleted:
            out.append({"action": ACTION_DELETE, "rel": rel,
                        "outcome": _p.ARCHIVE_DONE, "detail": f"commit {sha}"})
        for rel, why in self.rolled_back:
            out.append({"action": actions.get(rel, ""), "rel": rel,
                        "outcome": _p.ARCHIVE_ROLLED_BACK, "detail": why})
        for rel, why in self.left_staged:
            out.append({"action": actions.get(rel, ""), "rel": rel,
                        "outcome": _p.ARCHIVE_LEFT_STAGED, "detail": why})
        for rel, why in self.refused:
            out.append({"action": actions.get(rel, ""), "rel": rel,
                        "outcome": _p.ARCHIVE_REFUSED, "detail": why})
        return out


def parse_directives(text: str) -> List[Directive]:
    """The ARCHIVE / DELETE lines of the reviewer's final answer, in order,
    de-duplicated by path (the first request for a path wins)."""
    seen = set()
    out: List[Directive] = []
    for m in _DIRECTIVE_RE.finditer(text or ""):
        rel = _norm(m.group(2))
        if not rel or rel in seen:
            continue
        seen.add(rel)
        out.append(Directive(m.group(1), rel, m.group(3).strip()))
    return out


def _norm(raw: str) -> str:
    rel = raw.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def is_monitored(rel: str, root: Optional[Path] = None) -> bool:
    """``knowledge/**/*.md`` or a file the Development collection indexes
    (with ``root``, under the project's persisted docs folder —
    :func:`vco_lib.dev_doc_index.effective_env`)."""
    if rel.startswith("knowledge/"):
        return rel.lower().endswith(".md")
    from vco_lib.dev_doc_index import classify_rel, effective_env

    env = effective_env(root) if root is not None else None
    return classify_rel(rel, env) is not None


def _git(root: Path, *args: str):
    import subprocess

    return subprocess.run(["git", *args], cwd=root, capture_output=True,
                          stdin=subprocess.DEVNULL)


def _is_tracked(root: Path, rel: str) -> bool:
    return _git(root, "ls-files", "--error-unmatch", "--", rel).returncode == 0


def _inside(root: Path, rel: str) -> Optional[str]:
    """Why ``rel`` is not a plain regular file inside ``root`` (``None`` = it is)."""
    if not rel or os.path.isabs(rel) or rel == ".." or rel.startswith("../") \
            or "/../" in f"/{rel}/":
        return "not a project-relative path"
    path = root / rel
    if path.is_symlink():
        return "a symlink"
    if not path.is_file():
        return "no such file"
    try:
        path.resolve().relative_to(root.resolve())
        if path.resolve() != (root.resolve() / rel):
            return "reached through a symlinked folder"
    except (OSError, ValueError):
        return "outside the project"
    return None


def _locked(root: Path, rel: str) -> Optional[str]:
    if not rel.startswith("knowledge/"):
        return None
    from vco_lib.kg_reviewer_guard import text_lock_reason

    try:
        text = (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "unreadable"
    return text_lock_reason(text)


def _refusal(root: Path, rel: str, *, dirty_before, run_started: float) -> Optional[str]:
    """Why a request for ``rel`` must not be carried out (``None`` = go)."""
    why = _inside(root, rel)
    if why:
        return why
    if not is_monitored(rel, root):
        return "not in a monitored folder (knowledge/, docs/, documents/, .claude/context/)"
    if is_archived_path(rel)[0]:
        return "already archived"
    path = root / rel
    if rel.lower().endswith(".md"):
        try:
            if is_archived_content(rel, path.read_text(encoding="utf-8", errors="replace"))[0]:
                return "already archived (status)"
        except OSError:
            return "unreadable"
    try:
        if path.stat().st_mtime >= run_started:
            return "changed after the review started (someone is working on it)"
    except OSError:
        return "unreadable"
    if rel in dirty_before and _is_tracked(root, rel):
        return "the user has uncommitted changes on it"
    locked = _locked(root, rel)
    if locked:
        return f"locked node ({locked})"
    return None


def _move(root: Path, rel: str, dest_rel: str, tracked: bool) -> None:
    (root / dest_rel).parent.mkdir(parents=True, exist_ok=True)
    if tracked:
        proc = _git(root, "mv", "--", rel, dest_rel)
        if proc.returncode != 0:
            raise OSError(proc.stderr.decode(errors="replace").strip() or "git mv failed")
    else:
        # A move, not a write: the destination was checked absent, and
        # Path.rename refuses an existing one on Windows (never overwrites).
        (root / rel).rename(root / dest_rel)


def execute(root: Path, directives: List[Directive], *, dirty_before,
            run_started: float, log: Log,
            backup: Optional[Callable[[Path], "Tuple[bool, Optional[Path]]"]] = None,
            commit_block: Optional[Callable[[List[str]], Optional[str]]] = None,
            ) -> ArchiveOutcome:
    """Carry out every request that passes the checks (module docstring).
    ``dirty_before`` is the guard snapshot's map of the paths the user had
    changes on at the start; ``backup`` is the guard's copy-aside
    (``_Backups(root).save``), the default.

    ``commit_block`` answers "may the reviewer commit these paths now?"
    (the guard's :func:`commit_block_reason`; ``None`` = yes). It is asked
    BEFORE anything tracked is touched: when the commit would be blocked,
    no tracked file is moved or removed (each such request is refused with
    the block's reason), so nothing is ever left staged in the user's
    index. Untracked files need no commit and go ahead."""
    if backup is None:
        from vco_lib.kg_reviewer_guard import _Backups

        backup = _Backups(root).save
    out = ArchiveOutcome()
    planned: List[Tuple[Directive, str, bool]] = []
    for d in directives:
        dest = (Path(d.rel).parent / "archive" / Path(d.rel).name).as_posix()
        why = _refusal(root, d.rel, dirty_before=dirty_before, run_started=run_started)
        if why is None and d.action == ACTION_DELETE:
            why = _delete_refusal(root, d)
        if why is None and d.action == ACTION_ARCHIVE:
            if (root / dest).exists() or (root / dest).is_symlink():
                why = f"{dest} already exists"
        tracked = why is None and _is_tracked(root, d.rel)
        if why is None and d.action == ACTION_DELETE and not tracked:
            why = ("not tracked by git, so a deletion would leave no trail - "
                   "archive it instead")
        if why is not None:
            out.refused.append((d.rel, why))
            log(f"archive request refused: {d.action} {d.rel} - {why}")
            continue
        planned.append((d, dest, tracked))
    tracked_paths: List[str] = []
    for d, dest, tracked in planned:
        if tracked:
            tracked_paths += [d.rel] + ([dest] if d.action == ACTION_ARCHIVE else [])
    block = commit_block(tracked_paths) if (tracked_paths and commit_block) else None
    for d, dest, tracked in planned:
        if tracked and block:
            why = f"not carried out: the reviewer cannot commit now ({block})"
            out.refused.append((d.rel, why))
            log(f"archive request refused: {d.action} {d.rel} - {why}")
            continue
        try:
            if d.action == ACTION_ARCHIVE:
                _move(root, d.rel, dest, tracked)
                out.moved.append((d.rel, dest))
                if tracked:
                    out.staged += [d.rel, dest]
                else:
                    out.untracked.append(d.rel)
                log(f"archived {d.rel} -> {dest} (superseded by {d.because})")
            else:
                raw = (root / d.rel).read_bytes()
                ok, where = backup(root / d.rel)
                if not ok:
                    raise OSError("its bytes could not be backed up")
                proc = _git(root, "rm", "-q", "--", d.rel)
                if proc.returncode != 0:
                    raise OSError(proc.stderr.decode(errors="replace").strip())
                out.staged.append(d.rel)
                out.deleted_bytes[d.rel] = raw
                out.deleted.append(d.rel)
                log(f"deleted {d.rel} (successor {d.because}; backup {where})")
        except OSError as exc:
            out.refused.append((d.rel, str(exc)))
            log(f"archive request failed: {d.action} {d.rel} - {exc}")
    return out


def _roll_back(root: Path, outcome: ArchiveOutcome, why: str, log: Log) -> None:
    """Undo every TRACKED move / deletion of ``outcome`` (its commit did not
    happen: ``why``), so nothing the reviewer did is left staged in the
    user's index. Each undone request moves from ``moved`` / ``deleted`` to
    ``rolled_back``; one whose undo fails too (an ``index.lock`` blocks
    both) moves to ``left_staged`` — named to the session, never silent."""
    for old, new in list(outcome.moved):
        if old in outcome.untracked:
            continue
        outcome.moved.remove((old, new))
        proc = _git(root, "mv", "--", new, old)
        if proc.returncode == 0:
            outcome.rolled_back.append((old, f"moved back: {why}"))
        else:
            err = proc.stderr.decode(errors="replace").strip()
            log(f"archive roll-back failed for {new} -> {old}: {err}")
            outcome.left_staged.append((old, f"-> {new}; {why}; roll-back: {err}"))
    for rel in list(outcome.deleted):
        outcome.deleted.remove(rel)
        raw = outcome.deleted_bytes.get(rel)
        proc = _git(root, "reset", "-q", "--", rel)  # path-limited: unstage it
        if proc.returncode == 0 and raw is not None:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(raw)
            outcome.rolled_back.append((rel, f"restored: {why}"))
        else:
            err = proc.stderr.decode(errors="replace").strip()
            log(f"archive roll-back failed for {rel}: {err} (its backup is "
                f"under .claude/backups/kg-reviewer/)")
            outcome.left_staged.append(
                (rel, f"deletion; {why}; roll-back: {err}; backup under "
                      f".claude/backups/kg-reviewer/"))
    outcome.staged = []


def _delete_refusal(root: Path, d: Directive) -> Optional[str]:
    if not (d.rel.startswith("knowledge/") and d.rel.lower().endswith(".md")):
        return "DELETE is for knowledge/ nodes only (archive anything else)"
    succ = _norm(d.because)
    if not (succ.startswith("knowledge/") and succ.lower().endswith(".md")):
        return "no successor node named (knowledge/<path>.md)"
    if succ == d.rel:
        return "the successor is the node itself"
    if _inside(root, succ) is not None:
        return f"the successor {succ} does not exist"
    if is_archived_path(succ)[0]:
        return f"the successor {succ} is archived"
    return None


def commit(root: Path, outcome: ArchiveOutcome, *, block: Optional[str],
           short: str, subject: str, model: str, log: Log) -> Optional[str]:
    """Commit the staged moves/deletions as one reviewer commit; ``block`` is
    the guard's :func:`commit_block_reason` verdict for those paths,
    re-checked after the moves. A blocked or failed commit ROLLS BACK every
    tracked move and deletion (:func:`_roll_back`): nothing the reviewer
    did is ever left staged in the user's index, where the user's next
    commit would carry it under their own message."""
    if not outcome.staged:
        return None
    if block:
        log(f"archive commit skipped: {block}; rolling back: "
            f"{', '.join(outcome.staged)}")
        _roll_back(root, outcome, f"the commit was blocked ({block})", log)
        return None
    from vco_lib.kg_reviewer_guard import commit_subject

    lines = [f"- archived {old} -> {new}" for old, new in outcome.moved]
    lines += [f"- deleted {rel}" for rel in outcome.deleted]
    message = (f"{commit_subject(short, 'archive ' + subject)}\n\n"
               f"Superseded documents archived by the post-commit KG reviewer "
               f"({model}) for {short}:\n" + "\n".join(lines) + "\n")
    proc = _git(root, "commit", "--only", "-q", "-m", message, "--", *outcome.staged)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode(errors="replace").strip()
        log("archive commit failed, rolling back: " + err)
        _roll_back(root, outcome, "the commit failed"
                   + (f" ({err.splitlines()[0][:160]})" if err else ""), log)
        return None
    sha = _git(root, "rev-parse", "HEAD").stdout.decode().strip()
    outcome.commit_sha = sha
    log(f"committed archive {sha[:12]}: {', '.join(outcome.staged)}")
    return sha


__all__ = ["ACTION_ARCHIVE", "ACTION_DELETE", "ArchiveOutcome", "Directive",
           "commit", "execute", "is_monitored", "parse_directives"]
