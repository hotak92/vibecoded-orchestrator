# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The first commit of the local-only git repository VCO created.

The launcher runs ``git init`` for a project folder that has no repository
(``worktree_repo_mode.rs``: mode ``local_init``). Until 2026-12 it stayed
empty until the user committed something, which in many projects never
happened: the knowledge notes had no history, and the KG commit reviewer had
nowhere to commit. VCO now makes ONE first commit, holding only
``knowledge/**/*.md`` and the ``.gitignore`` it wrote; what else is tracked
stays the user's decision.

Runs at the end of every bundle install/update (so a repository created
earlier gets it too), and when the user creates the repository from the
launcher's project page. It acts only when ALL of these hold, and otherwise
changes nothing:

* the launcher recorded ``local_init`` for this folder, the folder is the
  repository's own top level, and ``.gitignore`` carries VCO's guard block;
* the repository has no commit on any branch, no remote, an empty index and
  no git operation in progress.

The commit is built through a throwaway index and becomes HEAD only if HEAD
is still unborn at that instant (``git update-ref`` with "must not exist"), so
a commit or a staged file of the user is never overwritten. The repository's
index gets the files BEFORE that instant: a run killed in between leaves them
staged as new, never as deleted, and the next run takes them out of the index
(:data:`_RUN_MARKER` holds exactly what it staged) and starts over. No git hook runs
and nothing is signed. The user's identity is used; when none is configured,
one is passed for this commit only (never written to a config).

Isolated agents: ``worktree-guard`` keeps starting from a snapshot of the
working tree while HEAD holds only these notes, so an agent's worktree still
has the project's code.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from vco_lib.local_repo_pending import recorded_mode

__all__ = ["make_first_commit", "run_into_result", "GUARD_MARKER",
           "COMMIT_SUBJECT"]

Log = Callable[[str], None]

#: MUST MATCH ``MARKER_PREFIX`` in worktree_repo_mode.rs
#: (``append_local_repo_gitignore_guard``) —
#: tests/test_v02113_local_repo_first_commit.py compares the two.
GUARD_MARKER = "# --- VCO local-only repo guard"
COMMIT_SUBJECT = "VCO: knowledge notes and .gitignore"
_IDENTITY = ("VCO", "vco@vco.invalid")
_IN_PROGRESS = ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                "rebase-merge", "rebase-apply")
#: Exists in ``.git`` from before the index is written until HEAD is. Holds
#: the index entries the run writes (``git ls-files --stage -z``).
_RUN_MARKER = "vco-first-commit-running"
#: Hashing every note of a large project on a slow disk takes a while.
_TIMEOUT_S = 600

#: The states a caller sees.
COMMITTED = "committed"
NOT_APPLICABLE = "not_applicable"
SKIPPED = "skipped"


class _GitFailed(Exception):
    pass


