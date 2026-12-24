# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.73 R-track: resync trigger observability + owed-gating + verification.

R-5 (RT-2): detached children log to <vct_root_dir>/logs/resync-<proj>-<ts>.log
            instead of DEVNULL; the deferral resume command is shlex-quoted.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import codegraph_resync as cr  # noqa: E402


def _stub_analyzer_tree(root: Path) -> None:
    scripts = root / ".claude" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "analyze_code_graph.py").write_text("# stub\n")


class _FakeProc:
    pid = 4321


# ─────────────────────────── R-5: log file ───────────────────────────


def test_children_log_to_vct_root_logs_dir(monkeypatch, tmp_path):
    """stdout/stderr of BOTH detached children go to the per-spawn log file
    (not DEVNULL), created under <vct_root_dir>/logs/."""
    state_dir = tmp_path / "vct-state"
    monkeypatch.setenv("VCT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    repo = tmp_path / "repo"
    repo.mkdir()
    _stub_analyzer_tree(repo)

    spawned = []

    def _fake_popen(argv, **kwargs):
        spawned.append({"argv": argv, "kwargs": kwargs})
        return _FakeProc()

    monkeypatch.setattr(cr.subprocess, "Popen", _fake_popen)
    result = cr.spawn_background_resync(
        repo, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"
    logs = list((state_dir / "logs").glob("resync-MyProj-*.log"))
    assert len(logs) == 1, "one per-spawn log file must exist"
    assert b"codegraph resync for MyProj" in logs[0].read_bytes()
    for rec in spawned:
        out = rec["kwargs"]["stdout"]
        assert out is not subprocess.DEVNULL, "children must not be DEVNULL'd"
        assert Path(out.name) == logs[0]
        assert rec["kwargs"]["stderr"] is out


def test_log_prep_failure_degrades_to_devnull(monkeypatch, tmp_path):
    """Log-path failure must never block the spawn — degrade to DEVNULL."""
    monkeypatch.setattr(cr, "_resync_log_path", lambda name: None)
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    repo = tmp_path / "repo"
    repo.mkdir()
    _stub_analyzer_tree(repo)

    spawned = []

    def _fake_popen(argv, **kwargs):
        spawned.append(kwargs)
        return _FakeProc()

    monkeypatch.setattr(cr.subprocess, "Popen", _fake_popen)
    result = cr.spawn_background_resync(
        repo, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"
    assert all(k["stdout"] is subprocess.DEVNULL for k in spawned)


def test_log_filename_sanitizes_project_name(monkeypatch, tmp_path):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct-state"))
    p = cr._resync_log_path("weird name/with:chars")
    assert p is not None
    assert p.name.startswith("resync-weird_name_with_chars-")
    assert "/" not in p.name and ":" not in p.name


def test_two_spawns_never_share_a_log_file(monkeypatch, tmp_path):
    """v0.2.105 fix round (review NIT): the name was second-resolution and
    the file opens in APPEND mode, so two spawns in the same second shared a
    log — and the post-walk soft-skip reader could then find the FIRST run's
    "analysis skipped" line and refuse a walk that actually ran. Every spawn
    now gets its own file. RED-PROOF: the one-second stamp made these two
    names equal."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct-state"))
    # v0.2.113: the Windows clock does not tick between close calls (19 of 50
    # names were distinct on a real machine)
    monkeypatch.setattr(cr.time, "time_ns", lambda: 1_700_000_000_123_456_789)
    paths = [cr._resync_log_path("MyProj") for _ in range(50)]
    assert all(p is not None for p in paths)
    names = {str(p.name) for p in paths if p is not None}
    assert len(names) == 50, "each spawn must get its own log file"


def test_the_post_walk_reader_sees_only_this_runs_log(monkeypatch, tmp_path):
    """The reader's contract, driven through the real helpers: a marker in
    ANOTHER run's file is irrelevant — the caller passes its own spawn's
    path."""
    from vco_lib.codegraph_analyzer_outcome import log_says_analysis_skipped

    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct-state"))
    first = cr._resync_log_path("MyProj")
    second = cr._resync_log_path("MyProj")
    assert first is not None and second is not None
    first.write_text(
        "⚠️  Code-graph analysis skipped: no backend\n", encoding="utf-8")
    second.write_text("Code-graph analysis: 42 files analyzed\n", encoding="utf-8")
    assert log_says_analysis_skipped(first, 256 * 1024) is True
    assert log_says_analysis_skipped(second, 256 * 1024) is False


# ─────────────────── R-5 rider (A-1): quoted resume command ─────────────────


def test_resume_command_is_shlex_quoted(monkeypatch, tmp_path):
    """A repo path containing spaces must survive into the deferral command."""
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: False)
    repo = tmp_path / "my repo with spaces"
    repo.mkdir()
    _stub_analyzer_tree(repo)

    result = cr.spawn_background_resync(
        repo, "MyProj", python_exe=sys.executable, check_owed=False
    )
    assert result.status == "deferred"
    if result.deferral is not None:
        cmd = result.deferral.command_to_apply
        assert "'" in cmd or '"' in cmd, "spaced path must be quoted"
        # The quoted command round-trips through shlex to the same argv.
        import shlex

        parts = shlex.split(cmd)
        assert repo.as_posix() in parts  # `/` on Windows too: every shell there takes it
        # v0.2.104 (G5): the printed command is the resync DRIVER.
        i = parts.index("--project")
        assert parts[i + 1] == "MyProj"
        assert "--run-resync" in parts


# ─────────────────── R-6: gate the trigger on owed work ───────────────────


def test_embed_revision_parses_from_real_analyzer():
    """The regex parse of the shipped analyzer must agree with the constant
    the analyzer module actually defines (lock-step guard)."""
    import importlib.util
    import types as _t

    analyzer_path = REPO_ROOT / "templates" / "scripts" / "analyze_code_graph.py"
    parsed = cr._resolve_embed_revision(analyzer_path)

    spec = importlib.util.spec_from_file_location(
        "_r6_analyzer_probe", str(analyzer_path)
    )
    assert spec is not None and spec.loader is not None
    mod: _t.ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    assert parsed == mod.CODEGRAPH_EMBED_REVISION


def test_embed_revision_fallback_on_missing_or_garbage(tmp_path):
    assert cr._resolve_embed_revision(None) == cr._FALLBACK_EMBED_REVISION
    missing = tmp_path / "nope.py"
    assert cr._resolve_embed_revision(missing) == cr._FALLBACK_EMBED_REVISION
    garbage = tmp_path / "garbage.py"
    garbage.write_text("no anchor line here\n")
    assert cr._resolve_embed_revision(garbage) == cr._FALLBACK_EMBED_REVISION


class _AggColl:
    """Collection fake: filtered aggregate and/or embed_revision iterator."""

    def __init__(self, agg_count=None, agg_raises=False, rows=None,
                 iter_raises=False):
        import types as _t

        self.name = "X"
        self._rows = rows or []
        self._iter_raises = iter_raises
        if agg_raises:
            def _boom(**kw):
                raise RuntimeError("no null index")
            self.aggregate = _t.SimpleNamespace(over_all=_boom)
        else:
            self.aggregate = _t.SimpleNamespace(
                over_all=lambda **kw: _t.SimpleNamespace(total_count=agg_count)
            )
        # v0.2.107 CG-1: the stale probe is a one-row existence read now
        # (fetch_objects limit=1), not a filtered Aggregate; it mirrors
        # the same count (None / raising = probe unavailable).
        def _probe(**_kw):
            if agg_raises or agg_count is None:
                raise RuntimeError("probe unavailable")
            return _t.SimpleNamespace(objects=[object()] if agg_count else [])
        self.query = _t.SimpleNamespace(fetch_objects=_probe)

    def iterator(self, return_properties=None):
        import types as _t

        if self._iter_raises:
            raise RuntimeError("scan failed")
        for rev in self._rows:
            yield _t.SimpleNamespace(properties={"embed_revision": rev})


class _FakeClient:
    def __init__(self, colls):
        import types as _t

        self._colls = colls
        self.collections = _t.SimpleNamespace(
            exists=lambda name: name in colls,
            get=lambda name: colls[name],
        )
        self.closed = False

    def close(self):
        self.closed = True


def _client_for(prefix, module_coll, class_coll, func_coll):
    return _FakeClient({
        f"{prefix}_CodeModule": module_coll,
        f"{prefix}_CodeClass": class_coll,
        f"{prefix}_CodeFunction": func_coll,
    })


def test_count_stale_rows_aggregate_path(monkeypatch):
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    # v0.2.107 CG-1: a positive existence probe pays one exact scan, which
    # supplies the count (2 stale of 3 rows), instead of a filtered Aggregate.
    client = _client_for(
        "Proj", _AggColl(agg_count=0), _AggColl(agg_count=2, rows=[0, None, 1]),
        _AggColl(agg_count=0),
    )
    counts = cr.count_stale_rows("Proj", current_revision=1, client=client)
    assert counts == {
        "Proj_CodeModule": 0, "Proj_CodeClass": 2, "Proj_CodeFunction": 0,
    }


def test_count_stale_rows_null_safe_scan_fallback(monkeypatch):
    """Aggregate unavailable (e.g. IsNull unindexed on an old collection) →
    the NULL-safe scan classifies NULL + mismatched revisions as stale."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    func = _AggColl(agg_raises=True, rows=[None, 0, 1, 1, "bad"])
    client = _client_for("Proj", _AggColl(agg_count=0), _AggColl(agg_count=0), func)
    counts = cr.count_stale_rows("Proj", current_revision=1, client=client)
    assert counts is not None
    assert counts["Proj_CodeFunction"] == 3  # NULL + 0 + unparseable


def test_count_stale_rows_absent_collection_counts_zero(monkeypatch):
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    client = _FakeClient({})  # nothing exists
    counts = cr.count_stale_rows("Proj", current_revision=1, client=client)
    assert counts == {
        "Proj_CodeModule": 0, "Proj_CodeClass": 0, "Proj_CodeFunction": 0,
    }


def test_count_stale_rows_undeterminable_returns_none(monkeypatch):
    """Both tiers failing on one collection → the WHOLE probe is None
    (never a wrong zero)."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    broken = _AggColl(agg_raises=True, iter_raises=True)
    client = _client_for("Proj", _AggColl(agg_count=0), _AggColl(agg_count=0), broken)
    assert cr.count_stale_rows("Proj", current_revision=1, client=client) is None


# ─────────── v0.2.74 R3: reachability filter + aggregate-first bound ───────────


class _R3PathColl:
    """Collection fake carrying per-row paths so the R3 reachability filter can
    run; records iterator scans to assert the aggregate-first bound."""

    def __init__(self, agg_count, rows=None):
        import types as _t

        self.name = "X"
        self._rows = rows or []
        self.iter_calls = 0
        self.aggregate = _t.SimpleNamespace(
            over_all=lambda **kw: _t.SimpleNamespace(total_count=agg_count)
        )
        # v0.2.107 CG-1: the stale probe is a one-row existence read now
        # (fetch_objects limit=1), not a filtered Aggregate; it mirrors
        # the same count (None / raising = probe unavailable).
        def _probe(**_kw):
            if False or agg_count is None:
                raise RuntimeError("probe unavailable")
            return _t.SimpleNamespace(objects=[object()] if agg_count else [])
        self.query = _t.SimpleNamespace(fetch_objects=_probe)

    def iterator(self, return_properties=None):
        import types as _t

        self.iter_calls += 1
        for props in self._rows:
            yield _t.SimpleNamespace(properties=props)


def test_r3_aggregate_zero_skips_scan_with_repo_root(monkeypatch, tmp_path):
    """R3 bound: aggregate 0 → return 0 with NO per-row scan even when a
    repo_root is supplied (the converged steady-state cost is one aggregate)."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    module, klass, func = _R3PathColl(0), _R3PathColl(0), _R3PathColl(0)
    client = _client_for("Proj", module, klass, func)
    counts = cr.count_stale_rows(
        "Proj", current_revision=1, client=client, repo_root=tmp_path,
    )
    assert counts == {
        "Proj_CodeModule": 0, "Proj_CodeClass": 0, "Proj_CodeFunction": 0,
    }
    assert (module.iter_calls, klass.iter_calls, func.iter_calls) == (0, 0, 0)


def test_r3_excludes_orphan_rows_from_owed_count(monkeypatch, tmp_path):
    """R3: with repo_root, orphan (deleted-file) stale rows are excluded so the
    owed-probe can converge; reachable stale rows still count."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    (tmp_path / "live.py").write_text("# real\n")
    func = _R3PathColl(agg_count=2, rows=[
        {"embed_revision": 0, "file_path": "live.py"},   # reachable stale
        {"embed_revision": 0, "file_path": "gone.py"},   # orphan → excluded
    ])
    client = _client_for("Proj", _R3PathColl(0), _R3PathColl(0), func)
    counts = cr.count_stale_rows(
        "Proj", current_revision=1, client=client, repo_root=tmp_path,
    )
    assert counts["Proj_CodeFunction"] == 1
    assert func.iter_calls == 1


def test_spawn_not_owed_when_probe_confirms_zero(monkeypatch, tmp_path):
    """POSITIVE zero from the probe → status not_owed, NOTHING spawned."""
    # v0.2.102 (W1-C S4/S5): "converged" now also means both one-time audits
    # are recorded for the project; this test pins the revision/cleanup gate.
    monkeypatch.setattr(cr, "_one_time_audits_owed", lambda *a, **k: [])
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(
        cr, "count_stale_rows", lambda *a, **k: {"P_CodeFunction": 0}
    )
    _stub_analyzer_tree(tmp_path)

    def _no_spawn(*a, **k):
        raise AssertionError("nothing may spawn when no work is owed")

    monkeypatch.setattr(cr.subprocess, "Popen", _no_spawn)
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "not_owed"
    assert result.pid is None


def test_spawn_proceeds_when_probe_undeterminable(monkeypatch, tmp_path):
    """None from the probe (Weaviate down etc.) → proceed like pre-R-6
    (conservative: only a positive zero skips)."""
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    _stub_analyzer_tree(tmp_path)
    monkeypatch.setattr(cr.subprocess, "Popen", lambda *a, **k: _FakeProc())
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"


def test_spawn_proceeds_when_rows_owed(monkeypatch, tmp_path):
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(
        cr, "count_stale_rows", lambda *a, **k: {"P_CodeFunction": 7}
    )
    _stub_analyzer_tree(tmp_path)
    monkeypatch.setattr(cr.subprocess, "Popen", lambda *a, **k: _FakeProc())
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"


# ─── A1 (v0.2.76 / CG-4): pure-deletion inertness — cleanup-owed gate ───────


def test_count_cleanup_owed_counts_deleted_primary_current_rev(monkeypatch, tmp_path):
    """A deleted-from-disk row at the CURRENT revision (embed-converged, so
    count_stale_rows returns 0) IS counted by the cleanup-owed probe — this is
    the CG-4 gap. A reachable current-revision row in the same collection is
    NOT counted."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    (tmp_path / "live.py").write_text("# real\n")
    func = _R3PathColl(agg_count=0, rows=[
        {"embed_revision": 1, "file_path": "live.py"},   # reachable → keep
        {"embed_revision": 1, "file_path": "gone.py"},   # deleted → owed sweep
    ])
    client = _client_for("Proj", _R3PathColl(0), _R3PathColl(0), func)
    n = cr.count_cleanup_owed_rows("Proj", repo_root=tmp_path, client=client)
    assert n == 1


class _ConfigPathColl(_R3PathColl):
    """Like _R3PathColl but exposes a `config.get()` advertising `project_source`
    so the cleanup-owed probe's source-scoping path (B1) is exercised (the real
    Weaviate collection has this; the bare fake's missing config disables
    scoping defensively)."""

    def __init__(self, agg_count, rows=None):
        import types as _t

        super().__init__(agg_count, rows=rows)
        _props = [_t.SimpleNamespace(name=n) for n in
                  ("file_path", "embed_revision", "project_source")]
        self.config = _t.SimpleNamespace(
            get=lambda: _t.SimpleNamespace(properties=_props)
        )


def test_count_cleanup_owed_ignores_extra_path_deleted_rows(monkeypatch, tmp_path):
    """B1: an extra-path deleted row (project_source outside the primary root)
    is NEVER counted — it converges on its own root's walk."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    (tmp_path / "README.md").write_text("x\n")  # the root holds entries
    func = _ConfigPathColl(agg_count=0, rows=[
        {"embed_revision": 1, "file_path": "gone.py",
         "project_source": "/some/other/root"},   # extra-path deleted → skip
        {"embed_revision": 1, "file_path": "gone2.py",
         "project_source": tmp_path.as_posix()},   # primary deleted → count
    ])
    client = _client_for("Proj", _R3PathColl(0), _R3PathColl(0), func)
    n = cr.count_cleanup_owed_rows("Proj", repo_root=tmp_path, client=client)
    assert n == 1


def test_count_cleanup_owed_is_zero_under_an_empty_root(monkeypatch, tmp_path):
    """v0.2.107 DESTRUCTIVE-03a: an empty root (unmounted drive) owes no
    cleanup, so the gate never spawns a walk that could only sweep it."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    func = _ConfigPathColl(agg_count=0, rows=[
        {"embed_revision": 1, "file_path": "gone2.py",
         "project_source": tmp_path.as_posix()},
    ])
    client = _client_for("Proj", _R3PathColl(0), _R3PathColl(0), func)
    assert cr.count_cleanup_owed_rows("Proj", repo_root=tmp_path, client=client) == 0


def test_count_cleanup_owed_none_on_scan_failure(monkeypatch, tmp_path):
    """An incomplete scan must never conclude 'nothing to clean' — None."""
    monkeypatch.setattr(cr, "_collection_prefix", lambda name: "Proj")
    broken = _AggColl(agg_raises=True, iter_raises=True)
    client = _client_for("Proj", _R3PathColl(0), _R3PathColl(0), broken)
    assert cr.count_cleanup_owed_rows("Proj", repo_root=tmp_path, client=client) is None


def test_spawn_proceeds_when_cleanup_owed_despite_zero_stale(monkeypatch, tmp_path):
    """ACT (the CG-4 fix): embed-stale count is a positive zero BUT a
    deleted-primary row is owed a sweep → the gate must SPAWN (not not_owed),
    so the analyzer's whole-repo CG-4 sweep runs."""
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: {"P_CodeFunction": 0})
    monkeypatch.setattr(cr, "count_cleanup_owed_rows", lambda *a, **k: 3)
    _stub_analyzer_tree(tmp_path)
    monkeypatch.setattr(cr.subprocess, "Popen", lambda *a, **k: _FakeProc())
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"


