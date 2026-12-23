# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 P2 — warn when a macOS install lives under a TCC-protected folder.

Field report: a LaunchAgent registration for an install under ``~/Documents``
exits 126 because macOS privacy (TCC) blocks launchd from executing a binary
there. Fix: detect an install root under ``~/Documents`` / ``~/Desktop`` /
``~/Downloads`` and warn, pointing the user at a move.

Red pre-fix: neither helper exists.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import boot_service  # noqa: E402

HOME = Path("/Users/vartan")


@pytest.mark.parametrize("folder", ["Documents", "Desktop", "Downloads"])
def test_each_tcc_protected_folder_is_detected(folder):
    assert boot_service.macos_protected_install_dir(
        HOME / folder / "vibecoded-orchestrator", home=HOME) == folder
    # the folder itself, not only a child
    assert boot_service.macos_protected_install_dir(HOME / folder, home=HOME) == folder


def test_a_normal_install_location_is_not_flagged():
    assert boot_service.macos_protected_install_dir(
        HOME / "projects" / "vibecoded-orchestrator", home=HOME) is None
    # "Documents" as a deeper segment (not directly under home) is NOT the
    # TCC-protected top-level folder.
    assert boot_service.macos_protected_install_dir(
        HOME / "projects" / "Documents" / "vco", home=HOME) is None


def test_sibling_with_matching_prefix_is_not_flagged():
    # "/Users/vartan/DocumentsBackup/x" must not match "Documents".
    assert boot_service.macos_protected_install_dir(
        HOME / "DocumentsBackup" / "vco", home=HOME) is None


def test_install_warns_and_names_the_move(tmp_path, capsys):
    import install

    protected = tmp_path / "Documents" / "vibecoded-orchestrator"
    protected.mkdir(parents=True)
    got = install._warn_macos_tcc_protected(protected, home=tmp_path)
    assert got == "Documents"
    out = capsys.readouterr().out
    assert "126" in out and "Documents" in out


def test_install_is_quiet_outside_protected_dirs(tmp_path, capsys):
    import install

    ok = tmp_path / "projects" / "vibecoded-orchestrator"
    ok.mkdir(parents=True)
    assert install._warn_macos_tcc_protected(ok, home=tmp_path) is None
    assert capsys.readouterr().out == ""