# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The shard trainer (synthetic shard, CPU) and the evaluation harness math."""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from rl_reranker import bundled_weights as bw  # noqa: E402
from rl_reranker.rl_model import NULL_TYPE_IDX, RLModel, checkpoint_arch  # noqa: E402
from rl_reranker.training import eval_harness as ev  # noqa: E402
from rl_reranker.training import export as ex  # noqa: E402
from rl_reranker.training import shard_trainer as st  # noqa: E402

DIM = 32


def make_synthetic_export(root: Path, *, projects=("pa", "pb", "pc"), n_q=60, n_nodes=6,
                          seed=0, profiles=("qwen3", "arctic")) -> Path:
    """An export directory in the documented format, with a learnable signal."""
    rng = np.random.default_rng(seed)
    root.mkdir(parents=True)
    index = {"format_version": ex.EXPORT_FORMAT_VERSION, "projects": list(projects),
             "task_types": ["pre_bash_kg_search"], "label_regimes": ["answer-window-legacy"],
             "profiles": {}}
    for prof in profiles:
        d = root / prof
        d.mkdir()
        vecs, q_vec, q_proj, q_ts, q_first, q_n = [], [], [], [], [], []
        s = {k: [] for k in ("query", "node_vec", "linked_vec", "linked_type", "node_type",
                             "target", "literal_cited", "cos_qn", "score", "shown_rank")}
        direction = rng.normal(size=DIM)
        for qi in range(n_q * len(projects)):
            q = rng.normal(size=DIM)
            vecs.append(q)
            q_vec.append(len(vecs) - 1)
            q_proj.append(qi % len(projects))
            q_ts.append(1_790_000_000_000 + qi * 3_600_000)
            q_first.append(len(s["query"]))
            q_n.append(n_nodes)
            for j in range(n_nodes):
                n = rng.normal(size=DIM)
                vecs.append(n)
                cos = float(q @ n / np.linalg.norm(q) / np.linalg.norm(n))
                bonus = float(n @ direction > 0)  # learnable beyond cosine
                s["query"].append(qi)
                s["node_vec"].append(len(vecs) - 1)
                s["linked_vec"].append([len(vecs) - 1 if j == 0 else -1] + [-1] * 4)
                s["linked_type"].append([2 if j == 0 else NULL_TYPE_IDX] + [NULL_TYPE_IDX] * 4)
                s["node_type"].append(0 if j % 2 else ex.TYPE_CODE_OTHER)
                s["target"].append(min(1.0, max(0.0, 0.4 + 0.2 * cos + 0.35 * bonus)))
                # the answer names the useful nodes (the usage label learns
                # from these literal citations of shown nodes)
                s["literal_cited"].append(int(bonus))
                s["cos_qn"].append(cos)
                s["score"].append(cos)
                s["shown_rank"].append(j)
        np.save(d / "vectors.npy", np.asarray(vecs, dtype=np.float16))
        nq = len(q_vec)
        np.savez(d / "queries.npz", vec=np.array(q_vec, np.int32),
                 project=np.array(q_proj, np.int16), ts_hour_ms=np.array(q_ts, np.int64),
                 task_type=np.zeros(nq, np.int16), label_regime=np.zeros(nq, np.int16),
                 soft_label=np.zeros(nq, np.int8), weight=np.ones(nq, np.float32),
                 first_sample=np.array(q_first, np.int64), n_samples=np.array(q_n, np.int32))
        np.savez(d / "samples.npz",
                 query=np.array(s["query"], np.int32), node_vec=np.array(s["node_vec"], np.int32),
                 linked_vec=np.array(s["linked_vec"], np.int32),
                 linked_type=np.array(s["linked_type"], np.int8),
                 node_type=np.array(s["node_type"], np.int8),
                 target=np.array(s["target"], np.float32),
                 cos_citation=np.array(s["target"], np.float32),
                 literal_cited=np.array(s["literal_cited"], np.int8),
                 cited=np.ones(len(s["query"]), np.int8),
                 cos_qn=np.array(s["cos_qn"], np.float32), score=np.array(s["score"], np.float32),
                 shown_rank=np.array(s["shown_rank"], np.int16),
                 emb_truncated=np.full(len(s["query"]), -1, np.int8))
        index["profiles"][prof] = {"queries": nq}
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return root


@pytest.fixture()
def shard(tmp_path):
    return make_synthetic_export(tmp_path / "export")


# ─── trainer ───────────────────────────────────────────────────────────


def test_trainer_smoke_learns_and_saves_a_serving_checkpoint(shard, tmp_path):
    data = st.load_training_data([shard], "qwen3", device="cpu")
    splits = st.make_splits(data, "pc", dev_project="pb", purge_hours=0)
    assert set(splits) == {"train", "val", "time_holdout", "project_holdout", "dev"}
    allq = np.concatenate(list(splits.values()))
    assert len(allq) == len(np.unique(allq)) == len(data.q_first)  # disjoint, complete
    assert np.all(data.q_project[splits["project_holdout"]] == data.project_names.index("pc"))
    assert data.q_ts[splits["time_holdout"]].min() >= data.q_ts[splits["val"]].max()
    run = st.train_one(data, splits, lr=1e-3, epochs=3, patience=3, batch_size=64,
                       loss=st.LossConfig(pair=0.5, listwise=0.5),
                       log=lambda m: None)
    assert run.best_epoch >= 1 and math.isfinite(run.best_val_ndcg)
    assert {"dev_ndcg10", "dev_mrr10", "selection_bar_met"} <= set(run.history[-1])
    net = st.new_net(DIM, data.device, 0)
    net.load_state_dict(run.state_dict)
    rep = st.evaluate_holdouts(data, net, splits, "pc")
    assert rep["project_holdout"]["n_queries"] == len(splits["project_holdout"])
    assert set(rep["time_holdout_slices"]) == {"new_cited_nodes", "seen_cited_nodes",
                                               "new_sessions"}
    ckpt = tmp_path / "out" / "qwen3" / "0.9.0" / "rl_model_qwen3_0.9.0.pt"
    sha = st.save_checkpoint(run.state_dict, ckpt, profile="qwen3", version="0.9.0", emb_dim=DIM)
    assert sorted(p.name for p in ckpt.parent.iterdir()) == [ckpt.name]  # nothing beside it
    raw = torch.load(ckpt, map_location="cpu", weights_only=True)
    assert raw["opt_state"]["state"] == {}  # no optimizer moments shipped
    # the server loads a checkpoint with its OWN architecture (v2r here)
    assert checkpoint_arch(ckpt, "v2") == "v2r"
    m = RLModel(emb_dim=DIM, state_path=ckpt, device="cpu", embedding_source="qwen3",
                arch_version=checkpoint_arch(ckpt, "v2"))
    assert (m.weights_version, m.base_weights_version, m.local_train_steps) == ("0.9.0", "0.9.0", 0)
    assert len(sha) == 64


