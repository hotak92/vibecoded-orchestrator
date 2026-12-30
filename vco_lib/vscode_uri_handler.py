# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Let VS Code open Claude Code links without asking (owner 2026-11-12).

VS Code asks "Allow 'Claude Code' to open this URI?" for every
``vscode://anthropic.claude-code/…`` link until the extension's id is in the
user setting ``extensions.confirmedUriHandlerExtensionIds``. Install and update
add it, in the USER settings only: the setting has application scope, so VS
Code ignores it in a workspace file.

Which editors exist on each OS is :mod:`vco_lib.vscode_settings`; ONCE per
settings file, so an entry the user removes stays removed, is
:mod:`vco_lib.once_per_file`.

Needs the install's venv (``vscode_settings`` imports ``model_router``), so
:mod:`vco_lib.machine_migrations` runs it as ``python -m
vco_lib.vscode_uri_handler``; one JSON object on stdout.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from vco_lib import once_per_file
from vco_lib import vscode_settings as vs
from vco_lib.once_per_file import PRESENT as PRESENT

EXTENSION_ID = "anthropic.claude-code"
SETTING = "extensions.confirmedUriHandlerExtensionIds"
LEDGER_BASENAME = "vscode-uri-handler.json"


def confirm_extension(path: Path) -> dict[str, Any]:
    """Add :data:`EXTENSION_ID` to the list in one existing settings file."""

    def _add(settings: dict[str, Any]) -> bool:
        ids = settings.get(SETTING, [])
        if not isinstance(ids, list):
            raise vs.SettingsRefused("not_a_list", f"`{SETTING}` in {path} is not a list")
        if any(isinstance(i, str) and i.lower() == EXTENSION_ID for i in ids):
            return False
        settings[SETTING] = [*ids, EXTENSION_ID]
        return True

    return once_per_file.edit_file(path, _add)


def confirm_everywhere(*, ledgers: Optional[Sequence[Path]] = None,
                       targets: Optional[Sequence[str]] = None) -> dict[str, Any]:
    """Run :func:`confirm_extension` once per detected settings file."""
    return once_per_file.apply_once(
        [t.path for t in vs.detect_targets()] if targets is None else list(targets),
        confirm_extension, label="VS Code link ledger",
        ledgers=ledgers or once_per_file.default_ledgers(LEDGER_BASENAME))


def main() -> int:
    result = confirm_everywhere()
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":  # pragma: no cover - run by vco_lib.machine_migrations
    sys.exit(main())
