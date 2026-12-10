# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE home of "which project files go into the Development collection"
(v0.2.111, context-index lane).

Why
---
Agents increasingly keep what they learn in ``.claude/context/`` (plans,
reviews, handoffs) and in ``documents/`` instead of the KG or ``docs/``, and
both were invisible to ``hybrid_search``: the sync walked ``docs/`` only, and
``documents/`` had a separate, manual-only pipeline
(``process_documents.py``) writing a ``DocumentChunks`` class that no search
read. One indexing path now covers all three folders and writes the
project's ``DEVELOPMENT_COLLECTION``; each row carries a ``doc_kind`` so a
search result says which folder it came from:

=====================  ============  =====================  ==================
folder                 ``doc_kind``  file types             notes
=====================  ============  =====================  ==================
``docs/``              ``doc``       ``.md``                ``DEV_DOCS_ROOT``
                                                            may rename it
``documents/``         ``document``  ``.md``, ``.pdf``      a per-document KG
                                                            summary node too
``.claude/context/``   ``context``   ``.md``                minus the files
                                                            VCO itself writes
=====================  ============  =====================  ==================

What is left out of ``.claude/context/`` (:data:`EXCLUDE_GLOBS`) and why —
every entry is a file VCO or a hook WRITES, rewrites on every update or
session, or keeps only as machine state; none of it is a note anyone wrote:

* ``UPDATE_DEFERRED*`` — the install/update deferral ledger (and its JSON
  twin and lock): machine state, rewritten by every install run;
* ``CONTEXT_STATE_*.md`` — per-session working memory, rewritten many times
  an hour (the shared ``.claude/CONTEXT_STATE.md`` is outside the folder);
* ``pre-compact-snapshot.md`` — the PreCompact hook's git-status snapshot;
* ``EMBEDDING_FAILURES.md`` — the embedding-outage diagnostics file;
* ``pruned-context-summary.md`` — a VCO-written leftover
  (:mod:`vco_lib.bundle_leftovers`);
