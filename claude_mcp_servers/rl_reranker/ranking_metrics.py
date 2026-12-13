# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Ranking metrics of the RL reranker: the one home of NDCG@k / MRR@k and the bar.

Pure numpy. Two readers, one definition:

* ``training/eval_harness.py`` (offline reports: hold-outs, LOPO folds);
* ``online_learning.py`` (the per-project serving gate inside the server).

Definitions (per query = one retrieval with its citation):

* **NDCG@k**: gain = the training target (continuous, in [0, 1]); discount
  ``1 / log2(rank + 1)``; ideal = the same gains sorted descending. A query
  whose ideal DCG is 0 carries no ranking information and is skipped;
* **MRR@k / Recall@k**: relevant = the node's title appears literally in the
  answer (``literal_cited``) AND plain cosine ranks it in its top
  :data:`GATE_EXPOSURE_TOP_K` (:func:`exposure_matched_relevance`, the one
  rule of the live gate and the offline evaluation). A query with no
  relevant node is skipped for these two;
* ties keep the logged order (stable sort), for every ranker alike.

The bar (owner rulings 2026-11-11 / 2026-11-12 / 2026-12-13): a model is
better than plain cosine ordering when its NDCG@10 is at least
:data:`UNLOCK_MIN_REL_GAIN` (+2%, relative) above cosine's AND the MRR@10 of
the literally cited node is NOT INFERIOR to cosine's: not below it by more
than :data:`MRR_NONINFERIORITY_MARGIN` (0.01), with confidence. The second
half guards against the answer-cosine target's centrality component (ranking
generic nodes first raises NDCG and lowers the named node); it is a
non-inferiority test, not "provably above", so a model that keeps the cited
node where cosine puts it (the cosine-residual network near its start) can
be served on its NDCG gain (owner ruling 2026-12-13, round-3 review B4-M2).
The same rule runs offline (``training/eval_harness``) and live (the gate).