def test_spawn_not_owed_when_zero_stale_and_zero_cleanup(monkeypatch, tmp_path):
    """LEAVE-ALONE: embed-stale 0 AND no deleted-primary rows → not_owed,
    NOTHING spawns (the CG-4 probe must not spawn on a fully-converged graph)."""
    # v0.2.102 (W1-C S4/S5): "converged" now also means both one-time audits
    # are recorded for the project; this test pins the revision/cleanup gate.
    monkeypatch.setattr(cr, "_one_time_audits_owed", lambda *a, **k: [])
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: {"P_CodeFunction": 0})
    monkeypatch.setattr(cr, "count_cleanup_owed_rows", lambda *a, **k: 0)
    _stub_analyzer_tree(tmp_path)

    def _no_spawn(*a, **k):
        raise AssertionError("nothing may spawn on a fully-converged graph")

    monkeypatch.setattr(cr.subprocess, "Popen", _no_spawn)
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "not_owed"


def test_spawn_leaves_alone_when_cleanup_owed_undeterminable(monkeypatch, tmp_path):
    """None from the cleanup-owed probe (Weaviate down mid-probe), on top of a
    positive-zero embed-stale count → LEAVE ALONE (status not_owed, NOTHING
    spawned). The spawn gate is `if not (cleanup_owed and cleanup_owed > 0)`, so
    an undeterminable (None) cleanup-owed count keeps the not_owed the stale
    probe already reached — it does NOT authorise a spawn. Conservative here
    means "don't purge on uncertainty" (the spawned sweep would DELETE rows), so
    uncertainty must leave the graph untouched, not trigger a sweep."""
    # v0.2.102 (W1-C S4/S5): "converged" now also means both one-time audits
    # are recorded for the project; this test pins the revision/cleanup gate.
    monkeypatch.setattr(cr, "_one_time_audits_owed", lambda *a, **k: [])
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: {"P_CodeFunction": 0})
    monkeypatch.setattr(cr, "count_cleanup_owed_rows", lambda *a, **k: None)
    _stub_analyzer_tree(tmp_path)

    def _no_spawn(*a, **k):
        raise AssertionError("nothing may spawn when cleanup-owed is undeterminable")

    monkeypatch.setattr(cr.subprocess, "Popen", _no_spawn)
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "not_owed"


