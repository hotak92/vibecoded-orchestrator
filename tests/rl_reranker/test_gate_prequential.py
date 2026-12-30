# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The serving gate judges the CUMULATIVE PREQUENTIAL record (v0.2.106).

Owner ruling 2026-11-12 (after the rlgate2 study): a project's model is served
only while its record — every query scored, at the first round after it
arrived, by the model in place at that round, before that model trained on
it — shows, with anytime-valid evidence (one betting e-process per half of
the bar, both at >= 1 / 0.10; method fix 2026-12-11 replaced an
alpha-spending normal approximation whose stated budget heavy-tailed losses
broke), that (a) the NDCG@10 gain over plain cosine is >= +2% AND (b) the
cited node's MRR@10 is not below cosine's by more than 0.01 (non-inferiority,
owner ruling 2026-12-13). The held-out window it replaces,
re-tested every round, passed on lucky windows whose gain the following
queries did not show.

The streams here run through the REAL learner (``ProjectLearner``: ingest,
rounds, the gate, persistence) with the per-query metrics fixed at the metric
layer: each event's query vector carries its stream index, the two scorers
return that index, and ``per_query_metrics`` returns the stream's chosen
values for it. That is the path both the windowed gate and this one take
(``score_samples`` / ``cosine_scores`` / ``per_query_metrics`` are module
globals of ``online_learning`` in both), so the lucky-window and the
consistent-model streams are a red-proof against the windowed gate as well
as a specification of this one.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from rl_reranker import online_learning as ol  # noqa: E402
from rl_reranker import ranking_metrics as rm  # noqa: E402
from rl_reranker.rl_model import RLModel  # noqa: E402
from rl_reranker.rl_server import _seeded_init  # noqa: E402

D = 8
N_NODES = 4


def _model(tmp_path: Path, name: str = "m") -> RLModel:
    with _seeded_init(7, enabled=True):
        return RLModel(emb_dim=D, state_path=tmp_path / name / "rl_model_qwen3_local.pt",
                       device="cpu", embedding_source="qwen3")


def _event(idx: int, cites: bool) -> dict:
    """Event ``idx``: its query vector carries ``idx`` exactly (two float16
    integers), its nodes are arbitrary; it cites node 0 when ``cites``."""
    rng = np.random.default_rng(idx)
    q = np.zeros(D, dtype=np.float32)
    q[0], q[1], q[2] = idx // 1024, idx % 1024, 1.0
    nodes = []
    for i in range(N_NODES):
        v = rng.normal(size=D).astype(np.float32)
        nodes.append({"title": f"n{i}", "node_type": "concept", "n_emb": v.tolist(),
                      "linked_embs": [], "linked_type_names": []})
    return {"nodes_packed": nodes, "query_emb": q.tolist(),
            "cosine_sims": {f"n{i}": 0.9 - 0.1 * i for i in range(N_NODES)},
            "literal_rule": 2, "literal_cited": {"n0": True} if cites else {},
            "cross_encoder_cited": None}


class Stream:
    """Per-query metrics chosen by the test: ``ndcg[i]`` / ``mrr[i]`` for the
    model and for plain cosine (NaN MRR = the query cites nothing)."""

    def __init__(self, m_ndcg, c_ndcg, m_mrr, c_mrr):
        self.m_ndcg, self.c_ndcg = np.asarray(m_ndcg), np.asarray(c_ndcg)
        self.m_mrr, self.c_mrr = np.asarray(m_mrr), np.asarray(c_mrr)

    def __len__(self) -> int:
        return len(self.m_ndcg)

    def cites(self, i: int) -> bool:
        return not np.isnan(self.m_mrr[i])

    def install(self, monkeypatch) -> None:
        """Model scores = the query's stream index + 0.5, cosine = -(1e6 +
        index), search = -position (<= 0): ``per_query_metrics`` reads which
        ranker and which query from the first score of each query."""
        def idx_of(tbl, sidx):
            v = tbl.vectors[tbl.q_vec[torch.from_numpy(np.asarray(sidx))]].float().cpu().numpy()
            return (v[:, 0] * 1024 + v[:, 1]).round().astype(np.int64)

        monkeypatch.setattr(ol, "score_samples",
                            lambda tbl, _net, sidx, **_kw: idx_of(tbl, sidx) + 0.5)
        monkeypatch.setattr(ol, "cosine_scores",
                            lambda tbl, sidx, **_kw: -(1e6 + idx_of(tbl, sidx)))

        def fake_pqm(scores, gains, relevant, first, count, k=10):
            n = len(first)
            out = rm.QueryMetrics(ndcg=np.full(n, np.nan), mrr=np.full(n, np.nan),
                                  recall=np.full(n, np.nan))
            for i in range(n):
                s = float(scores[int(first[i])])
                if s > 0:          # the model
                    j = int(s - 0.5)
                    out.ndcg[i], out.mrr[i] = self.m_ndcg[j], self.m_mrr[j]
                elif s <= -1e6:    # plain cosine
                    j = int(round(-s - 1e6))
                    out.ndcg[i], out.mrr[i] = self.c_ndcg[j], self.c_mrr[j]
                else:              # the search order: cosine's values
                    out.ndcg[i], out.mrr[i] = 0.5, (np.nan if not relevant[
                        int(first[i]):int(first[i] + count[i])].any() else 0.5)
            return out

        monkeypatch.setattr(ol, "per_query_metrics", fake_pqm)


