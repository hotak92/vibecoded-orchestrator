# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Daily path-existence reconciliation of a project's code graph (v0.2.107 CG-3, A-013).

Why: rows of code deleted OUTSIDE any walked file used to survive. The
deleted-file sweep ran only on whole-repo walks, the HEAD catch-up removes
only the files of a diffed commit range, and a folder deleted before the
catch-up existed (a live example: ≈227k function rows of a folder removed
months earlier) was never part of any range. Nothing on the ordinary path
removed those rows, and every search kept serving them.

What: ONE orphan core, :func:`reconcile_core` - for one root, the paths its
rows carry minus the paths still present; delete the difference by id. Its
callers differ only in the root and the present set:

* every unscoped analyzer walk, full or incremental, ends with it over the
  walk's own discovered files, per walked root (:func:`reconcile_walked_roots`);
* the HEAD catch-up runs it at most once a day per project
  (:data:`INTERVAL_SECONDS`, :func:`reconcile_if_due`) over the analyzer's
  ``--list-files`` listing of the primary root;
* the extras refresh runs it for an enabled code folder that is not walked
  this run (:func:`reconcile_root`; a per-root daily stamp);
* :func:`reconcile_collections` keeps a disk-existence present set.

It needs no walk and no embedding:

1. list every row of the five file-anchored classes (:data:`FILE_ANCHORED`)
   through the ONE cursor (:func:`vco_lib.codegraph_cursor.iter_class`) with
   two properties - the path and ``project_source`` - plus the uuid;
2. keep the rows THIS root owns (:func:`source_is_owned`: an exact
   ``project_source`` form; unstamped legacy rows only from the primary);
3. compare with the present set (an analyzer listing, or a fail-safe
   ``stat`` per path: only ``ENOENT``/``ENOTDIR`` under a non-empty root is
   "absent");
