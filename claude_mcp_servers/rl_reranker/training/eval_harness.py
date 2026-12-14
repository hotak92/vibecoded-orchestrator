# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Ranking evaluation for the RL reranker: model vs plain cosine ordering.

Pure numpy; no torch, no I/O. ``shard_trainer`` produces per-sample scores and
calls :func:`evaluate_split`; :func:`ship_decision` applies the owner's unlock
bar; :func:`render_markdown` turns a report into the summary that may be
committed (it carries hashed project ids only).

Definitions (per query = one retrieval with its citation):

* the candidate set is every node that has both a vector and a training
  target (the trainer's sample set for that query);
* **NDCG@k**: gain = the training target (continuous, in [0, 1]); discount
  ``1 / log2(rank + 1)``; ideal = the same gains sorted descending. Queries
  whose ideal DCG is 0 carry no ranking information and are skipped;
* **MRR@k / Recall@k**: relevant = the node's title appears literally in the
  answer (``literal_cited``) — sharper than the binary ``cited`` flag, which
  is positive for ~69% of judgments — and plain cosine ranks it in its top
  ``GATE_EXPOSURE_TOP_K`` (10): the caller passes
  ``ranking_metrics.exposure_matched_relevance``, the live gate's rule.
  Queries with no relevant node are skipped for these two;
* **cosine baseline**: nodes ordered by the cosine between the query vector
  and the node vector (computed from the exported vectors, so it is the same
  cosine the model sees as an input);
* ties keep the logged order (stable sort), for every ranker alike.

Unlock bar (owner rulings 2026-11-11 / 2026-11-12), BOTH legs on EVERY
required split — the time hold-out (a later window, after a purge gap), the
project hold-out (projects never trained on) and every judged project row of
each: relative NDCG@10 gain over cosine of at least +2% AND the MRR@10 of the
literally cited node NOT INFERIOR to cosine's (the second leg is what stops a
model that ranks generic, "central" nodes first: that raises the
answer-cosine NDCG and buries the node the answer named). Non-inferiority
(owner ruling 2026-12-13, the same rule as the live gate): a split's MRR leg
passes when the e-value that the cited node's MRR is not below cosine's by
more than ``MRR_NONINFERIORITY_MARGIN`` (0.01) reaches ``1 /
GATE_ERROR_BUDGET`` (``ranking_metrics.mrr_noninferiority_e``) and the point
estimate is within the margin; a judged project row fails when its point
estimate is below cosine's by more than the margin. The NDCG leg likewise
needs the point estimate at the bar AND the live gate's e-value that the gain
is at least the bar (``ranking_metrics.ndcg_gain_e``, round-4 review R4-L4:
one rule offline and live). Queries a served model answered (the logged
``rl_used``) carry the live gate's exposure weights (``exposure`` module,
built by the caller: :func:`evaluate_split` ``sample_weight``). A project with
fewer than ``min_project_queries`` evaluated queries (``MIN_PROJECT_CITED_QUERIES``
citing ones for the MRR leg) is reported but not judged (too few queries to
tell a regression from noise). A whole split is judged only from the serving
gate's own minimums on: ``MIN_SPLIT_QUERIES`` (300) evaluated queries and
``MIN_SPLIT_CITED_QUERIES`` (50) citing ones; a smaller split fails, it is
never waved through (an MRR mean over a handful of citations is noise).
Before 2026-12-11 the decision read NDCG only (review
RL-TRAINING-METHOD-REVIEW-KIMI-2026-12-11 finding 1).
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

import numpy as np

# The metric primitives and the bar live in ONE home shared with the server's
# per-project serving gate (``online_learning``); re-exported here so every
# report keeps reading them from this module.
from ..ranking_metrics import (  # noqa: F401 — re-exported API
    GATE_ERROR_BUDGET,
    GATE_MIN_CITED_QUERIES,
    GATE_MIN_QUERIES,
    MRR_NONINFERIORITY_MARGIN as MRR_NONINFERIORITY_MARGIN,
    mrr_noninferiority_e,
    ndcg_gain_e,
    K as K,
    MIN_GLOBAL_USERS as MIN_GLOBAL_USERS,
    UNLOCK_MIN_REL_GAIN as UNLOCK_MIN_REL_GAIN,
    global_weights_refusal as global_weights_refusal,
    QueryMetrics as QueryMetrics,
    _order as _order,
    dcg_at_k as dcg_at_k,
    mrr_at_k as mrr_at_k,
    ndcg_at_k as ndcg_at_k,
    per_query_metrics as per_query_metrics,
    recall_at_k as recall_at_k,
    relative_gain as relative_gain,
)
from ..exposure import query_mrr_weights, served_weight_bound

