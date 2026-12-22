# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Where the Claude Code CLI (``claude``) is, for a process that may not have
the user's shell PATH (v0.2.105).

A process the launcher starts detached — the model gateway — inherits the
launcher's environment, which on Linux/macOS often lacks ``~/.local/bin``
(where Claude Code's native installer puts ``claude``). So after the PATH
lookup this resolver also tries the two install locations Claude Code itself
uses: ``<home>/.local/bin/claude`` (native installer) and
``<claude dir>/local/claude`` (the older ``claude migrate-installer`` local
install). Both are derived through :mod:`vco_lib.paths` — the one home of
the user's home and of ``~/.claude`` — never rebuilt inline.

Interactive-session callers that must find the CLI the way the user invokes
it (``vco_lib.vscode_settings``'s dogfood leg, the KG reviewer hook) keep
their PATH-only ``shutil.which("claude")`` on purpose: a stale copy in an
install-relative location must not stand in for the user's own ``claude``.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

#: The Claude Code release that introduced exec-form command hooks
#: (``args: string[]``, spawning ``command`` directly without a shell;
#: Claude Code CHANGELOG v2.1.139). VCO's Windows settings template
#: (``templates/settings.json.windows.template``) registers every hook in
#: exec form since v0.2.110; an older Claude Code ignores ``args``, spawns
#: bare ``powershell.exe`` with no arguments, and hangs until each hook's
#: timeout.
MIN_EXEC_FORM_CLAUDE_CODE_VERSION = "2.1.139"
MIN_EXEC_FORM_CLAUDE_CODE_TUPLE = (2, 1, 139)

#: Deferral condition id shared by the bundle preflight
#: (``vco_lib.bundle_settings_io``) and the doctor probe (``vco_lib.doctor``).
CID_CLAUDE_CODE_BELOW_MIN = "claude_code_below_min_version"

#: Actionable upgrade command surfaced in deferrals and doctor findings when
#: Claude Code is below :data:`MIN_EXEC_FORM_CLAUDE_CODE_VERSION` or unknown.
CLAUDE_CODE_UPGRADE_COMMAND = (
    "# Upgrade Claude Code to >= "
    f"{MIN_EXEC_FORM_CLAUDE_CODE_VERSION} (then restart VS Code / CLI):\n"
    "claude update\n"
    "# Or, if installed via npm:\n"
    "npm install -g @anthropic-ai/claude-code@latest"
)

_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_claude_version(raw: Optional[str]) -> Optional[tuple[int, int, int]]:
    """Extract ``(major, minor, patch)`` from ``claude --version`` output
    (e.g. ``'2.1.312 (Claude Code)'`` -> ``(2, 1, 312)``), or ``None`` when
    absent or unparseable."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    m = _SEMVER_RE.search(raw)
    if m is None:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def supports_hook_exec_form(version_text: Optional[str]) -> Optional[bool]:
    """Tri-state check against :data:`MIN_EXEC_FORM_CLAUDE_CODE_VERSION`.

    Returns ``True`` when ``version_text`` parses to ``>= 2.1.139``,
    ``False`` when it parses to ``< 2.1.139``, and ``None`` when absent or
    unparseable (never guesses)."""
    parsed = parse_claude_version(version_text)
    if parsed is None:
        return None
    return parsed >= MIN_EXEC_FORM_CLAUDE_CODE_TUPLE


def probe_claude_version(
    *, override: Optional[str] = None, timeout: float = 5.0
) -> Optional[str]:
    """Run ``claude --version`` on the resolved CLI and return its stripped
    stdout, or ``None`` when the CLI is absent, fails, or times out.
    Never raises."""
    cli = resolve_claude_cli(override=override)
    if not cli:
        return None
    try:
        proc = subprocess.run(
            [cli, "--version"],
            capture_output=True,
            **_text_kwargs(),
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def dict_has_exec_form_hooks(data: Any) -> bool:
    """True when parsed settings dict ``data`` declares at least one exec-form
    command hook (``args: list[str]``)."""
    from vco_lib.hooks_settings import is_exec_form  # noqa: PLC0415

    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            for item in group.get("hooks") or []:
                if is_exec_form(item):
                    return True
    return False


def has_exec_form_hooks(folder: Path) -> bool:
    """True when ``<folder>/.claude/settings.json`` (or ``settings.local.json``)
    declares at least one exec-form command hook (``args: list[str]``).
    Best-effort read-only check; returns ``False`` on missing/unparseable files."""
    from vco_lib.jsonc_edit import load_object  # noqa: PLC0415

    for leaf in ("settings.json", "settings.local.json"):
        path = Path(folder) / ".claude" / leaf
        if not path.is_file():
            continue
        loaded = load_object(path)
        if loaded is None:
            continue
        if dict_has_exec_form_hooks(loaded[0]):
            return True
    return False


def install_candidates() -> tuple[Path, ...]:
    """The install locations Claude Code uses, in the order tried."""
    from vco_lib.paths import claude_user_dir, user_home

    exe = "claude.exe" if os.name == "nt" else "claude"
    return (user_home() / ".local" / "bin" / exe,
            claude_user_dir() / "local" / exe)


def resolve_claude_cli(*, override: Optional[str] = None) -> Optional[str]:
    """The ``claude`` CLI's path, or ``None``.

    ``override`` (an explicit path a caller's own setting names) wins and is
    used only when it is a file — a wrong override answers ``None`` rather
    than silently running some other ``claude``. Otherwise PATH (PATHEXT
    honoured on Windows), then :func:`install_candidates`.
    """
    if override is not None and override.strip():
        return override if os.path.isfile(override) else None
    found = shutil.which("claude")
    if found:
        return found
    for candidate in install_candidates():
        if candidate.is_file():
            return str(candidate)
    return None