The serving gate applies the bar to the project's CUMULATIVE PREQUENTIAL
record (owner ruling 2026-11-12, after the rlgate2 study showed a held-out
window re-tested every round passing on lucky windows): every query is scored,
at the first round after it arrived, by the model in place at that round,
before that model trained on it. The evidence is a pair of ANYTIME-VALID
e-processes (:func:`betting_log_e_process`, one per half of the bar): betting
test supermartingales whose probability of EVER reaching ``1 / alpha`` is at
most ``alpha`` (Ville's inequality) when the half they test is not met — at
every query, however often the gate looks. The model is served while BOTH
reach ``1 /`` :data:`GATE_ERROR_BUDGET`; requiring both (an intersection-union
test) keeps the total false-serve probability at most the budget without
splitting it. :func:`gate_evidence` computes them and the anytime lower bounds
they imply. No verdict before :data:`GATE_MIN_CITED_QUERIES` queries in the
record cite a node and :data:`GATE_MIN_QUERIES` queries are scored.

What the guarantee covers, stated exactly: with ``x_i`` the per-query
statistic of a half (``ndcg_model - (1 + gain) * ndcg_cosine`` for the NDCG
half, ``w_i * (mrr_model - mrr_cosine) + margin`` on the citing queries for
the MRR half, ``w_i`` the exposure weight below), if at EVERY query
``E[x_i | everything before it] <= 0`` — the model never meets that half of
the bar, however the model, the project and the queries change over time —
the probability that the gate EVER serves is at most 0.10. It is
non-asymptotic (no normal approximation) and holds for adaptively trained
models because each query is scored by a model fixed before the query
arrived. It does not cover a model that meets the bar on some stretches and
misses it on others: the gate then serves while the evidence accumulated over
the whole record clears both halves.

Exposure correction while serving (owner ruling 2026-12-13, round-3 review
B4-M1; per observation since round-4 review R4-M1). Citations happen to nodes
the agent was SHOWN; once the model serves, the agent sees the model's order,
so a citation of a node the model promoted is partly the model's own
exposure. Two measures keep the record about ranking quality rather than
exposure: the cosine top-``GATE_EXPOSURE_TOP_K`` cut (a citation counts only
when plain cosine also ranks the node in its top 10), and an exposure weight
on every query scored while serving. Its one home, with the derivation, is the
``exposure`` module: on a served query the served policy showed each shown
candidate with probability 1, so the Horvitz-Thompson weight of a shown
candidate at plain cosine rank ``r`` on a query showing ``n`` candidates is

    w = min(IPW_MAX_WEIGHT, max(PROPENSITY_FLOOR, p_plain(n, r)))

with ``p_plain`` how often the plain order shows such a candidate (estimated
from the plain-order queries' shown flags, floored at 0.05); every other
candidate and every plain-order query weighs 1. So every weight lies in
``[0.05, 1]`` and the clip at :data:`IPW_MAX_WEIGHT` never binds. The NDCG half
uses the weights on its gains (per candidate; NDCG stays in [0, 1], so its
bound is unchanged); the MRR half multiplies the query's difference by the
mean weight of its counted cited nodes, so a served query's statistic lies in
``[-1, 1]`` (``exposure.served_weight_bound``, known before the query
arrives) and the e-process bets at most ``BET_TRUNCATION / (1 - margin)`` on
it (the per-observation bound of :func:`betting_log_e_process`), keeping
``1 + lambda * x >= 1/2``. With the bet predictable and every factor
positive, ``K`` is still a nonnegative supermartingale under the weighted null
and Ville's inequality still gives the 0.10 bound; how well the weighted null
matches "no better under the plain order's exposure" rests on the
position-based model and the estimated propensities (stated, not proven; the
floor biases served queries toward plain cosine, the conservative side).

Offline (``training/eval_harness.ship_decision``) the same bar is applied on
every required split by the same rules (round-4 review R4-L4): the NDCG half
by the same e-value (:func:`ndcg_gain_e`, beside the point estimate it
reports) and the MRR half by the same non-inferiority e-value
(:func:`mrr_noninferiority_e`), both at ``1 /`` :data:`GATE_ERROR_BUDGET`, over
the split's queries in order, with the same exposure weights on the queries a
served model answered (``exposure`` module, the logged ``rl_used`` flag;
plain-order queries weigh 1). A split is judged once, so the anytime
guarantee is more than it needs, but one rule keeps a shipped model from
clearing offline on a point estimate the live gate would not accept.
:func:`global_weights_refusal` holds back GLOBAL weights (one model for every
user) until the data spans at least :data:`MIN_GLOBAL_USERS` users and a
leave-one-USER-out evaluation passes (owner ruling 2026-11-12: "no global
weights until data from many users exists").

How long serving takes (disclosed, round-4 review R4-L4): the minimums
(:data:`GATE_MIN_QUERIES`, :data:`GATE_MIN_CITED_QUERIES`) are when the FIRST
check happens, not when a model is served. A model that keeps the cited node
exactly where cosine does must build evidence that its MRR difference is above
``-margin`` from a mean of 0. With the 0.01 margin that takes about 460
citing queries when it ties cosine on every one, and a median of about 600
to 3,800 (with a long tail) when the difference varies from query to query
(+-0.3 on 10% of them to +-0.5 on 30%; simulated with
:func:`betting_log_e_process`, 50 runs each, round-4 review R4-L4). A model
with a clear MRR gain qualifies sooner; the NDCG half needs its own
evidence too.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Optional

import numpy as np

#: The bar: relative NDCG@10 improvement over cosine required.
UNLOCK_MIN_REL_GAIN = 0.02
#: Metric cut-off.
K = 10
#: The serving gate's total false-serve probability over the whole life of one
#: model's record (owner ruling 2026-11-12): the gate serves only while both
#: halves' e-processes are at least ``1 / GATE_ERROR_BUDGET`` (Ville's
#: inequality: under a half's null, the chance it EVER gets there is at most
#: the budget, however many checks are made).
GATE_ERROR_BUDGET = 0.10
#: No verdict before the record holds this many scored queries (owner ruling
#: 2026-11-12, chosen a priori).
GATE_MIN_QUERIES = 300
#: No verdict before the record holds this many queries that literally cite a
#: node (chosen a priori, 2026-11-12): the MRR half of the bar is a mean of
#: per-query differences in [-1, 1], and below ~50 values a served-search MRR
#: point estimate means little (the rlgate2 study saw acceptance "verdicts" on
#: 4-9 citing queries).
GATE_MIN_CITED_QUERIES = 50
#: The serving gate's MRR half counts a citation only when plain cosine would
#: ALSO have put the cited node in its top ``GATE_EXPOSURE_TOP_K`` candidates
#: (owner default 2026-12-11: the served model cannot confirm its own
#: order). k is explicit and fixed — the candidate scale the MRR@10 metric
#: judges — NOT the number of nodes a search showed: hook injections show 3,
#: and most citations name a retrieved candidate below that cut (data
#: 2026-12-11: 361 of 510 cited qwen3 retrievals), all of which plain cosine
#: retrieved and ranked.
GATE_EXPOSURE_TOP_K = K
#: The MRR half is a NON-INFERIORITY test (owner ruling 2026-12-13): the
#: cited node's MRR@10 may be below cosine's by at most this much, shown
#: with confidence (live: the e-process; offline: the same e-value over a
#: hold-out). Chosen a priori.
MRR_NONINFERIORITY_MARGIN = 0.01
#: Largest exposure weight a candidate may take (clipped IPS, owner ruling
#: 2026-12-13: w <= 5). The per-observation weight of the ``exposure``
#: module is a floored probability, at most 1, so the clip never binds; it
#: stays the stated ceiling of any weight the gate accepts.
IPW_MAX_WEIGHT = 5.0
#: Global weights (ONE model shipped for every user) are refused unless the
#: training data spans at least this many distinct users. The owner ruled
#: "no global weights until data from many users exists" (2026-11-12) without
#: a number; 3 is the smallest count for which a leave-one-USER-out evaluation
#: still trains every fold on more than one user's data. The owner may raise it.
MIN_GLOBAL_USERS = 3
#: Largest bet of the e-process, as a share of ``1 / |lowest possible x|``
#: (``1 + lambda * x`` must stay positive for every possible ``x``). 0.5 is the
#: conventional truncation of predictable plug-in betting (Waudby-Smith &
#: Ramdas, "Estimating means of bounded random variables by betting", 2023).
BET_TRUNCATION = 0.5


def dcg_at_k(gains_in_rank_order: np.ndarray, k: int) -> float:
    g = np.asarray(gains_in_rank_order, dtype=np.float64)[:k]
    if g.size == 0:
        return 0.0
    discounts = 1.0 / np.log2(np.arange(2, g.size + 2, dtype=np.float64))
    return float(np.sum(g * discounts))


def _order(scores: np.ndarray) -> np.ndarray:
    """Descending order, stable (ties keep their input order)."""
    return np.argsort(-np.asarray(scores, dtype=np.float64), kind="stable")


def ndcg_at_k(scores: np.ndarray, gains: np.ndarray, k: int = K) -> Optional[float]:
    """NDCG@k of ``scores`` against ``gains``; ``None`` when ideal DCG is 0."""
    gains = np.asarray(gains, dtype=np.float64)
    ideal = dcg_at_k(np.sort(gains)[::-1], k)
    if ideal <= 0.0:
        return None
    return dcg_at_k(gains[_order(scores)], k) / ideal


def mrr_at_k(scores: np.ndarray, relevant: np.ndarray, k: int = K) -> Optional[float]:
    """Reciprocal rank of the first relevant item in the top k (``None`` if none relevant)."""
    rel = np.asarray(relevant, dtype=bool)
    if not rel.any():
        return None
    ranked = rel[_order(scores)][:k]
    hits = np.flatnonzero(ranked)
    return float(1.0 / (hits[0] + 1)) if hits.size else 0.0


def recall_at_k(scores: np.ndarray, relevant: np.ndarray, k: int = K) -> Optional[float]:
    """Share of the relevant items that make the top k (``None`` if none relevant)."""
    rel = np.asarray(relevant, dtype=bool)
    total = int(rel.sum())
    if total == 0:
        return None
    return float(rel[_order(scores)][:k].sum() / total)


@dataclass
class QueryMetrics:
    """Per-query metric values for one ranker (NaN = not defined for that query)."""

    ndcg: np.ndarray
    mrr: np.ndarray
    recall: np.ndarray


def per_query_metrics(
    scores: np.ndarray,
    gains: np.ndarray,
    relevant: np.ndarray,
    first: np.ndarray,
    count: np.ndarray,
    k: int = K,
) -> QueryMetrics:
    """Metrics for every query; samples of query ``i`` are ``[first[i], first[i]+count[i])``."""
    n = len(first)
    ndcg = np.full(n, np.nan)
    mrr = np.full(n, np.nan)
    rec = np.full(n, np.nan)
    for i in range(n):
        lo, hi = int(first[i]), int(first[i] + count[i])
        s, g, r = scores[lo:hi], gains[lo:hi], relevant[lo:hi]
        v = ndcg_at_k(s, g, k)
        if v is not None:
            ndcg[i] = v
        m = mrr_at_k(s, r, k)
        if m is not None:
            mrr[i] = m
            rec[i] = recall_at_k(s, r, k)  # defined exactly when mrr is
    return QueryMetrics(ndcg=ndcg, mrr=mrr, recall=rec)


def top_n_mask(scores: np.ndarray, first: np.ndarray, count: np.ndarray,
               n_top: np.ndarray) -> np.ndarray:
    """Per sample: whether it is among the ``n_top[i]`` best of its query by
    ``scores`` (stable: ties keep their input order, as every ranker here)."""
    out = np.zeros(len(scores), dtype=bool)
    for i in range(len(first)):
        lo, hi = int(first[i]), int(first[i] + count[i])
        top = _order(scores[lo:hi])[: max(0, int(n_top[i]))]
        out[lo + top] = True
    return out


def exposure_matched_relevance(literal: np.ndarray, cos: np.ndarray, first: np.ndarray,
                               count: np.ndarray, top_k: int = GATE_EXPOSURE_TOP_K,
                               ) -> np.ndarray:
    """The MRR half's relevance, per sample: literally cited AND among plain
    cosine's top ``top_k`` candidates of its query (``cos`` = the plain
    cosine scores; :data:`GATE_EXPOSURE_TOP_K`, owner default 2026-12-11:
    "keep cosine top-10"). ONE rule for both paths: the live gate
    (``online_learning.exposure_matched_citations``) and the offline
    evaluation (``training/shard_trainer``) call this, so a citation of a
    node plain cosine ranks below its top ``top_k`` counts in neither
    (round-4 follow-up: offline counted every cited node before)."""
    n_top = np.full(len(first), int(top_k), dtype=np.int64)
    return (np.asarray(literal) > 0) & top_n_mask(cos, first, count, n_top)


def relative_gain(model: float, baseline: float) -> float:
    return (model - baseline) / baseline if baseline > 0 else float("nan")


def nan_mean(x: np.ndarray) -> float:
    """Mean of the defined values; NaN when none is defined."""
    x = np.asarray(x, dtype=np.float64)
    ok = ~np.isnan(x)
    return float(x[ok].mean()) if ok.any() else float("nan")


# ---------------------------------------------------------------------------
# Anytime-valid evidence (the serving gate)
# ---------------------------------------------------------------------------

def betting_log_e_process(x: np.ndarray, *, lowest: "float | np.ndarray") -> np.ndarray:
    """``log K_t`` after each defined value of ``x`` (arrival order) for the
    null "``E[x_t | x_1..x_{t-1}] <= 0`` at every ``t``".

    ``K_t = prod_{i<=t} (1 + lambda_i x_i)`` with a PREDICTABLE bet
    ``lambda_i`` — a function of ``x_1..x_{i-1}`` only: the plug-in
    ``mean / second moment`` of the earlier values (aGRAPA; a prior of one
    value 0 with second moment 1/4 tempers the first bets), clipped into
    ``[0, BET_TRUNCATION / |lowest_i|]`` so ``1 + lambda_i x_i >= 1 -
    BET_TRUNCATION > 0`` for every possible ``x_i >= lowest_i``. ``lowest``
    is one bound for every value, or one per value (same length as ``x``):
    a per-value bound must be known BEFORE the value arrives (the
    exposure-weighted MRR statistic is bounded by 1 on a plain-order query
    and by ``exposure.served_weight_bound`` on a served one — known when the
    query arrives), so the bet stays predictable. Under the null ``K`` is a
    nonnegative supermartingale starting at 1, so ``P(sup_t K_t >= 1/alpha)
    <= alpha`` (Ville's inequality): valid at every ``t`` at once, for any
    rule of when to look, without a normal approximation. NaN values are
    skipped (the query does not define the statistic). Deterministic,
    vectorised.
    """
    v = np.asarray(x, dtype=np.float64)
    low = np.broadcast_to(np.asarray(lowest, dtype=np.float64), v.shape)
    ok = ~np.isnan(v)
    v, low = v[ok], low[ok]
    if not np.all(low < 0):
        raise ValueError(f"lowest must be negative, got {float(np.max(low)) if low.size else lowest}")
    if v.size == 0:
        return np.zeros(0, dtype=np.float64)
    if np.any(v < low - 1e-9):
        i = int(np.argmax(v < low - 1e-9))
        raise ValueError(f"a value {float(v[i])} is below the stated lowest {float(low[i])}")
    s1 = np.concatenate(([0.0], np.cumsum(v)[:-1]))
    s2 = np.concatenate(([0.0], np.cumsum(v * v)[:-1]))
    lam = np.clip(s1 / (0.25 + s2), 0.0, BET_TRUNCATION / np.abs(low))
    return np.cumsum(np.log1p(lam * v))


def ndcg_gain_statistic(model: np.ndarray, base: np.ndarray, gain: float) -> np.ndarray:
    """``x = ndcg_model - (1 + gain) * ndcg_base`` per query (NaN where either
    is undefined): its mean is ``>= 0`` exactly when the ratio of the mean
    NDCGs is ``>= 1 + gain``. Bounded below by ``-(1 + gain)`` (NDCG in [0, 1])."""
    m = np.asarray(model, dtype=np.float64)
    b = np.asarray(base, dtype=np.float64)
    return m - (1.0 + float(gain)) * b


def ndcg_gain_log_e(model_ndcg: np.ndarray, base_ndcg: np.ndarray, gain: float) -> float:
    """``log`` of the NDCG half's e-process over the queries both rankers
    define (arrival order): the null is "the relative NDCG gain is below
    ``gain``" (:func:`ndcg_gain_statistic`, lowest ``-(1 + max(gain, 0))``).
    The ONE rule of the NDCG half: the live gate (:func:`gate_evidence`) and
    the offline ship decision (``training/eval_harness``) both call it."""
    m = np.asarray(model_ndcg, dtype=np.float64)
    b = np.asarray(base_ndcg, dtype=np.float64)
    ok = ~np.isnan(m) & ~np.isnan(b)
    lk = betting_log_e_process(ndcg_gain_statistic(m[ok], b[ok], gain),
                               lowest=-(1.0 + max(float(gain), 0.0)))
    return float(lk[-1]) if lk.size else 0.0


def ndcg_gain_e(model_ndcg: np.ndarray, base_ndcg: np.ndarray, *,
                gain: float = UNLOCK_MIN_REL_GAIN) -> float:
    """The e-value that the relative NDCG gain is at least ``gain`` (``>= 1 /
    alpha`` = shown at error ``alpha``)."""
    return math.exp(min(ndcg_gain_log_e(model_ndcg, base_ndcg, gain), 700.0))


@dataclass(frozen=True)
class GateEvidence:
    """The anytime-valid evidence on the two halves of the bar.

    ``ndcg_e`` / ``mrr_e``: the current value of each half's e-process
    (``K_t``); a half is shown once its value is ``>= 1 / alpha``
    (``mrr_e``: evidence that the cited node's MRR is not below cosine's by
    more than ``margin``). ``ndcg_gain_lb``: a lower bound of the relative
    NDCG gain — the largest value on a grid of step
    :data:`LOWER_BOUND_GRID_STEP` such that the evidence rejects every grid
    value up to it (``-inf`` when even the lowest is not rejected); it is
    for people, approximate to the grid step, and the decision never reads
    it. ``mrr_diff_lb``: the same for the (exposure-weighted) cited-node
    MRR difference. ``n_ndcg`` / ``n_cited``: the queries each half used.
    ``alpha``: the error budget.
    """

    ndcg_e: float
    mrr_e: float
    ndcg_gain_lb: float
    mrr_diff_lb: float
    alpha: float
    n_ndcg: int
    n_cited: int
    margin: float = MRR_NONINFERIORITY_MARGIN

    @property
    def threshold(self) -> float:
        return 1.0 / self.alpha

    @property
    def ndcg_shown(self) -> bool:
        return self.ndcg_e >= self.threshold

    @property
    def mrr_shown(self) -> bool:
        return self.mrr_e >= self.threshold


#: The resolution of the displayed lower bounds (:class:`GateEvidence`).
LOWER_BOUND_GRID_STEP = 0.01


def _sup_rejected(log_e_at: Callable[[float], float], lo: float, hi: float,
                  alpha: float, step: float = LOWER_BOUND_GRID_STEP) -> float:
    """A lower bound from the e-processes: scan the grid ``lo, lo + step, ...,
    hi`` upward and return the last value before the first one whose null
    the evidence does NOT reject (``-inf`` when ``lo`` is not rejected,
    ``hi`` when none fails). Every grid value up to the returned one is
    rejected, whatever the shape of ``t -> log_e_at(t)``: with plug-in bets
    that depend on ``t`` the e-process need not fall monotonically as ``t``
    rises, so a bisection could report a value above a non-rejected one
    (round-3 review B4-L2). Approximate to ``step``; for display only."""
    thr = math.log(1.0 / alpha)
    n = int(math.floor((hi - lo) / step + 1e-9)) + 1
    last = float("-inf")
    for i in range(n):
        t = round(lo + i * step, 9)  # exact grid values (no -0.010000000000000009)
        if not log_e_at(t) >= thr:
            return last
        last = t
    return last


def weighted_mrr_statistic(model_mrr: np.ndarray, base_mrr: np.ndarray,
                           weight: "np.ndarray | None" = None,
                           weight_max: "np.ndarray | float | None" = None,
                           ) -> "tuple[np.ndarray, np.ndarray]":
    """The MRR half's per-query difference ``w * (mrr_model - mrr_base)`` on
    the queries both define, and each one's a-priori bound ``W`` (the
    statistic lies in ``[-W, W]``). Without weights ``w = W = 1``. The one
    home of this statistic (the live gate and the offline split)."""
    m = np.asarray(model_mrr, dtype=np.float64)
    b = np.asarray(base_mrr, dtype=np.float64)
    ok = ~np.isnan(m) & ~np.isnan(b)
    d = m[ok] - b[ok]
    if weight is None:
        return d, np.ones_like(d)
    w = np.asarray(weight, dtype=np.float64)[ok]
    wmax = np.broadcast_to(np.asarray(1.0 if weight_max is None else weight_max,
                                      dtype=np.float64), m.shape)[ok]
    if np.any(~np.isfinite(w)) or np.any(w < 0) or np.any(w > wmax + 1e-9):
        raise ValueError("an MRR weight is negative, undefined or above its stated bound")
    return w * d, np.maximum(wmax, 1e-12)


def mrr_noninferiority_log_e(d: np.ndarray, bound: np.ndarray, *,
                             margin: float = MRR_NONINFERIORITY_MARGIN,
                             shift: float = 0.0) -> float:
    """``log`` of the MRR half's e-process over the statistic ``d`` (from
    :func:`weighted_mrr_statistic`, bounds ``bound``): the null is
    ``E[d] <= shift - margin``; ``shift = 0`` is the decision (non-inferior
    within ``margin``), other shifts invert it into a lower bound."""
    mu0 = float(shift) - float(margin)
    lk = betting_log_e_process(d - mu0, lowest=-np.asarray(bound, dtype=np.float64) - mu0)
    return float(lk[-1]) if lk.size else 0.0


def mrr_noninferiority_e(model_mrr: np.ndarray, base_mrr: np.ndarray, *,
                         margin: float = MRR_NONINFERIORITY_MARGIN,
                         weight: "np.ndarray | None" = None,
                         weight_max: "np.ndarray | float | None" = None) -> float:
    """The e-value that the cited node's MRR is not below the baseline's by
    more than ``margin`` (``>= 1 / alpha`` = shown at error ``alpha``). The
    ONE rule of the MRR half: the live gate (:func:`gate_evidence`) and the
    offline ship decision (``training/eval_harness``) both call it."""
    d, bound = weighted_mrr_statistic(model_mrr, base_mrr, weight, weight_max)
    return math.exp(min(mrr_noninferiority_log_e(d, bound, margin=margin), 700.0))


def gate_evidence(model: QueryMetrics, base: QueryMetrics, *, min_ndcg_gain: float,
                  alpha: float = GATE_ERROR_BUDGET,
                  mrr_margin: float = MRR_NONINFERIORITY_MARGIN,
                  mrr_weight: "np.ndarray | None" = None,
                  mrr_weight_max: "np.ndarray | float | None" = None) -> GateEvidence:
    """The bar's two halves as anytime-valid evidence over a record's
    per-query metrics (both rankers on the SAME queries, in arrival order).

    NDCG half: the e-process of :func:`ndcg_gain_statistic` at
    ``min_ndcg_gain`` (null: the gain is below the bar). MRR half: the
    non-inferiority e-process of :func:`mrr_noninferiority_log_e` over
    ``w * (mrr_model - mrr_base)`` on the queries both define (the citing
    ones; null: the cited node's MRR is below the baseline's by more than
    ``mrr_margin``). ``mrr_weight`` / ``mrr_weight_max``: per query, the
    exposure weight and its a-priori bound (``None`` = 1; the module
    docstring). The lower bounds scan the same e-processes over the tested
    value and are for people; the decision reads the e-values at the bar.
    """
    m_nd = np.asarray(model.ndcg, dtype=np.float64)
    b_nd = np.asarray(base.ndcg, dtype=np.float64)
    m_mr = np.asarray(model.mrr, dtype=np.float64)
    b_mr = np.asarray(base.mrr, dtype=np.float64)
    if not (len(m_nd) == len(b_nd) == len(m_mr) == len(b_mr)):
        raise ValueError("the evidence needs both rankers' metrics on the same queries")
    if mrr_weight is not None and len(np.asarray(mrr_weight)) != len(m_mr):
        raise ValueError("one MRR weight per query")
    if not 0.0 < alpha < 1.0:
        raise ValueError(f"alpha must be in (0, 1), got {alpha}")
    if not 0.0 <= mrr_margin < 1.0:
        raise ValueError(f"the MRR margin must be in [0, 1), got {mrr_margin}")
    ok = ~np.isnan(m_nd) & ~np.isnan(b_nd)
    m_nd, b_nd = m_nd[ok], b_nd[ok]
    d, bound = weighted_mrr_statistic(m_mr, b_mr, mrr_weight, mrr_weight_max)

    def nd_log_e(g: float) -> float:
        return ndcg_gain_log_e(m_nd, b_nd, g)

    def mr_log_e(t: float) -> float:
        # null: E[d] <= t (the margin is folded in by the caller's t)
        return mrr_noninferiority_log_e(d, bound, margin=0.0, shift=t)

    # the displayed MRR bound is scanned over [-1, 1] (the scale of an MRR
    # difference; the scan stops at the first non-rejected value, so it
    # costs ~(bound + 1) / step e-process evaluations)
    return GateEvidence(
        ndcg_e=math.exp(min(nd_log_e(min_ndcg_gain), 700.0)),
        mrr_e=math.exp(min(mr_log_e(-mrr_margin), 700.0)),
        ndcg_gain_lb=_sup_rejected(nd_log_e, -1.0, 1.0, alpha) if m_nd.size else float("-inf"),
        mrr_diff_lb=(_sup_rejected(mr_log_e, -1.0 + LOWER_BOUND_GRID_STEP,
                                   1.0 - LOWER_BOUND_GRID_STEP, alpha)
                     if d.size else float("-inf")),
        alpha=float(alpha), n_ndcg=int(m_nd.size), n_cited=int(d.size),
        margin=float(mrr_margin),
    )


# ---------------------------------------------------------------------------
# Offline: model selection and the global-weights precondition
# ---------------------------------------------------------------------------

def selection_key(ndcg: float, cos_ndcg: float, mrr: float, cos_mrr: float, *,
                  min_rel_gain: float = UNLOCK_MIN_REL_GAIN) -> "tuple[int, int, float]":
    """How checkpoints of a training run are compared on a validation split:
    by the two-legged bar first, NDCG second (review 2026-12-11 finding 6:
    selecting on NDCG alone picks exactly the centrality-friendly winners the
    cited-MRR half rejects). ``(clears both halves, keeps the cited node's
    MRR within :data:`MRR_NONINFERIORITY_MARGIN` of cosine's, NDCG)`` — the
    larger tuple wins (a point comparison: a checkpoint is SELECTED here, the
    confident test is the ship decision's). A split with no citing query cannot
    show the MRR half (0)."""
    def fin(v: Optional[float]) -> bool:
        return v is not None and math.isfinite(v)

    mrr_ok = fin(mrr) and fin(cos_mrr) and mrr >= cos_mrr - MRR_NONINFERIORITY_MARGIN
    gain = relative_gain(ndcg, cos_ndcg) if fin(ndcg) and fin(cos_ndcg) else float("nan")
    both = mrr_ok and fin(gain) and gain >= min_rel_gain
    return int(both), int(mrr_ok), float(ndcg) if fin(ndcg) else float("-inf")


def global_weights_refusal(users: "list[str] | tuple[str, ...] | set[str]",
                           louo_verdict: "Optional[dict[str, Any]]", *,
                           min_users: int = MIN_GLOBAL_USERS) -> Optional[str]:
    """Why GLOBAL weights (one model for every user) must not be produced or
    shipped, or ``None`` when they may.

    Owner ruling 2026-11-12: no global weights until data from many users
    exists, evaluated leave-one-USER-out. ``users``: the distinct
    (pseudonymous) users the training data spans. ``louo_verdict``: the
    leave-one-user-out evaluation's verdict (``{"passes", "users",
    "reasons"}``, ``training/transfer.py louo``) or ``None`` when there is
    none. Per-project models are not global weights and never pass here.
    """
    distinct = sorted({str(u) for u in users})
    if len(distinct) < min_users:
        return (f"global weights need training data from at least {min_users} distinct users; "
                f"this data spans {len(distinct)}")
    if louo_verdict is None:
        return "global weights need a passing leave-one-user-out evaluation; none was given"
    louo_users = sorted({str(u) for u in louo_verdict.get("users") or []})
    if louo_users != distinct:
        return (f"the leave-one-user-out evaluation covers {len(louo_users)} users, not the "
                f"{len(distinct)} the training data spans: evaluate the same data")
    if not louo_verdict.get("passes"):
        why = "; ".join(louo_verdict.get("reasons") or []) or "no reason recorded"
        return f"the leave-one-user-out evaluation does not pass: {why}"
    return None

