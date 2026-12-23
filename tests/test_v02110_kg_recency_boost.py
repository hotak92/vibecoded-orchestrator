# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 INJECT 3 — a recency boost for KG nodes created or updated in
the last day or two, in the KG leg's SORT KEY only.

Field report: the highest-value injection a long session missed was the
same-day KG node that CONTRADICTED the claim being made. ``rl_kg_search.py``
ordered its candidates by ``score`` alone, so a node written two hours ago
lost every near-tie to an older node a hair above it.

The boost reorders near-ties and nothing else:

* it lives in the sort key — the PRINTED score is the plain cosine score;
* it never admits a node below the surface's floor (a below-floor node
  sorts behind every above-floor node, recent or not), so a recent
  below-floor node cannot push an above-floor one out of the row cap;
* a node is "recent" when its ``updated_at`` (else ``created_at``) lies
  within :data:`RECENT_NODE_WINDOW_H`; a missing or unparseable stamp is
  never recent.

Driven through the real ``main()`` on the service-free harness
(``tests/common/rl_kg_search_harness.py``): no Weaviate, no Ollama, no hub.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = REPO_ROOT / "claude_mcp_servers"
for _p in (str(REPO_ROOT), str(MCP_DIR), str(REPO_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import rl_kg_search_harness as H  # noqa: E402

pytest.importorskip("weaviate_mcp.server")


def _live(name: str):
    import importlib

    return importlib.import_module(name)


NOW = datetime.now(timezone.utc)
TWO_HOURS_AGO = NOW - timedelta(hours=2)
TEN_DAYS_AGO = NOW - timedelta(days=10)


class _Obj:
    def __init__(self, title: str, distance: float, updated_at, created_at=None):
        self.properties = {
            "title": title,
            "file_path": f"knowledge/concepts/{title}.md",
            "updated_at": updated_at,
            "created_at": created_at if created_at is not None else TEN_DAYS_AGO,
        }
        self.metadata = SimpleNamespace(distance=distance)
        self.vector = {}


class _RowsClient:
    """One collection answering every near_vector with ``rows``."""

    def __init__(self, rows):
        rows_ = rows

        class _Q:
            def near_vector(self, **kw):
                return SimpleNamespace(objects=list(rows_))

            near_text = near_vector

        coll = SimpleNamespace(name="ProjA_KnowledgeGraph", query=_Q())
        self.collections = SimpleNamespace(
            get=lambda _name: coll, exists=lambda _name: True)

    def close(self):
        pass


def _format(obj, coll, dist):
    return {
        "title": obj.properties["title"],
        "file_path": obj.properties["file_path"],
        "collection": coll,
        "distance": dist,
        "node_type": "concept",
        "chunk_number": 0,
        "updated_at": obj.properties["updated_at"],
        "created_at": obj.properties["created_at"],
    }


@pytest.fixture
def world(monkeypatch, tmp_path):
    proj = tmp_path / "proj_a"
    (proj / ".claude").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(proj))
    monkeypatch.setenv("VCT_SESSION_ID", "sess-recency-1")
    mod = H.import_rl_kg_search()
    state: dict = {}
    H.install_fakes(
        _live("weaviate_mcp.server"), _live("claude_mcp_servers.rl_client.search_pipeline"),
        cfg={"collections": ["ProjA_KnowledgeGraph"], "no_pending_staging": True},
        state=state, patch=monkeypatch.setattr,
    )
    return mod, monkeypatch


def _run(mod, monkeypatch, rows, capsys, profile: str = "edit", limit: int = 3):
    srv = _live("weaviate_mcp.server")
    monkeypatch.setattr(srv, "get_weaviate_client", lambda *a, **k: _RowsClient(rows))
    monkeypatch.setattr(srv, "_format_obj", _format)
    capsys.readouterr()
    H.run_main(mod, query="recency query", limit=limit,
               task_type="pre_edit_kg_search", injection_profile=profile)
    out = capsys.readouterr().out
    titles = []
    for line in out.splitlines():
        if " | concept | score=" in line:
            titles.append(line.split(" | ")[0].removeprefix("KG: "))
    return out, titles


# --- end to end -------------------------------------------------------------

def test_a_recent_node_wins_a_near_tie_and_the_printed_score_is_unchanged(
        world, capsys):
    """`old-high` scores 0.83, `recent` 0.825 (written two hours ago): the
    gap (0.005) is inside the boost, so the recent node is listed first and
    still PRINTS its plain score. RED pre-fix: plain score order."""
    mod, mp = world
    rows = [
        _Obj("old-high", 0.170, TEN_DAYS_AGO),
        _Obj("recent", 0.175, TWO_HOURS_AGO),
    ]
    out, titles = _run(mod, mp, rows, capsys)
    assert titles == ["recent", "old-high"], out
    plain_recent = f"{1.0 - 0.175:.2f}"
    plain_old = f"{1.0 - 0.170:.2f}"
    assert f"recent | concept | score={plain_recent} |" in out, out
    assert f"old-high | concept | score={plain_old} |" in out, out


def test_the_boost_does_not_reach_past_a_near_tie(world, capsys):
    """`old-very-high` at 0.93 keeps the lead over a recent 0.825 node."""
    mod, mp = world
    rows = [
        _Obj("old-very-high", 0.070, TEN_DAYS_AGO),
        _Obj("recent", 0.175, TWO_HOURS_AGO),
    ]
    out, titles = _run(mod, mp, rows, capsys)
    assert titles == ["old-very-high", "recent"], out


def test_a_recent_node_below_the_floor_never_displaces_an_above_floor_one(
        world, capsys):
    """Row cap 3, floor 0.70 (the `edit` profile). `edge` scores 0.701
    (above), `recent-low` 0.695 (below, two hours old). Without the floor
    arm the recent node would outrank `edge` on the boosted key, take the
    third slot and then be dropped by the floor — `edge` would be lost."""
    mod, mp = world
    rows = [
        _Obj("old-high", 0.170, TEN_DAYS_AGO),
        _Obj("recent", 0.175, TWO_HOURS_AGO),
        _Obj("edge", 0.299, TEN_DAYS_AGO),
        _Obj("recent-low", 0.305, TWO_HOURS_AGO),
    ]
    out, titles = _run(mod, mp, rows, capsys)
    assert titles == ["recent", "old-high", "edge"], out
    assert "recent-low" not in out, out


def test_created_at_counts_when_updated_at_is_old(world, capsys):
    """A node CREATED two hours ago whose `updated_at` stamp is still the
    frontmatter's old value is recent through its creation date."""
    mod, mp = world
    rows = [
        _Obj("old-high", 0.170, TEN_DAYS_AGO),
        _Obj("new-node", 0.175, TEN_DAYS_AGO, created_at=TWO_HOURS_AGO),
    ]
    out, titles = _run(mod, mp, rows, capsys)
    assert titles == ["new-node", "old-high"], out


# --- the pure key -----------------------------------------------------------

def test_window_and_boost_are_named_and_bounded():
    mod = H.import_rl_kg_search()
    assert 24 <= mod.RECENT_NODE_WINDOW_H <= 48
    assert 0 < mod.RECENT_NODE_BOOST < 0.02


@pytest.mark.parametrize(
    ("row", "want"),
    [
        ({"updated_at": TWO_HOURS_AGO}, True),
        ({"updated_at": TWO_HOURS_AGO.isoformat()}, True),
        ({"updated_at": TEN_DAYS_AGO.strftime("%Y-%m-%dT%H:%M:%SZ")}, False),  # `Z` suffix
        ({"updated_at": (NOW - timedelta(days=40)).isoformat()}, False),
        ({"updated_at": TEN_DAYS_AGO}, False),
        ({"updated_at": TEN_DAYS_AGO, "created_at": TWO_HOURS_AGO}, True),
        ({"updated_at": TWO_HOURS_AGO.replace(tzinfo=None)}, True),  # naive = UTC
        ({"updated_at": ""}, False),
        ({"updated_at": "not a date"}, False),
        ({}, False),
    ],
)
def test_is_recent_node(row, want):
    mod = H.import_rl_kg_search()
    assert mod._is_recent_node(row, now=NOW) is want


def test_sort_key_adds_the_boost_and_ranks_below_floor_last():
    mod = H.import_rl_kg_search()
    recent = {"score": 0.825, "updated_at": TWO_HOURS_AGO}
    old = {"score": 0.83, "updated_at": TEN_DAYS_AGO}
    # reverse-sorted by the key: the recent near-tie now leads …
    assert mod.recency_sort_key(recent, now=NOW) > mod.recency_sort_key(old, now=NOW)
    # … and the plain score is untouched on the row
    assert recent["score"] == 0.825
    # a below-floor node ranks behind every above-floor node, recent or not
    edge = {"score": 0.701, "updated_at": TEN_DAYS_AGO}
    low = {"score": 0.695, "updated_at": TWO_HOURS_AGO}
    assert (mod.recency_sort_key(edge, floor=0.70, now=NOW)
            > mod.recency_sort_key(low, floor=0.70, now=NOW))
    # without a floor (the interactive CLI) the boost applies as it is
    assert (mod.recency_sort_key(low, now=NOW)
            > mod.recency_sort_key(edge, now=NOW))
