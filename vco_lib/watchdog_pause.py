# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The watchdog pause marker, Python side (v0.2.111 P7).

MIRROR of ``launcher/src-tauri/vct-launcher-core/src/services/watchdog_pause.rs``
(class C: both sides are pinned to ``tests/fixtures/watchdog_pause_parity.json``
— ``tests/test_v02111_local_models_switch.py`` and the Rust module's own
tests read it). A marker FILE at ``<vct_root>/state/watchdog-paused/<service>``
means "stopped on purpose — no automatic restarter may start it"; its content
is never read (the writer leaves it empty). Every restarter reads it: the hub
watchdog, the launcher's services watcher, and
:func:`vco_lib.ollama_pull.ollama_paused`.

Until v0.2.111 only Rust wrote it. ``install.py --update``'s switch-over of an
Ollama-era install (:mod:`vco_lib.local_models_switch`) pauses the local model
service while it stops one container and composes another, so neither
restarter heals mid-switch — hence this writer.

``service`` must be a canonical service name (one safe path component); the
callers pass constants. Stdlib only.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

__all__ = [
    "PAUSE_DIR_REL",
    "create_pause_marker",
    "is_service_paused",
    "pause_dir",
    "pause_marker_path",
    "remove_pause_marker",
]

#: Relative to the vct root. MUST MATCH ``watchdog_pause::pause_dir``.
PAUSE_DIR_REL = Path("state") / "watchdog-paused"


def pause_dir(vct_root: Optional[Path] = None) -> Path:
    """``<vct_root>/state/watchdog-paused`` (default root:
    :func:`vco_lib.paths.vct_root_dir`)."""
    if vct_root is None:
        from vco_lib.paths import vct_root_dir  # noqa: PLC0415

        vct_root = vct_root_dir()
    return Path(vct_root) / PAUSE_DIR_REL


def pause_marker_path(service: str, vct_root: Optional[Path] = None) -> Path:
    return pause_dir(vct_root) / service


def is_service_paused(service: str, vct_root: Optional[Path] = None) -> bool:
    return pause_marker_path(service, vct_root).exists()


def create_pause_marker(service: str, vct_root: Optional[Path] = None) -> None:
    """Ensure the marker exists, as an EMPTY file (create or truncate —
    idempotent, like the Rust writer). Raises ``OSError``."""
    path = pause_marker_path(service, vct_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


def remove_pause_marker(service: str, vct_root: Optional[Path] = None) -> None:
    """Remove the marker; an absent one is a no-op. Raises ``OSError`` on a
    real filesystem error."""
    pause_marker_path(service, vct_root).unlink(missing_ok=True)
