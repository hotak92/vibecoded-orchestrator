# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The Python home of the install-root IDENTITY rule (v0.2.100 F-W1-05).

A directory is an orchestrator clone iff it carries the structural markers
(``vct-module.json``, OR ``install.py`` + ``CLAUDE.md``) AND its
``vct-module.json`` parses to an object whose ``id`` is exactly
``"orchestrator"`` (exact match — not the class-name normalisation of
``vco_lib.project_identity``).

MUST MATCH ``launcher/src-tauri/vct-launcher-core/src/services/install_root.rs``
(``is_orchestrator_clone`` / ``looks_like_orchestrator_root`` /
``manifest_id``): the launcher boot path resolves its clone in Rust because no
venv is guaranteed there (a rule-C mirror). Both sides run
``tests/fixtures/install_root_cases.json`` —
``tests/test_v02100_install_root_identity.py`` drives THIS module with it.

Related but deliberately different predicate:
:func:`vco_lib.paths.looks_like_orchestrator_root` answers "is ``.claude/``
first-party SOURCE in this tree" (``vco_lib/`` + ``.claude/``) for code-graph
indexing and the interpreter ladder; it must stay true for development
checkouts and test trees that carry no manifest, so it is a structural
heuristic, not identity. Anything that must know "this IS the orchestrator
install" (a pointer written into other projects, the install root) uses
:func:`is_orchestrator_clone`.

Containment has two separate questions. :func:`path_is_inside_install_root`
mirrors the launcher's FILE-IDENTITY guard and follows the whole candidate.
:func:`path_sits_inside_install_root` is the MCP-OWNERSHIP predicate: it
resolves the candidate's parent non-strictly but keeps its leaf, so a venv's
``python -> python3 -> /usr/bin/python3`` stays inside its install. Windows-
shaped ownership paths are normalised lexically, never through the host disk.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

ORCHESTRATOR_MODULE_ID = "orchestrator"  # must match install_root.rs ORCHESTRATOR_MODULE_ID
MANIFEST_NAME = "vct-module.json"

#: Path components whose PARENT directory is an install root in a path VCO
#: registers for its MCP servers: ``<root>/.venv/<bin>/python`` and
#: ``<root>/claude_mcp_servers/<server>/server.py``.
INSTALL_PATH_MARKERS = (".venv", "claude_mcp_servers")

#: The first marker that is a WHOLE path component (a separator or either end
#: on both sides), under either separator.
_INSTALL_MARKER_RE = re.compile(
    r"(?:^|[\\/])(" + "|".join(re.escape(m) for m in INSTALL_PATH_MARKERS) + r")(?=[\\/]|$)"
)


def has_root_markers(d: Path) -> bool:
    """must match install_root.rs::looks_like_orchestrator_root"""
    d = Path(d)
    try:
        return (d / MANIFEST_NAME).is_file() or (
            (d / "install.py").is_file() and (d / "CLAUDE.md").is_file())
    except OSError:
        return False


