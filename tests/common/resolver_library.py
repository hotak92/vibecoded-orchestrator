# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A bash resolver script's text as a file a test can source (v0.2.113).

The scripts source ``vct_windows_tools.sh`` from beside themselves under Git
Bash, so an edited copy needs it there too.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "templates" / "scripts"


def resolver_library(body: str) -> str:
    """``body`` written as ``lib.sh`` in a folder of its own; its path."""
    folder = Path(tempfile.mkdtemp(prefix="vct-resolver-lib-"))
    shutil.copy(SCRIPTS / "vct_windows_tools.sh", folder)
    (folder / "lib.sh").write_text(body, encoding="utf-8")
    return (folder / "lib.sh").as_posix()
