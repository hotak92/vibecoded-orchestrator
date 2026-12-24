#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Document summary nodes for Claude Orchestrator (``documents/``).

v0.2.111 (context-index lane): ``documents/`` is indexed by the ONE
Development-collection path (``sync_knowledge_graph.py`` +
``vco_lib.dev_doc_index``) — on edit, from the CLI write path, and in every
``kg-sync --all`` — Markdown and PDF alike, each row tagged
``doc_kind = "document"``. The separate ``DocumentChunks`` class this script
used to write is RETIRED: no search ever read it (superseded by the
Development collection, which ``hybrid_search`` does read).

What this module still owns, now fed by that sync: the per-document KG
SUMMARY NODE for a long document (one that does not fit in one chunk) —

1. a 2-3 sentence summary from the shared summary ladder
   (``summary_backends.call_llm``; no summary -> no node written),
2. a node under ``knowledge/{research,concepts,tools}/`` (by the document's
   first ``documents/<type>/`` folder: ``paper``, ``reference``, else a
   guide), linked to the most related existing nodes,
3. a backlink in each of those nodes — never in a locked, ``scope:
   shared`` or curated (shipped) node; a locked summary node is not
   refreshed either.

The node's generated part sits between ``<!-- vco-document-summary -->``
markers and is the only part a later refresh rewrites; a file at that path
WITHOUT the markers is someone's own node and is never overwritten.

Usage (kept; both now run the unified sync):
    python .claude/scripts/process_documents.py <file_path>
    python .claude/scripts/process_documents.py --all  # every indexed folder