def _stream(n: int, *, gain, diff, cite_every: int = 4, seed: int = 0,
            noise: float = 0.05) -> Stream:
    """``gain`` / ``diff``: per-query arrays (or scalars) of the model's
    relative NDCG gain and cited-MRR difference over cosine, plus noise."""
    rng = np.random.default_rng(seed)
    gain = np.broadcast_to(np.asarray(gain, dtype=np.float64), (n,))
    diff = np.broadcast_to(np.asarray(diff, dtype=np.float64), (n,))
    c_ndcg = np.full(n, 0.6)
    # NDCG and MRR live in [0, 1]; the evidence relies on that range
    m_ndcg = np.clip(c_ndcg * (1.0 + gain + noise * rng.normal(size=n)), 0.0, 1.0)
    cited = (np.arange(n) % cite_every) == 0
    c_mrr = np.where(cited, 0.5, np.nan)
    m_mrr = np.where(cited, np.clip(0.5 + diff + 2 * noise * rng.normal(size=n), 0.0, 1.0),
                     np.nan)
    return Stream(m_ndcg, c_ndcg, m_mrr, c_mrr)


def _drive(stream: Stream, tmp_path: Path, monkeypatch, cfg=None):
    """Feed ``stream`` through a learner with the shipped gate; returns the
    learner, the model and, per event, whether the model was served then."""
    stream.install(monkeypatch)
    cfg = cfg or ol.OnlineConfig()
    lr = ol.ProjectLearner(profile="qwen3", emb_dim=D, cfg=cfg)
    m = _model(tmp_path)
    served = []
    for i in range(len(stream)):
        served.append(lr.serving)
        lr.ingest(_event(i, stream.cites(i)), ts_ms=i)
        if lr.round_due():
            lr.run_round_now(m, now_ms=i)
    return lr, m, np.array(served)


def _lucky_window_stream() -> Stream:
    """2,400 queries, one in four cites a node. The model gains NDCG
    throughout (+3%) but LOSES the cited node on the first 2,000 queries
    (MRR -0.2); the last 400 are a lucky block (+0.3, +5%). A held-out window
    of the newest 300 queries that lies in the block passes its bounds; the
    whole record does not (cited-MRR difference about -0.12)."""
    n = 2400
    lucky = np.arange(n) >= 2000
    return _stream(n, gain=np.where(lucky, 0.05, 0.03), diff=np.where(lucky, 0.3, -0.2), seed=1)


# ─── red-proofs: the lucky window and the consistently better model ───


def test_a_lucky_window_is_never_served(tmp_path, monkeypatch):
    """The windowed gate (re-checked every round on the newest 300 queries)
    serves this stream once its window lies in the lucky block; the record
    says the model loses the cited node, so it is never served."""
    lr, _m, served = _drive(_lucky_window_stream(), tmp_path, monkeypatch)
    assert not served.any() and lr.serving is False, lr.reason
    assert lr.counters["serving_turned_on"] == 0


def test_a_consistently_better_model_is_served(tmp_path, monkeypatch):
    stream = _stream(1200, gain=0.04, diff=0.15, seed=2)
    lr, _m, served = _drive(stream, tmp_path, monkeypatch)
    assert lr.serving is True, lr.reason
    first = int(np.flatnonzero(served)[0])
    # it waited for a record of 300 queries / 50 citing ones and for the
    # anytime-valid evidence (a +4% model on a +2% bar needs a few hundred
    # queries of it), then was served and stayed served
    assert 300 <= first <= 600 and served[first:].all()
    assert lr.counters["serving_turned_off"] == 0
    assert "over plain cosine" in lr.reason