def test_install_shim_resolves_ledger_on_not_owed():
    """Source-level guard: not_owed resolves the (deliberately foreign)
    resync ledger entry.  v0.2.96 (M-2): the handling chain moved VERBATIM
    out of install.py into ``codegraph_resync.report_trigger_result`` (the
    install line ratchet answered by EXTRACTION, per its own rule), so the
    guard pins BOTH halves — the vco_lib home owns the branch (via the
    module's ONE condition-id constant), and install.py delegates to it.
    v0.2.104: the spawn + report chain moved on into
    ``codegraph_resync.trigger_update_resync`` (install line ratchet again);
    install.py hands it PROJECT_ROOT, and the end-to-end behaviour is pinned
    by ``test_v0283_embed_resync_selfclear_pin``."""
    src = (REPO_ROOT / "vco_lib" / "codegraph_resync.py").read_text(encoding="utf-8")
    assert 'result.status == "not_owed"' in src
    assert 'mark_resolved(_CONDITION_ID)' in src
    assert '_CONDITION_ID = "codegraph_embed_resync_pending"' in src
    assert "report_trigger_result(result, project_name, deferral_report" in src
    install_src = (REPO_ROOT / "install.py").read_text(encoding="utf-8")
    assert "trigger_update_resync(PROJECT_ROOT," in install_src


