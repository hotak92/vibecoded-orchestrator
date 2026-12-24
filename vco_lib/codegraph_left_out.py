# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Tell a project once which of its folders a longer default list took out of
its code graph (v0.2.113).

v0.2.113 added folder names to the default exclusions (:data:`ADDED_PARTS`).
Their entries are removed by whichever clean-up comes first: the one-time
purge of the update, a walk, the daily check. Each calls :func:`note` with the
entries it really deleted; :func:`tell`, called by the purge and by the commit
catch-up, turns them into one informational entry in the project's
``UPDATE_DEFERRED.md`` with the ``.vcoignore`` line that brings each folder
back. Only folders that had entries are named, each one once.

State: ``<vct_root>/state/codegraph_left_out/<graph>.json``. The entry ends by
itself (:func:`still_current`): after :data:`SHOWN_FOR_S`, or once every folder
it names was brought back or is gone.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from vco_lib.codegraph_ignore_file import IGNORE_FILE, applied_rules, rules_for
from vco_lib.codegraph_row_classify import ADDED_PARTS, CODEGRAPH_IGNORE_PARTS
from vco_lib.codegraph_source_filter import exclusion_reason

__all__ = ["CONDITION_ID", "note", "tell", "moved", "still_current", "bring_back_line"]

CONDITION_ID = "codegraph_folders_left_out_by_default"
SHOWN_FOR_S = 14 * 24 * 3600.0
#: Folders spelled out in the entry; the rest are counted.
_MAX_NAMED = 30

#: ``{source root ("" = the project): {folder: entries removed}}``
_Folders = Dict[str, Dict[str, int]]


def _path(graph: str) -> Path:
    from vco_lib.paths import vct_root_dir

    return vct_root_dir() / "state" / "codegraph_left_out" / f"{graph}.json"


