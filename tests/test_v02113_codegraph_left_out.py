# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 - a project is told once which of its folders the longer default
list took out of its code graph (:mod:`vco_lib.codegraph_left_out`)."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_v02102_codegraph_source_scope import _Coll
from tests.test_v02105_codegraph_head_catchup import (  # noqa: F401 — fixture
    A, _drive, _no_real_reconcile as _no_real_reconcile, _Recorder)
from vco_lib import codegraph_ignore_file as ign
from vco_lib import codegraph_left_out as lo
from vco_lib import codegraph_path_reconcile, codegraph_resync, deferral_probes
from vco_lib.codegraph_row_classify import path_is_ignored
from vco_lib.deferral_report import DeferralReport


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct-state"))
    ign._CACHE.clear()
    monkeypatch.setattr(ign, "_RECHECK_S", 0.0)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    for rel in ("lib/third_party/a.py", "vendored/b.py", "node_modules/c.js", "src/d.py", "Pods/e.py"):
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_text("x = 1\n", encoding="utf-8")
    (project / ".claude").mkdir()
    return project


def _rows(root: Path, *paths: str) -> dict:
    return {str(i): {"file_path": p, "path": p, "project_source": root.as_posix(), "embed_revision": 1}
            for i, p in enumerate(paths)}


ALL = ("lib/third_party/a.py", "lib/third_party/gone.py", "node_modules/c.js", "src/d.py", "Pods/e.py")


def _entry(root: Path):
    return DeferralReport.read(root).entry_for(lo.CONDITION_ID)


def _purge(root: Path, monkeypatch) -> _Coll:
    """The real command the update starts, over an in-memory store."""
    coll = _Coll("Acme_CodeFunction")
    coll.rows = _rows(root, *ALL)
    client = SimpleNamespace(close=lambda: None, collections=SimpleNamespace(
        exists=lambda n: n == coll.name, get=lambda n: coll))
    real = codegraph_resync.prune_ignored_rows_report
    monkeypatch.setattr(codegraph_resync, "prune_ignored_rows_report",
                        lambda *a, **kw: real(*a, **{**kw, "client": client}))
    assert codegraph_resync._main(["--prune-ignored", "--project", "Acme", "--repo-root", str(root)]) == 0
    return coll


def test_the_update_names_the_folders_that_had_entries(root: Path, monkeypatch) -> None:
    coll = _purge(root, monkeypatch)
    assert sorted(p["file_path"] for p in coll.rows.values()) == ["Pods/e.py", "src/d.py"]
    entry = _entry(root)
    assert entry is not None and entry.resolved_disposition == "informational_record"
    assert "`!/lib/third_party/`" in entry.detected and "2 entries" in entry.detected
    for silent in ("vendored", "node_modules", "Pods"):  # no entries / left out before / kept
        assert silent not in entry.detected


def test_the_line_it_prints_brings_the_folder_back(root: Path, monkeypatch) -> None:
    _purge(root, monkeypatch)
    (root / ".vcoignore").write_text(lo.bring_back_line("lib/third_party") + "\n", encoding="utf-8")
    assert not path_is_ignored("lib/third_party/a.py", root=root)
    odd = "a [1]*/third_party"
    rules = ign.IgnoreRules(ign.parse(lo.bring_back_line(odd)))
    assert rules.decide((*odd.split("/"), "x.py"))[1] == 2
    assert rules.decide(("a 1", "third_party", "x.py"))[1] == 0


def test_a_walk_or_the_daily_check_notes_them_too_and_the_catch_up_tells(root: Path, tmp_path: Path) -> None:
    coll = _Coll("Acme_CodeFunction")
    coll.rows = _rows(root, *ALL)
    result = codegraph_path_reconcile.reconcile_root_collections(
        [(coll, "file_path")], root, lister=lambda _r: ["src/d.py", "Pods/e.py"],
        committed=lambda _r: ("git", set(ALL)))
    assert result.deleted == 3 and _entry(root) is None
    rec = _Recorder(A, [], recorded=A)
    _out, lines, _ = _drive(tmp_path, rec)
    entry = _entry(root)
    assert entry is not None and "!/lib/third_party/" in entry.detected
    assert any(lo.CONDITION_ID in ln for ln in lines)


def test_it_is_said_once(root: Path, monkeypatch) -> None:
    _purge(root, monkeypatch)
    from vco_lib.deferral_emit import resolve_conditions

    resolve_conditions(root, [lo.CONDITION_ID])
    _purge(root, monkeypatch)
    assert _entry(root) is None
    # Another folder later: told, together with the first.
    lo.note("Acme_CodeModule", [(root.as_posix(), "vendored/b.py")])
    assert lo.tell(root, "Acme")
    entry = _entry(root)
    assert entry is not None and "!/vendored/" in entry.detected and "!/lib/third_party/" in entry.detected


def test_a_folder_the_users_own_file_leaves_out_is_not_news(root: Path) -> None:
    ign._record(root, "Acme", "!lib/third_party/")  # was brought back, the line is gone now
    lo.note("Acme_CodeModule", [(root.as_posix(), "lib/third_party/a.py")])
    assert not lo.tell(root, "Acme")
    (root / ".vcoignore").write_text("vendored/\n", encoding="utf-8")
    lo.note("Acme_CodeModule", [(root.as_posix(), "vendored/b.py")])
    assert not lo.tell(root, "Acme") and _entry(root) is None


def test_a_moved_project_is_told_its_new_paths(root: Path, tmp_path: Path, monkeypatch) -> None:
    _purge(root, monkeypatch)
    lo.note("Acme_CodeModule", [(root.as_posix(), "vendored/b.py")])
    new = tmp_path / "moved"
    shutil.copytree(root, new)  # a move copies; the old folder stays
    lo.moved("Acme", root, new)
    entry = _entry(new)
    assert entry is not None and "`!/lib/third_party/`" in entry.detected
    assert new.as_posix() in entry.detected and root.as_posix() not in entry.detected
    assert lo.still_current(new, "Acme") and lo.tell(new, "Acme")  # the one still to be told
    entry = _entry(new)
    assert entry is not None and "!/vendored/" in entry.detected and str(root) not in entry.detected


def test_a_dismissed_note_is_not_brought_back_by_a_move(root: Path, tmp_path: Path, monkeypatch) -> None:
    _purge(root, monkeypatch)
    new = tmp_path / "moved"
    new.mkdir()  # its ledger does not carry the note
    lo.moved("Acme", root, new)
    assert _entry(new) is None


def test_it_ends_by_itself(root: Path, monkeypatch) -> None:
    _purge(root, monkeypatch)

    def current() -> object:
        return deferral_probes.run_probe(
            "codegraph_left_out_notice_current",
            deferral_probes.ProbeContext(folder=root, entry=_entry(root)))

    assert current() is True
    (root / ".vcoignore").write_text("!/lib/third_party/\n", encoding="utf-8")
    assert current() is False, "brought back"
    (root / ".vcoignore").unlink()
    assert current() is True
    real = time.time
    monkeypatch.setattr(lo, "time", SimpleNamespace(time=lambda: real() + lo.SHOWN_FOR_S + 1))
    assert current() is False, "two weeks later"