# ─────────── R-7: driver runs analyzer, verifies, defers one-time ───────────


class _RunRecord:
    def __init__(self, returncode=0):
        self.calls = []
        self._rc = returncode

    def __call__(self, argv, **kwargs):
        import types as _t

        self.calls.append({"argv": argv, "kwargs": kwargs})
        return _t.SimpleNamespace(returncode=self._rc)


def _persisted_cids(folder: Path) -> set:
    from vco_lib.deferral_report import DeferralReport

    return {e.condition_id for e in DeferralReport.read(folder).entries}


def _seed_pending_deferral(folder: Path) -> None:
    from vco_lib.deferral_report import DeferralEntry, DeferralReport

    rep = DeferralReport.read(folder)
    rep.add_entry(DeferralEntry(
        condition_id="codegraph_embed_resync_pending",
        title="pending", detected="d", why_deferred="w",
        command_to_apply="cmd", severity="warning",
    ))
    rep.write(folder)


def _no_worktree_no_cleanup(monkeypatch):
    """The heal's own probes, answered without git or Weaviate: not a linked
    worktree, no deleted-file rows awaiting the sweep."""
    import vco_lib.git_meta as _gm

    monkeypatch.setattr(_gm, "linked_worktree_main", lambda _root: None)
    monkeypatch.setattr(cr, "count_cleanup_owed_rows", lambda *a, **k: 0)


