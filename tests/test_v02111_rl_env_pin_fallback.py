# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111: a stale RL_SERVER_URL / RL_SERVER_PORT pin no longer strands a
project off the RL reranker container.

A project's settings ``env`` may pin ``RL_SERVER_URL`` / ``RL_SERVER_PORT``
(left over from the pre-container per-project RL servers). The pin outranks
the hub's answer, so until v0.2.110 such a project talked only to a legacy
server (no ``protocol_version`` → refused) or to nothing, and never reached the
global ``vct-rl-reranker`` container. Now the pin keeps its precedence but
carries the hub-resolved container as a fallback: a pin that does not answer,
or answers without protocol v2, is dropped at negotiation for the container,
with ONE warning naming it. A pin to a valid protocol-2 server is the user's
choice and stays.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "claude_mcp_servers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

rlc = pytest.importorskip("claude_mcp_servers.rl_client.client")

PIN = "http://127.0.0.1:11444"
HUB_PORT = 11450
HUB = f"http://127.0.0.1:{HUB_PORT}"

LEGACY_HEALTH = {"ok": True, "model": "RLModel loaded"}
CONTAINER_HEALTH = {
    "ok": True, "model": "not trained", "protocol_version": 2,
    "embedding_space": "qwen3", "embedding_dim": 4, "per_project_gate": True,
}


class _Resp:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


class _FakeHttp:
    """Answers ``/health`` per base URL; a URL absent from ``routes`` is
    unreachable (connection refused)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[str] = []

    async def get(self, url, timeout=None, headers=None):
        self.calls.append(url)
        for base, payload in self.routes.items():
            if url.startswith(base + "/"):
                return _Resp(payload)
        raise ConnectionError(f"refused: {url}")

    async def aclose(self):
        pass


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in rlc.RL_PIN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    rlc._WARNED_PINS.clear()


def _client(monkeypatch, env_key, env_value, routes):
    monkeypatch.setenv(env_key, env_value)
    ep = rlc.resolve_wired_endpoint(HUB_PORT)
    http = _FakeHttp(routes)
    client = rlc.RLClient(
        text_dim=4, active_embedding="qwen3", base_url=ep.url, client=http,
        fallback_base_url=ep.fallback_url, pin_source=ep.source, pin_raw=ep.pin_raw,
    )
    return client, http


def test_a_pin_to_a_legacy_server_falls_back_to_the_container(monkeypatch, caplog):
    client, http = _client(monkeypatch, "RL_SERVER_PORT", "11444",
                           {PIN: LEGACY_HEALTH, HUB: CONTAINER_HEALTH})
    with caplog.at_level(logging.WARNING, logger=rlc.logger.name):
        neg = asyncio.run(client.negotiate())
    assert neg.status == "compatible", neg
    assert client.base_url == HUB
    assert client.pin_ignored == PIN
    assert "pre-protocol-2" in (client.pin_ignored_reason or "")
    assert "RL_SERVER_PORT=11444" in neg.detail
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "RL_SERVER_PORT=11444" in warnings[0], warnings
    assert http.calls == [f"{PIN}/health", f"{HUB}/health"]


def test_a_pin_nothing_answers_falls_back_to_the_container(monkeypatch):
    client, _http = _client(monkeypatch, "RL_SERVER_URL", "http://127.0.0.1:11441/",
                            {HUB: CONTAINER_HEALTH})
    neg = asyncio.run(client.negotiate())
    assert neg.status == "compatible", neg
    assert client.base_url == HUB
    assert client.pin_ignored == "http://127.0.0.1:11441"
    assert client.pin_ignored_reason == "nothing answers there"


def test_a_pin_to_a_valid_protocol_2_server_is_kept(monkeypatch):
    """The user's choice: a pin that answers with protocol v2 stays."""
    client, http = _client(monkeypatch, "RL_SERVER_PORT", "11444",
                           {PIN: CONTAINER_HEALTH, HUB: CONTAINER_HEALTH})
    neg = asyncio.run(client.negotiate())
    assert neg.status == "compatible"
    assert client.base_url == PIN
    assert client.pin_ignored is None
    assert http.calls == [f"{PIN}/health"]


