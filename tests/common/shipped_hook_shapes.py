# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Every hook REGISTRATION SHAPE VCO ever shipped, read from git history.

The committed fixture ``tests/fixtures/shipped_hook_shapes.json`` is this
module's output: one row per distinct (OS, event, matcher, command, keys) that
a release tag or a mainline commit carried in a settings template, or in the
``.claude/settings.json`` the repository itself tracked until v0.2.10 (what a
root install of that era ran on). Tests read the fixture, so they need no git
history; ``tests/test_v02113_hook_timeouts_reach_projects.py`` compares it
with the history when the tags are there.

Run it after changing a registration in a settings template::

    python -m tests.common.shipped_hook_shapes

It ADDS the working tree's templates (``first_seen: "unreleased"``) and
whatever the history holds, and never drops a row: the row a change leaves
behind is what the next update must recognise in an installed project.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "shipped_hook_shapes.json"

#: (path in the tree, OS flavour). ``settings.json.template`` was the Linux
#: template before the two OS templates existed (v0.1.x).
SOURCES = (
    ("templates/settings.json.linux.template", "linux"),
    ("templates/settings.json.template", "linux"),
    (".claude/settings.json", "linux"),
    ("templates/settings.json.windows.template", "windows"),
)


def _git(*args: str) -> str:
    proc = subprocess.run(["git", "-C", str(REPO_ROOT), *args],
                          capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def release_tags() -> list[str]:
    return [t for t in _git("tag", "--sort=creatordate").split() if t.startswith("v")]


def _revisions() -> Iterator[str]:
    yield from release_tags()
    # Installs were also taken from `main` between releases.
    yield from reversed(_git("log", "--first-parent", "--format=%h", "HEAD", "--",
                             *(p for p, _ in SOURCES)).split())


def handlers(doc: dict) -> Iterator[tuple[str, str, dict]]:
    """``(event, matcher, inner hook)`` of every registration in ``doc``."""
    for event, groups in (doc.get("hooks") or {}).items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            for hook in group.get("hooks", []):
                yield event, group.get("matcher") or "", hook


def rows_of(doc: dict, os_name: str) -> Iterator[dict[str, Any]]:
    for event, matcher, hook in handlers(doc):
        yield {"os": os_name, "event": event, "matcher": matcher, "hook": hook}


def key_of(row: dict) -> str:
    return json.dumps({k: row[k] for k in ("os", "event", "matcher", "hook")},
                      sort_keys=True)


def collect() -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for rev in _revisions():
        for path, os_name in SOURCES:
            text = _git("show", f"{rev}:{path}")
            if not text:
                continue
            for row in rows_of(json.loads(text), os_name):
                seen.setdefault(key_of(row), {**row, "first_seen": rev})
    return sorted(seen.values(), key=key_of)


def load() -> list[dict[str, Any]]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def current() -> list[dict[str, Any]]:
    return [row for path, os_name in SOURCES if path.startswith("templates/")
            and (REPO_ROOT / path).is_file()
            for row in rows_of(json.loads((REPO_ROOT / path).read_text("utf-8")), os_name)]


def main() -> int:
    merged = {key_of(r): r for r in collect()}
    for row in (load() if FIXTURE.is_file() else []) + current():
        merged.setdefault(key_of(row), {"first_seen": "unreleased", **row})
    rows = [merged[k] for k in sorted(merged)]
    body = ",\n".join(json.dumps(r, sort_keys=True) for r in rows)
    FIXTURE.write_text(f"[\n{body}\n]\n", encoding="utf-8")
    print(f"{len(rows)} shapes -> {FIXTURE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