def test_driver_converged_resolves_persisted_deferral(monkeypatch, tmp_path):
    """v0.2.107: a positive zero runs no analyzer (the revision heal pages
    only owed rows) and still resolves the persisted ledger entry."""
    _seed_pending_deferral(tmp_path)
    _no_worktree_no_cleanup(monkeypatch)
    rec = _RunRecord(returncode=0)
    monkeypatch.setattr(cr.subprocess, "run", rec)
    # v0.2.105: the driver\'s backend-reachability gate must not probe a
    # real code-embed/Ollama from these tests.
    monkeypatch.setattr(cr, "code_backend_down_waiting",
                        lambda *a, **k: (None, False))
    monkeypatch.setattr(
        cr, "count_stale_rows", lambda *a, **k: {"P_CodeFunction": 0}
    )
    rc = cr.run_resync_and_verify(
        "MyProj", tmp_path, tmp_path / "analyze_code_graph.py"
    )
    assert rc == 0
    assert rec.calls == [], "nothing owed: no analyzer run"
    assert "codegraph_embed_resync_pending" not in _persisted_cids(tmp_path), (
        "positive zero-stale must resolve the persisted ledger entry"
    )


def test_driver_unconverged_records_one_time_deferral(monkeypatch, tmp_path):
    rec = _RunRecord(returncode=0)
    monkeypatch.setattr(cr.subprocess, "run", rec)
    # v0.2.105: the driver\'s backend-reachability gate must not probe a
    # real code-embed/Ollama from these tests.
    monkeypatch.setattr(cr, "code_backend_down_waiting",
                        lambda *a, **k: (None, False))
    monkeypatch.setattr(
        cr, "count_stale_rows", lambda *a, **k: {"P_CodeFunction": 42}
    )
    rc = cr.run_resync_and_verify(
        "MyProj", tmp_path, tmp_path / "analyze_code_graph.py",
        prune_stale=True,
    )
    assert rc == 0
    from vco_lib.deferral_report import DeferralReport

    rep = DeferralReport.read(tmp_path)
    assert rep.has_condition("codegraph_embed_resync_pending")
    entry = [e for e in rep.entries
             if e.condition_id == "codegraph_embed_resync_pending"][0]
    assert "42" in entry.detected
    # v0.2.104 (R1 L2): the printed recovery is the resync DRIVER and never
    # carries --prune-stale (it deletes the rows an unconverged walk left
    # unvisited) even though this run was started with it.
    assert "--prune-stale" not in entry.command_to_apply
    assert "--run-resync" in entry.command_to_apply
    assert "MyProj" in entry.command_to_apply
    # --prune-stale reached the analyzer argv too.
    assert "--prune-stale" in rec.calls[0]["argv"]