def test_the_record_holds_every_query_scored_before_training(tmp_path, monkeypatch):
    """Every kept event lands in the record once, in arrival order, with the
    served flag it had when it arrived."""
    stream = _stream(700, gain=0.04, diff=0.15, seed=3)
    lr, _m, served = _drive(stream, tmp_path, monkeypatch)
    lr.run_round_now(_model(tmp_path, "tail"), now_ms=10**6)  # score the tail
    assert len(lr.record) == 700 == lr.counters["events_seen"]
    np.testing.assert_allclose(lr.record.column("model_ndcg"), stream.m_ndcg, rtol=1e-6)
    np.testing.assert_allclose(lr.record.column("cos_mrr"), stream.c_mrr, rtol=1e-6)
    np.testing.assert_array_equal(lr.record.served, served)


# ─── the anytime-valid evidence ───────────────────────────────────────


def test_the_e_process_bets_only_on_the_past():
    """Predictable: the bet on the t-th value depends on values 1..t-1 only,
    so changing the t-th value changes log K from t on, never before, and
    the increment at t is ``log(1 + lambda_t x_t)`` with the SAME lambda_t."""
    rng = np.random.default_rng(20)
    x = rng.uniform(-0.5, 0.8, 200)
    a = rm.betting_log_e_process(x, lowest=-1.0)
    y = x.copy()
    y[100] = -0.9
    b = rm.betting_log_e_process(y, lowest=-1.0)
    np.testing.assert_array_equal(a[:100], b[:100])
    lam = np.expm1(a[100] - a[99]) / x[100]
    assert np.expm1(b[100] - b[99]) / y[100] == pytest.approx(lam)
    assert 0.0 <= lam <= rm.BET_TRUNCATION + 1e-12
    # NaN = undefined for that query: skipped
    assert rm.betting_log_e_process(np.array([np.nan, 0.5, np.nan]), lowest=-1.0).shape == (1,)
    with pytest.raises(ValueError):
        rm.betting_log_e_process(np.array([-2.0]), lowest=-1.0)
    with pytest.raises(ValueError):
        rm.betting_log_e_process(np.array([0.1]), lowest=0.0)


def test_under_the_null_the_e_process_rarely_ever_reaches_one_over_alpha():
    """Ville's inequality, checked: bounded values with mean exactly 0 (the
    boundary of the null), 2,000 per stream; the share of streams whose e
    EVER reaches 10 stays within 10% — at every step, not one fixed time."""
    rng = np.random.default_rng(21)
    ever = 0
    trials = 300
    for _ in range(trials):
        x = rng.choice([-0.5, 0.5], size=2000)
        ever += bool(np.max(rm.betting_log_e_process(x, lowest=-1.0)) >= np.log(10))
    assert ever / trials <= 0.10, ever


