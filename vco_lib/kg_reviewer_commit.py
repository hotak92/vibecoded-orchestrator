# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which commit did this tool call make, and in which repository?

The post-commit hook used to read HEAD of the PROJECT folder. In a project
whose code lives in repositories of their own inside that folder, that HEAD
never moves (or does not exist), so their commits were never reviewed. This
module finds the commit that was made; ``kg_reviewer_backend.py commits`` is
its command line, called by both ``post-git-commit-kg-sync`` siblings.

Evidence, strongest first:

1. the ``[branch hash] subject`` line git printed, looked up in the
   directories the command names (:func:`vco_lib.git_commit_gate.
   command_commit_dirs`: its ``cd`` and ``git -C``), then the session's
   directory, then the project folder. It counts only where the hash is part
   of HEAD's history;
2. nothing printed (``git commit -q``): HEAD of the directory the command
   names. When the text does not say which (``cd "$D"``), HEAD of the
   session's directory, only if it was committed in the last
   :data:`QUIET_MAX_AGE_S` seconds.

Covered: the project's own repository and every repository inside the project
folder (not under ``.claude/``: that is VCO's own runtime and scratch). A
commit in a linked worktree is not reviewed on its own, it arrives with its
merge: such a commit makes this look at HEAD of the worktree's MAIN checkout,
which is reviewed when it moved since the last review there.

The debounce is one small file per repository in ``.claude/logs/``:
``.last_reviewed_commit`` for the project's own (as before), and
``.last_reviewed_commit.<digest of its path>`` for an inner one.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from vco_lib import kg_reviewer_queue as _queue
from vco_lib.git_commit_gate import command_commit_dirs
from vco_lib.git_meta import linked_worktree_main, run_git
from vco_lib.paths import msys_drive_path_to_windows
from vco_lib.powershell_command import BASH_TOOL

__all__ = ["RepoCommit", "Resolution", "resolve", "take", "debounce_path",
           "QUIET_MAX_AGE_S"]

Log = Callable[[str], None]

#: How old HEAD may be to count as "the commit just made" when git printed
#: nothing AND the command does not say where it ran.
QUIET_MAX_AGE_S = 900
#: These calls run in the background; a slow disk must not lose a commit.
_GIT_TIMEOUT_S = 60
#: ``[main 1a2b3c4] subject`` / ``[main (root-commit) 1a2b3c4]`` /
#: ``[detached HEAD 1a2b3c4]`` — any language: the hash ends the bracket.
_PRINTED_RE = re.compile(r"^\[[^\]\n]* ([0-9a-f]{4,64})\] ", re.MULTILINE)


@dataclass(frozen=True)
class RepoCommit:
    #: the repository, project-relative ("" = the project's own).
    repo: str
    sha: str
    short: str
    subject: str


@dataclass
class Resolution:
    #: the commits made, per repository, oldest first.
    commits: "Dict[str, List[str]]"
    #: repositories outside the project a commit was made in.
    outside: "List[str]"


@dataclass(frozen=True)
class _Checkout:
    top: Path
    #: the repository, project-relative; ``None`` = not the project's.
    repo: Optional[str]
    #: this IS the checkout the reviewer covers (not a linked worktree of it).
    own: bool = True


def _git(folder: Path, *args: str) -> Optional[str]:
    rc, out, _err = run_git(folder, list(args), timeout=_GIT_TIMEOUT_S)
    return out if rc == 0 else None


def _toplevel(folder: Path) -> Optional[Path]:
    out = _git(folder, "rev-parse", "--show-toplevel")
    return Path(out).resolve() if out else None


def _repo_name(root: Path, project_top: Optional[Path], top: Path) -> Optional[str]:
    if top == project_top:
        return ""
    try:
        rel = top.relative_to(root)
    except ValueError:
        return None
    if not rel.parts or rel.parts[0] in (".claude", ".git"):
        return None
    return rel.as_posix()


def _checkout(folder: Path, root: Path, project_top: Optional[Path]
              ) -> Optional[_Checkout]:
    top = _toplevel(folder)
    if top is None:
        return None
    if top != project_top:
        main = linked_worktree_main(top)
        if main is not None:
            return _Checkout(top, _repo_name(root, project_top, main), own=False)
    return _Checkout(top, _repo_name(root, project_top, top))


def _main_folder(root: Path, repo: str) -> Path:
    return root / repo if repo else root


def _response_text(response: object) -> str:
    if isinstance(response, dict):
        return "\n".join(str(response.get(k) or "") for k in ("stdout", "stderr"))
    return response if isinstance(response, str) else ""


def _named_folders(where: str, bases: "List[Path]") -> "List[Path]":
    """A directory from the command text, per possible shell start."""
    if os.name == "nt":
        where = msys_drive_path_to_windows(where) or where
    return [p for p in dict.fromkeys(base / where for base in bases) if p.is_dir()]


def resolve(project_root: "str | Path", command: str, *,
            tool: str = BASH_TOOL, cwd: str = "", response: object = None,
            now: Optional[float] = None) -> Resolution:
    """The commits ``command`` made (module docstring)."""
    root = Path(project_root).resolve()
    project_top = _toplevel(root)
    bases = [p for p in dict.fromkeys([Path(cwd) if cwd else root, root])
             if p.is_dir()]
    named = [None if where is None else _named_folders(where, bases)
             for where in command_commit_dirs(command, tool)]
    out = Resolution(commits={}, outside=[])
    seen: "Dict[Path, Optional[_Checkout]]" = {}

    def checkout(folder: Path) -> Optional[_Checkout]:
        if folder not in seen:
            seen[folder] = _checkout(folder, root, project_top)
        return seen[folder]

    def add(where: _Checkout, sha: Optional[str]) -> None:
        """``sha``, or HEAD of the repository's main checkout."""
        if where.repo is None:
            if str(where.top) not in out.outside:
                out.outside.append(str(where.top))
            return
        sha = sha or _git(_main_folder(root, where.repo), "rev-parse",
                          "--verify", "--quiet", "HEAD^{commit}")
        if sha:
            shas = out.commits.setdefault(where.repo, [])
            if sha not in shas:
                shas.append(sha)

    printed = list(dict.fromkeys(_PRINTED_RE.findall(_response_text(response))))
    places: "List[_Checkout]" = []
    for folder in [f for fs in named if fs for f in fs] + bases:
        found = checkout(folder)
        if found is not None and found not in places:
            places.append(found)
    matched = False
    for short in printed:
        elsewhere: Optional[_Checkout] = None
        for place in places:
            sha = _git(place.top, "rev-parse", "--verify", "--quiet",
                       f"{short}^{{commit}}")
            if not sha:
                continue
            if _git(place.top, "merge-base", "--is-ancestor", sha, "HEAD") is None:
                # A worktree shares its repository's objects: the commit
                # exists here, but was made on another checkout.
                elsewhere = elsewhere or place
                continue
            add(place, sha if place.own else None)
            break
        else:
            if elsewhere is None:
                continue
            add(elsewhere, None)
        matched = True
    if matched:
        return out
    for folders in named:
        if folders is not None:
            places = [c for c in map(checkout, folders) if c is not None]
            if places:
                add(places[0], None)
            continue
        if printed:
            continue  # git named a commit that is in none of these places
        here = checkout(bases[0]) if bases else None
        when = _git(here.top, "log", "-1", "--format=%ct", "HEAD") if here else None
        if here is not None and when and when.isdigit() and abs(
                (time.time() if now is None else now) - int(when)) <= QUIET_MAX_AGE_S:
            add(here, None)
    return out


def debounce_path(project_root: "str | Path", repo: str) -> Path:
    name = ".last_reviewed_commit"
    if repo:
        name += "." + hashlib.sha256(repo.encode("utf-8")).hexdigest()[:16]
    return Path(project_root) / ".claude" / "logs" / name


def _last_reviewed(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return ""


def _describe(root: Path, repo: str, sha: str) -> RepoCommit:
    folder = _main_folder(root, repo)
    return RepoCommit(
        repo, sha, _git(folder, "rev-parse", "--short", sha) or sha[:12],
        _git(folder, "log", "-1", "--format=%s", sha) or "")


def take(project_root: "str | Path", payload: str, *, cwd: str = "",
         log: Log) -> Optional[RepoCommit]:
    """The commit the caller must review now, or ``None``.

    ``payload`` is the hook's stdin. A command that made several commits
    hands back the last one and queues the others, so one run covers them
    all. The debounce is recorded here. A commit that is not reviewed says
    why in one log line (a repeated one stays silent, as before)."""
    root = Path(project_root).resolve()
    try:
        data = json.loads(payload)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        log("commit not reviewed: the hook payload is not readable JSON")
        return None
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else ""
    try:
        found = resolve(root, str(command or ""),
                        tool=str(data.get("tool_name") or BASH_TOOL),
                        cwd=str(data.get("cwd") or cwd or ""),
                        response=data.get("tool_response"))
    except OSError as exc:
        log(f"commit not reviewed: its repository could not be read ({exc})")
        return None
    if not found.commits:
        log("commit not reviewed: made in "
            + ", ".join(found.outside) + ", outside this project"
            if found.outside else
            "commit not reviewed: the repository it was made in could not be "
            "determined from the command and its output")
        return None
    due: "List[Tuple[str, str]]" = []
    for repo, shas in found.commits.items():
        path = debounce_path(root, repo)
        last = _last_reviewed(path)
        if len(last) >= 4 and shas[-1].startswith(last):
            continue
        due += [(repo, sha) for sha in shas]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(shas[-1] + "\n", encoding="utf-8")
        except OSError as exc:
            log(f"{path} not written ({exc}) - this commit may be reviewed twice")
    if not due:
        return None
    for repo, sha in due[:-1]:
        _queue.enqueue(root, sha, log=log, repo=repo)
    return _describe(root, *due[-1])
