# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Let Claude Code use a model's whole context window (owner 2026-12-26).

Claude Code's own default (``auto``) compacts a chat on a 1M model near 400k
tokens. A size saved with ``/autocompact`` belongs to one model VERSION, so it
stops applying when a new version comes out. Install and update therefore set
the key that covers every model, ``"autoCompactWindow": 1000000``, in the USER
settings file (``~/.claude/settings.json``, or ``$CLAUDE_CONFIG_DIR``). Claude
Code caps it at the model's real window, so smaller models are unaffected.

User settings only, never a project's ``.claude/settings.json``: a project value
outranks what the user saves with ``/autocompact``, and the command would stop
working in every VCO project. In the user file a size saved for a model wins.

Once per file (:mod:`vco_lib.once_per_file`): a value already there is kept, and
a key the user removes or changes is not put back.

Run by :mod:`vco_lib.machine_migrations` in the install's venv as ``python -m
vco_lib.claude_full_context``; one JSON object on stdout.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from vco_lib import once_per_file

SETTING = "autoCompactWindow"
WINDOW = 1_000_000
LEDGER_BASENAME = "claude-full-context.json"


def settings_path() -> Path:
    """Claude Code's user settings file (a symlinked one: the file it names)."""
    from vco_lib.paths import claude_user_dir  # noqa: PLC0415

    folder = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    pinned = os.environ.get("VCT_CLAUDE_DIR", "").strip()
    base = Path(folder).expanduser() if folder and not pinned else claude_user_dir()
    return (base / "settings.json").resolve()


def _add(settings: dict[str, Any]) -> bool:
    if SETTING in settings:
        return False
    settings[SETTING] = WINDOW
    return True


def set_default(*, path: Optional[Path] = None,
                ledgers: Optional[Sequence[Path]] = None) -> dict[str, Any]:
    """Set the window once. No Claude Code folder yet: nothing to do or record,
    the next update looks again."""
    target = path or settings_path()
    if not target.parent.is_dir():
        return {"ok": True, "targets": [], "message": f"{target.parent} does not exist yet"}
    return once_per_file.apply_once(
        [str(target)], lambda p: once_per_file.edit_file(p, _add),
        label="Claude Code context-window ledger",
        ledgers=ledgers or once_per_file.default_ledgers(LEDGER_BASENAME))


def main() -> int:
    result = set_default()
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":  # pragma: no cover - run by vco_lib.machine_migrations
    sys.exit(main())