def test_the_evidence_grows_for_a_model_that_meets_the_bar():
    n = 2000
    rng = np.random.default_rng(22)
    base = rng.uniform(0.4, 0.8, n)
    cos = rm.QueryMetrics(ndcg=base, mrr=np.where(np.arange(n) % 4 == 0, 0.5, np.nan),
                          recall=np.zeros(n))
    good = rm.QueryMetrics(ndcg=base * 1.05, mrr=cos.mrr + 0.2, recall=np.zeros(n))
    ev = rm.gate_evidence(good, cos, min_ndcg_gain=0.02)
    assert ev.ndcg_shown and ev.mrr_shown and ev.threshold == pytest.approx(10.0)
    assert 0.02 < ev.ndcg_gain_lb < 0.05 and 0.0 < ev.mrr_diff_lb < 0.2
    assert (ev.n_ndcg, ev.n_cited) == (n, n // 4)
    # equal to cosine: no NDCG evidence (e stays 1 or below); the cited
    # node's MRR is NOT INFERIOR (a tie is within the 0.01 margin — owner
    # ruling 2026-12-13), and the bounds say so
    same = rm.gate_evidence(cos, cos, min_ndcg_gain=0.02)
    assert not same.ndcg_shown and same.mrr_shown
    assert same.ndcg_gain_lb < 0.02 and -rm.MRR_NONINFERIORITY_MARGIN <= same.mrr_diff_lb < 0.0


def test_undefined_evidence_fails():
    e = rm.QueryMetrics(ndcg=np.zeros(0), mrr=np.zeros(0), recall=np.zeros(0))
    ev = rm.gate_evidence(e, e, min_ndcg_gain=0.02)
    assert ev.ndcg_e == ev.mrr_e == 1.0 and not ev.ndcg_shown and not ev.mrr_shown
    assert ev.ndcg_gain_lb == ev.mrr_diff_lb == float("-inf")
    one = rm.QueryMetrics(ndcg=np.array([0.5, 0.6]), mrr=np.array([1.0, np.nan]),
                          recall=np.zeros(2))
    with pytest.raises(ValueError):
        rm.gate_evidence(e, one, min_ndcg_gain=0.02)
    with pytest.raises(ValueError):
        rm.gate_evidence(one, one, min_ndcg_gain=0.02, alpha=1.0)


def test_each_round_that_adds_to_a_ready_record_is_the_next_check(tmp_path, monkeypatch):
    stream = _stream(640, gain=0.04, diff=0.15, seed=4)
    lr, _m, _s = _drive(stream, tmp_path, monkeypatch)
    # rounds every 32 events; the first with >= 300 queries is after event 320
    assert lr.checks == (640 - 320) // 32 + 1
    assert lr.last_check is not None and lr.last_check.k == lr.checks
    # anytime-valid: every check runs at the one budget, none needs a stricter one
    assert lr.last_check.confidence == pytest.approx(1 - rm.GATE_ERROR_BUDGET)
    assert lr.last_check.n_queries == 640


def test_repeated_checks_keep_the_false_pass_rate_within_the_budget():
    """A model a hair WORSE than the bar on the cited node (-0.012: beyond the
    0.01 non-inferiority margin), checked every 32 queries over 3,000: the
    share of streams that EVER pass stays within the 10% budget."""
    cfg = ol.OnlineConfig()
    passed = 0
    trials = 60
    for t in range(trials):
        s = _stream(3000, gain=0.06, diff=-0.012, seed=100 + t, noise=0.15)
        rec = ol.PrequentialRecord()
        k = 0
        ever = False
        for lo in range(0, 3000, 32):
            hi = min(lo + 32, 3000)
            m = rm.QueryMetrics(ndcg=s.m_ndcg[lo:hi], mrr=s.m_mrr[lo:hi],
                                recall=np.full(hi - lo, np.nan))
            c = rm.QueryMetrics(ndcg=s.c_ndcg[lo:hi], mrr=s.c_mrr[lo:hi],
                                recall=np.full(hi - lo, np.nan))
            rec.append(ol.QueryScores(model=m, cosine=c, search=c,
                                      served=np.zeros(hi - lo, bool)))
            if not ol.ready_for_check(rec, cfg):
                continue
            k += 1
            ever |= ol.gate_decision(rec, k, cfg, at_ms=0).serve
        passed += ever
    assert passed / trials <= 0.10, passed


def _rare_loss_stream(n: int, seed: int, *, p_loss: float = 0.03) -> Stream:
    """A model that clearly gains NDCG (+6%) but whose cited-node MRR
    difference is +0.02 on most citing queries and -1.0 (the cited node lost
    from the top 10) on a rare ``p_loss`` share: mean ``0.97 * 0.02 - 0.03 * 1``
    = -0.0106, i.e. below cosine by more than the 0.01 non-inferiority
    margin. Every fourth query cites."""
    rng = np.random.default_rng(seed)
    c_ndcg = np.full(n, 0.6)
    m_ndcg = c_ndcg * (1.06 + 0.05 * rng.normal(size=n))
    cited = (np.arange(n) % 4) == 0
    c_mrr = np.where(cited, 0.5, np.nan)
    lost = rng.random(n) < p_loss
    m_mrr = np.where(cited, np.where(lost, c_mrr - 1.0, c_mrr + 0.02), np.nan)
    # an MRR is in [0, 1]: a loss of 1.0 from 0.5 is clipped by the metric's
    # range, so the cosine side carries the full 1.0 instead
    c_mrr = np.where(cited & lost, 1.0, c_mrr)
    m_mrr = np.where(cited & lost, 0.0, m_mrr)
    return Stream(m_ndcg, c_ndcg, m_mrr, c_mrr)


def test_rare_heavy_losses_do_not_break_the_error_budget():
    """Item 5 red-proof (review 2026-12-11 finding 5): the gate's stated
    guarantee is that a model which does not meet the bar is EVER served
    with probability at most 0.10. A model that usually keeps the cited node
    (+0.02) but rarely loses it completely (-1.0) is below cosine on average;
    a normal-approximation bound sees zero variance until the first loss and
    passes it far more often than 10%. The anytime-valid evidence does not."""
    cfg = ol.OnlineConfig()
    served = 0
    trials = 200
    for t in range(trials):
        s = _rare_loss_stream(2000, seed=1000 + t)
        rec = ol.PrequentialRecord()
        k = 0
        ever = False
        for lo in range(0, 2000, 32):
            hi = min(lo + 32, 2000)
            m = rm.QueryMetrics(ndcg=s.m_ndcg[lo:hi], mrr=s.m_mrr[lo:hi],
                                recall=np.full(hi - lo, np.nan))
            c = rm.QueryMetrics(ndcg=s.c_ndcg[lo:hi], mrr=s.c_mrr[lo:hi],
                                recall=np.full(hi - lo, np.nan))
            rec.append(ol.QueryScores(model=m, cosine=c, search=c,
                                      served=np.zeros(hi - lo, bool)))
            if not ol.ready_for_check(rec, cfg):
                continue
            k += 1
            ever |= ol.gate_decision(rec, k, cfg, at_ms=0).serve
        served += ever
    assert served / trials <= cfg.error_budget, served


# ─── no verdict before the minimums ───────────────────────────────────


def _record(stream: Stream) -> ol.PrequentialRecord:
    rec = ol.PrequentialRecord()
    n = len(stream)
    m = rm.QueryMetrics(ndcg=stream.m_ndcg, mrr=stream.m_mrr, recall=np.full(n, np.nan))
    c = rm.QueryMetrics(ndcg=stream.c_ndcg, mrr=stream.c_mrr, recall=np.full(n, np.nan))
    rec.append(ol.QueryScores(model=m, cosine=c, search=c, served=np.zeros(n, bool)))
    return rec


def test_no_verdict_before_fifty_citing_queries():
    """A clearly better model with 49 citing queries in a 2,000-query record
    gets no verdict at all (no check is spent); the 50th opens the checks."""
    assert ol.OnlineConfig().min_cited_queries == rm.GATE_MIN_CITED_QUERIES == 50
    cfg = ol.OnlineConfig()
    s = _stream(2000, gain=0.05, diff=0.3, cite_every=10**9, seed=5)
    s.m_mrr[:49], s.c_mrr[:49] = 0.9, 0.5
    rec = _record(s)
    assert rec.n_cited == 49 and not ol.ready_for_check(rec, cfg)
    assert "49/50 citing a node" in ol.collecting_reason(rec, cfg)
    s.m_mrr[49], s.c_mrr[49] = 0.9, 0.5
    assert ol.ready_for_check(_record(s), cfg)
    assert ol.gate_decision(_record(s), 1, cfg, at_ms=0).serve is True


def test_no_verdict_before_three_hundred_queries():
    cfg = ol.OnlineConfig()
    s = _stream(299, gain=0.05, diff=0.3, cite_every=1, seed=6)
    assert not ol.ready_for_check(_record(s), cfg)


def test_the_learner_spends_no_check_while_collecting(tmp_path, monkeypatch):
    stream = _stream(600, gain=0.05, diff=0.3, cite_every=20, seed=7)  # 30 citing
    lr, _m, served = _drive(stream, tmp_path, monkeypatch)
    assert lr.checks == 0 and not served.any() and lr.last_check is None
    assert lr.reason.startswith("collecting queries scored before training")


# ─── the decision ─────────────────────────────────────────────────────


@pytest.mark.parametrize("gain, diff, serve, needle", [
    (0.05, 0.10, True, "over plain cosine"),
    (0.005, 0.10, False, "the gain is at least +2.00% is"),
    (0.05, -0.10, False, "not below cosine's by more than 0.01 is"),
])
def test_gate_decision_is_the_owner_bar(gain, diff, serve, needle):
    rec = _record(_stream(2000, gain=gain, diff=diff, seed=9))
    chk = ol.gate_decision(rec, 3, ol.OnlineConfig(), at_ms=5)
    assert chk.serve is serve and needle in chk.reason, chk.reason
    assert chk.reason.startswith("check 3:") and chk.k == 3 and chk.at_ms == 5
    assert chk.n_queries == 2000 and chk.n_cited == 500


# ─── the MRR half is non-inferiority (owner ruling 2026-12-13, review B4-M2) ───


def test_a_tie_on_the_cited_mrr_with_an_ndcg_gain_is_served():
    """The cosine-residual network near its start keeps the cited node where
    cosine puts it (difference exactly 0). Before the ruling the MRR half
    asked for evidence that it is ABOVE cosine and such a model was never
    served, whatever its NDCG gain; it is served now."""
    rec = _record(_stream(2000, gain=0.05, diff=0.0, noise=0.0, seed=30))
    chk = ol.gate_decision(rec, 1, ol.OnlineConfig(), at_ms=0)
    assert chk.serve is True, chk.reason
    assert "not below cosine's by more than 0.01" in chk.reason


def test_a_cited_mrr_drop_beyond_the_margin_is_not_served():
    rec = _record(_stream(4000, gain=0.05, diff=-0.03, noise=0.02, seed=31))
    chk = ol.gate_decision(rec, 1, ol.OnlineConfig(), at_ms=0)
    assert chk.serve is False and "not below cosine's by more than 0.01 is" in chk.reason
    # and inside the margin it passes on the same NDCG gain
    ok = _record(_stream(4000, gain=0.05, diff=-0.004, noise=0.02, seed=31))
    assert ol.gate_decision(ok, 1, ol.OnlineConfig(), at_ms=0).serve is True


def test_the_margin_is_one_named_constant():
    assert rm.MRR_NONINFERIORITY_MARGIN == 0.01
    assert ol.OnlineConfig().mrr_margin == rm.MRR_NONINFERIORITY_MARGIN


# ─── weighted observations (owner ruling 2026-12-13, review B4-M1) ────


def test_a_per_value_bound_keeps_every_factor_positive_and_the_bet_predictable():
    """Served queries' weighted MRR statistic lies in [-5, 5], plain ones in
    [-1, 1]: the bet on each is capped by its own a-priori bound, so
    ``1 + lambda x >= 1 - BET_TRUNCATION`` for every value, and a value below
    its stated bound is refused."""
    rng = np.random.default_rng(40)
    bound = np.where(np.arange(400) % 2 == 0, 1.0, rm.IPW_MAX_WEIGHT)
    x = rng.uniform(-1, 1, 400) * bound
    lk = rm.betting_log_e_process(x, lowest=-bound)
    inc = np.diff(np.concatenate(([0.0], lk)))
    assert np.all(np.expm1(inc) >= -rm.BET_TRUNCATION - 1e-12)
    with pytest.raises(ValueError):
        rm.betting_log_e_process(np.array([0.0, -2.0]), lowest=np.array([-5.0, -1.0]))


@pytest.mark.parametrize("w_lo,w_hi", [
    # the per-observation estimator (round-4 R4-M1): a floored probability
    (ol.PROPENSITY_FLOOR, 1.0),
    # any weight up to the owner's clip: the e-process stays valid there too
    (0.0, rm.IPW_MAX_WEIGHT),
])
def test_weighted_evidence_keeps_the_error_budget_under_the_null(w_lo, w_hi):
    """Ville's inequality with weights: per query a weight in [w_lo, w_hi]
    (half the queries 'served'), a weighted MRR difference whose mean is
    exactly the null boundary (-margin); the share of 200 streams whose e
    EVER reaches 10 stays within 10%."""
    rng = np.random.default_rng(41)
    ever = 0
    trials = 200
    n = 1500
    for _ in range(trials):
        served = rng.random(n) < 0.5
        w = np.where(served, rng.uniform(w_lo, w_hi, n), 1.0)
        # weighted difference w*d with E[w d] = -margin: d = -margin / E[w] + noise
        d = np.clip(-rm.MRR_NONINFERIORITY_MARGIN / w.clip(1e-3) + rng.choice([-0.4, 0.4], n),
                    -1.0, 1.0)
        d -= (np.mean(w * d) + rm.MRR_NONINFERIORITY_MARGIN) / np.mean(w)  # boundary exactly
        d = np.clip(d, -1.0, 1.0)
        stat, bound = rm.weighted_mrr_statistic(d, np.zeros(n), w,
                                                np.where(served, w_hi, 1.0))
        lk = rm.betting_log_e_process(stat + rm.MRR_NONINFERIORITY_MARGIN,
                                      lowest=-bound + rm.MRR_NONINFERIORITY_MARGIN)
        ever += bool(lk.size and np.max(lk) >= np.log(10))
    assert ever / trials <= 0.10, ever


def test_a_weight_above_its_bound_is_refused():
    m = rm.QueryMetrics(ndcg=np.full(3, 0.5), mrr=np.array([1.0, 0.5, np.nan]),
                        recall=np.zeros(3))
    with pytest.raises(ValueError, match="above its stated bound"):
        rm.gate_evidence(m, m, min_ndcg_gain=0.02, mrr_weight=np.array([2.0, 1.0, 1.0]),
                         mrr_weight_max=1.0)


# ─── the displayed lower bound (review B4-L2) ─────────────────────────


def test_the_displayed_lower_bound_is_a_grid_value_every_value_below_is_rejected():
    """With plug-in bets the e-process need not fall monotonically in the
    tested value, so a bisection can land above a value it does not reject.
    The grid scan returns the last value before the first non-rejected one."""
    thr = np.log(10)
    # a non-monotone e-process: rejected below 0.30, NOT at 0.10, again at 0.20
    def log_e(t: float) -> float:
        return thr + 1 if (t < 0.095 or 0.15 < t < 0.30) else thr - 1
    lb = rm._sup_rejected(log_e, -1.0, 1.0, 0.1)
    assert lb == pytest.approx(0.09)
    assert all(log_e(-1.0 + i * rm.LOWER_BOUND_GRID_STEP) >= thr
               for i in range(int(round((lb + 1.0) / rm.LOWER_BOUND_GRID_STEP)) + 1))
    assert rm._sup_rejected(lambda t: thr - 1, -1.0, 1.0, 0.1) == float("-inf")
    assert rm._sup_rejected(lambda t: thr + 1, -1.0, 1.0, 0.1) == pytest.approx(1.0)


# ─── persistence ──────────────────────────────────────────────────────


def test_the_record_and_the_check_count_survive_a_restart(tmp_path, monkeypatch):
    stream = _stream(800, gain=0.04, diff=0.15, seed=10)
    lr, m, _s = _drive(stream, tmp_path, monkeypatch)
    m.save()
    lr.model_fingerprint = ol.model_fingerprint(m)
    d = tmp_path / "state"
    lr.save(d)
    back = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert back.checks == lr.checks and back.serving is lr.serving is True
    assert back.last_check == lr.last_check   # re-derived at the same k: no check spent
    assert back.counters == lr.counters and back.reason == lr.reason
    for c in ol.RECORD_COLUMNS:
        np.testing.assert_array_equal(back.record.column(c), lr.record.column(c))
    np.testing.assert_array_equal(back.record.served, lr.record.served)
    assert [q.ts_ms for q in back._fresh] == [q.ts_ms for q in lr._fresh]
    assert [q.ts_ms for q in back._pending] == [q.ts_ms for q in lr._pending]
    # the record holds metrics, not vectors: 7 float32 + 1 flag per query
    with np.load(d / "online_qwen3.npz") as z:
        assert z["rec_model_ndcg"].dtype == np.float32 and len(z["rec_served"]) == 800
    # a stricter bar applies at once on load, at the same check number
    strict = dataclasses.replace(lr.cfg, min_ndcg_gain=0.5)
    s2 = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=strict)
    assert s2.serving is False and s2.checks == lr.checks
    # the checkpoint moved on without this learner: the record starts over
    m.record_local_train_steps(1)
    fresh = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert fresh.serving is False and len(fresh.record) == 0 and fresh.checks == 0