4. delete, by id, the rows whose path is absent AND, when the
   root is a git work tree, is not in HEAD's committed tree
   (:func:`vco_lib.git_meta.committed_paths`, one ``git ls-tree`` per run).
   The graph follows the main checkout's COMMITS: a tracked file that is
   missing only from the working tree (deleted or moved, not committed) keeps
   its rows — nothing would restore them when the file comes back without a
   HEAD move (WAVE2-CHECK L-1). Its rows go when the commit that deletes it
   is caught up. A path the walk leaves out by RULE (the default folders and
   names, the root's ``.vcoignore``) is no such case: its rows go, committed or
   not (v0.2.113).

The guards that make a delete possible at all (each one tested both ways):

* the root directory exists and holds at least one entry
  (:func:`root_holds_entries`) — an unmounted drive, a missing folder or an
  empty checkout deletes NOTHING (``root_missing``);
* at least one listed path still exists — when EVERY path is absent the run
  deletes NOTHING (``all_paths_missing``): that is a moved or replaced root,
  not deleted code; a listing that is empty over a non-empty index
  (``zero_listing``) or could not be taken (``listing_unreadable``) deletes
  nothing either;
* a class whose listing is undeterminable (:class:`CursorUndeterminable`)
  authorises no delete in that class;
* a git work tree whose committed tree cannot be read (git cannot run, no
  HEAD, an error) deletes NOTHING (``git_unknown``). A folder that is not a
  git work tree keeps the disk-only rule;
* per SUBTREE (v0.2.111 M3): an absent path whose nearest still-existing
  parent directory (below the root) is empty or cannot be listed — a nested
  mount point with nothing mounted, a share that went away, a subtree that
  became unreadable — is kept (:func:`under_unlistable_dir`). A folder that
  is really deleted is gone from disk and is still judged;
* ``.claude/**`` rows are judged only when the walk's ``.claude`` choice was
  passed EXPLICITLY (the launcher's per-project setting, v0.2.111 H4): a
  root-autodetected value is a guess, never a licence to delete.

Outcome wording: "no longer source" always means absent from the present set
AND — in a git work tree — no longer committed. A committed file that merely
left the analyzer's view keeps its rows until the commit removing it is
caught up (the safe direction).

The root is the PROJECT folder the analyzer walked, never the toplevel of a
repository it is nested in: the rows' paths are relative to that folder
(WAVE2-CHECK M-2). Rows whose ``project_source`` is a different spelling of
the root (a symlinked path) are not owned by :func:`primary_sources` and are
never judged — the safe direction (N-2).

The run holds a free machine-wide bulk slot (:func:`vco_lib.atomic.try_machine_slot`)
and the per-checkout analyzer lock (:mod:`vco_lib.codegraph_root_lock`); when
either is taken it skips WITHOUT stamping, so the next catch-up retries. A
completed run stamps ``<state_dir>/codegraph_path_reconcile.ts`` (a guarded refusal is a
verdict; a partial run, an unreadable listing or an unreachable Weaviate stamps nothing).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from vco_lib.codegraph_row_classify import (
    path_is_ignored,
    path_reachable_on_disk,
    root_holds_entries,
    source_is_owned,
)
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

#: One reconciliation per project per day.
INTERVAL_SECONDS = 24 * 3600
#: The per-project stamp (epoch seconds of the last completed run).
STAMP_NAME = "codegraph_path_reconcile.ts"
#: The five file-anchored classes and the property holding each row's path.
#: Deleting the whole object removes every named vector with it.
FILE_ANCHORED: "tuple[tuple[str, str], ...]" = (
    ("CodeModule", "path"),
    ("CodeClass", "file_path"),
    ("CodeFunction", "file_path"),
    ("CodeAPI", "file_path"),
    ("CodeInteraction", "file_path"),
)


@dataclass
class ReconcileResult:
    """What one reconciliation saw and did."""

    outcome: str
    rows_listed: int = 0
    distinct_paths: int = 0
    absent_paths: int = 0
    deleted: int = 0
    failures: int = 0
    #: Absent paths that are left out by an ignore rule (v0.2.113).
    ignored_paths: int = 0
    #: Absent paths kept because HEAD's tree still has them (L-1).
    kept_committed: int = 0
    #: Absent paths kept because their nearest existing directory is empty
    #: or unlistable — a nested mount / unreadable subtree (M3).
    kept_unlistable: int = 0
    unreadable: "list[str]" = field(default_factory=list)

    def line(self) -> str:
        extra = f" unreadable={','.join(self.unreadable)}" if self.unreadable else ""
        return (
            f"path-reconcile: outcome={self.outcome} rows={self.rows_listed} "
            f"paths={self.distinct_paths} absent={self.absent_paths} "
            f"ignored={self.ignored_paths} "
            f"kept_committed={self.kept_committed} "
            f"kept_unlistable={self.kept_unlistable} "
            f"deleted={self.deleted} failures={self.failures}{extra}"
        )


#: :func:`committed_tree` verdicts.
NOT_GIT = "not_git"
GIT_UNKNOWN = "git_unknown"


def committed_tree(root: Path) -> "tuple[str, Optional[set[str]]]":
    """``(verdict, paths)`` for ``root``: ``("git", {posix paths of HEAD's
    tree under root})``, ``(NOT_GIT, None)`` when git ran and says ``root`` is
    not in a work tree, ``(GIT_UNKNOWN, None)`` when it cannot tell."""
    from vco_lib.git_meta import committed_paths, is_git_work_tree

    inside = is_git_work_tree(root)
    if inside is False:
        return NOT_GIT, None
    if inside is None:
        return GIT_UNKNOWN, None
    paths = committed_paths(root)
    if paths is None:
        return GIT_UNKNOWN, None
    return "git", paths


def rel_posix(raw: str, root: Path) -> Optional[str]:
    """``raw`` (as stored: relative to the root, or absolute) as a normalised
    POSIX path relative to ``root``; None when it lies outside the root."""
    text = raw.replace("\\", "/")
    if os.path.isabs(text):
        for base in (root, root.resolve()):
            try:
                return Path(os.path.normpath(text)).relative_to(base).as_posix()
            except ValueError:
                continue
        return None
    norm = os.path.normpath(text).replace("\\", "/")
    return None if norm.startswith("../") or norm == ".." else norm


def primary_sources(repo_root: Path) -> "set[str]":
    """The primary root's ``project_source`` forms (raw + resolved)."""
    out = {Path(repo_root).as_posix()}
    try:
        out.add(Path(repo_root).resolve().as_posix())
    except (OSError, RuntimeError):
        pass
    return out


@dataclass(frozen=True)
class AnalyzerFileSnapshot:
    """The analyzer's current source files and a cheap change fingerprint.

    ``paths`` are POSIX paths relative to the walked root. The fingerprint also
    covers size and mtime, so a non-git edit (not only an add/delete) is seen.
    """

    paths: set[str]
    fingerprint: str


def analyzer_file_snapshot(
    python: str,
    analyzer: str,
    root: str,
    *,
    index_dot_claude: Optional[bool] = False,
    run: Callable[..., Any] = subprocess.run,
    timeout: int = 120,
) -> AnalyzerFileSnapshot:
    """List one root through the ANALYZER'S OWN ``--list-files`` mode.

    There is deliberately no extension/glob walker here: the analyzer and this
    background sweep cannot drift on what counts as source. A non-zero exit,
    malformed reply or unreadable file stat raises; callers must keep every row
    when the listing is undeterminable. ``index_dot_claude`` ``None`` lets the
    analyzer resolve its own default (the primary root); an extra root always
    passes ``False``, exactly as a walk does.
    """
    argv = [python, analyzer, root, "--list-files"]
    if index_dot_claude is not None:
        argv.append("--index-dot-claude" if index_dot_claude else "--no-index-dot-claude")
    proc = run(argv, capture_output=True, **_text_kwargs(), timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"analyzer --list-files exited {proc.returncode}: "
            f"{(proc.stderr or '').strip()[-500:]}"
        )
    try:
        payload = json.loads(proc.stdout)
        rows = payload["files"]
        paths = {str(row["path"]).replace("\\", "/") for row in rows}
        fingerprint_payload = [
            (str(row["path"]).replace("\\", "/"), int(row["size"]), int(row["mtime_ns"]))
            for row in rows
        ]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"analyzer --list-files returned malformed JSON: {exc}") from exc
    fingerprint_payload.sort()
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return AnalyzerFileSnapshot(paths=paths, fingerprint=fingerprint)


def apply_index_dot_claude(
    analyzer: Any, cli_value: Optional[bool], repo_path: Path,
    resolve: Callable[[Optional[bool], Path], bool],
) -> None:
    """Set an analyzer's `.claude` gate from the CLI tri-state (the analyzer
    ``main``'s one call; ``resolve`` = its ``_resolve_index_dot_claude``):
    the resolved value, and whether the CALLER chose it
    (``index_dot_claude_explicit``, v0.2.111 H4). A root-autodetected value
    is a guess about a choice that lives in the launcher, so only an explicit
    one lets :func:`reconcile_walked_roots` judge ``.claude/**`` rows."""
    analyzer.index_dot_claude = resolve(cli_value, repo_path)
    analyzer.index_dot_claude_explicit = cli_value is not None


def is_dot_claude(rel: str) -> bool:
    """True for a root-relative POSIX path inside the root's ``.claude/``."""
    return rel == ".claude" or rel.startswith(".claude/")


def under_unlistable_dir(
    root: Path, rel: str, cache: "Optional[dict[str, bool]]" = None,
) -> bool:
    """True when ``rel`` (absent) lies under a directory that still exists
    below ``root`` but lists NOTHING — empty or unreadable (v0.2.111 M3).

    The nearest existing ancestor is found walking up from the file's
    parent. An empty one is a nested mount point with nothing mounted (or a
    share that went away); one that raises on listing is an unreadable
    subtree. Either way the listing cannot tell deleted code from invisible
    code, so its rows are kept. When the nearest existing ancestor is the
    root itself the subtree is really gone (a deleted folder) and the path
    stays judgeable — the root-level guards cover the root.
    """
    memo = cache if cache is not None else {}
    parts = rel.split("/")[:-1]
    for depth in range(len(parts), 0, -1):
        sub = "/".join(parts[:depth])
        if sub in memo:
            return memo[sub]
        directory = root / sub
        try:
            if not directory.is_dir():
                continue
        except OSError:
            continue
        try:
            with os.scandir(directory) as it:
                verdict = next(it, None) is None
        except OSError:
            verdict = True
        memo[sub] = verdict
        return verdict
    return False


def _delete_rows_by_id(
    coll: Any, rows: "list[tuple[str, str]]"
) -> "tuple[int, int]":
    """Default deleter of :func:`reconcile_core`: ``delete_by_id`` per row.

    The ids and the exact source/path scope were established by the cursor
    read; deleting the object removes every named vector with it. One failed
    object does not wedge the others and is counted, never a clean sweep.
    """
    deleted = 0
    failures = 0
    for uid, _path in rows:
        try:
            coll.data.delete_by_id(uuid=uid)
            deleted += 1
        except Exception:  # noqa: BLE001 — per-row soft-fail, owed work remains
            failures += 1
    return deleted, failures


def reconcile_core(
    collections: "Sequence[tuple[Any, str]]",
    repo_root: Path,
    *,
    present: Callable[["set[str]"], "set[str]"],
    sources: "set[str]",
    strict: bool,
    committed: Callable[[Path], "tuple[str, Optional[set[str]]]"] = committed_tree,
    deleter: Callable[[Any, "list[tuple[str, str]]"], "tuple[int, int]"] = _delete_rows_by_id,
    empty_listing: bool = False,
    leave_alone: Optional[Callable[[str], bool]] = None,
    ignored: Optional[Callable[[str], bool]] = None,
    source_prop: Optional[str] = "project_source",
    row_guard: Optional[Callable[[dict], bool]] = None,
    guard_props: Sequence[str] = (),
    call_site: str = "codegraph_path_reconcile",
) -> ReconcileResult:
    """THE orphan reconcile: indexed paths of ONE root minus its present paths.

    ``collections`` is ``[(collection, path_prop), …]`` - the caller decides
    which collections are opened (the code graph's five; never the KG). Rows
    are read through the ONE cursor (:func:`vco_lib.codegraph_cursor.iter_class`)
    with two properties; a row is judged only when its ``project_source`` is
    owned by this root (:func:`source_is_owned` over ``sources``; ``strict``
    = an extra root, whose unstamped legacy rows belong to the primary).
    ``present(indexed)`` returns the subset of the indexed relative paths that
    still exist - an analyzer listing (:func:`reconcile_root_collections`) or
    a disk probe (:func:`reconcile_collections`); nothing else differs.

    Leave-alone outcomes (each tested): ``root_missing`` (missing, empty or
    unmounted root), ``git_unknown``, ``zero_listing`` (``empty_listing`` over
    a non-empty index), ``all_paths_missing`` (a moved or replaced root, not
    deleted code) and, per class, an undeterminable cursor (``partial``, never
    "empty"). In a git work tree a path absent from disk but still in HEAD is
    kept (L-1): the graph follows commits — so a committed file that left the
    analyzer's view keeps its rows until the deleting commit is caught up. An
    absent path under an empty/unlistable subdirectory is kept (M3,
    :func:`under_unlistable_dir`). ``leave_alone(rel)`` rows are never judged
    (H4: ``.claude/**`` of a walk whose ``.claude`` choice was a guess).
    ``ignored(rel)``: an absent path left out by rule, which neither of the two
    keeps (the ``all_paths_missing`` guard still holds).

    v0.2.111 (context-index lane) — the same core serves the knowledge-graph
    side's path-keyed collections, which carry no ``project_source``:
    ``source_prop=None`` reads the path property alone and treats every row
    as this root's (the caller has already proved the collection is this
    project's own); ``row_guard(props)`` — fed the extra ``guard_props`` —
    leaves a row unjudged when it returns False; ``call_site`` names the
    caller in the cursor's undeterminable log line.
    """
    from vco_lib.codegraph_cursor import CursorUndeterminable, iter_class

    root = Path(repo_root)
    if not root_holds_entries(root):
        return ReconcileResult("root_missing")
    verdict, tracked = committed(root)
    if verdict == GIT_UNKNOWN:
        return ReconcileResult(GIT_UNKNOWN)
    result = ReconcileResult("ok")
    plan: "list[tuple[Any, list[tuple[str, str]]]]" = []
    indexed: "set[str]" = set()
    guarded: "set[str]" = set()
    wanted = [p for p in (source_prop, *guard_props) if p]
    for coll, path_prop in collections:
        rows: "list[tuple[str, str]]" = []
        try:
            for obj in iter_class(
                coll, call_site,
                return_properties=[path_prop, *wanted],
            ):
                props = getattr(obj, "properties", None) or {}
                raw = str(props.get(path_prop) or "")
                result.rows_listed += 1
                if not raw:
                    continue
                if source_prop and not source_is_owned(
                        props.get(source_prop), sources, strict=strict):
                    continue
                rel = rel_posix(raw, root)
                if rel is None:  # outside this root: never judged from here
                    continue
                if leave_alone is not None and leave_alone(rel):
                    continue
                if row_guard is not None and not row_guard(props):
                    # Counted as indexed (it is evidence the root is the
                    # right one) but never judged.
                    indexed.add(rel)
                    guarded.add(rel)
                    continue
                rows.append((str(obj.uuid), rel))
                indexed.add(rel)
        except CursorUndeterminable:
            result.unreadable.append(str(getattr(coll, "name", "?")))
            continue
        plan.append((coll, rows))

    result.distinct_paths = len(indexed)
    if empty_listing and indexed:
        result.outcome = "zero_listing"
        return result
    absent = indexed - set(present(indexed))
    result.absent_paths = len(absent)
    if absent and absent == indexed:
        result.outcome = "all_paths_missing"
        return result
    absent -= guarded
    by_rule = {rel for rel in absent if ignored(rel)} if ignored is not None else set()
    result.ignored_paths = len(by_rule)
    absent -= by_rule
    if tracked is not None:
        kept = {rel for rel in absent if rel in tracked}
        result.kept_committed = len(kept)
        absent -= kept
    memo: "dict[str, bool]" = {}
    hidden = {rel for rel in absent if under_unlistable_dir(root, rel, memo)}
    result.kept_unlistable = len(hidden)
    absent = (absent - hidden) | by_rule
    for coll, rows in plan:
        doomed = [(uid, rel) for uid, rel in rows if rel in absent]
        if not doomed:
            continue
        try:
            deleted, failures = deleter(coll, doomed)
        except Exception:  # noqa: BLE001 — one collection never wedges the rest
            deleted, failures = 0, len(doomed)
        result.deleted += deleted
        result.failures += failures
        if by_rule and deleted:
            from vco_lib.codegraph_left_out import note

            note(str(getattr(coll, "name", "")),
                 [(root.as_posix(), rel) for _uid, rel in doomed if rel in by_rule])
    if result.unreadable or result.failures:
        result.outcome = "partial"
    return result


def reconcile_collections(
    collections: "Sequence[tuple[Any, str]]",
    repo_root: Path,
    *,
    reachable: Optional[Callable[[str], bool]] = None,
    committed: Callable[[Path], "tuple[str, Optional[set[str]]]"] = committed_tree,
) -> ReconcileResult:
    """The PRIMARY root through :func:`reconcile_core` with a disk probe as
    the present set (``reachable`` is a test seam; default
    :func:`path_reachable_on_disk`, fail-safe toward keeping). Used when no
    analyzer listing is available; the scheduled sweep lists through the
    analyzer (:func:`reconcile_root`)."""
    root = Path(repo_root)
    probe = reachable or (lambda p: path_reachable_on_disk(p, root))
    return reconcile_core(
        collections, root, present=lambda idx: {p for p in idx if probe(p)},
        sources=primary_sources(root), strict=False, committed=committed,
    )


def reconcile_root_collections(
    collections: "Sequence[tuple[Any, str]]",
    repo_root: Path,
    *,
    lister: Callable[[Path], Iterable[str]],
    strict: bool = True,
    committed: Callable[[Path], "tuple[str, Optional[set[str]]]"] = committed_tree,
    deleter: Callable[[Any, "list[tuple[str, str]]"], "tuple[int, int]"] = _delete_rows_by_id,
    leave_alone: Optional[Callable[[str], bool]] = None,
) -> ReconcileResult:
    """ONE root through :func:`reconcile_core`, the present set being the
    ANALYZER'S OWN file listing (``lister``): a file that vanished, moved,
    was renamed or left the analyzer's view loses its rows — unless, in a git
    work tree, it is still committed (kept until the deleting commit is
    caught up); unchanged files are never re-embedded. ``strict`` (default) = an extra root; the primary
    passes ``False`` so its unstamped legacy rows are judged too.

    The listing is taken BEFORE any collection is read: a missing root is
    never listed, and a listing that raised authorises nothing
    (``listing_unreadable``). Reusable for any path-keyed collection family.
    """
    root = Path(repo_root)
    if not root_holds_entries(root):
        return ReconcileResult("root_missing")
    try:
        listed = lister(root)
        if isinstance(listed, AnalyzerFileSnapshot):
            listed = listed.paths
        current = {rel for raw in listed if (rel := rel_posix(str(raw), root)) is not None}
    except Exception:  # noqa: BLE001 — an undeterminable current set authorises nothing
        return ReconcileResult("listing_unreadable", unreadable=["file_listing"])
    return reconcile_core(
        collections, root, present=lambda idx: idx & current,
        sources=primary_sources(root), strict=strict, committed=committed,
        deleter=deleter, empty_listing=not current, leave_alone=leave_alone,
        ignored=lambda rel: path_is_ignored(rel, root=root),
    )


def reconcile_walked_roots(
    analyzer: Any,
    source_roots: "Sequence[Path]",
    current_paths_by_root: "dict[str, set[str]]",
    language: Optional[str],
) -> "dict[str, Any]":
    """The end of an unscoped analyzer walk (full OR incremental): one
    :func:`reconcile_root_collections` per walked root over the files the
    walk's OWN finders discovered BEFORE the incremental filter, so unchanged
    files are neither re-parsed, re-embedded nor mistaken for deleted ones.

    A language-filtered walk judges nothing (it did not list every file).
    ``.claude/**`` rows are judged only when the walk's ``.claude`` flag was
    EXPLICIT (``analyzer.index_dot_claude_explicit``, v0.2.111 H4): a bare or
    autodetected run does not know the launcher's per-project choice, and an
    opted-in project's ``.claude`` rows must never fall to a guess. No
    parser or embedding call happens here. Unreadable/failed collections are
    folded into the analyzer's ``_prune_failures`` (the partial-build
    accounting); a guarded refusal is reported, never counted as a failure
    (the safe leave-alone direction). Returns the ``stats`` keys to merge.
    """
    from vco_lib.codegraph_deleted_files import FILE_ANCHORED_COLLECTIONS

    totals: "dict[str, Any]" = {
        "path_reconcile_deleted": 0, "path_reconcile_failures": 0,
        "path_reconcile_outcomes": {},
    }
    if language is not None or not source_roots:
        return totals
    targets = [
        (getattr(analyzer, attr, None), prop)
        for attr, prop in FILE_ANCHORED_COLLECTIONS
        if getattr(analyzer, attr, None) is not None
    ]
    primary_strict = bool(getattr(analyzer, "_strict_source", False))
    guessed = not bool(getattr(analyzer, "index_dot_claude_explicit", False))
    for n, source_root in enumerate(source_roots):
        key = Path(source_root).as_posix()
        paths = current_paths_by_root.get(key, set())
        try:
            res = reconcile_root_collections(
                targets, Path(source_root), lister=lambda _root, p=paths: p,
                strict=primary_strict or n > 0,  # extras never judge unstamped rows
                leave_alone=is_dot_claude if guessed else None,
            )
        except Exception as exc:  # noqa: BLE001 — cleanup never wedges the walk
            print(f"⚠️  path-reconcile failed for {key}: {exc}", file=sys.stderr)
            totals["path_reconcile_failures"] += 1
            totals["path_reconcile_outcomes"][key] = "error"
            continue
        totals["path_reconcile_deleted"] += res.deleted
        totals["path_reconcile_failures"] += res.failures + len(res.unreadable)
        totals["path_reconcile_outcomes"][key] = res.outcome
        if res.deleted or res.failures or res.outcome != "ok":
            print(f"   🧹 {res.line()} root={key}")
    if totals["path_reconcile_failures"]:
        analyzer._prune_failures = (
            int(getattr(analyzer, "_prune_failures", 0) or 0)
            + totals["path_reconcile_failures"])
    return totals


def print_file_listing(root: Path, list_paths: Callable[[], Iterable[Path]]) -> int:
    """The analyzer's ``--list-files`` output: ONE JSON object
    ``{"root", "files": [{"path", "size", "mtime_ns"}]}`` read back by
    :func:`analyzer_file_snapshot`. ``list_paths`` is the analyzer's own
    finders. A finder or stat failure prints the reason and returns 1: an
    undeterminable current set must never authorise a delete."""
    root = Path(root)
    try:
        rows = []
        for path in sorted(set(list_paths())):
            st = path.stat()
            rows.append({"path": path.relative_to(root).as_posix(),
                         "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)})
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"❌ --list-files could not determine the current files: {exc}",
              file=sys.stderr)
        return 1
    print(json.dumps({"root": root.as_posix(), "files": rows}))
    return 0


def _root_stamp(state_dir: Path, root: Path) -> Path:
    from vco_lib.codegraph_root_lock import path_key

    return state_dir / f"codegraph_path_reconcile_{path_key(root.as_posix())}.ts"


def reconcile_root(
    project_name: str,
    root: str,
    *,
    analyzer: str,
    python: str,
    state_dir: Optional[Path] = None,
    force: bool = False,
    strict: bool = True,
    index_dot_claude: Optional[bool] = False,
    snapshot: Optional[AnalyzerFileSnapshot] = None,
    open_collections: Optional[Callable[[str], "tuple[Any, Iterable[tuple[Any, str]]]"]] = None,
    now: Callable[[], float] = time.time,
) -> ReconcileResult:
    """Reconcile ``root`` (an extra code folder by default, ``strict``) in
    ``project_name``'s five code collections, listing it through the analyzer
    (or the caller's ``snapshot``) BEFORE any connection is opened.

    A per-root daily stamp is the cost gate, checked before the listing. It
    is written ONLY for a complete zero-failure ``ok`` sweep; every refusal or
    partial result stays owed. ``force`` ignores it. The client always closes.
    """
    path = Path(root)
    stamp = _root_stamp(state_dir, path) if state_dir is not None else None
    if stamp is not None and not force:
        try:
            last = float(stamp.read_text(encoding="utf-8").strip())
            t = now()
            if last <= t and t - last < INTERVAL_SECONDS:
                return ReconcileResult("not_due")
        except (OSError, ValueError):
            pass
    if not root_holds_entries(path):
        return ReconcileResult("root_missing")
    try:
        current = snapshot or analyzer_file_snapshot(
            python, analyzer, root, index_dot_claude=index_dot_claude,
        )
    except Exception:  # noqa: BLE001 — no listing, no connection and no delete
        return ReconcileResult("listing_unreadable", unreadable=["file_listing"])
    client = None
    try:
        try:
            opener = open_collections or _open_collections
            client, collections = opener(project_name)
        except Exception:  # noqa: BLE001 — Weaviate unavailable stays owed
            return ReconcileResult("unreachable")
        result = reconcile_root_collections(
            list(collections), path, lister=lambda _root: current.paths, strict=strict,
        )
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
    if (
        stamp is not None and result.outcome == "ok" and not result.failures
        and not result.unreadable
    ):
        try:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(str(int(now())), encoding="utf-8")
        except OSError:
            pass
    return result


def delete_source_collection(
    coll: Any,
    path_prop: str,
    project_source: str,
    *,
    narrow_filter: Any = None,
) -> "tuple[int, int]":
    """The whole-source lifecycle delete used by the orphan core's sibling,
    ``codegraph_source_purge``. Keeping this tiny adapter here makes the root
    reconcile module the one home for root-scoped deletion while the token-safe
    per-row decision remains in ``codegraph_resync``.
    """
    from vco_lib import codegraph_resync as cr

    return cr.delete_file_rows_exact(
        coll, path_prop, lambda _raw_path, _props: True,
        project_source=project_source,
        log_prefix="gone-extra purge",
        narrow_filter=narrow_filter,
    )


def due(state_dir: Path, now: float) -> bool:
    """True when no completed run is recorded within :data:`INTERVAL_SECONDS`.
    A stamp in the future reads as no stamp."""
    try:
        last = float((state_dir / STAMP_NAME).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return True
    return last > now or now - last >= INTERVAL_SECONDS


def _stamp(state_dir: Path, now: float) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / STAMP_NAME).write_text(str(int(now)), encoding="utf-8")
    except OSError:
        pass


def _open_collections(prefix: str) -> "tuple[Any, list[tuple[Any, str]]]":
    """Connect and return ``(client, [(collection, path_prop), …])`` for the
    classes of ``prefix`` that exist."""
    from vco_lib.weaviate_helpers import connect_v4

    client = connect_v4()
    out = []
    for base, prop in FILE_ANCHORED:
        name = f"{prefix}_{base}"
        if client.collections.exists(name):
            out.append((client.collections.get(name), prop))
    return client, out


def reconcile_if_due(
    project_root: str,
    prefix: str,
    state_dir: Path,
    log: Callable[[str], None],
    *,
    now: Callable[[], float] = time.time,
    open_collections: Callable[[str], "tuple[Any, Iterable[tuple[Any, str]]]"] = _open_collections,
    slot: Optional[Callable[[], Any]] = None,
    analyzer: Optional[str] = None,
    python: Optional[str] = None,
) -> str:
    """Run the reconciliation for ``project_root`` when it is due. Returns the
    outcome (``not_due``, ``slot_busy``, ``busy``, ``unreachable`` or a
    :class:`ReconcileResult` outcome). Never raises."""
    from vco_lib import codegraph_root_lock as root_lock

    t = now()
    if not due(state_dir, t):
        return "not_due"
    def _machine_slot() -> Any:
        from vco_lib.atomic import bulk_slot_dir, machine_slot_count, try_machine_slot

        return try_machine_slot(bulk_slot_dir(), slots=machine_slot_count())

    take_slot = slot if slot is not None else _machine_slot
    with take_slot() as held:
        if held is None:
            log("path-reconcile: every machine-wide bulk slot is busy; retried at the next catch-up")
            return "slot_busy"
        lock = root_lock.acquire(state_dir, root_lock.path_key(str(Path(project_root).resolve())), log=log)
        if lock is None:
            log("path-reconcile: another analyzer run holds the checkout lock; retried at the next catch-up")
            return "busy"
        client = None
        try:
            try:
                client, collections = open_collections(prefix)
            except Exception as exc:  # noqa: BLE001 — Weaviate down: nothing stamped
                log(f"path-reconcile: Weaviate unreachable ({type(exc).__name__}: {exc}); nothing stamped")
                return "unreachable"
            started = time.monotonic()
            if analyzer and python:
                # The analyzer's own listing of the PRIMARY root: a file that
                # left its view goes too. `.claude` is LISTED (a superset): the
                # per-project `.claude` setting lives in the launcher, so this
                # background sweep never deletes rows a walk deliberately made.
                res = reconcile_root_collections(
                    list(collections), Path(project_root), strict=False,
                    lister=lambda r: analyzer_file_snapshot(
                        python, analyzer, str(r), index_dot_claude=True).paths,
                )
            else:  # no analyzer path given: the disk-existence present set
                res = reconcile_collections(list(collections), Path(project_root))
            if res.outcome not in ("partial", "unreachable", "listing_unreadable") and not res.unreadable:
                _stamp(state_dir, t)
            log(f"{res.line()} s={time.monotonic() - started:.1f} prefix={prefix}")
            return res.outcome
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
            root_lock.release(lock)
