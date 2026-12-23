# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — path-set reconciliation for every code-graph source root.

All Weaviate clients are fakes. The suite-wide WEAVIATE_URL sentinel remains in
force; no test contacts a live collection or the launcher database.
"""
from __future__ import annotations

import os
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from tests.test_v02107_cg3_committed_graph import _Coll, _project, _uid
from vco_lib import codegraph_path_reconcile as cpr
from vco_lib import doctor
from vco_lib import weaviate_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


def _targets(prefix: str = "P"):
    return [
        (_Coll(f"{prefix}_CodeModule"), "path"),
        (_Coll(f"{prefix}_CodeClass"), "file_path"),
        (_Coll(f"{prefix}_CodeFunction"), "file_path"),
        (_Coll(f"{prefix}_CodeAPI"), "file_path"),
        (_Coll(f"{prefix}_CodeInteraction"), "file_path"),
    ]


def test_deleted_and_renamed_files_go_in_all_five_collections_only_for_the_root(
    tmp_path: Path,
) -> None:
    """ACT: a path-set sweep removes old paths, keeps the renamed-to path and
    never rewrites/re-embeds it, and an identical relative path in another root
    is untouched."""
    root = _project(tmp_path, files=("src/new.py", "work/survey_external.sh"))
    other = tmp_path / "other"
    targets = _targets()
    for n, (coll, prop) in enumerate(targets, 1):
        coll.seed(_uid(n * 10), **{prop: "src/old.py", "project_source": root.as_posix()})
        coll.seed(_uid(n * 10 + 1), **{prop: "src/new.py", "project_source": root.as_posix()})
        coll.seed(_uid(n * 10 + 2), **{prop: "src/old.py", "project_source": other.as_posix()})
        coll.seed(_uid(n * 10 + 3), **{
            prop: "work/survey_external.sh", "project_source": root.as_posix(),
        })

    res = cpr.reconcile_root_collections(
        targets,
        root,
        lister=lambda _root: {"src/new.py", "work/survey_external.sh"},
    )

    assert res.outcome == "ok", res
    assert res.deleted == 5, res
    for coll, _prop in targets:
        assert coll.deleted == [_uid(next(
            n * 10 for n in range(1, 6)
            if targets[n - 1][0] is coll
        ))]
        remaining = list(coll.rows.values())
        assert {p["project_source"] for p in remaining} == {
            root.as_posix(), other.as_posix(),
        }
        assert any(p["project_source"] == other.as_posix() for p in remaining)
        live = [p for p in remaining if p.get("file_path", p.get("path")) == "src/new.py"]
        assert len(live) == 1, "the unchanged file was neither deleted nor rewritten"


def test_a_zero_analyzer_listing_refuses_to_delete_an_existing_index(tmp_path: Path) -> None:
    """LEAVE-ALONE: a successful but empty listing over a non-empty index is
    treated as an indeterminate/moved root, never as every file deleted."""
    root = _project(tmp_path, files=("unrelated.txt",))
    funcs = _Coll("P_CodeFunction")
    funcs.seed(_uid(1), file_path="src/a.py", project_source=root.as_posix())
    res = cpr.reconcile_root_collections(
        [(funcs, "file_path")], root, lister=lambda _root: set(),
    )
    assert res.outcome == "zero_listing"
    assert funcs.deleted == []


def test_a_raised_analyzer_listing_refuses_before_any_collection_read(tmp_path: Path) -> None:
    root = _project(tmp_path)
    funcs = _Coll("P_CodeFunction")
    funcs.seed(_uid(1), file_path="src/a.py", project_source=root.as_posix())

    def _raise(_root):
        raise OSError("permission denied")

    res = cpr.reconcile_root_collections(
        [(funcs, "file_path")], root, lister=_raise,
    )
    assert res.outcome == "listing_unreadable"
    assert funcs.deleted == [] and funcs.reads == []


def test_an_unmounted_root_is_reported_without_listing_or_reading(tmp_path: Path) -> None:
    root = tmp_path / "media" / "offline"
    funcs = _Coll("P_CodeFunction")
    funcs.seed(_uid(1), file_path="src/a.py", project_source=root.as_posix())
    called = []
    res = cpr.reconcile_root_collections(
        [(funcs, "file_path")], root,
        lister=lambda r: called.append(r) or {"src/a.py"},
    )
    assert res.outcome == "root_missing"
    assert called == [] and funcs.reads == [] and funcs.deleted == []


def test_a_cursorless_zero_read_is_unreadable_not_an_empty_class(
    tmp_path: Path, monkeypatch,
) -> None:
    """Regression for 2026-11-06: zero rows over a positive object count must
    not produce deleted=0 plus a clean completion stamp."""
    monkeypatch.setattr(weaviate_helpers, "http_count_objects", lambda *_a, **_k: 89_000)
    root = _project(tmp_path)
    blind = _Coll("P_CodeFunction")
    res = cpr.reconcile_root_collections(
        [(blind, "file_path")], root, lister=lambda _root: {"src/a.py"},
    )
    assert res.outcome == "partial"
    assert res.unreadable == ["P_CodeFunction"]
    assert blind.deleted == []


class _WeaviateLikeCollection:
    """A collection that enforces the two server rules the purge hit live:

    * a filtered read cannot use the cursor (``after`` + ``where`` is refused);
    * ``offset + limit`` above QUERY_MAXIMUM_RESULTS (10,000) is refused with
      "query maximum results exceeded".

    Unfiltered ``after=`` pages are the whole-class cursor (sorted by uuid).
    """

    WINDOW = 10_000

    def __init__(self, matching: int, foreign: int):
        self.name = "P_CodeFunction"
        self.rows = {}
        for n in range(matching + foreign):
            uid = _uid(n + 1)
            source = "/extra" if n < matching else "/project"
            self.rows[uid] = SimpleNamespace(
                uuid=uid,
                properties={"file_path": f"src/f{n}.py", "project_source": source},
            )
        self.filtered_calls = []
        self.rejected = []
        self.cursor_calls = 0
        self.deleted = []

    @property
    def query(self):
        return self

    @property
    def data(self):
        return self

    @property
    def config(self):
        return self

    def get(self):
        return SimpleNamespace(properties=[
            SimpleNamespace(name="file_path"), SimpleNamespace(name="project_source"),
        ])

    def delete_by_id(self, uuid):
        self.rows.pop(str(uuid))
        self.deleted.append(str(uuid))

    def fetch_objects(self, *, limit, filters=None, after=None, offset=None,
                      return_properties=None, **_kw):
        ordered = [self.rows[k] for k in sorted(self.rows)]
        if filters is not None:
            if after is not None:
                self.rejected.append(("after+where", after))
                raise RuntimeError("where cannot be set with after and limit parameters")
            start = offset or 0
            if start + limit > self.WINDOW:
                self.rejected.append(("window", start))
                raise RuntimeError(
                    "invalid pagination params: query maximum results exceeded")
            self.filtered_calls.append(start)
            hits = [r for r in ordered if r.properties["project_source"] == "/extra"]
            return SimpleNamespace(objects=hits[start:start + limit])
        self.cursor_calls += 1
        if after is not None:
            ordered = [r for r in ordered if str(r.uuid) > str(after)]
        return SimpleNamespace(objects=ordered[:limit])


def test_a_source_purge_over_the_weaviate_result_window_deletes_every_row() -> None:
    """Regression for the live "query maximum results exceeded" purge: a
    70k-row source must be read without ever asking past the 10k window and
    without combining a filter with the cursor, and EVERY row must go."""
    coll = _WeaviateLikeCollection(matching=12_345, foreign=40)
    deleted, failures = cpr.delete_source_collection(
        coll, "file_path", "/extra", narrow_filter=object())
    assert (deleted, failures) == (12_345, 0)
    assert coll.rejected == [], "no request Weaviate refuses is ever sent"
    assert coll.cursor_calls > 0, "the oversized match set went to the cursor"
    left = {r.properties["project_source"] for r in coll.rows.values()}
    assert left == {"/project"} and len(coll.rows) == 40


def test_a_small_source_purge_stays_on_the_narrowed_read() -> None:
    coll = _WeaviateLikeCollection(matching=2_500, foreign=40)
    deleted, failures = cpr.delete_source_collection(
        coll, "file_path", "/extra", narrow_filter=object())
    assert (deleted, failures) == (2_500, 0)
    assert coll.filtered_calls == [0, 1000, 2000] and coll.cursor_calls == 0
    assert coll.rejected == []
    assert len(coll.rows) == 40


def _load_analyzer():
    spec = importlib.util.spec_from_file_location(
        "_v02111_analyzer", REPO_ROOT / "templates" / "scripts" / "analyze_code_graph.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_analyzer_list_files_mode_uses_the_walkers_own_filters(tmp_path: Path) -> None:
    module = _load_analyzer()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "ignored.py").write_text("x = 2\n")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "ignored.py").write_text("x = 3\n")
    (tmp_path / "src" / "bundle.min.js").write_text("x();\n")
    (tmp_path / "src" / "notes.txt").write_text("not code\n")

    args = module._build_arg_parser().parse_args([str(tmp_path), "--list-files"])
    assert args.list_files is True
    files = module.list_files_for_reconcile(tmp_path, index_dot_claude=False)
    assert [p.relative_to(tmp_path).as_posix() for p in files] == ["src/a.py"]


def test_list_files_json_round_trips_into_the_snapshot(tmp_path: Path, capsys) -> None:
    """The CLI output is exactly what :func:`analyzer_file_snapshot` parses;
    a stat failure is fatal to the listing (exit 1, nothing printed)."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    assert cpr.print_file_listing(tmp_path, lambda: [tmp_path / "src" / "a.py"]) == 0
    out = capsys.readouterr().out
    snap = cpr.analyzer_file_snapshot(
        "py", "an", str(tmp_path),
        run=lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=out, stderr=""))
    assert snap.paths == {"src/a.py"} and len(snap.fingerprint) == 64
    assert cpr.print_file_listing(tmp_path, lambda: [tmp_path / "vanished.py"]) == 1
    assert capsys.readouterr().out == ""


