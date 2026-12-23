"""v0.2.113 (A-043): VCO prunes its own old logs, ledgers, temp files and
wait-guard state (:mod:`vco_lib.log_sweep`)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from vco_lib import child_process, embedding_fidelity, log_sweep, scratch_dir, wait_guard

REPO = Path(__file__).resolve().parents[1]
DAY = 86400.0


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(log_sweep.TTL_ENV, raising=False)
    state, root, project = tmp_path / "vct", tmp_path / "root", tmp_path / "proj"
    for d in (state / "logs" / "weaviate_mcp", state / "metrics", state / "wait_guard",
              root / "state" / "logs", project / ".claude" / "logs"):
        d.mkdir(parents=True)
    monkeypatch.setenv("VCT_STATE_DIR", str(state))
    return state, root, project


def _old(path: Path, days: float = 20, text: str = "x\n") -> Path:
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - days * DAY
    os.utime(path, (stamp, stamp))
    return path


def _sweep(box, **kw) -> log_sweep.LogSweepResult:
    state, root, project = box
    return log_sweep.session_sweep(project, vct_root=state, root=root, **kw)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], env=child_env())
    proc.wait()
    return proc.pid


def test_old_vco_logs_go_and_everything_else_stays(box) -> None:
    state, root, _ = box
    logs, pid = state / "logs", _dead_pid()
    gone = [
        _old(logs / "kg-sync-20260901T010203Z.log"),
        _old(logs / "kg-sync-20260901T010203-123456Z.log"),
        _old(logs / "shared-kg-seed-20260901T010203-123456Z.log"),
        _old(logs / "deferral-retry-20260827-002543.log"),
        _old(logs / "resync-My.Proj-20260908-030758.log"),
        _old(logs / f"resync-My_Proj-20260908-030758-000000123-{pid}.log"),
        _old(logs / f"owed-work-worker-20260908-030758-{pid}.log"),
        _old(logs / f"owed-work-proj-ab12cd34-{pid}-20260908-030758.log"),
        _old(logs / "weaviate_mcp" / "2026-09-01_tool_usage.jsonl"),
        _old(root / "state" / "logs" / "hardware-reconfig-20260901T010203Z.log"),
    ]
    kept = [
        _old(logs / "kg-sync-20261220T010203Z.log", days=13),
        _old(logs / "kg-sync-manual-mine-20260909-013800.log"),
        _old(logs / "repro-20260921T123911-916101Z.log"),
        _old(logs / "launcher.2026-09-01.log"),
        _old(logs / "notes.log"),
    ]
    result = _sweep(box)
    assert result.removed == len(gone) and not result.errors
    assert not [p for p in gone if p.exists()]
    assert all(p.exists() for p in kept)


def test_an_open_a_live_and_a_recorded_log_stay(box) -> None:
    state, _, project = box
    logs = state / "logs"
    held = _old(logs / "deferral-retry-20260827-000001.log")
    live = _old(logs / f"resync-p-20260908-030758-000000123-{os.getpid()}.log")
    named = _old(logs / "deferral-retry-20260827-000002.log")
    ledger = project / ".claude" / "context" / "UPDATE_DEFERRED.md"
    ledger.parent.mkdir()
    ledger.write_text(f"see `{named}`.\n", encoding="utf-8")
    with open(held, "ab"):
        _sweep(box)
        assert held.exists() and live.exists() and named.exists()


def test_a_log_another_registered_project_names_stays(box, tmp_path) -> None:
    state, _, _ = box
    other = tmp_path / "other project"
    ledger = other / ".claude" / "context" / "UPDATE_DEFERRED.md"
    ledger.parent.mkdir(parents=True)
    named = _old(state / "logs" / "deferral-retry-20260827-000002.log")
    unnamed = _old(state / "logs" / "deferral-retry-20260827-000003.log")
    ledger.write_text(f"see `{named.name}`.\n", encoding="utf-8")
    db = sqlite3.connect(state / "launcher.db")
    db.execute("CREATE TABLE projects (id TEXT, name TEXT, slug TEXT, folder_path TEXT)")
    db.execute("INSERT INTO projects VALUES ('1', 'o', 'o', ?)", (str(other),))
    db.commit()
    db.close()
    _sweep(box)
    assert named.exists() and not unnamed.exists()


def test_when_the_projects_cannot_be_listed_no_log_is_deleted(box) -> None:
    (box[0] / "launcher.db").write_bytes(b"not a database")
    log = _old(box[0] / "logs" / "deferral-retry-20260827-000001.log")
    result = _sweep(box)
    assert log.exists() and result.errors


def test_when_open_files_cannot_be_listed_no_log_is_deleted(box, monkeypatch) -> None:
    log = _old(box[0] / "logs" / "deferral-retry-20260827-000001.log")
    monkeypatch.setattr(log_sweep, "open_files_under", lambda _d: None)
    result = _sweep(box)
    assert log.exists() and result.removed == 0 and result.errors


def test_the_knob_keeps_logs_and_is_read_from_the_orchestrator_env(box, monkeypatch) -> None:
    state, root, _ = box
    log = _old(state / "logs" / "deferral-retry-20260827-000001.log")
    env = root / ".claude" / "env"
    env.parent.mkdir()
    env.write_text("VCO_LOG_TTL_HOURS=0\n", encoding="utf-8")
    _sweep(box)
    assert log.exists()
    monkeypatch.setenv(log_sweep.TTL_ENV, "24")  # the environment wins
    (state / "state" / "log-sweep.claim").unlink()
    _sweep(box)
    assert not log.exists()


def test_only_one_session_does_the_machine_part_and_a_partial_run_continues(
    box, monkeypatch,
) -> None:
    state = box[0]
    _old(state / "logs" / "deferral-retry-20260827-000001.log")
    assert _sweep(box).removed == 1
    _old(state / "logs" / "deferral-retry-20260827-000002.log")
    second = _sweep(box)
    assert not second.machine and second.removed == 0
    (state / "state" / "log-sweep.claim").unlink()
    real = log_sweep.prune_run_logs
    monkeypatch.setattr(log_sweep, "prune_run_logs",
                        lambda *a, **kw: real(*a, **dict(kw, budget_s=-1.0)))
    assert _sweep(box).partial
    monkeypatch.undo()
    monkeypatch.setenv("VCT_STATE_DIR", str(state))
    assert _sweep(box).removed == 1  # the claim was given back


def test_ledgers_are_trimmed_in_all_three_places(box) -> None:
    state, root, project = box
    line = "y" * 1023 + "\n"
    big = {
        state / "metrics" / "query_enrichment.jsonl": 21_000,
        root / "state" / "logs" / "install.jsonl": 21_000,
        project / ".claude" / "logs" / "worktree-guard.jsonl": 5_100,
    }
    for path, count in big.items():
        path.write_text(line * count + "last\n", encoding="utf-8")
    _sweep(box)
    for path, count in big.items():
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) < count and lines[-1] == "last", path


def test_a_log_a_process_holds_open_is_trimmed_in_place(box) -> None:
    log = box[0] / "logs" / "model-gateway.log"
    log.write_text(("z" * 1023 + "\n") * 51_000, encoding="utf-8")
    with open(log, "a", encoding="utf-8") as daemon:
        _sweep(box)
        daemon.write("after\n")
    assert log.stat().st_size < 51_000 * 1024
    assert log.read_text(encoding="utf-8").endswith("after\n")


def test_wait_guard_state_of_idle_chats_goes(tmp_path: Path) -> None:
    idle = [_old(tmp_path / n, days=3) for n in ("wait_a__main.json", "wait_a__main.json.lock",
                                                "wait_c__main.json.lock")]
    live_lock = _old(tmp_path / "wait_b__main.json.lock", days=9)
    live = _old(tmp_path / "wait_b__main.json", days=0)
    other = _old(tmp_path / "notes.json", days=9)
    assert wait_guard.sweep_state(tmp_path) == len(idle)
    assert live.exists() and live_lock.exists() and other.exists()
    assert not any(p.exists() for p in idle)


def test_day_old_orphan_temps_go(box) -> None:
    """Without POSIX ownership (Windows) a bare ``*.tmp`` cannot be proven
    VCO's and stays; the next write to its target sweeps it."""
    old = [_old(box[0] / "metrics" / ".kg_update_tokens.1241had7", days=2)]
    generic = _old(box[0] / "rl_project_identity_cache.json.9mx2m1ox.tmp", days=2)
    if hasattr(os, "getuid"):
        old.append(generic)
    young = _old(box[0] / "rl_project_identity_cache.json._d3_ip2g.tmp", days=0.5)
    for p in (*old, generic, young):
        p.chmod(0o600)
    assert _sweep(box).temps == len(old)
    assert young.exists() and not any(p.exists() for p in old)