def test_training_is_deterministic_for_a_seed(shard):
    data = st.load_training_data([shard], "qwen3", device="cpu")
    splits = st.make_splits(data, "pc", purge_hours=0)
    a = st.train_one(data, splits, lr=1e-3, epochs=1, batch_size=64, seed=7, log=lambda m: None)
    b = st.train_one(data, splits, lr=1e-3, epochs=1, batch_size=64, seed=7, log=lambda m: None)
    for k in a.state_dict:
        assert torch.equal(a.state_dict[k], b.state_dict[k]), k


def test_linked_slots_are_masked_for_arctic_only(shard):
    for prof, expect_linked in (("qwen3", True), ("arctic", False)):
        data = st.load_training_data([shard], prof, device="cpu")
        idx = torch.arange(len(data.np_target))
        g = torch.Generator().manual_seed(0)
        ent, types, scal = st.build_inputs(data, idx, generator=g)
        has = data.linked_vec[:, 0] >= 0
        filled = ent[:, 2:, :].abs().sum(-1).sum(-1) > 0
        assert bool(filled[has].all()) is expect_linked
        assert not bool(filled[~has].any())
        if not expect_linked:
            assert bool((types[:, 2:] == NULL_TYPE_IDX).all())
            assert bool((scal[:, 2:, :] == 0).all())


def test_other_type_row_is_the_mean_of_the_builtins():
    net = st.new_net(DIM, torch.device("cpu"), 0)
    st.sync_other_type_row(net)
    w = net.type_embs.weight
    assert torch.allclose(w[st.OTHER_TYPE_ROW], w[:6].mean(0))


def test_project_cap_subsamples_the_dominant_project():
    rng = np.random.default_rng(0)
    q = np.arange(1000)
    proj = np.array([0] * 900 + [1] * 100)
    out = st.epoch_queries(q, proj, 0.5, rng)
    share = (proj[out] == 0).mean()
    assert 0.4 < share < 0.6
    assert len(set(out.tolist())) == len(out)


def test_listwise_loss_is_zero_for_a_perfect_order_and_ignores_node_priors():
    tgt = torch.tensor([[0.9], [0.5], [0.1], [0.7], [0.2]])
    qid = torch.tensor([0, 0, 0, 1, 1])
    w = torch.ones_like(tgt)
    assert float(st.within_query_listwise_loss(tgt.clone(), tgt, w, qid)) == pytest.approx(0, abs=1e-6)
    shifted = tgt + torch.tensor([[0.0], [0.0], [0.0], [0.05], [0.05]])  # per-query offset
    assert float(st.within_query_listwise_loss(shifted, tgt, w, qid)) == pytest.approx(0, abs=1e-6)
    wrong = torch.tensor([[0.1], [0.5], [0.9], [0.2], [0.7]])
    assert float(st.within_query_listwise_loss(wrong, tgt, w, qid)) > 0.1


def test_pair_loss_only_counts_pairs_of_the_same_query():
    pred = torch.tensor([[0.5], [0.5], [0.0]])
    tgt = torch.tensor([[0.5], [0.5], [1.0]])  # query 1 is a single node -> no pairs
    w = torch.ones_like(tgt)
    assert float(st.within_query_pair_loss(pred, tgt, w, torch.tensor([0, 0, 1]))) == 0.0


USERS3 = ["u-one", "u-two", "u-three"]


def _ship_fixture(tmp_path, *, users=USERS3, louo_passes=True, kind="global"):
    """Two passing per-profile reports (+ their checkpoints) and, per profile,
    a leave-one-user-out report over ``users``."""
    weights = tmp_path / "weights"
    weights.mkdir(parents=True)
    (weights / bw.MANIFEST_NAME).write_text(json.dumps({"schema_version": 1, "profiles": {
        "qwen3": {"current": None, "versions": {}},
        "arctic": {"current": None, "versions": {}}}}), encoding="utf-8")
    good = _split_report(True)
    reports, louo = {}, {}
    for prof in ("qwen3", "arctic"):
        sd = st.new_net(DIM, torch.device("cpu"), 0).state_dict()
        ck = tmp_path / "out" / prof / "0.9.0" / f"rl_model_{prof}_0.9.0.pt"
        sha = st.save_checkpoint(sd, ck, profile=prof, version="0.9.0", emb_dim=DIM)
        rp = tmp_path / f"report_{prof}.json"
        rp.write_text(json.dumps({"profile": prof, "kind": kind, "users": list(users),
                                  "time_holdout": good, "project_holdout": good,
                                  "decision": {"passes": True},
                                  "checkpoint": {"path": str(ck), "version": "0.9.0",
                                                 "sha256": sha}}), encoding="utf-8")
        reports[prof] = rp
        lp = tmp_path / f"louo_{prof}.json"
        lp.write_text(json.dumps({"profile": prof, "kind": "louo", "users": list(users),
                                  "verdict": {"passes": louo_passes, "users": list(users),
                                              "reasons": [] if louo_passes else ["fold x"]}}))
        louo[prof] = lp
    return weights, reports, louo


def test_ship_requires_both_profiles_passing(tmp_path):
    weights, reports, louo = _ship_fixture(tmp_path)
    with pytest.raises(ValueError, match="ship together"):
        st.ship([reports["qwen3"]], weights, list(louo.values()))
    failing = json.loads(reports["arctic"].read_text())
    failing["time_holdout"] = _split_report(False)  # the bar is recomputed from these
    bad = tmp_path / "bad_arctic.json"
    bad.write_text(json.dumps(failing))
    with pytest.raises(ValueError, match="nothing ships"):
        st.ship([reports["qwen3"], bad], weights, list(louo.values()))
    # a stored "passes" never overrides the recomputed bar
    lying = json.loads(bad.read_text())
    lying["decision"] = {"passes": True}
    bad.write_text(json.dumps(lying))
    with pytest.raises(ValueError, match="unlock bar"):
        st.ship([reports["qwen3"], bad], weights, list(louo.values()))
    assert bw.verify(weights) == {"qwen3": None, "arctic": None}
    st.ship([reports["qwen3"], reports["arctic"]], weights, list(louo.values()))
    assert bw.verify(weights) == {"qwen3": "0.9.0", "arctic": "0.9.0"}


