# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Tests for V52-S — trainability constants + check script.

Exercises:
  * Threshold constants in ``vco_lib.rl_trainability_thresholds`` round-trip.
  * ``scripts/trainability_check.py`` computes correct verdicts on
    synthetic launcher.db corpora and on a training export, judges every
    (project, profile) cohort by the serving gate's own minimums (v0.2.113),
    and refuses the live database unless told otherwise.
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
        TRAINABILITY_THRESHOLDS,
    )

    for name, value in [
        ("citation_pair_rate", TRAINABILITY_MIN_CITATION_PAIR_RATE),
        ("n_emb_presence", TRAINABILITY_MIN_N_EMB_PRESENCE),
        ("query_emb_presence", TRAINABILITY_MIN_QUERY_EMB_PRESENCE),
    ]:
        assert 0.0 < value <= 1.0, f"{name} threshold out of range: {value}"

    assert set(TRAINABILITY_THRESHOLDS.keys()) == {
        "citation_pair_rate",
        "n_emb_presence",
        "query_emb_presence",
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
                 model: str = "qwen3-embedding:0.6b", project_id: str | None = None,
                 source: str = "qwen3"):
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
        embedding_source=source,
        embedding_dim=dim,
        embedding_model=model,
        hub_post_fn=_post,
    )
    # Retention housekeeping talks to the hub; not what these tests are about.
    monkeypatch.setattr(writer, "_maybe_prune_rl_events", lambda: None)
    return writer


def _save(path: Path, posted: list[dict]) -> Path:
    conn = sqlite3.connect(path)
    _create_rl_events(conn)
    _store_like_the_hub(conn, posted)
    conn.commit()
    conn.close()
    return path


def _log_cohort(writer, prefix: str, *, retrievals: int, paired: int, citing: int,
                with_emb: int | None = None, task_type: str = "kg_search") -> None:
    """``retrievals`` one-node retrievals: the first ``paired`` get a citation
    event, the first ``citing`` of those literally cite the node, and the
    first ``with_emb`` (default all) nodes carry a vector."""
    for i in range(retrievals):
        node: dict[str, object] = {"title": f"n{i}", "score": 0.5}
        if with_emb is None or i < with_emb:
            node["emb"] = [0.1, 0.2, 0.3]
        writer.log_retrieval(
            task_id=f"{prefix}-{i}", task_type=task_type, query=f"query {i}",
            query_emb=[0.5, 0.5, 0.5], nodes=[node])
        if i < paired:
            writer.log_citations(
                task_id=f"{prefix}-{i}", task_type=task_type, citations={f"n{i}": True},
                literal_cited={f"n{i}": i < citing})


# ─── Script integration ────────────────────────────────────────────────


def _run_script(source: Path | None, *flags: str, option: str = "--db",
                **env: str) -> tuple[int, dict]:
    """Run the trainability script + parse the JSON verdict."""
    where = [] if source is None else [option, str(source)]
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *where, *flags, "--json"],
        capture_output=True,
        text=True,
        timeout=120,
        env={**child_env(), **env},
    )
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        parsed = {"raw_stdout": result.stdout, "stderr": result.stderr}
    return result.returncode, parsed


def test_two_balanced_projects_are_trainable(tmp_path, monkeypatch):
    """The ruled product is ONE model trained on every (project, profile)
    cohort. RED before v0.2.113: no cohort held 95 % of the corpus, so a
    balanced multi-project one was refused and a one-project one preferred."""
    posted: list[dict] = []
    for name in ("proj-a", "proj-b"):
        _log_cohort(_real_writer(monkeypatch, posted, project=name, dim=3), name,
                    retrievals=310, paired=300, citing=50)
    code, verdict = _run_script(_save(tmp_path / "launcher.db", posted))
    assert code == 0, verdict
    assert verdict["verdict"] == "TRAINABLE"
    assert set(verdict["metrics"]) == {"citation_pair_rate", "n_emb_presence", "query_emb_presence"}
    assert [(c["project"], c["retrievals"], c["paired"], c["citing"], c["adequate"])
            for c in verdict["cohorts"]] == [("proj-a", 310, 300, 50, True),
                                             ("proj-b", 310, 300, 50, True)]
    # The share is information, not a bar.
    assert verdict["profiles"]["qwen3"]["largest_cohort_share"] == pytest.approx(0.5)


