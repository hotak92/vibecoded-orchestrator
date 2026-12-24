# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The detached code-graph walk registers and reports under ONE identity.

Field failure (Windows, v0.2.113, after an orchestrator update + "Update
all"): every project's ``code_graph_builds`` row stayed ``status='running'``
for good although each walk had finished, and the hub logged, once per
project, "codegraph terminal report ... (pid B) matched no running row".

Root cause: the row was registered by the SPAWNER with ``Popen(...).pid``
(pid A) while the driver posted its progress and terminal reports with its
own ``os.getpid()`` (pid B). The hub finalizes only the running row carrying
exactly the reported pid, so every report missed. On POSIX A == B. On
Windows the interpreter VCO spawns is a venv's ``Scripts\\python.exe``: a
redirector that starts the base interpreter as a CHILD process and waits for
it, so A is the redirector and B is the real driver.

The fix: the driver registers ITSELF, after taking its per-project claim, so
registration, progress and the terminal report all carry the same
``os.getpid()``. The hub's exact-pid guard (a stale report never closes a
newer walk) is unchanged.

These tests drive the spawn and the driver against a fake hub that applies
the hub's own matching rules (``Db::register_running_code_graph_build``,
``Db::record_detached_code_graph_build_progress``,
``Db::finalize_detached_code_graph_build``), with a spawn pid that differs
from the driver pid the way the Windows redirector makes it differ.
"""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import codegraph_resync as cr  # noqa: E402

#: The pid ``Popen`` hands the spawner — the venv redirector's on Windows.
#: Deliberately NOT this process's pid (the in-process driver's identity).
_REDIRECTOR_PID = os.getpid() + 7919


class _FakeHub:
    """One ``code_graph_builds`` row per project, judged by the hub's rules.

    * registration (base route): refused while a running row's pid is alive
      (the redirector waits for the driver, so it is alive throughout);
    * progress / terminal: applied ONLY to the running row whose pid equals
      the reported pid — anything else changes nothing.
    """

    def __init__(self, alive_pids: set):
        self.rows: dict = {}
        self.calls: list = []
        self._alive = alive_pids

    def urlopen(self, req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        url = req.full_url
        project = url.split("/projects/", 1)[1].split("/", 1)[0]
        suffix = url.split("/codegraph-builds", 1)[1]
        self.calls.append((suffix, body))
        row = self.rows.get(project)
        if suffix == "":
            if row and row["status"] == "running" and row["pid"] in self._alive:
                return types.SimpleNamespace(status=200)  # registered: false
            self.rows[project] = {"status": "running", "pid": body["pid"],
                                  "progress": None}
        elif suffix == "/progress":
            if row and row["status"] == "running" and row["pid"] == body["pid"]:
                row["progress"] = (body["files_seen"], body["files_total"])
        elif suffix == "/terminal":
            if row and row["status"] == "running" and row["pid"] == body["pid"]:
                row["status"] = body["status"]
        return types.SimpleNamespace(status=200)


def _seed_hub_env(monkeypatch, tmp_path: Path) -> None:
    """Wire helper pointed at a stubbable hub (the suite's unroutable port)."""
    state = tmp_path / "vct-state"
    state.mkdir()
    monkeypatch.setenv("VCT_STATE_DIR", str(state))
    (state / "hub.port").write_text("9", encoding="utf-8")
    (state / "hub.token").write_text("tok-not-a-real-secret", encoding="utf-8")
    monkeypatch.delenv("VCT_HUB_TOKEN", raising=False)
    monkeypatch.delenv("VCT_HUB_PORT", raising=False)


def _stub_analyzer_tree(root: Path) -> Path:
    scripts = root / ".claude" / "scripts"
    scripts.mkdir(parents=True)
    analyzer = scripts / "analyze_code_graph.py"
    analyzer.write_text("# stub\n", encoding="utf-8")
    return analyzer


def _quiet_driver_probes(monkeypatch) -> None:
    """Silence the driver's ledger/backend probes: these tests are about the
    build row's identity, not about what the walk converges."""
    from tests.common.revision_heal_fakes import heal_always_runs

    heal_always_runs(monkeypatch, cr)
    monkeypatch.setattr(cr, "identity_sweep_if_stale", lambda *a, **k: None)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: {"P": 0})
    monkeypatch.setattr(cr, "code_backend_down_waiting",
                        lambda *a, **k: (None, False))


def _spawn(monkeypatch, repo: Path) -> None:
    """The update's spawn, with ``Popen`` answering the redirector's pid."""
    monkeypatch.setattr(cr, "code_embed_service_healthy", lambda *a, **k: True)
    monkeypatch.setattr(cr, "count_stale_rows", lambda *a, **k: None)
    monkeypatch.setattr(
        cr.subprocess, "Popen",
        lambda *a, **k: types.SimpleNamespace(pid=_REDIRECTOR_PID),
    )
    result = cr.spawn_background_resync(repo, "MyProj", python_exe=sys.executable)
    assert result.status == "launched", result.message


