# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Read the user's ``CONTEXT_STATE.md`` before ``install.py`` writes its note
about preserved files into it (moved out of ``install.py``, v0.2.113)."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Optional

__all__ = ["read_for_note"]


def read_for_note(path: Path) -> Optional[str]:
    """The text of *path*, or ``None`` when it must be left as it is.

    Before v0.2.113 the note was written in the Windows code page, which left a
    file nothing else could read: on Windows such a file is read as that code
    page, beside a ``.bak`` copy of the original bytes. Elsewhere another
    encoding is the user's own.
    """
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        if sys.platform != "win32":
            print(f"  WARNING: {path} is not UTF-8; left as it is, "
                  "without the note about preserved files.", file=sys.stderr)
            return None
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
        return path.read_text(encoding="cp1252", errors="replace")
