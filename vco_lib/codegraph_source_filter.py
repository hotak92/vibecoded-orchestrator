# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which files a code-graph walk keeps — the ONE source-exclusion decision
(moved out of ``templates/scripts/analyze_code_graph.py`` in v0.2.105, which
keeps thin aliases ``_path_is_excluded`` / ``_keep_source_file`` /
``_is_under_transient_state``).

Shared by the directory walk AND the scoped paths (mirror-don't-fork,
v0.2.73): an ``--only-file`` / ``--only-files-from`` run must never index
something the whole-tree walk skips, or vice versa.

v0.2.105 (silent zero-module walk, Windows field report: 146 source files,
exit 0, zero modules, nothing logged): the walk judged the FULL absolute path
of every file, on the claim that "the walk root is a real ancestor, never a
skip-dir itself". False whenever the project lives under a folder whose NAME
is an ignored segment — ``D:\\build\\proj``, ``~/env/proj``,
``C:\\work\\out\\proj``, ``…\\bin\\…``, a checkout inside a ``worktrees`` /
``.wt`` container — and every file was then excluded. The walk now judges
only the part of the path BELOW its root (:func:`walk_rel_parts`), exactly as
the single-file path always did. Every exclusion also carries its rule
(:func:`exclusion_reason`), so a walk that keeps nothing can say why
(``vco_lib.codegraph_walk_diagnosis``).

v0.2.113: a project's ``.vcoignore`` (``vco_lib.codegraph_ignore_file``) is asked
here, before the default folders and names, and nowhere else.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterator, Optional, Sequence, Tuple

from vco_lib.codegraph_ignore_file import IGNORE_FILE, IgnoreRules, rules_for

#: Extension -> language of every CODE file the graph indexes. The ONE home
#: (v0.2.113): the analyzer's dispatch, the injection surfaces
#: (``inject_intent.EXT_TO_LANG``) and the HEAD catch-up read it. Two copies in
#: other languages are pinned to it by tests: ``supported_extensions`` in
#: ``launcher/src-tauri/src/commands/codegraph.rs`` and
#: ``templates/hooks/_lib/code-extensions.{sh,ps1}``. Config files
#: (``codegraph_lang.config.CONFIG_FORMATS``) are indexed too, but not code.
CODE_EXT_TO_LANG: Dict[str, str] = {
    ".py": "python",
    ".lua": "lua",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".c": "cpp", ".h": "cpp", ".hpp": "cpp",
    ".js": "javascript", ".mjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".sh": "shell", ".bash": "shell",
    ".cs": "csharp",
    ".proto": "proto",
    ".svelte": "svelte",
    ".ps1": "powershell", ".psm1": "powershell",
}

_NEVER_DIRS = frozenset({".git", ".svn", ".hg"})
#: Worktrees of lane reservations (``vco_lib.lane_reservation.LANES_SUFFIX``).
_LANES_SUFFIX = ".vco-lanes"
#: Default folder names that are also ordinary names for a project's own code
#: (a Kubernetes view called ``Pods``, one's own ``vcpkg`` ports): left out only
#: where one of these files, relative to the folder, shows the tool made it.
NEEDS_MANIFEST = {
    "Pods": ("../Podfile", "Manifest.lock"),       # CocoaPods
    "vcpkg": (".vcpkg-root",),                     # a clone or submodule of vcpkg
    "_deps": ("../CMakeCache.txt",),               # CMake FetchContent
}


def is_under_transient_state(parts: tuple) -> bool:
    """True if a path lives under ``.claude/state/`` (transient scratch).

    v0.2.73 (READ-amp origin fix). ``.claude/state/`` holds ``tool_backups/``
    snapshot copies + per-session scratch — NEVER first-party source. It must
    be skipped by BOTH the directory walk and the single-file path.

    WHY this is its own predicate and NOT an ignore-dir entry: the ignore set
    is a flat directory-NAME set. Adding a bare ``'state'`` there would wrongly
    skip a legitimate top-level ``state/`` package in a user project. The skip
    must be anchored to the two-segment ``.claude`` → ``state`` sequence, which
    a name-set can't express.

    Origin (live-measured 2026-07-04): on the orchestrator clone
    ``index_dot_claude=True`` made the walk reach
    ``.claude/state/tool_backups/``; ~16k backup-snapshot ``.py`` copies (43% of
    the CodeFunction collection) were indexed as real functions.

    Args:
        parts: ``Path.parts`` of the candidate file (or its ``.resolve()``).

    Returns:
        True when some ``.claude`` segment is immediately followed by ``state``.
    """
    for i in range(len(parts) - 1):
        if parts[i] == ".claude" and parts[i + 1] == "state":
            return True
    return False