* ``templates/**`` — the reference copies a bundle update writes when a
  user-owned file's template changed (``*.reference.md``).

Everything else that is ``.md`` is indexed: plans, reviews, audits,
handoffs, notes, research and any folder a project invents. Non-``.md``
files (screenshots, JSONL ledgers, logs) never are. Scratch, state and logs
live in ``.claude/state`` / ``.claude/logs``, outside the folder.

Archived files (:mod:`vco_lib.kg_node_status`: an ``archive`` /
``.archive`` / ``_archive`` path segment, or frontmatter ``status`` in
``archived`` / ``deprecated`` / ``superseded``) are not indexed in any
folder, and their rows are removed — the same predicate the KG uses.

The renamed docs folder (``DEV_DOCS_ROOT``)
-----------------------------------------
``DEV_DOCS_ROOT`` renames ``docs/`` (a relative folder, or an absolute one
outside the project). Its source of truth is PERSISTED: the project's
Claude Code settings ``env`` (``.claude/settings.json``, overlaid by
``.claude/settings.local.json`` — :func:`vco_lib.claude_settings_env.read_settings_env`,
the one reader). Every caller reads that same value: the sync and the
orphan sweep read the files themselves (:func:`effective_env`,
:func:`resolve_docs_root`), so a launcher update, an install or a terminal
``kg-sync --all`` sees the same folder as a Claude Code session; the edit
hooks receive it in their environment, which Claude Code fills from that
same ``env`` block.

A value set only in a process's environment still steers what THAT run
indexes (the v0.2.70 behaviour), but it is not the project's persisted
choice — so when it differs from the persisted value, or a settings file
cannot be read, the orphan sweep is not positively resolved and deletes
nothing (:func:`resolve_docs_root`; the sync logs one line). Without that
rule a run that lacked the variable treated ``docs/`` as the root and
deleted every row of the renamed folder.

Readers (rule B of the repo's A>B>C rule)
-----------------------------------------
* the sync script (``templates/scripts/sync_knowledge_graph.py``) imports
  this module: the walk, the per-file classification, the archive check,
  the PDF text and the orphan sweep's present set;
* the edit-time routing hooks (``_lib/route-touched-path.sh`` / ``.ps1``)
  PARSE the committed table ``templates/hooks/_lib/dev-doc-roots.txt``,
  rendered from :data:`ROOTS` and :data:`EXCLUDE_GLOBS` by
  ``python -m vco_lib.dev_doc_index render`` (``check`` exits 1 when the
  file is stale; ``tests/test_v02111_context_index.py`` runs it and both
  shell readers against :func:`classify_rel`). A per-edit Python spawn is
  what the hooks avoid, so rule A is not reachable there;
* :mod:`vco_lib.bundle_kg_change` and :mod:`vco_lib.bash_write_targets`
  call this module.

Matching rule (the shell readers match it): a path is judged by its
project-relative POSIX spelling. It belongs to a root when it starts with
``<root>/``; its extension (case-insensitive) must be listed for that root;
it is excluded when it matches an exclude glob, where ``*`` matches any run
of characters INCLUDING ``/`` (``fnmatch.fnmatchcase``; bash ``[[ == ]]``;
PowerShell ``-clike``) and letter case counts.
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Mapping, Optional, Sequence, Set

from vco_lib.kg_node_status import is_archived_content, is_archived_path

#: ``doc_kind`` values written into the Development collection.
KIND_DOC = "doc"
KIND_DOCUMENT = "document"
KIND_CONTEXT = "context"


@dataclass(frozen=True)
class DocRoot:
    """One indexed folder."""

    #: project-relative POSIX folder.
    rel: str
    #: the ``doc_kind`` its rows carry.
    kind: str
    #: lower-case extensions (with the dot) that are indexed there.
    extensions: "tuple[str, ...]"
    #: env var that may rename the folder (``""`` = none).
    env_override: str = ""


#: The indexed folders, in walk order.
ROOTS: "tuple[DocRoot, ...]" = (
    DocRoot("docs", KIND_DOC, (".md",), "DEV_DOCS_ROOT"),
    DocRoot("documents", KIND_DOCUMENT, (".md", ".pdf")),
    DocRoot(".claude/context", KIND_CONTEXT, (".md",)),
)

#: Project-relative globs never indexed (see the module docstring).
EXCLUDE_GLOBS: "tuple[str, ...]" = (
    ".claude/context/UPDATE_DEFERRED*",
    ".claude/context/CONTEXT_STATE_*",
    ".claude/context/pre-compact-snapshot.md",
    ".claude/context/EMBEDDING_FAILURES.md",
    ".claude/context/pruned-context-summary.md",
    ".claude/context/templates/*",
)

#: Directory names never descended into by the walk.
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv"})

#: The committed table, relative to the repository root.
TABLE_RELPATH = Path("templates") / "hooks" / "_lib" / "dev-doc-roots.txt"


@dataclass(frozen=True)
class DocTarget:
    """A file the Development collection indexes (before the archive check)."""

    #: project-relative POSIX path (the row's ``file_path``).
    rel: str
    kind: str
    root: DocRoot


def _posix(rel: str) -> str:
    text = str(rel).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


#: The env var that renames ``docs/`` (the ``docs`` root's override).
DOCS_ROOT_ENV = "DEV_DOCS_ROOT"


@dataclass(frozen=True)
class DocsRootResolution:
    """What :func:`resolve_docs_root` decided."""

    #: the docs folder (POSIX; relative or absolute), ``None`` when it is
    #: not positively resolved — the orphan sweep then deletes nothing.
    folder: Optional[str]
    #: ``settings`` (persisted value), ``default`` (nothing persisted) or
    #: ``unresolved``.
    source: str
    #: why it is unresolved (``""`` when resolved).
    reason: str = ""


def _clean_folder(value: str) -> str:
    return _posix(value).rstrip("/")


def persisted_docs_root(project_root: Path) -> "tuple[bool, str, str]":
    """``(readable, value, why)`` — the project's persisted
    ``DEV_DOCS_ROOT`` (``""`` = not set: ``docs``), read from the Claude
    Code settings ``env`` (:mod:`vco_lib.claude_settings_env`). ``readable``
    is False when a settings file exists but cannot be parsed, or the value
    is not a string: the persisted choice is then unknown."""
    from vco_lib.claude_settings_env import SETTINGS_ENV_FILES, read_settings_env
    from vco_lib.jsonc_edit import load_object

    root = Path(project_root)
    for rel in SETTINGS_ENV_FILES:
        path = root / rel
        if path.exists() and load_object(path) is None:
            return False, "", f"{rel} cannot be read"
    value = read_settings_env(root).get(DOCS_ROOT_ENV)
    if value is None:
        return True, "", ""
    if not isinstance(value, str):
        return False, "", f"{DOCS_ROOT_ENV} in the settings env is not a string"
    return True, _clean_folder(value.strip()), ""


def resolve_docs_root(project_root: Path,
                      env: Optional[Mapping[str, str]] = None) -> DocsRootResolution:
    """The docs folder the orphan sweep may judge rows by — only when it is
    POSITIVELY the project's persisted choice (see the module docstring):
    the settings are readable, and the process's own ``DEV_DOCS_ROOT`` is
    either unset or the same value."""
    env = os.environ if env is None else env
    readable, persisted, why = persisted_docs_root(project_root)
    if not readable:
        return DocsRootResolution(None, "unresolved", why)
    ambient = _clean_folder(str(env.get(DOCS_ROOT_ENV, "") or "").strip())
    if ambient and ambient != persisted:
        return DocsRootResolution(
            None, "unresolved",
            f"{DOCS_ROOT_ENV}={ambient!r} in this process is not the project's "
            f"persisted value ({persisted or 'unset, i.e. docs'!r}); persist it "
            f"in the `env` block of .claude/settings.json")
    if persisted:
        return DocsRootResolution(persisted, "settings")
    return DocsRootResolution("docs", "default")


def effective_env(project_root: Path,
                  env: Optional[Mapping[str, str]] = None) -> "dict[str, str]":
    """``env`` (default ``os.environ``) with ``DEV_DOCS_ROOT`` filled from
    the project's persisted settings when the process does not set it — the
    env every function below reads when given a project root and no env."""
    base = dict(os.environ if env is None else env)
    if not str(base.get(DOCS_ROOT_ENV, "") or "").strip():
        readable, persisted, _why = persisted_docs_root(project_root)
        if readable and persisted:
            base[DOCS_ROOT_ENV] = persisted
    return base


def root_rel(root: DocRoot, env: Optional[Mapping[str, str]] = None) -> str:
    """The folder ``root`` names in this environment: its override env var
    when set to a RELATIVE folder, else its default. An absolute override is
    returned as given (POSIX spelling) — the sync honours it; such rows lie
    outside the project and are never judged by the orphan sweep."""
    env = os.environ if env is None else env
    if root.env_override:
        value = str(env.get(root.env_override, "") or "").strip()
        if value:
            return _posix(value).rstrip("/")
    return root.rel


def is_excluded(rel: str) -> bool:
    """True when ``rel`` (project-relative POSIX) matches an exclude glob."""
    rel = _posix(rel)
    return any(fnmatch.fnmatchcase(rel, pattern) for pattern in EXCLUDE_GLOBS)


def classify_rel(rel: str, env: Optional[Mapping[str, str]] = None) -> Optional[DocTarget]:
    """The :class:`DocTarget` for a project-relative path, or ``None`` when
    the path is not indexed here (outside every root, an unlisted extension,
    or excluded). No filesystem access; the archive check is separate."""
    rel = _posix(rel)
    if not rel or rel.startswith("../") or os.path.isabs(rel):
        return None
    for root in ROOTS:
        folder = root_rel(root, env)
        if not rel.startswith(folder + "/"):
            continue
        if os.path.splitext(rel)[1].lower() not in root.extensions:
            return None
        if is_excluded(rel):
            return None
        return DocTarget(rel, root.kind, root)
    return None


def project_rel(project_root: Path, path: "Path | str") -> Optional[str]:
    """``path`` relative to ``project_root`` (POSIX), judged by its LOCATION
    first (a symlink placed under ``docs/`` counts as there) and by its
    resolved form second; ``None`` when it is outside the project."""
    root = Path(project_root)
    raw = Path(path)
    loc = Path(os.path.abspath(raw if raw.is_absolute() else root / raw))
    candidates = [(loc, Path(os.path.abspath(root)))]
    try:
        candidates.append((loc.resolve(), root.resolve()))
    except OSError:
        pass
    for cand, base in candidates:
        try:
            return cand.relative_to(base).as_posix()
        except ValueError:
            continue
    return None


def classify(project_root: Path, path: "Path | str",
             env: Optional[Mapping[str, str]] = None) -> Optional[DocTarget]:
    """:func:`classify_rel` for a path given absolute or project-relative.

    An ABSOLUTE ``DEV_DOCS_ROOT`` outside the project is honoured too: a
    file under it is a ``doc`` whose stored ``file_path`` is its absolute
    POSIX path (what the sync always stored for such a folder). ``env``
    defaults to :func:`effective_env` (the persisted docs folder)."""
    if env is None:
        env = effective_env(project_root)
    rel = project_rel(project_root, path)
    if rel is not None:
        target = classify_rel(rel, env)
        if target is not None:
            return target
    for root in ROOTS:
        folder = root_rel(root, env)
        if not os.path.isabs(folder):
            continue
        loc = Path(os.path.abspath(path)).as_posix()
        if loc.startswith(folder.rstrip("/") + "/") and \
                os.path.splitext(loc)[1].lower() in root.extensions:
            return DocTarget(loc, root.kind, root)
    return None


def root_dirs(project_root: Path, env: Optional[Mapping[str, str]] = None
              ) -> "List[tuple[DocRoot, Path]]":
    """Every root with its directory in this project (existing or not)."""
    if env is None:
        env = effective_env(project_root)
    out = []
    for root in ROOTS:
        folder = root_rel(root, env)
        path = Path(folder) if os.path.isabs(folder) else Path(project_root) / folder
        out.append((root, path))
    return out


def any_root_exists(project_root: Path, env: Optional[Mapping[str, str]] = None) -> bool:
    return any(path.is_dir() for _root, path in root_dirs(project_root, env))


def iter_candidates(project_root: Path, env: Optional[Mapping[str, str]] = None
                    ) -> Iterator["tuple[Path, DocTarget]"]:
    """Every indexable-by-name file under every root, sorted per root:
    ``(absolute path, target)``. Archived files ARE yielded (the sync skips
    them and removes their rows); excluded files and unlisted extensions are
    not."""
    if env is None:
        env = effective_env(project_root)
    for root, folder in root_dirs(project_root, env):
        if not folder.is_dir():
            continue
        found: List[Path] = []
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for name in filenames:
                if os.path.splitext(name)[1].lower() in root.extensions:
                    found.append(Path(dirpath) / name)
        for path in sorted(found):
            target = classify(project_root, path, env)
            if target is not None and target.root == root:
                yield path, target


def archived_reason(target: DocTarget, text: Optional[str]) -> str:
    """Why ``target`` is archived (``""`` = it is not): the shared
    predicate over its PROJECT-RELATIVE path (an ``archive`` segment above
    the project is never a reason) and, for Markdown, the frontmatter
    ``status`` read from ``text``."""
    if text is not None and target.rel.lower().endswith(".md"):
        archived, reason = is_archived_content(target.rel, text)
    else:
        archived, reason = is_archived_path(target.rel)
    return reason if archived else ""


def indexable_listing(project_root: Path, env: Optional[Mapping[str, str]] = None
                      ) -> Set[str]:
    """The project-relative paths the Development collection SHOULD hold:
    every candidate that is not archived. The orphan sweep's present set —
    a row whose path is not here is removed. Raises ``OSError`` only when a
    root cannot be walked at all (the caller then deletes nothing)."""
    if env is None:
        env = effective_env(project_root)
    out: Set[str] = set()
    for path, target in iter_candidates(project_root, env):
        text: Optional[str] = None
        if target.rel.lower().endswith(".md"):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                # Unreadable now: keep it "present" (never delete on a guess).
                out.add(target.rel)
                continue
        if not archived_reason(target, text):
            out.add(target.rel)
    return out


class DocumentTextUnavailable(Exception):
    """A file's text cannot be read; ``reason`` names why (and the fix)."""

    def __init__(self, reason: str, *, broken_install: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.broken_install = broken_install


def read_document_text(path: Path) -> str:
    """The indexable text of ``path``: Markdown as UTF-8, a PDF through
    ``pypdf`` (a shipped dependency, ``requirements.txt``).

    Raises :class:`DocumentTextUnavailable` for a PDF with no extractable
    text (a scanned image, an encrypted file) and, flagged
    ``broken_install``, when ``pypdf`` cannot be imported — that is a broken
    install, reported loudly, never a silent skip."""
    if path.suffix.lower() != ".pdf":
        return path.read_text(encoding="utf-8")
    try:
        import pypdf  # type: ignore[import-not-found]
    except ImportError as exc:
        raise DocumentTextUnavailable(
            f"pypdf is not importable ({exc}) - a broken install: re-run "
            f"`python install.py --update` in the orchestrator root",
            broken_install=True,
        ) from exc
    try:
        reader = pypdf.PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            raise DocumentTextUnavailable("the PDF is encrypted - no text to index")
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except DocumentTextUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - a damaged PDF is that file's problem
        raise DocumentTextUnavailable(f"the PDF could not be read: {exc}") from exc
    text = "\n\n".join(p for p in pages if p)
    if not text.strip():
        raise DocumentTextUnavailable(
            "the PDF has no extractable text (a scanned image?) - nothing to index")
    return text


# --- the committed table the shell hooks parse ---------------------------

_TABLE_HEADER = (
    "# dev-doc-roots.txt -- GENERATED by `python -m vco_lib.dev_doc_index render`.\n"
    "# Do not edit: change ROOTS / EXCLUDE_GLOBS in vco_lib/dev_doc_index.py and re-render.\n"
    "# Read by _lib/route-touched-path.sh and .ps1 (which files sync into the\n"
    "# Development collection). Tab-separated:\n"
    "#   root<TAB><folder><TAB><doc_kind><TAB><.ext,.ext><TAB><override env var or ->\n"
    "#   exclude<TAB><glob>   (* matches across /; case counts)\n"
)


def render() -> str:
    """The table text (LF line endings)."""
    lines = [_TABLE_HEADER.rstrip("\n")]
    for root in ROOTS:
        lines.append("\t".join((
            "root", root.rel, root.kind, ",".join(root.extensions),
            root.env_override or "-")))
    for pattern in EXCLUDE_GLOBS:
        lines.append(f"exclude\t{pattern}")
    return "\n".join(lines) + "\n"


def _table_path(repo_root: Optional[Path] = None) -> Path:
    base = repo_root or Path(__file__).resolve().parent.parent
    return base / TABLE_RELPATH


def check(repo_root: Optional[Path] = None) -> bool:
    """True when the committed table equals :func:`render`."""
    try:
        return _table_path(repo_root).read_text(encoding="utf-8") == render()
    except OSError:
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m vco_lib.dev_doc_index")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("render", help="print the hook table")
    sub.add_parser("check", help="exit 1 when the committed table is stale")
    p_cls = sub.add_parser("classify", help="print the doc_kind of each path")
    p_cls.add_argument("--project-root", default=".")
    p_cls.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)
    if args.cmd == "render":
        sys.stdout.write(render())
        return 0
    if args.cmd == "check":
        if check():
            return 0
        print(f"{TABLE_RELPATH} is stale: run `python -m vco_lib.dev_doc_index "
              f"render > {TABLE_RELPATH.as_posix()}`", file=sys.stderr)
        return 1
    root = Path(args.project_root)
    for raw in args.paths:
        target = classify(root, raw)
        print(f"{raw}\t{target.kind if target else '-'}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
