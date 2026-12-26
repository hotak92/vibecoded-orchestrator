# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.114: a common word in the answer is not a citation, in every reader of
the logged flag, and events logged before the rule are cleaned when read."""
from __future__ import annotations

import json
import sqlite3

import pytest

from claude_mcp_servers.rl_client.rl_logger import RLDataLogger
from claude_mcp_servers.rl_client.telemetry_writer import RLTelemetryWriter
from claude_mcp_servers.rl_reranker import offline_trainer as ot
from claude_mcp_servers.rl_reranker.training import export
from vco_lib.rl_training_targets import (
    LITERAL_RULE, compute_unified_targets, is_distinctive_name, literal_citations)

LONG = "Weaviate chunk size rules"
COS = {"Install": 0.5, LONG: 0.5, "Other long uncited title": 0.4}
FLAGS = {"Install": True, LONG: True, "Other long uncited title": False}


def _event(rule: "int | None") -> dict:
    ev = {"event": "citation", "schema_version": 4, "cosine_sims": COS, "literal_cited": FLAGS,
          "citations": FLAGS}
    return ev if rule is None else {**ev, "literal_rule": rule}


@pytest.mark.parametrize("name, yes", [
    ("Install", False), ("Model Gateway", False), ("lean-ctx", False), ("a.b", False), ("", False),
    (LONG, True), ("rl-reranker-target", True), ("v0.2 notes", True),
])
def test_three_words_make_a_name_distinctive(name, yes) -> None:
    assert is_distinctive_name(name) is yes


def test_old_events_lose_common_words_and_new_ones_keep_every_flag() -> None:
    assert literal_citations(_event(None)) == {**FLAGS, "Install": False}
    assert literal_citations(_event(1)) == {**FLAGS, "Install": False}
    assert literal_citations(_event(LITERAL_RULE)) == FLAGS
    assert literal_citations({}) == {}


@pytest.mark.parametrize("rule, cited", [(None, {LONG}), (LITERAL_RULE, {LONG, "Install"})])
def test_trainer_and_export_read_the_same_clean_flags(rule, cited) -> None:
    ev = _event(rule)
    want, _ = compute_unified_targets(COS, literal_cited={t: t in cited for t in COS})
    targets, _w = ot.citation_targets(ev)
    assert targets == want
    assert ot.compact_citation(ev).literal == cited
    record = export._citation_record(ev)
    for title in COS:
        target, _cos, literal, _cited = record.entries[export._title_key(title)]
        assert (literal == 1) is (title in cited)
        assert target == pytest.approx(want[title])


@pytest.mark.parametrize("build", ["_build_v3_citation_event", "_build_citation_payload"])
def test_both_writers_name_the_rule(build) -> None:
    writer = RLTelemetryWriter.__new__(RLTelemetryWriter)
    writer._project, writer._embedding_source = "p", "qwen3"
    writer._embedding_dim, writer._embedding_model = 8, "m"
    out = getattr(writer, build)(task_id="t", task_type="kg_search", citations=FLAGS,
                                 cosine_sims=COS, literal_cited=FLAGS)
    assert out["literal_rule"] == LITERAL_RULE and literal_citations(out) == FLAGS


@pytest.mark.parametrize("rule, cited", [(None, {LONG}), (LITERAL_RULE, {LONG, "Install"})])
def test_the_live_path_cleans_what_an_old_client_sends(rule, cited) -> None:
    from claude_mcp_servers.rl_reranker import online_learning as ol

    vec = [1.0] + [0.0] * 7
    task = {"nodes_packed": [{"title": t, "n_emb": vec} for t in COS], "query_emb": vec,
            "cosine_sims": COS, "literal_cited": FLAGS}
    if rule:
        task["literal_rule"] = rule
    q, why = ol.labelled_query(task, ol.VectorStore(8), profile="qwen3", ts_ms=0)
    assert q is not None, why
    want, _ = compute_unified_targets(COS, literal_cited={t: t in cited for t in COS})
    assert q.literal.tolist() == [t in cited for t in COS]
    assert q.target.tolist() == pytest.approx([want[t] for t in COS])


def test_the_trainability_check_counts_the_same_citations() -> None:
    from scripts import trainability_check as tc

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rl_events (id INTEGER PRIMARY KEY, task_id, project_id, project_name, "
                 "embedding_source, embedding_model, embedding_dim, task_type, event_type, payload_json)")
    only_common = {"Install": True, LONG: False}
    for i, (flags, rule) in enumerate([(only_common, None), (only_common, LITERAL_RULE), (FLAGS, None)]):
        payload = {"literal_cited": flags, **({"literal_rule": rule} if rule else {})}
        for kind, body in (("retrieval", {}), ("citation", payload)):
            conn.execute("INSERT INTO rl_events (task_id, project_id, embedding_source, embedding_model, "
                         "embedding_dim, task_type, event_type, payload_json) VALUES (?,?,?,?,?,?,?,?)",
                         (f"t{i}", "p", "qwen3", "m", 8, "pre_bash_kg_search", kind, json.dumps(body)))
    _rate, cohorts = tc._db_cohorts(conn)
    assert [c["citing"] if isinstance(c, dict) else c.citing for c in cohorts] == [2]


def test_logger_schema_is_unchanged() -> None:
    assert RLDataLogger.SCHEMA_VERSION == 4, "literal_rule is an additive field"
