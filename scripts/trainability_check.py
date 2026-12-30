#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Trainability verdict for the rl_events corpus.

Judges a training export (``--export``, what ``python -m
claude_mcp_servers.rl_reranker.training.export`` writes) or a COPY of
``launcher.db`` (``--db``). Two kinds of check:

Corpus metrics, against ``vco_lib.rl_trainability_thresholds``:

  1. citation_pair_rate  — retrievals that have a matching citation event
  2. n_emb_presence      — per-node entries with a stored node vector
  3. query_emb_presence  — retrieval events with non-empty query_emb

Cohorts. The product is one model trained on every (project, embedding
profile) cohort and judged on each, so each cohort is counted on its own
(project + profile + embedding model + dim). A cohort is adequate when it
holds as many paired and as many citing retrievals (ones whose answer
literally cites a retrieved node) as the serving gate needs before it gives
any verdict: ``GATE_MIN_QUERIES`` and ``GATE_MIN_CITED_QUERIES`` in
``claude_mcp_servers.rl_reranker.ranking_metrics``.

TRAINABLE iff the three metrics pass and every profile that has rows has at
least one adequate cohort. (Until v0.2.113 a fourth metric wanted 95 % of the
corpus in ONE cohort, which failed exactly the multi-project corpora the
model is trained on. The largest cohort's share is still printed.)

Usage::

    python scripts/trainability_check.py --export DIR [--json]
    python scripts/trainability_check.py --db COPY    [--json]

The live launcher.db is refused unless ``--allow-live-db`` is given: the
check reads every retrieval payload, which on a grown database means tens of
gigabytes of I/O beside the running launcher. The export is the way to get
the same verdict; it reads the database once and can be judged many times.

Exit codes:
  0  — TRAINABLE
  1  — NOT_TRAINABLE_AS_IS, or the source is missing or unreadable
  2  — invalid arguments, or the live database without ``--allow-live-db``

History — V52-S (v0.2.52).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Optional

# Make this script runnable from the repo root without installation.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402

from claude_mcp_servers.rl_reranker.ranking_metrics import (  # noqa: E402
    GATE_MIN_CITED_QUERIES,
    GATE_MIN_QUERIES,
)
from claude_mcp_servers.rl_reranker.training.export import (  # noqa: E402
    EXPORT_PROFILES,
    is_kg_task_type,
    load_profile_shard,
    open_db_readonly,
)
from vco_lib.paths import launcher_db_path, vct_root_dir  # noqa: E402
from vco_lib.rl_event_types import CITATION, RETRIEVAL  # noqa: E402
from vco_lib.rl_training_targets import is_distinctive_name  # noqa: E402
from vco_lib.rl_trainability_thresholds import (  # noqa: E402
    TRAINABILITY_THRESHOLDS,
)
# A-014: a stored vector is a JSON array (older rows) or a compact "f16:"
# string; both count as present.
from vco_lib.rl_vector_codec import sql_vector_present  # noqa: E402


Cohort = dict[str, Any]


def _is_live_db(path: Path) -> bool:
    """Is ``path`` the database VCO itself uses (through any link)?"""
    for live in (launcher_db_path(), vct_root_dir() / "launcher.db"):
        try:
            if path.samefile(live):
                return True
        except OSError:
            continue  # one of the two does not exist: not the same file
    return False


def _cohort(project: str, profile: str, model: str, dim: Optional[int], *,
            retrievals: int, paired: int, citing: int) -> Cohort:
    return {
        "project": project, "profile": profile, "model": model, "dim": dim,
        "retrievals": retrievals, "paired": paired, "citing": citing,
        "adequate": paired >= GATE_MIN_QUERIES and citing >= GATE_MIN_CITED_QUERIES,
    }


def _db_cohorts(conn: sqlite3.Connection) -> tuple[float, list[Cohort]]:
    """``(citation_pair_rate, cohorts)`` of a launcher.db.

    Two plain scans joined here on the indexed ``task_id`` the hub fills from
    the writer's envelope, as the trainers pair. (The correlated ``EXISTS``
    this replaces did not finish on a large database.) The label is the
    writer's ``citation`` event (``vco_lib.rl_event_types``); a cohort is read
    from the columns the hub stores (``Db::insert_rl_event``): ``project_id``,
    or ``project_name`` for a row the launcher never registered.
    """
    conn.create_function("distinctive_name", 1, is_distinctive_name, deterministic=True)
    cites: dict[str, bool] = {}
    for tid, citing in conn.execute(
        """
        SELECT task_id,
               json_valid(payload_json) AND EXISTS (
                 SELECT 1 FROM json_each(payload_json, '$.literal_cited')
                 WHERE value = 1 AND (json_extract(payload_json, '$.literal_rule') >= 2
                                      OR distinctive_name(key)))
        FROM rl_events WHERE event_type = ? ORDER BY id
        """, (CITATION,)):
        cites[tid] = bool(citing)  # the last row of a task wins, as in the export

    total = paired_total = 0
    seen: Counter = Counter()
    paired: Counter = Counter()
    citing_n: Counter = Counter()
    for tid, project, profile, model, dim, task_type in conn.execute(
        """
        SELECT task_id, COALESCE(project_id, project_name), embedding_source,
               embedding_model, embedding_dim, task_type
        FROM rl_events WHERE event_type = ?
        """, (RETRIEVAL,)):
        total += 1
        paired_total += tid in cites
        if profile not in EXPORT_PROFILES or not is_kg_task_type(task_type):
            continue  # not something the reranker is trained on
        key = (str(project), profile, str(model or ""), dim)
        seen[key] += 1
        paired[key] += tid in cites
        citing_n[key] += cites.get(tid, False)
    cohorts = [_cohort(*key, retrievals=n, paired=paired[key], citing=citing_n[key])
               for key, n in seen.items()]
    return (paired_total / total if total else 0.0), cohorts


def _export_metrics(export_dir: Path) -> tuple[dict[str, float], list[Cohort]]:
    """Metrics and cohorts of a training export; no database is touched.

    The export keeps only usable pairs, so the three rates are rebuilt from
    its own drop counters. Rows it leaves out by scope (outside the window,
    superseded duplicates, code-graph searches) count nowhere.
    """
    index = json.loads((export_dir / "index.json").read_text(encoding="utf-8"))
    no_citation = with_citation = 0
    no_query = with_query = 0
    no_vector = with_vector = 0
    cohorts: list[Cohort] = []
    for profile, stats in index["profiles"].items():
        drops: Counter = Counter(stats["dropped"])
        kept = int(stats["queries"])
        no_citation += drops["retrieval_no_citation"]
        no_query += drops["retrieval_no_query_emb"]
        queried = kept + drops["retrieval_query_dim_mismatch"] + drops["retrieval_no_scorable_nodes"]
        with_query += queried
        with_citation += (
            queried + drops["retrieval_no_query_emb"] + drops["retrieval_unparseable"]
            + drops["retrieval_soft_label_short_window"]
            + drops["retrieval_arctic_before_prefix_fix"])
        no_vector += drops["sample_node_without_vector"]
        with_vector += int(stats["samples"]) + drops["sample_node_dim_mismatch"]
        if not kept:
            continue
        shard = load_profile_shard(export_dir, profile)
        project_of = shard.queries["project"]
        citing = np.unique(shard.samples["query"][shard.samples["literal_cited"] == 1])
        n_projects = len(shard.projects)
        n_paired = np.bincount(project_of, minlength=n_projects)
        n_citing = np.bincount(project_of[citing], minlength=n_projects)
        cohorts += [
            # An export holds pairs only: per cohort, retrievals == paired.
            _cohort(name, profile, "", int(stats["vector_dim"]), retrievals=int(n_paired[i]),
                    paired=int(n_paired[i]), citing=int(n_citing[i]))
            for i, name in enumerate(shard.projects) if n_paired[i]]

    def rate(good: int, bad: int) -> float:
        return good / (good + bad) if good + bad else 0.0

    return {
        "citation_pair_rate": rate(with_citation, no_citation),
        "n_emb_presence": rate(with_vector, no_vector),
        "query_emb_presence": rate(with_query, no_query),
    }, cohorts


def _db_metrics(conn: sqlite3.Connection) -> tuple[dict[str, float], list[Cohort]]:
    """Metrics and cohorts of a launcher.db.

    Each metric is in [0, 1]. Missing data yields 0.0 (i.e. fails the
    threshold) rather than raising — the script's job is to surface
    a verdict, not crash on an unexpected schema.
    """
    metrics: dict[str, float] = {
        "citation_pair_rate": 0.0,
        "n_emb_presence": 0.0,
        "query_emb_presence": 0.0,
    }
    cohorts: list[Cohort] = []

    # 1. citation_pair_rate, and the cohorts.
    try:
        metrics["citation_pair_rate"], cohorts = _db_cohorts(conn)
    except sqlite3.Error as exc:
        print(f"trainability_check: citation pairs not readable: {exc}", file=sys.stderr)

    # 2. n_emb_presence: per-node entries with a non-empty stored node vector.
    #    The metric name is historical; what it measures is "does the node carry
    #    the vector the offline trainer needs". v0.2.73 (n_emb payload-dedup)
    #    canonicalized the written node vector to `emb` — the field the trainer
    #    actually reads (paid-modules/.../offline_trainer.py reads
    #    `node.get("emb")`; it never reads a stored `n_emb`). So presence is
    #    counted on `emb`, with `n_emb` accepted as a fallback for legacy rows
    #    written before the dedup (which carried the vector under both keys, or
    #    under `n_emb`-only on the pre-dedup code-retrieval path).
    #    Implemented by JSON-walking nodes[] — SQLite's json_each makes
    #    this tractable without pulling every payload into Python.
    try:
        row = conn.execute(
            """
            SELECT
              SUM(CASE WHEN """ + sql_vector_present("node.value", "$.emb") + """
                         OR """ + sql_vector_present("node.value", "$.n_emb") + """
                       THEN 1 ELSE 0 END) AS with_emb,
              COUNT(*) AS total
            FROM rl_events,
                 json_each(json_extract(payload_json, '$.nodes')) AS node
            WHERE event_type=?
              AND json_type(payload_json, '$.nodes') = 'array'
            """,
            (RETRIEVAL,),
        ).fetchone()
        total = (row["total"] or 0) if row else 0
        with_emb = (row["with_emb"] or 0) if row else 0
        if total > 0:
            metrics["n_emb_presence"] = with_emb / total
    except sqlite3.Error:
        pass

    # 3. query_emb_presence: retrieval events with non-empty query_emb.
    try:
        row = conn.execute(
            """
            SELECT
              SUM(CASE WHEN """ + sql_vector_present("payload_json", "$.query_emb") + """
                       THEN 1 ELSE 0 END) AS with_emb,
              COUNT(*) AS total
            FROM rl_events
            WHERE event_type=?
            """,
            (RETRIEVAL,),
        ).fetchone()
        total = (row["total"] or 0) if row else 0
        with_emb = (row["with_emb"] or 0) if row else 0
        if total > 0:
            metrics["query_emb_presence"] = with_emb / total
    except sqlite3.Error:
        pass

    return metrics, cohorts


def _judge_profiles(cohorts: list[Cohort]) -> dict[str, dict[str, Any]]:
    """Per embedding profile that has rows: does it have an adequate cohort?"""
    out: dict[str, dict[str, Any]] = {}
    for profile in EXPORT_PROFILES:
        own = [c for c in cohorts if c["profile"] == profile]
        if not own:
            continue
        adequate = sum(c["adequate"] for c in own)
        out[profile] = {
            "cohorts": len(own),
            "adequate_cohorts": adequate,
            "passed": adequate > 0,
            # Information only: a corpus spread over projects is not worse.
            "largest_cohort_share":
                max(c["retrievals"] for c in own) / sum(c["retrievals"] for c in own),
        }
    return out


def _verdict(metrics: dict[str, float]) -> tuple[bool, dict[str, dict[str, Any]]]:
    """Compare metrics to thresholds; return (all_pass, per_metric)."""
    per_metric: dict[str, dict[str, Any]] = {}
    overall = True
    for name, observed in metrics.items():
        threshold = TRAINABILITY_THRESHOLDS.get(name, 1.0)
        passed = observed >= threshold
        per_metric[name] = {
            "observed": observed,
            "threshold": threshold,
            "passed": passed,
        }
        if not passed:
            overall = False
    return overall, per_metric


def _format_human(
    source: Path,
    overall: bool,
    per_metric: dict[str, dict[str, Any]],
    profiles: dict[str, dict[str, Any]],
    cohorts: list[Cohort],
) -> str:
    """Pretty-print the verdict for terminals."""
    lines = [f"Trainability check — {source}", ""]
    for name, info in per_metric.items():
        marker = "PASS" if info["passed"] else "FAIL"
        lines.append(
            f"  [{marker}] {name:24s} "
            f"observed={info['observed']:.3f}  threshold={info['threshold']:.3f}"
        )
    lines += ["", f"  Cohorts (adequate = at least {GATE_MIN_QUERIES} paired and "
                  f"{GATE_MIN_CITED_QUERIES} citing retrievals):"]
    for c in cohorts:
        lines.append(
            f"    {'adequate' if c['adequate'] else 'thin':9s} {c['profile']:7s} dim={c['dim']}  "
            f"retrievals={c['retrievals']}  paired={c['paired']}  citing={c['citing']}  "
            f"{c['project']}" + (f"  ({c['model']})" if c["model"] else ""))
    for name, info in profiles.items():
        marker = "PASS" if info["passed"] else "FAIL"
        lines.append(
            f"  [{marker}] {name}: {info['adequate_cohorts']} of {info['cohorts']} cohort(s) "
            f"adequate; the largest holds {info['largest_cohort_share']:.0%}")
    if not profiles:
        lines.append(f"  [FAIL] no {' / '.join(EXPORT_PROFILES)} knowledge-graph retrievals at all")
    lines += ["", f"Overall: {'TRAINABLE' if overall else 'NOT_TRAINABLE_AS_IS'}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = ap.add_mutually_exclusive_group()
    source.add_argument("--export", type=Path, default=None,
                        help="a training export directory (no database is read)")
    source.add_argument("--db", type=Path, default=None,
                        help="a copy of launcher.db (the live one needs --allow-live-db)")
    ap.add_argument("--allow-live-db", action="store_true",
                    help="read the live launcher.db after all: a full scan of it")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = ap.parse_args(argv)

    def fail(msg: str, code: int) -> int:
        if args.json:
            print(json.dumps({"error": msg, "verdict": "ERROR"}))
        else:
            print(msg, file=sys.stderr)
        return code

    if args.export is not None:
        path = args.export.expanduser()
        try:
            metrics, cohorts = _export_metrics(path)
        except (OSError, ValueError, KeyError) as exc:
            return fail(f"not a readable training export: {path} ({type(exc).__name__}: {exc})", 1)
    else:
        path = (args.db or launcher_db_path()).expanduser()
        if not args.allow_live_db and (args.db is None or _is_live_db(path)):
            return fail(
                f"{path} is the live launcher database; this check would read all of it. Judge a "
                "training export instead (python -m claude_mcp_servers.rl_reranker.training.export "
                "--out DIR, then --export DIR) or a copy (--db COPY), or repeat with "
                "--allow-live-db.", 2)
        if not path.is_file():
            return fail(f"launcher.db not found: {path}", 1)
        try:
            conn = open_db_readonly(path)
        except sqlite3.Error as exc:
            return fail(f"failed to open {path}: {exc}", 1)
        conn.row_factory = sqlite3.Row
        try:
            metrics, cohorts = _db_metrics(conn)
        finally:
            conn.close()

    cohorts.sort(key=lambda c: (EXPORT_PROFILES.index(c["profile"]), -c["retrievals"], c["project"]))
    metrics_ok, per_metric = _verdict(metrics)
    profiles = _judge_profiles(cohorts)
    overall = metrics_ok and bool(profiles) and all(p["passed"] for p in profiles.values())

    if args.json:
        print(json.dumps({
            "source": str(path),
            "metrics": per_metric,
            "profiles": profiles,
            "cohorts": cohorts,
            "verdict": "TRAINABLE" if overall else "NOT_TRAINABLE_AS_IS",
        }, indent=2))
    else:
        print(_format_human(path, overall, per_metric, profiles, cohorts))

    return 0 if overall else 1


if __name__ == "__main__":
    sys.exit(main())
