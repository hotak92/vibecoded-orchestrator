# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE consent question of ``install.py`` (v0.2.111 PN-3, plan §7 seam 7).

The rule (v0.2.110 P3, owner 2026-12-14): an installer side effect that the
user must agree to — installing a package, downloading a third-party runtime —
is asked on an interactive terminal, and ONLY an interactive yes is consent.
``--yes``, ``--quiet`` or a stdin that is not a terminal is NOT consent: the
caller does not act, and says what to run to act later (usually a deferral).

The question is ``[Y/n]``: Enter or ``y``/``yes`` agree, anything else
declines, and a closed stdin (EOF) or Ctrl-C declines.

Sites in ``install.py`` that keep their own prompt, and why (their semantics
differ, so sharing this function would change behaviour):

* ``_bootstrap_install_missing`` — a non-TTY run proceeds WITHOUT asking (the
  ``--install-missing`` flag itself is the consent);
* ``_prompt_adopt_decision`` — a three-way choice menu;
* ``_audit_and_offer_env_secret_migration`` — a ``Y/n/details`` loop;
* ``_maybe_install_lean_ctx`` — ``--quiet`` on a terminal still asks there;
* ``_ensure_collections`` — a non-interactive run proceeds;
* ``_prompt_storage_location`` — a choice menu;
* ``_maybe_prompt_rebuild_collections`` (``[y/N]``) and ``_run_uninstall``'s
  confirms — default no / ``--yes`` approves.
"""
from __future__ import annotations

import sys
from typing import Any, Callable, Optional

__all__ = ["consent", "is_interactive"]


def is_interactive(args: Any, *, stdin_isatty: Optional[bool] = None) -> bool:
    """Whether this run can collect consent: no ``--yes``, no ``--quiet``, and
    stdin is a terminal. ``stdin_isatty`` is the test seam."""
    if bool(getattr(args, "yes", False)) or bool(getattr(args, "quiet", False)):
        return False
    if stdin_isatty is None:
        try:
            return bool(sys.stdin and sys.stdin.isatty())
        except (ValueError, OSError):
            return False
    return bool(stdin_isatty)


def consent(
    args: Any,
    text: str,
    *,
    input_fn: Optional[Callable[[str], str]] = None,
    stdin_isatty: Optional[bool] = None,
) -> bool:
    """Ask ``text`` (a ``[Y/n]`` question) and return True only on an
    interactive yes. Non-interactive runs return False WITHOUT asking."""
    if not is_interactive(args, stdin_isatty=stdin_isatty):
        return False
    try:
        answer = (input_fn or input)(text).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in ("", "y", "yes")
