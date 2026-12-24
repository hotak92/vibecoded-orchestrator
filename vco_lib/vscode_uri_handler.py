# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Let VS Code open Claude Code links without asking (owner 2026-11-12).

VS Code asks "Allow 'Claude Code' to open this URI?" for every
``vscode://anthropic.claude-code/…`` link until the extension's id is in the
user setting ``extensions.confirmedUriHandlerExtensionIds``. Install and update
add it, in the USER settings only: the setting has application scope, so VS
Code ignores it in a workspace file.

Everything about the files — which editors exist on each OS, reading JSONC,
the backup, the atomic comment-keeping write — is
:mod:`vco_lib.vscode_settings`. This module decides one thing: ONCE per
settings file. The ledger records every file the id was added to, or already
was in, and such a file is never edited again, so an entry the user removes
stays removed. A file that could not be edited is retried by the next update.
The ledger is kept twice, under ``<vct_root>`` and in the install root
(:data:`COPY_REL`): with one of them lost, the other still knows the answer.

Needs the install's venv (``vscode_settings`` imports ``model_router``), so
:mod:`vco_lib.machine_migrations` runs it as ``python -m
vco_lib.vscode_uri_handler``; one JSON object on stdout.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from vco_lib import vscode_settings as vs

EXTENSION_ID = "anthropic.claude-code"
SETTING = "extensions.confirmedUriHandlerExtensionIds"
LEDGER_BASENAME = "vscode-uri-handler.json"
COPY_REL = ("state", "install", LEDGER_BASENAME)

ADDED, PRESENT, REFUSED = "added", "present", "refused"


def ledger_path() -> Path:
    from vco_lib.paths import vct_root_dir  # noqa: PLC0415

    return vct_root_dir() / vs.STASH_SUBDIR / LEDGER_BASENAME


def confirm_extension(path: Path) -> dict[str, Any]:
    """Add :data:`EXTENSION_ID` to the list in one existing settings file."""
    row: dict[str, Any] = {"path": str(path), "status": PRESENT, "backup_path": None,
                           "message": ""}
    try:
        settings, original = vs._load_settings(path)
        ids = settings.get(SETTING, [])
        if not isinstance(ids, list):
            raise vs.SettingsRefused("not_a_list", f"`{SETTING}` in {path} is not a list")
        if any(isinstance(i, str) and i.lower() == EXTENSION_ID for i in ids):
            return row
        settings[SETTING] = [*ids, EXTENSION_ID]
        row["backup_path"], _state = vs._write_settings(
            path, settings, original_text=original, existed=True)
        row["status"] = ADDED
    except vs.SettingsRefused as exc:
        row.update(status=REFUSED, message=exc.message)
    except OSError as exc:
        row.update(status=REFUSED, message=str(exc))
    return row


def _recorded(ledger: Path) -> Optional[dict[str, str]]:
    """``{path: status}``, ``{}`` before the first run, ``None`` when a ledger
    exists but cannot be read (then nothing may be edited: it may hold a file
    whose entry the user removed)."""
    try:
        files = json.loads(ledger.read_text(encoding="utf-8"))["files"]
        return {str(k): str(v) for k, v in files.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def confirm_everywhere(*, ledgers: Optional[Sequence[Path]] = None,
                       targets: Optional[Sequence[str]] = None) -> dict[str, Any]:
    """Run :func:`confirm_extension` once per detected settings file."""
    ledgers = ledgers or (ledger_path(), Path.cwd().joinpath(*COPY_REL))
    recorded: dict[str, str] = {}
    kept = [_recorded(path) for path in ledgers]
    for path, files in zip(ledgers, kept):
        if files is None:
            return {"ok": False, "targets": [], "message": f"{path} cannot be read"}
        # "added" / "present" in either copy is final; "refused" is not.
        recorded.update({k: v for k, v in files.items() if recorded.get(k) not in (ADDED, PRESENT)})
    paths = [t.path for t in vs.detect_targets()] if targets is None else list(targets)
    todo = [p for p in paths if recorded.get(p) not in (ADDED, PRESENT)]
    if not todo and all(files == recorded for files in kept):
        return {"ok": True, "targets": [], "message": "nothing to do"}
    # Recorded BEFORE the edit: if the record cannot be kept, a later run could
    # put back an entry the user removed.
    record = {**recorded, **{p: ADDED for p in todo}}

    def _save() -> None:
        for path in ledgers:
            vs._write_owner_only_json(
                path, {"files": record, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                label="VS Code link ledger", reason="uri_ledger_not_lockable")

    try:
        _save()
    except (vs.SettingsRefused, OSError) as exc:
        return {"ok": False, "targets": [], "message": f"cannot write the VS Code link ledger: {exc}"}
    rows = [confirm_extension(Path(p)) for p in todo]
    record.update({row["path"]: row["status"] for row in rows})
    refused = [row for row in rows if row["status"] == REFUSED]
    message = "; ".join(row["message"] for row in refused)
    try:
        _save()
    except (vs.SettingsRefused, OSError) as exc:
        message = "; ".join(filter(None, [message, f"cannot write the VS Code link ledger: {exc}"]))
    return {"ok": not message, "targets": rows, "message": message}


def main() -> int:
    result = confirm_everywhere()
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":  # pragma: no cover - run by vco_lib.machine_migrations
    sys.exit(main())