def test_one_warning_per_pin_per_process(monkeypatch, caplog):
    routes = {PIN: LEGACY_HEALTH, HUB: CONTAINER_HEALTH}
    with caplog.at_level(logging.WARNING, logger=rlc.logger.name):
        for _ in range(3):
            client, _http = _client(monkeypatch, "RL_SERVER_PORT", "11444", routes)
            asyncio.run(client.negotiate())
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_without_a_hub_port_there_is_no_fallback(monkeypatch):
    """No hub answer → nothing to fall back to: the pin's own verdict stands."""
    monkeypatch.setenv("RL_SERVER_PORT", "11444")
    ep = rlc.resolve_wired_endpoint(None)
    assert ep.fallback_url is None
    client = rlc.RLClient(text_dim=4, active_embedding="qwen3", base_url=ep.url,
                          client=_FakeHttp({PIN: LEGACY_HEALTH}),
                          fallback_base_url=ep.fallback_url)
    neg = asyncio.run(client.negotiate())
    assert neg.status == "degraded_old_server"
    assert client.base_url == PIN


def test_the_hub_rung_carries_no_fallback():
    ep = rlc.resolve_wired_endpoint(HUB_PORT)
    assert (ep.url, ep.source, ep.fallback_url) == (HUB, rlc.HUB_PORT_SOURCE, None)


def test_a_pin_equal_to_the_hub_port_carries_no_fallback(monkeypatch):
    monkeypatch.setenv("RL_SERVER_PORT", str(HUB_PORT))
    ep = rlc.resolve_wired_endpoint(HUB_PORT)
    assert ep.url == HUB and ep.fallback_url is None


@pytest.mark.parametrize("payload,ok", [
    ({"ok": True, "model": "RLModel loaded"}, False),
    ({"ok": True, "protocol_version": 1}, False),
    ({"ok": True, "protocol_version": 2}, True),
    ({"ok": False, "protocol_version": 2}, False),
    ({"ok": True, "protocol_version": True}, False),
    (None, False),
])
def test_health_speaks_protocol(payload, ok):
    assert rlc.health_speaks_protocol(payload) is ok


def test_the_mcp_wires_the_fallback(monkeypatch):
    """The MCP's ``_get_rl_client`` builds its client from the shared endpoint:
    a pinned project's client carries the hub container as its fallback."""
    import claude_mcp_servers.weaviate_mcp.server as srv

    monkeypatch.setenv("RL_SERVER_PORT", "11444")
    monkeypatch.setattr(
        srv, "_try_resolve_project_config",
        lambda: SimpleNamespace(rl_server_port=HUB_PORT, project_id="p1"),
    )
    srv._rl_client_instances.clear()
    try:
        client = srv._get_rl_client()
        assert client is not None
        assert client.base_url == PIN
        assert client._fallback_base_url == HUB
    finally:
        srv._rl_client_instances.clear()


def test_rl_doctor_reports_the_ignored_pin(monkeypatch):
    """rl-doctor builds the same client: an unanswered pin is reported as
    ignored, with the hub as the source of the URL it ended on. Both URLs
    are unroutable here (nothing real is probed)."""
    import claude_mcp_servers.weaviate_mcp.server as srv
    from claude_mcp_servers.scripts import rl_doctor

    monkeypatch.setenv("RL_SERVER_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(
        srv, "_try_resolve_project_config",
        lambda: SimpleNamespace(rl_server_port=1, project_id="p1"),
    )
    res = rl_doctor._probe_container()
    assert res["pinned_url_ignored"] == "http://127.0.0.1:9", res
    assert res["pin_source"] == "env RL_SERVER_URL", res
    assert res["client_base_url"] == "http://127.0.0.1:1", res
    assert res["port_source"] == "hub rl_server_port", res