def test_the_shapes_match_what_the_writers_really_write(box) -> None:
    """A writer that changes its file name must change the table too."""
    from vco_lib import codegraph_resync, owed_work

    logs = box[0] / "logs"

    def matched(name: str) -> bool:
        return any(s.fullmatch(name) for rel, s in log_sweep.RUN_LOGS if rel == ("logs",))

    path = codegraph_resync._resync_log_path("My Proj")
    assert path is not None and matched(path.name)
    for stem in ("kg-sync", "shared-kg-seed"):
        opened = child_process._open_log(stem, ["x"], None)
        assert opened is not None
        opened[0].close()
        assert matched(opened[1].name), opened[1].name
    entry = owed_work.QueueEntry(key="proj-ab12cd34", folder=str(box[2]), enqueued_at=0.0)
    with owed_work._job_log(entry):
        pass
    (job,) = logs.glob("owed-work-proj-*.log")
    assert matched(job.name)
    sync = (REPO / "templates/scripts/sync_knowledge_graph.py").read_text(encoding="utf-8")
    assert 'f"kg-sync-{ts}.log"' in sync and '"%Y%m%dT%H%M%SZ"' in sync


def test_trimming_a_ledger_neither_repeats_nor_hides_a_notice(tmp_path: Path) -> None:
    """The embedding-fidelity reader keeps a byte offset; after a trim it must
    show the new row only."""
    ledger, marker = tmp_path / "embedding_failures.jsonl", tmp_path / "seen.json"

    def row(ts: str) -> str:
        return json.dumps({"kind": "shrink_summary", "timestamp": ts}) + "\n"

    old = "2026-01-01T00:00:00+00:00"
    ledger.write_text(row(old) * 50, encoding="utf-8")
    rows, offset = embedding_fidelity._new_summary_rows(ledger, marker)
    assert len(rows) == 50
    embedding_fidelity._write_marker(marker, offset)
    new = "2099-01-01T00:00:00+00:00"
    ledger.write_text(row(old) * 5 + row(new), encoding="utf-8")
    rows, offset = embedding_fidelity._new_summary_rows(ledger, marker)
    assert [r["timestamp"] for r in rows] == [new]
    assert offset == ledger.stat().st_size