def never_indexed(parts: tuple) -> Optional[str]:
    """The folders no ``!`` rule can bring back."""
    if is_under_transient_state(parts):
        return "directory '.claude/state'"
    for i, part in enumerate(parts):
        if part in _NEVER_DIRS or part.endswith(_LANES_SUFFIX):
            return f"directory '{part}'"
        if part == "worktrees" and i and parts[i - 1] == ".claude":
            return "directory '.claude/worktrees'"
    return None


def _is_default_folder(parts: tuple, ignore_dirs: frozenset, rules: Optional[IgnoreRules]) -> bool:
    """Is the folder ``parts`` left out by its name? Without a known root
    there is no manifest to look at, and the folder counts as the user's."""
    name = parts[-1]
    if name not in ignore_dirs:
        return False
    if name not in NEEDS_MANIFEST:
        return True
    if rules is None or not rules.root:
        return False
    if parts not in rules.manifests:
        folder = os.path.join(rules.root, *parts)
        rules.manifests[parts] = any(
            os.path.isfile(os.path.normpath(os.path.join(folder, m))) for m in NEEDS_MANIFEST[name])
    return rules.manifests[parts]


def exclusion_reason(
    parts: tuple, ignore_dirs: frozenset, rules: Optional[IgnoreRules] = None,
    name_skip_suffixes: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """WHY ``parts`` is excluded (``None`` = kept): a folder that is never
    indexed, then the root's ``.vcoignore`` (``rules``), then the first default
    directory segment, then the default file names. What a ``!`` rule brought
    back is spared the defaults, down to the level it names.

    Args:
        parts: the path segments to test — the parts BELOW the walk root
            (:func:`walk_rel_parts`; the single-file path passes the
            repo-relative parts). The ``.claude/state`` check works on either.
        name_skip_suffixes: bundled/generated file names to drop (JS/TS,
            config), ``vite.config*`` with them; ``None`` = no name rule.
        ignore_dirs: the directory-NAME set to reject (already merged with
            language extras + unconditional additions by the caller).
    """
    why = never_indexed(parts)
    if why is not None:
        return why
    brought_back = 0
    if rules is not None:
        rule, brought_back = rules.decide(parts)
        if rule is not None:
            return f"{IGNORE_FILE} line '{rule}'"
    for i in range(brought_back, len(parts)):
        if _is_default_folder(tuple(parts[:i + 1]), ignore_dirs, rules):
            return f"directory '{parts[i]}'"
    if name_skip_suffixes is not None and brought_back < len(parts):
        if parts[-1].endswith(tuple(name_skip_suffixes)):
            return "generated/bundled file name"
        if parts[-1].startswith("vite.config"):
            return "build-config file name"
    return None


def path_is_excluded(parts: tuple, ignore_dirs: frozenset,
                     rules: Optional[IgnoreRules] = None) -> bool:
    """The yes/no form of :func:`exclusion_reason`."""
    return exclusion_reason(parts, ignore_dirs, rules) is not None


def walk_rel_parts(path: Path, root: Path) -> tuple:
    """``path``'s parts RELATIVE to the walk root (its full parts when it does
    not sit under ``root``). Only the part of a path the walk OWNS is judged —
    see the module docstring for the field defect this closes."""
    try:
        return path.relative_to(root).parts
    except ValueError:
        return path.parts


def keep_source_file(path: Path, ignore_dirs: frozenset, root: Optional[Path] = None) -> bool:
    """Keep ``path`` iff it is not excluded. ``root`` = the walk root (only
    the parts below it are judged); without one the full parts are tested,
    for callers that pass an already-relative path."""
    parts = walk_rel_parts(path, root) if root is not None else path.parts
    return not path_is_excluded(parts, ignore_dirs)


def classify_finder_files(
    root: Path,
    extensions: Sequence[str],
    name_skip_suffixes: Optional[Sequence[str]],
    ignore_dirs: frozenset,
) -> Iterator[Tuple[Path, Optional[str]]]:
    """Every file the ``extensions`` globs match under ``root``, paired with
    the rule that EXCLUDES it (``None`` = walked).

    The ONE per-file decision behind the analyzer's finders and the
    empty-walk census — they cannot disagree. ``root``'s own ``.vcoignore``
    applies.
    """
    rules = rules_for(root)
    for ext in extensions:
        for f in root.rglob(ext):
            yield f, exclusion_reason(walk_rel_parts(f, root), ignore_dirs, rules,
                                      name_skip_suffixes)


__all__ = [
    "CODE_EXT_TO_LANG", "classify_finder_files", "exclusion_reason", "is_under_transient_state",
    "keep_source_file", "never_indexed", "path_is_excluded", "walk_rel_parts",
]