def test_non_git_extra_folder_change_triggers_refresh_and_reconcile(tmp_path: Path) -> None:
    """A non-git folder has no HEAD diff: its analyzer-listing fingerprint is
    the change detector, and the same listing is the orphan reconcile input."""
    from vco_lib import codegraph_extras_refresh as cer

    extra = tmp_path / "plain"
    extra.mkdir()
    (extra / "a.py").write_text("x = 1\n")
    project = tmp_path / "project"
    project.mkdir()
    snapshots = [
        cer.AnalyzerFileSnapshot(paths={"a.py"}, fingerprint="one"),
        cer.AnalyzerFileSnapshot(paths={"b.py"}, fingerprint="two"),
        cer.AnalyzerFileSnapshot(paths={"b.py"}, fingerprint="two"),
    ]
    runs = []
    reconciles = []
    cfg = SimpleNamespace(
        project_id="pid", code_graph_collection_prefix="P",
        code_graph_extra_paths=(SimpleNamespace(
            path=str(extra), enabled=True, last_indexed_commit=None),),
    )
    deps = cer.Deps(
        resolve=lambda _root: cfg,
        git_head=lambda _path: None,
        list_files=lambda _path: snapshots.pop(0),
        run_analyzer=lambda _py, _an, argv, _timeout: (
            runs.append(argv) or cer.AnalyzerResult(True, "ok", 1, 1)),
        record=lambda *_args: (True, "recorded"),
        purge=lambda *_args: {"counts": {}, "failures": 0},
        reconcile=lambda prefix, root, snap: reconciles.append(
            (prefix, root, None if snap is None else set(snap.paths))),
    )

    def _refresh():
        return cer.refresh_extras(
            str(project), "/x/analyze.py", "/x/python", tmp_path / "state",
            lambda _line: None, deps=deps, min_interval=0,
        )

    # First sight: a full (never incremental) walk, which reconciles itself.
    assert _refresh()[str(extra)] == "recorded"
    assert len(runs) == 1 and "--incremental" not in runs[0]
    assert reconciles == []

    # A rename (a.py -> b.py) changes the fingerprint: walked again, no git needed.
    assert _refresh()[str(extra)] == "recorded"
    assert len(runs) == 2 and "--incremental" not in runs[1]

    # LEAVE-ALONE: unchanged fingerprint -> no walk, one orphan sweep over the
    # SAME analyzer listing (its daily stamp gates the Weaviate read).
    assert _refresh()[str(extra)] == "no_git_head"
    assert len(runs) == 2
    assert reconciles == [("P", str(extra), {"b.py"})]


