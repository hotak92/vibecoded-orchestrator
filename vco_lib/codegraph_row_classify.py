# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""ONE row-level convergence classifier for code-graph rows (v0.2.75 P1b).

Why this module exists
----------------------
The resync owed-probe (``vco_lib/codegraph_resync.py::_count_stale_in_collection``)
and the analyzer's orphan-clear predicate
(``templates/scripts/analyze_code_graph.py::_build_stale_file_set``) each grew
their own partial notion of "which stale rows can a re-walk actually
converge?". Every class the two disagreed on became an IMMORTAL convergence
loop: the probe counted the row as owed forever while nothing could ever
re-stamp or delete it, so every ``install.py --update`` re-triggered a
whole-repo resync. Live-confirmed immortal classes:

* **pathless rows** in the file-anchored collections (empty/missing
  ``path``/``file_path``): the stale-file set skipped them (``if fp:``) and
  the orphan-clear kept them (``if not raw_path: return False``) — never
  re-walked, never purged, counted owed forever.
* **ignore-set rows whose file still exists** (e.g. a ``target/`` or
  ``coverage/`` file indexed before the walk exclusions shipped): reachable
  on disk → kept and counted, but the walk never descends there → never
  re-stamped.

This module is the single source of truth for that decision:
:func:`classify_row` returns ``"owed"`` / ``"not_owed"`` / ``"purgeable"``
and BOTH consumers route through it by IMPORT.

