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
  only when the move is EXPLAINED (:func:`move_explained`): an archived file
  sits in an archive folder (``archive`` / ``.archive`` / ``_archive``)
  directly inside the absent path's OWN folder, under the same file name or
  that name behind a ``-`` / ``_`` prefix (the date-prefixed archive
  convention, ``2026-12-10-plan.md`` for ``plan.md``). A same-named file in
  any other folder explains nothing. Every other missing file keeps the
  existing behaviour — for the KG, the clean-walk prune and the
  confirmation-gated maintenance sweep.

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

import os
import posixpath
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Set

from vco_lib.codegraph_path_reconcile import NOT_GIT, ReconcileResult, reconcile_core, rel_posix
from vco_lib.codegraph_row_classify import path_reachable_on_disk
from vco_lib.git_meta import run_git_binary
from vco_lib.kg_node_status import ARCHIVE_DIR_SEGMENTS, LIVE_STATUS_VALUES, is_archived_path


def _working_tree(_root: Path) -> "tuple[str, None]":
    """The committed-tree verdict for an edit-time index: "not git" — the
    working tree is the truth (see the module docstring)."""
    return NOT_GIT, None


#: :func:`sweep_development_collection`'s outcome when the docs folder is
#: not positively the project's persisted choice (nothing is deleted).
DOCS_ROOT_UNRESOLVED = "docs_root_unresolved"


def sweep_development_collection(
    coll: Any,
    project_root: Path,
    *,
    listing: Optional[Callable[[Path], Set[str]]] = None,
    env: Optional[Mapping[str, str]] = None,
    log: Optional[Callable[[str], None]] = None,
) -> ReconcileResult:
    """Remove every Development-collection row whose ``file_path`` is not in
    the project's indexable listing. ``listing`` is a test seam (default
    :func:`vco_lib.dev_doc_index.indexable_listing`); a listing that raises
    deletes nothing (``listing_unreadable``).

    The present set depends on WHICH folder is the docs root
    (``DEV_DOCS_ROOT``): when :func:`vco_lib.dev_doc_index.resolve_docs_root`
    cannot positively resolve it to the project's persisted choice, nothing
    is deleted (:data:`DOCS_ROOT_UNRESOLVED`) and ``log`` receives one line
    naming why. ``env`` defaults to ``os.environ``."""
    from vco_lib import dev_doc_index

    root = Path(project_root)
    resolved = dev_doc_index.resolve_docs_root(root, env)
    if resolved.folder is None:
        if log is not None:
            log(f"docs orphan sweep skipped, nothing deleted: the docs folder is "
                f"not positively resolved ({resolved.reason})")
        return ReconcileResult(DOCS_ROOT_UNRESOLVED, unreadable=["docs_root"])
    pinned_env = dict(os.environ if env is None else env)
    pinned_env[dev_doc_index.DOCS_ROOT_ENV] = resolved.folder
    try:
        present = (listing or (lambda r: dev_doc_index.indexable_listing(
            r, pinned_env)))(root)
    except Exception:  # noqa: BLE001 - an undeterminable listing authorises nothing
        return ReconcileResult("listing_unreadable", unreadable=["doc_listing"])
    return reconcile_core(
        [(coll, "file_path")], root,
        present=lambda idx: idx & present,
        sources=set(), strict=False, source_prop=None,
        committed=_working_tree, empty_listing=not present,
        call_site="dev_doc_orphan_sweep",
    )


def move_explained(rel: str, archived_rels: Iterable[str]) -> bool:
    """True when one of ``archived_rels`` is where ``rel`` was archived to:
    ``<rel's folder>/<archive segment>/<name>``, ``<name>`` being ``rel``'s
    file name or that name behind a ``-`` / ``_`` prefix."""
    rel = rel.replace("\\", "/")
    folder, name = posixpath.split(rel)
    if not name:
        return False
    for archived in archived_rels:
        a_dir, a_name = posixpath.split(archived.replace("\\", "/"))
        a_parent, a_seg = posixpath.split(a_dir)
        if a_seg not in ARCHIVE_DIR_SEGMENTS or a_parent != folder:
            continue
        if a_name == name or a_name.endswith("-" + name) \
                or a_name.endswith("_" + name):
            return True
    return False


_STATUS_LINE = re.compile(
    r"^status:[ \t]*['\"]?(?:archived|deprecated|superseded)['\"]?[ \t]*$",
    re.MULTILINE | re.IGNORECASE)
_STATUS_LINE_WITH_EOL = re.compile(_STATUS_LINE.pattern + r"\n?",
                                   re.MULTILINE | re.IGNORECASE)