def test_an_unreadable_non_git_listing_neither_walks_nor_reconciles(tmp_path: Path) -> None:
    from vco_lib import codegraph_extras_refresh as cer

    extra = tmp_path / "plain"
    extra.mkdir()
    (extra / "a.py").write_text("x = 1\n")
    runs, reconciles = [], []

    def _raise(_path):
        raise RuntimeError("analyzer --list-files exited 1")

    cfg = SimpleNamespace(
        project_id="pid", code_graph_collection_prefix="P",
        code_graph_extra_paths=(SimpleNamespace(
            path=str(extra), enabled=True, last_indexed_commit=None),),
    )
    deps = cer.Deps(
        resolve=lambda _root: cfg, git_head=lambda _path: None, list_files=_raise,
        run_analyzer=lambda *a: runs.append(a),
        purge=lambda *_args: {"counts": {}, "failures": 0},
        reconcile=lambda *a: reconciles.append(a),
    )
    out = cer.refresh_extras(
        str(tmp_path / "project"), "/x/analyze.py", "/x/python", tmp_path / "state",
        lambda _line: None, deps=deps, min_interval=0,
    )
    assert out[str(extra)] == "listing_unreadable"
    assert runs == [] and reconciles == []


def test_pre_fix_completion_stamp_does_not_suppress_the_cleanup_sweep(
    tmp_path: Path, monkeypatch,
) -> None:
    """One-time cleanup for already-polluted installs: the old three-field
    stamp is not a valid v2 completion record, even when keep/gone are equal."""
    from vco_lib import codegraph_source_purge as csp

    root = tmp_path / "project"
    state = tmp_path / "state"
    state.mkdir()
    cfg = SimpleNamespace(
        code_graph_collection_prefix="P",
        code_graph_extra_paths=(),
        code_graph_extra_paths_gone=("/gone/root",),
        code_graph_moved_from_sources=(),
    )
    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: {root.as_posix()})
    old_key = {"keep": [root.as_posix()], "gone": ["/gone/root"], "moved": []}
    csp._stamp_path(state, "P").write_text(json.dumps(old_key), encoding="utf-8")
    calls = []
    out = csp.purge_gone_extra_paths(
        root.as_posix(), state, resolve=lambda _root: cfg,
        purge=lambda prefix, source: (
            calls.append((prefix, source)) or {"counts": {}, "failures": 0}),
    )
    assert calls == [("P", "/gone/root")]
    assert "/gone/root" in out