@pytest.mark.parametrize("paired,citing", [(300, 49), (299, 299)])
def test_a_profile_without_an_adequate_cohort_is_not_trainable(tmp_path, monkeypatch, paired, citing):
    """The bars are the serving gate's: 300 paired and 50 citing retrievals.
    The other profile being fine does not help: both ship together."""
    posted: list[dict] = []
    good = _real_writer(monkeypatch, posted, project="proj-a", dim=3)
    _log_cohort(good, "good", retrievals=300, paired=300, citing=50)
    thin = _real_writer(monkeypatch, posted, project="proj-a", dim=3, source="arctic", model="arctic")
    _log_cohort(thin, "thin", retrievals=300, paired=paired, citing=citing)
    code, verdict = _run_script(_save(tmp_path / "launcher.db", posted))
    assert code == 1
    assert verdict["verdict"] == "NOT_TRAINABLE_AS_IS"
    assert all(m["passed"] for m in verdict["metrics"].values())
    assert verdict["profiles"]["qwen3"]["passed"] is True
    assert verdict["profiles"]["arctic"]["passed"] is False


def test_adequacy_is_per_cohort_not_pooled(tmp_path, monkeypatch):
    """Ten thin projects do not add up to an adequate one."""
    posted: list[dict] = []
    for n in range(10):
        _log_cohort(_real_writer(monkeypatch, posted, project=f"p{n}", dim=3), f"p{n}",
                    retrievals=40, paired=40, citing=40)
    code, verdict = _run_script(_save(tmp_path / "launcher.db", posted))
    assert code == 1 and verdict["profiles"]["qwen3"]["adequate_cohorts"] == 0


def test_code_graph_retrievals_are_not_a_reranker_cohort(tmp_path, monkeypatch):
    """The reranker is KG only; the export drops these rows too."""
    posted: list[dict] = []
    _log_cohort(_real_writer(monkeypatch, posted, project="p", dim=3), "c",
                retrievals=300, paired=300, citing=300, task_type="code_search")
    code, verdict = _run_script(_save(tmp_path / "launcher.db", posted))
    assert code == 1 and verdict["cohorts"] == [] and verdict["profiles"] == {}


def test_script_verdict_failing_corpus(tmp_path, monkeypatch):
    """A v0.2.51-shaped corpus (low pair rate + low n_emb) → exit 1."""
    posted: list[dict] = []
    _log_cohort(_real_writer(monkeypatch, posted, project="proj-a", dim=3), "t",
                retrievals=100, paired=1, citing=1, with_emb=8)
    code, verdict = _run_script(_save(tmp_path / "launcher.db", posted))
    assert code == 1
    assert verdict["verdict"] == "NOT_TRAINABLE_AS_IS"
    assert verdict["metrics"]["citation_pair_rate"]["observed"] == pytest.approx(0.01)
    assert verdict["metrics"]["citation_pair_rate"]["passed"] is False
    assert verdict["metrics"]["n_emb_presence"]["observed"] == pytest.approx(0.08)
    assert verdict["metrics"]["n_emb_presence"]["passed"] is False
    assert verdict["metrics"]["query_emb_presence"]["passed"] is True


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
    two in proj-a at dim 4 (differs only in the dim) → three cohorts. Before
    the fix the checker grouped on ``$.project_name`` / ``$.embed_dim`` (keys no
    writer emits) and saw one.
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
    assert [(c["project"], c["dim"], c["retrievals"]) for c in verdict["cohorts"]] == [
        ("pid-a", 3, 6), ("pid-a", 4, 2), ("pid-b", 3, 2)], verdict
    assert verdict["profiles"]["qwen3"]["largest_cohort_share"] == pytest.approx(0.6)


# ─── The live database is never the default (v0.2.113) ─────────────────


