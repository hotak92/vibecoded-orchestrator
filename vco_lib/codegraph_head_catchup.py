# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""HEAD-diff catch-up: the ONE writer of the PRIMARY code-graph root (v0.2.105 #512A; v0.2.107 CG-3).

The code graph of a project reflects the files at HEAD of its MAIN checkout's
current branch (owner rulings 2026-11-17 and 2026-11-19). Since v0.2.107 this
module is the only path by which the main checkout's code reaches the graph:
an Edit/Write queues nothing, an edit in a linked git worktree (a lane) is
never indexed, and both arrive when their commit — or the merge of the lane
branch — moves the main checkout's HEAD. One analyzer run per HEAD move;
coalescing is inherent (ten commits between two runs are one range).
Uncommitted edits in the main checkout are not indexed as such: the commit
that carries them is (the analyzer reads the files of the range from the
working tree at that moment).

(History: v0.2.105 added this catch-up because a field project's graph went
six days and 1,070 commits stale — only Edit-tool edits were ever queued.)

The catch-up closes that gap WITHOUT installing git hooks into user repos:

1. read this project's recorded ``last_analyzed_commit`` (hub ``/config``,
   ``code_graph_last_analyzed_commit``) and the main checkout's HEAD;
2. equal → nothing to do (the leave-alone case), unless the project's
   ``.vcoignore`` is not the one the graph was built with
   (:func:`vco_lib.codegraph_ignore_file.change_pending`): then one incremental
   walk removes the rows of the files it now leaves out and adds the files it
   no longer does. A project without a commit gets a full walk for that, and
   for nothing else;
3. behind, and the recorded commit is an ANCESTOR of HEAD → the files in
   ``git diff --name-only <recorded>..HEAD`` are filtered (code extension, no
   transient ``.claude/state`` scratch, existing files only) and analyzed in
   ONE scoped ``--only-files-from`` run. A FAILED diff
   (timeout, git error) records nothing: failure is distinct from empty;
4. behind by MORE than ``--max-files`` → the same efficient path the analyzer
   already has: one ``--incremental --since-commit <recorded>`` walk (which
   also prunes the entities of deleted/renamed files);
5. the recorded commit is MISSING or is NOT an ancestor (a rewritten history)
   → ONE full (non-incremental) analyzer walk, then record HEAD — the only
   converging shape: an ``--incremental HEAD~1..HEAD`` walk indexed one
   commit, recorded nothing and re-ran every interval forever;