def test_explicit_source_cli_purges_the_named_root_only(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    from vco_lib import codegraph_source_purge as csp

    calls = []
    monkeypatch.setattr(csp, "purge_rows_for_project_source", lambda prefix, source: (
        calls.append((prefix, source)) or {"counts": {"P_CodeFunction": 4}, "failures": 0}))
    monkeypatch.setattr("vco_lib.project_config.resolve", lambda _root: SimpleNamespace(
        code_graph_collection_prefix="P"))
    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: {tmp_path.as_posix()})
    assert csp.main([
        "--project-root", str(tmp_path), "--source", "/gone/root", "--force", "--json",
    ]) == 0
    assert calls == [("P", "/gone/root")]
    reply = json.loads(capsys.readouterr().out)
    assert reply["purged"] == {"/gone/root": 4}
    assert reply["failures"] == 0 and reply["refused"] is None


def test_explicit_source_cli_never_purges_the_projects_own_root(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    """LEAVE-ALONE: naming the project's own folder (or with its forms
    unknown, any folder) purges nothing and reports a refusal, which the
    launcher reads as "keep the folder row"."""
    from vco_lib import codegraph_source_purge as csp

    calls = []
    monkeypatch.setattr(csp, "purge_rows_for_project_source", lambda prefix, source: (
        calls.append((prefix, source)) or {"counts": {}, "failures": 0}))
    monkeypatch.setattr("vco_lib.project_config.resolve", lambda _root: SimpleNamespace(
        code_graph_collection_prefix="P"))
    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: {tmp_path.as_posix()})
    csp.main(["--project-root", str(tmp_path), "--source", tmp_path.as_posix(), "--json"])
    reply = json.loads(capsys.readouterr().out)
    assert calls == [] and reply["failures"] == 1 and reply["refused"]

    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: None)
    csp.main(["--project-root", str(tmp_path), "--source", "/gone/root", "--json"])
    reply = json.loads(capsys.readouterr().out)
    assert calls == [] and reply["failures"] == 1 and reply["refused"]


def test_doctor_reports_an_unexpected_source_and_its_exact_fix(tmp_path: Path, monkeypatch) -> None:
    from vco_lib import codegraph_source_purge as csp

    monkeypatch.setattr("vco_lib.project_config.resolve", lambda _root: SimpleNamespace(
        code_graph_collection_prefix="P",
        code_graph_extra_paths=(),
    ))
    monkeypatch.setattr(csp, "count_rows_by_project_source", lambda _prefix: {
        str(tmp_path): 3,
        "/gone/root": 70,
    })
    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: {str(tmp_path)})
    fn, scopes = doctor.PROBES["codegraph_source_polluters"]
    findings = fn(tmp_path, doctor.DoctorResolvers(), {})
    assert doctor.SCOPE_FULL in scopes
    assert len(findings) == 1 and findings[0].status == doctor.STATUS_PROBLEM
    assert "/gone/root" in findings[0].summary and "70" in findings[0].summary
    command = findings[0].command
    assert "-m vco_lib.codegraph_source_purge" in command
    assert "--source /gone/root" in command and str(tmp_path) in command
    assert "--source " + str(tmp_path) not in command, "never the project's own root"
    # The printed command is RUNNABLE: its argv reaches the explicit purge.
    import shlex
    argv = [a.strip('"') for a in shlex.split(command, posix=os.name != "nt")]
    assert argv[0] == sys.executable and argv[1:3] == ["-m", "vco_lib.codegraph_source_purge"]
    calls = []
    monkeypatch.setattr(csp, "purge_rows_for_project_source", lambda prefix, source: (
        calls.append((prefix, source)) or {"counts": {}, "failures": 0}))
    assert csp.main(argv[3:]) == 0
    assert calls == [("P", "/gone/root")]


def test_doctor_is_ok_when_every_source_is_an_enabled_root(tmp_path: Path, monkeypatch) -> None:
    from vco_lib import codegraph_source_purge as csp

    monkeypatch.setattr("vco_lib.project_config.resolve", lambda _root: SimpleNamespace(
        code_graph_collection_prefix="P",
        code_graph_extra_paths=(SimpleNamespace(path="/srv/extra", enabled=True),),
    ))
    monkeypatch.setattr(csp, "count_rows_by_project_source", lambda _prefix: {
        str(tmp_path): 3, "/srv/extra": 9, "": 2,
    })
    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: {str(tmp_path)})
    fn, _scopes = doctor.PROBES["codegraph_source_polluters"]
    findings = fn(tmp_path, doctor.DoctorResolvers(), {})
    assert [f.status for f in findings] == [doctor.STATUS_OK]
    # Undeterminable census is UNKNOWN, never an all-clear.
    monkeypatch.setattr(csp, "count_rows_by_project_source", lambda _prefix: None)
    assert [f.status for f in fn(tmp_path, doctor.DoctorResolvers(), {})] == [
        doctor.STATUS_UNKNOWN]