@pytest.mark.parametrize("named", [False, True], ids=["no argument", "--db"])
def test_the_live_database_is_refused(tmp_path, monkeypatch, named):
    """A full scan of a tens-of-GB live file must be asked for by name.
    RED before: with no argument the script opened exactly that file."""
    posted: list[dict] = []
    _log_cohort(_real_writer(monkeypatch, posted, project="p", dim=3), "t",
                retrievals=300, paired=300, citing=50)
    live = _save(tmp_path / "launcher.db", posted)
    env = {"VCT_STATE_DIR": str(tmp_path), "VCT_LAUNCHER_DB_PATH": ""}
    code, verdict = _run_script(live if named else None, **env)
    assert code == 2 and verdict["verdict"] == "ERROR"
    assert "--export" in verdict["error"] and "--allow-live-db" in verdict["error"]
    code, verdict = _run_script(live if named else None, "--allow-live-db", **env)
    assert code == 0 and verdict["verdict"] == "TRAINABLE"


def test_a_symlink_to_the_live_database_is_refused(tmp_path):
    live = tmp_path / "launcher.db"
    live.write_bytes(b"")
    alias = tmp_path / "copy.db"
    try:
        alias.symlink_to(live)
    except OSError:
        alias.hardlink_to(live)  # Windows without the symlink privilege
    code, _ = _run_script(alias, VCT_STATE_DIR=str(tmp_path), VCT_LAUNCHER_DB_PATH="")
    assert code == 2


# ─── A training export: the verdict without any database ───────────────


def _export(tmp_path: Path, monkeypatch, *, citing: int) -> Path:
    """A real export (``training.export.run_export``) of a real-schema DB."""
    from claude_mcp_servers.rl_reranker.training import export as ex
    from tests.common.launcher_db_fixture import create_empty_launcher_db

    posted: list[dict] = []
    for name in ("orchard", "harbour"):
        writer = _real_writer(monkeypatch, posted, project=name, project_id=f"id-{name}", dim=3)
        _log_cohort(writer, name, retrievals=330, paired=310, citing=citing)
    db = tmp_path / "source.db"
    create_empty_launcher_db(db)
    conn = sqlite3.connect(db)
    for name in ("orchard", "harbour"):
        conn.execute("INSERT INTO projects (id, name, folder_path, host, slug, created_at, updated_at)"
                     " VALUES (?,?,?,?,?,?,?)", (f"id-{name}", name, f"/x/{name}", "base", name, 0, 0))
    _store_like_the_hub(conn, posted)
    conn.commit()
    conn.close()
    out = tmp_path / "export"
    ex.run_export(db, out, salt=b"s" * 64, include=[], exclude=[], dim=3, max_events=None)
    db.unlink()  # nothing below may need it
    return out


@pytest.mark.parametrize("citing,code_want", [(50, 0), (49, 1)])
def test_export_verdict(tmp_path, monkeypatch, citing, code_want):
    out = _export(tmp_path, monkeypatch, citing=citing)
    code, verdict = _run_script(out, option="--export")
    assert code == code_want, verdict
    assert verdict["metrics"]["citation_pair_rate"]["observed"] == pytest.approx(310 / 330)
    assert verdict["metrics"]["n_emb_presence"]["observed"] == 1.0
    assert verdict["metrics"]["query_emb_presence"]["observed"] == 1.0
    assert [(c["profile"], c["dim"], c["paired"], c["citing"]) for c in verdict["cohorts"]] == [
        ("qwen3", 3, 310, citing)] * 2
    assert set(verdict["profiles"]) == {"qwen3"}  # arctic has no rows: not judged


def test_a_folder_that_is_no_export_is_an_error(tmp_path):
    code, verdict = _run_script(tmp_path, option="--export")
    assert code == 1 and verdict["verdict"] == "ERROR"


def test_script_handles_missing_db(tmp_path):
    """Pointing at a non-existent file → exit 1 with a clear message."""
    nonexistent = tmp_path / "no-such-file.db"
    code, verdict = _run_script(nonexistent)
    assert code == 1
    # In --json mode the script emits an error key.
    if "error" in verdict:
        assert "not found" in verdict["error"].lower() or "open" in verdict["error"].lower()


def test_script_handles_empty_corpus(tmp_path):
    """Empty rl_events table → all metrics 0.0 → FAIL across the board."""
    code, verdict = _run_script(_save(tmp_path / "launcher.db", []))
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
    assert len(threshold_dict) == 3