6. the analysis succeeded → record HEAD through the hub route
   ``POST /api/v1/projects/{id}/codegraph/analyzed`` (launcher.db keeps its
   single writer: this module never opens it), presenting the PROJECT-SCOPED
   ``hub.token.<project_id>`` that route requires. A failed run records
   NOTHING, so the next eligible catch-up retries the same diff. A run the
   analyzer SOFT-SKIPPED (no embedding backend → "Code-graph analysis
   skipped", exit 0) counts as FAILED, never as success — the check lives in
   :mod:`vco_lib.codegraph_analyzer_outcome`, one home shared with the resync
   driver and every other ``run_analyzer`` caller.

7. a walk that keeps failing (a full walk past the timeout, a hub that keeps
   refusing the recording) does not restart on every Stop after
   :data:`BACKOFF_AFTER_FAILURES` consecutive failures: the next attempt is
   skipped (``backoff``) until a doubling window elapses. Any recorded outcome
   clears the count.

A project with no ENABLED code-graph binding is skipped entirely (the
``code_graph_bound`` config field): the hub serves a name-derived fallback
prefix even for an unbound project, and the catch-up must never create
collections on an unbound project's behalf.

8. once a day, the path-existence reconciliation
   (:mod:`vco_lib.codegraph_path_reconcile`) removes rows of code deleted
   outside any diffed range — also for a project that is not a git
   repository (whose graph is otherwise updated by a manual re-analysis
   only).

The trigger lives in ``templates/hooks/stop-codegraph-drain.{sh,ps1}``,
registered on Stop and on SessionStart (a pull made outside a session is
picked up when the next one starts); it spawns this module DETACHED at most
once per ``VCO_CODEGRAPH_HEAD_CATCHUP_INTERVAL_SECONDS`` (default 600).

Deliberately NOT covered: a session whose checkout is a linked git WORKTREE
(``worktree_session``, checked first). Worktrees are never indexed, and
stamping the binding from a worktree HEAD would advance it to a commit the
main checkout does not have. The main checkout's own session runs the
catch-up. A worktree is told by its git dir differing from the common dir
(:func:`vco_lib.git_meta.linked_worktree_main`), so a project folder NESTED
inside a larger repository (a monorepo sub-project, a folder under a
home-directory repository) is a main checkout like any other: its HEAD is the
enclosing repository's, its diff is limited to its own folder and relative to
it (``git diff --relative``), and the reconciliation judges its rows against
the project folder (WAVE2-CHECK M-2).

Every decision is one line in
``<project>/.claude/logs/codegraph_head_catchup.log`` (size-capped). Exit
status is always 0.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from vco_lib import codegraph_ignore_file as _ignore_file
from vco_lib import codegraph_root_lock as _root_lock
from vco_lib.codegraph_extras_refresh import (
    AnalyzerResult,
    RunLog,
    run_analyzer,
)
from vco_lib.codegraph_lang.config import CONFIG_FORMATS
from vco_lib.codegraph_source_filter import CODE_EXT_TO_LANG
from vco_lib.git_meta import git_head_sha, linked_worktree_main, run_git
from vco_lib.paths import looks_like_orchestrator_root

#: Above this many changed files one scoped analyzer run is the wrong shape —
#: hand the diff to the analyzer's own ``--incremental --since-commit`` walk
#: instead of a per-turn batch (an argv + list file of thousands of paths).
DEFAULT_MAX_DIFF_FILES = 2000
#: Hard ceiling on one analyzer run — the same 30 min the extras refresh uses.
DEFAULT_TIMEOUT_SECONDS = 1800
#: Wall-clock ceiling for the ONE ``git diff --name-only`` call. The module's
#: other git calls are plumbing and keep ``git_meta``'s 5 s default, but a
#: diff over a thousand-commit range on a slow disk or Windows can outgrow
#: it; this module runs detached, so a generous ceiling costs no turn time.
DIFF_TIMEOUT_SECONDS = 60
LOG_NAME = "codegraph_head_catchup.log"

#: v0.2.105 fix round (review LOW): the Stop hook spawns this module at most
#: once per interval (600 s), and a walk that CANNOT converge — a full walk
#: past ``DEFAULT_TIMEOUT_SECONDS`` on a huge tree, or a recording the hub keeps
#: refusing — used to restart on every Stop forever, each one holding the
#: project's walk claim (a GUI build then reads "already running"). After this
#: many CONSECUTIVE failed runs the module backs off: the next attempt is
#: skipped (``"backoff"``) until the window elapses, which doubles per
#: additional failure up to :data:`BACKOFF_MAX_SECONDS`. Any recorded outcome
#: resets the count, so a healthy project never sees the gate.
BACKOFF_AFTER_FAILURES = 3
#: First backoff window once :data:`BACKOFF_AFTER_FAILURES` is reached.
BACKOFF_BASE_SECONDS = 3600
#: Ceiling of the doubling window.
BACKOFF_MAX_SECONDS = 6 * 3600


def is_indexed_path(path: str) -> bool:
    """Does the analyzer index files with this extension? Its own table
    (code + config files): a second list here once missed ``.ps1``, ``.psm1``
    and ``.svelte``, and a commit of only those was recorded as indexed. The
    analyzer applies its own name and ignore rules on top."""
    ext = Path(path).suffix.lower()
    return ext in CODE_EXT_TO_LANG or ext in CONFIG_FORMATS



# ── Share the extras' interpreter + analyzer runner ──────────────────────
# ``run_analyzer`` / ``AnalyzerResult`` / ``RunLog`` are imported from
# ``vco_lib.codegraph_extras_refresh``: one home for "run the analyzer, parse
# its final report, decide ok/failed" and for the size-capped decision log.


def path_key(path: str) -> str:
    """The per-checkout lock key (:mod:`vco_lib.codegraph_root_lock`). Callers
    pass :func:`checkout_lock_root` (the project folder's realpath), so every
    writer over the same project serialises however the session spelled the
    root."""
    return _root_lock.path_key(path)


# ── Git plumbing (one home: vco_lib.git_meta) ─────────────────────────────


def git_head(root: str) -> Optional[str]:
    """FULL SHA of ``root``'s HEAD, or None (not a repo / no commits / git
    missing). A project folder nested inside a larger repository (no ``.git``
    of its own) has the enclosing repository's HEAD (M-2)."""
    return git_head_sha(Path(root), require_dot_git=False)


def is_ancestor(root: str, ancestor: str, descendant: str) -> bool:
    """True iff ``ancestor`` is reachable from ``descendant``.

    ``rc is None`` (git not runnable) and any non-zero exit — including the
    ``128`` git returns for an UNKNOWN object — are both "not provably an
    ancestor": the caller then takes the conservative
    ``--incremental`` fallback, never a destructive action.
    """
    rc, _out, _err = run_git(
        Path(root), ["merge-base", "--is-ancestor", ancestor, descendant]
    )
    return rc == 0


def diff_paths(root: str, old: str, new: str) -> Optional[list[str]]:
    """``git diff --name-only --relative -z <old>..<new>`` → paths relative to
    ``root``.

    ``--relative`` (run from ``root``) limits the diff to ``root``'s subtree
    and prints the paths relative to it: for a project nested inside a larger
    repository the toplevel-relative paths would name the wrong files (M-2);
    at the toplevel it changes nothing.
    NUL-separated (``-z``) so a path holding a space or a quote survives
    verbatim. ``None`` on any git failure (non-zero exit, timeout, git not
    runnable) — FAILURE is distinct from an empty diff: an empty list means
    "nothing changed", while ``None`` means "cannot see the range", and the
    caller must record nothing rather than advance the baseline over a diff
    it could not read (review M2: a timed-out 1,070-commit diff used to read
    as "no changes" and silently stamped HEAD).
    """
    rc, out, _err = run_git(
        Path(root),
        ["diff", "--name-only", "--relative", "-z", f"{old}..{new}"],
        timeout=DIFF_TIMEOUT_SECONDS,
    )
    if rc != 0:
        return None
    return [p for p in out.split("\0") if p]


def linked_worktree_of(root: str) -> Optional[str]:
    """The main checkout ``root`` is a linked worktree of, or None.

    The rule lives in :func:`vco_lib.git_meta.linked_worktree_main` (git dir
    ≠ common dir): a project folder NESTED inside a larger repository is the
    main checkout, not a worktree (WAVE2-CHECK M-2). A resolution failure is
    read as "not a worktree".
    """
    main = linked_worktree_main(Path(root))
    return None if main is None else str(main)


def checkout_lock_root(root: str) -> str:
    """The spelling of ``root`` the per-checkout lock is keyed on: its
    realpath, so every writer over this project folder serialises however the
    session spelled it (symlink, trailing-dot form). The daily reconciliation
    keys its lock the same way."""
    try:
        return str(Path(root).resolve())
    except (OSError, RuntimeError):
        return str(Path(root))


# ── The analyzer argv shapes ─────────────────────────────────────────────


def index_dot_claude_flag(root: str) -> str:
    """``--index-dot-claude`` for the orchestrator clone, else
    ``--no-index-dot-claude``.

    ``vco_lib.paths.looks_like_orchestrator_root`` is the ONE home for the
    heuristic, shared with the analyzer's own default.
    """
    return (
        "--index-dot-claude"
        if looks_like_orchestrator_root(Path(root))
        else "--no-index-dot-claude"
    )


def build_scoped_argv(
    root: str, prefix: str, list_file: str, dot_flag: str
) -> list[str]:
    """Analyzer argv (after the script) for ONE scoped batch over a file list.

    Every shape carries ``--json-progress``: without it the analyzer prints no
    ``{"final": true}`` report, so :func:`run_analyzer` could not see insert
    errors (a partial index would be recorded as current) nor the walk tally
    the log line carries.
    """
    return [root, "--project", prefix, "--json-progress", "--only-files-from", list_file, dot_flag]


def build_incremental_argv(
    root: str, prefix: str, since: Optional[str], dot_flag: Optional[str]
) -> list[str]:
    """Analyzer argv for the analyzer's own incremental walk.

    ``since`` set → restrict to ``<since>..HEAD`` (and prune the entities of
    deleted/renamed files, ``--since-commit`` is what enables that prune).
    ``since`` None → the analyzer's default ``HEAD~1..HEAD`` bound.
    ``dot_flag`` None → no ``.claude`` flag (see :data:`UNSCOPED_WALK_DOT_FLAG`).
    """
    argv = [root, "--project", prefix, "--json-progress", "--incremental"]
    if since:
        argv += ["--since-commit", since]
    return argv + ([dot_flag] if dot_flag else [])


def build_full_argv(root: str, prefix: str, dot_flag: Optional[str]) -> list[str]:
    """Analyzer argv for ONE full (non-incremental) walk of ``root``.

    The converging fallback for a baseline that cannot be diffed (no
    recorded commit, or a rewritten history): re-index everything at HEAD,
    then record HEAD — the only route that PROVES the new baseline. An
    ``--incremental HEAD~1..HEAD`` walk here (the pre-fix shape) indexed one
    commit's worth of files, recorded nothing and re-ran every interval
    forever (review M3). ``dot_flag`` None → no ``.claude`` flag.
    """
    return [root, "--project", prefix, "--json-progress"] + ([dot_flag] if dot_flag else [])


#: The ``.claude`` flag of the catch-up's UNSCOPED walks (full / incremental):
#: none. This process cannot read the launcher's per-project ``.claude``
#: setting, only the heuristic (:func:`index_dot_claude_flag`) — which is
#: exactly the analyzer's own autodetect, so the walk is the same. Leaving the
#: flag out tells the analyzer the choice was a GUESS, and its walk-end orphan
#: reconcile then never deletes ``.claude/**`` rows (v0.2.111 H4): an explicit
#: ``--no-index-dot-claude`` here deleted every ``.claude`` row of a user
#: project that opted in, at every catch-up. Scoped batches keep the flag —
#: they never run the orphan reconcile.
UNSCOPED_WALK_DOT_FLAG: Optional[str] = None


# ── Recording the new baseline (hub = the single launcher.db writer) ─────


def record_analyzed_commit(project_id: str, commit: str) -> tuple[bool, str]:
    """POST the new baseline to the hub
    (``/projects/{id}/codegraph/analyzed`` → advance-only stamp).

    That route is PROJECT-SCOPED (v0.2.105 fix round, same gate as ``/env``
    and ``/config``): it accepts only ``hub.token.<project_id>``, so the
    project id is passed through for the bearer — the global ``hub.token``
    is refused there.
    """
    from vco_lib import project_config

    try:
        resp = project_config.hub_post_json(
            f"projects/{project_id}/codegraph/analyzed",
            {"commit": commit},
            project_id=project_id,
        )
    except project_config.ResolverError as exc:
        return False, f"hub unreachable: {exc}"
    if resp.status_code == 200:
        return True, "recorded"
    return False, f"hub answered {resp.status_code}: {resp.text[:200]}"


# ── The driver ───────────────────────────────────────────────────────────


@dataclass
class Deps:
    """Injection seam for tests (defaults are the real implementations)."""

    resolve: Callable[[str], object]
    git_head: Callable[[str], Optional[str]] = git_head
    is_ancestor: Callable[[str, str, str], bool] = is_ancestor
    diff_paths: Callable[[str, str, str], Optional[list[str]]] = diff_paths
    run_analyzer: Callable[..., AnalyzerResult] = run_analyzer
    record: Callable[[str, str], tuple[bool, str]] = record_analyzed_commit
    #: ``root -> main checkout`` when ``root`` is a linked worktree, else None.
    linked_worktree: Callable[[str], Optional[str]] = linked_worktree_of
    #: Wall clock for the backoff window (review LOW) — a test moves it.
    now: Callable[[], float] = time.time
    #: The daily path-existence reconciliation (v0.2.107 CG-3, A-013):
    #: ``(project_root, prefix, state_dir, log) -> outcome``. None → the real
    #: :func:`vco_lib.codegraph_path_reconcile.reconcile_if_due`.
    reconcile: "Optional[Callable[[str, str, Path, Callable[[str], None]], str]]" = None


def _str_or_none(value: object) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def indexable_files(root: str, rel_paths: Sequence[str]) -> tuple[list[str], int]:
    """``(absolute paths to index, count of vanished code files)``.

    An indexed extension (:func:`is_indexed_path`), no transient ``.claude/state`` scratch, and
    the file must still exist. A path that no longer exists is counted, never
    queued — the brief's "existing, indexable files only". Deletions are the
    incremental walk's job (it prunes by ``--since-commit``), not this batch's.
    """
    base = Path(root)
    keep: list[str] = []
    vanished = 0
    for rel in rel_paths:
        if not is_indexed_path(rel):
            continue
        if "/.claude/state/" in f"/{rel.replace(os.sep, '/')}":
            continue
        candidate = base / rel
        try:
            if not candidate.is_file():
                vanished += 1
                continue
        except OSError:
            vanished += 1
            continue
        keep.append(str(candidate))
    return keep, vanished


def _acquire_lock(state_dir: Path, key: str) -> Optional[Path]:
    """The per-checkout analyzer lock (:mod:`vco_lib.codegraph_root_lock`,
    which also breaks a provably dead holder's lock). None = busy."""
    return _root_lock.acquire(state_dir, key)


def _release_lock(lock: Optional[Path]) -> None:
    _root_lock.release(lock)


# ── Backoff after consecutive failures (review LOW) ───────────────────────
#
# One file per project under the state dir:
# ``{"failures": N, "retry_at": <epoch>}``. Written on every FAILED run
# (``analyzer_failed`` / ``record_failed``), removed on a recorded one. Every
# read/write soft-fails: an unreadable or unwritable state file must never
# turn a catch-up into an error (a lost file merely retries at the ordinary
# interval).


def backoff_state_path(state_dir: Path, project_id: str) -> Path:
    """Where this project's consecutive-failure state lives."""
    return state_dir / f"codegraph_head_catchup_backoff_{path_key(project_id)}.json"


def _read_backoff(path: Path) -> tuple[int, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 0.0
    if not isinstance(raw, dict):
        return 0, 0.0
    try:
        failures = int(raw.get("failures", 0) or 0)
        retry_at = float(raw.get("retry_at", 0) or 0)
    except (TypeError, ValueError):
        return 0, 0.0
    return max(0, failures), max(0.0, retry_at)


def backoff_window_seconds(failures: int) -> int:
    """The cooling window after ``failures`` consecutive failed runs.

    ``0`` below :data:`BACKOFF_AFTER_FAILURES` (the ordinary interval still
    applies); then :data:`BACKOFF_BASE_SECONDS`, doubling per further failure,
    capped at :data:`BACKOFF_MAX_SECONDS`.
    """
    if failures < BACKOFF_AFTER_FAILURES:
        return 0
    doublings = failures - BACKOFF_AFTER_FAILURES
    return min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** doublings))


