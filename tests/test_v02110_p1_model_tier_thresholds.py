# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 P1 — per-embedding-model KG tier thresholds + dropped count.

Field report (Vartan, 2026-11-26): with the ``arctic`` text embedding, a
relevant query ("code graph") scores 0.35-0.40, BELOW the qwen3-calibrated KG
gate (``min`` 0.42), so ``detail=auto`` discarded every result while the CLI
header still said "Found 3 results". Fix: a per-model gate (arctic scores sit
lower than qwen3's) and an honest dropped count.

Red pre-fix: ``resolve_tier_thresholds`` does not exist and
``_get_result_verbosity_by_score(0.37)`` returns ``"discard"`` under arctic.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "claude_mcp_servers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _srv():
    return importlib.import_module("weaviate_mcp.server")


def test_arctic_gate_is_lower_than_the_qwen3_gate():
    srv = _srv()
    arctic = srv.resolve_tier_thresholds("arctic")
    qwen = srv.resolve_tier_thresholds("qwen3-embedding:0.6b")
    assert arctic["min"] == 0.30, arctic
    assert qwen["min"] == srv._TIER_THRESHOLDS["min"], qwen
    # every tier cut-point is at or below its qwen3 counterpart (a shifted,
    # not re-shaped, gate).
    for tier in ("min", "single_chunk", "three_chunks", "full"):
        assert arctic[tier] < qwen[tier], (tier, arctic, qwen)


def test_a_model_id_selects_the_arctic_gate():
    srv = _srv()
    assert (srv.resolve_tier_thresholds("snowflake-arctic-embed2:latest")["min"]
            == 0.30)


def test_a_field_arctic_score_is_shown_not_discarded():
    """0.37 was the field hit that rendered nothing under the 0.42 gate."""
    srv = _srv()
    arctic = srv.resolve_tier_thresholds("arctic")
    assert srv._get_result_verbosity_by_score(0.37, arctic) == "summary"


def test_default_resolution_follows_the_active_embedding(monkeypatch):
    srv = _srv()
    monkeypatch.delenv("ACTIVE_EMBEDDING", raising=False)
    monkeypatch.setenv("EMBEDDING_MODEL", "snowflake-arctic-embed2:latest")
    assert srv._get_result_verbosity_by_score(0.37) == "summary"
    monkeypatch.setenv("EMBEDDING_MODEL", "qwen3-embedding:0.6b")
    assert srv._get_result_verbosity_by_score(0.37) == "discard"


def test_count_discarded_reports_below_gate_rows():
    srv = _srv()
    shown, dropped = srv.count_discarded(
        [0.5, 0.37, 0.2], srv.resolve_tier_thresholds("arctic"))
    assert (shown, dropped) == (2, 1)
    # qwen3 gate: 0.37 and 0.2 both below 0.42.
    assert srv.count_discarded([0.5, 0.37, 0.2], srv.resolve_tier_thresholds("qwen3")) == (1, 2)