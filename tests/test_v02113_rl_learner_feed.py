# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 (A-023) — the reranker also learns from the turn-end drain.

``/rl_update`` had one caller, the MCP answer monitor, while the drain scores
nearly every citation. Both now go through ``rl_client.learner_feed``. The
real drain, the real monitor and the real ``RLClient`` run here; only the
HTTP transport and the citation compute are fakes.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_mcp_servers.rl_client import citation_pending as cp
from claude_mcp_servers.rl_client import client as client_mod
from claude_mcp_servers.rl_client import search_pipeline
from claude_mcp_servers.scripts import rl_drain_citations as drain
from claude_mcp_servers.weaviate_mcp import rl_enrichment
from claude_mcp_servers.weaviate_mcp import server as srv

httpx = pytest.importorskip("httpx")

PROJECT = "proj-1"
QUERY = "learner feed probe"
ANSWER = "an answer about node A " * 3000
HEALTH = {"ok": True, "model": "m", "protocol_version": 2, "per_project_gate": True,
          "embedding_dim": 4, "embedding_space": "qwen3"}


class _Container:
    """The reranker container, as the HTTP transport sees it."""

    def __init__(self) -> None:
        self.updates: list = []
        self.requests = 0
        self.down = False
        self.update_status = 200
        self.reply = {"ok": True, "scheduled": 1}

    def http_client(self, **_kw):
        box = self

        class _Http:
            async def get(self, url, timeout=None, headers=None):
                box.requests += 1
                if box.down:
                    raise httpx.ConnectError("refused")
                assert url.endswith("/health")
                return httpx.Response(200, json=HEALTH)

            async def post(self, url, json=None, headers=None, timeout=None):
                box.requests += 1
                if box.down:
                    raise httpx.ConnectError("refused")
                assert url.endswith("/rl_update")
                box.updates.append((headers.get("X-VCT-Project-ID"), json))
                return httpx.Response(box.update_status, json=box.reply)

            async def aclose(self):
                pass

        return _Http()

    @property
    def tasks(self) -> list:
        return [body["task_ids"][0] for _pid, body in self.updates]


