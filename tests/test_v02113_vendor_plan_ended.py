# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 — "the plan has ended" is neither a bad key nor a quota window.

Live 2026-12-23: with the QwenCloud plan ended, every model answered HTTP 403,
code ``AccessDenied.Unpurchased``. The gateway struck the key, relayed a 403
the client shows as a login problem, and kept offering the models.

Driven through the real gateway against a stub that refuses per (key, model).
"""
from __future__ import annotations

import dataclasses
import json
import unittest
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from model_router.auth import OAuthReader
from model_router.plan_holds import PLAN_RECHECK_S, PlanHolds
from model_router.secrets import VendorKeyResolver
from model_router.server import APP_KEY, create_app
from model_router.vendors import VENDORS, is_plan_refusal
from tests.test_model_router_server import GatewayTestBase, _Upstream
from tests.test_v02102_gateway_routing import EXHAUSTED, HAIKU, LadderTestBase, _success
from tests.test_v02111_gateway_key_fallback import KEYS, OK_BODY, _Clock
from vco_lib.gateway_preflight import decide

UNPURCHASED = {
    "error": {
        "code": "AccessDenied.Unpurchased",
        "message": "Access to model denied. Please make sure you are eligible "
                   "for using the model.",
    },
}
MAX = "claude-gw/qwen/qwen4-max"
FLASH = "claude-gw/qwen/qwen3.8-flash"
GLM = "claude-gw/qwen/glm-5.3"


class _PlanUpstream(_Upstream):
    """403 ``Unpurchased`` for every ``(key name, model)`` in ``outside``."""

    def __init__(self) -> None:
        super().__init__()
        self.outside: set[tuple[str, str]] = set()
        self.body: dict = UNPURCHASED

    async def _messages(self, request: web.Request) -> web.StreamResponse:
        await self._record(request)
        name, model = self.seen()[-1]
        if (name, model) in self.outside:
            return web.json_response(self.body, status=403)
        return web.json_response({**OK_BODY, "model": model})

    def seen(self) -> list[tuple[str, str]]:
        out = []
        for r in self.message_requests:
            auth = r["headers"].get("Authorization", "")
            name = next((n for n, v in KEYS.items() if auth == f"Bearer {v}"), "?")
            out.append((name, json.loads(r["body"])["model"]))
        return out


class PlanBase(GatewayTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.up = _PlanUpstream()
        url = await self.up.start()
        self.addAsyncCleanup(self.up.stop)
        self.qwen = dataclasses.replace(VENDORS["qwen"], upstream=url, catalog_url=None)
        self.wall = _Clock()
        self.client = await self.client_for((("zai_a",), False))

    async def client_for(self, plan: Any) -> TestClient:
        app = create_app(
            self.config,
            vendors={"qwen": self.qwen},
            anthropic=self.anthropic,
            oauth_reader=OAuthReader(self.credentials),
            key_resolver=VendorKeyResolver(
                getter=lambda key, project=None: KEYS[key],
                key_plan=lambda vendor_id: plan,
                wall_clock=self.wall,
            ),
            token_permissions="owner_only",
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def gateway(self) -> Any:
        return self.client.app[APP_KEY]

    async def ask(self, model: str, path: str = "/v1/messages") -> tuple[int, dict, Any]:
        resp = await self.client.post(path, headers=self.auth(), json={
            "model": model, "max_tokens": 8,
            "messages": [{"role": "user", "content": "x"}],
        })
        return resp.status, await resp.json(), resp.headers

    async def get(self, path: str) -> dict:
        return await (await self.client.get(path, headers=self.auth())).json()

    async def offered(self) -> list[str]:
        rows = (await self.get("/v1/models"))["data"]
        return [r["id"] for r in rows if "/qwen/" in r["id"]]


class PlanRefusalTests(PlanBase):
    async def test_the_user_reads_plan_not_bad_key_and_the_key_is_not_struck(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max")}
        status, body, headers = await self.ask(MAX)
        self.assertEqual(status, 429)
        message = body["error"]["message"]
        self.assertIn("Your QwenCloud plan has ended or does not include 'qwen4-max'", message)
        self.assertIn("your key is fine", message)
        self.assertEqual(headers["x-should-retry"], "false")
        self.assertNotIn("Retry-After", headers)
        self.assertEqual(self.gateway()._vendor_auth_strikes, {})

    async def test_one_refused_model_is_held_and_the_others_keep_working(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max")}
        await self.ask(MAX)
        self.assertEqual((await self.ask(MAX))[0], 429)
        self.assertEqual((await self.ask(FLASH))[0], 200)
        # The held model was asked once; the other one was asked.
        self.assertEqual([m for _k, m in self.up.seen()], ["qwen4-max", "qwen3.8-flash"])
        offered = await self.offered()
        self.assertFalse([i for i in offered if i.startswith(MAX)], offered)
        self.assertTrue([i for i in offered if i.startswith(FLASH)], offered)

    async def test_it_comes_back_by_itself_after_a_renewal(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max")}
        await self.ask(MAX)
        self.up.outside = set()
        self.wall.now += PLAN_RECHECK_S - 1
        self.assertEqual((await self.ask(MAX))[0], 429)
        self.wall.now += 2
        self.assertEqual((await self.ask(MAX))[0], 200)
        self.assertEqual((await self.get("/health"))["plan_holds"], [])

    async def test_two_refused_models_are_named_on_the_usage_card(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max"), ("zai_a", "qwen3.8-flash")}
        await self.ask(MAX)
        _s, body, _h = await self.ask(FLASH)
        self.assertIn("does not include 'qwen3.8-flash'", body["error"]["message"])
        row = next(v for v in (await self.get("/usage/windows"))["vendors"] if v["id"] == "qwen")
        self.assertEqual(row["state"], "plan_ended")
        self.assertIn("has ended or does not include qwen3.8-flash, qwen4-max", row["problem"])

    async def test_a_model_nobody_refused_is_asked_even_then(self) -> None:
        """Two models outside the plan must not take a working one away."""
        self.up.outside = {("zai_a", "qwen4-max"), ("zai_a", "qwen3.8-flash")}
        await self.ask(MAX)
        await self.ask(FLASH)
        # Not hidden, not refused at a launch, not answered locally.
        offered = await self.offered()
        self.assertTrue(offered)
        self.assertFalse([i for i in offered if i.startswith((MAX, FLASH))], offered)
        answer = await self.get(f"/vendor-keys?model={GLM}")
        self.assertIs(answer["usable"], True)
        self.assertIsNone(decide("qwen-implementer", GLM, {"ok": True, "payload": answer}))
        self.assertEqual((await self.ask(GLM))[0], 200)
        # Its answer proves the plan is alive: the vendor is offered again.
        self.assertTrue(await self.offered())

    async def test_a_launch_on_a_refused_model_is_refused_with_the_reason(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max")}
        self.assertIs((await self.get(f"/vendor-keys?model={MAX}"))["usable"], True)
        await self.ask(MAX)
        answer = await self.get(f"/vendor-keys?model={MAX}")
        self.assertEqual((answer["state"], answer["usable"]), ("not_in_plan", False))
        reason = decide("qwen-implementer", MAX, {"ok": True, "payload": answer}) or ""
        self.assertIn("plan has ended or does not include", reason)
        self.assertNotIn("cannot resolve a key", reason)

    async def test_a_token_count_refusal_is_not_evidence_about_the_model(self) -> None:
        async def count(request: web.Request) -> web.StreamResponse:
            return web.json_response(UNPURCHASED, status=403)

        self.up._messages = count  # type: ignore[method-assign]
        status, body, _h = await self.ask(MAX, "/v1/messages/count_tokens")
        gw = self.gateway()
        self.assertEqual(gw._vendor_auth_strikes, {})
        self.assertIsNone(gw.plan_holds.held("qwen", "zai_a", "qwen4-max"))
        if status != 200:
            self.assertIn("plan", body["error"]["message"])

    async def test_an_ordinary_403_still_strikes_and_is_relayed(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max")}
        self.up.body = {"error": {"code": "InvalidApiKey", "message": "Invalid API-key"}}
        status, body, _h = await self.ask(MAX)
        self.assertEqual((status, body), (403, self.up.body))
        self.assertEqual(self.gateway()._vendor_auth_strikes, {"qwen": 1})


class PlanFallbackTests(PlanBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.client = await self.client_for((("zai_a", "zai_b"), True))

    async def test_the_next_key_serves_only_the_model_the_first_lacks(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max")}
        for model in (MAX, MAX, FLASH):
            self.assertEqual((await self.ask(model))[0], 200)
        self.assertEqual(self.up.seen(), [
            ("zai_a", "qwen4-max"), ("zai_b", "qwen4-max"),  # refused, then the next key
            ("zai_b", "qwen4-max"),                          # held on a: straight to b
            ("zai_a", "qwen3.8-flash"),                      # a still serves the rest
        ])
        self.assertTrue([i for i in await self.offered() if i.startswith(MAX)])

    async def test_a_key_that_lacks_two_models_still_serves_the_others(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max"), ("zai_a", "qwen3.8-flash")}
        for model in (MAX, FLASH, GLM):
            self.assertEqual((await self.ask(model))[0], 200)
        self.assertEqual(self.up.seen()[-1], ("zai_a", "glm-5.3"))

    async def test_no_key_left_tells_the_user(self) -> None:
        self.up.outside = {("zai_a", "qwen4-max"), ("zai_b", "qwen4-max")}
        for _ in range(2):
            status, body, _h = await self.ask(MAX)
            self.assertEqual(status, 429)
            self.assertIn("plan has ended", body["error"]["message"])
        self.assertEqual(len(self.up.seen()), 2)


class PlanLadderTests(LadderTestBase):
    async def test_the_ladder_passes_a_rung_outside_the_plan(self) -> None:
        """Haiku slot -> z.ai -> QwenCloud: a held rung goes on to the next."""
        self.refuse(self.anthropic_up, EXHAUSTED)
        self.vendor_up.messages_status = 403
        self.vendor_up.messages_body = UNPURCHASED
        zai = dataclasses.replace(self.vendor, plan_refusal_markers=("AccessDenied.Unpurchased",))
        self.client = await self.make_client(vendors={"zai": zai, "qwen": self.qwen})
        self.qwen_up.messages_body = _success("qwen3.8-flash")
        for _ in range(2):
            resp = await self.client.post(
                "/v1/messages", json=self.ask(HAIKU), headers=self.chat(),
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual((await resp.json())["model"], "qwen3.8-flash")
        self.assertEqual(len(self.vendor_up.message_requests), 1)  # not asked twice


class PlanEvidenceTests(unittest.TestCase):
    def test_only_the_captured_vendor_shape_is_a_plan_refusal(self) -> None:
        raw = json.dumps(UNPURCHASED).encode()
        self.assertTrue(is_plan_refusal(VENDORS["qwen"], raw))
        self.assertTrue(is_plan_refusal(VENDORS["qwen"], b"event:error\ndata:accessdenied.unpurchased"))
        self.assertFalse(is_plan_refusal(VENDORS["qwen"], b'{"error":{"code":"access_denied"}}'))
        for vendor_id in ("zai", "kimi"):  # no proven shape in this repo
            self.assertFalse(is_plan_refusal(VENDORS[vendor_id], raw))

    def test_a_model_served_in_between_voids_the_evidence(self) -> None:
        holds = PlanHolds(clock=lambda: 1000.0)
        holds.note_refused("v", "k", "a")
        holds.note_served("v", "k", "working")
        holds.note_refused("v", "k", "b")
        self.assertIsNone(holds.plan_ended("v", "k"))
        holds.note_refused("v", "k", "c")
        self.assertIsNotNone(holds.plan_ended("v", "k"))
        self.assertIsNotNone(holds.held("v", "k", "a"))  # still held, itself
        self.assertIsNone(holds.held("v", "other", "a"))

    def test_the_same_model_twice_is_one_model(self) -> None:
        holds = PlanHolds(clock=lambda: 1000.0)
        holds.note_refused("v", "k", "a")
        holds.note_refused("v", "k", "A")
        self.assertIsNone(holds.plan_ended("v", "k"))


if __name__ == "__main__":
    unittest.main()