def _write_backoff(state_dir: Path, project_id: str, failures: int,
                   retry_at: float) -> None:
    path = backoff_state_path(state_dir, project_id)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"failures": failures, "retry_at": retry_at}),
            encoding="utf-8",
        )
    except OSError:
        pass  # a lost counter only means "retry at the ordinary interval"


def _clear_backoff(state_dir: Path, project_id: str) -> None:
    try:
        backoff_state_path(state_dir, project_id).unlink(missing_ok=True)
    except OSError:
        pass


def _note_failure(
    state_dir: Path, project_id: str, log: Callable[[str], None],
    label: str, now: float,
) -> None:
    """Count one failed run; once the threshold is reached, log the window
    the next attempt must wait for (the gate reads it from the file)."""
    path = backoff_state_path(state_dir, project_id)
    failures, _retry_at = _read_backoff(path)
    failures += 1
    window = backoff_window_seconds(failures)
    _write_backoff(state_dir, project_id, failures, now + window)
    if window:
        log(
            f"backoff {label}: {failures} consecutive failed catch-up run(s) "
            f"for project={project_id}; the next attempt is skipped for "
            f"{window}s (capped at {BACKOFF_MAX_SECONDS}s) — the baseline is "
            "unchanged and nothing is recorded until then"
        )