def test_driver_unverifiable_probe_still_surfaces(monkeypatch, tmp_path):
    """DESIGN-DECISION: unverifiable convergence must SURFACE (one-time
    deferral), never soft-fail into a void. v0.2.107: and an undeterminable
    count runs no analyzer at all (the heal changes nothing on doubt)."""
    _no_worktree_no_cleanup(monkeypatch)
    rec = _RunRecord(returncode=0)
    monkeypatch.setattr(cr.subprocess, "run", rec)
    # v0.2.105: the driver's backend-reachability gate must not probe a
    # real code-embed/Ollama from these tests.
    monkeypatch.setattr(cr, "code_backend_down_waiting",
                        lambda *a, **k: (None, False))
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    cr.run_resync_and_verify(
        "MyProj", tmp_path, tmp_path / "analyze_code_graph.py"
    )
    from vco_lib.deferral_report import DeferralReport

    rep = DeferralReport.read(tmp_path)
    assert rep.has_condition("codegraph_embed_resync_pending")
    entry = rep.entries[0]
    assert "could not be verified" in entry.detected
    assert rec.calls == [], "undeterminable count: no analyzer run"


def test_driver_analyzer_crash_never_raises(monkeypatch, tmp_path):
    from tests.common.revision_heal_fakes import heal_always_runs

    heal_always_runs(monkeypatch, cr)  # the heal runs; its analyzer cannot start

    def _boom(*a, **k):
        raise OSError("exec failed")

    monkeypatch.setattr(cr.subprocess, "run", _boom)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    assert cr.run_resync_and_verify(
        "MyProj", tmp_path, tmp_path / "analyze_code_graph.py"
    ) == 0


def test_spawn_launches_driver_not_bare_analyzer(monkeypatch, tmp_path):
    """The detached child is the --run-resync driver wrapping the analyzer."""
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    monkeypatch.setattr(cr, "_register_spawn_with_hub", lambda *a, **k: None)
    _stub_analyzer_tree(tmp_path)

    spawned = []
    monkeypatch.setattr(
        cr.subprocess, "Popen",
        lambda argv, **kw: (spawned.append(argv), _FakeProc())[1],
    )
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"
    driver = [a for a in spawned if "--run-resync" in a]
    assert len(driver) == 1
    argv = driver[0]
    assert "--repo-root" in argv and "--analyzer" in argv
    assert "--force-recreate" not in argv


