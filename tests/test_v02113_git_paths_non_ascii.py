# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: git output read as paths is literal.

By default git prints a non-ASCII path quoted and octal-escaped
(``"caf\\303\\251.py"``); compared with a real path it matches nothing, so the
file silently left the walk, the scan or the listing.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from vco_lib import git_bootstrap
from vco_lib.codegraph_deleted_files import filter_changed_files, git_deleted_paths

REPO_ROOT = Path(__file__).resolve().parent.parent
_ENV = {
    **os.environ,
    **{f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
       for what, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))},
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=_ENV)


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q")
    # The default this test is about, whatever the machine's own git config says.
    _git(root, "config", "core.quotepath", "true")
    (root / "café.py").write_text("a = 1\n", encoding="utf-8")
    (root / "same.py").write_text("s = 1\n", encoding="utf-8")
    _commit(root)
    return root


def test_an_incremental_walk_sees_an_edited_and_a_renamed_non_ascii_file(repo: Path) -> None:
    (repo / "café.py").write_text("a = 2\n", encoding="utf-8")
    _commit(repo)
    assert filter_changed_files(repo, sorted(repo.glob("*.py"))) == [repo / "café.py"]

    (repo / "café.py").rename(repo / "renmé due.py")
    _commit(repo)
    assert git_deleted_paths(repo, None).paths == ["café.py"]
    assert filter_changed_files(repo, sorted(repo.glob("*.py"))) == [repo / "renmé due.py"]


def test_the_archive_bootstrap_names_the_file_that_differs(repo: Path) -> None:
    (repo / "café.py").write_text("a = 3\n", encoding="utf-8")
    _git(repo, "mv", "same.py", "spostàto.py")
    assert sorted(git_bootstrap._tracked_divergences(repo, 30)) == ["café.py", "spostàto.py"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="the gates are bash scripts")
def test_the_repository_gates_scan_a_non_ascii_file(repo: Path) -> None:
    (repo / "HANDOFF-è.md").write_text("x\n", encoding="utf-8")
    _commit(repo)
    out = subprocess.run(["bash", str(REPO_ROOT / "scripts/check-pre-tag-privacy.sh")],
                         cwd=repo, capture_output=True, encoding="utf-8", env=_ENV)
    assert out.returncode == 1 and "HANDOFF-è.md" in out.stdout

    (repo / "docs è").mkdir()
    # Assembled, so this file does not trip the gate it tests.
    (repo / "docs è" / "chiave.md").write_text("k = wh_" + "vct_ls_x\n", encoding="utf-8")
    _commit(repo)
    out = subprocess.run(["bash", str(REPO_ROOT / "scripts/check-no-secrets.sh")],
                         cwd=repo, capture_output=True, encoding="utf-8", env=_ENV)
    assert out.returncode != 0 and "docs è/chiave.md" in out.stdout + out.stderr