def test_ship_refuses_global_weights_from_one_users_data(tmp_path):
    """Item 2 (owner ruling 2026-11-12, review finding 3): bundled weights are
    global weights; one machine's projects are ONE user's, however many
    projects. Passing the bar is not enough: ship refuses until the data
    spans MIN_GLOBAL_USERS users and a leave-one-USER-out evaluation passes."""
    weights, reports, louo = _ship_fixture(tmp_path, users=["only-me"])
    with pytest.raises(ValueError, match="at least 3 distinct users"):
        st.ship([reports["qwen3"], reports["arctic"]], weights)
    with pytest.raises(ValueError, match="at least 3 distinct users"):
        st.ship([reports["qwen3"], reports["arctic"]], weights, list(louo.values()))
    assert bw.verify(weights) == {"qwen3": None, "arctic": None}
    assert ev.MIN_GLOBAL_USERS == 3


def test_ship_refuses_without_a_passing_leave_one_user_out(tmp_path):
    weights, reports, louo = _ship_fixture(tmp_path / "a")
    with pytest.raises(ValueError, match="leave-one-user-out evaluation; none"):
        st.ship([reports["qwen3"], reports["arctic"]], weights)
    weights, reports, louo = _ship_fixture(tmp_path / "b", louo_passes=False)
    with pytest.raises(ValueError, match="does not pass"):
        st.ship([reports["qwen3"], reports["arctic"]], weights, list(louo.values()))
    # a LOUO over different users is not evidence for this data
    weights, reports, louo = _ship_fixture(tmp_path / "c")
    other = json.loads(louo["qwen3"].read_text())
    other["verdict"]["users"] = ["x", "y", "z"]
    louo["qwen3"].write_text(json.dumps(other))
    with pytest.raises(ValueError, match="evaluate the same data"):
        st.ship([reports["qwen3"], reports["arctic"]], weights, list(louo.values()))
    # a per-project model is never global weights
    weights, reports, louo = _ship_fixture(tmp_path / "d", kind="per_project")
    with pytest.raises(ValueError, match="per-project"):
        st.ship([reports["qwen3"], reports["arctic"]], weights, list(louo.values()))


# ─── the method (2026-12-11): labels, selection, memorisation slices ──


def _task(nodes, cited):
    """A /rl_update-shaped task: ``nodes`` = [(title, shown_rank or None)]."""
    rng = np.random.default_rng(len(nodes) + len(cited))
    packed = []
    for title, rank in nodes:
        nd = {"title": title, "node_type": "concept",
              "n_emb": rng.normal(size=DIM).astype(np.float32).tolist()}
        if rank is not None:
            nd["shown_rank"] = rank
        packed.append(nd)
    return {"nodes_packed": packed, "query_emb": rng.normal(size=DIM).tolist(),
            "cosine_sims": {t: 0.5 for t, _ in nodes},
            "literal_rule": 2, "literal_cited": {t: True for t in cited}}


def _usage_spy(monkeypatch, cfg):
    """Train one batch of three queries under ``cfg``; return the sample
    indices the loss saw and the table."""
    from rl_reranker import objective
    from rl_reranker import online_learning as ol

    store = ol.VectorStore(DIM)
    qs = [ol.labelled_query(t, store, profile="qwen3", ts_ms=i)[0] for i, t in enumerate([
        _task([("A", 0), ("B", 1), ("C", None)], cited=["A", "C"]),  # C cited but unshown
        _task([("D", 0), ("E", None)], cited=["E"]),                 # only an unshown citation
        _task([("F", 0), ("G", 1), ("H", None)], cited=[]),          # no citation
    ])]
    tbl = ol.build_table(qs, store, profile="qwen3", device=torch.device("cpu"))
    seen = {}
    real = objective.build_inputs

    def spy(data, idx, *, generator):
        seen["idx"] = idx.clone()
        return real(data, idx, generator=generator)

    monkeypatch.setattr(objective, "build_inputs", spy)
    net = st.new_net(DIM, torch.device("cpu"), 0)
    loss = objective.batch_loss(net, tbl, torch.arange(len(tbl.np_target)), loss=cfg,
                                generator=torch.Generator().manual_seed(0))
    assert torch.isfinite(loss)
    return seen["idx"].tolist(), tbl


def test_the_usage_label_has_two_kinds_and_never_a_negative_for_an_unshown_node(monkeypatch):
    """Item 3 (review 2026-12-11 finding 4; coordinator 2026-12-11 on the Laya
    data: most citations name a candidate the hook did NOT show). Two label
    kinds: a SHOWN node is labelled 1 if literally cited, else 0 (the
    position-aware part: the agent saw it and did not use it); a candidate
    that was NOT shown but was literally cited is its own kind, labelled
    ``unshown_cited`` (0.5 by default: weaker, because the agent reached it
    outside the shown list). An unshown candidate that was NOT cited was
    never observable and is never a sample — never a negative. The
    answer-cosine target only breaks ties."""
    from rl_reranker import objective

    cfg = objective.LossConfig()  # the default the trainer and the server use
    assert (cfg.label, cfg.pointwise, cfg.listwise) == ("usage", 0.0, 1.0)
    assert cfg.unshown_cited == objective.DEFAULT_UNSHOWN_CITED_LABEL == 0.5
    assert 0 <= cfg.aux < cfg.unshown_cited
    idx, tbl = _usage_spy(monkeypatch, cfg)
    # A, B, C of query 0; D, E of query 1 (E is its only, unshown, citation);
    # nothing of query 2 (no citation) and never the unshown uncited H
    assert idx == [0, 1, 2, 3, 4]
    lab = objective.usage_labels(tbl.literal[idx], tbl.shown[idx],
                                 unshown_cited=cfg.unshown_cited)
    assert lab.tolist() == [1.0, 0.0, 0.5, 0.0, 0.5]
    tgt = lab + cfg.aux * tbl.target[idx]
    # cited shown > cited unshown > shown uncited, whatever the tie signal says
    assert tgt[0] > tgt[2] > tgt[1] and tgt[4] > tgt[3]