def _backoff_remaining(state_dir: Path, project_id: str, now: float) -> float:
    """Seconds the next attempt must still wait (``0`` = run now)."""
    failures, retry_at = _read_backoff(backoff_state_path(state_dir, project_id))
    if backoff_window_seconds(failures) == 0:
        return 0.0
    return max(0.0, retry_at - now)


def _run_walk(
    project_root: str,
    prefix: str,
    head: str,
    since: Optional[str],
    *,
    full: bool,
    lock_root: str,
    analyzer: str,
    python: str,
    state_dir: Path,
    log: Callable[[str], None],
    timeout: int,
    deps: Deps,
    label: str,
) -> AnalyzerResult:
    """One analyzer walk (incremental with ``since``, or full) under the
    per-root lock AND the project's single-flight walk claim (so it never
    twins a launcher/driver walk of the same project — the 2026-10-14 field
    defect).

    ``lock_root`` is :func:`checkout_lock_root` (the project folder's
    realpath) the lock is keyed on, so a catch-up walk serialises with every
    other analyzer run over the same project even when this session spelled
    the root differently (symlink, trailing-dot form) — review LOW.
    """
    from vco_lib.codegraph_walk import WalkAlreadyRunning, walk_claim

    key = path_key(lock_root)
    lock = _acquire_lock(state_dir, key)
    if lock is None:
        log(f"{label}: busy — another analyzer run holds the root lock; nothing recorded")
        return AnalyzerResult(False, "busy")
    try:
        try:
            with walk_claim(prefix):
                if full:
                    argv = build_full_argv(project_root, prefix, UNSCOPED_WALK_DOT_FLAG)
                    range_desc = f"full walk → {head[:12]}"
                else:
                    argv = build_incremental_argv(
                        project_root, prefix, since, UNSCOPED_WALK_DOT_FLAG
                    )
                    range_desc = f"{since or 'HEAD~1'}..{head[:12]}"
                log(f"{label}: walk {project_root} prefix={prefix} {range_desc}")
                return deps.run_analyzer(python, analyzer, argv, timeout)
        except WalkAlreadyRunning:
            log(
                f"{label}: busy — another code-graph walk holds the single-flight "
                "claim for this prefix; nothing recorded"
            )
            return AnalyzerResult(False, "busy")
    finally:
        _release_lock(lock)