def archived_node_hashes(text: str,
                         prior_texts: Iterable[Optional[str]] = ()) -> Set[str]:
    """The ``content_hash`` values a row of this ARCHIVED node's own content
    can carry (:func:`vco_lib.knowledge_residue.content_signature_excluding_updated`,
    the hash every KG row stores): the archived text itself (a file moved
    into an archive folder unchanged) and the text before its frontmatter
    ``status`` was set to an archived value — the line absent, or any LIVE
    status (:data:`vco_lib.kg_node_status.LIVE_STATUS_VALUES`: ``active``,
    ``idea``, ``draft``, …) — the content the last sync embedded.

    ``prior_texts`` (v0.2.111 round 3, A2-L1) are earlier texts of THIS node
    that this project provably had — :func:`committed_text`, the last
    committed version at its path (or at its pre-move path) — so a node
    archived AND edited in the same change is still recognised; each one
    contributes the same set (a ``None`` is skipped). A row with any other
    hash is not provably this node's (a sibling project's ``scope: shared``
    row at the same path), and is never removed by it."""
    from vco_lib.knowledge_residue import content_signature_excluding_updated as sig

    out: Set[str] = set()
    for one in (text, *prior_texts):
        if one is None:
            continue
        out.add(sig(one))
        if not one.lstrip().startswith("---"):
            continue
        head, sep, rest = one.partition("---")
        front, sep2, body = rest.partition("---")
        if sep and sep2 and _STATUS_LINE.search(front):
            removed = _STATUS_LINE_WITH_EOL.sub("", front, count=1)
            out.add(sig(head + sep + removed + sep2 + body))
            for live in sorted(LIVE_STATUS_VALUES):
                swapped = _STATUS_LINE.sub(f"status: {live}", front, count=1)
                out.add(sig(head + sep + swapped + sep2 + body))
    return out


def committed_text(project_root: Path, rel: str) -> Optional[str]:
    """The text of ``rel`` (project-relative) in this project's last commit
    (``git show HEAD:./<rel>``), read the way the sync reads a node (UTF-8,
    universal newlines), or ``None`` — not a git checkout, not committed, not
    UTF-8, or git could not run. Content this project provably had at that
    path: :func:`archived_node_hashes`' ``prior_texts``."""
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel or rel.startswith("../") or "/../" in rel:
        return None
    rc, out, _err = run_git_binary(Path(project_root), ["show", f"HEAD:./{rel}"])
    if rc != 0:
        return None
    try:
        text = out.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def remove_archived_move_rows(
    coll: Any,
    project_root: Path,
    archived_rels: Iterable[str],
    *,
    require_hashes: Optional[Set[str]] = None,
    prior_text: Optional[Callable[[str], Optional[str]]] = None,
    reachable: Optional[Callable[[str], bool]] = None,
) -> ReconcileResult:
    """Delete the rows of files that MOVED into an archive folder.

    ``archived_rels`` are the project-relative paths of archived files the
    sync just met. A row is removed when its path is absent from disk, is
    not itself under an archive segment, and its file name is explained by
    one of the archived files (:func:`move_explained`). With
    ``require_hashes`` (the shared-identity KG, and the shared collection)
    the row's ``content_hash`` must also be one of them — or, with
    ``prior_text`` (v0.2.111 round 3: the shared collection passes
    :func:`committed_text`), one of :func:`archived_node_hashes` of the text
    ``prior_text(<row path>)`` returns: what this project last had at the
    pre-move path, for a node moved AND edited. ``reachable`` is a test
    seam."""
    root = Path(project_root)
    archived = sorted({r.replace("\\", "/") for r in archived_rels if r})
    if not archived:
        return ReconcileResult("nothing_archived")
    probe = reachable or (lambda rel: path_reachable_on_disk(rel, root))

    def _present(indexed: Set[str]) -> Set[str]:
        out = set()
        for rel in indexed:
            if is_archived_path(rel)[0] or not move_explained(rel, archived):
                out.add(rel)  # not an explained move: never judged here
            elif probe(rel):
                out.add(rel)  # the file is still there
        return out

    guard: "Optional[Callable[[dict], bool]]" = None
    guard_props: "tuple[str, ...]" = ()
    if require_hashes is not None:
        hashes = {h for h in require_hashes if h}
        guard_props = ("content_hash",)
        prior_hashes: "dict[str, Set[str]]" = {}

        def _prior(raw: str) -> Set[str]:
            rel = rel_posix(raw, root) if raw else None
            if prior_text is None or rel is None:
                return set()
            if rel not in prior_hashes:
                prior = prior_text(rel)
                prior_hashes[rel] = (archived_node_hashes(prior)
                                     if prior is not None else set())
            return prior_hashes[rel]

        def _hash_matches(props: dict) -> bool:
            got = str(props.get("content_hash") or "")
            if not got:
                return False
            return got in hashes or got in _prior(str(props.get("file_path") or ""))

        guard = _hash_matches

    return reconcile_core(
        [(coll, "file_path")], root,
        present=_present, sources=set(), strict=False, source_prop=None,
        committed=_working_tree, row_guard=guard, guard_props=guard_props,
        call_site="archived_move_cleanup",
    )


__all__ = [
    "DOCS_ROOT_UNRESOLVED",
    "archived_node_hashes",
    "committed_text",
    "move_explained",
    "remove_archived_move_rows",
    "sweep_development_collection",
]