def _walk_stub(tmp_path: Path, language=None):
    """A bare analyzer over a NON-git primary root whose five collections are
    cursor-capable fakes; analysis itself is a recorder (no parse, no embed)."""
    module = _load_analyzer()
    root = _project(tmp_path, files=("src/a.py",))
    src = root.resolve().as_posix()
    inst = module.CodeGraphAnalyzer.__new__(module.CodeGraphAnalyzer)
    inst.project_name = "Acme"
    inst.client = None
    inst._prune_failures = 0
    inst._track_visited = False
    inst._git_deleted_report = module._PruneReport()
    inst._get_stale_file_set = lambda: None
    inst._progress_emitter = None
    inst.index_dot_claude = False
    analyzed = []
    inst._analyze_python_file = lambda f, _root: analyzed.append(f.name)
    attrs = {
        "modules_collection": "path", "functions_collection": "file_path",
        "classes_collection": "file_path", "apis_collection": "file_path",
        "interactions_collection": "file_path",
    }
    for n, (attr, prop) in enumerate(attrs.items()):
        coll = _Coll(f"Acme_{attr}")
        coll.seed(_uid(n * 10 + 1), **{prop: "src/a.py", "project_source": src})
        coll.seed(_uid(n * 10 + 2), **{prop: "src/gone.py", "project_source": src})
        coll.seed(_uid(n * 10 + 3), **{prop: "src/gone.py", "project_source": "/srv/other"})
        setattr(inst, attr, coll)
    return inst, root.resolve(), attrs, analyzed


def test_a_full_walk_ends_with_the_orphan_reconcile_of_its_root(tmp_path: Path) -> None:
    """WIRING (ACT): a full walk no longer only upserts — the walked root's
    vanished file leaves all five collections; the live file and another
    root's same-named path stay."""
    inst, root, attrs, analyzed = _walk_stub(tmp_path)
    stats = inst.analyze_repository(root, incremental=False)
    assert analyzed == ["a.py"]
    assert stats["path_reconcile_deleted"] == 5, stats
    assert stats["path_reconcile_outcomes"] == {root.as_posix(): "ok"}
    for n, attr in enumerate(attrs):
        coll = getattr(inst, attr)
        assert coll.deleted == [_uid(n * 10 + 2)], attr


def test_a_language_filtered_walk_judges_no_file(tmp_path: Path) -> None:
    """LEAVE-ALONE: a walk that did not list every language deletes nothing."""
    inst, root, attrs, _analyzed = _walk_stub(tmp_path)
    stats = inst.analyze_repository(root, language="python", incremental=False)
    assert stats["path_reconcile_deleted"] == 0
    assert all(getattr(inst, attr).deleted == [] for attr in attrs)


def test_unstamped_legacy_rows_are_judged_only_from_the_primary_root(tmp_path: Path) -> None:
    """An unstamped (pre-v0.2.47) row belongs to the PRIMARY project: the
    primary reconcile (strict=False) judges it, an extra root's never does."""
    root = _project(tmp_path)
    for strict, expected in ((True, []), (False, [_uid(1)])):
        funcs = _Coll("P_CodeFunction")
        funcs.seed(_uid(1), file_path="src/gone.py", project_source="")
        funcs.seed(_uid(2), file_path="src/a.py", project_source=root.as_posix())
        cpr.reconcile_root_collections(
            [(funcs, "file_path")], root, lister=lambda _root: {"src/a.py"}, strict=strict)
        assert funcs.deleted == expected, strict


def test_the_scheduled_primary_sweep_uses_the_analyzer_listing(
    tmp_path: Path, monkeypatch,
) -> None:
    """WIRING (HEAD catch-up): with the analyzer path, the daily sweep's
    present set is the analyzer's listing - a file still on disk but no
    longer source (moved under an ignored folder) loses its rows too. The
    listing includes `.claude` (a superset): the per-project `.claude` choice
    lives in the launcher, and a background sweep must never undo it."""
    root = _project(tmp_path, files=("src/a.py", "build/old.py"))
    funcs = _Coll("P_CodeFunction")
    funcs.seed(_uid(1), file_path="src/a.py", project_source=root.as_posix())
    funcs.seed(_uid(2), file_path="build/old.py", project_source=root.as_posix())
    seen = []

    def _snap(python, analyzer, path, *, index_dot_claude=False, **_kw):
        seen.append((python, analyzer, path, index_dot_claude))
        return cpr.AnalyzerFileSnapshot({"src/a.py"}, "f")

    monkeypatch.setattr(cpr, "analyzer_file_snapshot", _snap)

    class _Slot:
        def __enter__(self):
            return object()

        def __exit__(self, *a):
            return False

    out = cpr.reconcile_if_due(
        str(root), "P", tmp_path / "state", lambda _l: None, now=lambda: 1_000_000.0,
        open_collections=lambda _p: (SimpleNamespace(close=lambda: None), [(funcs, "file_path")]),
        slot=_Slot, analyzer="/x/analyze.py", python="/x/python",
    )
    assert out == "ok"
    assert funcs.deleted == [_uid(2)]
    assert seen == [("/x/python", "/x/analyze.py", str(root), True)]


