# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: ``requests.get("https://…")`` is a service call. The pattern's own
comment promised ``lib.method("url")``, but it only matched ``lib("url")``."""

from __future__ import annotations

import pytest

from vco_lib.codegraph_lang._shared import _extract_external_calls

U = "https://api.example.com/v1/items"


def _calls(code: str, imports=("requests",), language: str = "Python"):
    return [(r["interaction_type"], r["protocol"], r["endpoint"])
            for r in _extract_external_calls(code, list(imports), language, "a.py")]


@pytest.mark.parametrize("verb", ["get", "post", "put", "patch", "delete", "head", "options"])
@pytest.mark.parametrize("client", ["requests", "httpx", "self.session", "client"])
def test_every_verb_on_every_claimed_client(client, verb):
    assert _calls(f'{client}.{verb}("{U}", timeout=3)') == [("http", verb.upper(), "/v1/items")]


@pytest.mark.parametrize("code, protocol", [
    (f"requests.request('DELETE', '{U}')", "DELETE"),
    (f"requests.request(method='PUT', url='{U}')", "PUT"),
    (f"httpx.stream('GET', '{U}')", "GET"),
    (f"session.get(\n    url='{U}',\n)", "GET"),
    ("requests.get('https://api.example.com/posts')", "GET"),  # the verb is the call's own
])
def test_the_verb_comes_from_the_call(code, protocol):
    assert [c[1] for c in _calls(code)] == [protocol]


def test_neighbouring_calls_keep_their_own_verb_and_row():
    rows = _extract_external_calls(
        f'requests.post("{U}")\nrequests.get("{U}")\n', ["requests"], "Python", "a.py")
    assert [r["protocol"] for r in rows] == ["POST", "GET"]
    keys = {(r.get("source", ""), r["endpoint"]) for r in rows}
    assert len(keys) == 2, "one row would overwrite the other"
    assert "source" not in rows[0], "the first keeps the identity it always had"


@pytest.mark.parametrize("code", [
    'session.get("user_identifier")',
    'client.get("cache:some-key")',
    f'# requests.get("{U}")',
    f'"""requests.get("{U}")"""',
    "requests.get(url)",
])
def test_what_is_not_a_literal_url_call(code):
    assert _calls(code) == []


def test_the_import_gate_still_holds():
    assert _calls(f'session.get("{U}")', imports=("json",)) == []


def test_aiohttp_websocket_and_ruby():
    assert _calls('session.ws_connect("wss://x.example.com/feed")', ("aiohttp",)) == [
        ("websocket", "WSS", "/feed")]
    assert _calls(f'HTTParty.post("{U}")', ("httparty",), "Ruby")[0][1] == "POST"