def test_spawn_never_forwards_prune_stale(monkeypatch, tmp_path):
    """Pre-gate correctness audit C-1: the revision-gated resync MUST NEVER
    forward --prune-stale. It hash-skips every already-converged file, so those
    files' rows are 'unvisited' and prune would DELETE them — destroying the
    majority of an already-converged code graph while the stale-count verifier
    falsely reports 'converged'. Prune is only safe from a FULL walk."""
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    monkeypatch.setattr(cr, "_register_spawn_with_hub", lambda *a, **k: None)
    _stub_analyzer_tree(tmp_path)
    spawned = []
    monkeypatch.setattr(
        cr.subprocess, "Popen",
        lambda argv, **kw: (spawned.append(argv), _FakeProc())[1],
    )
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"
    driver = [a for a in spawned if "--run-resync" in a][0]
    assert "--prune-stale" not in driver, (
        "resync must NEVER prune — it hash-skips converged files (C-1)"
    )


def test_spawn_leaves_registration_to_the_driver(monkeypatch, tmp_path):
    """The spawn registers nothing: ``Popen().pid`` (4321 here) is not the
    driver's pid on Windows (venv redirector), so the DRIVER registers itself
    with ``os.getpid()`` — the pid its progress and terminal reports carry.
    Pinned end to end in tests/test_codegraph_driver_walk_identity.py."""
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    registered = []
    monkeypatch.setattr(
        cr, "_register_spawn_with_hub",
        lambda *a, **k: registered.append((a, k)),
    )
    _stub_analyzer_tree(tmp_path)
    monkeypatch.setattr(cr.subprocess, "Popen", lambda *a, **k: _FakeProc())
    result = cr.spawn_background_resync(
        tmp_path, "MyProj", python_exe=sys.executable
    )
    assert result.status == "launched"
    assert result.pid == 4321, "the spawn still reports the pid it started"
    assert registered == []


def test_driver_registers_itself_with_its_own_pid(monkeypatch, tmp_path):
    """name, the driver's own pid, AND the repo_root path (the C-3 primary
    resolver) are passed — by the driver, once, before the walk."""
    registered = []
    monkeypatch.setattr(
        cr, "_register_spawn_with_hub",
        lambda name, pid, repo_root=None: registered.append(
            (name, pid, str(repo_root) if repo_root is not None else None)
        ),
    )
    monkeypatch.setattr(cr, "_run_resync_and_verify_slotted", lambda *a, **k: 0)
    assert cr.run_resync_and_verify(
        "MyProj", tmp_path, tmp_path / "analyze_code_graph.py"
    ) == 0
    assert registered == [("MyProj", os.getpid(), str(tmp_path))]


def test_hub_registration_is_soft_when_hub_down(monkeypatch, tmp_path):
    """Closed port / missing token → no raise (observability, not a gate)."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "empty-state"))
    monkeypatch.setenv("VCT_HUB_PORT", "1")  # nothing listens on port 1
    monkeypatch.setenv("VCT_HUB_TOKEN", "t")
    cr._register_spawn_with_hub("MyProj", 123, repo_root=str(tmp_path))  # no raise


def test_hub_registration_body_includes_repo_root(monkeypatch, tmp_path):
    """C-3: repo_root is the PRIMARY resolver on the hub side (project_name is
    the codegraph name, not resolvable from the path segment). Verify it lands
    in the POST body."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    (tmp_path / "hub.port").write_text("7700", encoding="utf-8")
    (tmp_path / "hub.token").write_text("tok", encoding="utf-8")
    captured = {}

    def _fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = req.data

        class _R:
            status = 200
        return _R()

    monkeypatch.setattr(cr, "open_url", _fake_urlopen)
    cr._register_spawn_with_hub("MyProj", 4321, repo_root="/abs/repo/root")
    import json as _json
    assert captured["url"].endswith("/codegraph-builds")  # plural path (C-3)
    payload = _json.loads(captured["body"].decode("utf-8"))
    assert payload["repo_root"] == "/abs/repo/root"
    assert payload["pid"] == 4321


# ─── v0.2.91 (WP-D item 4): stale-env hub-token fallback ────────────────
#
# THE SEAM: `$VCT_HUB_TOKEN` wins over the on-disk token and the hub
# rotates that file on every start, so an install run launched from a
# pre-update shell registered its resync spawn with a dead credential —
# the build row never landed, and the launcher GUI showed no running walk
# while the analyzer churned invisibly.
#
# NO LATCH here (deliberate): this helper has ONE call site and fires once
# per spawn inside a short-lived install process.
#
# The soft no-op contract is UNCHANGED: registration is observability and
# must never gate the spawn, so every leave-alone case still swallows the
# failure at debug level and returns without raising.

