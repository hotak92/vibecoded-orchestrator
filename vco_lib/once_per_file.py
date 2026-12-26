# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Put one value into a USER-OWNED settings file, once per file, ever.

Install and update offer a few defaults to files the user owns (VS Code's and
Claude Code's user settings). The rule for all of them: a file the value was
added to, or already had it, is never edited again, so a value the user removes
or changes stays as they left it. A file that could not be edited is retried by
the next update.

What was done is recorded in a ledger kept twice, under ``<vct_root>`` and in
the install root (:func:`default_ledgers`): with one of them lost, the other
still knows the answer.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from vco_lib import vscode_settings as vs

ADDED, PRESENT, REFUSED = "added", "present", "refused"

#: Edits the parsed settings in place; ``False`` when there is nothing to add.
Edit = Callable[[dict[str, Any]], bool]


def default_ledgers(basename: str) -> tuple[Path, Path]:
    """The two copies of a ledger. The caller runs with the install root as cwd."""
    from vco_lib.paths import vct_root_dir  # noqa: PLC0415

    return (vct_root_dir() / vs.STASH_SUBDIR / basename,
            Path.cwd().joinpath("state", "install", basename))


def edit_file(path: Path, edit: Edit) -> dict[str, Any]:
    """Apply ``edit`` to one settings file (JSONC kept, backup, atomic write)."""
    row: dict[str, Any] = {"path": str(path), "status": PRESENT, "backup_path": None,
                           "message": ""}
    try:
        settings, original = vs._load_settings(path)
        if not edit(settings):
            return row
        row["backup_path"], _state = vs._write_settings(
            path, settings, original_text=original, existed=path.exists())
        row["status"] = ADDED
    except vs.SettingsRefused as exc:
        row.update(status=REFUSED, message=exc.message)
    except OSError as exc:
        row.update(status=REFUSED, message=str(exc))
    return row


def _recorded(ledger: Path) -> Optional[dict[str, str]]:
    """``{path: status}``, ``{}`` before the first run, ``None`` when a ledger
    exists but cannot be read (then nothing may be edited: it may hold a file
    whose value the user removed)."""
    try:
        files = json.loads(ledger.read_text(encoding="utf-8"))["files"]
        return {str(k): str(v) for k, v in files.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def apply_once(paths: Sequence[str], apply: Callable[[Path], dict[str, Any]], *,
               ledgers: Sequence[Path], label: str) -> dict[str, Any]:
    """Run ``apply`` on every path no ledger knows yet; ``label`` names the
    ledger in messages. Returns ``{"ok", "targets", "message"}``."""
    recorded: dict[str, str] = {}
    kept = [_recorded(path) for path in ledgers]
    for path, files in zip(ledgers, kept):
        if files is None:
            return {"ok": False, "targets": [], "message": f"{path} cannot be read"}
        # "added" / "present" in either copy is final; "refused" is not.
        recorded.update({k: v for k, v in files.items() if recorded.get(k) not in (ADDED, PRESENT)})
    todo = [p for p in paths if recorded.get(p) not in (ADDED, PRESENT)]
    if not todo and all(files == recorded for files in kept):
        return {"ok": True, "targets": [], "message": "nothing to do"}
    # Recorded BEFORE the edit: if the record cannot be kept, a later run could
    # put back a value the user removed.
    record = {**recorded, **{p: ADDED for p in todo}}

    def _save(content: dict[str, str], to: Sequence[Path] = ledgers) -> None:
        for path in to:
            vs._write_owner_only_json(
                path, {"files": content, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                label=label, reason="once_ledger_not_lockable")

    try:
        _save(record)
    except (vs.SettingsRefused, OSError) as exc:
        # One copy may already say "added" for an edit that is not made: take
        # that back, or no later update would try again.
        for path in ledgers:
            try:
                if _recorded(path) == record:
                    _save(recorded, [path])
            except (vs.SettingsRefused, OSError):
                pass
        return {"ok": False, "targets": [], "message": f"cannot write the {label}: {exc}"}
    rows = [apply(Path(p)) for p in todo]
    record.update({row["path"]: row["status"] for row in rows})
    message = "; ".join(row["message"] for row in rows if row["status"] == REFUSED)
    try:
        _save(record)
    except (vs.SettingsRefused, OSError) as exc:
        message = "; ".join(filter(None, [message, f"cannot write the {label}: {exc}"]))
    return {"ok": not message, "targets": rows, "message": message}