def test_the_source_census_counts_exactly_and_never_reads_unknown_as_zero(
    monkeypatch,
) -> None:
    """The doctor's census: exact per-source counts over the five CODE
    collections only (never the KG / Development), cursor-paged; an
    unreadable class makes the whole census ``None`` (unknown)."""
    from vco_lib import codegraph_source_purge as csp

    colls = {}
    for n, base in enumerate(("CodeFunction", "CodeClass", "CodeModule", "CodeAPI")):
        coll = _Coll(f"P_{base}")
        coll.seed(_uid(n * 10 + 1), file_path="a.py", project_source="/proj")
        coll.seed(_uid(n * 10 + 2), file_path="a.py", project_source="/gone root")
        colls[coll.name] = coll
    opened = []

    class _Collections:
        def exists(self, name):
            return name in colls

        def get(self, name):
            opened.append(name)
            return colls[name]

    client = SimpleNamespace(collections=_Collections())
    assert csp.count_rows_by_project_source("P", client=client) == {
        "/proj": 4, "/gone root": 4}
    assert all(name.startswith("P_Code") for name in opened)

    colls["P_CodeAPI"].fail_pages = True
    assert csp.count_rows_by_project_source("P", client=client) is None


def test_the_head_catchup_hands_its_analyzer_to_the_daily_sweep(
    tmp_path: Path, monkeypatch,
) -> None:
    """WIRING: the production catch-up (no injected reconcile) gives the daily
    sweep the analyzer + interpreter it runs, so the sweep lists through the
    analyzer instead of the disk-existence fallback."""
    from tests.test_v02107_cg3_committed_graph import _git, _Hub
    from vco_lib import codegraph_head_catchup as chc

    root = _project(tmp_path)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    hub = _Hub(recorded=_git(root, "rev-parse", "HEAD"))
    seen = []
    monkeypatch.setattr(cpr, "reconcile_if_due", lambda *a, **k: seen.append((a, k)) or "ok")
    state = root / ".claude" / "state"
    state.mkdir(parents=True)
    deps = chc.Deps(resolve=hub.resolve, run_analyzer=hub.run_analyzer, record=hub.record)
    out = chc.catchup(str(root), "/x/analyze.py", "/x/python", state, lambda _l: None,
                      deps=deps)
    assert out == "up_to_date"
    assert len(seen) == 1
    assert seen[0][1] == {"analyzer": "/x/analyze.py", "python": "/x/python"}


# ── v0.2.111 fix round: H4 (.claude), M3 (subtrees), L8 (enabled purge), L11 ──


def _dot_claude_walk(tmp_path: Path):
    """``_walk_stub`` plus a live ``.claude/hooks/h.py`` and a deleted
    ``.claude/hooks/gone.py``, both with rows in all five collections."""
    inst, root, attrs, analyzed = _walk_stub(tmp_path)
    hook = root / ".claude" / "hooks" / "h.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("def h():\n    return 1\n")
    inst._analyze_python_file = lambda f, _root: analyzed.append(f.relative_to(root).as_posix())
    src = root.as_posix()
    for n, (attr, prop) in enumerate(attrs.items()):
        coll = getattr(inst, attr)
        coll.seed(_uid(500 + n * 10 + 1), **{prop: ".claude/hooks/h.py", "project_source": src})
        coll.seed(_uid(500 + n * 10 + 2), **{prop: ".claude/hooks/gone.py", "project_source": src})
    return inst, root, attrs, analyzed


def _snapshot(inst, attrs) -> "dict[str, str]":
    """uid → path of every seeded row of this root (a delete pops the row)."""
    return {uid: row[prop] for attr, prop in attrs.items()
            for uid, row in getattr(inst, attr).rows.items()
            if row.get("project_source") != "/srv/other"}


def _deleted_paths(inst, attrs, snap) -> "set[str]":
    return {snap[uid] for attr in attrs for uid in getattr(inst, attr).deleted}


