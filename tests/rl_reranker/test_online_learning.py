# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Per-project online learning + the serving gate (v0.2.106).

Owner rulings 2026-11-12: per-project ONLINE adaptation, opt-in; a project's
model is served only while its cumulative prequential record (every query
scored, at the first round after it arrived, by the model in place at that
round, before that model trained on it) shows,
at an anytime-valid confidence, NDCG@10 >= +2% over plain cosine AND the
cited node's MRR@10 not below cosine's (test_gate_prequential.py).

Two layers:

* the learner (``online_learning``): scoring before training, the round's
  objective (exactly ``objective.batch_loss`` + AdamW), determinism,
  persistence, model swaps, dynamic-type rows;
* the real server in-process over HTTP: a synthetic project stream starts at
  the search order, qualifies, is served reranked results, and a degraded
  stream makes the gate stop serving.
"""

from __future__ import annotations

import asyncio
import copy
import math
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")
httpx = pytest.importorskip("httpx")
from aiohttp.test_utils import TestServer  # noqa: E402

from rl_client import rerank_wire as wire  # noqa: E402
from rl_reranker import objective, online_learning as ol, offline_trainer  # noqa: E402
from rl_reranker import ranking_metrics as rm  # noqa: E402
from rl_reranker.rl_model import (  # noqa: E402
    N_ENTITY_TYPES, NODE_TYPES, WEIGHT_DECAY, RLModel, checkpoint_arch,
)
from rl_reranker.rl_server import RLServer, _seeded_init  # noqa: E402

D = 16


def _model(tmp_path: Path, name: str = "m") -> RLModel:
    with _seeded_init(7, enabled=True):
        return RLModel(emb_dim=D, state_path=tmp_path / name / "rl_model_qwen3_local.pt",
                       device="cpu", embedding_source="qwen3")


def _unit(rng) -> np.ndarray:
    v = rng.normal(size=D).astype(np.float32)
    return v / np.linalg.norm(v)


def _event(rng, *, good: bool = True, n: int = 6) -> tuple[dict, list[dict]]:
    """A synthetic citation event + the candidates as the search returns them.

    Candidate i is ``q * s_i + noise`` with ``s`` falling, so plain cosine
    mostly ranks them by i and the answer uses them in that order too — a
    decent baseline. good: the most useful node is a ``tool`` node in the
    MIDDLE of the cosine order (its type tells the model; cosine misses it).
    Degraded (good=False): the most useful node is the one closest to the
    query (cosine is right) and the tool node is useless — a model trained
    on the good stream now ranks the wrong node first.
    """
    q = _unit(rng)
    tool_at = int(rng.integers(2, 5))
    cands = []
    for i in range(n):
        v = q * (1.6 - 0.25 * i) + 0.35 * _unit(rng)
        ntype = "tool" if i == tool_at else "concept"
        cands.append({"title": f"n{i}", "node_type": ntype, "emb": (v / np.linalg.norm(v)).tolist()})
    useful = f"n{tool_at}" if good else "n0"
    cos = {c["title"]: 0.6 - 0.06 * k for k, c in enumerate(cands)}
    cos[useful] = 0.95
    if not good:
        cos[f"n{tool_at}"] = 0.05
    # search order = cosine to the query (descending)
    cands.sort(key=lambda c: -float(np.dot(q, np.array(c["emb"]))))
    task = {
        "nodes_packed": [{"title": c["title"], "node_type": c["node_type"],
                          "n_emb": c["emb"], "linked_embs": [], "linked_type_names": []}
                         for c in cands],
        "query_emb": q.tolist(),
        "cosine_sims": cos,
        "literal_rule": 2, "literal_cited": {useful: True},
        "cross_encoder_cited": None,
    }
    return task, cands


# ─── prequential: scored before trained on ────────────────────────────


def test_every_query_is_scored_by_the_model_before_any_step_trains_on_it(tmp_path):
    """A round scores its arrivals with the network as it was BEFORE the
    round's steps, and a query never reaches a training batch before the
    round that scored it."""
    cfg = ol.OnlineConfig(round_every=6, batch_queries=4, max_steps_per_round=2, lr=1e-2)
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    m = _model(tmp_path)
    rng = np.random.default_rng(0)
    for t in range(60):
        lr.ingest(_event(rng)[0], ts_ms=t)
        if not lr.round_due():
            continue
        job = lr.prepare_round(m, now_ms=t)
        assert job is not None and job.fresh is not None
        before = ol.score_queries(copy.deepcopy(job.net), job.fresh, cfg.k)
        res = ol.compute_round(job)
        assert res.scores is not None
        np.testing.assert_array_equal(res.scores.model.ndcg, before[0].ndcg)
        np.testing.assert_array_equal(res.scores.model.mrr, before[0].mrr)
        assert lr.apply_round(m, res) is True
        # nothing trained so far that the record does not already hold
        assert lr.counters["queries_trained"] <= len(lr.record)
    assert len(lr.record) == lr.counters["events_seen"] - len(lr._fresh)
    assert lr.counters["queries_trained"] <= len(lr.record)
    assert lr.counters["queries_trained"] > 0


def test_a_query_ingested_with_training_off_is_scored_but_never_trained(tmp_path):
    cfg = ol.OnlineConfig(round_every=8, batch_queries=4, max_steps_per_round=4)
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    m = _model(tmp_path)
    rng = np.random.default_rng(1)
    for t in range(16):
        lr.ingest(_event(rng)[0], ts_ms=t, train=False)
        if lr.round_due():
            lr.run_round_now(m, now_ms=t)
    assert len(lr.record) == 16
    assert lr.counters["queries_trained"] == 0 and lr.counters["dropped_untrained"] == 16
    assert m.local_train_steps == 0


def test_the_served_flag_is_the_gate_state_when_the_query_arrived(tmp_path):
    cfg = ol.OnlineConfig(round_every=4, batch_queries=4)
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    m = _model(tmp_path)
    rng = np.random.default_rng(2)
    flags = []
    for t in range(12):
        lr.serving = t >= 6         # as if a check had opened the gate at t = 6
        flags.append(lr.serving)
        lr.ingest(_event(rng)[0], ts_ms=t)
        if lr.round_due():
            lr.run_round_now(m, now_ms=t)
    np.testing.assert_array_equal(lr.record.served, flags)


# ─── a round is exactly the offline objective ─────────────────────────


def test_a_round_steps_on_objective_batch_loss_with_adamw(tmp_path):
    cfg = ol.OnlineConfig(round_every=1000, batch_queries=4, max_steps_per_round=3, lr=1e-3)
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    rng = np.random.default_rng(3)
    for t in range(20):
        lr.ingest(_event(rng)[0], ts_ms=t)
    m = _model(tmp_path)
    job = lr.prepare_round(m, now_ms=20)
    assert job is not None and len(job.steps) == 3

    # the reference: a fresh copy of the same net, scored first (the round's
    # prequential scoring), then AdamW on batch_loss with the same seed
    ref = copy.deepcopy(m._net)
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(job.seed)
        ol.score_queries(ref, job.fresh, cfg.k)
    opt = torch.optim.AdamW(ref.parameters(), lr=cfg.lr, weight_decay=WEIGHT_DECAY)
    gen = torch.Generator(device="cpu")
    gen.manual_seed(job.seed)
    tbl = job.train
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(job.seed)  # dropout draws from the global RNG
        for qs in job.steps:
            idx = torch.from_numpy(np.concatenate(
                [np.arange(tbl.first[i], tbl.first[i] + tbl.count[i]) for i in qs]))
            ref.train()
            loss = objective.batch_loss(ref, tbl, idx, loss=cfg.loss, generator=gen)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()

    result = ol.compute_round(job)
    assert result.steps == 3 and result.trained_queries == 12
    for k, v in ref.state_dict().items():
        assert torch.equal(v, result.state_dict[k]), k
    assert lr.apply_round(m, result) is True
    assert m.local_train_steps == 3
    for k, v in ref.state_dict().items():
        assert torch.equal(v, m._net.state_dict()[k]), k


def test_there_is_no_second_objective():
    """The per-node BCE online step and its offline replay are gone."""
    assert not hasattr(RLModel, "update")
    assert not hasattr(offline_trainer, "train_epoch")
    import inspect

    assert "link_sim" not in inspect.signature(offline_trainer.extract_samples).parameters
    assert "link_sim" not in inspect.signature(offline_trainer.resolve_features).parameters
    assert "link_sim_path" not in inspect.signature(offline_trainer.train).parameters


def test_the_linked_slot_mask_is_applied_in_training(tmp_path):
    """arctic: training inputs carry NULL linked slots, as serving does."""
    rng = np.random.default_rng(4)
    task = _event(rng)[0]
    for n in task["nodes_packed"]:
        n["linked_embs"] = [_unit(rng).tolist()]
        n["linked_type_names"] = ["tool"]
    for profile, filled in (("qwen3", True), ("arctic", False)):
        store = ol.VectorStore(D)
        q, _ = ol.labelled_query(task, store, profile=profile, ts_ms=0)
        tbl = ol.build_table([q], store, profile=profile, device=torch.device("cpu"))
        e, t, _s = objective.build_inputs(tbl, torch.arange(q.n), generator=torch.Generator())
        assert bool(e[:, 2:].abs().sum() > 0) is filled


def test_dynamic_type_rows_match_training_after_a_round(tmp_path):
    cfg = ol.OnlineConfig(batch_queries=2, max_steps_per_round=4, lr=1e-2)
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    m = _model(tmp_path)
    rows = [m.get_type_idx("pattern"), m.get_type_idx("decision")]
    assert all(r >= N_ENTITY_TYPES for r in rows)
    rng = np.random.default_rng(5)
    for t in range(12):
        lr.ingest(_event(rng)[0], ts_ms=t)
    lr.run_round_now(m, now_ms=12)
    w = m._net.type_embs.weight
    mean = w[: len(NODE_TYPES)].mean(0)
    for r in rows:
        assert torch.allclose(w[r], mean)


# ─── the gate: tests/rl_reranker/test_gate_prequential.py ─────────────


# ─── determinism, persistence, swaps ──────────────────────────────────


def _drive(tmp_path, name, n=48):
    cfg = ol.OnlineConfig(min_queries=8, min_cited_queries=2, round_every=8,
                          batch_queries=4, max_steps_per_round=4, lr=3e-3)
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    m = _model(tmp_path, name)
    rng = np.random.default_rng(6)
    for t in range(n):
        lr.ingest(_event(rng)[0], ts_ms=t)
        if lr.round_due():
            lr.run_round_now(m, now_ms=t)
    return lr, m


def test_the_same_stream_gives_the_same_model_and_gate(tmp_path):
    a, ma = _drive(tmp_path, "a")
    b, mb = _drive(tmp_path, "b")
    assert a.last_check == b.last_check and a.serving == b.serving and a.counters == b.counters
    assert a.checks == b.checks > 0
    for c in ol.RECORD_COLUMNS:
        np.testing.assert_array_equal(a.record.column(c), b.record.column(c))
    for k, v in ma._net.state_dict().items():
        assert torch.equal(v, mb._net.state_dict()[k]), k


def test_state_round_trips_and_a_foreign_checkpoint_resets_it(tmp_path):
    lr, m = _drive(tmp_path, "p")
    rng = np.random.default_rng(13)
    for t in range(5):              # arrivals not scored yet, one of them frozen
        lr.ingest(_event(rng)[0], ts_ms=1000 + t, train=t != 2)
    m.save()
    lr.model_fingerprint = ol.model_fingerprint(m)
    d = tmp_path / "state"
    lr.save(d)
    back = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert back.counters == lr.counters and back.last_check == lr.last_check
    assert back.serving == lr.serving and back.checks == lr.checks
    assert len(back.record) == len(lr.record)
    queued = list(lr._fresh) + list(lr._pending)
    back_q = list(back._fresh) + list(back._pending)
    assert queued and [q.ts_ms for q in back_q] == [q.ts_ms for q in queued]
    w0, w1 = queued[0], back_q[0]
    np.testing.assert_array_equal(lr._store.take(w0.node_rows), back._store.take(w1.node_rows))
    np.testing.assert_array_equal(w0.target, w1.target)
    assert [(q.served, q.trainable) for q in back_q] == [(q.served, q.trainable) for q in queued]
    assert [q.trainable for q in back._fresh] == [True, True, False, True, True]
    # the checkpoint moved on without this learner (rotated / reset elsewhere)
    m.record_local_train_steps(1)
    fresh = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert fresh.serving is False and len(fresh.record) == 0 and not fresh._pending
    assert fresh.counters["model_replaced"] == lr.counters["model_replaced"] + 1


def test_a_model_swap_clears_the_record_and_discards_a_running_round(tmp_path):
    lr, m = _drive(tmp_path, "s")
    lr.serving = True
    rng = np.random.default_rng(8)
    for t in range(8):
        lr.ingest(_event(rng)[0], ts_ms=100 + t)
    job = lr.prepare_round(m, now_ms=108)
    assert job is not None
    other = _model(tmp_path, "other")
    lr.on_model_replaced(other, "test")
    assert lr.serving is False and len(lr.record) == 0 and lr.checks == 0
    assert not lr._fresh and not lr._pending and "model replaced" in lr.reason
    assert lr.apply_round(m, ol.compute_round(job)) is False  # stale generation: dropped


def test_the_vector_store_stays_bounded(tmp_path):
    cfg = ol.OnlineConfig(round_every=4, batch_queries=4, max_steps_per_round=4)
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    m = _model(tmp_path)
    rng = np.random.default_rng(9)
    for t in range(1200):
        lr.ingest(_event(rng)[0], ts_ms=t)
        if lr.round_due():
            lr.run_round_now(m, now_ms=t)
    assert len(lr._store) <= 4096 + 7 * 8 * 2


# ─── the real server, over HTTP ───────────────────────────────────────


PID = "p-online"
HDR = {"X-VCT-Project-ID": PID}


def _server(tmp_path, monkeypatch) -> RLServer:
    monkeypatch.setenv("ACTIVE_EMBEDDING", "qwen3")
    monkeypatch.setenv("RL_MODEL_TAG", "qwen3")
    monkeypatch.setenv("RL_EMB_DIM", str(D))
    monkeypatch.setenv("RL_DEVICE", "cpu")
    monkeypatch.setenv("RL_GLOBAL_WEIGHTS_DIR", str(tmp_path / "global"))
    monkeypatch.delenv("VCT_PROJECT_ID", raising=False)
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    srv = RLServer(project_root=root,
                   log_path=str(tmp_path / "logs" / "rl_events.jsonl"), port=0)
    srv._online_cfg = ol.OnlineConfig(
        min_queries=24, min_cited_queries=8, round_every=8,
        batch_queries=4, max_steps_per_round=8, lr=3e-3)
    srv._hub_client = None  # never contact a live hub from a test
    return srv


def _update_body(tasks: "list[dict]") -> dict:
    ids = [f"t{i}" for i in range(len(tasks))]
    return {"task_ids": ids, "tasks": dict(zip(ids, tasks)), "active_embedding": "qwen3"}


def _cache_body(cands: "list[dict]", q: "list[float]") -> dict:
    return {"task_id": "c", "nodes": [{"title": c["title"], "node_type": c["node_type"]}
                                      for c in cands],
            "limit": len(cands), "active_embedding": "qwen3",
            "features": wire.encode_rerank_features(q, cands, dim=D)}


def test_a_project_stream_starts_at_search_order_qualifies_and_is_turned_off(
    tmp_path, monkeypatch,
):
    srv = _server(tmp_path, monkeypatch)
    rng = np.random.default_rng(11)

    async def run():
        ts = TestServer(srv._app)
        await ts.start_server()
        base = str(ts.make_url("")).rstrip("/")
        out: dict = {"timeline": []}
        try:
            async with httpx.AsyncClient(base_url=base, timeout=30) as c:
                async def status():
                    return (await c.get("/project_status", headers=HDR)).json()

                async def cache(good=True):
                    task, cands = _event(rng, good=good)
                    r = (await c.post("/cache_nodes", json=_cache_body(cands, task["query_emb"]),
                                      headers=HDR)).json()
                    return r, cands

                # 1) before any event: the client's own order, unchanged
                r, cands = await cache()
                out["first"] = r
                # 2) the good stream until the gate opens
                for i in range(40):
                    body = _update_body([_event(rng)[0] for _ in range(8)])
                    resp = (await c.post("/rl_update", json=body, headers=HDR)).json()
                    assert resp["scheduled"] == 8
                    await srv.wait_for_rounds()
                    st = await status()
                    out["timeline"].append((st["online"]["counters"]["events_seen"], st["serving"]))
                    if st["serving"]:
                        break
                out["qualified"] = await status()
                out["served"] = [await cache() for _ in range(10)]
                # 3) the degraded stream until the gate closes
                for i in range(40):
                    body = _update_body([_event(rng, good=False)[0] for _ in range(8)])
                    await c.post("/rl_update", json=body, headers=HDR)
                    await srv.wait_for_rounds()
                    st = await status()
                    if not st["serving"]:
                        break
                out["degraded"] = await status()
                out["after"] = await cache(good=False)
                # a request without a project id: search order, nothing learned
                out["nohdr"] = (await c.post("/rl_update",
                                             json=_update_body([_event(rng)[0]]))).json()
                out["health"] = (await c.get("/health")).json()
        finally:
            await ts.close()
        return out

    out = asyncio.run(run())

    first = out["first"]
    assert first["scored"] is False and first["serving"] == "search_order"
    assert first["order"] == list(range(6))

    q = out["qualified"]
    assert q["serving"] is True, out["timeline"]
    ev = q["online"]["last_check"]
    assert ev["ndcg_gain"] >= 0.02 and ev["mrr"] >= ev["cos_mrr"]
    assert ev["ndcg_gain_lb"] >= 0.02 and ev["mrr_diff_lb"] >= 0.0
    assert ev["k"] == q["online"]["checks"] >= 1
    assert "over plain cosine" in q["reason"]
    events_to_qualify = q["online"]["counters"]["events_seen"]
    assert 24 <= events_to_qualify <= 320

    served = out["served"]
    assert all(r["scored"] is True and r["serving"] == "model" for r, _c in served)
    # the useful (tool) node sits in the middle of the search order (rank 2-4);
    # the served model moves it up
    def tool_rank(order, cands):
        return [cands[i]["node_type"] for i in order].index("tool")

    model_rank = np.mean([tool_rank(r["order"], c) for r, c in served])
    search_rank = np.mean([tool_rank(range(len(c)), c) for _r, c in served])
    assert search_rank >= 2 and model_rank <= search_rank - 1, (model_rank, search_rank,
                                                                 out["timeline"])
    assert len(out["timeline"]) > 3  # it qualified by training, not at once

    d = out["degraded"]
    assert d["serving"] is False, d
    assert d["online"]["counters"]["serving_turned_off"] >= 1
    after, _ = out["after"]
    assert after["scored"] is False and after["order"] == list(range(6))

    assert out["nohdr"]["skipped"] == "no_project_id"
    assert out["health"]["online_learning"]["projects_loaded"] == 1

    # persistence: the project's own checkpoint + learner state; the base
    # file other projects start from was never written
    pdir = srv._state_dir / "projects" / PID
    assert (pdir / "rl_model_qwen3_local.pt").is_file()
    assert (pdir / "online_qwen3.json").is_file() and (pdir / "online_qwen3.npz").is_file()
    assert not (srv._state_dir / "rl_model_qwen3_local.pt").exists()

    # a restart picks the same project up where it was
    srv2 = _server(tmp_path, monkeypatch)
    head = asyncio.run(srv2._get_or_load_project_head(PID))
    assert head.learner is not None
    assert head.learner.counters["events_seen"] == d["online"]["counters"]["events_seen"]
    assert head.learner.serving is False
    assert head.learner.counters["model_replaced"] == 0
    assert head.rl_model.local_train_steps > 0


def test_rounds_run_off_the_event_loop_and_never_block_serving(tmp_path, monkeypatch):
    """A slow round must not delay /cache_nodes: the round trains a copy."""
    srv = _server(tmp_path, monkeypatch)
    rng = np.random.default_rng(12)
    gate = asyncio.Event()
    real = ol.compute_round

    def slow(job):
        import time
        while not gate.is_set():
            time.sleep(0.01)
        return real(job)

    monkeypatch.setattr("rl_reranker.rl_server.compute_round", slow)

    async def run():
        ts = TestServer(srv._app)
        await ts.start_server()
        base = str(ts.make_url("")).rstrip("/")
        try:
            async with httpx.AsyncClient(base_url=base, timeout=10) as c:
                r = (await c.post("/rl_update", json=_update_body(
                    [_event(rng)[0] for _ in range(8)]), headers=HDR)).json()
                assert r["round_started"] is True
                task, cands = _event(rng)
                t0 = asyncio.get_running_loop().time()
                ans = (await c.post("/cache_nodes", json=_cache_body(cands, task["query_emb"]),
                                    headers=HDR)).json()
                took = asyncio.get_running_loop().time() - t0
                gate.set()
                await srv.wait_for_rounds()
                return ans, took
        finally:
            await ts.close()

    ans, took = asyncio.run(run())
    assert ans["ok"] is True and took < 2.0
    head = srv._project_heads[(PID, "qwen3")]
    assert head.learner.counters["rounds"] == 1 and not head.learner.round_in_flight


def _exposure_task(cited: str) -> dict:
    """Twelve candidates; plain cosine ranks n0 > n1 > ... > n10 > n11 (n11
    opposite the query, cosine rank 12 — outside cosine's top 10). The
    SERVED model showed n11 first and n0 second (``shown_rank``, the 3-item
    injection cut); the rest were not shown. ``cited`` is literally cited."""
    e = np.eye(D, dtype=np.float32)
    vecs = {f"n{i}": np.cos(0.25 * i) * e[0] + np.sin(0.25 * i) * e[1] for i in range(11)}
    vecs["n11"] = -e[0] + 0.1 * e[2]
    shown = {"n11": 0, "n0": 1}
    nodes = []
    for t, v in vecs.items():
        nd = {"title": t, "node_type": "concept", "n_emb": v.tolist(),
              "linked_embs": [], "linked_type_names": []}
        if t in shown:
            nd["shown_rank"] = shown[t]
        nodes.append(nd)
    return {"nodes_packed": nodes, "query_emb": e[0].tolist(),
            "cosine_sims": {t: 0.5 for t in vecs}, "literal_rule": 2, "literal_cited": {cited: True},
            "cross_encoder_cited": None}


def test_the_gate_counts_only_citations_of_nodes_in_cosines_top_10(tmp_path, monkeypatch):
    """Item 4 (review 2026-12-11 finding 2; coordinator 2026-12-11: k is
    explicit — a fixed cut of the candidate list, not the 3-item injection
    cut). While the model serves, the agent sees ITS order and cites what it
    surfaced. A citation of n11 — shown only because the model put it first,
    ranked 12th by cosine — is the model confirming its own order; it must
    not count as the model beating cosine on the cited node. A citation of
    n0 (cosine's own top node) counts, and so does one of n4: cosine rank 5,
    NOT in the shown list, but inside cosine's top 10."""
    assert ol.OnlineConfig().exposure_top_k == ol.GATE_EXPOSURE_TOP_K == 10
    store = ol.VectorStore(D)
    qs = [ol.labelled_query(_exposure_task(c), store, profile="qwen3", ts_ms=i)[0]
          for i, c in enumerate(["n11", "n0", "n4"])]
    tbl = ol.build_table(qs, store, profile="qwen3", device=torch.device("cpu"))
    # the model ranks n11 first, n0 second, then n1, n2, ... (the order it served)
    order = {"n11": 20.0, "n0": 19.0, **{f"n{i}": 18.0 - i for i in range(1, 11)}}
    titles = [f"n{i}" for i in range(12)] * 3
    monkeypatch.setattr(ol, "score_samples",
                        lambda t, _net, sidx, **_kw: np.array([order[titles[i]] for i in sidx]))
    m, c, _s = ol.score_queries(None, tbl)
    # n11: no exposure-matched citation -> the query does not enter the MRR half
    assert math.isnan(m.mrr[0]) and math.isnan(c.mrr[0])
    # n0: counted; the model ranks it 2nd, cosine 1st
    assert m.mrr[1] == pytest.approx(0.5) and c.mrr[1] == pytest.approx(1.0)
    # n4: counted though unshown; the model ranks it 6th, cosine 5th
    assert m.mrr[2] == pytest.approx(1 / 6) and c.mrr[2] == pytest.approx(1 / 5)
    # a top-3 cut would have dropped n4 — k is the explicit top 10, not the shown count
    _m3, c3, _ = ol.score_queries(None, tbl, exposure_top_k=3)
    assert math.isnan(c3.mrr[2])


def test_shown_flags_follow_shown_rank_then_tier_then_position():
    assert ol.shown_flags([{"shown_rank": 0}, {}, {"shown_rank": 2}]) == [True, False, True]
    assert ol.shown_flags([{"tier": "top_k"}, {"tier": "extra_reference"}]) == [True, False]
    assert ol.shown_flags([{}] * 12) == [True] * ol.K + [False] * 2


def test_nan_safe_ndcg_gain_property():
    chk = ol.Check(k=1, at_ms=0, confidence=0.95, n_queries=0, n_cited=0, ndcg=0.0,
                   cos_ndcg=0.0, mrr=float("nan"), cos_mrr=float("nan"),
                   ndcg_gain_lb=float("-inf"), mrr_diff_lb=float("-inf"), ndcg_e=1.0,
                   mrr_e=float("nan"), serve=False, reason="")
    assert math.isnan(chk.ndcg_gain)
    d = chk.as_dict()
    assert d["ndcg_gain"] is None and d["ndcg_gain_lb"] is None and d["mrr"] is None


# ─── the launcher's view: the rl_online_state row ─────────────────────


def test_the_pushed_row_fits_the_migrations(tmp_path, monkeypatch):
    """Every field the server pushes is a column of ``rl_online_state`` (the
    hub INSERTs the field names as columns), keyed by the project alone (the
    hub resolves ONE primary-key column)."""
    import sqlite3

    from tests.rl_reranker.test_v0_2_8_lifecycle import _apply_migrations

    db = tmp_path / "m.db"
    _apply_migrations(db, Path(objective.__file__).with_name("db"))
    conn = sqlite3.connect(str(db))
    try:
        info = list(conn.execute("PRAGMA table_info(rl_online_state)"))
    finally:
        conn.close()
    cols = {row[1] for row in info}
    pks = [row[1] for row in info if row[5] > 0]
    assert pks == ["project_id"]

    srv = _server(tmp_path, monkeypatch)
    sent: list = []

    class _Hub:
        async def upsert_row(self, pid, table, key, fields):
            sent.append((pid, table, key, fields))
            return True

    srv._hub_client = _Hub()  # type: ignore[assignment]

    async def run():
        head = await srv._get_or_load_project_head(PID)
        await srv.wait_for_rounds()      # the push the load itself makes
        await srv._push_rl_online_state(head)

    asyncio.run(run())
    assert len(sent) == 2
    for pid, table, key, fields in sent:
        assert (pid, table, key) == (PID, "rl_online_state", PID)
        assert set(fields) <= cols, set(fields) - cols


def test_a_head_load_republishes_the_row_so_a_stale_serving_claim_is_replaced(
        tmp_path, monkeypatch):
    """The launcher's panel reads the module-DB row, not the container. A row
    written by an earlier container (``serving = 1``) must not outlive a
    container that no longer holds that model (recreated without its state,
    or its learner state discarded): the first load of the project's head
    re-publishes what this container actually has."""
    srv = _server(tmp_path, monkeypatch)
    sent: list = []

    class _Hub:
        async def upsert_row(self, pid, table, key, fields):
            sent.append((pid, table, key, dict(fields)))
            return True

    srv._hub_client = _Hub()  # type: ignore[assignment]

    async def run():
        await srv._get_or_load_project_head(PID)
        await srv._get_or_load_project_head(PID)   # a cached head: no second push
        await srv.wait_for_rounds()

    asyncio.run(run())
    assert [(p, t, k) for p, t, k, _f in sent] == [(PID, "rl_online_state", PID)]
    assert sent[0][3]["serving"] == 0 and sent[0][3]["events_seen"] == 0


# ─── /global/retrain fits the same objective ──────────────────────────


def _db_pairs(rng, n=24, *, soft_every=0):
    events = []
    for i in range(n):
        task, _cands = _event(rng)
        tid = f"g{i}"
        events.append({"event": "retrieval", "task_id": tid, "ts_ms": i,
                       "query_emb": task["query_emb"],
                       "nodes": [{"title": nd["title"], "node_type": nd["node_type"],
                                  "emb": nd["n_emb"]} for nd in task["nodes_packed"]]})
        cit = {"event": "citation", "task_id": tid, "cosine_sims": task["cosine_sims"],
               "literal_cited": task["literal_cited"], "literal_rule": 2}
        if soft_every and i % soft_every == 0:
            cit.update(soft_label=True, window_tokens=10)  # below the floor: discarded
        events.append(cit)
    return offline_trainer.pair_events(events)


def test_db_pairs_become_the_learners_samples_with_the_offline_policy():
    rng = np.random.default_rng(13)
    store = ol.VectorStore(D)
    qs = offline_trainer.queries_from_pairs(_db_pairs(rng, 12, soft_every=4), store,
                                            profile="qwen3")
    assert len(qs) == 9  # 3 soft events below the window floor are discarded
    assert all(q.n == 6 and q.weight == 1.0 for q in qs)
    assert all(q.cites for q in qs)


def test_fit_steps_on_objective_batch_loss(tmp_path):
    rng = np.random.default_rng(14)
    store = ol.VectorStore(D)
    qs = offline_trainer.queries_from_pairs(_db_pairs(rng, 8), store, profile="qwen3")
    m = _model(tmp_path)
    ref = copy.deepcopy(m._net)
    opt = torch.optim.AdamW(ref.parameters(), lr=1e-3, weight_decay=WEIGHT_DECAY)
    tbl = ol.build_table(qs, store, profile="qwen3", device=torch.device("cpu"))
    gen = torch.Generator()
    gen.manual_seed(5)
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(5)
        for start in (0, 4):
            idx = torch.from_numpy(np.concatenate(
                [np.arange(tbl.first[j], tbl.first[j] + tbl.count[j]) for j in range(start, start + 4)]))
            ref.train()
            loss = objective.batch_loss(ref, tbl, idx, loss=objective.LossConfig(), generator=gen)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
    steps = ol.fit(m, qs, store, profile="qwen3", epochs=1, batch_queries=4, lr=1e-3, seed=5,
                   shuffle=False)
    assert steps == 2 and m.local_train_steps == 2
    for k, v in ref.state_dict().items():
        if not k.endswith("type_embs.weight"):
            assert torch.equal(v, m._net.state_dict()[k]), k


class _StubPagedHub:
    """The hub's module-scoped events route, as the streaming reader pages it
    (``iter_rl_event_pages``: newest first, filtered by event type), serving
    the given events as hub rows. Never the live hub."""

    def __init__(self, events: list[dict]):
        import json as _json

        self.rows = [{"id": i + 1, "event_type": ev["event"], "schema_version": 3,
                      "ts_ms": i, "task_id": ev.get("task_id", ""),
                      "embedding_source": "qwen3", "payload_json": _json.dumps(ev)}
                     for i, ev in enumerate(events)]

    async def iter_rl_event_pages(self, project_id, *, event_type=None, max_events=None, **_kw):
        rows = [r for r in reversed(self.rows)
                if event_type is None or r["event_type"] == event_type]
        rows = rows if max_events is None else rows[:max_events]
        for i in range(0, len(rows), 3):
            yield rows[i:i + 3]


def _jsonable(events: list[dict]) -> list[dict]:
    return [{k: (v.tolist() if isinstance(v, np.ndarray) else v) for k, v in e.items()}
            | ({"nodes": [{k: (v.tolist() if isinstance(v, np.ndarray) else v)
                           for k, v in nd.items()} for nd in e["nodes"]]} if "nodes" in e else {})
            for e in events]


def test_global_retrain_trains_this_users_global_model_on_the_shipped_base(tmp_path, monkeypatch):
    """Owner ruling 2026-12-13 (one global model VCO distributes; each user
    may keep it, train it from all their own projects, or tune per project):
    ``base="bundled"`` starts this machine's global model from the shipped
    checkpoint, then trains it on the user's projects. Before the fix the
    route refused (409) on the multi-user rule for SHIPPED weights, and the
    GUI's chained button had already reset the project's model."""
    from rl_reranker.bundled_weights import BundledWeights
    from rl_reranker.rl_server import JobState

    srv = _server(tmp_path, monkeypatch)
    rng = np.random.default_rng(15)
    srv._hub_client = _StubPagedHub(_jsonable([e for pr in _db_pairs(rng, 8) for e in pr]))
    shipped = tmp_path / "shipped" / "rl_model_qwen3_0.9.0.pt"
    shipped.parent.mkdir()
    with _seeded_init(5, enabled=True):
        sm = RLModel(emb_dim=D, state_path=shipped, device="cpu", embedding_source="qwen3")
    sm.record_local_train_steps(100)
    sm.save()
    srv._bundled_weights = BundledWeights(profile="qwen3", version="0.9.0", path=shipped,
                                          sha256="0" * 64)
    gpath = tmp_path / "global" / "rl_model_qwen3_local.pt"

    async def run():
        srv._jobs["j0"] = JobState(job_id="j0", kind="global_offline", state="running")
        await srv._run_global_retrain_job("j0", "offline", gpath, 30, ["pa"], base="bundled")
        return srv._jobs["j0"]

    job = asyncio.run(run())
    assert job.state == "done", job.message
    trained = RLModel(emb_dim=D, state_path=gpath, device="cpu", embedding_source="qwen3",
                      arch_version=checkpoint_arch(gpath, "v2"))
    # the shipped model's 100 steps, then the offline pass on top
    assert trained.local_train_steps > 100
    assert shipped.is_file()  # the shipped file itself is never written


def test_global_retrain_on_the_shipped_base_with_nothing_shipped_changes_nothing(
        tmp_path, monkeypatch):
    from rl_reranker.rl_server import JobState

    srv = _server(tmp_path, monkeypatch)
    srv._bundled_weights = None
    srv._hub_client = _StubPagedHub([])
    gpath = tmp_path / "global" / "rl_model_qwen3_local.pt"
    gpath.parent.mkdir(parents=True)
    gpath.write_bytes(b"the user's own global model")

    async def run():
        srv._jobs["j"] = JobState(job_id="j", kind="global_offline", state="running")
        await srv._run_global_retrain_job("j", "offline", gpath, 30, ["pa"], base="bundled")
        return srv._jobs["j"]

    job = asyncio.run(run())
    assert job.state == "failed" and "not trained" in job.message
    assert gpath.read_bytes() == b"the user's own global model"


@pytest.mark.parametrize("mode", ["offline", "online"])
def test_global_retrain_job_trains_with_the_one_objective(tmp_path, monkeypatch, mode):
    """Global training from the user's own projects (owner ruling
    2026-12-13): the one objective over the union of their queries."""
    srv = _server(tmp_path, monkeypatch)
    rng = np.random.default_rng(15)
    pairs = _db_pairs(rng, 16)
    events = [e for pr in pairs for e in pr]
    # the job reads its events from the hub (streamed); a stub, never the live hub
    srv._hub_client = _StubPagedHub(_jsonable(events))
    gpath = tmp_path / "global" / "rl_model_qwen3_0.0.1.pt"
    job_id = "j1"

    async def run():
        from rl_reranker.rl_server import JobState

        srv._jobs[job_id] = JobState(job_id=job_id, kind=f"global_{mode}", state="running")
        await srv._run_global_retrain_job(job_id, mode, gpath, 30, ["pa", "pb"])
        return srv._jobs[job_id]

    job = asyncio.run(run())
    assert job.state == "done", job.message
    assert gpath.is_file()
    trained = RLModel(emb_dim=D, state_path=gpath, device="cpu", embedding_source="qwen3",
                      arch_version=checkpoint_arch(gpath, "v2"))
    # batch_queries 4: offline = 3 epochs x 32 queries (two projects' 16) / 4;
    # online = one pass per project, 16 / 4 each
    assert trained.local_train_steps == (24 if mode == "offline" else 8)


class _PerProjectPagedHub(_StubPagedHub):
    """``_StubPagedHub`` with each project's own events."""

    def __init__(self, by_project: "dict[str, list[dict]]"):
        self.hubs = {pid: _StubPagedHub(evs) for pid, evs in by_project.items()}

    async def iter_rl_event_pages(self, project_id, **kw):
        async for page in self.hubs[project_id].iter_rl_event_pages(project_id, **kw):
            yield page


@pytest.mark.parametrize("mode", ["offline", "online"])
def test_global_retrain_shares_the_memory_budget_fairly_across_projects(
        tmp_path, monkeypatch, mode):
    """R4-L3: one retained-memory budget for the whole run. Before the fix
    the first-listed project could fill it and the projects read after it
    contributed nothing; now each gets an equal share of what is left, and
    the job names any project that still gave no query."""
    from rl_reranker import hub_event_loader as hel
    from rl_reranker.rl_server import JobState

    by_project = {pid: _jsonable([e for pr in _db_pairs(np.random.default_rng(40 + i), 16)
                                  for e in pr])
                  for i, pid in enumerate(("pa", "pb", "pc"))}
    # what ONE project retains when read alone, unbounded
    _q, alone = hel.stream_training_queries(
        _PerProjectPagedHub(by_project), "pa", store=ol.VectorStore(D), profile="qwen3",
        filter_embedding_source="qwen3", memory_budget_bytes=1 << 40)
    assert len(_q) == 16
    budget = int(1.3 * alone["retained_bytes"])  # room for ~1.3 projects of three
    monkeypatch.setattr(hel, "resolve_memory_budget_bytes", lambda *_a, **_k: budget)
    got: "dict[str, int]" = {}
    real = hel.stream_training_queries

    def spy(hub, pid, **kw):
        qs, stats = real(hub, pid, **kw)
        got[pid] = len(qs)
        return qs, stats

    monkeypatch.setattr(hel, "stream_training_queries", spy)
    srv = _server(tmp_path, monkeypatch)
    srv._hub_client = _PerProjectPagedHub(by_project)
    gpath = tmp_path / "global" / "rl_model_qwen3_0.0.1.pt"

    async def run():
        srv._jobs["j"] = JobState(job_id="j", kind=f"global_{mode}", state="running")
        await srv._run_global_retrain_job("j", mode, gpath, 30, ["pa", "pb", "pc"])
        return srv._jobs["j"]

    job = asyncio.run(run())
    assert job.state == "done", job.message
    assert set(got) == {"pa", "pb", "pc"}
    assert all(n > 0 for n in got.values()), got          # nobody starved
    assert got["pa"] < 16, got                              # the first one is capped
    assert "no training queries from" not in job.message


def test_the_fair_share_never_starts_a_later_load_at_zero():
    from rl_reranker import hub_event_loader as hel

    budget, n = 900, 3
    used = 0
    for left in range(n, 0, -1):
        limit = hel.fair_share_limit(budget, used, left)
        assert limit - used >= budget // n            # at least budget / n each
        used = limit                                  # the load spends all of it
    assert used <= budget
    # an over-full run still gives no negative share
    assert hel.fair_share_limit(100, 150, 2) == 150


def test_a_huge_citation_window_leaves_room_for_the_retrievals():
    """R4-L3 (inside one project): the citation pass may fill at most a
    quarter of the load's budget, so the retrieval pass is never left with
    nothing by a large citation window."""
    from rl_reranker import hub_event_loader as hel

    events = _jsonable([e for pr in _db_pairs(np.random.default_rng(41), 30) for e in pr])
    # what the citations alone retain (a hub holding only them)
    _none, cit = hel.stream_training_queries(
        _StubPagedHub([e for e in events if e["event"] == "citation"]), "pa",
        store=ol.VectorStore(D), profile="qwen3", filter_embedding_source="qwen3",
        memory_budget_bytes=1 << 40)
    cit_bytes = cit["retained_bytes"]
    # a budget the citations alone would fill: the old reader stopped there
    # and read no retrieval at all
    qs, st = hel.stream_training_queries(
        _StubPagedHub(events), "pa", store=ol.VectorStore(D), profile="qwen3",
        filter_embedding_source="qwen3", memory_budget_bytes=int(cit_bytes * 0.9))
    assert st["retrieval_rows"] > 0, st
    assert st["memory_budget_reached"] == 1


def test_the_global_slot_is_recognised_wherever_rl_global_weights_dir_points(
        tmp_path, monkeypatch):
    """R4-L5: the global slot is ``RL_GLOBAL_WEIGHTS_DIR`` (here a temporary
    directory, not ``/data/global``). A project path is not global; a path in
    the slot is, ``..`` escapes are not; and once the global model is loaded
    a second ``rl_use_global`` request does NOT reload it (a reload replaces
    the model and restarts the project's gate on every request)."""
    srv = _server(tmp_path, monkeypatch)
    gdir = tmp_path / "global"
    assert srv._global_weights_dir == gdir
    gpath = gdir / "rl_model_qwen3_0.0.1.pt"
    gpath.parent.mkdir(parents=True)
    with _seeded_init(3, enabled=True):
        RLModel(emb_dim=D, state_path=gpath, device="cpu", embedding_source="qwen3").save()
    project_pt = tmp_path / "project" / "rl_model_qwen3_local.pt"
    srv._state_path = project_pt

    async def run():
        await srv._ensure_global_model_loaded()
        first = srv._rl._rl_model
        state = srv._state_path
        await srv._ensure_global_model_loaded()
        return first, state, srv._rl._rl_model

    first, state, again = asyncio.run(run())
    assert state == gpath and first is not None
    assert again is first  # no reload on the second request
    assert srv._is_global_weights_path(gpath) is True
    assert srv._is_global_weights_path(str(gpath)) is True
    assert srv._is_global_weights_path(project_pt) is False
    assert srv._is_global_weights_path(gdir / ".." / "project" / "x.pt") is False
    assert srv._is_global_weights_path(None) is False


def test_first_global_retrain_seeds_from_the_requesting_projects_newest_checkpoint(
        tmp_path, monkeypatch):
    """F1: with no global model yet, the job starts from the requesting
    project's newest real checkpoint (the writers' ``rl_model_<tag>_<ver>.pt``
    naming), never from a fresh init — and a ``_finetuned`` sibling is not a seed."""
    import os

    from rl_reranker.rl_server import JobState, _global_retrain_seed

    srv = _server(tmp_path, monkeypatch)
    rng = np.random.default_rng(16)
    events = [e for pr in _db_pairs(rng, 16) for e in pr]
    srv._hub_client = _StubPagedHub(_jsonable(events))
    pdir = srv._state_dir / "projects" / "pa"
    pdir.mkdir(parents=True)

    def ckpt(name: str, steps: int, mtime: int) -> Path:
        with _seeded_init(3, enabled=True):
            m = RLModel(emb_dim=D, state_path=pdir / name, device="cpu", embedding_source="qwen3")
        m.record_local_train_steps(steps)
        m.save()
        os.utime(pdir / name, ns=(mtime, mtime))
        return pdir / name

    ckpt("rl_model_qwen3_0.0.1.pt", 5, 1_000)
    newest = ckpt("rl_model_qwen3_local.pt", 7, 2_000)
    ckpt("rl_model_qwen3_local_finetuned.pt", 99, 3_000)
    assert _global_retrain_seed(srv._state_dir, "pa", "qwen3") == newest
    # no project checkpoint -> the base dir's; nothing at all -> None
    assert _global_retrain_seed(tmp_path / "empty", "pz", "qwen3") is None

    gpath = tmp_path / "global" / "rl_model_qwen3_local.pt"

    async def run():
        srv._jobs["j"] = JobState(job_id="j", kind="global_online", state="running")
        await srv._run_global_retrain_job("j", "online", gpath, 30, ["pa"],
                                          seed_project_id="pa")
        return srv._jobs["j"]

    job = asyncio.run(run())
    assert job.state == "done", job.message
    trained = RLModel(emb_dim=D, state_path=gpath, device="cpu", embedding_source="qwen3",
                      arch_version=checkpoint_arch(gpath, "v2"))
    # resumed from the seed's 7 steps, plus one online pass of 16 queries / 4
    assert trained.local_train_steps == 7 + 4


# ─── round-3 review B4-M1: the inverse-propensity correction (owner 2026-12-13) ───

def _ipw_task(shown: "list[str]", cited: str) -> dict:
    """Twelve candidates n0..n11; plain cosine ranks them in index order
    (query e0, node i at angle 0.25 i). ``shown``: what the agent was shown,
    in order (``shown_rank``); ``cited``: the node the answer names."""
    e = np.eye(D, dtype=np.float32)
    nodes = []
    for i in range(12):
        t = f"n{i}"
        nd = {"title": t, "node_type": "concept",
              "n_emb": (np.cos(0.25 * i) * e[0] + np.sin(0.25 * i) * e[1]).tolist(),
              "linked_embs": [], "linked_type_names": []}
        if t in shown:
            nd["shown_rank"] = shown.index(t)
        nodes.append(nd)
    return {"nodes_packed": nodes, "query_emb": e[0].tolist(), "literal_rule": 2, "literal_cited": {cited: True}}


_TITLES12 = [f"n{i}" for i in range(12)]


def _ipw_round(store, monkeypatch, *, n: int, shown: "list[str]", cited: str,
               model_order: "list[str]", served: bool, exposure: "ol.ExposureTable",
               weighted: bool = True) -> "ol.QueryScores":
    """One round of ``n`` identical queries scored by ``score_round``: the
    answer drew on the cited node (target 0.9, the rest 0.3), the model ranks
    by ``model_order``. ``weighted=False``: every weight 1 (scored as if not
    served, then flagged as it was)."""
    targets = {t: (0.9 if t == cited else 0.3) for t in _TITLES12}
    qs = [ol.labelled_query(_ipw_task(shown, cited), store, profile="qwen3", ts_ms=i,
                            targets=targets)[0] for i in range(n)]
    tbl = ol.build_table(qs, store, profile="qwen3", device=torch.device("cpu"))
    rank = {t: float(len(model_order) - j) for j, t in enumerate(model_order)}
    monkeypatch.setattr(ol, "score_samples", lambda _t, _net, sidx, **_kw: np.array(
        [rank.get(_TITLES12[int(i) % 12], -1.0 - int(i) % 12) for i in sidx]))
    sc = ol.score_round(None, tbl, np.full(n, served and weighted), exposure)
    if not weighted:
        sc.served = np.full(n, served)
    return sc


def _ipw_record(monkeypatch, served_model_order: "list[str]", served_shown: "list[str]",
                served_cited: str, *, weighted: bool) -> "ol.PrequentialRecord":
    """400 plain-order queries (the plain order shows cosine's top 3 and the
    agent names n1), then 1,600 the model served."""
    store = ol.VectorStore(D)
    table = ol.ExposureTable()
    rec = ol.PrequentialRecord()
    plain = [f"n{i}" for i in range(12)]
    for r in range(50):
        srv = r >= 12  # 12 rounds x 32 = 384 plain queries, then served
        sc = _ipw_round(store, monkeypatch, n=32,
                        shown=served_shown if srv else ["n0", "n1", "n2"],
                        cited=served_cited if srv else "n1",
                        model_order=served_model_order if srv else plain,
                        served=srv, exposure=table, weighted=weighted)
        rec.append(sc)
        table.add(sc.exposure_counts)
    return rec


def test_the_exposure_table_estimates_plain_show_rates_per_shown_count_and_rank():
    t = ol.ExposureTable()
    assert t.top_k == ol.GATE_EXPOSURE_TOP_K == 10
    # no data: every rank counts as never shown (the floor, conservative)
    np.testing.assert_allclose(t.propensities(), ol.PROPENSITY_FLOOR)
    rank = np.tile(np.arange(11), 100)
    # hook-like plain queries show cosine ranks 0-2 (n = 3) ...
    t.add(t.counts_of(rank, np.full(len(rank), 3), rank < 3, np.zeros(len(rank), bool)))
    # ... and served queries add nothing, whatever they showed
    t.add(t.counts_of(rank, np.full(len(rank), 3), np.isin(rank, [0, 1, 6]),
                      np.ones(len(rank), bool)))
    p = t.propensities()
    assert p[3, 0] == p[3, 2] == pytest.approx(1.0)
    assert p[3, 6] == pytest.approx(ol.PROPENSITY_FLOOR)
    # a shown count never seen gets the rank's pooled rate (all from n = 3)
    assert p[10, 1] == pytest.approx(1.0) and p[10, 7] == pytest.approx(ol.PROPENSITY_FLOOR)
    # MCP-like plain queries show ranks 0-9 (n = 10): their own cell converges
    # to 1 at rank 7 while the hook cell stays at the floor
    t.add(t.counts_of(rank, np.full(len(rank), 10), rank < 10, np.zeros(len(rank), bool)))
    p = t.propensities()
    assert p[10, 7] > 0.9 and p[3, 7] == pytest.approx(ol.PROPENSITY_FLOOR)
    # the table survives a save / load round trip and refuses another shape
    t2 = ol.ExposureTable()
    t2.load_arrays(t.arrays())
    np.testing.assert_array_equal(t2.propensities(), p)
    with pytest.raises(ValueError):
        t2.load_arrays({"exp_seen": np.zeros((2, 11)), "exp_shown": np.zeros((2, 11))})


def test_the_weight_is_per_observation_and_never_above_one():
    """The served policy showed each shown candidate with probability 1, so
    its weight is p_plain(n, r) alone, whatever share of served queries
    promote from that rank; unshown candidates and plain queries weigh 1."""
    p = np.full((11, 11), 0.5)
    p[3, 6] = ol.PROPENSITY_FLOOR
    rank = np.array([0, 6, 8, 6])
    n_shown = np.array([3, 3, 3, 3])
    shown = np.array([True, True, False, True])
    served = np.array([True, True, True, False])
    w = ol.sample_weights(p, rank, n_shown, shown, served)
    np.testing.assert_allclose(w, [0.5, ol.PROPENSITY_FLOOR, 1.0, 1.0])
    assert ol.served_weight_bound() == 1.0 <= rm.IPW_MAX_WEIGHT
    assert ol.served_weight_bound(0.5) == 0.5  # the owner's clip still caps it


def test_score_round_weights_only_what_the_served_model_showed(monkeypatch):
    table = ol.ExposureTable()
    rank = np.tile(np.arange(11), 100)
    table.add(table.counts_of(rank, np.full(len(rank), 3), rank < 3, np.zeros(len(rank), bool)))
    store = ol.VectorStore(D)
    order = ["n6", "n0", "n1"] + [f"n{i}" for i in (2, 3, 4, 5, 7, 8, 9, 10, 11)]
    served = _ipw_round(store, monkeypatch, n=2, shown=["n6", "n0", "n1"], cited="n6",
                        model_order=order, served=True, exposure=table)
    plain = _ipw_round(store, monkeypatch, n=2, shown=["n6", "n0", "n1"], cited="n6",
                       model_order=order, served=False, exposure=table)
    # n6 is cosine rank 7 (stratum 6), inside the top-10 cut: counted, weighted 0.05
    np.testing.assert_allclose(served.mrr_weight, ol.PROPENSITY_FLOOR, rtol=1e-6)
    np.testing.assert_array_equal(plain.mrr_weight, [1.0, 1.0])
    assert served.model.mrr[0] == pytest.approx(1.0) and served.cosine.mrr[0] == pytest.approx(1 / 7)
    # what a round adds to the table: only its plain-order queries
    assert served.exposure_counts.sum() == 0
    assert plain.exposure_counts[0].sum() == 24  # 2 queries x 12 candidates seen
    assert plain.exposure_counts[1, 3, 6] == 2   # n6 shown at stratum 6, n = 3, twice


def test_a_model_confirming_its_own_exposure_is_not_served(monkeypatch):
    """Owner ruling 2026-12-13 red-proof: once served, the model shows n6
    (cosine rank 7, which the plain order never shows) and the agent names
    what it was shown. Unweighted, the record credits the model on both
    halves and it stays served; with the inverse-propensity weights the
    model's own exposure counts for little and it is not."""
    order = ["n6", "n0", "n1"] + [f"n{i}" for i in (2, 3, 4, 5, 7, 8, 9, 10, 11)]
    cfg = ol.OnlineConfig()
    raw = _ipw_record(monkeypatch, order, ["n6", "n0", "n1"], "n6", weighted=False)
    assert ol.gate_decision(raw, 1, cfg, at_ms=0).serve is True  # self-confirmation
    rec = _ipw_record(monkeypatch, order, ["n6", "n0", "n1"], "n6", weighted=True)
    chk = ol.gate_decision(rec, 1, cfg, at_ms=0)
    assert chk.serve is False, chk.reason


def test_a_genuinely_better_model_is_still_served_with_the_weights(monkeypatch):
    """The served model shows the same three nodes the plain order shows,
    but puts the one the agent needs (n1) first: no exposure difference,
    weights 1, the gain is real and the model is served."""
    order = ["n1", "n0"] + [f"n{i}" for i in range(2, 12)]
    rec = _ipw_record(monkeypatch, order, ["n1", "n0", "n2"], "n1", weighted=True)
    assert np.all(rec.column("mrr_w") == pytest.approx(1.0))
    chk = ol.gate_decision(rec, 1, ol.OnlineConfig(), at_ms=0)
    assert chk.serve is True, chk.reason


# ─── round-4 review R4-M1: promotions spread over many cosine ranks ───

def _promotion_round(store, monkeypatch, *, round_no: int, n: int, served: bool,
                     exposure: "ol.ExposureTable", flag_served: bool = True,
                     ) -> "ol.QueryScores":
    """One round of ``n`` queries scored on the REAL round path
    (``compute_round``). Plain order: the agent is shown cosine's top 3 and
    names n1. Served model: on 30% of its queries it promotes ONE node from a
    cosine rank that varies with the query (3..9) to the top, shows it with
    n0 and n1 and the agent names what the model put first; on the rest it
    shows cosine's own top 3 in cosine order and the agent names n1.
    ``flag_served=False`` scores the same stream as if no query had been
    served (every weight 1: the record without any correction)."""
    tasks, orders = [], []
    for j in range(n):
        g = round_no * n + j
        if served and g % 10 < 3:
            promoted = f"n{3 + (g // 10) % 7}"
            shown, cited = [promoted, "n0", "n1"], promoted
            order = [promoted] + [t for t in _TITLES12 if t != promoted]
        else:
            shown, cited, order = ["n0", "n1", "n2"], "n1", list(_TITLES12)
        tasks.append((shown, cited))
        orders.append({t: float(len(order) - i) for i, t in enumerate(order)})
    qs = []
    for i, (shown, cited) in enumerate(tasks):
        targets = {t: (0.9 if t == cited else 0.3) for t in _TITLES12}
        qs.append(ol.labelled_query(_ipw_task(shown, cited), store, profile="qwen3",
                                    ts_ms=round_no * n + i, targets=targets)[0])
    tbl = ol.build_table(qs, store, profile="qwen3", device=torch.device("cpu"))
    monkeypatch.setattr(ol, "score_samples", lambda _t, _net, sidx, **_kw: np.array(
        [orders[int(i) // 12][_TITLES12[int(i) % 12]] for i in sidx]))
    job = ol.RoundJob(generation=0, net=None, opt_state={}, profile="qwen3",
                      device=torch.device("cpu"), train=None, steps=[], fresh=tbl,
                      fresh_served=np.full(n, served and flag_served),
                      exposure=copy.deepcopy(exposure),
                      seed=round_no, cfg=ol.OnlineConfig(), now_ms=round_no)
    return ol.compute_round(job).scores


def test_a_model_confirming_its_own_exposure_from_varied_ranks_is_not_served(monkeypatch):
    """R4-M1 red-proof: the usual self-confirmation is spread out — the
    served model promotes a node on 30% of its queries, each time from a
    different cosine rank (3..9), and the agent names what it was shown.
    A shown-rate averaged over the served queries is then ~4% per rank, at
    the 0.05 floor on both sides, and the weight came out at 1 (no
    correction). Unweighted the record serves this model; the per-observation
    correction must not."""
    store = ol.VectorStore(D)
    table = ol.ExposureTable()
    rec = ol.PrequentialRecord()
    for r in range(50):
        srv = r >= 12  # 384 plain-order queries, then 1,216 the model served
        sc = _promotion_round(store, monkeypatch, round_no=r, n=32, served=srv, exposure=table)
        rec.append(sc)
        table.add(sc.exposure_counts)
    cfg = ol.OnlineConfig()
    # without the correction the model's own exposure qualifies it ...
    unweighted = _promotion_unweighted(monkeypatch)
    assert ol.gate_decision(unweighted, 1, cfg, at_ms=0).serve is True
    # ... with it, the promoted citations count for little and it is not served
    chk = ol.gate_decision(rec, 1, cfg, at_ms=0)
    assert chk.serve is False, chk.reason
    # every promoted citation weighs the floor, on every query it happened
    # on; the served queries that showed cosine's own top 3 keep weight 1
    g = np.arange(len(rec))
    promoted = rec.served & (g % 10 < 3)
    np.testing.assert_allclose(rec.column("mrr_w")[promoted], ol.PROPENSITY_FLOOR, rtol=1e-6)
    np.testing.assert_array_equal(rec.column("mrr_w")[~promoted], 1.0)


def _promotion_unweighted(monkeypatch) -> "ol.PrequentialRecord":
    """The same stream scored with every weight 1 (no query flagged served:
    what the record says without any correction)."""
    store = ol.VectorStore(D)
    rec = ol.PrequentialRecord()
    for r in range(50):
        rec.append(_promotion_round(store, monkeypatch, round_no=r, n=32, served=r >= 12,
                                    exposure=ol.ExposureTable(), flag_served=False))
    return rec
