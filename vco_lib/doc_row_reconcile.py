# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Removed, moved and archived files leave Weaviate (v0.2.111, context-index lane).

Two callers of the ONE orphan core,
:func:`vco_lib.codegraph_path_reconcile.reconcile_core` — no second deletion
path is written here; this module only decides each caller's PRESENT set:

* :func:`sweep_development_collection` — the Development collection's orphan
  sweep, run at the end of every docs walk (``kg-sync --all`` /
  ``--all-docs``). The present set is
  :func:`vco_lib.dev_doc_index.indexable_listing`: a row whose file was
  deleted, moved out of the indexed folders, moved into an ``archive/``
  folder or marked ``status: archived`` is removed. Before v0.2.111 nothing
  removed such rows (the only orphan sweep walked the KG collection).

* :func:`remove_archived_move_rows` — the "moved into an archive folder"
  case, for the KG collection and the Development collection alike. When a
  sync meets an ARCHIVED file it deletes the rows stored under that file's
  own path; the rows stored under the path it had BEFORE the move were left
  behind until a confirmation-gated sweep. Here an absent path is judged
  only when the move is EXPLAINED: its file name equals an archived file's
  name, or is that name's tail after a ``-`` / ``_`` prefix (the
  date-prefixed archive convention, ``2026-12-10-plan.md`` for ``plan.md``).
  Every other missing file keeps the existing behaviour — for the KG, the
  clean-walk prune and the confirmation-gated maintenance sweep.

Guards are the core's (each tested there): a missing or empty root deletes
nothing; a listing in which EVERY indexed path is absent deletes nothing;
an absent path under an empty or unreadable directory is kept; a class
whose listing is undeterminable authorises no delete. These collections
follow the WORKING TREE (the sync is edit-time), so the core's
committed-tree rule (keep a path HEAD still has) is switched off here — a
file deleted from disk leaves the index now, not when its deletion is
committed.

The collection must be this project's own: callers pass the registered-owner
verdict (:func:`vco_lib.collection_repair.collection_owner_refusal`), and on
a collection that is ALSO the shared KG (the orchestrator root) the KG
archive-move cleanup additionally requires the row's ``content_hash`` to
equal an archived file's, so a sibling project's shared row with the same
file name is never touched.
"""
from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Set

from vco_lib.codegraph_path_reconcile import NOT_GIT, ReconcileResult, reconcile_core
from vco_lib.codegraph_row_classify import path_reachable_on_disk
from vco_lib.kg_node_status import is_archived_path


def _working_tree(_root: Path) -> "tuple[str, None]":
    """The committed-tree verdict for an edit-time index: "not git" — the
    working tree is the truth (see the module docstring)."""
    return NOT_GIT, None


def sweep_development_collection(
    coll: Any,
    project_root: Path,
    *,
    listing: Optional[Callable[[Path], Set[str]]] = None,
) -> ReconcileResult:
    """Remove every Development-collection row whose ``file_path`` is not in
    the project's indexable listing. ``listing`` is a test seam (default
    :func:`vco_lib.dev_doc_index.indexable_listing`); a listing that raises
    deletes nothing (``listing_unreadable``)."""
    from vco_lib import dev_doc_index

    root = Path(project_root)
    try:
        present = (listing or dev_doc_index.indexable_listing)(root)
    except Exception:  # noqa: BLE001 - an undeterminable listing authorises nothing
        return ReconcileResult("listing_unreadable", unreadable=["doc_listing"])
    return reconcile_core(
        [(coll, "file_path")], root,
        present=lambda idx: idx & present,
        sources=set(), strict=False, source_prop=None,
        committed=_working_tree, empty_listing=not present,
        call_site="dev_doc_orphan_sweep",
    )


def name_explains_move(rel: str, archived_names: Iterable[str]) -> bool:
    """True when the file name of ``rel`` matches an archived file's name:
    equal, or its tail after a ``-`` / ``_`` prefix."""
    name = posixpath.basename(rel.replace("\\", "/"))
    if not name:
        return False
    for archived in archived_names:
        if archived == name or archived.endswith("-" + name) \
                or archived.endswith("_" + name):
            return True
    return False


def remove_archived_move_rows(
    coll: Any,
    project_root: Path,
    archived_rels: Iterable[str],
    *,
    require_hashes: Optional[Set[str]] = None,
    reachable: Optional[Callable[[str], bool]] = None,
) -> ReconcileResult:
    """Delete the rows of files that MOVED into an archive folder.

    ``archived_rels`` are the project-relative paths of archived files the
    sync just met. A row is removed when its path is absent from disk, is
    not itself under an archive segment, and its file name is explained by
    one of the archived files (:func:`name_explains_move`). With
    ``require_hashes`` (the shared-identity KG) the row's ``content_hash``
    must also be one of them. ``reachable`` is a test seam."""
    root = Path(project_root)
    names = {posixpath.basename(r.replace("\\", "/")) for r in archived_rels}
    names.discard("")
    if not names:
        return ReconcileResult("nothing_archived")
    probe = reachable or (lambda rel: path_reachable_on_disk(rel, root))

    def _present(indexed: Set[str]) -> Set[str]:
        out = set()
        for rel in indexed:
            if is_archived_path(rel)[0] or not name_explains_move(rel, names):
                out.add(rel)  # not an explained move: never judged here
            elif probe(rel):
                out.add(rel)  # the file is still there
        return out

    guard: "Optional[Callable[[dict], bool]]" = None
    guard_props: "tuple[str, ...]" = ()
    if require_hashes is not None:
        hashes = {h for h in require_hashes if h}
        guard_props = ("content_hash",)

        def _hash_matches(props: dict) -> bool:
            return str(props.get("content_hash") or "") in hashes

        guard = _hash_matches

    return reconcile_core(
        [(coll, "file_path")], root,
        present=_present, sources=set(), strict=False, source_prop=None,
        committed=_working_tree, row_guard=guard, guard_props=guard_props,
        call_site="archived_move_cleanup",
    )


__all__ = [
    "name_explains_move",
    "remove_archived_move_rows",
    "sweep_development_collection",
]
