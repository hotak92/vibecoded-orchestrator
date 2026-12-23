# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The files a chat changed lately, for the pre-compaction snapshot (A-078).

The one home of the "Recently Modified Files" list that
``pre-compact-save.{sh,ps1}`` write before every compaction. Until v0.2.113
each shell had its own walk: the ``.sh`` one read all of ``.claude/worktrees``
and ``.claude/logs`` before dropping them, the ``.ps1`` one enumerated
``.git``, ``.venv`` and ``node_modules`` too. Here a directory that is not
listed is never entered.

CLI: ``python -m vco_lib.recent_files --project DIR`` with the hook payload on
stdin; prints up to ``VCO_SNAPSHOT_FILELIST_N`` (default 30) absolute paths,
newest first.
"""
from __future__ import annotations

import argparse
import heapq
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence

from vco_lib.codegraph_row_classify import CODEGRAPH_IGNORE_PARTS
from vco_lib.codegraph_source_filter import NEEDS_MANIFEST
from vco_lib.env_values import env_int
from vco_lib.lane_reservation import LANES_SUFFIX
from vco_lib.console_text import read_stdin_utf8

COUNT_ENV = "VCO_SNAPSHOT_FILELIST_N"
DEFAULT_COUNT = 30
SUFFIXES = (".py", ".md", ".json", ".yaml")

#: Directories of ``<project>/.claude`` that hold VCO's own running state.
CLAUDE_STATE_DIRS = frozenset({"state", "logs", "worktrees", "backups"})
SNAPSHOT_REL = (".claude", "context", "pre-compact-snapshot.md")
MARKER_REL = (".claude", "context", "last-compact-marker")


def _candidates(project: str) -> Iterator[tuple[float, str]]:
    claude = os.path.join(project, ".claude")
    snapshot = os.path.join(project, *SNAPSHOT_REL)
    stack = [project]
    while stack:
        directory = stack.pop()
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if (entry.name in CODEGRAPH_IGNORE_PARTS and entry.name not in NEEDS_MANIFEST
                                or entry.name.endswith(LANES_SUFFIX)
                                or directory == claude and entry.name in CLAUDE_STATE_DIRS):
                            continue
                        stack.append(entry.path)
                    elif (entry.name.lower().endswith(SUFFIXES) and entry.path != snapshot
                          and entry.is_file()):
                        yield entry.stat().st_mtime, entry.path
                except OSError:
                    continue


def recent_files(project: "str | Path", *, since: Optional[float], count: int) -> list[str]:
    """Up to *count* paths modified after *since*, newest first."""
    found = (row for row in _candidates(str(project)) if since is None or row[0] > since)
    return [path for _mtime, path in heapq.nlargest(count, found)]


def boundary(project: "str | Path", payload: Mapping[str, object]) -> Optional[float]:
    """When this chat's list starts: the last compaction (the marker the hook
    writes), else the transcript's first entry, else ``None`` (no limit)."""
    try:
        return float(Path(project).joinpath(*MARKER_REL).read_text(encoding="utf-8-sig").strip())
    except (OSError, ValueError):
        pass
    try:
        with open(str(payload.get("transcript_path") or ""), encoding="utf-8",
                  errors="replace") as fh:
            stamp = json.loads(fh.readline())["timestamp"]
        started = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return started.timestamp()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m vco_lib.recent_files",
                                     description="Files modified since the last compaction.")
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        payload = json.loads(read_stdin_utf8())
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    count = env_int(COUNT_ENV, DEFAULT_COUNT, minimum=1)
    for path in recent_files(args.project, since=boundary(args.project, payload), count=count):
        print(path)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the hooks
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    sys.exit(main())
