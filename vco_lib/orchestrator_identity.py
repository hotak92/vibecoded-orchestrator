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
"""
from __future__ import annotations

import json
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


# ─── path containment (must match install_root.rs::exe_is_inside) ──────────

_WINDOWS_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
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


def _containment_key(value: str) -> str:
    stripped = _strip_windows_verbatim_prefix(value)
    windows_shaped = bool(re.match(r"^[A-Za-z]:", stripped)) or stripped.startswith("\\\\")
    normalized = stripped.replace("\\", "/")
    while len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized.translate(_ASCII_LOWER) if windows_shaped else normalized


def _canonical_root_key(value: str) -> str:
    """Containment key of the install ROOT: a directory, resolved whole, so a
    root named through a directory symlink keys as the directory it names.
    The raw normalised key is the fallback when it cannot be resolved."""
    if not value:
        return ""
    try:
        resolved = str(Path(value).resolve(strict=True))
    except (OSError, RuntimeError):
        resolved = value
    return _containment_key(resolved)


def _canonical_containment_key(value: str) -> str:
    """Containment key of a candidate PATH: its parent directory is resolved
    and its leaf is kept as spelled.

    Resolving the leaf would answer "where does the FILE live", and the file
    is not what containment is about: in the standard ``python -m venv`` layout
    ``<root>/.venv/bin/python -> python3 -> /usr/bin/python3.12``, so a resolved
    leaf put the CURRENT install's own MCP launchers outside the install (the
    stale scan flagged them, the uninstall scrub left them behind). Only an
    absolute path is resolved — on POSIX the parent of a ``C:\\...`` string is
    ``.`` — and a parent that cannot be resolved (missing, unreadable) falls
    back to the normalised key.
    MUST MATCH ``install_root.rs::canonical_containment_key``.
    """
    if not value:
        return ""
    path = Path(value)
    if path.is_absolute():
        try:
            resolved = str(path.parent.resolve(strict=True) / path.name)
        except (OSError, RuntimeError):
            resolved = value
    else:
        resolved = value
    return _containment_key(resolved)


def path_is_inside_install_root(candidate: str, install_root: str) -> bool:
    """True iff ``candidate`` is the install root or is nested beneath it.

    Both sides are canonicalised when possible, with the raw string as the
    fallback for a missing/unresolvable path: the root whole, the candidate's
    parent (its leaf is kept as spelled — containment is about the PATH, not
    the file it names; see :func:`_canonical_containment_key`). Windows-shaped
    paths strip a verbatim prefix and case-fold ASCII; POSIX paths stay
    case-sensitive. This deliberately does not infer case-insensitivity for
    macOS filesystems. MUST MATCH ``install_root.rs::exe_is_inside``.
    """
    if not looks_absolute_path(candidate):
        return False
    root = _canonical_root_key(install_root)
    if not root:
        return False
    cand = _canonical_containment_key(candidate)
    return cand == root or cand.startswith(root.rstrip("/") + "/")
