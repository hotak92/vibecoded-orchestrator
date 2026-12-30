# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.73 RL-5 — bounded retention / GC for the ``rl_events`` store.

The ``rl_events`` launcher.db table is append-only (``insert_rl_event`` never
deletes). This suite covers the Python-side retention DRIVER
(``rl_client.rl_retention``) that decides when/what to prune and drives the
hub prune route (``hub_writer.post_rl_prune``):

  * age + row-count cutoff resolution from env, with sane defaults;
  * the in-flight-citation protection floor (the cutoff is never more recent
    than now - 6h, so a too-aggressive age setting can't orphan a pending
    citation);
  * cadence throttle (≤1 pass/interval per process);
  * opt-out env;
  * graceful degrade when the hub prune route is absent (older hub binary);
  * soft-fail: a raising prune fn never propagates;
  * the writer path drives retention after a successful retrieval write.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_mcp_servers.rl_client import rl_retention
from claude_mcp_servers.rl_client.telemetry_writer import RLTelemetryWriter

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = PROJECT_ROOT / "claude_mcp_servers"
for _p in (str(PROJECT_ROOT), str(MCP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_NOW_MS = 1_700_000_000_000
_DAY_MS = 86_400_000


@pytest.fixture(autouse=True)
def _reset_throttle():
    rl_retention._reset_throttle_for_test()
    yield
    rl_retention._reset_throttle_for_test()


@pytest.fixture
def _clean_env():
    keys = [
        "RL_EVENTS_RETENTION_MAX_AGE_DAYS",
        "RL_EVENTS_RETENTION_MAX_ROWS",
        "RL_EVENTS_RETENTION_DISABLED",
        "RL_EVENTS_RETENTION_MIN_INTERVAL_S",
    ]
    with patch.dict(os.environ, {}, clear=False):
        for k in keys:
            os.environ.pop(k, None)
        yield


# ── plan computation ────────────────────────────────────────────────────


def test_default_plan_is_age_90_days(_clean_env):
    plan = rl_retention.compute_retention_plan(now_ms=_NOW_MS)
    assert plan.cutoff_ms == _NOW_MS - 90 * _DAY_MS
    assert plan.max_rows is None
    assert "age>90d" in plan.reason


def test_age_zero_disables_age_bound(_clean_env):
    os.environ["RL_EVENTS_RETENTION_MAX_AGE_DAYS"] = "0"
    plan = rl_retention.compute_retention_plan(now_ms=_NOW_MS)
    assert plan.cutoff_ms is None
    assert plan.is_noop()


def test_row_bound_when_configured(_clean_env):
    os.environ["RL_EVENTS_RETENTION_MAX_AGE_DAYS"] = "0"
    os.environ["RL_EVENTS_RETENTION_MAX_ROWS"] = "50000"
    plan = rl_retention.compute_retention_plan(now_ms=_NOW_MS)
    assert plan.cutoff_ms is None
    assert plan.max_rows == 50000
    assert "rows>50000" in plan.reason
    assert not plan.is_noop()


def test_age_older_than_floor_is_not_clamped(_clean_env):
    # A 30-day cutoff is OLDER than the in-flight floor (the citation
    # collector's 7-day abandoned bound + 1 day), so it is already safe and
    # must pass through un-clamped.
    os.environ["RL_EVENTS_RETENTION_MAX_AGE_DAYS"] = "30"
    plan = rl_retention.compute_retention_plan(now_ms=_NOW_MS)
    assert plan.cutoff_ms == _NOW_MS - 30 * _DAY_MS
    assert "clamped" not in plan.reason


def test_inflight_floor_follows_the_citation_collector_bound(_clean_env, monkeypatch):
    """v0.2.102 W6-RL2: pending citations no longer expire after an hour; one
    can wait until its chat ends and the collector removes an abandoned one
    only after RL_CITATION_ABANDONED_DAYS. A 1-day age bound would prune
    retrieval events whose citations are still pending, so it is clamped to
    that bound plus a day — and follows the bound when it is tuned."""
    monkeypatch.delenv("RL_CITATION_ABANDONED_DAYS", raising=False)
    os.environ["RL_EVENTS_RETENTION_MAX_AGE_DAYS"] = "1"
    plan = rl_retention.compute_retention_plan(now_ms=_NOW_MS)
    assert plan.cutoff_ms == _NOW_MS - 8 * _DAY_MS
    assert "clamped-to-inflight-floor" in plan.reason
    monkeypatch.setenv("RL_CITATION_ABANDONED_DAYS", "13")
    plan = rl_retention.compute_retention_plan(now_ms=_NOW_MS)
    assert plan.cutoff_ms == _NOW_MS - 14 * _DAY_MS


def test_inflight_floor_clamps_subfloor_age():
    # Directly exercise the clamp: patch the floor to a LARGE window so a
    # 1-day cutoff falls inside it and must be clamped back.
    with patch.dict(os.environ, {"RL_EVENTS_RETENTION_MAX_AGE_DAYS": "1"}, clear=False):
        with patch.object(rl_retention, "_INFLIGHT_PROTECT_SECONDS", 10 * 86_400.0):
            plan = rl_retention.compute_retention_plan(now_ms=_NOW_MS)
            # cutoff clamped to now - 10 days (the floor), NOT now - 1 day.
            assert plan.cutoff_ms == _NOW_MS - 10 * _DAY_MS
            assert "clamped-to-inflight-floor" in plan.reason


# ── driver behaviour ────────────────────────────────────────────────────


def test_disabled_env_skips(_clean_env):
    os.environ["RL_EVENTS_RETENTION_DISABLED"] = "true"
    calls = []
    res = rl_retention.maybe_run_retention(prune_fn=lambda **k: calls.append(k))
    assert res["ran"] is False
    assert res["skipped"] == "disabled"
    assert calls == []


def test_prune_called_with_resolved_cutoff(_clean_env):
    captured = {}

    def _fake_prune(**kw):
        captured.update(kw)
        return {"ok": True, "deleted": 42}

    res = rl_retention.maybe_run_retention(
        project_id="proj-1", force=True, now_ms=_NOW_MS, prune_fn=_fake_prune
    )
    assert res["ran"] is True
    assert res["deleted"] == 42
    assert captured["cutoff_ms"] == _NOW_MS - 90 * _DAY_MS
    assert captured["project_id"] == "proj-1"


def test_route_absent_returns_unsupported(_clean_env):
    # prune_fn returns None → route missing on this hub binary.
    res = rl_retention.maybe_run_retention(force=True, prune_fn=lambda **k: None)
    assert res["ran"] is False
    assert res["skipped"] == "route_unsupported"


def test_prune_error_is_soft_fail(_clean_env):
    def _boom(**kw):
        raise RuntimeError("hub wedged")

    res = rl_retention.maybe_run_retention(force=True, prune_fn=_boom)
    assert res["ran"] is False
    assert res["skipped"] == "prune_error"


def test_throttle_blocks_second_pass(_clean_env):
    calls = []

    def _fake_prune(**kw):
        calls.append(kw)
        return {"deleted": 0}

    # First pass (fresh process) allowed; second within the interval blocked.
    r1 = rl_retention.maybe_run_retention(now_ms=_NOW_MS, prune_fn=_fake_prune)
    r2 = rl_retention.maybe_run_retention(now_ms=_NOW_MS + 1000, prune_fn=_fake_prune)
    assert r1["ran"] is True
    assert r2["skipped"] == "throttled"
    assert len(calls) == 1


def test_noop_plan_consumes_throttle_but_does_not_call(_clean_env):
    os.environ["RL_EVENTS_RETENTION_MAX_AGE_DAYS"] = "0"  # no age, no rows → noop
    calls = []
    res = rl_retention.maybe_run_retention(
        now_ms=_NOW_MS, prune_fn=lambda **k: calls.append(k)
    )
    assert res["ran"] is False
    assert res["skipped"] == "noop"
    assert calls == []


# ── writer-path integration ─────────────────────────────────────────────


def test_writer_drives_retention_after_retrieval(_clean_env):
    posted = []
    driven = {"n": 0}

    def _hub_post(env):
        posted.append(env)
        return True

    def _fake_maybe(**kw):
        driven["n"] += 1
        return {"ran": False, "skipped": "noop"}

    writer = RLTelemetryWriter(project="P", project_id="pid-1", hub_post_fn=_hub_post)
    with patch(
        "claude_mcp_servers.rl_client.rl_retention.maybe_run_retention", _fake_maybe
    ):
        writer.log_retrieval(
            task_id="t1",
            task_type="mcp_interactive",
            query="q",
            nodes=[{"title": "N", "score": 0.5}],
        )
    assert len(posted) == 1  # the retrieval event was written
    assert driven["n"] == 1  # retention was driven exactly once


def test_writer_retention_soft_fails(_clean_env):
    def _hub_post(env):
        return True

    def _boom(**kw):
        raise RuntimeError("driver blew up")

    writer = RLTelemetryWriter(project="P", hub_post_fn=_hub_post)
    with patch(
        "claude_mcp_servers.rl_client.rl_retention.maybe_run_retention", _boom
    ):
        # Must NOT raise — retention failure never breaks a telemetry write.
        writer.log_retrieval(
            task_id="t2", task_type="mcp_interactive", query="q", nodes=[]
        )


# --------------------------------------------------------------------------
# Prune scope: a session with no known project must not prune the rows of
# projects that did not choose its retention settings.
# --------------------------------------------------------------------------


def _capture_prune(calls: list):
    def _prune(**kw):
        calls.append(kw)
        return {"ok": True, "deleted": 0}

    return _prune


def test_known_project_prunes_only_that_project(_clean_env):
    calls: list = []
    res = rl_retention.maybe_run_retention(
        project_id="proj-a", force=True, now_ms=_NOW_MS, prune_fn=_capture_prune(calls)
    )
    assert res["ran"] is True
    assert calls[0]["project_id"] == "proj-a"
    assert calls[0]["scope"] == "project"


def test_unknown_project_takes_only_the_unowned_rows(_clean_env):
    """The session cannot say which project it is: its pass is limited to the
    rows nobody can answer for, so a registered project that opted out, or set
    a longer age, keeps its rows."""
    calls: list = []
    res = rl_retention.maybe_run_retention(
        project_id=None, force=True, now_ms=_NOW_MS, prune_fn=_capture_prune(calls)
    )
    assert res["ran"] is True
    assert calls[0]["project_id"] is None
    assert calls[0]["scope"] == "unowned"


def test_manual_prune_covers_every_project(_clean_env, monkeypatch):
    """``rl_doctor.py --prune`` is a person's explicit wish for the machine."""
    from claude_mcp_servers.scripts import rl_doctor

    seen: list = []

    def _fake(force=False, **kw):
        seen.append({"force": force, **kw})
        return {"ran": True, "skipped": None, "deleted": 5, "reason": "test"}

    monkeypatch.setattr(
        "claude_mcp_servers.rl_client.rl_retention.maybe_run_retention", _fake
    )
    assert rl_doctor._run_prune_now()["deleted"] == 5
    assert seen == [{"force": True, "scope": "all"}]


def _prune_body_sent(monkeypatch, **kw) -> dict:
    """The JSON body ``post_rl_prune`` really sends to a hub."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from claude_mcp_servers.rl_client import hub_writer

    received: list = []

    class _Hub(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — required name
            received.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true,"deleted":0}')

        def log_message(self, *a):  # silence
            pass

    server = HTTPServer(("127.0.0.1", 0), _Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("VCT_HUB_ALLOW_TEST_POST", "1")
        monkeypatch.setattr(hub_writer, "_read_hub_token", lambda: "token")
        monkeypatch.setattr(hub_writer, "_read_hub_port", lambda: server.server_address[1])
        assert hub_writer.post_rl_prune(cutoff_ms=10, **kw) is not None
    finally:
        server.shutdown()
        server.server_close()
    assert len(received) == 1
    return received[0]


def test_unknown_project_request_names_the_unowned_scope(monkeypatch):
    body = _prune_body_sent(monkeypatch, project_id=None)
    # The empty id: a hub from before `scope` reads a missing one as "all".
    assert body == {"cutoff_ms": 10, "scope": "unowned", "project_id": ""}


def test_known_project_request_names_the_project(monkeypatch):
    body = _prune_body_sent(monkeypatch, project_id="proj-a")
    assert body == {"cutoff_ms": 10, "scope": "project", "project_id": "proj-a"}


def test_manual_request_names_every_row(monkeypatch):
    body = _prune_body_sent(monkeypatch, scope="all")
    assert body == {"cutoff_ms": 10, "scope": "all"}