def test_the_unshown_cited_kind_can_be_turned_off(monkeypatch):
    """``unshown_cited=0``: shown nodes only, of queries where a SHOWN node
    was cited — query 1 (only an unshown citation) drops out entirely."""
    from rl_reranker import objective

    idx, _tbl = _usage_spy(monkeypatch, objective.LossConfig(unshown_cited=0.0))
    assert idx == [0, 1]  # A and B of the first query, nothing else


@pytest.mark.parametrize("kw", [{"unshown_cited": 1.5}, {"unshown_cited": -0.1},
                                {"aux": 0.6}, {"label": "clicks"}])
def test_loss_config_refuses_labels_that_break_the_ordering(kw):
    """The answer-cosine target is only a tie signal: it must stay below the
    weakest positive label, and the unshown-cited weight is a share of a
    shown citation's."""
    from rl_reranker import objective

    with pytest.raises(ValueError):
        objective.LossConfig(**kw)


def test_epochs_are_selected_by_the_two_legged_bar_not_ndcg_alone(monkeypatch, tmp_path):
    """Item 3 (review finding 6): epoch 1 has the best validation NDCG but
    loses the cited node; epoch 2 clears +2% NDCG AND keeps the cited node's
    MRR. Selection by NDCG alone picked epoch 1."""
    from rl_reranker import ranking_metrics as rm

    root = make_synthetic_export(tmp_path / "x", n_q=40)
    data = st.load_training_data([root], "qwen3", device="cpu")
    splits = st.make_splits(data, "pc", purge_hours=0)
    script = iter([
        {"ndcg": 0.90, "cos_ndcg": 0.80, "mrr": 0.30, "cos_mrr": 0.50},  # NDCG up, cited node lost
        {"ndcg": 0.85, "cos_ndcg": 0.80, "mrr": 0.55, "cos_mrr": 0.50},  # both legs
    ])
    monkeypatch.setattr(st, "split_metrics", lambda *a, **k: next(script))
    run = st.train_one(data, splits, lr=1e-3, epochs=2, patience=5, batch_size=64,
                       log=lambda m: None)
    assert run.best_epoch == 2 and run.selection_bar_met
    assert run.best_val_ndcg == pytest.approx(0.85)
    assert [h["selection_bar_met"] for h in run.history] == [False, True]
    assert rm.selection_key(0.85, 0.80, 0.55, 0.50) > rm.selection_key(0.90, 0.80, 0.30, 0.50)
    assert rm.selection_key(0.90, 0.80, float("nan"), float("nan"))[:2] == (0, 0)


def test_memorisation_slices_split_new_from_seen_cited_nodes(shard):
    """Item 3 (review §5.3): the report shows the time hold-out on queries
    whose cited nodes were never cited in training (new) vs. ones that were
    (seen), and on sessions never seen in training."""
    data = st.load_training_data([shard], "qwen3", device="cpu")
    splits = st.make_splits(data, "pc", purge_hours=0)
    test_q = splits["time_holdout"]
    sl = st.memorisation_slices(data, splits["train"], test_q)
    citing = [int(q) for q in test_q
              if data.np_literal[data.q_first[q]:data.q_first[q] + data.q_count[q]].any()]
    # every synthetic node vector is new: nothing cited in training reappears
    assert sorted(sl["new_cited_nodes"].tolist()) == sorted(citing) and not len(sl["seen_cited_nodes"])
    # make one test query cite a node that a training query cited
    tr_q = next(int(q) for q in splits["train"]
                if data.np_literal[data.q_first[q]:data.q_first[q] + data.q_count[q]].any())
    lo = int(data.q_first[tr_q])
    j = lo + int(np.flatnonzero(data.np_literal[lo:lo + data.q_count[tr_q]])[0])
    t0 = citing[0]
    k = int(data.q_first[t0]) + int(np.flatnonzero(
        data.np_literal[data.q_first[t0]:data.q_first[t0] + data.q_count[t0]])[0])
    data.np_node_vec[k] = data.np_node_vec[j]
    sl = st.memorisation_slices(data, splits["train"], test_q)
    assert sl["seen_cited_nodes"].tolist() == [t0] and t0 not in sl["new_cited_nodes"].tolist()
    # sessions: a format-1 style export has none -> no new-session slice
    assert not len(sl["new_sessions"])
    data.q_session[:] = np.arange(len(data.q_session))  # every query its own session
    sl = st.memorisation_slices(data, splits["train"], test_q)
    assert sorted(sl["new_sessions"].tolist()) == sorted(test_q.tolist())


def test_load_marks_shown_nodes_and_falls_back_to_the_search_order(shard):
    data = st.load_training_data([shard], "qwen3", device="cpu")
    assert data.np_shown.all()  # every synthetic node carries a shown_rank
    sr = np.array([-1, -1, -1, 0, -1], dtype=np.int32)
    score = np.array([0.1, 0.9, 0.5, 0.2, 0.3], dtype=np.float32)
    first, count = np.array([0, 3]), np.array([3, 2])
    m = st.shown_mask(sr, score, first, count)
    # query 0 logged no shown_rank: its first K by search score (all 3, K = 10)
    assert m.tolist() == [True, True, True, True, False]


# ─── eval harness math ────────────────────────────────────────────────


def test_ndcg_on_a_known_ranking():
    scores = np.array([3.0, 2.0, 1.0])
    gains = np.array([0.0, 0.5, 1.0])
    dcg = 0.5 / math.log2(3) + 1.0 / math.log2(4)
    idcg = 1.0 + 0.5 / math.log2(3)
    assert ev.ndcg_at_k(scores, gains, 10) == pytest.approx(dcg / idcg)
    assert ev.ndcg_at_k(-scores, gains, 10) == pytest.approx(1.0)
    assert ev.ndcg_at_k(scores, gains, 1) == pytest.approx(0.0)
    assert ev.ndcg_at_k(scores, np.zeros(3), 10) is None


def test_ties_keep_logged_order():
    assert ev.ndcg_at_k(np.zeros(3), np.array([1.0, 0.0, 0.0]), 1) == 1.0
    assert ev.ndcg_at_k(np.zeros(3), np.array([0.0, 1.0, 0.0]), 1) == 0.0