def manifest_id(d: Path) -> Optional[str]:
    """must match install_root.rs::manifest_id"""
    try:
        data = json.loads((Path(d) / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    mid = data.get("id")
    return mid if isinstance(mid, str) else None


def is_orchestrator_clone(d: Path) -> bool:
    """must match install_root.rs::is_orchestrator_clone. Never raises."""
    return has_root_markers(d) and manifest_id(d) == ORCHESTRATOR_MODULE_ID


def orchestrator_root_candidate(path: str) -> Optional[str]:
    """The directory above the first whole-component install marker.

    Pure string logic under either separator. A Windows drive root keeps its
    separator (``C:\\`` or ``C:/``): stripping it would produce the
    drive-relative path ``C:``. MUST MATCH
    ``stale_mcp.rs::install_root_candidate``.
    """
    marker = _INSTALL_MARKER_RE.search(path)
    if marker is None:
        return None
    raw_root = path[: marker.start()]
    root = raw_root.rstrip("\\/")
    if (
        marker.start() == 2
        and len(root) == 2
        and root[0].isascii()
        and root[0].isalpha()
        and root[1] == ":"
    ):
        return path[:3]
    return root or None


# ─── two containment questions (must match install_root.rs) ───────────────

_WINDOWS_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def looks_absolute_path(candidate: str) -> bool:
    """Absolute POSIX, UNC, or Windows drive path under either separator."""
    if not candidate:
        return False
    if candidate.startswith(("/", "\\\\")):
        return True
    return bool(_WINDOWS_DRIVE_ABS_RE.match(candidate))


def _strip_windows_verbatim_prefix(value: str) -> str:
    unc = "\\\\?\\UNC\\"
    verbatim = "\\\\?\\"
    if value.startswith(unc):
        return "\\\\" + value[len(unc):]
    if value.startswith(verbatim):
        return value[len(verbatim):]
    return value


def _windows_shaped(value: str) -> bool:
    stripped = _strip_windows_verbatim_prefix(value)
    return bool(_WINDOWS_DRIVE_RE.match(stripped)) or stripped.startswith("\\\\")


def _containment_key(value: str) -> str:
    """String key for FILE IDENTITY; ownership adds realpath/lexical rules."""
    stripped = _strip_windows_verbatim_prefix(value)
    normalized = stripped.replace("\\", "/")
    while len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized.translate(_ASCII_LOWER) if _windows_shaped(value) else normalized


def _windows_ownership_key(value: str) -> str:
    """Purely lexical Windows key: no Path/stat/realpath host-disk access."""
    stripped = _strip_windows_verbatim_prefix(value).replace("\\", "/")
    drive = _WINDOWS_DRIVE_RE.match(stripped) is not None
    unc = stripped.startswith("//")
    prefix = stripped[:2] if drive else ("//" if unc else "")
    rest = stripped[2:] if drive else stripped
    rooted = drive and rest.startswith("/")
    parts: list[str] = []
    protected = 2 if unc else 0
    for part in rest.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if len(parts) > protected:
                parts.pop()
            elif not rooted and not unc:
                parts.append(part)
            continue
        parts.append(part)
    if drive:
        key = prefix + ("/" if rooted else "") + "/".join(parts)
    elif unc:
        key = "//" + "/".join(parts)
    else:
        key = "/".join(parts)
    if key not in ("/", "//"):
        key = key.rstrip("/")
    return key.translate(_ASCII_LOWER)


def _nonstrict_realpath(value: str) -> str:
    """Non-strict realpath with a lexical (never raw-string) error fallback."""
    try:
        return os.path.realpath(value)
    except (OSError, RuntimeError):
        return os.path.normpath(os.path.abspath(value))


def _file_identity_key(value: str) -> str:
    """Whole path resolved: the self-update guard answers FILE identity."""
    if not value:
        return ""
    try:
        resolved = str(Path(value).resolve(strict=True))
    except (OSError, RuntimeError):
        resolved = value
    return _containment_key(resolved)


def _ownership_root_key(value: str) -> str:
    if not value:
        return ""
    if _windows_shaped(value):
        return _windows_ownership_key(value)
    return _containment_key(_nonstrict_realpath(value))


def _ownership_candidate_key(value: str) -> str:
    if not value or not looks_absolute_path(value):
        return ""
    if _windows_shaped(value):
        return _windows_ownership_key(value)
    # An existing directory (including an alias OF the root) is resolved whole.
    # A file leaf is not followed: venv interpreters point outside the install.
    if os.path.isdir(value):
        return _containment_key(_nonstrict_realpath(value))
    parent, leaf = os.path.split(value)
    return _containment_key(os.path.join(_nonstrict_realpath(parent), leaf))


def _inside_key(candidate: str, root: str) -> bool:
    return bool(root) and (candidate == root or candidate.startswith(root.rstrip("/") + "/"))


def path_is_inside_install_root(candidate: str, install_root: str) -> bool:
    """FILE-IDENTITY parity mirror of ``install_root.rs::exe_is_inside``.

    The WHOLE candidate is resolved, so an executable symlinked from inside the
    clone to a file outside it is outside. MCP ownership must call
    :func:`path_sits_inside_install_root` instead.
    """
    if not looks_absolute_path(candidate):
        return False
    return _inside_key(
        _file_identity_key(candidate), _file_identity_key(install_root)
    )


def path_sits_inside_install_root(install_root: str, candidate: str) -> bool:
    """MCP-OWNERSHIP: does this absolute path sit under the install root?

    The root is resolved whole. A file candidate's parent gets a NON-STRICT
    realpath (existing symlinks and ``..`` included) and its leaf stays as
    spelled, with no raw fallback. An existing directory candidate is resolved
    whole so ``candidate == root`` also holds through a directory alias.
    Windows-shaped strings are collapsed and ASCII-case-folded lexically on
    every host. MUST MATCH ``install_root.rs::path_sits_inside``.
    """
    if not looks_absolute_path(candidate):
        return False
    return _inside_key(_ownership_candidate_key(candidate), _ownership_root_key(install_root))