#: Projects with fewer evaluated queries than this are reported, not judged.
MIN_PROJECT_QUERIES = 100
#: The MRR leg of a project row is judged from this many citing queries on
#: (the serving gate's own minimum: below it a mean MRR difference is noise).
MIN_PROJECT_CITED_QUERIES = GATE_MIN_CITED_QUERIES
#: A required split (time hold-out, project hold-out) passes only with at
#: least this many evaluated queries and this many citing ones: the serving
#: gate's minimums, applied offline too (coordinator 2026-12-11: report a
#: shortfall, never lower the minimum).
MIN_SPLIT_QUERIES = GATE_MIN_QUERIES
MIN_SPLIT_CITED_QUERIES = GATE_MIN_CITED_QUERIES


def bootstrap_rel_gain_ci(
    model_vals: np.ndarray,
    base_vals: np.ndarray,
    *,
    n_boot: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> tuple[float, float]:
    """Percentile CI of the relative mean gain, resampling queries."""
    mask = ~(np.isnan(model_vals) | np.isnan(base_vals))
    m, b = model_vals[mask], base_vals[mask]
    if m.size == 0:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, m.size, size=(n_boot, m.size))
    mm = m[idx].mean(axis=1)
    bm = b[idx].mean(axis=1)
    rel = (mm - bm) / np.where(bm > 0, bm, np.nan)
    lo, hi = np.nanpercentile(rel, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return float(lo), float(hi)


def _summ(model: QueryMetrics, base: QueryMetrics, sel: np.ndarray) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in ("ndcg", "mrr", "recall"):
        mv = getattr(model, name)[sel]
        bv = getattr(base, name)[sel]
        ok = ~(np.isnan(mv) | np.isnan(bv))
        n = int(ok.sum())
        mmean = float(mv[ok].mean()) if n else float("nan")
        bmean = float(bv[ok].mean()) if n else float("nan")
        out[name] = {
            "n_queries": n,
            "cosine": round(bmean, 5),
            "model": round(mmean, 5),
            "rel_gain": round(relative_gain(mmean, bmean), 5) if n else None,
        }
    return out


def evaluate_split(
    *,
    model_scores: np.ndarray,
    cosine_scores: np.ndarray,
    gains: np.ndarray,
    relevant: np.ndarray,
    first: np.ndarray,
    count: np.ndarray,
    project: np.ndarray,
    task_type: np.ndarray,
    project_names: list[str],
    task_type_names: list[str],
    extra_baselines: Optional[dict[str, np.ndarray]] = None,
    min_project_queries: int = MIN_PROJECT_QUERIES,
    k: int = K,
    n_boot: int = 1000,
    sample_weight: Optional[np.ndarray] = None,
    served: Optional[np.ndarray] = None,
) -> dict[str, Any]:
    """Model vs cosine on one evaluation split (arrays cover only its queries).

    ``sample_weight`` (per sample) / ``served`` (per query): the exposure
    weights of the queries a served model answered — the live gate's rule,
    ``exposure.sample_weights`` (the caller builds them: it knows each
    query's project and logged ``rl_used``). ``None`` = every query was
    answered with the plain order (weight 1). The gains are weighted per
    sample and the MRR leg's statistic per query (the mean weight of its
    cited candidates, bounded by ``exposure.served_weight_bound``), exactly
    as ``online_learning.score_round`` does."""
    gains = np.asarray(gains)
    if sample_weight is not None:
        gains = gains * np.asarray(sample_weight, dtype=gains.dtype)
    m = per_query_metrics(model_scores, gains, relevant, first, count, k)
    b = per_query_metrics(cosine_scores, gains, relevant, first, count, k)
    srv = (np.zeros(len(first), dtype=bool) if served is None
           else np.asarray(served, dtype=bool))
    mrr_w = (None if sample_weight is None else
             query_mrr_weights(np.asarray(sample_weight, dtype=np.float64), relevant,
                               first, count))
    mrr_w_max = np.where(srv, served_weight_bound(), 1.0)
    allq = np.ones(len(first), dtype=bool)
    report: dict[str, Any] = {
        "k": k,
        "n_queries": int(len(first)),
        "n_samples": int(count.sum()),
        "n_served_queries": int(srv.sum()),
        "overall": _summ(m, b, allq),
    }
    lo, hi = bootstrap_rel_gain_ci(m.ndcg, b.ndcg, n_boot=n_boot)
    report["overall"]["ndcg"]["rel_gain_ci95"] = [round(lo, 5), round(hi, 5)]
    # Both legs' evidence, queries in split order, by the live gate's rules
    # (ranking_metrics.ndcg_gain_e / mrr_noninferiority_e; round-4 R4-L4).
    report["overall"]["ndcg"]["gain_e_bar"] = UNLOCK_MIN_REL_GAIN
    report["overall"]["ndcg"]["gain_e"] = float(
        min(ndcg_gain_e(m.ndcg, b.ndcg, gain=UNLOCK_MIN_REL_GAIN), 1e300))
    report["overall"]["mrr"]["margin"] = MRR_NONINFERIORITY_MARGIN
    report["overall"]["mrr"]["noninferiority_e"] = float(
        min(mrr_noninferiority_e(m.mrr, b.mrr, margin=MRR_NONINFERIORITY_MARGIN,
                                 weight=mrr_w, weight_max=mrr_w_max), 1e300))
    if extra_baselines:
        report["other_baselines_ndcg"] = {}
        for name, sc in extra_baselines.items():
            e = per_query_metrics(sc, gains, relevant, first, count, k)
            ok = ~np.isnan(e.ndcg)
            report["other_baselines_ndcg"][name] = round(float(e.ndcg[ok].mean()), 5) if ok.any() else None
    per_project = {}
    per_project_mrr = {}
    for p in np.unique(project):
        sel = project == p
        summ = _summ(m, b, sel)
        row = summ["ndcg"]
        row["judged"] = row["n_queries"] >= min_project_queries
        row["worse_than_cosine"] = bool(row["judged"] and row["model"] < row["cosine"])
        per_project[project_names[int(p)]] = row
        mrow = summ["mrr"]
        mrow["judged"] = mrow["n_queries"] >= MIN_PROJECT_CITED_QUERIES
        mrow["worse_than_cosine"] = bool(
            mrow["judged"] and mrow["model"] < mrow["cosine"] - MRR_NONINFERIORITY_MARGIN)
        per_project_mrr[project_names[int(p)]] = mrow
    report["per_project_ndcg"] = per_project
    report["per_project_mrr"] = per_project_mrr
    per_task = {}
    for t in np.unique(task_type):
        sel = task_type == t
        per_task[task_type_names[int(t)]] = _summ(m, b, sel)["ndcg"]
    report["per_task_type_ndcg"] = per_task
    return report


def split_bar_reasons(name: str, rep: dict[str, Any], *,
                      min_rel_gain: float = UNLOCK_MIN_REL_GAIN) -> list[str]:
    """Why one split's report misses the bar (empty = it clears both legs):
    the overall NDCG gain, the overall cited-node MRR, and every judged
    project row of each."""
    reasons: list[str] = []
    k = rep["k"]
    n = int(rep.get("n_queries") or 0)
    if n < MIN_SPLIT_QUERIES:
        reasons.append(f"{name}: only {n} evaluated queries; a split is judged from "
                       f"{MIN_SPLIT_QUERIES} on")
    nd = rep["overall"]["ndcg"]
    g = nd["rel_gain"]
    need = 1.0 / GATE_ERROR_BUDGET
    if g is None or not np.isfinite(g) or g < min_rel_gain:
        reasons.append(
            f"{name}: NDCG@{k} relative gain {g if g is None else round(100 * g, 2)}% "
            f"< required {round(100 * min_rel_gain, 2)}%"
        )
    elif "gain_e" not in nd:
        reasons.append(f"{name}: the report has no NDCG@{k} gain evidence (made before the "
                       "2026-12-13 rule); evaluate again")
    elif nd["gain_e"] is None:
        reasons.append(f"{name}: the NDCG@{k} gain evidence is withheld — the exposure "
                       "table was built from the evaluated queries themselves (transductive)")
    elif nd.get("gain_e_bar") != min_rel_gain:
        reasons.append(f"{name}: the NDCG@{k} gain evidence was computed for a bar of "
                       f"{nd.get('gain_e_bar')!r}, not {min_rel_gain:g}; evaluate again")
    elif not nd["gain_e"] >= need:
        reasons.append(f"{name}: the evidence that the NDCG@{k} gain is at least "
                       f"{round(100 * min_rel_gain, 2)}% is {nd['gain_e']:.3g} of the "
                       f"{need:g} needed ({nd.get('n_queries')} queries; point estimate "
                       f"{round(100 * g, 2)}%)")
    mrr = rep["overall"]["mrr"]
    if (mrr["n_queries"] or 0) < MIN_SPLIT_CITED_QUERIES:
        reasons.append(f"{name}: only {mrr['n_queries'] or 0} queries cite a node; the "
                       f"cited-node MRR@{k} leg is judged from {MIN_SPLIT_CITED_QUERIES} on")
    elif mrr["model"] < mrr["cosine"] - MRR_NONINFERIORITY_MARGIN:
        reasons.append(f"{name}: cited-node MRR@{k} {mrr['model']:.4f} below cosine's "
                       f"{mrr['cosine']:.4f} by more than the margin "
                       f"{MRR_NONINFERIORITY_MARGIN:g} ({mrr['n_queries']} citing queries)")
    elif "noninferiority_e" not in mrr:
        reasons.append(f"{name}: the report has no cited-node MRR non-inferiority evidence "
                       "(made before the 2026-12-13 rule); evaluate again")
    elif mrr["noninferiority_e"] is None:
        reasons.append(f"{name}: the cited-node MRR non-inferiority evidence is withheld — "
                       "the exposure table was built from the evaluated queries themselves "
                       "(transductive)")
    elif not mrr["noninferiority_e"] >= 1.0 / GATE_ERROR_BUDGET:
        reasons.append(f"{name}: the evidence that the cited-node MRR@{k} is not below "
                       f"cosine's by more than {MRR_NONINFERIORITY_MARGIN:g} is "
                       f"{mrr['noninferiority_e']:.3g} of the {1.0 / GATE_ERROR_BUDGET:g} "
                       f"needed ({mrr['n_queries']} citing queries)")
    for proj, row in rep["per_project_ndcg"].items():
        if row["worse_than_cosine"]:
            reasons.append(
                f"{name}: project {proj} NDCG@{k} worse than cosine "
                f"({row['model']:.4f} < {row['cosine']:.4f}, {row['n_queries']} queries)"
            )
    if "per_project_mrr" not in rep:
        reasons.append(f"{name}: the report has no per-project cited-node MRR rows (made "
                       "before the MRR leg was enforced); evaluate again")
    for proj, row in (rep.get("per_project_mrr") or {}).items():
        if row["worse_than_cosine"]:
            reasons.append(
                f"{name}: project {proj} cited-node MRR@{k} worse than cosine "
                f"({row['model']:.4f} < {row['cosine']:.4f}, {row['n_queries']} citing queries)"
            )
    return reasons


def ship_decision(
    time_report: dict[str, Any],
    project_report: Optional[dict[str, Any]],
    *,
    min_rel_gain: float = UNLOCK_MIN_REL_GAIN,
) -> dict[str, Any]:
    """Apply the unlock bar — BOTH legs (NDCG@10 gain >= ``min_rel_gain`` AND
    cited-node MRR@10 not inferior to cosine's: within
    ``MRR_NONINFERIORITY_MARGIN``, with confidence) on every required split
    and every judged project row — to one profile's hold-out reports.

    ``project_report`` is ``None`` for a single-project model (it has no
    unseen project to be judged on; its time hold-out is all there is)."""
    reasons: list[str] = split_bar_reasons("time hold-out", time_report,
                                           min_rel_gain=min_rel_gain)
    if project_report is not None:
        reasons += split_bar_reasons("project hold-out", project_report,
                                     min_rel_gain=min_rel_gain)
    return {"passes": not reasons, "reasons": reasons, "min_rel_gain": min_rel_gain,
            "legs": ["ndcg_rel_gain", "cited_mrr_noninferior"],
            "mrr_margin": MRR_NONINFERIORITY_MARGIN}


def _fmt_pct(x: Optional[float]) -> str:
    return "n/a" if x is None or not np.isfinite(x) else f"{100 * x:+.2f}%"


def _fmt_num(x: Optional[float], digits: int = 3) -> str:
    return "n/a" if x is None or not np.isfinite(x) else f"{x:.{digits}f}"


def render_markdown(reports: Iterable[dict[str, Any]]) -> str:
    """Short summary of one or more profile reports (hashed ids only)."""
    lines = ["# RL reranker evaluation", ""]
    for rep in reports:
        prof = rep["profile"]
        dec = rep["decision"]
        lines += [
            f"## {prof}: {'PASSES' if dec['passes'] else 'does not pass'} the unlock bar",
            "",
            f"Training: {rep['training']['n_train_queries']} queries, best LR "
            f"{rep['training']['best_lr']}, {rep['training']['epochs_run']} epochs, "
            f"{rep['training']['runtime_s']:.0f} s.",
            "",
            "| hold-out | queries | NDCG@10 cosine | NDCG@10 model | gain | 95% CI | "
            "MRR@10 cos/model | Recall@10 cos/model |",
            "|---|---|---|---|---|---|---|---|",
        ]
        rows = [("time_holdout", "time (latest window)"),
                ("project_holdout", f"project {rep.get('holdout_project')}")]
        rows += [(f"slice:{name}", f"time, {name.replace('_', ' ')}")
                 for name in (rep.get("time_holdout_slices") or {})]
        for key, label in rows:
            if key.startswith("slice:"):
                block = rep["time_holdout_slices"][key[len("slice:"):]]
            else:
                block = rep.get(key)
            if not block:
                continue
            r = block["overall"]
            ci = r["ndcg"].get("rel_gain_ci95", [None, None])
            lines.append(
                f"| {label} | {r['ndcg']['n_queries']} | {_fmt_num(r['ndcg']['cosine'], 4)} | "
                f"{_fmt_num(r['ndcg']['model'], 4)} | {_fmt_pct(r['ndcg']['rel_gain'])} | "
                f"{_fmt_pct(ci[0])} .. {_fmt_pct(ci[1])} | "
                f"{_fmt_num(r['mrr']['cosine'])} / {_fmt_num(r['mrr']['model'])} | "
                f"{_fmt_num(r['recall']['cosine'])} / {_fmt_num(r['recall']['model'])} |"
            )
        lines += ["", "Per project (time hold-out; NDCG@10, cited-node MRR@10):", ""]
        mrr_rows = rep["time_holdout"].get("per_project_mrr") or {}
        for proj, row in rep["time_holdout"]["per_project_ndcg"].items():
            flag = "" if row["judged"] else " (too few queries to judge)"
            m = mrr_rows.get(proj)
            mtxt = "" if m is None else (
                f"; MRR cosine {_fmt_num(m['cosine'])}, model {_fmt_num(m['model'])} on "
                f"{m['n_queries']} citing queries"
                + ("" if m["judged"] else " (too few to judge)"))
            lines.append(
                f"- {proj}: {row['n_queries']} queries, cosine {row['cosine']:.4f}, "
                f"model {row['model']:.4f} ({_fmt_pct(row['rel_gain'])}){flag}{mtxt}"
            )
        if dec["reasons"]:
            lines += ["", "Why not:", ""] + [f"- {r}" for r in dec["reasons"]]
        lines.append("")
    return "\n".join(lines)