def catchup(
    project_root: str,
    analyzer: str,
    python: str,
    state_dir: Path,
    log: Callable[[str], None],
    *,
    max_files: int = DEFAULT_MAX_DIFF_FILES,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    deps: Optional[Deps] = None,
) -> str:
    """Bring the PRIMARY root's code graph up to HEAD, then run the daily
    path reconciliation when it is due. Returns the catch-up outcome (one of
    ``up_to_date``, ``no_git_head``, ``no_config``, ``not_bound``,
    ``worktree_session``, ``diff_failed``, ``busy``, ``backoff``,
    ``analyzer_failed``, ``record_failed``, ``recorded``, ``rules_applied`` = a
    changed ``.vcoignore`` in a project without git). Never raises."""
    if deps is None:
        from vco_lib import project_config

        deps = Deps(resolve=project_config.resolve)

    root = str(Path(project_root))
    try:
        cfg = deps.resolve(root)
    except Exception as exc:  # noqa: BLE001 — hub down/unregistered: nothing to do
        log(f"skip project={root}: config unavailable ({exc})")
        return "no_config"
    project_id = str(getattr(cfg, "project_id", "") or "")
    prefix = str(getattr(cfg, "code_graph_collection_prefix", "") or "")
    recorded = _str_or_none(getattr(cfg, "code_graph_last_analyzed_commit", None))
    if not project_id or not prefix:
        log(f"skip project={root}: no project id / code-graph prefix")
        return "no_config"
    # The binding's enabled gate (review M3): /config serves a NAME-derived
    # fallback prefix even for a project with NO binding row, so a prefix
    # alone proves nothing. A project that is not bound (no row, or the row
    # is disabled) must never get code-graph collections created on its
    # behalf — and never get its (nonexistent) baseline stamped.
    bound = bool(getattr(cfg, "code_graph_bound", False))
    if not bound:
        log(
            f"skip project={root}: no enabled code-graph binding — the "
            "catch-up never creates collections for an unbound project"
        )
        return "not_bound"

    # A linked worktree (a lane) is never indexed and never stamps the
    # binding (owner ruling 2026-11-19): checked before anything else.
    # A project folder nested inside a larger repository is NOT a worktree
    # (M-2): the test is git dir ≠ common dir, never toplevel ≠ project.
    main_checkout = deps.linked_worktree(root)
    if main_checkout:
        log(
            f"skip project={root}: linked worktree of {main_checkout} — worktrees "
            "are never indexed; the main checkout's own session owns this catch-up"
        )
        return "worktree_session"
    # The lock key follows the project folder's realpath, so every writer over
    # this project serialises however the root was spelled (the reconcile
    # keys its lock the same way).
    lock_root = checkout_lock_root(root)

    def _advance() -> str:
        head = deps.git_head(root)
        rules = _ignore_file.rules_for(root)
        if rules.problem:
            log(f"{_ignore_file.IGNORE_FILE} of project={root} is not used: {rules.problem}; "
                "the rules the graph was last built with stay in force")
        rules_changed = _ignore_file.change_pending(root, prefix)
        if not head and not rules_changed:
            log(f"skip project={root}: no git HEAD (not a repo, no commits, or git missing)")
            _clear_backoff(state_dir, project_id)
            return "no_git_head"
        if recorded and recorded == head and not rules_changed:
            # Nothing to converge, so any earlier failure chain is over: drop the
            # backoff state (review LOW) so the NEXT real difference starts fresh.
            _clear_backoff(state_dir, project_id)
            return "up_to_date"

        # Review LOW: the Stop hook spawns this module once per interval (600 s),
        # and a walk that CANNOT converge (a full walk past the timeout on a huge
        # tree, a recording the hub keeps refusing) used to restart on every Stop
        # forever — each run holding the project's walk claim. After
        # BACKOFF_AFTER_FAILURES consecutive failed runs, skip until the doubling
        # window elapses. Any recorded outcome (or an up-to-date tree) clears it.
        remaining = _backoff_remaining(state_dir, project_id, deps.now())
        if remaining > 0:
            log(
                f"backoff project={project_id}: {int(remaining) + 1}s left before "
                "the next attempt after consecutive failed catch-up run(s); the "
                "baseline is unchanged — skipping this one"
            )
            return "backoff"

        def _recorded() -> str:
            _clear_backoff(state_dir, project_id)
            return "recorded"

        def _failed(outcome: str, label: str) -> str:
            _note_failure(state_dir, project_id, log, label, deps.now())
            return outcome

        def _result(ok: bool, label: str) -> str:
            return _recorded() if ok else _failed("record_failed", label)

        def _rules_note() -> None:
            note = _ignore_file.last_note(root, prefix) if rules_changed else ""
            if note:
                log(f"{_ignore_file.IGNORE_FILE} of project={root}: {note}")

        if not head:
            # v0.2.113: without a commit there is no diff and nothing to record,
            # but changed ignore rules are applied here too: one full walk, in
            # which every unchanged file is skipped by its hash.
            res = _run_walk(
                root, prefix, "no git HEAD", None, full=True, lock_root=lock_root,
                analyzer=analyzer, python=python, state_dir=state_dir, log=log,
                timeout=timeout, deps=deps, label="ignore_file",
            )
            if res.reason == "busy":
                return "busy"
            _rules_note()
            if not res.ok or _ignore_file.change_pending(root, prefix):
                log(f"ignore_file: FAILED project={project_id} without git: "
                    f"{res.reason}; the changed rules stay to be applied")
                return _failed("analyzer_failed", "ignore_file")
            log(f"ignore_file: applied project={project_id} without git: "
                f"files={res.files_analyzed} ms={res.duration_ms} {res.tally}")
            _clear_backoff(state_dir, project_id)
            return "rules_applied"

        if not recorded:
            log(
                f"no recorded commit for project={project_id} prefix={prefix} — "
                "running ONE full analyzer walk, then recording HEAD (the "
                "converging fallback: an unprovable baseline is re-proven, not "
                "advanced blind)"
            )
            res = _run_walk(
                root, prefix, head, None, full=True, lock_root=lock_root,
                analyzer=analyzer, python=python, state_dir=state_dir, log=log,
                timeout=timeout, deps=deps, label="no_recorded",
            )
            if res.reason == "busy":
                return "busy"
            if not res.ok:
                log(
                    f"no_recorded: FAILED project={project_id} full walk at "
                    f"{head[:12]}: {res.reason}; baseline unchanged"
                )
                return _failed("analyzer_failed", "no_recorded")
            ok, why = deps.record(project_id, head)
            log(
                f"{'recorded' if ok else 'NOT RECORDED'} project={project_id} "
                f"via full walk (no prior baseline) at {head[:12]} {res.tally}: {why}",
            )
            return _result(ok, "no_recorded")

        if not deps.is_ancestor(root, recorded, head):
            log(
                f"recorded commit {recorded[:12]} is NOT an ancestor of HEAD "
                f"{head[:12]} (rewritten history or unknown object) — running ONE "
                "full analyzer walk, then recording HEAD (the converging fallback: "
                "a baseline that cannot be diffed is re-proven, not advanced blind)"
            )
            res = _run_walk(
                root, prefix, head, None, full=True, lock_root=lock_root,
                analyzer=analyzer, python=python, state_dir=state_dir, log=log,
                timeout=timeout, deps=deps, label="not_ancestor",
            )
            if res.reason == "busy":
                return "busy"
            if not res.ok:
                log(
                    f"not_ancestor: FAILED project={project_id} full walk at "
                    f"{head[:12]}: {res.reason}; baseline unchanged"
                )
                return _failed("analyzer_failed", "not_ancestor")
            ok, why = deps.record(project_id, head)
            log(
                f"{'recorded' if ok else 'NOT RECORDED'} project={project_id} "
                f"via full walk (rewritten history) at {head[:12]} {res.tally}: {why}",
            )
            return _result(ok, "not_ancestor")

        paths = deps.diff_paths(root, recorded, head)
        if paths is None:
            # M2: a FAILED diff (timeout, git error) is not an empty one. Nothing
            # is analyzed and nothing recorded — the next eligible catch-up
            # retries the same diff instead of silently advancing the baseline.
            log(
                f"skip project={project_id} {recorded[:12]}..{head[:12]}: "
                "git diff failed (timeout or git error); baseline unchanged"
            )
            return "diff_failed"
        files, vanished = indexable_files(root, paths)

        # A code file that vanished in the range must be PRUNED, and only the
        # analyzer's ``--incremental --since-commit`` walk does that (its
        # deleted-file pass). Same route as a huge diff: one incremental walk
        # instead of a scoped batch that cannot express a deletion.
        if not files and vanished == 0 and not rules_changed:
            ok, why = deps.record(project_id, head)
            log(
                f"{'recorded' if ok else 'NOT RECORDED'} project={project_id} "
                f"{recorded[:12]}..{head[:12]}: no indexable file changed: {why}"
            )
            return _result(ok, "empty_diff")

        if vanished > 0 or len(files) > max_files or rules_changed:
            label = ("ignore_file" if rules_changed
                     else "deleted_files" if vanished > 0 else "huge_diff")
            res = _run_walk(
                root, prefix, head, recorded, full=False, lock_root=lock_root,
                analyzer=analyzer, python=python, state_dir=state_dir, log=log,
                timeout=timeout, deps=deps, label=label,
            )
            if res.reason == "busy":
                return "busy"
            _rules_note()
            if not res.ok:
                log(
                    f"{label}: FAILED project={project_id} {recorded[:12]}..{head[:12]}: "
                    f"{res.reason}; baseline unchanged"
                )
                return _failed("analyzer_failed", label)
            ok, why = deps.record(project_id, head)
            log(
                f"{'recorded' if ok else 'NOT RECORDED'} project={project_id} "
                f"{recorded[:12]}..{head[:12]} via incremental walk ({label}, "
                f"{vanished} deleted code file(s)): files={res.files_analyzed} "
                f"deleted_files={res.deleted_files} removed_entities={res.deleted_entities} "
                f"ms={res.duration_ms} {res.tally}: {why}",
            )
            if ok and _ignore_file.change_pending(root, prefix):
                # The walk could not finish applying the rules (a partial
                # cleanup): asked again, with the backoff of a failed run.
                return _failed("recorded", label)
            return _result(ok, label)

        key = path_key(lock_root)
        lock = _acquire_lock(state_dir, key)
        if lock is None:
            log(f"busy: another analyzer run holds the root lock for {root}; nothing recorded")
            return "busy"
        list_file = state_dir / f"codegraph_head_catchup_files_{key}.txt"
        try:
            try:
                list_file.write_text("\n".join(files) + "\n", encoding="utf-8")
            except OSError as exc:
                log(f"skip project={root}: cannot write the file list ({exc})")
                return "busy"
            argv = build_scoped_argv(
                root, prefix, str(list_file), index_dot_claude_flag(root)
            )
            log(
                f"batch project={project_id} prefix={prefix} {recorded[:12]}..{head[:12]} "
                f"files={len(files)} vanished={vanished}"
            )
            res = deps.run_analyzer(python, analyzer, argv, timeout)
            if not res.ok:
                log(
                    f"FAILED project={project_id} {recorded[:12]}..{head[:12]}: "
                    f"{res.reason}; baseline unchanged"
                )
                return _failed("analyzer_failed", "batch")
            ok, why = deps.record(project_id, head)
            log(
                f"{'recorded' if ok else 'NOT RECORDED'} project={project_id} "
                f"{recorded[:12]}..{head[:12]}: files={res.files_analyzed} "
                f"entities={res.entities_indexed} ms={res.duration_ms} {res.tally}: {why}"
            )
            return _result(ok, "batch")
        finally:
            try:
                list_file.unlink(missing_ok=True)
            except OSError:
                pass
            _release_lock(lock)

    outcome = _advance()
    # v0.2.107 (CG-3, A-013): the daily path-existence reconciliation, also
    # for a project without a git HEAD. Skipped while another analyzer run
    # holds this checkout ("busy" — it retries at the next catch-up).
    if outcome != "busy":
        try:
            # The PROJECT folder, never the repository toplevel: the rows'
            # paths are relative to the folder the analyzer walked (M-2).
            if deps.reconcile is not None:
                deps.reconcile(root, prefix, state_dir, log)
            else:  # v0.2.111: the analyzer's own listing is the present set
                from vco_lib.codegraph_path_reconcile import reconcile_if_due

                reconcile_if_due(root, prefix, state_dir, log, analyzer=analyzer, python=python)
        except Exception as exc:  # noqa: BLE001 — the reconcile never fails the catch-up
            log(f"path-reconcile: ERROR unexpected: {exc!r}")
        from vco_lib.codegraph_left_out import CONDITION_ID, tell

        if tell(root, prefix):
            log(f"told the project which folders left the code graph by default ({CONDITION_ID})")
    return outcome


