# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111: ``atomic_replace_staged`` — the caller-staged member of the atomic home.

The provisioning writer (``vco_lib.local_model_server.provision._place``)
stages a model file itself: the bytes arrive over the network (or as a
hardlink/copy of an Ollama blob) into a ``mkstemp`` tempfile in the target's
directory and are size- and sha256-verified BEFORE the final name exists.
The last step — fsync, rename, optional mode — belongs to
:mod:`vco_lib.atomic` like every other rename in the tree (the one-home
gate, ``tests/test_v0292_atomic_one_home.py``). What this pins:

* success replaces the target with the staged bytes, applies ``mode`` when
  given, keeps the staged file's own mode when not, and leaves NO second
  tempfile behind (the home never creates one);
* a failing replace leaves the target untouched, removes the staged file
  and re-raises — for ``OSError`` and for ``KeyboardInterrupt`` alike;
* the staged file is registered in ``_LIVE_TEMPS`` while the rename is in
  flight (the atexit net covers it) and discarded afterwards;
* a target that is a directory is never replaced: the ``OSError``
  propagates and the staged file is cleaned up;
* fsync and chmod failures are tolerated, exactly as in the rest of the
  family (pseudo-filesystems; chmod is a no-op on Windows).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import atomic  # noqa: E402
from vco_lib.atomic import atomic_replace_staged  # noqa: E402


def _staged(tmp_path: Path, body: bytes = b"verified bytes", mode: int = 0o600) -> Path:
    """A caller-staged file: mkstemp-shaped name in the target's directory,
    already holding the bytes the caller verified."""
    p = tmp_path / ".model.gguf.abcd1234.part"
    p.write_bytes(body)
    p.chmod(mode)
    return p


def test_success_replaces_the_target_and_applies_mode(tmp_path: Path):
    staged = _staged(tmp_path)
    target = tmp_path / "model.gguf"
    target.write_bytes(b"the old file")

    atomic_replace_staged(staged, target, mode=0o644)

    assert target.read_bytes() == b"verified bytes"
    assert not staged.exists(), "the staged name is gone — it IS the target now"
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o644
    assert sorted(p.name for p in tmp_path.iterdir()) == ["model.gguf"], \
        "the home creates no second tempfile"


def test_no_mode_keeps_the_staged_files_own_mode(tmp_path: Path):
    """The hardlink case: a linked file keeps the blob's mode — chmod would
    change the Ollama store's file, so ``mode=None`` must not chmod at all."""
    staged = _staged(tmp_path, mode=0o640)
    target = tmp_path / "model.gguf"

    atomic_replace_staged(staged, target)

    assert target.read_bytes() == b"verified bytes"
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o640, "the staged file's mode survives untouched"


def test_a_failing_replace_leaves_the_target_and_removes_the_staged_file(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    staged = _staged(tmp_path)
    target = tmp_path / "model.gguf"
    target.write_bytes(b"the old file")
    before = target.stat()

    def refusing_replace(src: Any, dst: Any) -> None:
        raise OSError("the filesystem refused the rename")

    monkeypatch.setattr(os, "replace", refusing_replace)
    with pytest.raises(OSError, match="refused the rename"):
        atomic_replace_staged(staged, target, mode=0o644)

    assert target.read_bytes() == b"the old file"
    assert target.stat().st_ino == before.st_ino, "the target was never touched"
    assert not staged.exists(), "the staged file is cleaned up on the failure path"
    assert str(staged) not in atomic._LIVE_TEMPS


def test_a_control_flow_exception_also_cleans_up(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    staged = _staged(tmp_path)
    target = tmp_path / "model.gguf"

    def interrupting_replace(src: Any, dst: Any) -> None:
        raise KeyboardInterrupt()

    monkeypatch.setattr(os, "replace", interrupting_replace)
    with pytest.raises(KeyboardInterrupt):
        atomic_replace_staged(staged, target)

    assert not staged.exists()
    assert not target.exists()
    assert str(staged) not in atomic._LIVE_TEMPS


def test_the_staged_file_is_registered_while_the_rename_is_in_flight(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    staged = _staged(tmp_path)
    target = tmp_path / "model.gguf"
    real_replace = os.replace
    seen: list[bool] = []

    def spying_replace(src: Any, dst: Any) -> None:
        seen.append(str(staged) in atomic._LIVE_TEMPS)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spying_replace)
    atomic_replace_staged(staged, target)

    assert seen == [True], "the atexit registry must cover the staged file in flight"
    assert str(staged) not in atomic._LIVE_TEMPS, "and release it afterwards"


def test_a_directory_at_the_target_is_never_replaced(tmp_path: Path):
    staged = _staged(tmp_path)
    target = tmp_path / "model.gguf"
    target.mkdir()
    (target / "keep.txt").write_text("inside", encoding="utf-8")

    with pytest.raises(OSError):
        atomic_replace_staged(staged, target, mode=0o644)

    assert target.is_dir(), "the directory was never replaced"
    assert (target / "keep.txt").read_text(encoding="utf-8") == "inside"
    assert not staged.exists()
    assert str(staged) not in atomic._LIVE_TEMPS


def test_fsync_failure_is_tolerated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    staged = _staged(tmp_path)
    target = tmp_path / "model.gguf"

    def refusing_fsync(fd: int) -> None:
        raise OSError("fsync on a pseudo-filesystem")

    monkeypatch.setattr(os, "fsync", refusing_fsync)
    atomic_replace_staged(staged, target, mode=0o644)

    assert target.read_bytes() == b"verified bytes"
    assert not staged.exists()


def test_chmod_failure_is_tolerated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    staged = _staged(tmp_path)
    target = tmp_path / "model.gguf"

    def refusing_chmod(path: Any, mode: int) -> None:
        raise OSError("chmod is a no-op on this platform")

    monkeypatch.setattr(os, "chmod", refusing_chmod)
    atomic_replace_staged(staged, target, mode=0o644)  # must NOT raise

    assert target.read_bytes() == b"verified bytes"
    assert not staged.exists()
