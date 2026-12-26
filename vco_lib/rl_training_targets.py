# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
# One copy (v0.2.106): the RL reranker (claude_mcp_servers/rl_reranker) imports
# this file as `vco_lib.rl_training_targets`; its container image COPYs it from
# here (see that Dockerfile). There is no vendored duplicate to keep in sync.
"""Unified RL training-target computation — single source of truth.

Used by THREE paths that must agree numerically:

1. **Client-side citation detection** (`claude_mcp_servers/rl_client/citation_compute.py::compute_citation`,
   called by the MCP answer monitor and by the Stop-hook drain) — derives the
   binary `cited` map of the citation event it writes to the hub (`rl_events`).

2. **Container-side online training** (`claude_mcp_servers/rl_reranker/online_learning.py::labelled_query`,
   v0.2.106; it replaced `retrieval_rl.py::_update`) — recomputes the targets
   from the raw inputs of each `/rl_update` event for the per-project learner.

3. **Container-side offline training** (`claude_mcp_servers/rl_reranker/offline_trainer.py::citation_targets`)
   — replays logged citation events through the same formula at batch-training time.

History — pre-v0.2.9, each path had its own subtly different formula
(query-name boost on the query text, missed-citation penalty, signed-cosine
collapse for cross-encoder verdict). The drift made offline retraining
diverge from online learning and made Pro-vs-free training data
incompatible. v0.2.9 collapses all three onto this one function. See
`knowledge/concepts/rl-arch-comparison-pitfalls-2026-05-22.md` for the
audit + rationale.

Pure function: no I/O, no async, no globals. Reproducible by construction.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

__all__ = ["LITERAL_RULE", "compute_unified_targets", "is_distinctive_name",
           "literal_citations"]

#: The rule that decided a citation event's ``literal_cited`` flags, written on
#: the event as ``literal_rule``. 1 (events without the field, before v0.2.114):
#: any note whose title appeared as words in the answer. 2: a title or slug of
#: one or two words ("Install", "Troubleshooting") counts only when the answer
#: links it (``[[Title]]``) or names its file path; ordinary prose uses such words
#: without meaning the note. Measured 2026-12-26 over 228 600 logged citations:
#: 29 such notes made up 35% of all "citations", five of them 73% of those.
LITERAL_RULE = 2

_MIN_DISTINCTIVE_WORDS = 3


def is_distinctive_name(name: str) -> bool:
    """True when ``name`` (a title or a file slug) is long enough that finding
    it in prose means the note: three words or more, split at spaces and
    ``- _ / . :``."""
    return len(re.findall(r"[^\s\-_/.:]+", name)) >= _MIN_DISTINCTIVE_WORDS


def literal_citations(event: Mapping[str, Any]) -> dict[str, bool]:
    """The ``{title: cited}`` flags a trainer may use of one citation event.

    The one reader of the logged ``literal_cited``: an event written under rule
    1 keeps the flag of a distinctive title only. (Its answer text is not
    logged, so a short title that WAS linked cannot be told apart and is
    dropped with the rest. A note's file name needs no such cleaning: before
    v0.2.114 the check never received the path of a note.)"""
    flags = {str(t): bool(v) for t, v in (event.get("literal_cited") or {}).items()}
    if int(event.get("literal_rule") or 1) >= LITERAL_RULE:
        return flags
    return {t: v and is_distinctive_name(t) for t, v in flags.items()}


def compute_unified_targets(
    cosine_sims: dict[str, float],
    literal_cited: dict[str, bool] | None = None,
    cross_encoder_cited: dict[str, bool] | None = None,
    *,
    beta_z: float = 0.1,
    bonus_mult: float = 1.5,
    bonus_add: float = 0.1,
    binary_threshold: float = 0.6,
) -> tuple[dict[str, float], dict[str, bool]]:
    """Compute per-node BCE training targets + binary citation labels.

    Formula (4 steps, applied per node):

        # Step 1: base cosine + small z-score component
        z_i        = clip((cos_i - mean) / max(std, 0.05), -1, +1)
        z_mapped_i = 0.5 + z_i / 2                            # [-1, +1] -> [0, 1]
        target_i   = clamp(cos_i + beta_z * z_mapped_i, 0, 1)

        # Step 2: literal-citation bonus (multiplicative + additive)
        if literal_cited_i:
            target_i = min(1, target_i * bonus_mult)
            target_i = min(1, target_i + bonus_add)

        # Step 3: cross-encoder-cited bonus (same shape as step 2)
        if cross_encoder_cited_i:
            target_i = min(1, target_i * bonus_mult)
            target_i = min(1, target_i + bonus_add)

        # Step 4: binary label
        cited_i = target_i > binary_threshold

    Args:
        cosine_sims: ``{node_title: raw_cosine}`` — max-over-chunks cosine
            similarity between the agent's ANSWER and each candidate node's
            existing Weaviate embedding. RAW values, no bonuses pre-applied.
        literal_cited: ``{node_title: bool}`` — True iff the node's identity
            (wikilink / file_path / distinctive title or slug) appears in the
            ANSWER text (:data:`LITERAL_RULE`). Missing entries default to False.
        cross_encoder_cited: ``{node_title: bool}`` — the cross-encoder
            verdict. None or empty when no cross-encoder ran (reranking off
            or not yet serving for the project). Missing entries default to False.
        beta_z: weight for the z-score relative-differentiation term.
        bonus_mult: multiplicative boost factor per active bonus flag.
        bonus_add: additive boost per active bonus flag.
        binary_threshold: target > threshold -> cited=True.

    Returns:
        ``(targets, cited)`` — both keyed by node_title.

        - ``targets[t]``: float in [0, 1], ready as a BCE training target.
        - ``cited[t]``: bool, derived ``targets[t] > binary_threshold``.

    Examples:
        >>> # Pure cosine, no boosts
        >>> t, c = compute_unified_targets({"A": 0.3, "B": 0.7})
        >>> round(t["A"], 3), round(t["B"], 3)
        (0.3, 0.8)
        >>> c["A"], c["B"]
        (False, True)

        >>> # Literal-cited lifts mid-range cosine past the binary threshold
        >>> t, c = compute_unified_targets({"X": 0.3}, literal_cited={"X": True})
        >>> round(t["X"], 3) > 0.6
        True
        >>> c["X"]
        True

        >>> # Both bonuses saturate to 1.0 from a mid-range start
        >>> t, _ = compute_unified_targets(
        ...     {"X": 0.7},
        ...     literal_cited={"X": True},
        ...     cross_encoder_cited={"X": True},
        ... )
        >>> t["X"]
        1.0

        >>> # Empty input
        >>> compute_unified_targets({})
        ({}, {})
    """
    if not cosine_sims:
        return {}, {}

    literal_cited = literal_cited or {}
    cross_encoder_cited = cross_encoder_cited or {}

    vals = list(cosine_sims.values())
    mean_val = sum(vals) / len(vals)
    variance = sum((v - mean_val) ** 2 for v in vals) / len(vals)
    std_val = variance ** 0.5
    denom = max(std_val, 0.05)

    targets: dict[str, float] = {}
    cited: dict[str, bool] = {}

    for title, cosine in cosine_sims.items():
        # Step 1: base + z-score
        z = max(-1.0, min(1.0, (cosine - mean_val) / denom))
        z_mapped = 0.5 + z / 2.0
        target = max(0.0, min(1.0, cosine + beta_z * z_mapped))

        # Step 2: literal-citation bonus
        if literal_cited.get(title, False):
            target = min(1.0, target * bonus_mult)
            target = min(1.0, target + bonus_add)

        # Step 3: cross-encoder-cited bonus
        if cross_encoder_cited.get(title, False):
            target = min(1.0, target * bonus_mult)
            target = min(1.0, target + bonus_add)

        targets[title] = target
        cited[title] = target > binary_threshold

    return targets, cited
