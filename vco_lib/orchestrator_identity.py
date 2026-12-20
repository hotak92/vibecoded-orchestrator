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

"Which clone does this path belong to" is
:func:`orchestrator_root_of`: a registered path such as ``<root>/.venv/bin/python``
belongs to a clone iff the directory above its install marker passes
``is_orchestrator_clone`` — a marker under another module's repository or a
plain project venv belongs to no orchestrator.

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
from typing import Callable, Optional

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


def orchestrator_root_of(
    path: str,
    is_clone: Optional[Callable[[Path], bool]] = None,
) -> Optional[str]:
    """The orchestrator clone ``path`` belongs to, as the root's own string, or
    ``None`` when it belongs to none.

    ``path`` is one absolute path of an MCP entry (``command`` or ``args[0]``).
    The directory above its first whole-component install marker
    (:data:`INSTALL_PATH_MARKERS` — ``<root>/.venv/...`` and
    ``<root>/claude_mcp_servers/...`` both give ``<root>``) is the root
    candidate, and it counts only when it passes :func:`is_orchestrator_clone`.
    So a marker under a directory whose ``vct-module.json`` names another
    module, or under a plain project venv, belongs to no orchestrator clone —
    and a damaged or id-less manifest answers exactly what the identity rule
    answers.

    The split is pure string logic on either separator, so ``C:\\``, ``c:/`` and
    UNC shapes resolve on any host. ``is_clone`` is the disk probe; it
    defaults to :func:`is_orchestrator_clone`, resolved per call, and callers
    that must not touch the disk inject their own. Never raises.
    """
    root = orchestrator_root_candidate(path)
    if root is None:
        return None
    probe = is_clone if is_clone is not None else is_orchestrator_clone
    return root if probe(Path(root)) else None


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


def _canonical_containment_key(value: str) -> str:
    if not value:
        return ""
    try:
        resolved = str(Path(value).resolve(strict=True))
    except (OSError, RuntimeError):
        resolved = value
    return _containment_key(resolved)


def path_is_inside_install_root(candidate: str, install_root: str) -> bool:
    """True iff ``candidate`` is the install root or is nested beneath it.

    Both sides are canonicalised when possible, with the raw string as the
    fallback for a missing/unresolvable path. Windows-shaped paths strip a
    verbatim prefix and case-fold ASCII; POSIX paths stay case-sensitive.
    This deliberately does not infer case-insensitivity for macOS filesystems.
    MUST MATCH ``install_root.rs::exe_is_inside``.
    """
    if not looks_absolute_path(candidate):
        return False
    root = _canonical_containment_key(install_root)
    if not root:
        return False
    cand = _canonical_containment_key(candidate)
    return cand == root or cand.startswith(root.rstrip("/") + "/")