@pytest.fixture
def container(monkeypatch, tmp_path):
    box = _Container()
    for k in ("RL_ONLINE_TRAINING_DISABLED", "RL_ONLINE_TRAINING_DISABLED_GLOBAL",
              "RL_SERVER_URL", "RL_SERVER_PORT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("RL_MIN_ANSWER_TOKENS_FOR_CITATION", "1000")
    monkeypatch.setattr(client_mod.httpx, "AsyncClient", box.http_client)
    monkeypatch.setattr(search_pipeline, "_resolve_rl_enabled", lambda: True)
    rl = client_mod.RLClient(text_dim=4, active_embedding="qwen3",
                             base_url="http://127.0.0.1:9", project_id=PROJECT)
    monkeypatch.setattr(srv, "_get_rl_client", lambda: rl)
    return box


def _ctx(**over) -> dict:
    ctx = {"nodes": [{"title": "A", "n_emb": [0.1] * 4, "shown_rank": 0},
                     {"title": "B", "n_emb": [0.2] * 4}],
           "query_emb": [0.1] * 4, "active_model": srv.EMBEDDING_MODEL,
           "project_id": PROJECT, "task_type": "pre_edit_kg_search"}
    ctx.update(over)
    return ctx


def _compute(task_id, answer, ctx, write=True):
    return {"cosine_sims": {"A": 0.8, "B": 0.1}, "literal_cited": {"A": True, "B": False}}


def _transcript(root: Path, sid: str, text: str = ANSWER) -> Path:
    folder = root / "transcripts"
    folder.mkdir(exist_ok=True)
    p = folder / f"{sid}.jsonl"
    rows = [{"type": "assistant", "timestamp": "2099-01-01T00:00:00.000Z",
             "message": {"content": [{"type": "tool_use", "id": "t", "name": "hybrid_search",
                                      "input": {"query": QUERY}}]}},
            {"type": "assistant", "timestamp": "2099-01-01T00:00:01.000Z",
             "message": {"content": [{"type": "text", "text": text}]}}]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return p


def _stage(root: Path, task: str, sid: str = "live", ctx: "dict | None" = None) -> Path:
    p = cp.stage_pending(session_id=sid, task_id=task, seq=None, query=QUERY,
                         ctx=ctx or _ctx(), source="hook", project_root=root)
    assert p is not None
    return p


def _drain(root: Path, sid: str = "live", *, text: str = ANSWER, compute=_compute, **kw) -> dict:
    return drain.drain_session(sid, str(_transcript(root, sid, text)), project_root=str(root),
                               compute_fn=compute, **kw)


# ── the drain sends ───────────────────────────────────────────────────


def test_a_citation_the_drain_scored_reaches_the_projects_model(container, tmp_path):
    _stage(tmp_path, "t1")
    summary = _drain(tmp_path)
    assert summary["computed"] == 1 and summary["sent_to_reranker"] == 1
    (project, body), = container.updates
    assert project == PROJECT
    assert body["task_ids"] == ["t1"] and body["task_type"] == "pre_edit_kg_search"
    task = body["tasks"]["t1"]
    assert task["cosine_sims"] == {"A": 0.8, "B": 0.1}
    assert task["literal_cited"] == {"A": True, "B": False} and task["literal_rule"] == 2
    assert [n.get("shown_rank") for n in task["nodes_packed"]] == [0, None]


def test_the_path_that_served_the_citation_check_is_not_sent(container, tmp_path):
    ctx = _ctx()
    ctx["nodes"][0]["file_path"] = "knowledge/a.md"
    _stage(tmp_path, "t1", ctx=ctx)
    assert _drain(tmp_path)["sent_to_reranker"] == 1
    nodes = container.updates[0][1]["tasks"]["t1"]["nodes_packed"]
    assert [n["title"] for n in nodes] == ["A", "B"] and "knowledge/a.md" not in json.dumps(nodes)


def test_files_of_an_ended_session_and_abandoned_ones_are_sent_too(container, tmp_path):
    _stage(tmp_path, "ended", sid="old")
    _transcript(tmp_path, "old")
    cp.mark_session_ended("old", tmp_path)
    _stage(tmp_path, "forgotten", sid="gone")
    idle = _transcript(tmp_path, "gone")
    past = time.time() - 30 * 86400
    os.utime(idle, (past, past))
    summary = _drain(tmp_path)
    assert (summary["finalized"], summary["collected_scored"]) == (1, 1)
    assert sorted(container.tasks) == ["ended", "forgotten"]
    assert {pid for pid, _ in container.updates} == {PROJECT}


def test_a_citation_that_was_not_written_is_not_sent(container, tmp_path):
    staged = _stage(tmp_path, "t1")
    assert _drain(tmp_path, compute=lambda *a, **k: None)["left"] == 1
    assert staged.exists() and container.requests == 0
    # The next drain writes it: now it is sent.
    _drain(tmp_path)
    assert container.tasks == ["t1"]


# ── what is not sent ──────────────────────────────────────────────────


@pytest.mark.parametrize("how", ["reranking", "training", "training_global"])
def test_switched_off_means_no_container_call_at_all(container, tmp_path, monkeypatch, how):
    if how == "reranking":
        monkeypatch.setattr(search_pipeline, "_resolve_rl_enabled", lambda: False)
    else:
        monkeypatch.setenv("RL_ONLINE_TRAINING_DISABLED"
                           + ("_GLOBAL" if how == "training_global" else ""), "true")
    monkeypatch.setattr(srv, "_get_rl_client", lambda: pytest.fail("no client is built"))
    _stage(tmp_path, "t1")
    summary = _drain(tmp_path)
    assert summary["computed"] == 1 and summary["sent_to_reranker"] == 0
    assert container.requests == 0


@pytest.mark.parametrize("over", [
    {"nodes": [{"title": "A", "n_emb": [0.1] * 4}]},
    {"nodes": [{"title": "A", "n_emb": [0.1] * 4, "shown_rank": -1}]},
    {"nodes": [{"title": "A", "n_emb": [0.1] * 4, "shown_rank": True}]},
    {"retrieval_kind": "code"},
    {"project_id": "another-project"},
    {"active_model": "a-model-used-before-the-switch"},
    {"query_emb": None},
], ids=["no-rank", "negative", "bool", "code", "other-project", "other-model", "no-query-vector"])
def test_a_citation_that_must_not_train_this_model_is_left_out(container, tmp_path, over):
    _stage(tmp_path, "bad", ctx=_ctx(**over))
    _stage(tmp_path, "good")
    summary = _drain(tmp_path)
    assert summary["computed"] == 2
    assert container.tasks == ["good"], "and it does not stop the others"


def test_a_soft_label_is_not_sent(container, tmp_path):
    """The learner gives every event full weight; the gate's validation replay
    leaves soft labels out."""
    _stage(tmp_path, "t1")
    summary = _drain(tmp_path, text="w " * 600, session_end=True)
    assert summary["computed"] == 1 and container.updates == []


def test_without_a_project_id_nothing_is_sent(container, tmp_path, monkeypatch):
    rl = client_mod.RLClient(text_dim=4, base_url="http://127.0.0.1:9")
    monkeypatch.setattr(srv, "_get_rl_client", lambda: rl)
    _stage(tmp_path, "t1", ctx=_ctx(project_id=None))
    assert _drain(tmp_path)["computed"] == 1 and container.updates == []


# ── once ──────────────────────────────────────────────────────────────


def test_a_restaged_file_is_not_sent_again(container, tmp_path):
    for _ in range(2):
        _stage(tmp_path, "t1")
        assert _drain(tmp_path)["computed"] == 1
    assert container.tasks == ["t1"]


def test_of_racing_senders_one_wins(tmp_path):
    from claude_mcp_servers.rl_client.learner_feed import claim_send

    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda _i: claim_send("t1", tmp_path), range(32)))
    assert got.count(True) == 1


