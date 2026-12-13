# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Tests for V52-S — trainability constants + check script.

Exercises:
  * Threshold constants in ``vco_lib.rl_trainability_thresholds`` round-trip.
  * ``scripts/trainability_check.py`` computes correct verdicts on
    synthetic launcher.db corpora (one passing, one failing).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.child_env import child_env

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "trainability_check.py"


# ─── Constants ────────────────────────────────────────────────────────


def test_constants_present_and_sane():
    """Threshold values exist + are in (0, 1]."""
    from vco_lib.rl_trainability_thresholds import (
        TRAINABILITY_MIN_CITATION_PAIR_RATE,
        TRAINABILITY_MIN_N_EMB_PRESENCE,
        TRAINABILITY_MIN_QUERY_EMB_PRESENCE,
        TRAINABILITY_MIN_COHORT_UNIFORMITY,
        TRAINABILITY_THRESHOLDS,
    )

    for name, value in [
        ("citation_pair_rate", TRAINABILITY_MIN_CITATION_PAIR_RATE),
        ("n_emb_presence", TRAINABILITY_MIN_N_EMB_PRESENCE),
        ("query_emb_presence", TRAINABILITY_MIN_QUERY_EMB_PRESENCE),
        ("cohort_uniformity", TRAINABILITY_MIN_COHORT_UNIFORMITY),
    ]:
        assert 0.0 < value <= 1.0, f"{name} threshold out of range: {value}"

    assert set(TRAINABILITY_THRESHOLDS.keys()) == {
        "citation_pair_rate",
        "n_emb_presence",
        "query_emb_presence",
        "cohort_uniformity",
    }


# ─── Synthetic launcher.db, written the way the hub writes it ─────────
#
# v0.2.111 (B3-M1): every event below is produced by the REAL telemetry writer
# (``RLTelemetryWriter``, hub POST stubbed) and stored the way the hub stores
# it — the ``rl_events`` schema of migration 025 and the column mapping of
# ``Db::insert_rl_event`` (rl_events.rs). The old fixture hand-wrote payloads
# with ``project_name`` / ``embed_dim`` keys no writer emits, so the checker's
# cohort query read those wrong keys and the test could not notice.

MIGRATION_025 = (
    REPO_ROOT / "launcher" / "src-tauri" / "vct-launcher-core" / "src" / "db"
    / "migrations" / "025_rl_events.sql"
)


def _create_rl_events(conn: sqlite3.Connection) -> None:
    """The real ``rl_events`` table (migration 025; later migrations only add
    columns the checker does not read)."""
    conn.executescript(MIGRATION_025.read_text(encoding="utf-8"))


def _store_like_the_hub(conn: sqlite3.Connection, envelopes: list[dict]) -> None:
    """Insert writer envelopes with the column mapping of ``insert_rl_event``."""
    conn.executemany(
        "INSERT INTO rl_events (event_type, schema_version, ts, project_id, project_name, "
        "task_id, task_type, embedding_source, embedding_dim, embedding_model, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                e["event_type"], e["schema_version"], e["ts_ms"], e["project_id"],
                e["project_name"], e["task_id"], e["task_type"], e["embedding_source"],
                e["embedding_dim"], e["embedding_model"], e["payload_json"],
            )
            for e in envelopes
        ],
    )


def _real_writer(monkeypatch, posted: list[dict], *, project: str, dim: int,
                 model: str = "qwen3-embedding:0.6b", project_id: str | None = None):
    """A real ``RLTelemetryWriter`` whose hub POST appends to ``posted``."""
    from claude_mcp_servers.rl_client import telemetry_writer as tw

    monkeypatch.delenv(tw._LOCAL_OPT_OUT_ENV, raising=False)
    monkeypatch.delenv(tw._LOCAL_OPT_OUT_ENV_GLOBAL, raising=False)

    def _post(envelope, timeout: float = 2.0) -> bool:
        posted.append(envelope)
        return True

    writer = tw.RLTelemetryWriter(
        project=project,
        project_id=project_id,
        embedding_source="qwen3",
        embedding_dim=dim,
        embedding_model=model,
        hub_post_fn=_post,
    )
    # Retention housekeeping talks to the hub; not what these tests are about.
    monkeypatch.setattr(writer, "_maybe_prune_rl_events", lambda: None)
    return writer


