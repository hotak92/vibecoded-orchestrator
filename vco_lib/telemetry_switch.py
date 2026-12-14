# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The telemetry master switch ``VCT_TELEMETRY``: its one resolver and its
one writer (v0.2.111).

Nothing leaves the machine unless this switch AND the per-category consent
(``~/.vibecoded/config.json``, e.g. ``rl_data``) are on (docs/TELEMETRY.md).
The switch has ONE home: the ``VCT_TELEMETRY`` line of the orchestrator
root's ``.env``. ``install.py`` writes it first
(:func:`vco_lib.install_env.render_install_env_tail`); from then on
:func:`set_master` is the only thing that changes it — the launcher's
Preferences / Telemetry page (``services::vco_lib_bridge::telemetry_master``)
and ``vct-cli telemetry on|off`` (the hub's ``/cli/telemetry`` routes) both run
``python -m vco_lib.telemetry_switch``.

The rule (:func:`resolve`) — the process environment first: a non-empty
``VCT_TELEMETRY``, else a non-empty alias ``VIBECODED_TELEMETRY``, decides
(on or off); else the LAST ``VCT_TELEMETRY`` assignment of the ``.env``
under THE line grammar (:func:`vco_lib.envfile.parse_env_line`: optional
``export``, one matching quote pair, CRLF); else off. On is
``true`` / ``1`` / ``yes`` / ``on`` in any case, whitespace ignored
(:func:`is_on`); anything else is off.

The Stop hook ``templates/hooks/session-stop-telemetry-upload.sh`` / ``.ps1``
applies the same rule in shell, before any interpreter starts (the hot path).
The shared case table ``tests/fixtures/telemetry_master_switch_cases.json``
locks the three together: ``tests/test_v0111_telemetry_master_switch.py``
runs every case through :func:`resolve`, the bash hook and, where ``pwsh``
exists, the PowerShell hook.

The ``.env`` holds secrets: no function here logs, returns or raises with its
content; the writer's temp file is a 0600 sibling in the same directory.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

MASTER_KEY = "VCT_TELEMETRY"
#: Read-time alias (B7, 2026-05-01); never written.
ALIAS_KEY = "VIBECODED_TELEMETRY"
ON_VALUES = frozenset({"true", "1", "yes", "on"})

#: Where :func:`resolve` found the deciding value.
SOURCE_ENVIRONMENT = "environment"
SOURCE_ENV_FILE = "env_file"
SOURCE_DEFAULT = "default"

# Windows: os.replace fails with a sharing violation (PermissionError) while
# another process holds the .env open without FILE_SHARE_DELETE — an editor,
# an antivirus scan. Such holds are usually brief, so the write is retried a
# few times before the error is reported. On POSIX a PermissionError is final.
_RETRY_SHARING_VIOLATIONS = os.name == "nt"
_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_S = 0.2


@dataclass(frozen=True)
class MasterState:
    on: bool
    source: str


def is_on(value: str) -> bool:
    """The on-rule: ``true`` / ``1`` / ``yes`` / ``on``, any case, any
    whitespace removed (the hook's ``tr -d '[:space:]'``)."""
    return "".join(value.split()).lower() in ON_VALUES


def env_file(root: Path) -> Path:
    """The switch's home: ``<orchestrator root>/.env``."""
    return Path(root) / ".env"


def resolve(root: Path, environ: Optional[Mapping[str, str]] = None) -> MasterState:
    """The master switch as the process with ``environ`` (default: this
    one's) sees it. Raises ``OSError`` when the ``.env`` exists but cannot be
    read (the message names the path only)."""
    from vco_lib.envfile import env_value

    env = os.environ if environ is None else environ
    for key in (MASTER_KEY, ALIAS_KEY):
        value = env.get(key)
        if value:  # an empty value counts as unset, as in the hook
            return MasterState(is_on(value), SOURCE_ENVIRONMENT)
    path = env_file(root)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return MasterState(False, SOURCE_DEFAULT)
    except OSError as exc:
        raise OSError(f"cannot read {path}: {exc.strerror or type(exc).__name__}") from None
    value = env_value(text, MASTER_KEY, last_wins=True)
    if value is None:
        return MasterState(False, SOURCE_DEFAULT)
    return MasterState(is_on(value), SOURCE_ENV_FILE)


def set_master(root: Path, on: bool) -> str:
    """Turn the switch in ``<root>/.env`` on or off. Returns ``"set"`` or
    ``"unchanged"``.

    When the line that wins (the last ``VCT_TELEMETRY`` assignment) already
    reads as asked, the file is left untouched. Otherwise THAT line becomes
    ``VCT_TELEMETRY=true|false`` (keeping its ``export`` and indent), or the
    line is appended when there is none (:func:`vco_lib.envfile.set_assignment`);
    every other byte stays as it was, line endings included. The write is a
    same-directory temp file + atomic rename that keeps the file's mode
    (:func:`vco_lib.atomic.atomic_rewrite_text`); no backup is left.

    Raises ``FileNotFoundError`` when there is no ``.env`` (the installer
    creates it; a one-line file here would hide its missing keys from the
    next install), ``ValueError`` when it is not UTF-8 text, ``OSError`` when
    it cannot be read or replaced.
    """
    from vco_lib.atomic import atomic_rewrite_text
    from vco_lib.envfile import env_value, set_assignment

    path = env_file(root)
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            prior = handle.read()
    except FileNotFoundError:
        raise FileNotFoundError(
            f"{path} does not exist; the VCO installer creates it (run its repair)"
        ) from None
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not UTF-8 text; it was left unchanged") from None
    except OSError as exc:
        raise OSError(f"cannot read {path}: {exc.strerror or type(exc).__name__}") from None

    current = env_value(prior, MASTER_KEY, last_wins=True)
    if current is not None and is_on(current) == on:
        return "unchanged"
    text = set_assignment(prior, MASTER_KEY, "true" if on else "false", last=True)
    attempts = 0
    while True:
        try:
            atomic_rewrite_text(path, text)
            return "set"
        except PermissionError as exc:
            attempts += 1
            if not _RETRY_SHARING_VIOLATIONS or attempts >= _REPLACE_ATTEMPTS:
                raise OSError(
                    f"cannot replace {path}: {exc.strerror or 'permission denied'}"
                    + (" (another program may have it open, or it is read-only)"
                       if _RETRY_SHARING_VIOLATIONS else "")
                ) from None
            time.sleep(_REPLACE_BACKOFF_S)
        except OSError as exc:
            raise OSError(f"cannot replace {path}: {exc.strerror or type(exc).__name__}") from None


def _state_json(root: Path) -> dict:
    state = resolve(root)
    return {"on": state.on, "source": state.source, "env_file": str(env_file(root))}


def _main(argv: "list[str] | None" = None) -> int:
    """``python -m vco_lib.telemetry_switch status --root R`` /
    ``... set --root R (--on | --off)`` — one JSON object on stdout:
    ``{"ok": true, "on": …, "source": …, "env_file": …}`` (``set`` adds
    ``"action"``: ``"set"`` / ``"unchanged"``), or
    ``{"ok": false, "error": …, "message": …}`` with exit status 4."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="python -m vco_lib.telemetry_switch")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_status = sub.add_parser("status", help="print the master switch as this process sees it")
    p_status.add_argument("--root", required=True, help="the orchestrator root (holds .env)")
    p_set = sub.add_parser("set", help="turn the master switch on or off in <root>/.env")
    p_set.add_argument("--root", required=True, help="the orchestrator root (holds .env)")
    which = p_set.add_mutually_exclusive_group(required=True)
    which.add_argument("--on", dest="on", action="store_true")
    which.add_argument("--off", dest="on", action="store_false")
    args = parser.parse_args(argv)
    root = Path(args.root)
    try:
        if args.cmd == "set":
            action = set_master(root, args.on)
            reply = {"ok": True, "action": action, **_state_json(root)}
        else:
            reply = {"ok": True, **_state_json(root)}
    except (ValueError, OSError) as exc:
        code = "set_failed" if args.cmd == "set" else "read_failed"
        print(json.dumps({"ok": False, "error": code, "message": str(exc)}))
        return 4
    print(json.dumps(reply))
    return 0


__all__ = [
    "ALIAS_KEY",
    "MASTER_KEY",
    "MasterState",
    "env_file",
    "is_on",
    "resolve",
    "set_master",
]


if __name__ == "__main__":
    raise SystemExit(_main())
