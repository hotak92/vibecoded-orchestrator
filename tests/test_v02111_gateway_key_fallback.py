# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — a refused vendor key falls back to the vendor's next key.

Driven end to end through the gateway against a stub upstream that answers
per Authorization header. Each act has its leave-alone twin: fallback off,
no entry, a model-level 403, a streamed body.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from model_router.auth import OAuthReader
from model_router.secrets import VendorKeyResolver
from model_router.server import APP_KEY, create_app
from tests.test_model_router_server import HOST_TOKEN, GatewayTestBase, _Upstream

KEYS = {
    "zai_a": "wp9-synthetic-zai-key-a-0000",
    "zai_b": "wp9-synthetic-zai-key-b-0000",
}
OK_BODY = {"id": "msg_1", "type": "message", "model": "glm-5.3", "content": [],
           "usage": {"input_tokens": 10, "output_tokens": 2}}


class _KeyedUpstream(_Upstream):
    """Answers ``refuse[<key>]`` (status, body) for that key, else 200."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse: dict[str, tuple[int, dict]] = {}

    async def _messages(self, request: web.Request) -> web.StreamResponse:
        await self._record(request)
        auth = request.headers.get("Authorization", "")
        for key, (status, body) in self.refuse.items():
            if auth == f"Bearer {key}":
                return web.json_response(body, status=status)
        return web.json_response(OK_BODY)

    def keys_seen(self) -> list[str]:
        out = []
        for r in self.message_requests:
            auth = r["headers"].get("Authorization", "")
            out.append(next((n for n, v in KEYS.items() if auth == f"Bearer {v}"), "?"))
        return out


class _Clock:
    def __init__(self) -> None:
        self.now = 1_900_000_000.0

    def __call__(self) -> float:
        return self.now


class KeyFallbackBase(GatewayTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # Swap in the keyed stub (same URL shape as the base's vendor stub).
        self.keyed = _KeyedUpstream()
        url = await self.keyed.start()
        self.addAsyncCleanup(self.keyed.stop)
        self.vendor = dataclasses.replace(self.vendor, upstream=url)
        self.plan: Any = None
        self.wall = _Clock()

    async def client_for(self, plan) -> TestClient:
        self.plan = plan
        self.resolver = VendorKeyResolver(
            getter=lambda key, project=None: KEYS[key],
            key_plan=lambda vendor_id: self.plan,
            wall_clock=self.wall,
        )
        app = create_app(
            self.config,
            vendors={self.vendor.vendor_id: self.vendor},
            anthropic=self.anthropic,
            oauth_reader=OAuthReader(self.credentials),
            key_resolver=self.resolver,
            token_permissions="owner_only",
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def ledger_rows(self, client: TestClient) -> list[dict]:
        await client.server.app[APP_KEY].quiesce()
        if not self.usage_ledger_path.exists():
            return []
        return [json.loads(line) for line in self.usage_ledger_path.read_text().splitlines() if line]

    async def ask(self, client: TestClient, *, big: bool = False) -> tuple[int, str, list[str]]:
        body = {"model": "claude-gw/glm-5.3", "max_tokens": 8,
                "messages": [{"role": "user", "content": "x" * (64 if big else 1)}]}
        with self.assertLogs("model_router.server", level=logging.INFO) as cap:
            resp = await client.post("/v1/messages", json=body,
                                     headers={"Authorization": f"Bearer {HOST_TOKEN}"})
            text = await resp.text()
        access = [line for line in cap.output if "status=" in line and "route=" in line]
        return resp.status, text, access


# A plain rate limit (no exhaustion evidence), so the quota machinery's own
# exhausted-verdict re-probe never adds a request the assertions would count.
QUOTA_429 = (429, {"type": "error", "error": {"type": "rate_limit_error",
                                               "message": "too many requests"}})
INVALID_401 = (401, {"type": "error", "error": {"type": "authentication_error",
                                                 "message": "invalid x-api-key"}})
MODEL_403 = (403, {"type": "error", "error": {"type": "access_denied",
                                               "code": "access_denied",
                                               "message": "model not available"}})


class KeyFallbackTests(KeyFallbackBase):
    async def test_a_429_on_the_primary_is_retried_with_the_next_key(self) -> None:
        client = await self.client_for((("zai_a", "zai_b"), True))
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = QUOTA_429
        status, text, access = await self.ask(client)
        self.assertEqual(status, 200)
        self.assertEqual(self.keyed.keys_seen(), ["zai_a", "zai_b"])
        self.assertTrue(any("key=zai_b" in a and "key_fallback=1" in a
                            and "key_refused=zai_a:exhausted" in a for a in access), access)
        for value in KEYS.values():
            self.assertNotIn(value, " ".join(access))
        # The next request goes straight to the key that is not cooling.
        await self.ask(client)
        self.assertEqual(self.keyed.keys_seen(), ["zai_a", "zai_b", "zai_b"])
        health = await (await client.get("/health")).json()
        choice = health["vendor_key_choice"]["vendors"]["zai"]
        self.assertEqual(choice["in_use"], "zai_b")
        self.assertTrue(choice["in_use_is_fallback"])
        states = {k["name"]: k for k in choice["keys"]}
        self.assertEqual(states["zai_a"]["state"], "cooling")
        self.assertIsNotNone(states["zai_a"]["cooling_until"])
        self.assertEqual(states["zai_b"]["state"], "ok")
        for value in KEYS.values():
            self.assertNotIn(value, json.dumps(health))
        rows = await self.ledger_rows(client)
        self.assertEqual([(r["vendor_key"], r["vendor_key_fallback"]) for r in rows],
                         [("zai_b", True), ("zai_b", True)])
        ledger = self.usage_ledger_path.read_text()
        for value in KEYS.values():
            self.assertNotIn(value, ledger)

    async def test_the_primary_is_recorded_without_the_fallback_flag(self) -> None:
        client = await self.client_for((("zai_a", "zai_b"), True))
        status, _text, access = await self.ask(client)
        self.assertEqual(status, 200)
        self.assertTrue(any("key=zai_a" in a and "key_fallback" not in a for a in access), access)
        rows = await self.ledger_rows(client)
        self.assertEqual([(r["vendor_key"], r["vendor_key_fallback"]) for r in rows],
                         [("zai_a", None)])

    async def test_the_cooldown_ends_by_itself(self) -> None:
        client = await self.client_for((("zai_a", "zai_b"), True))
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = QUOTA_429
        await self.ask(client)
        self.keyed.refuse.clear()
        self.wall.now += 301  # past the 5-minute bound (no reset known)
        await self.ask(client)
        self.assertEqual(self.keyed.keys_seen(), ["zai_a", "zai_b", "zai_a"])

    async def test_a_401_falls_back_too(self) -> None:
        client = await self.client_for((("zai_a", "zai_b"), True))
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = INVALID_401
        status, _text, access = await self.ask(client)
        self.assertEqual(status, 200)
        self.assertTrue(any("key_refused=zai_a:invalid" in a for a in access), access)

    async def test_fallback_off_relays_the_refusal_with_one_request(self) -> None:
        client = await self.client_for((("zai_a", "zai_b"), False))
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = QUOTA_429
        status, _text, access = await self.ask(client)
        self.assertEqual(status, 429)
        self.assertEqual(self.keyed.keys_seen(), ["zai_a"])
        self.assertTrue(any("key=zai_a" in a and "key_fallback" not in a for a in access))

    async def test_no_entry_is_untouched(self) -> None:
        # The declared names are zai's; the stub's KEYS do not name them, so
        # give the getter the declared primary.
        KEYS[self.vendor.secret_keys[0]] = KEYS["zai_a"]
        self.addCleanup(KEYS.pop, self.vendor.secret_keys[0])
        client = await self.client_for(None)
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = QUOTA_429
        status, _text, access = await self.ask(client)
        self.assertEqual(status, 429)
        self.assertEqual(len(self.keyed.message_requests), 1)
        self.assertFalse(any("key=" in a for a in access), access)
        health = await (await client.get("/health")).json()
        self.assertEqual(health["vendor_key_choice"]["vendors"], {})
        # An answered request certainly writes a row: it names no key.
        self.keyed.refuse.clear()
        self.assertEqual((await self.ask(client))[0], 200)
        rows = await self.ledger_rows(client)
        self.assertTrue(rows)
        self.assertTrue(all(r["vendor_key"] is None and r["vendor_key_fallback"] is None
                            for r in rows), rows)

    async def test_a_model_level_403_is_relayed_verbatim_without_fallback(self) -> None:
        client = await self.client_for((("zai_a", "zai_b"), True))
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = MODEL_403
        status, text, _access = await self.ask(client)
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(text), MODEL_403[1])  # the held body, whole
        self.assertEqual(self.keyed.keys_seen(), ["zai_a"])

    async def test_each_key_is_tried_once_then_the_refusal_is_relayed(self) -> None:
        client = await self.client_for((("zai_a", "zai_b"), True))
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = QUOTA_429
        self.keyed.refuse["wp9-synthetic-zai-key-b-0000"] = QUOTA_429
        status, _text, _access = await self.ask(client)
        self.assertEqual(status, 429)
        self.assertEqual(self.keyed.keys_seen()[:2], ["zai_a", "zai_b"])
        self.assertNotIn("zai_b", self.keyed.keys_seen()[2:])

    async def test_a_streamed_body_is_never_retried(self) -> None:
        self.config.rewrite_buffer_bytes = 16  # every body below is streamed on
        client = await self.client_for((("zai_a", "zai_b"), True))
        self.keyed.refuse["wp9-synthetic-zai-key-a-0000"] = QUOTA_429
        status, _text, _access = await self.ask(client, big=True)
        self.assertEqual(status, 429)
        self.assertEqual(self.keyed.keys_seen(), ["zai_a"])


class UsageReadingPerKeyTests(KeyFallbackBase):
    def test_known_reset_reads_only_that_keys_full_window(self) -> None:
        from model_router.usage_windows import UsageWindows, Window

        uw = UsageWindows(
            anthropic_upstream="http://x", vendors={}, oauth_token=lambda: None,
            vendor_key=None, fetch=None, ledger_path=lambda: None,  # type: ignore[arg-type]
            clock=lambda: 1000.0, key_names=lambda vid: ("zai_a", "zai_b"),
            resets_path=lambda: None,
        )
        full = Window("5h", "5h", 100.0, 4600.0, "endpoint", 1000.0)
        uw._key_readings[("zai", "zai_a")] = ([full], None, 990.0)
        self.assertEqual(uw.known_reset("zai", "zai_a"), 4600.0)
        self.assertIsNone(uw.known_reset("zai", "zai_b"))  # not checked
        rows = uw._key_rows("zai", 1000.0)
        self.assertEqual([r["state"] for r in rows], ["checked", "not_checked"])
        self.assertIsNone(UsageWindows(
            anthropic_upstream="http://x", vendors={}, oauth_token=lambda: None,
            vendor_key=None, fetch=None, ledger_path=lambda: None,  # type: ignore[arg-type]
            resets_path=lambda: None,
        )._key_rows("zai", 1000.0))

    def test_a_reading_is_kept_under_the_key_it_was_taken_with(self) -> None:
        from types import SimpleNamespace

        from model_router.usage_windows import UsageWindows, Window

        uw = UsageWindows(
            anthropic_upstream="http://x", vendors={}, oauth_token=lambda: None,
            vendor_key=None, fetch=None, ledger_path=lambda: None,  # type: ignore[arg-type]
            clock=lambda: 1000.0, key_names=lambda vid: ("zai_a", "zai_b"),
            resets_path=lambda: None,
        )
        win = Window("5h", "5h", 40.0, 4600.0, "endpoint", 1000.0)
        good = SimpleNamespace(problem=None, windows=[win], plan="pro")
        uw._remember_key_reading("zai", "zai_b", 200, good)  # type: ignore[arg-type]
        rows = {r["name"]: r for r in uw._key_rows("zai", 1000.0) or []}
        self.assertTrue(rows["zai_b"]["in_use"])
        self.assertEqual(rows["zai_b"]["state"], "checked")
        self.assertEqual(rows["zai_b"]["plan"], "pro")
        self.assertEqual(rows["zai_a"]["state"], "not_checked")
        # Leave-alone: a failed reading, or one without a key name, keeps nothing.
        uw._remember_key_reading("zai", "zai_a", 500, good)  # type: ignore[arg-type]
        uw._remember_key_reading("zai", None, 200, good)  # type: ignore[arg-type]
        rows = {r["name"]: r for r in uw._key_rows("zai", 1000.0) or []}
        self.assertEqual(rows["zai_a"]["state"], "not_checked")
