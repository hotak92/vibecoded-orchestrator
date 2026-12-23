# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which code graphs may THIS project read? (one home, v0.2.113)

A code graph holds a project's source, so another project reads it only through
an explicit grant (the launcher's ``codegraph_access`` table). The weaviate-kg
MCP (``search_code_graph`` / ``query_code_structure``) and the
``code-graph-query`` CLI take a ``project`` argument; both resolve it here, so
the argument can only pick a project out of self + granted peers. ``""`` means
"all of them", never every class on the machine, and never the unprefixed
``Code*`` classes left by installs from before per-project code graphs.

The knowledge-graph half is ``kg_query_core._kg_peer_collections``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional

__all__ = [
    "ACCESS_LIST_ENV", "CodeGraphNotGranted", "ReadableProject",
    "granted_peer_names", "merge_structure_answers", "own_project_missing",
    "readable_projects",
    "select_projects",
]

#: Grantor project NAMES, projected by the launcher (``config_projection``).
ACCESS_LIST_ENV = "VCT_CODE_GRAPH_ACCESS_LIST"

_WHERE_TO_GRANT = (
    "To read another project's code graph, open that project in the VCO "
    "launcher, tab 'Cross-project access', and grant this project read access; "
    "then start a new session here."
)


class CodeGraphNotGranted(ValueError):
    """The caller asked for a code graph this project may not read."""


@dataclass(frozen=True)
class ReadableProject:
    """``prefix`` names the classes (``<prefix>_CodeFunction``); ``name`` is
    the value the rows' ``project`` property is filtered on."""

    prefix: str
    name: str
    is_self: bool


def granted_peer_names(
    config: Any, *, env: Optional[dict] = None,
    settings_folder: "Optional[Path]" = None,
) -> List[str]:
    """The projects that granted this one read access to their code graph.

    Hub first: *config* is the resolved ``ProjectConfig`` of a project the
    caller IDENTIFIED, else ``None`` (a guessed project's grants are not the
    caller's). Then the projected env var, then the same key in the project's
    own settings files (a terminal has neither hub-independent env nor hub).
    """
    if config is not None:
        own = str(getattr(config, "project_display_name", "") or "")
        return [n for n in getattr(config, "codegraph_access_list", ()) or () if n and n != own]
    raw = (os.environ if env is None else env).get(ACCESS_LIST_ENV)
    if raw is None and settings_folder is not None:
        from vco_lib.claude_settings_env import read_settings_env

        raw = read_settings_env(settings_folder).get(ACCESS_LIST_ENV)
    return [p.strip() for p in str(raw or "").split(",") if p.strip()]


def readable_projects(
    self_project: Optional[str], peers: Iterable[str],
    sanitize: Callable[[str], str],
) -> List[ReadableProject]:
    """Self first, then each granted peer once. *sanitize* is the code-graph
    class-prefix rule (``weaviate_mcp.server._code_sanitize_collection_prefix``
    or its CLI twin)."""
    out: List[ReadableProject] = []
    if self_project:
        out.append(ReadableProject(sanitize(self_project), self_project, True))
    for peer in peers:
        prefix = sanitize(peer) if peer else ""
        if prefix and all(p.prefix != prefix for p in out):
            out.append(ReadableProject(prefix, peer, False))
    return out


def select_projects(
    project: Optional[str], readable: List[ReadableProject],
    sanitize: Callable[[str], str],
) -> List[ReadableProject]:
    """The projects a ``project`` argument means: ``None`` / ``""`` → all of
    *readable*; a name (any spelling with the same class prefix) → that one.
    Raises :class:`CodeGraphNotGranted` for any other name, and when this
    project cannot be identified and nothing is granted."""
    wanted = (project or "").strip()
    if not wanted:
        if readable:
            return list(readable)
        raise CodeGraphNotGranted(
            "VCO cannot tell which project this session belongs to, so it "
            "searched no code graph. Start the session in a project folder "
            "added to the VCO launcher."
        )
    prefix = sanitize(wanted)
    for candidate in readable:
        if candidate.prefix == prefix:
            return [candidate]
    raise CodeGraphNotGranted(
        f"This project may not read the code graph of '{wanted}'. Readable "
        f"here: {', '.join(p.name for p in readable) or '(none)'}. {_WHERE_TO_GRANT}"
    )


def own_project_missing(
    project: Optional[str], scoped: List[ReadableProject], *, first_only: str = "",
) -> str:
    """What the answer must say when *project* named nobody, so the caller
    expects its OWN project, and *scoped* does not hold it; else ``""``.
    *first_only* names the reads that use the first project alone, as the start
    of a sentence; it is said when there are several."""
    if (project or "").strip() or any(p.is_self for p in scoped):
        return ""
    limit = (
        f" {first_only} the first one only ('{scoped[0].name}'); pass another "
        "one's name as the project to read it there."
        if first_only and len(scoped) > 1 else ""
    )
    return (
        "VCO cannot tell which project this session belongs to, so this "
        "project's own code was NOT searched; only the projects that granted "
        f"it access can be: {', '.join(p.name for p in scoped)}.{limit} Start "
        "the session in a project folder added to the VCO launcher."
    )


def merge_structure_answers(answers: "list[tuple[ReadableProject, dict]]") -> dict:
    """One answer from the per-project answers of a structure query over
    several projects.

    Rows carry the ``project`` they come from; ``truncated`` is true when any
    part was. A project without the target, or whose query failed, is listed in
    ``no_answer`` with its reason. With no successful part the first project's
    failure is the answer. A ``path`` query has ONE path as its rows, so the
    first project that has one answers.
    """
    good = [(p, a) for p, a in answers if a.get("success")]
    if not good:
        return dict(answers[0][1])
    no_answer = {p.name: str(a.get("error") or "") for p, a in answers if not a.get("success")}
    found = [(p, a) for p, a in good if a.get("path_found", True) and a.get("results")]
    if good[0][1].get("query_type") == "path":
        good = (found or good)[:1]
    merged = dict((found or good)[0][1])
    merged["results"] = [
        {**row, "project": p.name} for p, a in good for row in a.get("results") or []
    ]
    merged["count"] = len(merged["results"])
    definitions = [
        {**d, "project": p.name}
        for p, a in good for d in a.get("definitions") or [] if isinstance(d, dict)
    ]
    if definitions:
        merged["definitions"] = definitions
    if any("truncated" in a for _p, a in good):
        merged["truncated"] = any(a.get("truncated") for _p, a in good)
    merged["projects"] = [p.name for p, _a in answers]
    if no_answer:
        merged["no_answer"] = no_answer
    return merged