def test_mrr_and_recall():
    s = np.array([3.0, 2.0, 1.0, 0.0])
    rel = np.array([False, True, False, True])
    assert ev.mrr_at_k(s, rel, 10) == pytest.approx(0.5)
    assert ev.mrr_at_k(s, rel, 1) == 0.0
    assert ev.recall_at_k(s, rel, 2) == pytest.approx(0.5)
    assert ev.recall_at_k(s, rel, 10) == pytest.approx(1.0)
    assert ev.mrr_at_k(s, np.zeros(4, bool), 10) is None


def _split_report(model_better: bool, n=600, proj_names=("p0", "p1")):
    rng = np.random.default_rng(1)
    first = np.arange(n) * 4
    count = np.full(n, 4)
    gains = rng.random(n * 4)
    good = gains + rng.normal(0, 0.05, n * 4)
    bad = rng.random(n * 4)
    return ev.evaluate_split(
        model_scores=good if model_better else bad, cosine_scores=bad if model_better else good,
        gains=gains, relevant=gains > 0.8, first=first, count=count,
        project=np.arange(n) % 2, task_type=np.zeros(n, int),
        project_names=list(proj_names), task_type_names=["t"], n_boot=200,
    )


def test_ship_decision_applies_the_bar():
    good = _split_report(True)
    bad = _split_report(False)
    assert good["overall"]["ndcg"]["rel_gain"] > 0.02
    lo, hi = good["overall"]["ndcg"]["rel_gain_ci95"]
    assert lo <= good["overall"]["ndcg"]["rel_gain"] <= hi
    assert ev.ship_decision(good, good)["passes"] is True
    d = ev.ship_decision(good, bad)
    assert d["passes"] is False and any("project hold-out" in r for r in d["reasons"])
    # a single judged project worse than cosine blocks, even with a good overall
    mixed = json.loads(json.dumps(good))
    mixed["per_project_ndcg"]["p1"].update(model=0.1, cosine=0.2, worse_than_cosine=True)
    assert ev.ship_decision(mixed, good)["passes"] is False
    md = ev.render_markdown([{
        "profile": "qwen3", "holdout_project": "p1", "decision": d,
        "training": {"n_train_queries": 1, "best_lr": 1e-4, "epochs_run": 1, "runtime_s": 1.0},
        "time_holdout": good, "project_holdout": bad}])
    assert "does not pass" in md and "p1" in md


def _with_mrr(rep, model, cosine):
    out = json.loads(json.dumps(rep))
    out["overall"]["mrr"].update(model=model, cosine=cosine)
    return out


def test_ship_decision_refuses_an_ndcg_gain_that_loses_the_cited_node():
    """Item 1 (review 2026-12-11 finding 1): the owner's bar has two legs. A
    model that clears +2% NDCG on both hold-outs but ranks the literally
    cited node lower than cosine (the centrality failure) must not pass."""
    good = _split_report(True)
    assert good["overall"]["ndcg"]["rel_gain"] > 0.02
    loses = _with_mrr(good, 0.30, 0.45)
    d = ev.ship_decision(loses, good)
    assert d["passes"] is False
    assert any("time hold-out: cited-node MRR@10" in r for r in d["reasons"]), d["reasons"]
    d = ev.ship_decision(good, loses)
    assert d["passes"] is False
    assert any("project hold-out: cited-node MRR@10" in r for r in d["reasons"]), d["reasons"]
    # no citing query at all: the MRR leg cannot be shown
    none = json.loads(json.dumps(good))
    none["overall"]["mrr"]["n_queries"] = 0
    assert ev.ship_decision(none, good)["passes"] is False


def test_a_split_below_the_gate_minimums_fails_instead_of_passing_on_noise():
    """Coordinator 2026-12-11: the 300 / 50 minimums are never lowered; a
    split that cannot reach them is reported as failing. A 150-query time
    hold-out with a clear NDCG gain passed before (NDCG only, no minimum)."""
    good = _split_report(True)
    small = _split_report(True, n=150)
    assert small["overall"]["ndcg"]["rel_gain"] > 0.02
    assert small["overall"]["mrr"]["model"] >= small["overall"]["mrr"]["cosine"]
    d = ev.ship_decision(small, good)
    assert d["passes"] is False
    assert any("only 150 evaluated queries" in r for r in d["reasons"]), d["reasons"]
    few_cited = json.loads(json.dumps(good))
    few_cited["overall"]["mrr"]["n_queries"] = ev.MIN_SPLIT_CITED_QUERIES - 1
    d = ev.ship_decision(good, few_cited)
    assert d["passes"] is False
    assert any("queries cite a node" in r for r in d["reasons"]), d["reasons"]
    assert (ev.MIN_SPLIT_QUERIES, ev.MIN_SPLIT_CITED_QUERIES) == (300, 50)


def _tie_report(*, mrr_shift: float = 0.0, n: int = 600):
    """A model that clearly gains NDCG but ranks the cited node exactly where
    cosine does (each citing query: the cited node first for both rankers),
    optionally ``mrr_shift`` lower on every citing query."""
    rng = np.random.default_rng(3)
    first = np.arange(n) * 4
    count = np.full(n, 4)
    gains = rng.random(n * 4)
    relevant = np.zeros(n * 4, bool)
    relevant[first] = True                       # sample 0 of each query is cited
    cos = rng.random(n * 4)
    cos[first] = 10.0                            # cosine ranks the cited node 1st
    model = gains + rng.normal(0, 0.05, n * 4)   # a better NDCG ranking
    model[first] = 10.0                          # ... that keeps the cited node 1st
    if mrr_shift:
        # put another node above the cited one on a share of the queries
        # (MRR 1 -> 0.5): the mean drops by about ``mrr_shift``
        drop = rng.random(n) < 2 * mrr_shift
        model[first[drop] + 1] = 20.0
    return ev.evaluate_split(
        model_scores=model, cosine_scores=cos, gains=gains, relevant=relevant,
        first=first, count=count, project=np.arange(n) % 2, task_type=np.zeros(n, int),
        project_names=["p0", "p1"], task_type_names=["t"], n_boot=100,
    )