@pytest.mark.parametrize("ext", ["sh", "ps1"])
def test_the_kg_failure_notice_survives_a_trim(tmp_path: Path, ext: str) -> None:
    hook = (REPO / f"templates/hooks/session-start-retrieval-health.{ext}").read_text("utf-8")
    start = hook.index("import json\nimport os\nimport time\n")
    end = hook.index("KGFAILEOF\n" if ext == "sh" else "\n'@", start)
    ledger, marker = tmp_path / "kg_sync_failures.jsonl", tmp_path / "seen"
    marker.write_text("99999", encoding="utf-8")
    ledger.write_text("".join(json.dumps({
        "ts": ts, "kind": "kg_sync_failed", "channel": "kg", "exit": 1}) + "\n"
        for ts in ("2026-01-01T00:00:00Z", "2099-01-01T00:00:00Z")), encoding="utf-8")
    out = subprocess.run([sys.executable, "-c", hook[start:end]], capture_output=True, text=True,
                         encoding="utf-8", timeout=60, check=True,
                         env=child_env(KG_FAIL_JSONL=str(ledger), KG_FAIL_ROOT="",
                                       KG_FAIL_MARKER=str(marker))).stdout
    assert "FAILED 1 time(s)" in out


def test_the_session_hook_command_runs_the_log_sweep(box) -> None:
    """The CLI line both hook siblings spawn prunes logs."""
    log = _old(box[0] / "logs" / "deferral-retry-20260827-000001.log")
    assert scratch_dir.main(["sweep", "--project", str(box[2]), "--logs"]) == 0
    assert not log.exists()
    for ext, needle in (("sh", "--ensure-precreated --logs"),
                        ("ps1", "'--ensure-precreated', '--logs'")):
        hook = (REPO / f"templates/hooks/session-start-kg-loader.{ext}").read_text("utf-8-sig")
        assert needle in hook