def _run(folder: Path, args: "List[str]", *, stdin: bytes = b"",
         env: "Optional[Dict[str, str]]" = None) -> "Tuple[int, bytes, str]":
    try:
        proc = subprocess.run(["git", "-C", str(folder), *args], input=stdin,
                              capture_output=True, timeout=_TIMEOUT_S,
                              env={**os.environ, **(env or {})}, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _GitFailed(f"git {args[0]}: {exc}") from exc
    return (proc.returncode, proc.stdout,
            proc.stderr.decode("utf-8", errors="replace").strip())


def _ok(folder: Path, args: "List[str]", *, stdin: bytes = b"",
        env: "Optional[Dict[str, str]]" = None) -> bytes:
    rc, out, err = _run(folder, args, stdin=stdin, env=env)
    if rc != 0:
        raise _GitFailed(f"git {args[0]} exited {rc}: {err}")
    return out


def _why_not(folder: Path) -> Optional[str]:
    """What makes the repository not (only) VCO's empty one, or ``None``."""
    if not (folder / ".git").is_dir():
        return "the folder is not the top level of a repository of its own"
    git_dir = Path(os.fsdecode(_ok(folder, ["rev-parse", "--absolute-git-dir"])).strip())
    if git_dir.resolve() != (folder / ".git").resolve():
        return f"its git directory is {git_dir}"
    if _ok(folder, ["for-each-ref", "--count=1"]).strip():
        return "it has commits on another branch"
    if _ok(folder, ["remote"]).strip():
        return "it has a remote"
    if _ok(folder, ["ls-files", "--stage"]).strip():
        return "files are staged in it"
    busy = [n for n in _IN_PROGRESS if (git_dir / n).exists()]
    if busy:
        return f"a git operation is in progress ({busy[0]})"
    try:
        guarded = GUARD_MARKER in (folder / ".gitignore").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        guarded = False
    if not guarded:
        return ".gitignore does not carry VCO's guard block"
    return None


def _clear_killed_run(folder: Path) -> None:
    """Empty the index a killed run of :func:`_commit` filled. Only when it is
    exactly what that run wrote: any difference is the user's staging."""
    marker = folder / ".git" / _RUN_MARKER
    if not marker.is_file():
        return
    written = marker.read_bytes()
    if written and _ok(folder, ["ls-files", "--stage", "-z"]) == written:
        _ok(folder, ["read-tree", "--empty"])
    marker.unlink()


def _files(folder: Path) -> "List[bytes]":
    """``.gitignore`` and every regular, not ignored ``knowledge/**/*.md``."""
    listed = _ok(folder, ["ls-files", "--others", "--exclude-standard", "-z",
                          "--", ":(glob)knowledge/**/*.md"])
    out = [b".gitignore"]
    for raw in listed.split(b"\0"):
        path = folder / os.fsdecode(raw) if raw else None
        if path is not None and path.is_file() and not path.is_symlink():
            out.append(raw)
    return out


def _identity_env(folder: Path) -> "Dict[str, str]":
    """``{}`` when git has a configured identity, else VCO's, as env."""
    if all(_run(folder, ["config", key])[1].strip()
           for key in ("user.name", "user.email")):
        return {}
    name, email = _IDENTITY
    env: Dict[str, str] = {}
    for who in ("AUTHOR", "COMMITTER"):
        if not (os.environ.get(f"GIT_{who}_NAME")
                and os.environ.get(f"GIT_{who}_EMAIL")):
            env[f"GIT_{who}_NAME"], env[f"GIT_{who}_EMAIL"] = name, email
    return env


def _commit(folder: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="vco-first-commit-") as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _ok(folder, ["update-index", "--add", "-z", "--stdin"],
            stdin=b"\0".join(_files(folder)) + b"\0", env=index)
        entries = _ok(folder, ["ls-files", "--stage", "-z"], env=index)
        tree = _ok(folder, ["write-tree"], env=index).decode().strip()
    sha = _ok(folder, ["-c", "commit.gpgsign=false", "commit-tree", tree,
                       "-m", COMMIT_SUBJECT],
              env=_identity_env(folder)).decode().strip()
    marker = folder / ".git" / _RUN_MARKER
    marker.write_bytes(entries)
    # Additive: a file staged meanwhile stays staged.
    _ok(folder, ["update-index", "-z", "--index-info"], stdin=entries)
    try:
        # An empty old value = "HEAD must not exist yet": a commit made
        # meanwhile wins, and this one stays unreachable.
        _ok(folder, ["update-ref", "-m", "commit (initial): " + COMMIT_SUBJECT,
                     "HEAD", sha, ""])
    except _GitFailed:
        _run(folder, ["--literal-pathspecs", "reset", "-q",
                      "--pathspec-from-file=-", "--pathspec-file-nul"],
             stdin=b"\0".join(e.split(b"\t", 1)[1]
                              for e in entries.split(b"\0") if e))
        marker.unlink(missing_ok=True)
        raise
    marker.unlink(missing_ok=True)
    return sha


def make_first_commit(folder: "str | Path", *, log: Optional[Log] = None,
                      db_path: Optional[Path] = None) -> "Tuple[str, str]":
    """``(state, detail)``: :data:`COMMITTED` + sha, :data:`NOT_APPLICABLE`
    (not VCO's repository, or it has its commit), or :data:`SKIPPED` + reason
    (one log line). Never raises."""
    folder = Path(folder).resolve()
    say = log or (lambda _line: None)
    try:
        could_ask, mode = recorded_mode(folder, db_path)
        if could_ask and mode != "local_init":
            return NOT_APPLICABLE, ""
        if not could_ask:
            why: Optional[str] = "the recorded git choice could not be read"
        else:
            if _run(folder, ["rev-parse", "--verify", "--quiet", "HEAD"])[0] == 0:
                # The user committed first: a killed run has nothing left to do.
                (folder / ".git" / _RUN_MARKER).unlink(missing_ok=True)
                return NOT_APPLICABLE, ""
            _clear_killed_run(folder)
            why = _why_not(folder)
        if why is None:
            sha = _commit(folder)
            say(f"first commit of the local git repository: {sha[:12]} "
                f"(knowledge notes and .gitignore only)")
            return COMMITTED, sha
    except (_GitFailed, OSError) as exc:
        why = str(exc)
    say(f"no first commit in the local git repository: {why}")
    return SKIPPED, why


def run_into_result(folder: Path, result: dict) -> None:
    """The bundle install's call: the outcome goes into ``result``
    (``local_repo_first_commit``) and its log line into the run's ``notes``
    (``.claude/logs/bundle-install.log``); it never fails a bundle run."""
    log = result.setdefault("notes", []).append
    try:
        state, detail = make_first_commit(folder, log=log)
    except Exception as exc:  # noqa: BLE001 — best-effort step
        state, detail = SKIPPED, f"{type(exc).__name__}: {exc}"
        log(f"no first commit in the local git repository: {detail}")
    result["local_repo_first_commit"] = {"state": state, "detail": detail}


def _main(argv: "Optional[List[str]]" = None) -> int:
    ap = argparse.ArgumentParser(prog="vco_lib.local_repo_first_commit")
    ap.add_argument("--folder", required=True)
    args = ap.parse_args(argv)
    state, _detail = make_first_commit(
        args.folder, log=lambda line: print(line, file=sys.stderr))
    print(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