def test_a_tie_on_the_cited_mrr_with_an_ndcg_gain_ships():
    """Owner ruling 2026-12-13 (review B4-M2): the MRR leg is non-inferiority,
    the same rule offline as live. A model whose cited-node MRR equals
    cosine's and whose NDCG clears the bar passes (it did only by the point
    rule ``model >= cosine`` before; now by confident non-inferiority)."""
    tie = _tie_report()
    assert tie["overall"]["mrr"]["model"] == tie["overall"]["mrr"]["cosine"] == 1.0
    assert tie["overall"]["ndcg"]["rel_gain"] > 0.02
    assert tie["overall"]["mrr"]["noninferiority_e"] >= 10.0
    assert tie["overall"]["mrr"]["margin"] == ev.MRR_NONINFERIORITY_MARGIN == 0.01
    d = ev.ship_decision(tie, tie)
    assert d["passes"] is True, d["reasons"]
    assert d["legs"] == ["ndcg_rel_gain", "cited_mrr_noninferior"]


def test_a_cited_mrr_drop_beyond_the_margin_does_not_ship():
    drop = _tie_report(mrr_shift=0.05)  # ~10% of citing queries lose 0.5: about -0.05
    m = drop["overall"]["mrr"]
    assert m["model"] < m["cosine"] - ev.MRR_NONINFERIORITY_MARGIN
    d = ev.ship_decision(drop, _tie_report())
    assert d["passes"] is False
    assert any("by more than the margin 0.01" in r for r in d["reasons"]), d["reasons"]
    # a point estimate inside the margin but without the evidence fails too
    weak = json.loads(json.dumps(_tie_report()))
    weak["overall"]["mrr"]["noninferiority_e"] = 3.0
    d = ev.ship_decision(weak, _tie_report())
    assert d["passes"] is False and any("evidence that the cited-node MRR" in r
                                        for r in d["reasons"]), d["reasons"]
    # a report made before the rule (no evidence recorded) is not trusted
    old = json.loads(json.dumps(_tie_report()))
    del old["overall"]["mrr"]["noninferiority_e"]
    assert ev.ship_decision(old, _tie_report())["passes"] is False


def test_checkpoint_selection_keeps_a_cited_mrr_within_the_margin():
    import rl_reranker.ranking_metrics as rm

    assert rm.selection_key(0.85, 0.80, 0.495, 0.50)[:2] == (1, 1)   # within 0.01
    assert rm.selection_key(0.85, 0.80, 0.48, 0.50)[:2] == (0, 0)    # beyond it


def test_ship_decision_refuses_a_judged_project_that_loses_the_cited_node():
    good = _split_report(True)
    rows = good["per_project_mrr"]
    assert set(rows) == {"p0", "p1"} and all("judged" in r for r in rows.values())
    bad = json.loads(json.dumps(good))
    bad["per_project_mrr"]["p1"].update(model=0.2, cosine=0.4, judged=True,
                                        worse_than_cosine=True)
    d = ev.ship_decision(bad, good)
    assert d["passes"] is False and any("project p1 cited-node MRR" in r for r in d["reasons"])
    # a report made before the MRR leg (no per-project MRR rows) is not trusted
    old = json.loads(json.dumps(good))
    del old["per_project_mrr"]
    assert ev.ship_decision(old, good)["passes"] is False


# ─── round-4 review R4-L4 / R4-M1: one rule offline and live ──────────


def test_the_offline_ndcg_leg_needs_the_live_gates_evidence():
    """R4-L4: offline used the NDCG point estimate while the live gate needs
    the anytime-valid e-value. A split whose point gain clears +2% but whose
    evidence does not reach 10 must not ship, and a report made before the
    rule (no evidence) is not trusted."""
    good = _split_report(True)
    nd = good["overall"]["ndcg"]
    assert nd["gain_e"] >= 10.0 and nd["gain_e_bar"] == ev.UNLOCK_MIN_REL_GAIN
    assert ev.ship_decision(good, good)["passes"] is True
    weak = json.loads(json.dumps(good))
    weak["overall"]["ndcg"]["gain_e"] = 4.0
    d = ev.ship_decision(weak, good)
    assert d["passes"] is False
    assert any("evidence that the NDCG@10 gain is at least 2.0%" in r for r in d["reasons"]), \
        d["reasons"]
    old = json.loads(json.dumps(good))
    del old["overall"]["ndcg"]["gain_e"]
    d = ev.ship_decision(old, good)
    assert d["passes"] is False and any("no NDCG@10 gain evidence" in r for r in d["reasons"])


def test_a_noisy_ndcg_gain_above_the_bar_fails_offline_on_the_evidence():
    """R4-L4 red-proof: a point estimate well above +2% on a noisy split (the
    model wins 55% of 320 queries outright and loses the rest) shipped before
    on the point estimate alone; its anytime-valid evidence is ~3 of the 10
    the live gate needs, so it no longer ships. (Its cited-node MRR ties
    cosine on all 320 citing queries — below the ~460 such a tie needs for
    its own evidence, R4-L4's disclosed time-to-serve.)"""
    rng = np.random.default_rng(1)
    n, c = 320, 6
    first = np.arange(n) * c
    count = np.full(n, c)
    gains = rng.random(n * c)
    gains[first] = 0.0
    win = np.repeat(rng.random(n) < 0.55, c)
    model = np.where(win, gains, -gains)
    cos = np.where(win, -gains, gains)
    relevant = np.zeros(n * c, bool)
    relevant[first] = True
    model[first] = cos[first] = 10.0  # the cited node first for both
    rep = ev.evaluate_split(model_scores=model, cosine_scores=cos, gains=gains,
                            relevant=relevant, first=first, count=count,
                            project=np.zeros(n, int), task_type=np.zeros(n, int),
                            project_names=["p0"], task_type_names=["t"], n_boot=50)
    nd = rep["overall"]["ndcg"]
    assert nd["rel_gain"] > 0.04 and nd["gain_e"] < 10.0, nd
    reasons = ev.split_bar_reasons("time hold-out", rep)
    assert any("evidence that the NDCG@10 gain is at least 2.0%" in r and "point estimate 4.37%" in r
               for r in reasons), reasons
    assert any("cited-node MRR@10 is not below" in r for r in reasons), reasons