def test_a_lost_record_starts_over(tmp_path, monkeypatch):
    stream = _stream(500, gain=0.04, diff=0.15, seed=11)
    lr, m, _s = _drive(stream, tmp_path, monkeypatch)
    lr.model_fingerprint = ol.model_fingerprint(m)
    d = tmp_path / "state"
    lr.save(d)
    (d / "online_qwen3.npz").write_bytes(b"not an npz")
    back = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert back.serving is False and back.checks == 0 and len(back.record) == 0
    assert "record lost" in back.reason


def _truncate_zip(p):
    # still starts with the zip magic, but the central directory is gone
    raw = p.read_bytes()
    p.write_bytes(raw[: len(raw) // 2])


def _corrupt_member(p):
    # central directory intact, a member's bytes damaged (bad CRC / stream)
    raw = bytearray(p.read_bytes())
    mid = len(raw) // 3
    for i in range(mid, mid + 64):
        raw[i] ^= 0xFF
    p.write_bytes(bytes(raw))


def _short_index(p):
    # a readable npz whose per-query arrays disagree in length
    with np.load(p, allow_pickle=False) as z:
        d = {k: z[k] for k in z.files}
    d["q_row"] = d["q_row"][:1]
    with open(p, "wb") as fh:
        np.savez(fh, **d)


@pytest.mark.parametrize("damage", [_truncate_zip, _corrupt_member, _short_index],
                         ids=["bad-zip", "corrupt-member", "short-index"])
def test_a_damaged_zip_record_starts_over_instead_of_failing_the_load(tmp_path, monkeypatch, damage):
    """Review W5 L1: a zip-shaped damage used to escape ``load`` (BadZipFile /
    IndexError), failing every head load and disabling online learning for
    the project for good. It starts the record over like any unreadable
    state, and the next save repairs the file."""
    stream = _stream(500, gain=0.04, diff=0.15, seed=11)
    lr, m, _s = _drive(stream, tmp_path, monkeypatch)
    lr.model_fingerprint = ol.model_fingerprint(m)
    d = tmp_path / "state"
    lr.save(d)
    damage(d / "online_qwen3.npz")
    opened = []
    real_load = np.load
    monkeypatch.setattr(ol.np, "load", lambda f, **kw: opened.append(f) or real_load(f, **kw))
    back = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert back.serving is False and back.checks == 0 and len(back.record) == 0
    assert not back._fresh and not back._pending
    assert "record lost" in back.reason
    # an open handle on the damaged file makes the repairing save fail on Windows
    assert opened and all(fh.closed for fh in opened)
    back.save(d)
    again = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert "record lost" not in again.reason


def test_with_a_check_made_the_reason_names_its_confidence(tmp_path, monkeypatch):
    """Review W5 L3: the launcher panel formats no confidence of its own — it
    relies on the published ``reason`` naming it whenever a check was made
    (``checks > 0``), live and after a restart."""
    stream = _stream(800, gain=0.04, diff=0.15, seed=10)
    lr, m, _s = _drive(stream, tmp_path, monkeypatch)
    assert lr.checks > 0 and lr.last_check is not None
    want = f"at confidence {ol._conf(lr.last_check.confidence)}"
    assert lr.reason == lr.last_check.reason and want in lr.reason
    m.save()
    lr.model_fingerprint = ol.model_fingerprint(m)
    d = tmp_path / "state"
    lr.save(d)
    back = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=lr.cfg)
    assert back.checks == lr.checks and want in back.reason
    # the not-served verdicts name it too
    strict = dataclasses.replace(lr.cfg, min_ndcg_gain=0.5)
    s2 = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m, cfg=strict)
    assert s2.checks > 0 and not s2.serving and "at confidence " in s2.reason