def test_an_opted_in_primary_walked_with_the_extras_change_argv_keeps_its_claude_rows(
    tmp_path: Path,
) -> None:
    """H4 (LEAVE-ALONE + ACT): the primary+extras re-index argv the launcher
    builds (``reindex_walk_args`` — `.claude` flag from the project's setting)
    walks an opted-in user project `.claude`-ON and EXPLICIT: the live hook
    keeps its rows, only the deleted file's rows go."""
    module = _load_analyzer()
    inst, root, attrs, analyzed = _dot_claude_walk(tmp_path)
    args = module._build_arg_parser().parse_args([
        str(root), "--project", "Acme", "--json-progress",
        "--index-dot-claude", "--prune-stale",
    ])
    cpr.apply_index_dot_claude(inst, args.index_dot_claude, root, module._resolve_index_dot_claude)
    assert inst.index_dot_claude is True and inst.index_dot_claude_explicit is True
    snap = _snapshot(inst, attrs)
    stats = inst.analyze_repository(root, incremental=False)
    assert ".claude/hooks/h.py" in analyzed
    assert _deleted_paths(inst, attrs, snap) == {"src/gone.py", ".claude/hooks/gone.py"}, stats


def test_a_walk_without_an_explicit_claude_flag_never_deletes_claude_rows(
    tmp_path: Path,
) -> None:
    """H4 belt and braces (LEAVE-ALONE): a bare / autodetected walk of a user
    project (no `.claude` flag: the pre-fix extras-change argv, the HEAD
    catch-up, the resync driver) does not list `.claude`, and still keeps
    every `.claude` row — a guess is never a licence to delete."""
    module = _load_analyzer()
    inst, root, attrs, analyzed = _dot_claude_walk(tmp_path)
    cpr.apply_index_dot_claude(inst, None, root, module._resolve_index_dot_claude)
    assert inst.index_dot_claude is False and inst.index_dot_claude_explicit is False
    snap = _snapshot(inst, attrs)
    inst.analyze_repository(root, incremental=False)
    assert not any(p.startswith(".claude/") for p in analyzed)
    assert _deleted_paths(inst, attrs, snap) == {"src/gone.py"}


def test_an_explicit_no_claude_walk_removes_the_claude_rows(tmp_path: Path) -> None:
    """H4 (ACT): the owner's explicit OFF choice is authoritative — the walk
    that does not index `.claude` removes its rows."""
    module = _load_analyzer()
    inst, root, attrs, _analyzed = _dot_claude_walk(tmp_path)
    cpr.apply_index_dot_claude(inst, False, root, module._resolve_index_dot_claude)
    snap = _snapshot(inst, attrs)
    inst.analyze_repository(root, incremental=False)
    assert _deleted_paths(inst, attrs, snap) == {
        "src/gone.py", ".claude/hooks/h.py", ".claude/hooks/gone.py"}


def test_the_head_catchup_unscoped_walks_carry_no_claude_flag() -> None:
    """H4: the catch-up cannot read the launcher's `.claude` setting, so its
    full / incremental walks pass no flag (the analyzer's autodetect gives
    the same walk, and its reconcile keeps `.claude` rows). Scoped batches
    keep the flag — they never reconcile."""
    from vco_lib import codegraph_head_catchup as chc

    assert chc.UNSCOPED_WALK_DOT_FLAG is None
    full = chc.build_full_argv("/p", "A", chc.UNSCOPED_WALK_DOT_FLAG)
    inc = chc.build_incremental_argv("/p", "A", "a" * 40, chc.UNSCOPED_WALK_DOT_FLAG)
    assert not any("dot-claude" in a for a in full + inc), (full, inc)


def test_an_orchestrator_clone_extra_is_synced_and_swept_with_the_same_files(
    tmp_path: Path,
) -> None:
    """H4: an extra that LOOKS like the orchestrator clone (``vco_lib/`` +
    ``.claude/``) is synced through the shared argv with an explicit
    ``--no-index-dot-claude`` — so the sync walk lists exactly what the daily
    ``reconcile_root`` sweep (``index_dot_claude=False``) lists, and no
    `.claude` row is added by one only to be deleted by the other."""
    from vco_lib import codegraph_extras_refresh as cer

    module = _load_analyzer()
    extra = tmp_path / "clone"
    for rel in ("vco_lib/x.py", ".claude/hooks/h.py", "src/a.py"):
        p = extra / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n")
    assert module._looks_like_orchestrator_root(extra)
    args = module._build_arg_parser().parse_args(
        cer.build_extra_sync_argv(str(extra), "Acme", False, None, str(tmp_path / "proj")))
    inst = module.CodeGraphAnalyzer.__new__(module.CodeGraphAnalyzer)
    cpr.apply_index_dot_claude(inst, args.index_dot_claude, extra, module._resolve_index_dot_claude)
    assert inst.index_dot_claude is False and inst.index_dot_claude_explicit is True
    sync_walk = {p.relative_to(extra).as_posix() for p in module.list_files_for_reconcile(
        extra, index_dot_claude=inst.index_dot_claude)}
    sweep = {p.relative_to(extra).as_posix() for p in module.list_files_for_reconcile(
        extra, index_dot_claude=False)}
    assert sync_walk == sweep
    assert not any(p.startswith(".claude/") for p in sync_walk), sync_walk


