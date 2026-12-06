# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 P5 — the launcher-rebuild failure message names the real cause.

Field report: installs printed "cargo or rustc not on PATH" even when cargo WAS
on PATH and only the ``cargo tauri`` subcommand was missing. The final tier-4
message must distinguish: toolchain absent / sources missing / build failed.

Red pre-fix: the message is the flat "cargo or rustc not on PATH" in every case.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _prepare(monkeypatch, tmp_path, *, cargo: bool, launcher_dir: bool):
    import install

    monkeypatch.setattr(install, "_try_bundled_launcher_binary", lambda root: None)
    monkeypatch.setattr(install, "_try_download_launcher_binary", lambda root: None)
    monkeypatch.setattr(install, "_try_cargo_tauri_build", lambda root: None)
    monkeypatch.setattr(install, "_launcher_binary_relative_path", lambda: ("linux-x64", "vct-launcher"))
    monkeypatch.setattr(
        install.shutil, "which",
        lambda name: f"/usr/bin/{name}" if cargo and name in ("cargo", "rustc") else None,
    )
    if launcher_dir:
        (tmp_path / "launcher").mkdir()
    return install


def test_cargo_present_but_tauri_missing_is_named(monkeypatch, tmp_path, capsys):
    install = _prepare(monkeypatch, tmp_path, cargo=True, launcher_dir=True)
    assert install._ensure_launcher_binary(tmp_path) is None
    out = capsys.readouterr().out
    assert "not on PATH" not in out, out
    assert "tauri" in out, out


def test_no_toolchain_says_not_on_path(monkeypatch, tmp_path, capsys):
    install = _prepare(monkeypatch, tmp_path, cargo=False, launcher_dir=True)
    assert install._ensure_launcher_binary(tmp_path) is None
    out = capsys.readouterr().out
    assert "not on PATH" in out, out


def test_missing_launcher_sources_are_named(monkeypatch, tmp_path, capsys):
    install = _prepare(monkeypatch, tmp_path, cargo=True, launcher_dir=False)
    assert install._ensure_launcher_binary(tmp_path) is None
    out = capsys.readouterr().out
    assert "source" in out.lower(), out
    assert "not on PATH" not in out, out