@pytest.mark.parametrize("old_format", list(range(1, ol.STATE_FORMAT_VERSION)))
def test_an_old_format_state_is_discarded(tmp_path, caplog, old_format):
    """Every pre-current format starts over before its arrays are read.

    The format-4 npz is deliberately invalid: a load that touched it would
    raise, proving the version check precedes the array load.
    """
    d = tmp_path / "state"
    d.mkdir()
    (d / "online_qwen3.json").write_text(
        '{"format_version": %d, "profile": "qwen3", "emb_dim": 8, '
        '"serving": true, "checks": 17}' % old_format)
    if old_format == 4:
        (d / "online_qwen3.npz").write_bytes(b"not a readable npz")
    m = _model(tmp_path)
    with caplog.at_level(logging.WARNING, logger=ol.__name__):
        back = ol.ProjectLearner.load(d, profile="qwen3", emb_dim=D, model=m)
    assert back.serving is False and back.checks == 0 and len(back.record) == 0
    assert "another format/profile; starting over" in caplog.text


# ─── the status surface ───────────────────────────────────────────────


def test_the_status_states_the_bar_and_the_served_searches(tmp_path, monkeypatch):
    stream = _stream(800, gain=0.04, diff=0.15, seed=12)
    lr, _m, served = _drive(stream, tmp_path, monkeypatch)
    st = lr.status()
    bar = st["bar"]
    assert bar["error_budget"] == 0.10 and bar["min_cited_queries"] == 50
    assert bar["min_queries"] == 300 and "prequential" in bar["judged_on"]
    assert st["checks"] == lr.checks and st["last_check"]["k"] == lr.checks
    assert st["record"]["queries"] == len(lr.record)
    sv = st["served_searches"]
    assert sv["queries"] == int(lr.record.served.sum()) > 0
    assert sv["ndcg_gain"] > 0.02 and sv["mrr"] > sv["cos_mrr"]
    assert st["last_check"]["error_rate"] == pytest.approx(1 - st["last_check"]["confidence"])