def _served_export(tmp_path):
    """The synthetic export with exposure: plain-order queries (every second
    one) show cosine's top 3; the others were answered by a served model
    that showed cosine's ranks 0, 1 and 4 (``rl_used`` = 1)."""
    root = make_synthetic_export(tmp_path / "export", profiles=("qwen3",))
    d = root / "qwen3"
    q = dict(np.load(d / "queries.npz"))
    s = dict(np.load(d / "samples.npz"))
    nq = len(q["vec"])
    q["rl_used"] = (np.arange(nq) % 2).astype(np.int8)
    shown_rank = np.full(len(s["query"]), -1, np.int16)
    for i in range(nq):
        lo, c = int(q["first_sample"][i]), int(q["n_samples"][i])
        order = np.argsort(-s["score"][lo:lo + c], kind="stable")
        picks = order[[0, 1, 4]] if q["rl_used"][i] == 1 else order[:3]
        shown_rank[lo + picks] = np.arange(3)
    s["shown_rank"] = shown_rank
    np.savez(d / "queries.npz", **q)
    np.savez(d / "samples.npz", **s)
    return root


def test_offline_weights_served_queries_by_the_live_rule(tmp_path):
    """R4-M1 "offline and live use the same rule": the offline evaluation
    weights the queries a served model answered with exactly
    ``exposure.sample_weights`` over the project's plain-order exposure."""
    from rl_reranker import exposure as xp

    data = st.load_training_data([_served_export(tmp_path)], "qwen3", device="cpu")
    assert set(np.unique(data.q_rl_used)) == {0, 1}
    qids = np.arange(len(data.q_first))
    sidx, first, count = st._split_arrays(data, qids)
    cos = st.cosine_scores(data, sidx)
    w, served, modes = st.exposure_weights(data, qids, sidx, first, count, cos)
    assert w is not None and served.sum() == len(qids) // 2
    assert set(modes.values()) == {"transductive"}
    rank, n_shown = xp.exposure_strata(cos, data.np_shown[sidx], first, count)
    srv_s = np.repeat(served, count)
    hit = srv_s & data.np_shown[sidx]
    # the promoted node (cosine rank 4, never shown by the plain order): floor
    np.testing.assert_allclose(w[hit & (rank == 4)], xp.PROPENSITY_FLOOR)
    # what the plain order shows too (ranks 0, 1), and everything else: 1
    np.testing.assert_allclose(w[hit & (rank < 2)], 1.0)
    np.testing.assert_allclose(w[~hit], 1.0)
    # the evaluation report goes through the same weights: it counts the
    # served queries, and its MRR evidence is the weighted one
    net = st.new_net(DIM, data.device, 0)
    rep = st._evaluate_qids(data, net, qids, n_boot=20)
    assert rep["n_served_queries"] == served.sum()
    unweighted = ev.evaluate_split(
        model_scores=st.score_samples(data, net, sidx), cosine_scores=cos,
        gains=data.np_target[sidx], relevant=data.np_literal[sidx] > 0, first=first,
        count=count, project=data.q_project[qids], task_type=data.q_task_type[qids],
        project_names=data.project_names, task_type_names=data.task_type_names, n_boot=20)
    assert unweighted["n_served_queries"] == 0
    assert rep["overall"]["ndcg"]["model"] != unweighted["overall"]["ndcg"]["model"]


def test_offline_exposure_table_excludes_the_evaluated_queries(tmp_path):
    """R4 B-1: the table is prior evidence, not the queries being scored.

    If no plain query remains outside the evaluated set, the conservative
    transductive fallback is explicit in both the returned modes and report.
    """
    data = st.load_training_data([_served_export(tmp_path)], "qwen3", device="cpu")
    project_zero = np.flatnonzero(data.q_project == 0)
    qids = project_zero[-20:]  # ten served + ten plain; earlier plain rows remain
    # Give the evaluated plain rows a different exposure pattern: including
    # them would estimate a non-floor propensity for cosine rank 4.
    all_cos = st.cosine_scores(data, np.arange(len(data.np_target)))
    for plain in qids[data.q_rl_used[qids] != 1]:
        lo, n = int(data.q_first[plain]), int(data.q_count[plain])
        data.np_shown[lo:lo + n] = False
        order = np.argsort(-all_cos[lo:lo + n], kind="stable")
        data.np_shown[lo + order[[0, 1, 4]]] = True
    sidx, first, count = st._split_arrays(data, qids)
    cos = st.cosine_scores(data, sidx)
    w, served, modes = st.exposure_weights(data, qids, sidx, first, count, cos)
    assert w is not None and served.sum() == 10
    assert modes == {"pa": "held_out"}

    all_qids = np.arange(len(data.q_first))
    all_sidx, all_first, all_count = st._split_arrays(data, all_qids)
    all_w, _all_served, fallback = st.exposure_weights(
        data, all_qids, all_sidx, all_first, all_count,
        st.cosine_scores(data, all_sidx))
    assert all_w is not None and set(fallback.values()) == {"transductive"}
    assert not np.allclose(w, all_w[sidx])

    net = st.new_net(DIM, data.device, 0)
    rep = st._evaluate_qids(data, net, qids, n_boot=20)
    assert rep["n_served_queries"] == served.sum()
    assert rep["exposure_table"] == modes
    assert rep["overall"]["ndcg"]["gain_e"] is not None


def _reshow_rank4(data, rows, all_cos) -> None:
    """Make the plain queries ``rows`` show cosine ranks 0, 1 and 4 — an
    exposure that, if counted, lifts rank 4 off the propensity floor."""
    for plain in rows:
        lo, n = int(data.q_first[plain]), int(data.q_count[plain])
        data.np_shown[lo:lo + n] = False
        order = np.argsort(-all_cos[lo:lo + n], kind="stable")
        data.np_shown[lo + order[[0, 1, 4]]] = True


def test_offline_exposure_table_uses_only_strictly_earlier_plain_queries(tmp_path):
    """Final review R1: "prior evidence" means EARLIER, not merely outside
    the evaluated set. Changing the exposure of plain queries LATER than the
    evaluated ones leaves every weight as it was; changing the earlier ones
    does not."""
    data = st.load_training_data([_served_export(tmp_path)], "qwen3", device="cpu")
    project_zero = np.flatnonzero(data.q_project == 0)
    qids = project_zero[20:40]  # plain rows exist before AND after
    first_ts = data.q_ts[qids].min()
    plain_zero = project_zero[data.q_rl_used[project_zero] != 1]
    later = plain_zero[data.q_ts[plain_zero] > data.q_ts[qids].max()]
    earlier = plain_zero[data.q_ts[plain_zero] < first_ts]
    assert later.size and earlier.size
    all_cos = st.cosine_scores(data, np.arange(len(data.np_target)))
    sidx, first, count = st._split_arrays(data, qids)
    cos = st.cosine_scores(data, sidx)

    w0, _served, modes = st.exposure_weights(data, qids, sidx, first, count, cos)
    assert w0 is not None and modes == {"pa": "held_out"}

    _reshow_rank4(data, later, all_cos)
    w_later, _s, _m = st.exposure_weights(data, qids, sidx, first, count, cos)
    assert w_later is not None
    np.testing.assert_array_equal(w_later, w0)  # a later query is not evidence

    _reshow_rank4(data, earlier, all_cos)
    w_earlier, _s, _m = st.exposure_weights(data, qids, sidx, first, count, cos)
    assert w_earlier is not None and not np.allclose(w_earlier, w0)