_STALE_ENV_TOKEN_V0291 = "stale-env-token-v0291-not-a-real-secret"
_FRESH_DISK_TOKEN_V0291 = "fresh-disk-token-v0291-not-a-real-secret"


def _stale_token_hub(expected: str, seen: list):
    """urlopen stub: HTTPError 401 for any bearer but ``expected``."""
    import urllib.error

    def _fake_urlopen(req, timeout=None):
        bearer = (req.get_header("Authorization") or "").replace("Bearer ", "", 1)
        seen.append(bearer)
        if bearer != expected:
            raise urllib.error.HTTPError(
                url=req.full_url, code=401, msg="Unauthorized", hdrs=None, fp=None
            )

        class _R:
            status = 200
        return _R()

    return _fake_urlopen


def _seed_stale_pin(monkeypatch, tmp_path):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    (tmp_path / "hub.port").write_text("7700", encoding="utf-8")
    (tmp_path / "hub.token").write_text(_FRESH_DISK_TOKEN_V0291, encoding="utf-8")
    monkeypatch.setenv("VCT_HUB_TOKEN", _STALE_ENV_TOKEN_V0291)
    monkeypatch.delenv("VCT_HUB_TOKEN_STRICT", raising=False)


def test_hub_registration_retries_once_with_the_on_disk_token(
    monkeypatch, tmp_path, caplog
):
    """RED-PROOF: pre-v0.2.91 the 401 fell into the soft no-op and the
    build row never registered — the GUI showed no running walk."""
    import logging
    caplog.set_level(logging.WARNING, logger="vco_lib.codegraph_resync")
    _seed_stale_pin(monkeypatch, tmp_path)
    seen: list = []
    monkeypatch.setattr(
        cr, "open_url",
        _stale_token_hub(_FRESH_DISK_TOKEN_V0291, seen),
    )

    cr._register_spawn_with_hub("MyProj", 4321, repo_root=str(tmp_path))

    assert seen == [_STALE_ENV_TOKEN_V0291, _FRESH_DISK_TOKEN_V0291]
    assert any(cr.STALE_ENV_TOKEN_MESSAGE in r.message for r in caplog.records)


def test_hub_registration_strict_pin_keeps_the_soft_no_op(monkeypatch, tmp_path):
    """LEAVE-ALONE: the guard keeps the pin authoritative — one request,
    no raise, no override line."""
    _seed_stale_pin(monkeypatch, tmp_path)
    monkeypatch.setenv("VCT_HUB_TOKEN_STRICT", "1")
    seen: list = []
    monkeypatch.setattr(
        cr, "open_url",
        _stale_token_hub(_FRESH_DISK_TOKEN_V0291, seen),
    )

    cr._register_spawn_with_hub("MyProj", 4321, repo_root=str(tmp_path))  # no raise

    assert seen == [_STALE_ENV_TOKEN_V0291]


def test_hub_registration_retry_also_refused_stays_soft(monkeypatch, tmp_path):
    """LEAVE-ALONE: both tokens refused → still a soft no-op, never a raise."""
    _seed_stale_pin(monkeypatch, tmp_path)
    seen: list = []
    monkeypatch.setattr(
        cr, "open_url",
        _stale_token_hub("a-third-token-nobody-has", seen),
    )

    cr._register_spawn_with_hub("MyProj", 4321, repo_root=str(tmp_path))  # no raise

    assert seen == [_STALE_ENV_TOKEN_V0291, _FRESH_DISK_TOKEN_V0291]


def test_hub_registration_identical_tokens_make_one_request(monkeypatch, tmp_path):
    """LEAVE-ALONE: the pin is not stale — the happy path is untouched."""
    _seed_stale_pin(monkeypatch, tmp_path)
    monkeypatch.setenv("VCT_HUB_TOKEN", _FRESH_DISK_TOKEN_V0291)
    seen: list = []
    monkeypatch.setattr(
        cr, "open_url",
        _stale_token_hub(_FRESH_DISK_TOKEN_V0291, seen),
    )

    cr._register_spawn_with_hub("MyProj", 4321, repo_root=str(tmp_path))

    assert seen == [_FRESH_DISK_TOKEN_V0291]


def test_hub_registration_non_credential_error_is_not_retried(monkeypatch, tmp_path):
    """LEAVE-ALONE: a 500 is not a credential problem — one request, and
    the historical soft no-op."""
    import urllib.error

    _seed_stale_pin(monkeypatch, tmp_path)
    seen: list = []

    def _fake_urlopen(req, timeout=None):
        seen.append((req.get_header("Authorization") or ""))
        raise urllib.error.HTTPError(
            url=req.full_url, code=500, msg="Server Error", hdrs=None, fp=None
        )

    monkeypatch.setattr(cr, "open_url", _fake_urlopen)
    cr._register_spawn_with_hub("MyProj", 4321, repo_root=str(tmp_path))  # no raise

    assert len(seen) == 1
