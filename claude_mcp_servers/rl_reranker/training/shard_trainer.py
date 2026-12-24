# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Train the shipped RL reranker from export shards (multi-project, per profile).

Input: one or more directories written by ``rl_reranker.training.export`` (this
machine's, plus any a volunteer shared). Output: a checkpoint in the layout
``bundled_weights.py`` expects, an evaluation report (JSON + markdown), and —
through the ``ship`` sub-command — the bundled weights + manifest, written
only when BOTH profiles pass the unlock bar (owner rule: qwen3 and arctic ship
together, never one alone) AND the global-weights precondition holds (owner
ruling 2026-11-12: data from at least ``ranking_metrics.MIN_GLOBAL_USERS``
distinct users and a passing leave-one-USER-out evaluation,
``transfer.py louo``).

Pipeline for one profile (``train`` sub-command; method fix 2026-12-11,
review RL-TRAINING-METHOD-REVIEW-KIMI-2026-12-11):

1. load every export's shard for the profile; vectors stay float16 and are
   moved to the GPU once (or kept on the CPU), samples are index arrays;
   which nodes were SHOWN comes from the logged ``shown_rank``;
2. split by query, never inside a query: the PROJECT hold-out (one whole
   project, never trained on), then of the remaining queries the latest
   ``--time-holdout`` share by time is the TIME hold-out, the ``--val`` share
   before it is the validation set (LR choice + early stopping), and the rest
   trains; ``--purge-hours`` (default :data:`DEFAULT_PURGE_HOURS`) of queries
   before each later split are left out, so a split does not start with
   near-copies of the work trained on just before it. ``--per-project P``
   trains and judges ONE project on its own time windows instead (the
   per-project product; such a model is never shipped);
3. cap any project's share of each training epoch (``--project-cap``) by
   subsampling its queries per epoch, so a shipped generic model is not one
   project's model;
4. LR sweep, one seeded run per LR, starting from a network that ranks
   exactly like cosine (the ``v2r`` cosine-residual architecture):
   query-grouped mini-batches, the usage label (``objective.LossConfig``:
   the SHOWN nodes — cited 1, not cited 0 — plus the cited candidates that
   were not shown as their own weaker label kind, never an unshown
   uncited one; the answer-cosine target only breaks ties), a within-query
   listwise loss; the best epoch
   and LR are chosen by the two-legged bar first, NDCG second
   (``ranking_metrics.selection_key``);
5. the selected model is scored on both hold-outs against plain cosine
   ordering (``eval_harness``) and the unlock bar — NDCG gain AND cited-node
   MRR, every split and judged project row — is applied. The report adds
   anti-memorisation slices of the time hold-out (queries whose cited nodes
   were never cited in training vs. ones that were; sessions never seen in
   training): a gain that lives only on seen nodes is memorisation.

Model inputs are built exactly like ``RLModel._build_inputs`` builds them at
serving time: slot 0 the query, slot 1 the node, slots 2..6 the linked vectors
(present ones first, in random order, the rest NULL padding), per-slot cosines
``(cos(q, x), cos(n, x))``. The profile's linked-slot mask
(:func:`rl_model.linked_slots_masked`) is applied here and by the server's
scoring path alike. A node type outside the builtins gets the embedding a
serving model gives a type it registers on the fly: the mean of the builtin
rows.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import numpy as np

from . import eval_harness
from .export import load_profile_shard
from ..exposure import ExposureTable, exposure_strata, plain_table, sample_weights
from ..ranking_metrics import (
    K as RANK_K,
    exposure_matched_relevance,
    selection_key,
    top_n_mask,
)
from ..rl_model import (
    DEFAULT_NEW_ARCH,
    LINKED_SLOTS_MASKED_PROFILES,
    N_ENTITY_TYPES as N_ENTITY_TYPES,  # re-exported (tests read st.N_ENTITY_TYPES)
    WEIGHT_DECAY,
    RLModel,
)

# PyTorch is a hard requirement of training: a missing torch fails here, at
# import, with the ImportError that names it (the VCO venv carries torch).
import torch

# The per-batch objective and the input builder live in ONE home shared with
# the server's per-project online learning (``rl_reranker/objective.py``);
# re-exported here, where the trainer, ``transfer`` and the tests read them.
from ..objective import (  # noqa: E402,F401 — re-exported API
    OTHER_TYPE_ROW as OTHER_TYPE_ROW,
    TYPE_CODE_OTHER as TYPE_CODE_OTHER,
    LossConfig as LossConfig,
    _cos as _cos,
    _segment_log_softmax as _segment_log_softmax,
    _type_rows as _type_rows,
    batch_loss as batch_loss,
    build_inputs as build_inputs,
    cosine_scores as cosine_scores,
    drop_entities as drop_entities,
    random_rotation as random_rotation,
    score_samples as score_samples,
    sync_other_type_row as sync_other_type_row,
    within_query_listwise_loss as within_query_listwise_loss,
    within_query_pair_loss as within_query_pair_loss,
)

#: Hours of queries left out before each later-in-time split (review
#: 2026-12-11 finding 6: consecutive queries of one task look alike, and a
#: split that starts right after training measures recall of the same task).
#: 24 h; run the 7-day sensitivity with ``--purge-hours 168``.
DEFAULT_PURGE_HOURS = 24.0


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class TrainData:
    profile: str
    device: Any
    vectors: Any                 # torch (V, D) float16
    # per sample (torch, on device)
    q_vec: Any
    node_vec: Any
    linked_vec: Any              # (N, MAX_LINKED) long, -1 = none
    linked_type: Any             # (N, MAX_LINKED) long (export type codes)
    node_type: Any
    target: Any                  # float32 (the answer-cosine target)
    weight: Any                  # float32 (soft-label weight per sample)
    sample_query: Any            # long, global query id per sample
    literal: Any                 # bool: literally cited
    shown: Any                   # bool: shown to the agent (see load_training_data)
    # per sample (numpy, for evaluation)
    np_target: np.ndarray
    np_literal: np.ndarray
    np_cos_qn: np.ndarray
    np_score: np.ndarray
    np_shown_rank: np.ndarray
    np_shown: np.ndarray
    np_node_vec: np.ndarray      # global vector row of the node (node identity)
    # per query (numpy)
    q_first: np.ndarray
    q_count: np.ndarray
    q_ts: np.ndarray
    q_project: np.ndarray
    q_task_type: np.ndarray
    q_session: np.ndarray        # global session group (-1 = unknown)
    q_rl_used: np.ndarray        # int8: 1 = a served model's order, 0 = plain, -1 = unknown
    project_names: list[str]
    task_type_names: list[str]
    project_users: list[str]     # per project: the pseudonymous user of its export

    @property
    def users(self) -> list[str]:
        """The distinct users the data spans (one per export machine)."""
        return sorted(set(self.project_users))


def shown_mask(shown_rank: np.ndarray, score: np.ndarray, first: np.ndarray,
               count: np.ndarray) -> np.ndarray:
    """Per sample: was the node SHOWN to the agent? The logged ``shown_rank``
    (>= 0) decides; a query logged without any (searches before v0.2.73)
    falls back to its first ``K`` nodes in search order (the export's logged
    search ``score``, descending) — ``online_learning.shown_flags`` applies
    the same rule to live events."""
    shown = np.asarray(shown_rank) >= 0
    if len(first) == 0:
        return shown
    per_q = np.add.reduceat(shown.astype(np.int64), first)
    lacking = np.flatnonzero(per_q == 0)
    if lacking.size:
        sc = np.nan_to_num(np.asarray(score, dtype=np.float64), nan=-np.inf)
        top = top_n_mask(sc, first[lacking], count[lacking],
                         np.full(lacking.size, RANK_K))
        shown = shown | top
    return shown


def _resolve_device(spec: str) -> Any:
    if spec == "auto":
        return torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    return torch.device(spec)


def load_training_data(export_dirs: list[Path], profile: str, device: str = "auto") -> TrainData:
    """Concatenate the profile's shards of every export into one dataset."""
    dev = _resolve_device(device)
    vec_parts, per_sample, per_query = [], [], []
    projects: list[str] = []
    project_users: list[str] = []
    task_types: list[str] = []
    v_off = s_off = sess_off = 0
    for ei, d in enumerate(export_dirs):
        sh = load_profile_shard(Path(d), profile)
        V = sh.vectors.shape[0]
        nq = len(sh.queries["vec"])
        if nq == 0:
            continue
        p_map = np.array([len(projects) + i for i in range(len(sh.projects))], dtype=np.int64)
        projects.extend(f"{h}" if len(export_dirs) == 1 else f"{ei}:{h}" for h in sh.projects)
        project_users.extend(sh.user for _ in sh.projects)
        sess = sh.queries.get("session")
        sess = (np.full(nq, -1, dtype=np.int64) if sess is None
                else np.where(sess >= 0, sess.astype(np.int64) + sess_off, -1))
        sess_off = max(sess_off, int(sess.max()) + 1) if nq else sess_off
        used = sh.queries.get("rl_used")  # absent before export format 2
        rl_used = (np.full(nq, -1, dtype=np.int8) if used is None
                   else np.asarray(used, dtype=np.int8))
        t_map = []
        for t in sh.task_types:
            if t not in task_types:
                task_types.append(t)
            t_map.append(task_types.index(t))
        t_map_arr = np.array(t_map or [0], dtype=np.int64)
        s = sh.samples
        q = sh.queries
        # query id per sample, from the query's [first, first+count) range
        sample_q = np.repeat(np.arange(nq, dtype=np.int64), q["n_samples"].astype(np.int64))
        q_global_off = sum(len(x["first"]) for x in per_query)
        per_sample.append({
            "q_vec": q["vec"].astype(np.int64)[sample_q] + v_off,
            "node_vec": s["node_vec"].astype(np.int64) + v_off,
            "linked_vec": np.where(s["linked_vec"] >= 0, s["linked_vec"].astype(np.int64) + v_off, -1),
            "linked_type": s["linked_type"].astype(np.int64),
            "node_type": s["node_type"].astype(np.int64),
            "target": s["target"].astype(np.float32),
            "weight": q["weight"].astype(np.float32)[sample_q],
            "sample_query": sample_q + q_global_off,
            "literal": s["literal_cited"].astype(np.int8),
            "cos_qn": s["cos_qn"].astype(np.float32),
            "score": s["score"].astype(np.float32),
            "shown_rank": s["shown_rank"].astype(np.int32),
            "shown": shown_mask(s["shown_rank"], s["score"],
                                q["first_sample"].astype(np.int64),
                                q["n_samples"].astype(np.int64)),
        })
        per_query.append({
            "first": q["first_sample"].astype(np.int64) + s_off,
            "count": q["n_samples"].astype(np.int64),
            "ts": q["ts_hour_ms"].astype(np.int64),
            "project": p_map[q["project"].astype(np.int64)],
            "task_type": t_map_arr[q["task_type"].astype(np.int64)],
            "session": sess,
            "rl_used": rl_used,
        })
        vec_parts.append(np.asarray(sh.vectors))
        v_off += V
        s_off += len(s["target"])
    if not per_query:
        raise ValueError(f"no {profile} queries in {export_dirs}")

    def cat(key: str, src: list[dict[str, np.ndarray]]) -> np.ndarray:
        return np.concatenate([x[key] for x in src])

    vectors = torch.from_numpy(np.concatenate(vec_parts)).to(dev)

    def to_dev(key: str, dtype: Any) -> Any:
        return torch.from_numpy(cat(key, per_sample)).to(dev, dtype=dtype)

    return TrainData(
        profile=profile,
        device=dev,
        vectors=vectors,
        q_vec=to_dev("q_vec", torch.long),
        node_vec=to_dev("node_vec", torch.long),
        linked_vec=to_dev("linked_vec", torch.long),
        linked_type=to_dev("linked_type", torch.long),
        node_type=to_dev("node_type", torch.long),
        target=to_dev("target", torch.float32),
        weight=to_dev("weight", torch.float32),
        sample_query=to_dev("sample_query", torch.long),
        literal=to_dev("literal", torch.bool),
        shown=to_dev("shown", torch.bool),
        np_target=cat("target", per_sample),
        np_literal=cat("literal", per_sample),
        np_cos_qn=cat("cos_qn", per_sample),
        np_score=cat("score", per_sample),
        np_shown_rank=cat("shown_rank", per_sample),
        np_shown=cat("shown", per_sample),
        np_node_vec=cat("node_vec", per_sample),
        q_first=cat("first", per_query),
        q_count=cat("count", per_query),
        q_ts=cat("ts", per_query),
        q_project=cat("project", per_query),
        q_task_type=cat("task_type", per_query),
        q_session=cat("session", per_query),
        q_rl_used=cat("rl_used", per_query),
        project_names=projects,
        task_type_names=task_types,
        project_users=project_users,
    )


# ---------------------------------------------------------------------------
# Splits
# ---------------------------------------------------------------------------

def pick_holdout_project(
    data: TrainData, min_queries: int = 1000, max_share: float = 0.20,
) -> str:
    """The largest project with >= ``min_queries`` queries and <= ``max_share``.

    Large enough to measure, small enough that holding it out does not starve
    training of a big share of the data. Raises when no project qualifies.
    """
    counts = np.bincount(data.q_project, minlength=len(data.project_names))
    total = int(counts.sum())
    order = [int(i) for i in np.argsort(-counts, kind="stable")
             if counts[i] >= min_queries and counts[i] <= max_share * total]
    if not order:
        raise ValueError(
            f"no project has >= {min_queries} {data.profile} queries and <= "
            f"{int(100 * max_share)}% of the data; pass --holdout-project. Counts: "
            f"{[(data.project_names[i], int(c)) for i, c in enumerate(counts)]}"
        )
    return data.project_names[order[0]]


def make_splits(
    data: TrainData,
    holdout_project: Optional[str],
    *,
    time_holdout: float = 0.15,
    val: float = 0.10,
    dev_project: Optional[str] = None,
    extra_holdouts: tuple[str, ...] = (),
    purge_hours: float = DEFAULT_PURGE_HOURS,
    only_project: Optional[str] = None,
) -> dict[str, np.ndarray]:
    """Query-index splits: train / val / time_holdout / project_holdout (/ dev / purged).

    ``dev_project`` (optional) is a second whole project kept out of training
    and reported per epoch — a cross-project check for choosing the training
    configuration WITHOUT looking at the project hold-out.

    ``extra_holdouts``: further whole projects that join the PROJECT hold-out
    (never trained on, judged per project by the eval harness) — the
    leave-one-project-out driver keeps the small projects out of every fold
    this way, so each fold is judged on more than one unseen project.

    ``purge_hours`` (default :data:`DEFAULT_PURGE_HOURS`): leave this many
    hours out before the time hold-out and before the validation split (the
    left-out queries form ``purged``, used by nothing), so neither later
    split starts with near-copies of the queries trained on just before it.

    ``only_project`` (per-project mode; ``holdout_project`` must be None):
    every split comes from that one project's queries in time order, and the
    project hold-out is empty (a per-project model has no unseen project).
    """
    nq = len(data.q_first)
    allq = np.arange(nq)
    if only_project is not None:
        if holdout_project is not None or extra_holdouts:
            raise ValueError("per-project splits have no project hold-out")
        if only_project not in data.project_names:
            raise ValueError(f"project {only_project!r} is not in the data")
        mine = data.q_project == data.project_names.index(only_project)
        proj_hold, rest = allq[:0], allq[mine]
    else:
        if holdout_project is None:
            raise ValueError("a hold-out project is required (or only_project)")
        held = (holdout_project, *extra_holdouts)
        for name in held:
            if name not in data.project_names:
                raise ValueError(f"hold-out project {name!r} is not in the data")
        if len(set(held)) != len(held):
            raise ValueError(f"hold-out projects repeat: {held}")
        hp = [data.project_names.index(name) for name in held]
        is_held = np.isin(data.q_project, hp)
        proj_hold = allq[is_held]
        rest = allq[~is_held]
    out: dict[str, np.ndarray] = {}
    if dev_project is not None:
        if only_project is not None:
            raise ValueError("per-project splits have no dev project")
        if dev_project not in data.project_names or dev_project in (holdout_project,
                                                                    *extra_holdouts):
            raise ValueError(f"dev project {dev_project!r} must be a different project in the data")
        dp = data.project_names.index(dev_project)
        out["dev"] = rest[data.q_project[rest] == dp]
        rest = rest[data.q_project[rest] != dp]
    rest = rest[np.argsort(data.q_ts[rest], kind="stable")]
    n_time = int(round(len(rest) * time_holdout))
    n_val = int(round(len(rest) * val))
    time_hold = rest[len(rest) - n_time:] if n_time else rest[:0]
    val_q = rest[len(rest) - n_time - n_val: len(rest) - n_time]
    train_q = rest[: len(rest) - n_time - n_val]
    if purge_hours > 0:
        # Consecutive queries of one task / session look alike; without a gap
        # the first hours of a later split are near-copies of the last hours
        # of the earlier one, and the later split measures recall of those.
        gap = int(purge_hours * 3_600_000)
        purged = []
        if len(time_hold):
            cut = int(data.q_ts[time_hold].min()) - gap
            purged += [val_q[data.q_ts[val_q] > cut], train_q[data.q_ts[train_q] > cut]]
            val_q, train_q = val_q[data.q_ts[val_q] <= cut], train_q[data.q_ts[train_q] <= cut]
        if len(val_q):
            cut = int(data.q_ts[val_q].min()) - gap
            purged.append(train_q[data.q_ts[train_q] > cut])
            train_q = train_q[data.q_ts[train_q] <= cut]
        out["purged"] = np.concatenate(purged) if purged else rest[:0]
    out.update({"train": train_q, "val": val_q, "time_holdout": time_hold,
                "project_holdout": proj_hold})
    return out


def empty_split_reason(splits: dict[str, np.ndarray], *, val: float, time_holdout: float,
                       purge_hours: float, select_on: str = "val") -> Optional[str]:
    """Why these :func:`make_splits` splits cannot be trained on — which of
    the needed ones (``train`` and the selection split) is empty, and what
    emptied it — or ``None``."""
    n = sum(len(splits.get(k, ())) for k in ("train", "val", "time_holdout", "purged"))
    for name in ("train", select_on):
        if len(splits.get(name, ())):
            continue
        if name == "dev":
            return "the 'dev' split is empty: --select-on dev needs a --dev-project with queries"
        n_val, n_time = int(round(n * val)), int(round(n * time_holdout))
        planned = n_val if name == "val" else n - n_val - n_time
        if planned <= 0:
            why = (f"its share of the {n} queries available (--val {val:g}, --time-holdout "
                   f"{time_holdout:g}) is less than one query")
        else:
            why = (f"all {planned} of its queries are less than {purge_hours:g} h older than "
                   "the start of a later split and are left out (--purge-hours): the "
                   f"{n} queries available cover too short a time")
        return f"the '{name}' split is empty: {why}"
    return None


def epoch_queries(
    train_q: np.ndarray, q_project: np.ndarray, cap: float, rng: np.random.Generator,
) -> np.ndarray:
    """This epoch's training queries, shuffled, no project above ``cap`` share."""
    q = train_q
    if 0.0 < cap < 1.0 and len(q):
        projs, counts = np.unique(q_project[q], return_counts=True)
        keep_frac = {int(p): 1.0 for p in projs}
        # Iterate: shrinking one project changes the others' shares.
        for _ in range(len(projs)):
            eff = {int(p): keep_frac[int(p)] * c for p, c in zip(projs, counts)}
            tot = sum(eff.values())
            changed = False
            for p, c in zip(projs, counts):
                p = int(p)
                if eff[p] / tot > cap + 1e-9:
                    others = tot - eff[p]
                    keep_frac[p] = min(1.0, cap * others / ((1 - cap) * c))
                    changed = True
            if not changed:
                break
        if any(v < 1.0 for v in keep_frac.values()):
            u = rng.random(len(q))
            frac = np.array([keep_frac[int(p)] for p in q_project[q]])
            q = q[u < frac]
    return rng.permutation(q)


def query_sample_ranges(first: np.ndarray, count: np.ndarray) -> np.ndarray:
    """Concatenate ``[first_i, first_i + count_i)`` for every query, in order."""
    count = count.astype(np.int64)
    total = int(count.sum())
    if total == 0:
        return np.zeros(0, dtype=np.int64)
    starts = np.repeat(first.astype(np.int64) - np.concatenate(([0], np.cumsum(count)[:-1])), count)
    return starts + np.arange(total, dtype=np.int64)


# ---------------------------------------------------------------------------
# Train / score (model inputs + the per-batch objective: ``..objective``)
# ---------------------------------------------------------------------------

#: The architectures the trainer can produce: the default cosine-residual
#: network (``v2r``: starts as exact cosine), the plain serving network
#: (``v2``) and the smaller legacy one (``v1``, rl_model_v1). The server loads
#: every checkpoint with its own ``arch_version`` (``rl_model.checkpoint_arch``).
TRAIN_ARCHS: tuple[str, ...] = (DEFAULT_NEW_ARCH, "v2", "v1")


def new_net(emb_dim: int, device: Any, seed: int, arch: str = DEFAULT_NEW_ARCH) -> Any:
    """A fresh network of ``arch``, initialised exactly as RLModel does."""
    if arch not in TRAIN_ARCHS:
        raise ValueError(f"arch must be one of {TRAIN_ARCHS}, got {arch!r}")
    torch.manual_seed(seed)
    m = RLModel(emb_dim=emb_dim, state_path=Path("/nonexistent/rl_model_init.pt"),
                device="cpu", arch_version=arch)
    return m._net.to(device)


def load_init_state(path: Path, emb_dim: int, arch: str = DEFAULT_NEW_ARCH) -> dict[str, Any]:
    """The network state of a checkpoint, for a warm start.

    Read through RLModel (the serving loader), from a COPY in a temporary
    directory: loading can migrate sidecars beside the file, and the source
    checkpoint must stay untouched. Raises when the checkpoint's architecture
    or width differs from the one being trained — a silent partial load would
    make the warm start a fresh start.
    """
    import tempfile
    from ..rl_model import read_checkpoint_meta

    meta = read_checkpoint_meta(Path(path))
    if meta is None:
        raise ValueError(f"{path}: not a readable RL checkpoint")
    if meta.get("arch_version") != arch or int(meta.get("emb_dim", -1)) != emb_dim:
        raise ValueError(
            f"{path}: checkpoint is arch {meta.get('arch_version')!r} / dim "
            f"{meta.get('emb_dim')}, training {arch!r} / dim {emb_dim}"
        )
    with tempfile.TemporaryDirectory() as tmp:
        dst = Path(tmp) / Path(path).name
        shutil.copyfile(path, dst)
        m = RLModel(emb_dim=emb_dim, state_path=dst, device="cpu", arch_version=arch)
        # RLModel falls back to a fresh network when a load fails; ask the
        # loader again so that case is an error here, not a silent cold start.
        if not m._try_load():
            raise ValueError(f"{path}: RLModel could not load it (a warm start would be a fresh init)")
        state = {k: v.detach().clone() for k, v in m._net.state_dict().items()}
    return state


def _split_arrays(data: TrainData, qids: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(sample_idx, first, count) with ``first`` re-based onto ``sample_idx``."""
    counts = data.q_count[qids]
    sample_idx = query_sample_ranges(data.q_first[qids], counts)
    first = np.concatenate(([0], np.cumsum(counts)[:-1])).astype(np.int64)
    return sample_idx, first, counts


def split_metrics(data: TrainData, net: Any, qids: np.ndarray,
                  k: int = eval_harness.K) -> dict[str, float]:
    """Mean NDCG@k and MRR@k of the model (and of cosine) over ``qids``."""
    sidx, first, count = _split_arrays(data, qids)
    sc = score_samples(data, net, sidx)
    cs = cosine_scores(data, sidx)
    gains = data.np_target[sidx]
    rel = exposure_matched_relevance(data.np_literal[sidx], cs, first, count)
    m = eval_harness.per_query_metrics(sc, gains, rel, first, count, k)
    c = eval_harness.per_query_metrics(cs, gains, rel, first, count, k)

    def mean(x: np.ndarray) -> float:
        return float(np.nanmean(x)) if np.any(~np.isnan(x)) else float("nan")

    return {"ndcg": mean(m.ndcg), "mrr": mean(m.mrr),
            "cos_ndcg": mean(c.ndcg), "cos_mrr": mean(c.mrr)}


def val_ndcg(data: TrainData, net: Any, qids: np.ndarray, k: int = eval_harness.K) -> float:
    return split_metrics(data, net, qids, k)["ndcg"]


@dataclass
class RunResult:
    lr: float
    best_val_ndcg: float
    best_epoch: int
    epochs_run: int
    state_dict: dict[str, Any]
    history: list[dict[str, Any]]
    runtime_s: float
    #: ``ranking_metrics.selection_key`` of the selected epoch on the
    #: selection split: (clears both halves of the bar, keeps the cited
    #: node's MRR, NDCG). Runs are compared by it.
    best_key: tuple = (0, 0, float("-inf"))

    @property
    def selection_bar_met(self) -> bool:
        return bool(self.best_key[0])


def _better(key: tuple, best: tuple) -> bool:
    """``key`` beats ``best``: by the bar flags first, then NDCG by > 1e-6."""
    if key[:2] != best[:2]:
        return key[:2] > best[:2]
    return key[2] > best[2] + 1e-6


def l2sp_penalty(net: Any, anchor: dict[str, Any]) -> Any:
    """Sum of squared distances of the parameters from ``anchor`` (L2-SP).

    Pulls the network toward its starting point instead of toward zero, so a
    warm start (e.g. a network that ranks exactly like cosine) is left only
    where the data insists. ``type_embs`` is excluded: its rows past the
    builtins are recomputed every step and carry no learned content.
    """
    pen = None
    for name, p in net.named_parameters():
        if name.endswith("type_embs.weight"):
            continue
        d = ((p - anchor[name]) ** 2).sum()
        pen = d if pen is None else pen + d
    return pen if pen is not None else torch.zeros(())


def train_one(
    data: TrainData,
    splits: dict[str, np.ndarray],
    *,
    lr: float,
    seed: int = 1234,
    epochs: int = 16,
    patience: int = 3,
    batch_size: int = 512,
    lambda_rank: Optional[float] = None,
    loss: LossConfig = LossConfig(),
    project_cap: float = 0.5,
    augment_rotation: bool = False,
    entity_dropout: float = 0.0,
    init_state: Optional[dict[str, Any]] = None,
    l2sp: float = 0.0,
    arch: str = DEFAULT_NEW_ARCH,
    select_on: str = "val",
    log: Any = print,
) -> RunResult:
    """One seeded training run; keeps the epoch the selection split ranks
    best by the two-legged bar first, NDCG second
    (``ranking_metrics.selection_key``: an epoch that clears +2% NDCG AND
    keeps the cited node's MRR beats one that only gains NDCG).

    ``augment_rotation``: multiply every training batch's vectors by a fresh
    random orthogonal matrix. Cosines (all the per-slot scalars) are
    unchanged, but no direction of the embedding space means the same thing
    twice, so the network cannot memorise WHICH nodes were useful in the
    training projects — a prior that does not transfer to a project it has
    never seen. Evaluation and serving use the vectors as they are.

    ``entity_dropout``: see :func:`drop_entities`. ``init_state``: warm start
    from this network state (:func:`load_init_state`, or the cosine-neutral
    state of ``transfer.cosine_neutral_state``). ``l2sp``: weight of
    :func:`l2sp_penalty` toward the starting state. ``select_on``: the split
    whose metrics pick the best epoch and drive the patience (``val``: the
    later-in-time queries of the training projects; ``dev``: a whole project
    kept out of training).
    """
    if lambda_rank is not None:
        loss = LossConfig(pointwise=loss.pointwise, pair=lambda_rank,
                          listwise=loss.listwise, list_temp=loss.list_temp,
                          label=loss.label, aux=loss.aux, unshown_cited=loss.unshown_cited)
    if select_on not in ("val", "dev") or not len(splits.get(select_on, ())):
        raise ValueError(f"select_on={select_on!r}: that split is missing or empty")
    if loss.pointwise and arch == "v2r":
        raise ValueError("the pointwise loss needs an output in [0, 1]; the v2r "
                         "(cosine-residual) network scores cos + residual: use the "
                         "listwise / pair terms, or --arch v2")
    random.seed(seed)
    np.random.seed(seed)
    rng = np.random.default_rng(seed)
    emb_dim = int(data.vectors.shape[1])
    net = new_net(emb_dim, data.device, seed, arch)
    if init_state is not None:
        net.load_state_dict(init_state)
    anchor = ({k: v.detach().clone() for k, v in net.named_parameters()} if l2sp > 0 else None)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=WEIGHT_DECAY)
    gen = torch.Generator(device=data.device)
    gen.manual_seed(seed)
    best: tuple[tuple, int, Any, float] = ((0, 0, -math.inf), -1, None, -math.inf)
    history: list[dict[str, Any]] = []
    bad = 0
    started = time.time()
    epoch = 0
    for epoch in range(1, epochs + 1):
        net.train()
        q = epoch_queries(splits["train"], data.q_project, project_cap, rng)
        sidx = query_sample_ranges(data.q_first[q], data.q_count[q])
        tot = n_b = 0.0
        for i in range(0, len(sidx), batch_size):
            idx = torch.from_numpy(sidx[i:i + batch_size]).to(data.device)
            total = batch_loss(net, data, idx, loss=loss, generator=gen,
                               augment_rotation=augment_rotation,
                               entity_dropout=entity_dropout)
            if anchor is not None:
                total = total + l2sp * l2sp_penalty(net, anchor)
            opt.zero_grad(set_to_none=True)
            total.backward()
            opt.step()
            tot += float(total.detach())
            n_b += 1
        vm = split_metrics(data, net, splits["val"])
        row = {"epoch": epoch, "train_loss": round(tot / max(n_b, 1), 6),
               "val_ndcg10": round(vm["ndcg"], 6), "val_mrr10": round(vm["mrr"], 6),
               "val_cos_ndcg10": round(vm["cos_ndcg"], 6),
               "val_cos_mrr10": round(vm["cos_mrr"], 6),
               "train_queries": int(len(q))}
        msg = (f"    lr={lr:g} epoch {epoch}: loss {tot / max(n_b, 1):.5f} val NDCG@10 "
               f"{vm['ndcg']:.5f} MRR {vm['mrr']:.4f}")
        dm = None
        if len(splits.get("dev", ())):
            dm = split_metrics(data, net, splits["dev"])
            row.update({"dev_ndcg10": round(dm["ndcg"], 6), "dev_mrr10": round(dm["mrr"], 6),
                        "dev_cos_ndcg10": round(dm["cos_ndcg"], 6),
                        "dev_cos_mrr10": round(dm["cos_mrr"], 6)})
            msg += (f" | dev NDCG {dm['ndcg']:.5f} (cos {dm['cos_ndcg']:.5f}) "
                    f"MRR {dm['mrr']:.4f} (cos {dm['cos_mrr']:.4f})")
        sel = dm if select_on == "dev" and dm is not None else vm
        key = selection_key(sel["ndcg"], sel["cos_ndcg"], sel["mrr"], sel["cos_mrr"])
        row["selection_bar_met"], row["selection_mrr_kept"] = bool(key[0]), bool(key[1])
        history.append(row)
        log(msg + f" | bar met {bool(key[0])}, cited MRR kept {bool(key[1])}")
        if _better(key, best[0]):
            best = (key, epoch, {k: x.detach().cpu().clone() for k, x in net.state_dict().items()},
                    sel["ndcg"])
            bad = 0
        else:
            bad += 1
            if bad >= patience:
                break
    return RunResult(lr=lr, best_val_ndcg=best[3], best_epoch=best[1], epochs_run=epoch,
                     state_dict=best[2] or {}, history=history,
                     runtime_s=time.time() - started, best_key=best[0])


def exposure_weights(data: TrainData, qids: np.ndarray, sidx: np.ndarray, first: np.ndarray,
                     count: np.ndarray, cos_sc: np.ndarray,
                     ) -> "tuple[Optional[np.ndarray], np.ndarray, dict[str, str]]":
    """The live gate's exposure weights for the queries ``qids`` (samples
    ``sidx``, re-based ``first`` / ``count``, their cosine scores
    ``cos_sc``): ``(per-sample weights or None, per-query served flags,
    per-project exposure-table mode)``.

    A query is served when its export row says a served model's order was
    shown (``rl_used`` = 1; unknown = plain, as every query before the
    flag existed). The plain-exposure table of each project (the cohort is
    the project within this profile, as live) is built from that project's
    plain-order queries STRICTLY EARLIER (``q_ts``) than the earliest
    evaluated query of that project — what the live gate could have seen
    before any of them, exposure only (which candidates were shown), never
    a citation, so no weight depends on the query it multiplies or on a
    later one. If no earlier plain query exists, the conservative fallback
    is all plain queries, reported as ``transductive`` — and
    :func:`_evaluate_qids` then withholds the e-values (the weights saw the
    scored queries); with no plain evidence at all, every rank stays at the
    floor and the mode is ``empty``. The rule itself is
    ``exposure.sample_weights``, the one the live gate applies.
    """
    served_q = data.q_rl_used[qids] == 1
    if not served_q.any():
        return None, served_q, {}
    shown = data.np_shown[sidx]
    rank, n_shown = exposure_strata(cos_sc, shown, first, count)
    served_s = np.repeat(served_q, count)
    proj_s = np.repeat(data.q_project[qids], count)
    w = np.ones(len(sidx), dtype=np.float64)
    table_modes: dict[str, str] = {}
    for p in np.unique(data.q_project[qids][served_q]):
        first_ts = data.q_ts[qids][data.q_project[qids] == p].min()
        all_plain_q = np.flatnonzero((data.q_project == p) & (data.q_rl_used != 1))
        plain_q = all_plain_q[data.q_ts[all_plain_q] < first_ts]
        if plain_q.size:
            table_modes[data.project_names[int(p)]] = "held_out"
        else:
            plain_q = all_plain_q
            table_modes[data.project_names[int(p)]] = (
                "transductive" if plain_q.size else "empty")
        if plain_q.size:
            ps, pf, pc = _split_arrays(data, plain_q)
            table = plain_table(cosine_scores(data, ps), data.np_shown[ps], pf, pc,
                                np.zeros(plain_q.size, dtype=bool))
        else:
            table = ExposureTable()  # no plain evidence: every rank at the floor
        sel = proj_s == p
        w[sel] = sample_weights(table.propensities(), rank[sel], n_shown[sel], shown[sel],
                                served_s[sel])
    return w, served_q, table_modes


def _evaluate_qids(data: TrainData, net: Any, qids: np.ndarray,
                   n_boot: int = 1000) -> dict[str, Any]:
    sidx, first, count = _split_arrays(data, qids)
    model_sc = score_samples(data, net, sidx)
    cos_sc = cosine_scores(data, sidx)
    weight, served, table_modes = exposure_weights(
        data, qids, sidx, first, count, cos_sc)
    shown = data.np_shown_rank[sidx].astype(np.float64)
    extra = {
        "logged_cos_qn": np.nan_to_num(data.np_cos_qn[sidx], nan=-1.0),
        "weaviate_score": np.nan_to_num(data.np_score[sidx], nan=-1.0),
        "shown_rank_order": np.where(shown >= 0, -shown, -1e9),
    }
    report = eval_harness.evaluate_split(
        model_scores=model_sc, cosine_scores=cos_sc,
        gains=data.np_target[sidx],
        relevant=exposure_matched_relevance(data.np_literal[sidx], cos_sc, first, count),
        first=first, count=count,
        project=data.q_project[qids], task_type=data.q_task_type[qids],
        project_names=data.project_names, task_type_names=data.task_type_names,
        extra_baselines=extra, n_boot=n_boot, sample_weight=weight, served=served,
    )
    report["exposure_table"] = table_modes
    if "transductive" in table_modes.values():
        # The weights were estimated from the very queries they score: the
        # point estimates stay for reading, the e-values are not evidence.
        report["overall"]["ndcg"]["gain_e"] = None
        report["overall"]["mrr"]["noninferiority_e"] = None
    return report


def memorisation_slices(data: TrainData, train_q: np.ndarray,
                        test_q: np.ndarray) -> dict[str, np.ndarray]:
    """Anti-memorisation slices of a test split (review 2026-12-11, §5.3).

    * ``new_cited_nodes``: test queries citing a node, NONE of whose cited
      nodes was ever cited in a training query (the model cannot have
      memorised them as useful);
    * ``seen_cited_nodes``: test queries citing at least one node that was
      cited in training (the contrast: a gain that lives only here, and not on
      the new nodes, is memorisation, not ranking);
    * ``new_sessions``: test queries of sessions with no query in training
      (unknown sessions — exports before format 2 — are in neither).

    Node identity is the node's vector row (the export stores each distinct
    vector once). Report-only: the bar is judged on the whole splits.
    """
    sidx_tr, _f, _c = _split_arrays(data, train_q)
    cited_train = np.unique(data.np_node_vec[sidx_tr][data.np_literal[sidx_tr] > 0])
    new_n, seen_n = [], []
    for qi in test_q:
        lo, hi = int(data.q_first[qi]), int(data.q_first[qi] + data.q_count[qi])
        cited = data.np_node_vec[lo:hi][data.np_literal[lo:hi] > 0]
        if not cited.size:
            continue
        (seen_n if np.isin(cited, cited_train).any() else new_n).append(int(qi))
    train_sess = np.unique(data.q_session[train_q])
    sess = data.q_session[test_q]
    new_s = test_q[(sess >= 0) & ~np.isin(sess, train_sess)]
    return {"new_cited_nodes": np.array(new_n, dtype=np.int64),
            "seen_cited_nodes": np.array(seen_n, dtype=np.int64),
            "new_sessions": new_s.astype(np.int64)}


def evaluate_holdouts(data: TrainData, net: Any, splits: dict[str, np.ndarray],
                      holdout_project: Optional[str]) -> dict[str, Any]:
    """Both hold-outs (``project_holdout`` is ``None`` when the split has no
    project hold-out — per-project mode) plus the anti-memorisation slices of
    the time hold-out (:func:`memorisation_slices`, report-only)."""
    out: dict[str, Any] = {}
    for key in ("time_holdout", "project_holdout"):
        qids = splits[key]
        out[key] = _evaluate_qids(data, net, qids) if len(qids) else None
    slices = {}
    for name, qids in memorisation_slices(data, splits["train"], splits["time_holdout"]).items():
        slices[name] = _evaluate_qids(data, net, qids, n_boot=200) if len(qids) else None
    out["time_holdout_slices"] = slices
    return out


# ---------------------------------------------------------------------------
# Checkpoints + shipping
# ---------------------------------------------------------------------------

def save_checkpoint(state_dict: dict[str, Any], path: Path, *, profile: str,
                    version: str, emb_dim: int, arch: str = DEFAULT_NEW_ARCH) -> str:
    """Write a serving checkpoint through RLModel.save (no optimizer moments)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    m = RLModel(emb_dim=emb_dim, state_path=path, device="cpu", arch_version=arch,
                weights_version=version, embedding_source=profile)
    m._net.load_state_dict(state_dict)
    m.mark_as_release_base()
    m.save()
    # RLModel.save writes a layout marker beside the file; a shipped weights
    # directory carries the checkpoint only.
    for extra in path.parent.iterdir():
        if extra != path:
            if extra.is_dir():
                shutil.rmtree(extra)
            else:
                extra.unlink()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def report_decision(report: dict[str, Any]) -> dict[str, Any]:
    """The unlock bar recomputed from a report's own hold-out evaluations
    (never the ``decision`` the report carries: a report made under an older,
    weaker bar must not ship on its stored verdict)."""
    if not report.get("time_holdout"):
        return {"passes": False, "reasons": ["the report has no time hold-out evaluation"]}
    return eval_harness.ship_decision(report["time_holdout"], report.get("project_holdout"))


def ship(reports: list[Path], weights_root: Path,
         louo_reports: Optional[list[Path]] = None) -> dict[str, Any]:
    """Install the checkpoints of passing reports into the bundled weights.

    Bundled weights are GLOBAL weights (every user's projects start from
    them), so this refuses unless:

    * a report is given for EVERY shipped profile (owner rule: the profiles
      ship together, never one alone), each a ``train`` report of a
      multi-project model (a ``--per-project`` model is never shipped);
    * each one passes the unlock bar — BOTH legs, recomputed here from the
      report's hold-out evaluations (:func:`report_decision`);
    * the global-weights precondition holds for each profile (owner ruling
      2026-11-12, ``ranking_metrics.global_weights_refusal``): its training
      data spans at least ``MIN_GLOBAL_USERS`` distinct users AND a
      leave-one-USER-out report (``transfer.py louo``, ``louo_reports``) for
      the same profile and the same users passes.
    """
    from ..bundled_weights import (
        MANIFEST_NAME,
        SHIPPED_PROFILES,
        load_manifest,
        sha256_file,
        weights_relpath,
    )

    docs = [json.loads(Path(r).read_text(encoding="utf-8")) for r in reports]
    by_profile = {d["profile"]: d for d in docs}
    missing = [p for p in SHIPPED_PROFILES if p not in by_profile]
    if missing:
        raise ValueError(f"no report for {missing}: the profiles ship together")
    per_project = [p for p, d in by_profile.items() if d.get("kind") == "per_project"]
    if per_project:
        raise ValueError(f"{per_project}: a per-project model is not global weights; "
                         "nothing ships")
    failing = {p: report_decision(d) for p, d in by_profile.items()}
    failing = {p: d for p, d in failing.items() if not d["passes"]}
    if failing:
        raise ValueError("not passing the unlock bar: " + "; ".join(
            f"{p}: {' | '.join(d['reasons'])}" for p, d in failing.items()) + "; nothing ships")
    louo = {}
    for r in louo_reports or []:
        doc = json.loads(Path(r).read_text(encoding="utf-8"))
        if doc.get("kind") != "louo":
            raise ValueError(f"{r}: not a leave-one-user-out report")
        louo[doc["profile"]] = doc
    refusals = {p: eval_harness.global_weights_refusal(
        d.get("users") or [], (louo.get(p) or {}).get("verdict"))
        for p, d in by_profile.items()}
    refusals = {p: why for p, why in refusals.items() if why is not None}
    if refusals:
        raise ValueError("global weights refused: " + "; ".join(
            f"{p}: {why}" for p, why in refusals.items()) + "; nothing ships")
    manifest = load_manifest(weights_root) or {"schema_version": 1, "profiles": {}}
    for profile in SHIPPED_PROFILES:
        d = by_profile[profile]
        src = Path(d["checkpoint"]["path"])
        version = d["checkpoint"]["version"]
        if sha256_file(src) != d["checkpoint"]["sha256"]:
            raise ValueError(f"{src}: sha256 differs from its report")
        dest = Path(weights_root) / Path(*weights_relpath(profile, version).parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        entry = manifest["profiles"].setdefault(profile, {"current": None, "versions": {}})
        entry.setdefault("versions", {})[version] = {"sha256": d["checkpoint"]["sha256"]}
        entry["current"] = version
    path = Path(weights_root) / MANIFEST_NAME
    path.write_text(json.dumps(manifest, indent=4) + "\n", encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@torch.no_grad()
def _fit_target_on_cosine(data: TrainData, qids: np.ndarray) -> tuple[float, float]:
    """Least-squares ``target ~ a + b * cos(q, n)`` over the samples of ``qids``."""
    sidx, _, _ = _split_arrays(data, qids)
    c = cosine_scores(data, sidx).astype(np.float64)
    t = data.np_target[sidx].astype(np.float64)
    b, a = np.polyfit(c, t, 1)
    if not b > 0:
        raise ValueError(f"target does not increase with cosine on these queries (slope {b:.4f})")
    return float(a), float(b)


def cosine_neutral_state(
    data: TrainData,
    qids: np.ndarray,
    *,
    steps: int = 3000,
    batch_size: int = 512,
    lr: float = 1e-3,
    seed: int = 1234,
    arch: str = "v2",
    log: Any = print,
) -> dict[str, Any]:
    """A network that ranks EXACTLY like cosine: the neutral starting point.

    Distilled on the samples of ``qids`` toward ``a + b * cos(q, n)`` (the
    least-squares line of the training target on cosine, clipped into
    (0, 1)), with every batch randomly rotated: under rotation only the
    cosines carry information, so the network learns a monotone function of
    ``cos(q, n)`` and nothing about which nodes it saw. Warm-starting from it
    (optionally held there by :func:`l2sp_penalty`) means a project the model
    knows nothing about is ranked like cosine, and training moves away from
    cosine only where the data supports it.
    """
    a, b = _fit_target_on_cosine(data, qids)
    rng = np.random.default_rng(seed)
    net = new_net(int(data.vectors.shape[1]), data.device, seed, arch)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=WEIGHT_DECAY)
    gen = torch.Generator(device=data.device)
    gen.manual_seed(seed)
    sidx_all, _, _ = _split_arrays(data, qids)
    net.train()
    for step in range(steps):
        pick = rng.choice(len(sidx_all), size=min(batch_size, len(sidx_all)), replace=False)
        idx = torch.from_numpy(sidx_all[pick]).to(data.device)
        sync_other_type_row(net)
        e, t, s = build_inputs(data, idx, generator=gen)
        e = e @ random_rotation(e.shape[-1], device=e.device, generator=gen)
        goal = (a + b * s[:, 1, 0]).clamp(0.02, 0.98).unsqueeze(-1)
        pred = net(e, t, s)
        mse = ((pred - goal) ** 2).mean()
        opt.zero_grad(set_to_none=True)
        mse.backward()
        opt.step()
        if (step + 1) % 1000 == 0:
            log(f"    cosine-neutral distillation step {step + 1}/{steps}: "
                f"mse {float(mse.detach()):.6f}")
    return {k: x.detach().cpu().clone() for k, x in net.state_dict().items()}


def resolve_init_state(args: argparse.Namespace, data: TrainData, train_q: np.ndarray,
                       emb_dim: int) -> Optional[dict[str, Any]]:
    """``--init``: ``none`` (fresh), ``cosine`` (:func:`cosine_neutral_state`) or a checkpoint path."""
    spec = getattr(args, "init", "none") or "none"
    if spec == "none":
        return None
    if spec == "cosine" and args.arch == "v2r":
        print("  --init cosine: the v2r network already starts as exact cosine; "
              "no distillation needed", flush=True)
        return None
    if spec == "cosine":
        return cosine_neutral_state(data, train_q, steps=args.init_steps, seed=args.seed,
                                    arch=args.arch, log=lambda m: print(m, flush=True))
    return load_init_state(Path(spec), emb_dim, args.arch)


def loss_from_args(args: argparse.Namespace) -> LossConfig:
    return LossConfig(pointwise=args.pointwise_weight, pair=args.lambda_rank,
                      listwise=args.listwise_weight, list_temp=args.listwise_temp,
                      label=args.label, aux=args.aux_weight,
                      unshown_cited=args.unshown_cited_label)


def train_kwargs_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """The :func:`train_one` keyword arguments the shared training options carry."""
    return {"seed": args.seed, "epochs": args.epochs, "patience": args.patience,
            "batch_size": args.batch_size, "loss": loss_from_args(args),
            "project_cap": args.project_cap, "augment_rotation": args.rotation_augment,
            "entity_dropout": args.entity_dropout, "l2sp": args.l2sp, "arch": args.arch,
            "select_on": args.select_on}


def train_config_record(args: argparse.Namespace) -> dict[str, Any]:
    """The training configuration as it goes into a report."""
    return {"batch_size": args.batch_size, "loss": loss_from_args(args).as_dict(),
            "rotation_augment": args.rotation_augment, "entity_dropout": args.entity_dropout,
            "init": args.init, "init_steps": args.init_steps, "l2sp": args.l2sp,
            "arch": args.arch, "select_on": args.select_on, "project_cap": args.project_cap,
            "purge_hours": args.purge_hours,
            "patience": args.patience, "max_epochs": args.epochs, "seed": args.seed,
            "lrs": list(args.lrs)}


def sweep_lrs(data: TrainData, splits: dict[str, np.ndarray], args: argparse.Namespace,
              init_state: Optional[dict[str, Any]]) -> tuple[RunResult, list[RunResult]]:
    """One :func:`train_one` run per ``--lrs`` value; the best by its
    selection key (the two-legged bar first, NDCG second — never NDCG alone)."""
    runs = []
    for lr in args.lrs:
        r = train_one(data, splits, lr=lr, init_state=init_state,
                      log=lambda m: print(m, flush=True), **train_kwargs_from_args(args))
        print(f"  lr={lr:g}: best {args.select_on} NDCG@10 {r.best_val_ndcg:.5f} at epoch "
              f"{r.best_epoch}, bar met {r.selection_bar_met} ({r.runtime_s:.0f} s)",
              flush=True)
        runs.append(r)
    best = runs[0]
    for r in runs[1:]:
        if _better(r.best_key, best.best_key):
            best = r
    return best, runs


def cmd_train(args: argparse.Namespace) -> int:
    t0 = time.time()
    data = load_training_data([Path(d) for d in args.data], args.profile, args.device)
    per_project = getattr(args, "per_project", None)
    if per_project is not None:
        if args.holdout_project or args.dev_project:
            print("train: --per-project has no --holdout-project / --dev-project", file=sys.stderr)
            return 2
        holdout = None
        splits = make_splits(data, None, time_holdout=args.time_holdout, val=args.val,
                             purge_hours=args.purge_hours, only_project=per_project)
    else:
        holdout = args.holdout_project or pick_holdout_project(data)
        splits = make_splits(data, holdout, time_holdout=args.time_holdout, val=args.val,
                             dev_project=args.dev_project, purge_hours=args.purge_hours)
    loss = loss_from_args(args)
    emb_dim = int(data.vectors.shape[1])
    print(f"{args.profile}: {len(data.q_first)} queries, {len(data.np_target)} samples, "
          f"{data.vectors.shape[0]} vectors on {data.device}, {len(data.users)} user(s); "
          + (f"project {per_project} alone; " if per_project else f"hold-out project {holdout}; ")
          + ", ".join(f"{k}={len(v)}" for k, v in splits.items()), flush=True)
    empty = empty_split_reason(splits, val=args.val, time_holdout=args.time_holdout,
                               purge_hours=args.purge_hours, select_on=args.select_on)
    if empty is not None:
        whose = f"project {per_project}: " if per_project is not None else ""
        print(f"train: {whose}{empty}", file=sys.stderr)
        return 2
    init_state = resolve_init_state(args, data, splits["train"], emb_dim)
    best, runs = sweep_lrs(data, splits, args, init_state)
    net = new_net(emb_dim, data.device, args.seed, args.arch)
    net.load_state_dict(best.state_dict)
    holdouts = evaluate_holdouts(data, net, splits, holdout)
    decision = eval_harness.ship_decision(holdouts["time_holdout"], holdouts["project_holdout"])
    out = Path(args.out)
    tag = args.profile if per_project is None else f"{args.profile}_{per_project}"
    ckpt = out / tag / args.version / f"rl_model_{args.profile}_{args.version}.pt"
    sha = save_checkpoint(best.state_dict, ckpt, profile=args.profile, version=args.version,
                          emb_dim=emb_dim, arch=args.arch)
    report = {
        "profile": args.profile,
        "kind": "per_project" if per_project is not None else "global",
        "project": per_project,
        "holdout_project": holdout,
        "users": data.users,
        "splits": {k: int(len(v)) for k, v in splits.items()},
        "linked_slots_masked": args.profile in LINKED_SLOTS_MASKED_PROFILES,
        "training": {
            "n_train_queries": int(len(splits["train"])),
            "lrs": list(args.lrs),
            "best_lr": best.lr,
            "best_epoch": best.best_epoch,
            "epochs_run": best.epochs_run,
            "best_val_ndcg10": round(best.best_val_ndcg, 6),
            "selection_bar_met": best.selection_bar_met,
            "loss": loss.as_dict(),
            "dev_project": args.dev_project,
            **train_config_record(args),
            "runtime_s": round(time.time() - t0, 1),
            "runs": [{"lr": r.lr, "best_val_ndcg10": round(r.best_val_ndcg, 6),
                      "best_epoch": r.best_epoch, "selection_bar_met": r.selection_bar_met,
                      "history": r.history, "runtime_s": round(r.runtime_s, 1)} for r in runs],
        },
        "time_holdout": holdouts["time_holdout"],
        "project_holdout": holdouts["project_holdout"],
        "time_holdout_slices": holdouts["time_holdout_slices"],
        "decision": decision,
        "checkpoint": {"path": str(ckpt), "version": args.version, "sha256": sha},
    }
    out.mkdir(parents=True, exist_ok=True)
    rpath = out / f"report_{tag}.json"
    rpath.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (out / f"report_{tag}.md").write_text(
        eval_harness.render_markdown([report]), encoding="utf-8")
    print(eval_harness.render_markdown([report]))
    return 0


def cmd_ship(args: argparse.Namespace) -> int:
    try:
        manifest = ship([Path(r) for r in args.report], Path(args.weights_root),
                        [Path(r) for r in args.louo_report or []])
    except ValueError as exc:
        print(f"ship: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({p: e.get("current") for p, e in manifest["profiles"].items()}))
    return 0


def add_training_options(t: argparse.ArgumentParser) -> None:
    """The data + training options every training sub-command shares."""
    t.add_argument("--data", action="append", required=True, help="export directory; repeatable")
    t.add_argument("--profile", required=True, choices=["qwen3", "arctic"])
    t.add_argument("--out", required=True, help="directory for the checkpoint(s) + reports")
    t.add_argument("--lrs", type=lambda s: [float(x) for x in s.split(",")],
                   default=[5e-6, 1e-5, 2e-5])
    t.add_argument("--epochs", type=int, default=16)
    t.add_argument("--patience", type=int, default=3)
    t.add_argument("--batch-size", type=int, default=512)
    t.add_argument("--label", default="usage", choices=["usage", "answer"],
                   help="training label: 'usage' (default: the nodes the agent was SHOWN "
                        "plus the cited candidates it was not shown, each its own label kind; "
                        "the literal citation decides, the answer-cosine target only breaks "
                        "ties) or 'answer' (every candidate, the answer-cosine target; the "
                        "pre-2026-12-11 training, for comparison)")
    t.add_argument("--aux-weight", type=float, default=0.1,
                   help="weight of the answer-cosine tie signal inside the usage label "
                        "(below every positive label)")
    t.add_argument("--unshown-cited-label", type=float, default=0.5,
                   help="label of a literally cited candidate the agent was NOT shown (a "
                        "separate, weaker kind than a cited shown node, label 1); 0 = shown "
                        "nodes only. An unshown candidate that was not cited never gets a label")
    t.add_argument("--lambda-rank", type=float, default=0.0,
                   help="weight of the within-query pairwise loss")
    t.add_argument("--pointwise-weight", type=float, default=0.0,
                   help="weight of the pointwise MSE + 0.5*BCE terms (needs --arch v2)")
    t.add_argument("--listwise-weight", type=float, default=1.0,
                   help="weight of the within-query ListNet loss")
    t.add_argument("--listwise-temp", type=float, default=0.1)
    t.add_argument("--rotation-augment", action="store_true",
                   help="rotate every training batch's vectors by a random orthogonal "
                        "matrix (no memorising which nodes were useful; see train_one)")
    t.add_argument("--entity-dropout", type=float, default=0.0,
                   help="share of training samples whose raw vectors are zeroed (scored "
                        "from the cosines and types alone; see drop_entities)")
    t.add_argument("--init", default="none",
                   help="starting network: 'none' (fresh; with the default v2r arch that is "
                        "exact cosine), 'cosine' (for --arch v2: a network distilled to rank "
                        "like cosine; see cosine_neutral_state) or a checkpoint path")
    t.add_argument("--init-steps", type=int, default=3000,
                   help="distillation steps of --init cosine")
    t.add_argument("--l2sp", type=float, default=0.0,
                   help="weight of the pull toward the starting network (L2-SP)")
    t.add_argument("--arch", default=DEFAULT_NEW_ARCH, choices=list(TRAIN_ARCHS),
                   help="v2r (default): transformer tail + cosine residual, starts as exact "
                        "cosine; v2: transformer tail; v1: legacy")
    t.add_argument("--select-on", default="val", choices=["val", "dev"],
                   help="split whose metrics pick the best epoch / LR (the two-legged bar "
                        "first, NDCG second; dev needs --dev-project)")
    t.add_argument("--project-cap", type=float, default=0.5)
    t.add_argument("--time-holdout", type=float, default=0.15)
    t.add_argument("--val", type=float, default=0.10)
    t.add_argument("--purge-hours", type=float, default=DEFAULT_PURGE_HOURS,
                   help="hours left out before each later-in-time split (default 24; run "
                        "168 as the 7-day sensitivity check; see make_splits)")
    t.add_argument("--seed", type=int, default=1234)
    t.add_argument("--device", default="auto")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m claude_mcp_servers.rl_reranker.training.shard_trainer")
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train", help="train + evaluate one profile from export shards")
    add_training_options(t)
    t.add_argument("--version", required=True, help="weights version (semver) to stamp")
    t.add_argument("--holdout-project", default=None,
                   help="hashed project id held out of training (default: the largest "
                        "project with >= 1000 queries and <= 20%% of the data)")
    t.add_argument("--dev-project", default=None,
                   help="hashed id of a project kept out of training and reported per "
                        "epoch (choose the loss mix without looking at the hold-out)")
    t.add_argument("--per-project", default=None,
                   help="hashed project id: train and judge THIS project alone on its own "
                        "time windows (the per-project product; never shipped)")
    t.set_defaults(func=cmd_train)
    s = sub.add_parser("ship", help="install passing checkpoints into the bundled weights")
    s.add_argument("--report", action="append", required=True)
    s.add_argument("--louo-report", action="append", default=[],
                   help="the leave-one-user-out report of a profile (transfer.py louo); "
                        "global weights are refused without a passing one per profile")
    s.add_argument("--weights-root", required=True)
    s.set_defaults(func=cmd_ship)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())


