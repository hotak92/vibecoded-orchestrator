"""The owed-work queue status names the job in progress (launcher audit #14).

Before: ``status`` said how many projects were queued and whether the worker
ran — "the background worker is running them one at a time", with no word on
which one or how far it was. Now the worker records the job it is running and
``status`` returns it with two progress lines: the code-graph walk's real file
counter when that is what runs, else the last line of the job's log.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from vco_lib import codegraph_walk_progress as wp
from vco_lib import deferral_retry as dr
from vco_lib import owed_work
from tests.test_v02107_owed_work_queue import (  # noqa: F401 — `state` is a fixture
    KG_CID, _clear, _owe, _project, _worker_deps, state,
)


def test_last_log_line_is_the_jobs_own_last_words(tmp_path) -> None:
    log = tmp_path / "job.log"
    assert owed_work.last_log_line(log) is None  # no file
    assert owed_work.last_log_line(None) is None
    log.write_text("# owed work for /p (key p-1), worker pid 9\n", encoding="utf-8")
    assert owed_work.last_log_line(log) is None  # only the header
    log.write_text(
        "# owed work for /p (key p-1), worker pid 9\n"
        "Syncing node: Alpha (concept)\n"
        "Syncing node:   Beta   (concept)\n\n\n",
        encoding="utf-8")
    assert owed_work.last_log_line(log) == "Syncing node: Beta (concept)"
    # A carriage-return progress line counts as a line of its own.
    log.write_text("first\nembedding 1/9\rembedding 2/9\r", encoding="utf-8")
    assert owed_work.last_log_line(log) == "embedding 2/9"
    log.write_text("x" * 5000 + "\n", encoding="utf-8")
    assert len(owed_work.last_log_line(log)) == owed_work.PROGRESS_LINE_MAX_CHARS


def test_only_the_end_of_a_large_log_is_read(tmp_path) -> None:
    log = tmp_path / "job.log"
    log.write_text("early line\n" * 100_000 + "the last line\n", encoding="utf-8")
    assert owed_work.last_log_line(log) == "the last line"


def test_the_worker_marks_its_job_while_it_runs_and_clears_it_after(state, tmp_path, monkeypatch):
    folder = _project(tmp_path, "p")
    _owe(folder, KG_CID)
    owed_work.enqueue(folder)
    seen = {}

    def dispatch(f, **kw):
        # The worker is this process: it holds the lock for the whole run.
        monkeypatch.setattr(owed_work, "worker_running", lambda: True)
        seen["marker"] = json.loads(owed_work.running_path().read_text(encoding="utf-8"))
        seen["status"] = owed_work.status()
        _clear(f, KG_CID)
        return [dr.RetryResult(KG_CID, dr.RETRIED, "")]

    owed_work.run_worker(_worker_deps(state, dispatch=dispatch))

    assert seen["marker"]["folder"] == str(folder)
    assert seen["marker"]["started_at"] == 10_000.0
    job = seen["status"]["running"]
    assert job["folder"] == str(folder) and job["key"] == owed_work.project_key(folder)
    assert job["line1"] == "working"
    assert "total" not in job, "no counter is invented for a job that has none"
    # The running project is still listed in the queue, in worker order.
    assert [p["folder"] for p in seen["status"]["projects"]] == [str(folder)]
    # After the job: no marker, nothing running.
    assert not owed_work.running_path().exists()
    monkeypatch.setattr(owed_work, "worker_running", lambda: False)
    assert owed_work.status()["running"] is None


def test_the_marker_is_cleared_when_the_job_raises(state, tmp_path):
    folder = _project(tmp_path, "p")
    _owe(folder, KG_CID)
    owed_work.enqueue(folder)
    calls = []

    def dispatch(f, **kw):
        calls.append(f)
        if len(calls) == 1:
            raise RuntimeError("handler crashed")
        _clear(f, KG_CID)
        return [dr.RetryResult(KG_CID, dr.RETRIED, "")]

    owed_work.run_worker(_worker_deps(state, dispatch=dispatch))
    assert len(calls) == 2
    assert not owed_work.running_path().exists()


def test_a_marker_left_by_a_dead_worker_is_not_a_running_job(state, tmp_path, monkeypatch):
    folder = _project(tmp_path, "p")
    owed_work._write_running({"key": "p-1", "folder": str(folder), "pid": 1, "started_at": 5.0})
    monkeypatch.setattr(owed_work, "worker_running", lambda: False)
    assert owed_work.running_job() is None
    assert owed_work.status()["running"] is None
    monkeypatch.setattr(owed_work, "worker_running", lambda: True)
    assert owed_work.running_job()["folder"] == str(folder)


def test_a_code_graph_walk_shows_its_real_file_counter(state, tmp_path, monkeypatch):
    folder = _project(tmp_path, "p")
    log = tmp_path / "job.log"
    log.write_text("# header\n[resync-driver] running: python analyze\n", encoding="utf-8")
    owed_work._write_running({"key": "p-1", "folder": str(folder), "pid": 1,
                              "started_at": 5.0, "log": str(log)})
    monkeypatch.setattr(owed_work, "worker_running", lambda: True)

    # No walk-progress file: line 2 is the log's last line, and no counter.
    job = owed_work.running_job()
    assert job["line2"] == "[resync-driver] running: python analyze"
    assert "total" not in job and "done" not in job

    wp.write_progress(wp.progress_path(folder),
                      wp.progress_payload(410, 3310, message="Analyzing src/app/page.tsx"))
    job = owed_work.running_job()
    assert job["line1"] == "code graph: 410 / 3,310 files"
    assert job["line2"] == "Analyzing src/app/page.tsx"
    assert (job["done"], job["total"]) == (410, 3310)
    assert job["log"] == str(log) and job["started_at"] == 5.0


def test_a_stale_walk_progress_file_is_not_shown_as_live(state, tmp_path, monkeypatch):
    folder = _project(tmp_path, "p")
    owed_work._write_running({"key": "p-1", "folder": str(folder), "pid": 1, "started_at": 5.0})
    monkeypatch.setattr(owed_work, "worker_running", lambda: True)
    wp.write_progress(wp.progress_path(folder), wp.progress_payload(1, 9, now=1.0))  # 1970
    job = owed_work.running_job()
    assert job["line1"] == "working" and "total" not in job


def test_status_always_carries_the_running_key(state):
    st = owed_work.status()
    assert st["ok"] is True and st["running"] is None and st["projects"] == []


def test_the_job_log_path_is_added_to_the_marker(state, tmp_path, monkeypatch):
    folder = _project(tmp_path, "p")
    entry = owed_work.QueueEntry(folder=str(folder), key=owed_work.project_key(folder),
                                 enqueued_at=1.0)
    with owed_work._running_marker(entry):
        owed_work._note_running_log(entry, Path(tmp_path / "x.log"))
        doc = json.loads(owed_work.running_path().read_text(encoding="utf-8"))
        assert doc["log"] == str(tmp_path / "x.log")
        # Another job's log never lands on this marker.
        other = owed_work.QueueEntry(folder="/other", key="other-1", enqueued_at=1.0)
        owed_work._note_running_log(other, Path(tmp_path / "y.log"))
        assert json.loads(owed_work.running_path().read_text(encoding="utf-8"))["log"] == str(
            tmp_path / "x.log")
    assert not owed_work.running_path().exists()


@pytest.mark.parametrize("doc", ["not json", "[1]", "{}", '{"key": "k"}'])
def test_an_unreadable_marker_is_no_running_job(state, monkeypatch, doc):
    owed_work.running_path().parent.mkdir(parents=True, exist_ok=True)
    owed_work.running_path().write_text(doc, encoding="utf-8")
    monkeypatch.setattr(owed_work, "worker_running", lambda: True)
    assert owed_work.running_job() is None