"""

import sys
import os
import re
from pathlib import Path
from datetime import datetime
from typing import List, Optional

# VCO-SHARED-BEGIN: _resolve_orchestrator_root (verbatim across templates/scripts/*.py)
def _resolve_orchestrator_root() -> "Path | None":
    """Return the orchestrator clone root — the directory that CONTAINS
    ``claude_mcp_servers/`` — or ``None`` when it cannot be located.

    THE one shape for this question across ``templates/scripts/*.py``. It is
    copied VERBATIM into every shipped script that asks it and pinned
    byte-identical by
    ``tests/test_v0292_cli_root_resolution_and_prefix.py::test_root_resolver_bodies_identical``
    — a DOCUMENTED class-C mirror with an enforcing test rather than a silent
    copy, because these scripts must answer "where is the orchestrator?"
    BEFORE they can import anything from it (importing ``vco_lib`` to find
    ``vco_lib`` is circular).

    Candidate order — the first candidate that actually CONTAINS
    ``claude_mcp_servers/`` wins; a candidate that does not is SKIPPED, never
    returned:

      1. ``$VCT_ORCHESTRATOR_ROOT`` — canonical; written into ``.claude/env``
         and ``.claude/settings.json`` by the bundle installer
         (``vco_lib/config_projection.py``).
      2. ``$VCT_INSTALL_ROOT`` — legacy alias carrying the same value; some
         launcher subprocess spawns set only this one.
      3. ``<script>/../..`` — the in-tree layout, correct ONLY when the script
         sits in the orchestrator clone's own ``.claude/scripts/`` (or in
         ``templates/scripts/`` in the clone). On an INSTALLED project this
         resolves to the USER project root, which has no
         ``claude_mcp_servers/`` — which is exactly why every rung is
         validated and why this rung is LAST.

    Never raises. Path joins go through ``pathlib`` so no separator is
    assumed (a Windows ``\\``-separator bug shipped once already, v0.2.81).
    """
    for _candidate in (
        os.environ.get("VCT_ORCHESTRATOR_ROOT", "").strip(),
        os.environ.get("VCT_INSTALL_ROOT", "").strip(),
        str(Path(__file__).resolve().parent.parent.parent),
    ):
        if not _candidate:
            continue
        try:
            _root = Path(_candidate)
            if (_root / "claude_mcp_servers").is_dir():
                return _root
        except (OSError, ValueError):
            continue
    return None
# VCO-SHARED-END: _resolve_orchestrator_root


# VCO-REWIRE-BEGIN: orchestrator-root-resolution
# v0.2.92 (R4/R21) — INSTALL-TIME BAKED ROOT. `vco_lib/rewire.py` substitutes
# the placeholder below when this file is installed into a project, so the
# installed script can reach its orchestrator clone with NOTHING in the
# environment (rung 3, `<script>/../..`, resolves to the USER project root on
# an install and is correctly rejected there). In the clone the placeholder
# stays literal, `Path("{{ORCHESTRATOR_ROOT}}")/"vco_lib"` is not a directory,
# and this block is inert — the validation IS the placeholder guard, so no
# separate "was it substituted?" test can drift from it.
# It is used ONLY when NEITHER env pin ($VCT_ORCHESTRATOR_ROOT,
# $VCT_INSTALL_ROOT) names a real orchestrator root — a VALID pin always
# wins, and a PROVABLY stale one (the clone moved, .claude/env still names
# the old path) is healed rather than left to fall through to the user
# project root. Same stale-pin discipline as the v0.2.91 hub-token retry.
# Writing it into os.environ rather than a local is deliberate — child
# processes this script spawns inherit the same answer.
_VCO_BAKED_ORCHESTRATOR_ROOT = "{{ORCHESTRATOR_ROOT}}"
_vco_env_pins = [os.environ.get(_k, "").strip()
                 for _k in ("VCT_ORCHESTRATOR_ROOT", "VCT_INSTALL_ROOT")]
if (Path(_VCO_BAKED_ORCHESTRATOR_ROOT) / "vco_lib").is_dir() and not any(
    _p and (Path(_p) / "vco_lib").is_dir() for _p in _vco_env_pins
):
    os.environ["VCT_ORCHESTRATOR_ROOT"] = _VCO_BAKED_ORCHESTRATOR_ROOT

# Add paths.
#
# PR-2 portability (2026-05-06): claude_mcp_servers/ ONLY exists in the
# orchestrator clone, never bundled to user projects. Resolution order:
#   1. $VCT_ORCHESTRATOR_ROOT   (canonical, set by .claude/env)  \
#   2. $VCT_INSTALL_ROOT        (legacy alias, same value)        > shared
#   3. <script>/../..           (orchestrator clone in-tree)     /  resolver
#   4. $CLAUDE_PROJECT_ROOT/claude_mcp_servers   (legacy override, below)
# Rungs 1-3 are `_resolve_orchestrator_root()` above — the ONE shape across
# templates/scripts/*.py; each is VALIDATED (must contain claude_mcp_servers/)
# so a stale env value is skipped rather than returned.
# v0.2.111: nothing is imported from it any more (the chunking and the
# DocumentChunks bootstrap moved to the unified sync), but the resolution
# still runs so a broken install fails here, loudly, as before.
#
# PROJECT_ROOT answers a DIFFERENT question — it is the USER PROJECT root and
# is what DOCUMENTS_ROOT / KNOWLEDGE_ROOT / `resolve(...)` /
# `EmbeddingService.for_project(...)` below are keyed on. Before v0.2.92 the
# same name served both questions; on the orchestrator clone the two answers
# coincide, which is why the conflation was invisible.
PROJECT_ROOT = Path(os.environ.get("CLAUDE_PROJECT_ROOT", str(Path(__file__).resolve().parent.parent.parent)))


def _resolve_mcp_servers_dir() -> Path:
    """Return the Path to claude_mcp_servers/, or raise with a hint."""
    root = _resolve_orchestrator_root()
    if root is not None:
        return root / "claude_mcp_servers"
    # Legacy explicit override, RETAINED (v0.2.92): $CLAUDE_PROJECT_ROOT names
    # a tree whose claude_mcp_servers/ should be used. Nothing in VCO writes
    # this key today — only this script and maintain_knowledge_graph.py READ it
    # — so it is kept because removing a documented user-facing override is a
    # behaviour change, and it is LAST because the two canonical env keys and
    # the in-tree layout are all checked (and validated) above. It is only
    # reachable at all when it points somewhere none of those three do.
    candidate = PROJECT_ROOT / "claude_mcp_servers"
    if candidate.is_dir():
        return candidate
    raise RuntimeError(
        "claude_mcp_servers/ not found. Set VCT_ORCHESTRATOR_ROOT in your "
        "shell or .claude/env to point at the orchestrator clone."
    )


_MCP_DIR = _resolve_mcp_servers_dir()
# v0.2.81 FN-1: DO NOT insert `_MCP_DIR/"weaviate_mcp"` on sys.path.
# Doing so made `chunking` importable as a TOP-LEVEL module (`from
# chunking import ...`) while this script's `sync_knowledge_graph` import
# pulls the SAME file as the `weaviate_mcp.chunking` PACKAGE submodule —
# two distinct module objects for one source file (the dual-module-object
# hazard: `weaviate_mcp.chunking is not chunking`). weaviate_mcp is
# pip-installed as an editable package by install.py (A1, v0.2.38), so the
# package import below resolves without any weaviate_mcp/ dir on sys.path;
# adding `_MCP_DIR` (the PARENT, claude_mcp_servers/) is only needed for
# no-pip environments and is identity-safe because it makes the PACKAGE
# resolvable, not the submodule as a top-level name.
if str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))
# v0.2.18: make vco_lib (EmbeddingService) importable.
_VCO_LIB_PARENT = _MCP_DIR.parent
if str(_VCO_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(_VCO_LIB_PARENT))
# Expose templates/scripts/ so `summary_backends` (the KG-summary ladder
# beside this script) is importable.
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
# VCO-REWIRE-END: orchestrator-root-resolution

# v0.2.96: the Weaviate base-URL precedence has ONE home (a CALL, not a
# mirror; vco_lib is importable once the bootstrap above ran).
from vco_lib.weaviate_helpers import weaviate_url_default  # noqa: E402 - must follow the sys.path bootstrap above that makes this module importable

WEAVIATE_URL = weaviate_url_default()

DOCUMENTS_ROOT = PROJECT_ROOT / "documents"
KNOWLEDGE_ROOT = PROJECT_ROOT / "knowledge"

#: The markers around the generated part of a summary node.
SUMMARY_BEGIN = "<!-- vco-document-summary:begin -->"
SUMMARY_END = "<!-- vco-document-summary:end -->"

#: ``documents/<type>/`` folder -> (knowledge/ folder, node type).
_TYPE_FOLDERS = {
    "paper": ("research", "research"),
    "reference": ("concepts", "concept"),
}
_DEFAULT_TYPE_FOLDER = ("tools", "tool")


def generate_document_summary(server, title: str, content: str) -> Optional[str]:
    """A 2-3 sentence summary of the document, or ``None`` when no tier of
    the shared summary ladder answered.

    v0.2.111 (round-2 L2-M4): the summary goes through the ONE summary home,
    ``summary_backends.call_llm`` — the same ladder ``generate-kg-summary.py``
    uses (claude CLI, cloud vendor tiers, the local runtime with its VRAM /
    code-graph-walk guard and the user's "local summary model off" switch,
    then the opt-in API tiers). The direct ``/api/generate`` post this used
    before bypassed the ladder and fell back to a placeholder sentence on any
    failure; now a failure is ``None`` and the caller writes no node, so a
    summary node never carries a placeholder. ``server`` is unused (kept for
    the caller's signature).

    ``summary_backends`` is imported OUTSIDE the soft-fail below: it ships
    beside this script in every bundle, so a failed import is a broken
    install and must fail loudly.

    The rules of a note's summary hold (``ask_shorter``): the whole document
    is sent, fitted to the tier that answers, and a text that is not shorter
    than the document is not used."""
    import summary_backends as _sb  # pyright: ignore[reportMissingImports]
    from vco_lib.summary_length import length_limit

    label = "document-summary"
    try:
        text = _sb.ask_shorter(
            lambda prompt: _sb.call_llm(prompt, label=label),
            "Summarize this document in 2-3 clear sentences, covering all of it, "
            "not only its beginning. Focus on the main topic and key insights.",
            f"Document Title: {title}\n\nContent:\n", content,
            length_limit(content, at_most=1000, share=2), label=label)
    except Exception as e:  # noqa: BLE001 - no tier answered: no summary node
        print(f"  ⚠️  Document summary not generated ({e}) - no summary node "
              f"written or refreshed for '{title}'")
        return None
    text = (text or "").strip()
    return text or None


def find_relevant_nodes(
    server,
    kg_collection: str,
    title: str,
    content: str,
    limit: int = 5
) -> List[str]:
    """Titles of the KG nodes nearest to the document.

    v0.2.111: the query is EMBEDDED through the sync's own wrapper and asked
    with ``near_vector`` against the active named-vector slot — the KG
    classes are created with no vectorizer module, so the ``near_text`` this
    used before could not answer (every call fell into the except arm, and
    no document was ever linked)."""
    try:
        collection = server.client.collections.get(kg_collection)
        vector = server._get_embedding(f"{title}\n\n{content[:1000]}")
        kwargs = {}
        slot = getattr(server, "text_vector_slot", "")
        if slot:
            kwargs["target_vector"] = slot
        results = collection.query.near_vector(
            near_vector=vector, limit=limit * 3, **kwargs)
        relevant_titles: List[str] = []
        for obj in results.objects:
            node_title = obj.properties.get("title")
            if node_title and node_title != title and node_title not in relevant_titles:
                relevant_titles.append(node_title)
            if len(relevant_titles) >= limit:
                break
        return relevant_titles
    except Exception as e:
        print(f"  ⚠️  Error finding relevant nodes: {e}")
        return []


def summary_node_path(title: str, document_type: str,
                      knowledge_root: Path = KNOWLEDGE_ROOT) -> Path:
    """Where the summary node of a document lives."""
    folder, _type = _TYPE_FOLDERS.get(document_type, _DEFAULT_TYPE_FOLDER)
    filename = re.sub(r'[^\w\s-]', '', title.lower())
    filename = re.sub(r'[-\s]+', '-', filename).strip("-") or "document"
    return knowledge_root / folder / f"{filename}.md"


def document_type_for(rel_path: str) -> str:
    """The ``documents/<type>/`` folder of a document (``guide`` at the top)."""
    parts = rel_path.replace("\\", "/").split("/")
    return parts[1] if len(parts) > 2 else "guide"


def _generated_block(summary: str, document_path: str, document_type: str,
                     relevant_nodes: List[str], chunk_count: int) -> str:
    links = ""
    if relevant_nodes:
        links = "\n## Related Knowledge\n" + "\n".join(
            f"- [[relatedTo::{node}]]" for node in relevant_nodes) + "\n"
    return f"""{SUMMARY_BEGIN}
{summary}

## Source Document
- **Path**: `{document_path}`
- **Rows**: {chunk_count} in the project's Development collection (`doc_kind: document`)
- **Type**: {document_type.title()}

`hybrid_search` searches the Development collection with every query; the
full text is the file above.
{links}{SUMMARY_END}"""


def create_knowledge_node(
    title: str,
    summary: str,
    document_path: str,
    document_type: str,
    relevant_nodes: List[str],
    chunk_count: int,
    knowledge_root: Path = KNOWLEDGE_ROOT,
    today: Optional[str] = None,
) -> Optional[Path]:
    """Create or refresh the summary node of a document; ``None`` when the
    path holds a node this module did not write (it is left untouched)."""
    node_path = summary_node_path(title, document_type, knowledge_root)
    block = _generated_block(summary, document_path, document_type,
                             relevant_nodes, chunk_count)
    today = today or datetime.now().strftime('%Y-%m-%d')
    if node_path.exists():
        current = node_path.read_text(encoding='utf-8')
        if SUMMARY_BEGIN not in current or SUMMARY_END not in current:
            print(f"  ⊘ {node_path.name}: an existing node without the summary "
                  "markers — not overwritten")
            return None
        locked = _lock_reason(current)
        if locked:
            print(f"  ⊘ {node_path.name}: locked node ({locked}) — not refreshed")
            return None
        head, rest = current.split(SUMMARY_BEGIN, 1)
        _old, tail = rest.split(SUMMARY_END, 1)
        updated = head + block + tail
        if updated != current:
            updated = re.sub(r"(?m)^updated: .*$", f"updated: {today}",
                             updated, count=1)
            node_path.write_text(updated, encoding='utf-8')
            print(f"  ✓ Refreshed summary node: {node_path.name}")
        return node_path
    _folder, node_type = _TYPE_FOLDERS.get(document_type, _DEFAULT_TYPE_FOLDER)
    safe_title = title.replace('"', "'")
    node_content = f"""---
title: "{safe_title}"
type: {node_type}
tags: [document, {document_type}, imported]
created: {today}
updated: {today}
status: active
---
# {title}

{block}

## Notes
"""
    node_path.parent.mkdir(parents=True, exist_ok=True)
    node_path.write_text(node_content, encoding='utf-8')
    print(f"  ✓ Created summary node: {node_path.name}")
    return node_path


def _node_title(content: str) -> Optional[str]:
    """A node's title: frontmatter ``title:``, else its first H1."""
    if content.startswith("---"):
        front = content.split("\n---", 1)[0]
        m = re.search(r'(?m)^title:\s*["\']?(.*?)["\']?\s*$', front)
        if m:
            return m.group(1).strip()
    for line in content.split('\n'):
        if line.startswith('# '):
            return line[2:].strip()
    return None


def _lock_reason(text: str) -> Optional[str]:
    """Why a node is LOCKED (``None`` = not), by the KG reviewer's one lock
    rule (``vco_lib.kg_reviewer_guard.text_lock_reason``: locked tags, types,
    statuses and body markers, ``vco_lib/kg_reviewer_config.toml``)."""
    from vco_lib.kg_reviewer_guard import text_lock_reason

    return text_lock_reason(text)


def _is_shared_scope(text: str) -> bool:
    """True when the node declares ``scope: shared`` (its rows live in the
    cross-project shared collection — not this sync's to edit)."""
    if not text.startswith("---"):
        return False
    front = text.split("\n---", 1)[0]
    return re.search(r"(?mi)^scope:\s*['\"]?shared['\"]?\s*$", front) is not None


def _curated_rels(knowledge_root: Path) -> "Optional[set]":
    """The knowledge-relative paths of VCO's curated (shipped) nodes, from
    the shipped provenance registry ``templates/knowledge/.curated_hashes.json``
    (``vco_lib.knowledge_residue.load_curated_registry``); ``None`` when it
    cannot be read. ``knowledge_root`` is unused (kept for symmetry)."""
    from vco_lib import knowledge_residue as _kr

    root = _resolve_orchestrator_root()
    if root is None:
        return None
    registry = _kr.load_curated_registry(
        root / "templates" / "knowledge" / _kr.REGISTRY_BASENAME)
    return set(registry) if registry is not None else None


def backlink_refusal(node_file: Path, content: str, knowledge_root: Path,
                     curated: "Optional[set]") -> Optional[str]:
    """Why ``node_file`` must not get a backlink (``None`` = it may):
    a LOCKED node, a ``scope: shared`` node, or a curated node VCO ships
    (on the orchestrator root a backlink would make it "modified"). With
    the curated registry unreadable (``curated is None``) no node is
    provably not curated, so every node is refused."""
    locked = _lock_reason(content)
    if locked:
        return f"locked ({locked})"
    if _is_shared_scope(content):
        return "scope: shared"
    if curated is None:
        return "the curated-node registry cannot be read"
    try:
        rel = node_file.relative_to(knowledge_root).as_posix()
    except ValueError:
        return "outside knowledge/"
    if rel in curated:
        return "a curated node VCO ships"
    return None


def update_linked_nodes(relevant_titles: List[str], new_node_title: str,
                        knowledge_root: Path = KNOWLEDGE_ROOT,
                        curated: "Optional[set] | bool" = True) -> List[Path]:
    """Add a backlink to the new summary node in each related node; returns
    the nodes changed (the caller re-syncs them). A node
    :func:`backlink_refusal` refuses is left untouched. ``curated`` is a
    test seam (``True`` = read the shipped registry)."""
    if curated is True:
        curated = _curated_rels(knowledge_root)
    curated_set = curated if isinstance(curated, set) else None
    changed: List[Path] = []
    wanted = set(relevant_titles)
    for node_file in sorted(knowledge_root.rglob("*.md")):
        if not wanted:
            break
        try:
            content = node_file.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        title = _node_title(content)
        if title not in wanted:
            continue
        wanted.discard(title)
        if f"[[{new_node_title}]]" in content or f"::{new_node_title}]]" in content:
            continue
        refused = backlink_refusal(node_file, content, knowledge_root, curated_set)
        if refused:
            print(f"  ⊘ No backlink in {title}: {refused}")
            continue
        line = f"- [[{new_node_title}]] - Related document"
        if "## Related Documents" in content:
            content = content.replace("## Related Documents",
                                      f"## Related Documents\n{line}", 1)
        else:
            content = content.rstrip("\n") + f"\n\n## Related Documents\n{line}\n"
        node_file.write_text(content, encoding='utf-8')
        changed.append(node_file)
        print(f"  ✓ Added backlink to {title}")
    return changed


def refresh_summary_node(server, *, kg_collection: str, title: str,
                         content: str, rel_path: str, chunk_count: int,
                         knowledge_root: Path = KNOWLEDGE_ROOT) -> List[Path]:
    """The unified sync's hook for a long ``documents/`` file whose rows
    were just written: summary, node, backlinks. Returns every node written
    (the caller syncs them into the KG). Nothing is written when the
    summary ladder gave no summary, the node is locked, or (per backlink)
    the related node is locked, shared or curated."""
    document_type = document_type_for(rel_path)
    summary = generate_document_summary(server, title, content)
    if summary is None:
        return []  # no tier answered: no node is created or refreshed
    relevant = find_relevant_nodes(server, kg_collection, title, content)
    node = create_knowledge_node(title, summary, rel_path, document_type,
                                 relevant, chunk_count, knowledge_root)
    if node is None:
        return []
    written = [node]
    if relevant:
        written += update_linked_nodes(relevant, title, knowledge_root)
    return written


def main(argv: Optional[List[str]] = None) -> int:
    """The historical CLI, now a thin front of the unified sync: one file →
    ``sync_knowledge_graph.py <file>``; ``--all`` → ``--all-docs`` (every
    indexed folder: ``docs/``, ``documents/``, ``.claude/context/``)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("Usage: process_documents.py <file_path>")
        print("       process_documents.py --all")
        return 1
    script = Path(__file__).resolve().parent / "sync_knowledge_graph.py"
    target = ["--all-docs"] if args[0] == "--all" else args
    import subprocess

    return subprocess.call(
        [sys.executable, str(script), "--project-root", str(PROJECT_ROOT), *target])


if __name__ == "__main__":
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    sys.exit(main())