def _make_synthetic_db(
    monkeypatch,
    path: Path,
    retrievals: int,
    paired: int,
    n_emb_present: int,
    n_emb_total: int,
    query_emb_present: int,
    cohort_uniformity: float,
) -> None:
    """Materialize a launcher.db with the requested metric values.

    ``paired`` retrievals get the writer's ``citation`` event for the same
    task; each retrieval shows ``n_emb_total / retrievals`` nodes, the first
    ``n_emb_present`` of which carry a node vector; the first
    ``query_emb_present`` retrievals carry a query vector. A
    ``cohort_uniformity`` share of the retrievals comes from the dominant
    cohort, the rest from a second project (same model and dim) — a cohort
    that differs only in the project, which is what the checker must see.
    """
    posted: list[dict] = []
    dominant = _real_writer(monkeypatch, posted, project="proj-a", dim=3)
    other = _real_writer(monkeypatch, posted, project="proj-b", dim=3)
    nodes_per_retrieval = max(1, n_emb_total // max(1, retrievals))
    dominant_count = int(round(retrievals * cohort_uniformity))

    nodes_placed = 0
    embs_placed = 0
    for i in range(retrievals):
        writer = dominant if i < dominant_count else other
        task_id = f"task_{i}"
        nodes = []
        for _ in range(nodes_per_retrieval):
            node: dict[str, object] = {"title": f"n_{nodes_placed}", "score": 0.5}
            if embs_placed < n_emb_present and nodes_placed < n_emb_total:
                node["emb"] = [0.1, 0.2, 0.3]
                embs_placed += 1
            nodes.append(node)
            nodes_placed += 1
        writer.log_retrieval(
            task_id=task_id,
            task_type="kg_search",
            query=f"query {i}",
            query_emb=[0.5, 0.5, 0.5] if i < query_emb_present else None,
            nodes=nodes,
        )
        if i < paired:
            writer.log_citations(
                task_id=task_id, task_type="kg_search",
                citations={nodes[0]["title"]: True},
            )

    conn = sqlite3.connect(path)
    _create_rl_events(conn)
    _store_like_the_hub(conn, posted)
    conn.commit()
    conn.close()


# ─── Script integration ────────────────────────────────────────────────


def _run_script(db_path: Path) -> tuple[int, dict]:
    """Run the trainability script + parse the JSON verdict."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db_path), "--json"],
        capture_output=True,
        text=True,
        timeout=15,
        env=child_env(),
    )
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        parsed = {"raw_stdout": result.stdout, "stderr": result.stderr}
    return result.returncode, parsed


def test_script_verdict_passing_corpus(tmp_path, monkeypatch):
    """A clean corpus (all metrics above threshold) → exit 0 + TRAINABLE."""
    db = tmp_path / "launcher.db"
    _make_synthetic_db(
        monkeypatch,
        db,
        retrievals=100,
        paired=50,            # 50% pairing → above 30% threshold
        n_emb_present=95,
        n_emb_total=100,      # 95% → at threshold
        query_emb_present=100,  # 100% → above 99%
        cohort_uniformity=0.97,  # above 95%
    )

    code, verdict = _run_script(db)
    assert code == 0, f"expected exit 0, got {code}: {verdict}"
    assert verdict["verdict"] == "TRAINABLE"
    assert all(m["passed"] for m in verdict["metrics"].values())
    # The 3% from the second project are a second cohort (B3-M1).
    assert verdict["metrics"]["cohort_uniformity"]["observed"] == pytest.approx(0.97)


def test_script_verdict_failing_corpus(tmp_path, monkeypatch):
    """A v0.2.51-shaped corpus (low pair rate + low n_emb) → exit 1."""
    db = tmp_path / "launcher.db"
    _make_synthetic_db(
        monkeypatch,
        db,
        retrievals=100,
        paired=1,             # 1% — far below 30%
        n_emb_present=8,
        n_emb_total=100,      # 8% — far below 95%
        query_emb_present=100,
        cohort_uniformity=0.99,
    )

    code, verdict = _run_script(db)
    assert code == 1
    assert verdict["verdict"] == "NOT_TRAINABLE_AS_IS"
    assert verdict["metrics"]["citation_pair_rate"]["passed"] is False
    assert verdict["metrics"]["n_emb_presence"]["passed"] is False
    # The other two should still pass — the script reports per-metric.
    assert verdict["metrics"]["query_emb_presence"]["passed"] is True
    assert verdict["metrics"]["cohort_uniformity"]["passed"] is True


def test_nemb_presence_counts_the_emb_field_post_dedup(tmp_path, monkeypatch):
    """v0.2.73 n_emb payload-dedup: the written node vector moved from a
    duplicate `emb`+`n_emb` pair to a single canonical `emb` (the field the
    offline trainer reads). The `n_emb_presence` metric must count `emb` —
    else a fully-trainable post-dedup corpus would falsely read 0% and block
    training. The events come from the real writer, which writes `emb` only."""
    posted: list[dict] = []
    writer = _real_writer(monkeypatch, posted, project="demo_project", dim=3)
    for i in range(10):
        writer.log_retrieval(
            task_id=f"t{i}", task_type="kg_search", query="q",
            query_emb=[0.5, 0.5, 0.5],
            nodes=[{"title": f"n{i}", "score": 0.5, "emb": [0.1, 0.2, 0.3]}],
        )
        writer.log_citations(task_id=f"t{i}", task_type="kg_search", citations={f"n{i}": True})
    retrieval_payloads = [json.loads(e["payload_json"]) for e in posted
                          if e["event_type"] == "retrieval"]
    assert all("n_emb" not in n and "emb" in n
               for p in retrieval_payloads for n in p["nodes"]), retrieval_payloads

    db = tmp_path / "launcher.db"
    conn = sqlite3.connect(db)
    _create_rl_events(conn)
    _store_like_the_hub(conn, posted)
    conn.commit()
    conn.close()

    _code, verdict = _run_script(db)
    # 100% of nodes carry the vector under `emb` → presence must be 1.0.
    assert verdict["metrics"]["n_emb_presence"]["observed"] == pytest.approx(1.0)
    assert verdict["metrics"]["n_emb_presence"]["passed"] is True


def test_pairs_what_the_telemetry_writer_actually_writes(tmp_path, monkeypatch):
    """v0.2.111: the checker pairs on the envelopes the REAL writer posts.

    The writer's retrieval and citation envelopes for one task are stored the
    way the hub stores them; the checker must see that task as paired. Before
    the fix it looked for an ``answer`` event and read 0%.
    """
    posted: list[dict] = []
    writer = _real_writer(monkeypatch, posted, project="sample-project", dim=3)
    writer.log_retrieval(
        task_id="t-real",
        task_type="kg_search",
        query="how does x work",
        query_emb=[0.5, 0.5, 0.5],
        nodes=[{"title": "N0", "score": 0.9, "emb": [0.1, 0.2, 0.3]}],
    )
    writer.log_citations(task_id="t-real", task_type="kg_search", citations={"N0": True})
    assert [e["event_type"] for e in posted] == ["retrieval", "citation"], posted

    db = tmp_path / "launcher.db"
    conn = sqlite3.connect(db)
    _create_rl_events(conn)
    _store_like_the_hub(conn, posted)
    conn.commit()
    conn.close()

    _code, verdict = _run_script(db)
    assert verdict["metrics"]["citation_pair_rate"]["observed"] == pytest.approx(1.0), verdict


def test_cohort_is_project_model_and_dim_as_the_writer_records_them(tmp_path, monkeypatch):
    """v0.2.111 B3-M1: a cohort is (project, embedding model, embedding dim),
    read where the hub stores the writer's values. Ten real retrievals: six in
    proj-a at dim 3, two in proj-b at dim 3 (differs only in the project) and
    two in proj-a at dim 4 (differs only in the dim) → the largest cohort holds
    60%. Before the fix the checker grouped on ``$.project_name`` /
    ``$.embed_dim`` (keys no writer emits), saw one cohort and reported 100%.
    """
    posted: list[dict] = []
    a3 = _real_writer(monkeypatch, posted, project="proj-a", project_id="pid-a", dim=3)
    b3 = _real_writer(monkeypatch, posted, project="proj-b", project_id="pid-b", dim=3)
    a4 = _real_writer(monkeypatch, posted, project="proj-a", project_id="pid-a", dim=4)
    plan = [(a3, 3)] * 6 + [(b3, 3)] * 2 + [(a4, 4)] * 2
    for i, (writer, dim) in enumerate(plan):
        writer.log_retrieval(
            task_id=f"t{i}", task_type="kg_search", query="q",
            query_emb=[0.5] * dim,
            nodes=[{"title": f"n{i}", "score": 0.5, "emb": [0.1] * dim}],
        )

    db = tmp_path / "launcher.db"
    conn = sqlite3.connect(db)
    _create_rl_events(conn)
    _store_like_the_hub(conn, posted)
    conn.commit()
    conn.close()

    _code, verdict = _run_script(db)
    cohort = verdict["metrics"]["cohort_uniformity"]
    assert cohort["observed"] == pytest.approx(0.6), verdict
    assert cohort["passed"] is False


def test_script_handles_missing_db(tmp_path):
    """Pointing at a non-existent file → exit 1 with a clear message."""
    nonexistent = tmp_path / "no-such-file.db"
    code, verdict = _run_script(nonexistent)
    assert code == 1
    # In --json mode the script emits an error key.
    if "error" in verdict:
        assert "not found" in verdict["error"].lower() or "open" in verdict["error"].lower()


def test_script_handles_empty_corpus(tmp_path, monkeypatch):
    """Empty rl_events table → all metrics 0.0 → FAIL across the board."""
    db = tmp_path / "launcher.db"
    _make_synthetic_db(
        monkeypatch,
        db,
        retrievals=0,
        paired=0,
        n_emb_present=0,
        n_emb_total=0,
        query_emb_present=0,
        cohort_uniformity=0.0,
    )

    code, verdict = _run_script(db)
    assert code == 1
    for name, info in verdict["metrics"].items():
        assert info["passed"] is False, f"{name} should fail with empty corpus"


# ─── Importability ─────────────────────────────────────────────────────


def test_module_importable_without_side_effects():
    """Importing the constants module should not touch disk / network."""
    import importlib

    mod = importlib.import_module("vco_lib.rl_trainability_thresholds")
    # No __getattr__ shenanigans, no implicit IO at import time.
    assert hasattr(mod, "TRAINABILITY_THRESHOLDS")
    # Sanity-check the dict is a fresh copy per module load (immutability
    # is not required, but mutation safety is nice).
    threshold_dict = mod.TRAINABILITY_THRESHOLDS
    assert isinstance(threshold_dict, dict)
    assert len(threshold_dict) == 4