def _drive(monkeypatch, repo: Path, analyzer: Path, *, analyzer_rc: int = 0) -> int:
    """The detached driver's run, in this process (its ``os.getpid()``)."""
    _quiet_driver_probes(monkeypatch)
    monkeypatch.setattr(
        cr.subprocess, "run",
        lambda argv, **kw: types.SimpleNamespace(returncode=analyzer_rc),
    )
    return cr.run_resync_and_verify("MyProj", repo, analyzer)


def test_a_finished_walk_closes_its_own_row_when_the_spawn_pid_differs(
        monkeypatch, tmp_path):
    """RED-PROOF of the field failure: spawn pid != driver pid (the Windows
    venv redirector). Before the fix the row kept the redirector's pid, the
    terminal report carried the driver's, and the row stayed 'running'."""
    _seed_hub_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    analyzer = _stub_analyzer_tree(repo)
    hub = _FakeHub(alive_pids={_REDIRECTOR_PID, os.getpid()})
    monkeypatch.setattr(cr, "open_url", hub.urlopen)

    _spawn(monkeypatch, repo)
    assert _drive(monkeypatch, repo, analyzer) == 0

    row = hub.rows["MyProj"]
    assert row["status"] == "success", (
        f"the walk's terminal report must close the row it registered: {row}"
    )
    assert row["pid"] == os.getpid(), "the row carries the DRIVER's own pid"


def test_a_failed_walk_is_recorded_as_failed_not_left_running(monkeypatch, tmp_path):
    """Same identity for the failure arm: an analyzer exit != 0 finalizes the
    row as 'failed' — it does not wait for the next launcher start's pid sweep."""
    _seed_hub_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    analyzer = _stub_analyzer_tree(repo)
    hub = _FakeHub(alive_pids={_REDIRECTOR_PID, os.getpid()})
    monkeypatch.setattr(cr, "open_url", hub.urlopen)

    _spawn(monkeypatch, repo)
    _drive(monkeypatch, repo, analyzer, analyzer_rc=3)

    assert hub.rows["MyProj"]["status"] == "failed"


def test_the_spawner_never_registers_the_popen_pid(monkeypatch, tmp_path):
    """The spawn posts nothing: the pid ``Popen`` returns is not the driver's
    on Windows, so a row keyed on it could never be closed by the driver."""
    _seed_hub_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _stub_analyzer_tree(repo)
    hub = _FakeHub(alive_pids={_REDIRECTOR_PID})
    monkeypatch.setattr(cr, "open_url", hub.urlopen)

    _spawn(monkeypatch, repo)

    assert hub.calls == []
    assert "MyProj" not in hub.rows


def test_every_driver_post_carries_the_pid_it_registered(monkeypatch, tmp_path):
    """Registration, progress and terminal report: one pid, the driver's."""
    _seed_hub_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    analyzer = _stub_analyzer_tree(repo)
    hub = _FakeHub(alive_pids={os.getpid()})
    monkeypatch.setattr(cr, "open_url", hub.urlopen)

    _drive(monkeypatch, repo, analyzer)

    suffixes = [s for s, _ in hub.calls]
    assert suffixes[0] == "", "the driver registers before anything else"
    assert suffixes[-1] == "/terminal"
    assert {b["pid"] for _, b in hub.calls} == {os.getpid()}
    assert hub.calls[0][1]["repo_root"] == str(repo)


def test_a_live_twin_row_is_left_alone(monkeypatch, tmp_path):
    """The guard the fix keeps: a running row of ANOTHER live walk is never
    taken by this driver's registration nor closed by its terminal report."""
    _seed_hub_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    analyzer = _stub_analyzer_tree(repo)
    twin_pid = os.getpid() + 104729
    hub = _FakeHub(alive_pids={twin_pid, os.getpid()})
    hub.rows["MyProj"] = {"status": "running", "pid": twin_pid, "progress": None}
    monkeypatch.setattr(cr, "open_url", hub.urlopen)

    _drive(monkeypatch, repo, analyzer)

    assert hub.rows["MyProj"] == {"status": "running", "pid": twin_pid,
                                  "progress": None}


def test_a_driver_that_loses_the_project_claim_posts_nothing(monkeypatch, tmp_path):
    """A second driver for the same project (claim held) never registers, so
    it has no row to close and sends no report the hub would log as
    'matched no running row'."""
    _seed_hub_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    analyzer = _stub_analyzer_tree(repo)
    hub = _FakeHub(alive_pids={os.getpid()})
    monkeypatch.setattr(cr, "open_url", hub.urlopen)
    from vco_lib.atomic import LockTimeout

    class _HeldClaim:
        def __enter__(self):
            raise LockTimeout("held by a twin driver")

        def __exit__(self, *exc):
            return False

    import vco_lib.atomic as _atomic
    monkeypatch.setattr(_atomic, "exclusive_file_lock", lambda *a, **k: _HeldClaim())

    assert cr.run_resync_and_verify("MyProj", repo, analyzer) == 0
    assert hub.calls == []