#: State files of the per-edit drain queue retired in v0.2.107 (CG-3). No
#: reader is left; :func:`retire_drain_queue_files` removes them so they do
#: not sit under ``.claude/state`` forever. The analyzer lock directories
#: (``codegraph_drain_root_*.lock``) are NOT among them — they are live.
RETIRED_DRAIN_GLOBS = (
    "codegraph_drain_*.txt",
    "codegraph_drain_*.draining.*",
    "codegraph_drain_last_sync.ts",
)


def retire_drain_queue_files(state_dir: Path, log: Callable[[str], None]) -> int:
    """Delete the retired drain-queue state files under ``state_dir``.
    Returns how many were removed. Soft-fail per file."""
    removed = 0
    for pattern in RETIRED_DRAIN_GLOBS:
        try:
            hits = sorted(state_dir.glob(pattern))
        except OSError:
            continue
        for hit in hits:
            if not hit.is_file():
                continue
            try:
                hit.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        log(f"retired {removed} drain-queue state file(s) (the per-edit queue is gone since v0.2.107)")
    return removed


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m vco_lib.codegraph_head_catchup")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--analyzer", required=True)
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--max-files", type=int, default=None,
                    help="changed files above which the analyzer's incremental "
                         f"walk replaces the scoped batch (default "
                         f"{DEFAULT_MAX_DIFF_FILES}; env "
                         "VCO_CODEGRAPH_HEAD_CATCHUP_MAX_FILES)")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    args = ap.parse_args(argv)

    root = Path(args.project_root)
    state_dir = Path(args.state_dir) if args.state_dir else root / ".claude" / "state"
    # Precedence: --max-files > the env knob > the 2,000 default. The hook
    # passes no flag, so the env knob is the real operator control.
    max_files = args.max_files
    if max_files is None:
        raw = os.environ.get("VCO_CODEGRAPH_HEAD_CATCHUP_MAX_FILES", "").strip()
        max_files = int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_MAX_DIFF_FILES
    elif max_files <= 0:
        max_files = DEFAULT_MAX_DIFF_FILES
    log = RunLog(root / ".claude" / "logs" / LOG_NAME)
    # v0.2.106 field report: four failed runs left a 0-byte log, so the reason
    # was lost. The runner now writes the START (with the inputs it was given)
    # and the FINAL OUTCOME (with the reason-carrying decision catchup
    # returned) on every path — a failure can no longer be evidenced only by
    # the backoff state file.
    log(f"run start: root={root} state_dir={state_dir} analyzer={args.analyzer} "
        f"max_files={max_files} timeout={args.timeout}s")
    retire_drain_queue_files(state_dir, log)
    try:
        outcome = catchup(
            str(root), args.analyzer, sys.executable, state_dir, log,
            max_files=max_files, timeout=args.timeout,
        )
        log(f"run end: outcome={outcome}")
    except Exception as exc:  # noqa: BLE001 — detached child: log, never raise
        log(f"ERROR unexpected: {exc!r}")
        log(f"run end: outcome=crashed ({type(exc).__name__})")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())