def _load(graph: str) -> "Dict[str, Any]":
    try:
        data = json.loads(_path(graph).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    for key in ("pending", "told"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def _added_folder(path: str) -> Optional[str]:
    """The folder of ``path`` one of the added names left out; ``None`` when
    an older default name is above it (it had no entries then)."""
    parts = path.replace("\\", "/").split("/")
    for i, part in enumerate(parts[:-1]):
        if part in ADDED_PARTS:
            return "/".join(parts[:i + 1])
        if part in CODEGRAPH_IGNORE_PARTS:
            return None
    return None


def note(collection: str, removed: "Iterable[Tuple[str, str]]") -> None:
    """Remember the ``(source root, path)`` of entries just deleted from
    ``collection`` (``<graph>_<class>``) because they are left out. Best
    effort: a lost note never fails a clean-up."""
    found: _Folders = {}
    for source, path in removed:
        folder = _added_folder(path)
        if folder:
            counts = found.setdefault(source, {})
            counts[folder] = counts.get(folder, 0) + 1
    if not found:
        return
    from vco_lib.atomic import atomic_write_json, exclusive_file_lock

    graph = collection.rpartition("_")[0]
    try:
        path_ = _path(graph)
        path_.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(path_.with_name(path_.name + ".lock")):
            state = _load(graph)
            for source, counts in found.items():
                # A folder the user's own file had brought back is left out by
                # the user's next edit of that file, not by the update.
                applied = applied_rules(source, graph) if source else None
                told = state["told"].get(source, {})
                pending = state["pending"].setdefault(source, {})
                for folder, n in counts.items():
                    if folder in told or (applied is not None and applied.decide(
                            tuple(folder.split("/")), is_dir=True)[1]):
                        continue
                    pending[folder] = pending.get(folder, 0) + n
            atomic_write_json(path_, state)
    except Exception as exc:  # noqa: BLE001 — bookkeeping only
        print(f"⚠️  code graph: could not note folders left out by default ({exc})", file=sys.stderr)


def _still_out(root: str, folder: str) -> bool:
    """Is ``folder`` there, and left out by its name alone?"""
    parts = (*folder.split("/"), "x")
    reason = exclusion_reason(parts, CODEGRAPH_IGNORE_PARTS, rules_for(root))
    return (Path(root) / folder).is_dir() and str(reason).startswith("directory ")


def bring_back_line(folder: str) -> str:
    """The ``.vcoignore`` line for exactly this folder."""
    return "!/" + re.sub(r"([\\*?\[])", r"\\\1", folder) + "/"


def tell(project_root: "str | Path", graph: str) -> bool:
    """Write the entry when folders were noted since the last one. Never raises."""
    from vco_lib.atomic import atomic_write_json, exclusive_file_lock
    from vco_lib.deferral_emit import emit

    project = str(project_root)
    try:
        if not _load(graph)["pending"]:
            return False
        with exclusive_file_lock(_path(graph).with_name(_path(graph).name + ".lock")):
            state = _load(graph)
            new = {s: {f: n for f, n in folders.items() if _still_out(s or project, f)}
                   for s, folders in state["pending"].items()}
            new = {s: folders for s, folders in new.items() if folders}
            if new:
                # One entry per project: folders told in the last days stay in it.
                shown = state["told"] if time.time() - float(state.get("told_at") or 0) < SHOWN_FOR_S else {}
                shown = {s: {**shown.get(s, {}), **new.get(s, {})} for s in {*shown, *new}}
                if not emit(Path(project), _entry(project, graph, shown)):
                    return False
                for source, folders in new.items():
                    state["told"].setdefault(source, {}).update(folders)
                state["told_at"] = time.time()
            state["pending"] = {}
            atomic_write_json(_path(graph), state)
        return bool(new)
    except Exception as exc:  # noqa: BLE001 — a notice never fails its caller
        print(f"⚠️  code graph: could not tell about folders left out by default ({exc})", file=sys.stderr)
        return False


def moved(graph: str, old_root: "str | Path", new_root: "str | Path") -> None:
    """The project moved: what is noted for its old folder is about the new
    one, and an entry its ledger carries names the new paths. Never raises."""
    from vco_lib.atomic import atomic_write_json, exclusive_file_lock
    from vco_lib.deferral_emit import emit
    from vco_lib.deferral_report import DeferralReport

    old, new = Path(old_root).as_posix(), Path(new_root).as_posix()
    try:
        if not _path(graph).exists():
            return
        with exclusive_file_lock(_path(graph).with_name(_path(graph).name + ".lock")):
            state = _load(graph)
            for folders in (state["pending"], state["told"]):
                if old in folders:
                    folders[new] = {**folders.pop(old), **folders.get(new, {})}
            atomic_write_json(_path(graph), state)
        if DeferralReport.read(Path(new_root)).has_condition(CONDITION_ID):
            emit(Path(new_root), _entry(str(new_root), graph, state["told"]))
    except Exception as exc:  # noqa: BLE001 — a notice never fails its caller
        print(f"⚠️  code graph: could not update the note on folders left out by default ({exc})",
              file=sys.stderr)


def _entry(project: str, graph: str, folders: _Folders):
    from vco_lib.deferral_report import DeferralEntry

    rows = [(source or project, folder, n) for source in sorted(folders)
            for folder, n in sorted(folders[source].items())]
    listed = "; ".join(
        f"`{folder}` in {root} ({n} entries): `{bring_back_line(folder)}`"
        for root, folder, n in rows[:_MAX_NAMED])
    if len(rows) > _MAX_NAMED:
        listed += f"; and {len(rows) - _MAX_NAMED} more"
    return DeferralEntry(
        condition_id=CONDITION_ID,
        title="Folders with third-party names left the code graph",
        detected=(
            "Since v0.2.113 the code graph leaves out more folders that hold third-party code by their name. "
            f"These were indexed before and are not any more, each with the line that brings it back: {listed}."),
        why_deferred=(
            "Nothing is pending. If one of them is your own code, put its line in the "
            f"`{IGNORE_FILE}` file of the folder named beside it (create the file if there is none); the next code "
            "graph update indexes it again. This note goes away by itself after two weeks."),
        command_to_apply="(none: only if you want a folder back, add its line to .vcoignore)",
        severity="info",
        dismiss_fields={"graph": graph, "folders": [f"{root}/{folder}" for root, folder, _n in rows]},
    )


def still_current(project_root: "str | Path", graph: str) -> bool:
    """Does the entry still say something the reader may want to act on?"""
    state = _load(graph)
    return time.time() - float(state.get("told_at") or 0) < SHOWN_FOR_S and any(
        _still_out(source or str(project_root), folder)
        for source, folders in state["told"].items() for folder in folders)
