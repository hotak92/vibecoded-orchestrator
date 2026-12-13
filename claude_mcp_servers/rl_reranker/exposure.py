# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The exposure correction of the reranker's evidence: ONE home, used live
(``online_learning.score_round``, the serving gate's prequential record) and
offline (``training/shard_trainer`` → ``training/eval_harness``, the ship
decision of shipped weights). Pure numpy.

Why (owner ruling 2026-12-13, round-3 review B4-M1; round-4 review R4-M1).
Citations happen to nodes the agent was SHOWN. Once a project's model
serves, the agent sees the model's order, so a citation of a node the model
promoted is partly the model's own exposure: unweighted, the record would
credit the model for confirming itself. The correction weights what was
logged under the served model toward what the PLAIN order (the project's
search order, i.e. the reranker off) would have exposed.

The estimator, derived (position-based exposure model: whether a candidate
is cited, and how much the answer draws on it, depends on whether the agent
was shown it, not on which ranker showed it):

* the target policy is the plain order; the logging policy of a query is
  the plain order (the model was not served) or the served model;
* a query the plain order answered was logged under the target: every
  weight is exactly 1;
* on a query the model served, the logging policy is DETERMINISTIC given
  the query: it showed exactly the candidates flagged shown, each with
  probability 1. The Horvitz-Thompson importance weight of a shown
  candidate is therefore

      w = p_plain(n, r) / p_served = p_plain(n, r) / 1

  where ``p_plain(n, r)`` is the probability that the plain order shows a
  candidate at plain cosine rank ``r`` on a query that shows ``n``
  candidates (the calling surface fixes ``n``: a hook injection shows 3, an
  MCP search about 10 — under either policy), estimated from the queries
  the plain order answered (:class:`ExposureTable`) and floored at
  :data:`PROPENSITY_FLOOR`; then ``min(IPW_MAX_WEIGHT, w)``, which never
  binds (``w <= 1``) but is the owner's clip. A node the plain order would
  have shown anyway keeps weight ~1; a node the model promoted from a rank
  the plain order does not show weighs the floor, on EVERY query it was
  promoted on, however rarely and from however many different ranks the
  model promotes (round 3 estimated the served propensity as a shown-rate
  averaged over all served queries; with promotions spread over ranks 3-9 on
  30% of queries that average sat at the floor too and the ratio came out at
  ~1 — no correction, review R4-M1);
* a candidate the served model did NOT show weighs 1. Its citation (or the
  answer drawing on it) cannot be the served model's own exposure, so it
  carries no self-confirmation, and its evidence is against the model (the
  model ranked it below what it showed). There is no Horvitz-Thompson weight
  for it: the served policy never shows it on this query, so the plain
  order's shown branch has no logged counterpart (positivity fails). Face
  value never discounts evidence against the model;
* why not ``1 / p_plain(r)``: that is the weight from a logging policy that
  shows with probability ``p_plain`` to FULL exposure (unbiased
  learning-to-rank). Here the logging policy showed the node with
  probability 1 and the reference is the plain order: ``1 / p`` would
  multiply exactly the citations the model's own exposure produced by up to
  the clip, the reverse of the correction.

Bounds (what keeps the anytime-valid evidence valid): every weight lies in
``[PROPENSITY_FLOOR, 1]``, known before the query arrives, so a served
query's weighted MRR difference lies in ``[-1, 1]`` like a plain one
(:func:`served_weight_bound`) and the e-process bets at most
``BET_TRUNCATION / (1 - margin)`` on it: ``1 + lambda * x >= 1/2 > 0``.
The bet stays predictable (it reads earlier values only), so the wealth is
a nonnegative supermartingale under the weighted null and Ville's
inequality bounds the chance of ever serving a model that never meets the
bar by the error budget (``ranking_metrics`` module docstring). The table a
round's weights read is the one as it stood BEFORE that round, and it
counts only which candidates the plain order SHOWED — never a citation — so
no weight depends on the outcome it multiplies.

What it does not prove: that the weighted record equals the record under
plain exposure. Clipping at the floor biases served queries toward plain
cosine (the conservative side), unshown candidates are taken at face value,
and on the NDCG half's answer-cosine gains the same per-candidate weights
are a heuristic extension (an answer draws on what it was shown) — stated,
not proven.
"""
from __future__ import annotations

import numpy as np

from .ranking_metrics import GATE_EXPOSURE_TOP_K, IPW_MAX_WEIGHT, _order

#: The smallest plain-order show probability a weight uses (propensity
#: clipping, owner ruling 2026-12-13: p >= 0.05): a node the model promoted
#: from a rank the plain order never shows still weighs 0.05, not 0.
PROPENSITY_FLOOR = 0.05
#: Pseudo-count of the shrinkage of one (shown-count, rank) cell toward its
#: rank's rate pooled over every shown count: a cell seen a few times gets
#: mostly the pooled rate, a well-seen cell its own. 10 = one round's worth
#: of a rarely used surface; chosen a priori.
PROPENSITY_PRIOR_COUNT = 10.0


def within_query_ranks(scores: np.ndarray, first: np.ndarray, count: np.ndarray) -> np.ndarray:
    """Per sample: its 0-based rank within its query by ``scores``
    (descending, stable — the ranking every metric here uses)."""
    out = np.zeros(len(scores), dtype=np.int64)
    for i in range(len(first)):
        lo, hi = int(first[i]), int(first[i] + count[i])
        order = _order(np.asarray(scores[lo:hi], dtype=np.float64))
        out[lo + order] = np.arange(hi - lo, dtype=np.int64)
    return out


def exposure_strata(cos: np.ndarray, shown: np.ndarray, first: np.ndarray,
                    count: np.ndarray, top_k: int = GATE_EXPOSURE_TOP_K,
                    ) -> "tuple[np.ndarray, np.ndarray]":
    """Per sample: (plain cosine rank, capped at ``top_k`` — every rank from
    ``top_k`` on shares the last stratum; how many candidates its query
    showed, capped at ``top_k``)."""
    rank = np.minimum(within_query_ranks(cos, first, count), int(top_k))
    shown = np.asarray(shown, dtype=np.int64)
    per_q = np.array([int(shown[int(f):int(f + c)].sum()) for f, c in zip(first, count)],
                     dtype=np.int64)
    n_shown = np.repeat(np.minimum(per_q, int(top_k)), np.asarray(count, dtype=np.int64))
    return rank, n_shown


def served_weight_bound(max_weight: float = IPW_MAX_WEIGHT) -> float:
    """The a-priori bound of a served query's weight (and of its MRR
    statistic's magnitude): every weight is a floored probability, so 1,
    clipped by the owner's ``max_weight``."""
    return float(min(float(max_weight), 1.0))


class ExposureTable:
    """How often the PLAIN order shows a candidate, per (shown count ``n``,
    plain cosine rank ``r``) — the ``p_plain(n, r)`` of the module
    docstring. Counts only queries the plain order answered (the served
    model's exposure is the realized shown flag of each query, never an
    average), and only exposure: which candidates were seen and SHOWN, never
    a citation. The plain order does not depend on the project's model, so
    the table is kept when the model is replaced.
    """

    def __init__(self, top_k: int = GATE_EXPOSURE_TOP_K) -> None:
        self.top_k = int(top_k)
        self.seen = np.zeros((self.top_k + 1, self.top_k + 1), dtype=np.int64)
        self.shown = np.zeros((self.top_k + 1, self.top_k + 1), dtype=np.int64)

    def propensities(self) -> np.ndarray:
        """``p_plain[n, r]`` in ``[PROPENSITY_FLOOR, 1]``: the cell's shown
        rate shrunk toward the rank's rate pooled over every ``n``
        (:data:`PROPENSITY_PRIOR_COUNT`); a rank the plain order has never
        been seen at counts as never shown (the floor — no evidence it would
        show the node, so a citation there is treated as the served model's
        own exposure)."""
        seen_r = self.seen.sum(axis=0).astype(np.float64)
        shown_r = self.shown.sum(axis=0).astype(np.float64)
        pooled = np.divide(shown_r, seen_r, out=np.zeros_like(shown_r), where=seen_r > 0)
        m = PROPENSITY_PRIOR_COUNT
        p = (self.shown + m * pooled[None, :]) / (self.seen + m)
        return np.clip(p, PROPENSITY_FLOOR, 1.0)

    def counts_of(self, rank: np.ndarray, n_shown: np.ndarray, shown: np.ndarray,
                  served: np.ndarray) -> np.ndarray:
        """``(2 [seen, shown], n, r)`` counts of the samples of plain-order
        queries (``served`` per sample: samples of served queries add
        nothing)."""
        out = np.zeros((2, self.top_k + 1, self.top_k + 1), dtype=np.int64)
        keep = ~np.asarray(served, dtype=bool)
        n_ = np.asarray(n_shown, dtype=np.int64)[keep]
        r_ = np.asarray(rank, dtype=np.int64)[keep]
        np.add.at(out[0], (n_, r_), 1)
        np.add.at(out[1], (n_, r_), np.asarray(shown, dtype=np.int64)[keep])
        return out

    def add(self, counts: np.ndarray) -> None:
        self.seen += counts[0]
        self.shown += counts[1]

    def arrays(self) -> "dict[str, np.ndarray]":
        return {"exp_seen": self.seen.copy(), "exp_shown": self.shown.copy()}

    def load_arrays(self, d: "dict[str, np.ndarray]") -> None:
        seen, shown = np.asarray(d["exp_seen"]), np.asarray(d["exp_shown"])
        if seen.shape != self.seen.shape or shown.shape != self.shown.shape:
            raise ValueError("exposure table of another shape")
        self.seen, self.shown = seen.astype(np.int64), shown.astype(np.int64)

    def as_status(self) -> "dict[str, list[float]]":
        """``p_plain`` per shown count the plain order has been seen at
        (JSON-safe, for ``/project_status``)."""
        p = self.propensities()
        return {str(n): [round(float(x), 4) for x in p[n]]
                for n in range(self.top_k + 1) if self.seen[n].sum() > 0}


def sample_weights(propensity: np.ndarray, rank: np.ndarray, n_shown: np.ndarray,
                   shown: np.ndarray, served: np.ndarray,
                   max_weight: float = IPW_MAX_WEIGHT) -> np.ndarray:
    """Per sample, the exposure weight of the module docstring:
    ``min(max_weight, p_plain[n, r])`` for a candidate a SERVED query showed,
    1 for every other sample. ``served`` is per sample."""
    w = np.ones(len(rank), dtype=np.float64)
    hit = np.asarray(served, dtype=bool) & np.asarray(shown, dtype=bool)
    if hit.any():
        p = np.asarray(propensity, dtype=np.float64)[np.asarray(n_shown)[hit],
                                                     np.asarray(rank)[hit]]
        w[hit] = np.minimum(float(max_weight), np.maximum(PROPENSITY_FLOOR, p))
    return w


def query_mrr_weights(w: np.ndarray, relevant: np.ndarray, first: np.ndarray,
                      count: np.ndarray) -> np.ndarray:
    """Per query: the mean weight of its counted cited candidates (1 for a
    query citing none — its MRR is undefined anyway)."""
    out = np.ones(len(first), dtype=np.float64)
    rel = np.asarray(relevant, dtype=bool)
    for i in range(len(first)):
        lo, hi = int(first[i]), int(first[i] + count[i])
        r = rel[lo:hi]
        if r.any():
            out[i] = float(np.mean(w[lo:hi][r]))
    return out


def plain_table(cos: np.ndarray, shown: np.ndarray, first: np.ndarray, count: np.ndarray,
                served: np.ndarray, top_k: int = GATE_EXPOSURE_TOP_K) -> ExposureTable:
    """An :class:`ExposureTable` of the plain-order queries among ``first``
    / ``count`` (``served`` per query) — the offline path's table, built
    from exposure only."""
    t = ExposureTable(top_k)
    rank, n_shown = exposure_strata(cos, shown, first, count, top_k)
    t.add(t.counts_of(rank, n_shown, shown, np.repeat(np.asarray(served, dtype=bool),
                                                     np.asarray(count, dtype=np.int64))))
    return t