Sharing mechanism (X-1 / v0.2.76 — direct import, ruling #1)
-----------------------------------------------------------
``analyze_code_graph.py`` is a TEMPLATE script copied into user projects'
``.claude/scripts/``, but it runs via the VCO install venv (the
``code-graph-analyze`` wrapper resolves it), into which ``vco_lib`` is
editable-installed on every healthy install. So the analyzer IMPORTS these
functions directly and LOUD-FAILS if the import fails (a broken install). The
byte-identical MUST-MATCH mirror it used to carry is GONE;
``tests/test_codegraph_row_classify_parity.py`` now asserts the analyzer's
``classify_row`` IS this module's object (import, not copy) and value-compares
the shared constants against the analyzer's own walk-table derivation.

The vectorless / rev-0 ruling (documented decision, v0.2.75)
------------------------------------------------------------
Rows with ``embed_revision == 0`` (vectorless sentinel R-2, or the R-3
module-row invalidation stamp) are classified **owed** when reachable and
non-ignored: a re-walk CAN heal them (the per-file gate already re-walks
rev-0 files — verified in source; the live pair that never healed was a
deterministic PowerShell parser crash, fixed alongside this module, NOT a
gate bug). They follow the same purgeable rules as any other stale row when
pathless / ignored / unreachable. No special-casing by value: ``0`` is simply
"not the current revision".
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any, Mapping, Optional

from vco_lib.codegraph_ignore_file import rules_for
from vco_lib.codegraph_source_filter import exclusion_reason

__all__ = [
    "ignore_dirs",
    "ADDED_PARTS",
    "CODEGRAPH_IGNORE_PARTS",
    "CODEGRAPH_SKIP_SUFFIXES",
    "TRANSIENT_STATE_MARKER",
    "classify_row",
    "is_deleted_primary_row",
    "path_is_ignored",
    "path_reachable_on_disk",
    "root_holds_entries",
]

# ---------------------------------------------------------------------------
# The ONE set of folder names left out by default, for every language (v0.2.113:
# the analyzer imports it; before, it kept its own tables that had to match).
# One set and not one per language: per-language sets made the walk and the
# row checks disagree (a `.py` under `coverage/` was indexed and pruned in
# turn). Accepted cost: first-party scripts in a top-level `bin/` are left out;
# a project brings such a folder back with a `!` line in its `.vcoignore`
# (vco_lib.codegraph_ignore_file).
#
# Sibling of the Rust language-detection list
# `launcher/src-tauri/src/commands/codegraph.rs::ignored_dirs()`; the documented
# delta is pinned by tests/test_codegraph_row_classify_parity.py.
# ---------------------------------------------------------------------------
#
# ADDED_PARTS: third-party code kept in the tree (owner ruling 2026-11-17: left
# out by default), new in v0.2.113. A project whose graph had entries there is
# told once (vco_lib.codegraph_left_out). The names, one by one: `vendored` and
# the `third_party` spellings say themselves that the code is someone else's;
# the folders of bower, jspm, Carthage, yarn, pnpm, setuptools, nox and vcpkg's
# install tree carry names only the tool gives. `Pods`, `vcpkg` and `_deps` are
# ordinary names too, so they need a manifest beside them
# (codegraph_source_filter.NEEDS_MANIFEST).
ADDED_PARTS: frozenset = frozenset({
    'vendored', 'third_party', 'third-party', 'thirdparty', 'ThirdParty',
    '3rdparty', '3rd_party', 'bower_components', 'jspm_packages',
    'Pods', 'Carthage', 'vcpkg', 'vcpkg_installed', '_deps',
    '.yarn', '.pnpm-store', '.eggs', '.nox',
})
CODEGRAPH_IGNORE_PARTS: frozenset = ADDED_PARTS | frozenset({
    # Version-control internals
    '.git', '.svn', '.hg',
    # Python virtualenv variants
    '.venv', 'venv', 'env', '.env',
    'virtualenv', '.tox', 'site-packages',
    # Python build / cache artefacts
    '__pycache__', '.pytest_cache',
    # Generic build outputs
    'build', 'dist', 'out',
    # JS/TS dependency cache
    'node_modules',
    # git-worktree containers
    'worktrees', '.wt',
    # JS/TS framework codegen + cache dirs
    '.svelte-kit', '.next', '.nuxt', '.cache', '.parcel-cache', '.turbo',
    '.angular',
    # Language-extras union (previously applied per-language only):
    'vendor',            # go / ruby / js / ts vendored deps
    'target',            # rust / maven build output
    '.gradle',           # gradle
    '.bundle',           # ruby bundler cache
    'obj', 'bin', '.vs', # .NET / VS workspace artefacts
    'coverage',          # js/ts test-coverage reports
})


def ignore_dirs(*, index_dot_claude: bool) -> frozenset:
    """The default folder names for one root: ``.claude`` joins them unless
    the project indexes it (the orchestrator root's is first-party source)."""
    if index_dot_claude:
        return CODEGRAPH_IGNORE_PARTS
    return CODEGRAPH_IGNORE_PARTS | frozenset({'.claude'})


#: Build-output / config / type-stub filename suffixes. MUST MATCH the union
#: of analyze_code_graph.py::_JS_SKIP_SUFFIXES + _TS_SKIP_SUFFIXES.
CODEGRAPH_SKIP_SUFFIXES: tuple = (
    '.min.js', '.bundle.js', '.chunk.js', '.config.js', '.config.mjs',
    '.d.ts', '.bundle.ts', '.chunk.ts', '.config.ts', '.config.mts',
)

#: Exact substring identifying orchestrator transient-scratch rows — MUST
#: match ``migrations/codegraph_collection/6_to_7.py::_TRANSIENT_MARKER``.
#: Paths are stored ``as_posix()`` on every OS, so forward slashes always
#: match. Purgeable regardless of revision or source (the marker itself is
#: the proof — orchestrator scratch is never legitimate code).
TRANSIENT_STATE_MARKER: str = ".claude/state/"


# These classifier functions are the SSOT. X-1 / v0.2.76 (ruling #1): the
# analyzer template IMPORTS them from here (loud-fail on a broken install) —
# there is no byte-identical mirror to keep in sync any more. Edit here only.
def path_is_ignored(file_path: str, *, index_dot_claude: bool = True,
                    root: "Path | str | None" = None) -> bool:
    """True when a stored row path is one the walk of ``root`` leaves out NOW:
    :func:`vco_lib.codegraph_source_filter.exclusion_reason`, the decision the
    walk itself makes, over the default folders and file names and (with
    ``root``, the folder the path is relative to) its ``.vcoignore``.

    Path-PART match (not substring) for directories — ``my_vendor_tools/x.py``
    is NOT ignored; ``vendor/x.py`` is.
    """
    parts = tuple(p for p in str(file_path or "").replace("\\", "/").split("/") if p)
    if not parts:
        return False
    return exclusion_reason(
        parts, ignore_dirs(index_dot_claude=index_dot_claude),
        rules_for(root) if root else None, CODEGRAPH_SKIP_SUFFIXES) is not None


def root_holds_entries(repo_root: "Path") -> bool:
    """True only when ``repo_root`` is a directory holding at least one entry.

    The precondition of every "this file was deleted" verdict: an unmounted
    drive's mount point, a missing folder or an empty checkout makes every
    path ``ENOENT``, and a walk that found nothing is not evidence that
    anything was deleted. Any OS error is "cannot tell" → False.
    """
    try:
        with os.scandir(repo_root) as it:
            return next(it, None) is not None
    except (OSError, ValueError):
        return False


def path_reachable_on_disk(rel_or_abs_path: str, repo_root: "Path") -> bool:
    """True when ``rel_or_abs_path`` resolves to a real on-disk file INSIDE
    ``repo_root`` (mirrors ``install.py::_path_resolves_on_disk`` safety).

    Fail-SAFE toward KEEPING data: an empty path, or ANY OS/value error while
    probing (NUL bytes, invalid chars, unreadable segment), returns ``True``
    ("treat as exists"). Only a determinate "resolved fine and is genuinely
    absent, or resolved fine and escapes the root" yields ``False`` —
    uncertainty must never authorise a delete, and on the probe side a wrong
    "reachable" only over-counts owed work (conservative, never a wrong
    "converged").

    Presence is probed with an explicit ``os.stat`` (NOT ``Path.exists()``):
    on Python >= 3.13 ``Path.exists()`` swallows ``EACCES``/``ELOOP`` and
    returns ``False``, which would misclassify a permission-denied file as
    genuinely-absent → DELETED → its rows PURGED (the fail-safe above voided).
    ``os.stat`` lets us distinguish "determinately absent" (``ENOENT`` /
    ``ENOTDIR`` → ``False``) from "could not determine" (any other ``OSError``:
    ``EACCES``/``ELOOP``/... → ``True``, fail-safe). Version-independent: the
    ``os.stat`` form has these semantics on every supported Python.

    v0.2.107 (DESTRUCTIVE-03a): a "not reachable" verdict also needs
    :func:`root_holds_entries` — under an empty, missing or non-directory root
    every path is ``ENOENT``, so the answer is "kept". The root is probed only
    on the ``ENOENT`` / ``ENOTDIR`` branch (once per absent path, never per
    live row); a path escaping the root stays ``False`` (a corrupt row). Every deleted-file delete — the analyzer's end-of-walk sweep, the
    classifier orphan-clear, the resync gates' cleanup-owed counts — consults
    this one predicate.
    """
    if not rel_or_abs_path:
        return True
    try:
        root_resolved = repo_root.resolve()
    except (OSError, ValueError):
        return True
    try:
        candidate = (root_resolved / rel_or_abs_path).resolve()
    except (OSError, ValueError):
        return True
    try:
        inside = candidate.is_relative_to(root_resolved)
    except (OSError, ValueError):
        return True
    if not inside:
        return False  # a lexical verdict on a corrupt path, not walk evidence
    try:
        os.stat(candidate)
        return True
    except ValueError:
        # Embedded NUL / invalid path arg reaching the syscall: indeterminate.
        return True
    except OSError as exc:
        # Determinate "genuinely absent" only for ENOENT (no such file) and
        # ENOTDIR (a path component is not a directory) — both mean the file
        # truly is not there. EVERY other errno (EACCES/ELOOP/ENAMETOOLONG/...)
        # is "could not determine" → fail-safe True (keep the data).
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return not root_holds_entries(root_resolved)
        return True


def source_is_owned(
    src: Any, primary_sources: "Optional[set]", *, strict: bool = False,
) -> bool:
    """Does a row's stored ``project_source`` belong to the walked root?

    The ONE ownership rule for every delete that judges rows by source
    (``classify_row``, ``is_deleted_primary_row``, and the entity reconcile in
    ``vco_lib.codegraph_resync``). A non-empty source is owned iff it is in
    ``primary_sources``. An EMPTY source (legacy rows, pre-v0.2.47) is owned
    by a normal walk of the project's primary root — but NOT under ``strict``,
    which the extra-path sync sets (``--as-extra-path``): there the walked
    root is an extra path, and an unstamped row is most likely the PRIMARY
    project's, so it must never be judged (deleted) from this walk.
    """
    s = str(src or "").strip()
    if not s:
        return not strict
    return primary_sources is not None and s in primary_sources


def classify_row(
    props: "Optional[Mapping[str, Any]]",
    repo_root: "Optional[Path]",
    *,
    path_prop: str = "file_path",
    current_revision: int = 1,
    index_dot_claude: bool = True,
    primary_sources: "Optional[set]" = None,
    reachable_fn=None,
    strict_source: bool = False,
) -> str:
    """Classify one code-graph row for convergence purposes.

    ``strict_source`` (v0.2.100, the extra-path sync's ``--as-extra-path``):
    the walked root is an EXTRA path analyzed on its own, so a row with an
    EMPTY ``project_source`` (legacy) cannot be proven to be this root's — it
    is most likely the real primary project's. Such rows, and every row whose
    source is not in ``primary_sources``, classify ``"not_owed"`` FIRST: never
    deleted, never counted, from this walk.

    Returns exactly one of:

    * ``"owed"`` — a reachable, non-ignored stale row: a re-walk of its file
      re-stamps/re-embeds it. The owed-probe counts these; nothing deletes
      them. Includes ``embed_revision == 0`` rows (vectorless sentinel /
      module-row invalidation): the re-walk heals them — see the module
      docstring for the documented ruling.
    * ``"not_owed"`` — leave alone AND don't count: rows already at the
      current revision, and extra-path rows (``project_source`` set to a
      root outside ``primary_sources``) which converge on their OWN root's
      walk — never touch them from this walk (B1 tenant scoping).
    * ``"purgeable"`` — a stale row NO walk can ever converge; deleting it
      (via the tokenization-safe ``_delete_file_rows_exact`` primitive ONLY)
      is the only way the owed state can reach zero: transient
      ``.claude/state/`` scratch (purgeable regardless of revision — 6_to_7
      purge semantics), pathless rows in file-anchored collections, rows
      whose path falls in the ignore set (walk-excluded whether or not the
      file still exists — regardless of revision since v0.2.102), and
      deleted-file orphans (stored path gone from
      disk / escaping the root).

    ``reachable_fn`` optionally injects a memoized reachability predicate
    (one syscall per unique path across a whole probe run); when neither it
    nor ``repo_root`` is given the deleted-file rule is SKIPPED and such
    rows classify ``owed`` (fail-open: never authorise a purge without a
    positively-known root; over-counting owed is the conservative error).
    """
    p = props or {}
    raw_path = str(p.get(path_prop) or "")
    # 0. Strict (extra-path sync): only PROVABLY-owned rows are judged at all.
    if strict_source and not source_is_owned(
        p.get("project_source"), primary_sources, strict=True,
    ):
        return "not_owed"
    # 1. Transient scratch — the marker itself is the proof; regardless of
    #    revision or source (matches the 6_to_7 purge + F2/F4 semantics).
    if TRANSIENT_STATE_MARKER in raw_path:
        return "purgeable"
    # 2. Extra-path rows — a different source root owns them; this walk can
    #    neither re-stamp nor judge them (B1 scoping: never delete, never
    #    count — they converge on their own extra-path walk).
    if primary_sources is not None:
        src = str(p.get("project_source") or "").strip()
        if src and src not in primary_sources:
            return "not_owed"
    # 2b. Ignore-set rows — the walk never descends there (whether or not the
    #    file still exists), so NO walk re-stamps them and none should serve
    #    search. v0.2.102 (W1-C S5): checked BEFORE the converged rule — a
    #    denylisted row at the CURRENT revision used to classify not_owed and
    #    survive (and answer queries) forever. Derived, regenerable data: if a
    #    future ignore-set change re-includes the path, the next walk simply
    #    re-creates it.
    #    The project's `.vcoignore` is part of that set; its root is the one
    #    given, else the row's own source (only owned rows get here).
    if raw_path and path_is_ignored(
            raw_path, index_dot_claude=index_dot_claude,
            root=repo_root or str(p.get("project_source") or "")
            or next(iter(sorted(primary_sources or ())), None)):
        return "purgeable"
    # 3. Converged rows — never touch, never count.
    rev = p.get("embed_revision")
    try:
        if rev is not None and int(rev) == int(current_revision):
            return "not_owed"
    except (TypeError, ValueError):
        pass  # unparseable revision → stale → fall through
    # 4. Pathless stale rows — no walk keys on an empty path: nothing can
    #    ever re-stamp them (immortal pre-v0.2.75), and no data purpose
    #    survives without the file anchor.
    if not raw_path:
        return "purgeable"
    # 5. (moved to 2b in v0.2.102 — ignore-set rows are purgeable at ANY
    #    revision.)
    # 6. Deleted-file orphans — nothing re-walks a file that no longer
    #    exists (D1 orphan-clear semantics, kept). Skipped entirely when no
    #    root/predicate is available (fail-open toward "owed").
    if reachable_fn is not None:
        if not reachable_fn(raw_path):
            return "purgeable"
    elif repo_root is not None:
        if not path_reachable_on_disk(raw_path, repo_root):
            return "purgeable"
    # 7. Reachable, non-ignored, stale → a re-walk converges it.
    return "owed"


def is_deleted_primary_row(
    props: "Optional[Mapping[str, Any]]",
    repo_root: "Optional[Path]",
    *,
    path_prop: str = "file_path",
    primary_sources: "Optional[set]" = None,
    reachable_fn=None,
    strict_source: bool = False,
) -> bool:
    """True when a row is a PRIMARY-source, path-bearing, deleted-from-disk row.

    ``strict_source`` (v0.2.100, ``--as-extra-path``): an empty/legacy
    ``project_source`` does NOT count as the walked root's — see
    :func:`source_is_owned`.

    This is the REVISION-INDEPENDENT deleted-file predicate that the CG-4
    whole-repo sweep deletes (analyzer's ``_clear_deleted_primary_rows``) and
    the resync gate's cleanup-owed probe counts. Kept SEPARATE from
    :func:`classify_row` on purpose: ``classify_row`` classifies a
    current-revision deleted row as ``"not_owed"`` (correctly — a re-walk
    cannot embed-converge a deleted file), so a row deleted while at the
    current revision is invisible to the stale-only convergence path. Those
    rows keep serving ``search_code_graph`` forever unless the whole-repo
    sweep runs — but the resync gate never spawns the analyzer when the
    embed-stale count is a positive zero. This predicate is the ONE home both
    sides consult so the gate spawns exactly when the sweep would purge.

    A row qualifies iff:

    * it carries a non-empty ``path``/``file_path`` (pathless rows are the
      classifier's ``purgeable`` orphan-clear job, not this sweep's), AND
    * it belongs to the PRIMARY source — an empty/absent ``project_source``
      (legacy / primary-only installs) OR a value in ``primary_sources``.
      An extra-path row (non-empty ``project_source`` outside the primary
      set) is NEVER judged here (B1 tenant isolation: it converges on its
      own root's walk and this walk cannot judge its files' existence), AND
    * its path does NOT resolve on disk inside the repo root. Reachability is
      fail-SAFE toward KEEPING (:func:`path_reachable_on_disk` returns True on
      any probe error / escape-uncertainty, and when the root is missing,
      not a directory or empty — :func:`root_holds_entries`) — so a transient
      filesystem error or an unmounted root never counts a live row as
      deleted.

    ``reachable_fn`` optionally injects a memoized reachability predicate (one
    syscall per unique path across a probe run); without it (and without
    ``repo_root``) the reachability test cannot run and the row is treated as
    NOT deleted (conservative: never spawn/purge on an unknowable root).
    """
    p = props or {}
    raw_path = str(p.get(path_prop) or "")
    if not raw_path:
        return False  # pathless → classifier's orphan-clear owns it
    # Primary-source scoping (mirror of classify_row step 2 / B1).
    if primary_sources is not None or strict_source:
        if not source_is_owned(p.get("project_source"), primary_sources,
                               strict=strict_source):
            return False
    # Deleted-file test — revision-independent (the CG-4 gap).
    if reachable_fn is not None:
        return not reachable_fn(raw_path)
    if repo_root is not None:
        return not path_reachable_on_disk(raw_path, repo_root)
    # No root/predicate → cannot determine deletion; conservative "not deleted".
    return False
