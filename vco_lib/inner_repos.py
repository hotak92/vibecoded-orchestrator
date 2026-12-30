# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Git repositories that live INSIDE a project folder.

Two questions, one home:

* :func:`why_not_own_repo` - is this toplevel a repository of its own, whose
  git data is its own ``.git`` folder? A submodule, a linked worktree and a
  ``.git`` that points elsewhere are not: ``vco_lib.lane_reservation`` accepts
  an inner repository only when they are not.
* :func:`launch_notice` - what ``worktree-guard`` says when an isolated agent
  is launched WITHOUT a reservation in a project that holds such repositories:
  its worktree carries the project's own repository only, so their code is not
  in it. The text goes to the agent (the guard's notice file) and to the
  coordinator (:func:`vco_lib.agent_alerts.append_alert`).

The walk stays out of what the code graph leaves out (dependency, build and VCO
runtime folders, the project's ``.vcoignore``): a repository vendored there is
nobody's lane. Its answer is kept in the project (:data:`CACHE_REL`), so an
agent launch only looks whether a folder changed.
The launcher has its own walk (``find_nested_git_repos`` in
worktree_repo_mode.rs) for another question, "which folders must the local
repository's .gitignore name", which must skip nothing.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from vco_lib.git_meta import run_git

__all__ = ["why_not_own_repo", "find_inner_repos", "launch_notice"]

#: Folder levels searched below the project. MUST MATCH
#: ``MAX_NESTED_SCAN_DEPTH`` in worktree_repo_mode.rs
#: (tests/test_v02113_inner_repo_lanes.py compares the two).
MAX_DEPTH = 6
#: The walk stops after this long and answers with what it found: an agent
#: launch waits for it.
WALK_BUDGET_S = 20.0
#: Commands spelled out in a notice; further repositories are named only.
_MAX_COMMANDS = 5
_MAX_NAMED = 20
#: The last walk: the repositories, and the folders it read with the signature
#: of ``vco_lib.codegraph_parsers`` (their mtimes and the ignore rules). A
#: repository cloned, moved or removed changes the mtime of a folder in it.
CACHE_REL = (".claude", "state", "inner-repos.json")
#: A walk that ran out of time, or read more folders than are worth checking
#: one by one, is reused this long.
_UNCHECKED_CACHE_S = 3600.0


def why_not_own_repo(top: "str | Path") -> Optional[str]:
    """``None`` when ``<top>/.git`` is a real folder of ``top`` itself, else
    what it is instead."""
    dot_git = Path(top) / ".git"
    try:
        if dot_git.is_dir():
            here = os.path.realpath(top)
            if os.path.normcase(os.path.realpath(dot_git)) == os.path.normcase(
                    os.path.join(here, ".git")):
                return None
            return f"its .git is a link to {os.path.realpath(dot_git)}"
        text = dot_git.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"its .git cannot be read ({exc})"
    target = text.partition("gitdir:")[2].strip().replace("\\", "/")
    if "/worktrees/" in target:
        return "it is a linked worktree of another checkout"
    if "/modules/" in target:
        return ("it is a git submodule: launch an isolated agent of the repository that holds it and "
                "let it run `git submodule update --init` in its worktree")
    return f"its git data lives elsewhere ({target or 'unreadable .git file'})"


def _walk(root: Path, deadline: float) -> "Tuple[List[Path], List[Tuple[str, int]], bool]":
    """``(repositories, [(folder read, its mtime)], finished in time)``."""
    from vco_lib.codegraph_ignore_file import rules_for
    from vco_lib.codegraph_row_classify import ignore_dirs
    from vco_lib.codegraph_source_filter import exclusion_reason

    defaults, rules = ignore_dirs(index_dot_claude=False), rules_for(root)
    found: List[Path] = []
    read: List[Tuple[str, int]] = []
    level = [root]
    for _depth in range(MAX_DEPTH):
        below: List[Path] = []
        for folder in level:
            if time.monotonic() > deadline:
                return found, read, False
            try:
                read.append((folder.relative_to(root).as_posix(), os.stat(folder).st_mtime_ns))
                with os.scandir(folder) as it:
                    names = sorted(e.name for e in it if e.is_dir(follow_symlinks=False))
            except OSError:
                continue
            for name in names:
                child = folder / name
                parts = child.relative_to(root).parts
                left_out = exclusion_reason(parts, defaults, rules) is not None
                if left_out and not rules.may_hold_brought_back(parts):
                    continue
                if not left_out and os.path.lexists(child / ".git"):
                    found.append(child)
                else:
                    below.append(child)
        level = below
    for folder in level:  # not read, but a repository may be made of them
        try:
            read.append((folder.relative_to(root).as_posix(), os.stat(folder).st_mtime_ns))
        except OSError:
            continue
    return found, read, True


def _repositories(root: Path, budget_s: float) -> "List[Path]":
    """Every folder with a ``.git`` the walk finds, from the last answer while
    it holds."""
    from vco_lib import codegraph_parsers as parsers
    from vco_lib.atomic import atomic_write_json

    cache = root.joinpath(*CACHE_REL)
    try:
        last = json.loads(cache.read_text(encoding="utf-8"))
        repos = [root / rel for rel in last["repos"]]
        if parsers.cached_signature_matches(root, last) or (
                not last.get("signature") and 0 <= time.time() - last["at"] < _UNCHECKED_CACHE_S):
            return [repo for repo in repos if os.path.lexists(repo / ".git")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # none yet, or damaged: walk
    started = time.time_ns()
    found, read, finished = _walk(root, time.monotonic() + budget_s)
    entry = {"at": time.time(), "repos": [r.relative_to(root).as_posix() for r in found]}
    if finished and len(read) <= parsers.MAX_CACHED_DIRS:
        if parsers.settled(read, started):
            entry.update(dirs=[rel for rel, _ in read], signature=parsers.dirs_signature(root, read))
        else:
            entry["at"] = 0.0  # a folder changed just now: walk again next time
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(cache, entry, indent=None, fsync=False)
    except OSError as exc:
        print(f"inner-repos: the answer could not be kept ({exc})", file=sys.stderr)
    return found


def find_inner_repos(root: "str | Path", *, budget_s: float = WALK_BUDGET_S) -> "List[Path]":
    """The repositories inside ``root`` that a lane can be reserved in: their
    own ``.git`` folder and at least one commit. Shallowest first."""
    out: List[Path] = []
    for repo in _repositories(Path(root), budget_s):
        if why_not_own_repo(repo) is None and run_git(
                repo, ["rev-parse", "--verify", "-q", "HEAD^{commit}"])[0] == 0:
            out.append(repo)
    return out


def _quoted(value: "str | Path") -> str:
    """Quoted for Bash and PowerShell alike (double quotes, forward slashes),
    only when the path needs it: a quoted first word is a string in
    PowerShell, not a command."""
    text = Path(value).as_posix()
    return f'"{text}"' if any(not (c.isalnum() or c in "/:._-+") for c in text) else text


def launch_notice(project: "str | Path") -> str:
    """The text for an unreserved isolated launch, or ``""``."""
    root = Path(project)
    repos = find_inner_repos(root)
    if not repos:
        return ""
    names = [r.relative_to(root).as_posix() for r in repos]
    shown = ", ".join(names[:_MAX_NAMED])
    if len(names) > _MAX_NAMED:
        shown += f" and {len(names) - _MAX_NAMED} more"
    commands = "\n".join(
        f"  {_quoted(sys.executable)} -m vco_lib.lane_reservation reserve --project "
        f"{_quoted(root)} --repo {_quoted(r)} --base HEAD --branch lane/CHOOSE-A-NAME"
        for r in repos[:_MAX_COMMANDS])
    return (
        "VCO worktree-guard: this project holds git repositories of its own that an isolated agent's "
        f"worktree does NOT contain: {shown}. A worktree launched without a lane reservation covers only the "
        "project's own repository. If the task is in one of them, the agent stops before editing and says so in "
        "its report; the coordinator reserves a worktree in that repository, then launches ONE isolated agent "
        f"with the printed id in its brief:\n{commands}\n"
        "If the task is in the project's own repository, ignore this."
    )


def _main(argv: "Optional[Sequence[str]]" = None) -> int:
    ap = argparse.ArgumentParser(
        prog="vco_lib.inner_repos",
        description="(worktree-guard) print the notice for an unreserved isolated launch and file it for the parent.")
    ap.add_argument("--project", required=True)
    ap.add_argument("--name", required=True, help="the WorktreeCreate identifier (agent-<id>)")
    ap.add_argument("--session", default="", help="the launching session")
    args = ap.parse_args(argv)
    from vco_lib.agent_alerts import append_alert
    from vco_lib.lane_reservation import SUBAGENT_NAME_PREFIX

    if not args.name.startswith(SUBAGENT_NAME_PREFIX):
        return 0
    text = launch_notice(args.project)
    if not text:
        return 0
    if append_alert(args.project, args.session, args.name[len(SUBAGENT_NAME_PREFIX):], "",
                    "inner_repos_not_in_worktree", text) is None:
        print("inner-repos: the notice for the parent could not be filed", file=sys.stderr)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
