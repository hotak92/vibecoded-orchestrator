# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: an ordinary update brings an Intel Mac its new launcher.

``launcher/dist/macos-x64/`` is not in git, so ``git pull`` cannot refresh it.
No network: the release is a folder of files behind the ``fetch`` seam.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest

from vco_lib import intel_mac_launcher as iml

NEW, OLD = "9.9.9", "9.9.8"
BASE = f"vibecoded-orchestrator-{NEW}-macos-x64"


def _slot(root: Path) -> Path:
    return root / "launcher" / "dist" / iml.SLOT


def _install(root: Path, version: str, *, sidecars: bool = True) -> None:
    slot = _slot(root)
    slot.mkdir(parents=True, exist_ok=True)
    for b in iml.BINARIES:
        (slot / b).write_text(f"{b} {version}")
        if sidecars:
            (slot / f"{b}.metadata.json").write_text(json.dumps({"launcher_version": version}))


def _release(folder: Path, *, drop: str = "", digest: str = "") -> iml.Fetch:
    folder.mkdir()
    archive = folder / f"{BASE}.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for b in iml.BINARIES:
            for name, body in ((b, f"{b} {NEW}"),
                               (f"{b}.metadata.json", json.dumps({"launcher_version": NEW}))):
                if name != drop:
                    z.writestr(f"{BASE}/launcher/dist/macos-x64/{name}", body)
    digest = digest or hashlib.sha256(archive.read_bytes()).hexdigest()
    (folder / f"{BASE}.zip.sha256").write_text(f"{digest}  {BASE}.zip\n")

    def fetch(url: str, dest: Path) -> bool:
        assert f"/v{NEW}/" in url
        src = folder / url.rsplit("/", 1)[-1]
        if not src.is_file():
            return False
        dest.write_bytes(src.read_bytes())
        return True

    return fetch


def _no_fetch(url: str, dest: Path) -> bool:
    raise AssertionError(f"nothing should be downloaded: {url}")


def _refresh(root: Path, fetch: iml.Fetch, *, subdir: str = iml.SLOT, reports=None):
    return iml.refresh(root, NEW, subdir, query_version=lambda _p: reports, fetch=fetch)[0]


@pytest.mark.parametrize("before", ["nothing", "older", "older, built locally"])
def test_a_missing_or_older_slot_gets_the_release(tmp_path, before):
    root = tmp_path / "root"
    if before != "nothing":
        _install(root, OLD, sidecars=before == "older")
    assert _refresh(root, _release(tmp_path / "rel"), reports=OLD) == "updated"
    slot = _slot(root)
    for b in iml.BINARIES:
        assert (slot / b).read_text() == f"{b} {NEW}"
        assert json.loads((slot / f"{b}.metadata.json").read_text())["launcher_version"] == NEW
    assert sorted(p.name for p in slot.iterdir() if p.name.startswith(".")) == []


def test_a_current_slot_is_left_alone(tmp_path):
    _install(tmp_path, NEW)
    assert _refresh(tmp_path, _no_fetch) == "not-needed"


def test_a_local_build_of_this_version_is_left_alone(tmp_path):
    _install(tmp_path, NEW, sidecars=False)
    assert _refresh(tmp_path, _no_fetch, reports=NEW) == "not-needed"


def test_other_platforms_download_nothing(tmp_path):
    for subdir in ("linux-x64", "windows-x64", "macos-arm64"):
        assert _refresh(tmp_path, _no_fetch, subdir=subdir) == "not-needed"


def test_a_release_without_the_intel_zip_keeps_the_old_binaries(tmp_path):
    _install(tmp_path, OLD)
    assert _refresh(tmp_path, lambda _u, _d: False) == "unavailable"
    assert (_slot(tmp_path) / "vct-launcher").read_text() == f"vct-launcher {OLD}"


@pytest.mark.parametrize("broken", [{"digest": "0" * 64}, {"drop": "vct-hub"}])
def test_a_bad_download_changes_nothing(tmp_path, broken):
    root = tmp_path / "root"
    _install(root, OLD)
    assert _refresh(root, _release(tmp_path / "rel", **broken)) == "refused"
    for b in iml.BINARIES:
        assert (_slot(root) / b).read_text() == f"{b} {OLD}"


def test_install_runs_it_before_a_launcher_binary_is_resolved(tmp_path, monkeypatch):
    """The install step itself: called with this checkout's version and slot,
    and skipped by --no-binary-swap."""
    spec = importlib.util.spec_from_file_location(
        "install_v02113_intel", Path(__file__).resolve().parent.parent / "install.py")
    assert spec is not None and spec.loader is not None
    install = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, install)
    spec.loader.exec_module(install)
    seen: list[tuple] = []
    monkeypatch.setattr(install, "_launcher_binary_relative_path", lambda: (iml.SLOT, "vct-launcher"))
    monkeypatch.setattr(install, "_read_launcher_version", lambda _r: NEW)
    monkeypatch.setattr(iml, "refresh",
                        lambda root, version, subdir, **_k: seen.append((root, version, subdir)) or ("updated", "x"))
    install._refresh_dist_binary_after_rebuild(tmp_path, no_swap=True)
    assert seen == []
    install._refresh_dist_binary_after_rebuild(tmp_path)
    assert seen == [(tmp_path, NEW, iml.SLOT)]
