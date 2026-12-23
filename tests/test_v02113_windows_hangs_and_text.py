# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Two Windows faults two CI shards hung on (2026-12-23): a write into a folder
this user may not write to, and a pending search read in the locale's text."""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.common.unreadable import unwritable
from vco_lib import atomic

REPO = Path(__file__).resolve().parent.parent


def test_a_folder_that_refuses_files_ends_in_a_permission_error(tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir()
    with unwritable(folder), pytest.raises(PermissionError):
        atomic.atomic_write_bytes(folder / "f.json", b"{}")
    assert list(folder.iterdir()) == []


def test_windows_names_run_out_as_a_permission_error_naming_the_folder(tmp_path, monkeypatch):
    """What ``mkstemp`` does there once its names are used up, and that they
    are a hundred, not two billion."""
    monkeypatch.setattr(tempfile, "TMP_MAX", 2**31 - 1)
    tried = []

    def used_up(**_kw):
        tried.append(tempfile.TMP_MAX)
        raise FileExistsError(17, "No usable temporary file name found")

    monkeypatch.setattr(tempfile, "mkstemp", used_up)
    # Only this module's view of the system: pathlib must stay what it is.
    monkeypatch.setattr(atomic, "os", type("nt", (), {"name": "nt"}))
    with pytest.raises(PermissionError) as refused:
        atomic.new_temp_in(tmp_path, prefix="a.", suffix=".tmp")
    assert tried == [100]
    assert refused.value.filename == str(tmp_path)


def test_a_pending_search_is_read_as_utf8_whatever_the_locale(tmp_path):
    code = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[1] + '/claude_mcp_servers']\n"
            "from rl_client import citation_pending as cp\n"
            "p = sys.argv[2]; cp.write_pending(p, {'query': '\\u00c1 perch\\u00e9 \\u20ac', 'ctx': {}})\n"
            "back = cp.read_pending(p); print(ascii(back and back['query']))\n")
    done = subprocess.run([sys.executable, "-X", "utf8=0", "-c", code, str(REPO), str(tmp_path / "p.json")],
                          env=child_env(LC_ALL="C", PYTHONCOERCECLOCALE="0", PYTHONUTF8="0"),
                          capture_output=True, text=True, timeout=120)
    assert done.stdout.strip() == ascii("\u00c1 perch\u00e9 \u20ac"), done.stderr