def test_a_transductive_table_withholds_the_e_values(tmp_path):
    """Final review R1: the earliest queries have no earlier plain evidence;
    the table falls back to all plain queries (the scored ones included), so
    the report keeps its point estimates but carries NO e-value — and the
    bar names why instead of reading a number it cannot trust."""
    data = st.load_training_data([_served_export(tmp_path)], "qwen3", device="cpu")
    qids = np.flatnonzero(data.q_project == 0)[:20]
    net = st.new_net(DIM, data.device, 0)
    rep = st._evaluate_qids(data, net, qids, n_boot=20)
    assert rep["exposure_table"] == {"pa": "transductive"}
    assert rep["overall"]["ndcg"]["gain_e"] is None
    assert rep["overall"]["mrr"]["noninferiority_e"] is None
    assert rep["overall"]["ndcg"]["rel_gain"] is not None
    # Even a point estimate far above the bar does not pass on withheld evidence.
    rep["overall"]["ndcg"]["rel_gain"] = 1.0
    reasons = ev.split_bar_reasons("time_holdout", rep)
    assert any("NDCG" in r and "transductive" in r for r in reasons), reasons


def test_an_export_without_rl_used_is_all_plain(shard):
    data = st.load_training_data([shard], "qwen3", device="cpu")
    assert np.all(data.q_rl_used == -1)
    qids = np.arange(len(data.q_first))
    sidx, first, count = st._split_arrays(data, qids)
    w, served, modes = st.exposure_weights(data, qids, sidx, first, count,
                                           st.cosine_scores(data, sidx))
    assert w is None and not served.any() and modes == {}


def test_offline_mrr_counts_only_citations_in_plain_cosine_top_k(tmp_path):
    """Offline and live apply ONE MRR rule (owner: "keep cosine top-10"): a
    literal citation counts only when plain cosine ranks the node in its top
    ``GATE_EXPOSURE_TOP_K``. A split with queries whose only cited node sits
    below cosine's top 10 must give the same cited-node MRR statistics
    offline (``split_metrics`` / ``_evaluate_qids``) as the live gate's
    relevance (``online_learning.exposure_matched_citations``)."""
    from types import SimpleNamespace

    from rl_reranker import online_learning as ol
    from rl_reranker.ranking_metrics import GATE_EXPOSURE_TOP_K, nan_mean

    data = st.load_training_data(
        [make_synthetic_export(tmp_path / "export", n_nodes=14, profiles=("qwen3",))],
        "qwen3", device="cpu")
    qids = np.arange(len(data.q_first))
    sidx, first, count = st._split_arrays(data, qids)
    cos = st.cosine_scores(data, sidx)
    rank = np.zeros(len(sidx), dtype=np.int64)
    for f, c in zip(first, count):
        rank[f + np.argsort(-cos[f:f + c], kind="stable")] = np.arange(c)
    # every third query: the answer names only cosine's LAST candidate (rank 13)
    for i in range(0, len(qids), 3):
        f, c = int(first[i]), int(count[i])
        data.np_literal[sidx[f:f + c]] = (rank[f:f + c] == c - 1).astype(data.np_literal.dtype)
    literal = data.np_literal[sidx] > 0
    outside_only = [i for i, (f, c) in enumerate(zip(first, count))
                    if literal[f:f + c].any()
                    and not (literal[f:f + c] & (rank[f:f + c] < GATE_EXPOSURE_TOP_K)).any()]
    assert outside_only, "the split needs a query whose only citation is below cosine's top 10"

    net = st.new_net(DIM, data.device, 0)
    model = st.score_samples(data, net, sidx)
    live_rel = ol.exposure_matched_citations(
        SimpleNamespace(np_literal=literal, first=first, count=count), cos)
    gains = data.np_target[sidx]
    live_m = ev.per_query_metrics(model, gains, live_rel, first, count)
    live_c = ev.per_query_metrics(cos, gains, live_rel, first, count)
    assert np.all(np.isnan(live_c.mrr[outside_only]))  # live: not a citing query

    off = st.split_metrics(data, net, qids)
    assert off["mrr"] == pytest.approx(nan_mean(live_m.mrr))
    assert off["cos_mrr"] == pytest.approx(nan_mean(live_c.mrr))
    rep = st._evaluate_qids(data, net, qids, n_boot=20)["overall"]["mrr"]
    assert rep["n_queries"] == int((~np.isnan(live_c.mrr)).sum())
    assert rep["cosine"] == pytest.approx(round(nan_mean(live_c.mrr), 5))
    assert rep["model"] == pytest.approx(round(nan_mean(live_m.mrr), 5))


@pytest.mark.parametrize("extra, split, why", [
    # 60 queries of one project span 7.5 days; the time hold-out starts 27 h
    # after the validation split does.
    (["--purge-hours", "168"], "train", "168 h older"),
    (["--purge-hours", "24", "--val", "0.05"], "val", "24 h older"),
    (["--purge-hours", "0", "--val", "0.001"], "val", "less than one query"),
    (["--purge-hours", "0", "--select-on", "dev"], "dev", "--dev-project"),
])
def test_an_empty_split_is_a_plain_refusal(shard, tmp_path, capsys, extra, split, why):
    rc = st.main(["train", "--data", str(shard), "--profile", "qwen3", "--out",
                  str(tmp_path / "out"), "--version", "0.0.1", "--device", "cpu",
                  "--lrs", "1e-3", "--epochs", "1", "--per-project", "pa", *extra])
    err = capsys.readouterr().err
    assert rc == 2
    assert err.startswith("train: project pa: ") and f"the '{split}' split is empty" in err
    assert why in err
    assert not (tmp_path / "out").exists()