def test_an_incremental_walk_keeps_the_rows_of_unchanged_files(tmp_path: Path) -> None:
    """L11 (LEAVE-ALONE): an ``--incremental`` walk that re-parses nothing
    (no file changed) judges against the PRE-filter discovery — the unchanged
    file keeps its rows and is not re-embedded; only the vanished file goes."""
    inst, root, attrs, analyzed = _walk_stub(tmp_path)
    inst._filter_changed_files = lambda _repo, _files, since_commit=None: []
    snap = _snapshot(inst, attrs)
    stats = inst.analyze_repository(root, incremental=True)
    assert analyzed == []
    assert stats["path_reconcile_outcomes"] == {root.as_posix(): "ok"}
    assert _deleted_paths(inst, attrs, snap) == {"src/gone.py"}


def test_a_subtree_that_lists_nothing_authorises_no_delete_there(tmp_path: Path) -> None:
    """M3 (LEAVE-ALONE + ACT): under a non-git root, rows under a nested
    mount point with nothing mounted (an empty directory) and under an
    unreadable directory are kept; a deleted file beside live ones and a
    folder deleted outright are still removed."""
    import os

    root = _project(tmp_path, files=("src/a.py", "locked/inner/z.py"))
    (root / "mnt").mkdir()  # the mount point, nothing mounted
    funcs = _Coll("P_CodeFunction")
    paths = {
        1: "src/a.py", 2: "src/gone.py", 3: "mnt/share/b.py",
        4: "locked/inner/z.py", 5: "old/deleted.py",
    }
    for n, p in paths.items():
        funcs.seed(_uid(n), file_path=p, project_source=root.as_posix())
    locked = root / "locked"
    os.chmod(locked, 0)
    try:
        res = cpr.reconcile_root_collections(
            [(funcs, "file_path")], root,
            lister=lambda _root: {"src/a.py"},  # the unreadable subtree lists nothing
            committed=lambda _r: (cpr.NOT_GIT, None),
        )
    finally:
        os.chmod(locked, 0o755)
    assert res.outcome == "ok", res
    assert set(funcs.deleted) == {_uid(2), _uid(5)}, res
    assert res.kept_unlistable == 2


def _enabled_cfg(*paths: str):
    return SimpleNamespace(
        code_graph_collection_prefix="P",
        code_graph_extra_paths=tuple(SimpleNamespace(path=p, enabled=True) for p in paths),
    )


def test_an_explicit_purge_refuses_a_still_enabled_folder_unless_for_disable(
    tmp_path: Path, monkeypatch,
) -> None:
    """L8: the explicit purge compares RESOLVED forms — a symlinked spelling
    of an enabled code folder is refused (LEAVE-ALONE) unless the launcher's
    Disable/Remove passes ``--for-disable`` (ACT)."""
    from vco_lib import codegraph_source_purge as csp

    real = tmp_path / "real_extra"
    real.mkdir()
    link = tmp_path / "link_extra"
    link.symlink_to(real, target_is_directory=True)
    calls = []
    monkeypatch.setattr(csp, "purge_rows_for_project_source", lambda prefix, source: (
        calls.append(source) or {"counts": {"P_CodeFunction": 2}, "failures": 0}))
    monkeypatch.setattr("vco_lib.project_config.resolve", lambda _root: _enabled_cfg(real.as_posix()))
    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: {"/proj"})
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        csp.main(["--project-root", "/proj", "--source", link.as_posix(), "--json"])
    reply = json.loads(buf.getvalue())
    assert calls == [] and reply["failures"] == 1 and "still enabled" in reply["refused"]
    buf = io.StringIO()
    with redirect_stdout(buf):
        csp.main(["--project-root", "/proj", "--source", link.as_posix(),
                  "--for-disable", "--json"])
    reply = json.loads(buf.getvalue())
    assert calls == [link.as_posix()] and reply["refused"] is None


def test_the_doctor_treats_a_differently_spelled_enabled_folder_as_enabled(
    tmp_path: Path, monkeypatch,
) -> None:
    """L8: rows stamped with the RESOLVED path of an enabled folder whose
    stored path is a symlink are not polluters — the doctor never prints a
    purge for a folder in use."""
    from vco_lib import codegraph_source_purge as csp

    real = tmp_path / "real_extra"
    real.mkdir()
    link = tmp_path / "link_extra"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr("vco_lib.project_config.resolve", lambda _root: _enabled_cfg(link.as_posix()))
    monkeypatch.setattr(csp, "count_rows_by_project_source", lambda _prefix: {
        str(tmp_path): 3, real.as_posix(): 9})
    monkeypatch.setattr(csp._cr, "primary_sources_for", lambda _root: {str(tmp_path)})
    fn, _scopes = doctor.PROBES["codegraph_source_polluters"]
    assert [f.status for f in fn(tmp_path, doctor.DoctorResolvers(), {})] == [doctor.STATUS_OK]