def _monitor(monkeypatch, ctx: dict, task: str) -> None:
    monkeypatch.setattr(srv, "_RL_MONITOR_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(srv, "_RL_MONITOR_TIMEOUT", 30.0)
    monkeypatch.setattr(srv, "_RL_MIN_ANSWER_TOKENS_FOR_CITATION", 1)
    monkeypatch.setattr(srv, "_rl_check_force_flush", lambda: True)
    monkeypatch.setattr(srv, "_rl_clear_force_flush", lambda: None)

    async def _transcripts():
        return [Path("fake.jsonl")]

    async def _computed(task_id, answer, c):
        return _compute(task_id, answer, c)

    monkeypatch.setattr(srv, "_rl_find_all_transcripts", _transcripts)
    monkeypatch.setattr(srv, "_rl_load_messages", lambda c: [{
        "type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "hybrid_search", "input": {"query": QUERY}},
            {"type": "text", "text": ANSWER}]}}])
    monkeypatch.setattr(srv, "_rl_compute_and_write_citations", _computed)
    srv._rl_node_content_cache[task] = ctx
    try:
        asyncio.run(rl_enrichment._rl_answer_monitor(task, 1, QUERY))
    finally:
        srv._rl_node_content_cache.pop(task, None)


def test_what_the_monitor_sent_the_drain_does_not_send_again(container, tmp_path, monkeypatch):
    staged = _stage(tmp_path, "t1")
    _monitor(monkeypatch, _ctx(**{cp.CTX_PENDING_PATH_KEY: str(staged)}), "t1")
    assert container.tasks == ["t1"] and not staged.exists()
    _stage(tmp_path, "t1")
    assert _drain(tmp_path)["computed"] == 1
    assert container.tasks == ["t1"]


def test_the_monitor_follows_the_same_rule_for_unshown_nodes(container, tmp_path, monkeypatch):
    _monitor(monkeypatch, _ctx(nodes=[{"title": "A", "n_emb": [0.1] * 4}]), "t2")
    assert container.updates == []


# ── a container that does not answer ──────────────────────────────────


def test_a_container_that_is_down_changes_nothing_and_is_asked_once(container, tmp_path):
    container.down = True
    files = [_stage(tmp_path, f"t{i}") for i in range(4)]
    summary = _drain(tmp_path)
    assert summary["computed"] == 4 and summary["left"] == 0
    assert summary["sent_to_reranker"] == 0
    assert not any(f.exists() for f in files)
    assert container.requests == 1, "one probe for the whole run, no retry"


def test_two_refused_updates_end_the_sending_for_the_run(container, tmp_path):
    container.update_status = 500
    for i in range(3):
        _stage(tmp_path, f"t{i}")
    assert _drain(tmp_path)["computed"] == 3
    assert len(container.updates) == 2, "one may be a slow answer, two are a container in trouble"


def test_an_update_the_container_skipped_is_not_counted_as_sent(container, tmp_path):
    container.reply = {"ok": True, "skipped": "project_model_unavailable"}
    _stage(tmp_path, "t1")
    assert _drain(tmp_path)["sent_to_reranker"] == 0 and len(container.updates) == 1


def test_a_client_that_raises_does_not_fail_the_drain(container, tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("no client")

    monkeypatch.setattr(srv, "_get_rl_client", boom)
    staged = _stage(tmp_path, "t1")
    assert _drain(tmp_path)["computed"] == 1 and not staged.exists()


# ── the "already sent" markers do not pile up ─────────────────────────


def test_old_sent_markers_are_swept_and_recent_ones_kept(tmp_path):
    from claude_mcp_servers.rl_client.learner_feed import SENT_SUFFIX, claim_send

    assert claim_send("old", tmp_path) and claim_send("new", tmp_path)
    state = cp.drain_state_dir(tmp_path)
    past = time.time() - 30 * 86400
    os.utime(state / f"old{SENT_SUFFIX}", (past, past))
    assert drain.sweep_drain_state(state) == 1
    assert [p.name for p in state.iterdir()] == [f"new{SENT_SUFFIX}"]


def test_the_gate_needs_both_switches(monkeypatch):
    from claude_mcp_servers.rl_client import learner_feed

    monkeypatch.setattr(srv, "_try_resolve_project_config",
                        lambda: SimpleNamespace(rl_reranker_enabled_for_project=True))
    monkeypatch.setattr(search_pipeline, "_rl_scoring_lock_reason", lambda: None)
    monkeypatch.delenv("RL_ONLINE_TRAINING_DISABLED_GLOBAL", raising=False)
    monkeypatch.delenv("RL_ONLINE_TRAINING_DISABLED", raising=False)
    assert learner_feed.learning_enabled() is True
    monkeypatch.setenv("RL_ONLINE_TRAINING_DISABLED", "1")
    assert learner_feed.learning_enabled() is False
