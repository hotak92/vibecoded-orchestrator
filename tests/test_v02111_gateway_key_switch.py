# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 stage 1 — the live key switch, end to end through the gateway.

A stub upstream records the Authorization header of every request; the
resolver reads a real ``vendor-keys.json`` through
:class:`model_router.vendor_keys.VendorKeysLoader` (the daemon's wiring) with
a fake secret getter. Pins: a vendor with no entry sends the same key and
writes the same access line as a gateway without the feature; a changed file
moves the NEXT request to the new name, and back, without a restart.
"""

from __future__ import annotations

import logging
import re

from aiohttp.test_utils import TestClient, TestServer

from model_router.auth import OAuthReader
from model_router.secrets import VendorKeyResolver
from model_router.server import create_app
from model_router.vendor_keys import VendorKeysLoader
from tests.test_model_router_server import HOST_TOKEN, GatewayTestBase
from vco_lib import gateway_vendor_keys as vk

#: Synthetic values; the test maps each upstream header back to its NAME.
VALUES = {
    "zai_primary": "wp9-synthetic-zai-primary-0000",
    "zai_second": "wp9-synthetic-zai-second-0000",
}


class KeySwitchTests(GatewayTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The declared primary resolves to the first synthetic value.
        self.store = {self.vendor.secret_keys[0]: VALUES["zai_primary"],
                      "zai_second": VALUES["zai_second"]}
        self.path = self.root / "vct" / "model-gateway" / "vendor-keys.json"

    async def client_with(self, *, planned: bool) -> TestClient:
        loader = VendorKeysLoader(self.path)
        resolver = VendorKeyResolver(
            getter=lambda key, project=None: self.store[key],
            key_plan=loader.plan if planned else None,
        )
        app = create_app(
            self.config,
            vendors={self.vendor.vendor_id: self.vendor},
            anthropic=self.anthropic,
            oauth_reader=OAuthReader(self.credentials),
            key_resolver=resolver,
            token_permissions="owner_only",
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def ask(self, client: TestClient) -> tuple[str, list[str]]:
        body = {"model": "claude-gw/glm-5.3", "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}]}
        with self.assertLogs("model_router.server", level=logging.INFO) as cap:
            resp = await client.post("/v1/messages", json=body,
                                     headers={"Authorization": f"Bearer {HOST_TOKEN}"})
            await resp.read()
        self.assertEqual(resp.status, 200)
        auth = self.vendor_up.message_requests[-1]["headers"].get("Authorization", "")
        name = next((n for n, v in VALUES.items() if auth == f"Bearer {v}"), "?")
        access = [line for line in cap.output if "status=" in line and "route=" in line]
        return name, access

    def set_entry(self, keys: list[str], fallback: bool = False) -> None:
        doc = vk.set_vendor(vk.Document(), self.vendor.vendor_id, keys, fallback=fallback)
        vk.export(doc, self.path)

    async def test_no_entry_sends_the_same_key_and_writes_the_same_line(self) -> None:
        """The leave-alone pin: no file, and a file without this vendor."""

        def shape(lines: list[str]) -> list[str]:
            # Timings and ids vary per request; the FIELDS and words must not.
            return [re.sub(r"\d+(\.\d+)?", "N", line) for line in lines]

        plain = await self.client_with(planned=False)
        name0, access0 = await self.ask(plain)
        planned = await self.client_with(planned=True)
        self.assertFalse(self.path.exists())
        name1, access1 = await self.ask(planned)
        vk.export(vk.set_vendor(vk.Document(), "deepseek", ["zai_second"], fallback=False),
                  self.path)
        name2, access2 = await self.ask(planned)
        self.assertEqual(name0, "zai_primary")
        self.assertEqual({name0, name1, name2}, {"zai_primary"})
        self.assertEqual(shape(access0), shape(access1))
        self.assertEqual(shape(access0), shape(access2))

    async def test_the_next_request_uses_the_new_name_and_a_revert_too(self) -> None:
        client = await self.client_with(planned=True)
        self.assertEqual((await self.ask(client))[0], "zai_primary")
        self.assertEqual((await self.ask(client))[0], "zai_primary")  # cached
        self.set_entry(["zai_second"])
        self.assertEqual((await self.ask(client))[0], "zai_second")
        self.set_entry([self.vendor.secret_keys[0], "zai_second"], fallback=True)
        self.assertEqual((await self.ask(client))[0], "zai_primary")
        self.path.unlink()  # clear: back to the declared names
        self.assertEqual((await self.ask(client))[0], "zai_primary")
        for line in self.vendor_up.message_requests:
            self.assertNotIn("wp9-synthetic", str(line.get("body", "")))
