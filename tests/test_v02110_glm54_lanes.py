# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110: the GLM implementer, reviewer and planner lanes move to GLM-5.4.

* ``glm-5.4`` is a VERIFIED z.ai id: listed live on the endpoint, and a
  request through the gateway answered HTTP 200 with ``model=glm-5.4``
  echoed (2026-11-27) — it answers as itself, so the z.ai row's truth filter
  must let it through.
* ``glm-5.3`` stays verified and routable by name (the reference model, and
  the id the qwen route also serves). Both parse to the family ``glm``, so
  the default latest-only filter publishes glm-5.4 and reports glm-5.3
  hidden; the ``all`` filter publishes both.
* The seed row carries the vendor-stated 1M / 128K, and ``text_only`` is
  FALSE: unlike glm-5.3, GLM-5.4 takes image input (vendor model page).
* The three GLM lanes (implementer, reviewer, planner) pin
  ``claude-gw/glm-5.4[1m]``; the flash research lane stays on
  ``glm-5.3-flash`` (no glm-5.4-flash exists on the endpoint).

The expected values are WRITTEN OUT, never derived from the shipped rows.
"""

from __future__ import annotations

import asyncio
import json
import re
import unittest
from pathlib import Path

from tests.common.hosts import in_domain, url_host

from model_router import catalog as cat
from model_router import routing
from model_router.context_table import load_seed
from model_router.routing import ONE_M_SUFFIX, Route
from model_router.vendors import ANTHROPIC_FAMILY, VENDORS, Vendor

REPO = Path(__file__).resolve().parents[1]
AGENTS = REPO / "templates" / "agents" / "module-gateway"
Z = "claude-gw/"
PIN = re.compile(r"^model:\s*(\S+)\s*$", re.MULTILINE)


def _pin(name: str) -> str:
    match = PIN.search((AGENTS / name).read_text(encoding="utf-8"))
    assert match is not None, f"no model pin in {name}"
    return match.group(1)


def _union(vendor: Vendor, payload: dict, catalog_filter: str) -> cat.CatalogUnion:
    async def fetch(url, headers):
        if in_domain(url_host(url), "anthropic.com"):
            return {"data": []}
        return payload

    async def vendor_key(_vendor):
        return "key"

    service = cat.CatalogService(
        vendors={vendor.vendor_id: vendor},
        anthropic=ANTHROPIC_FAMILY,
        fetch_json=fetch,
        oauth_token=lambda: "tok",
        vendor_key=vendor_key,
        live_ttl_s=3600,
        static_ttl_s=60,
        clock=lambda: 100.0,
    )
    return asyncio.run(service.union(table=load_seed(), catalog_filter=catalog_filter))


#: A live z.ai list carrying the new model beside the two it already served.
ZAI_LIVE_WITH_54 = {"data": [
    {"id": "glm-5.4"}, {"id": "glm-5.3"}, {"id": "glm-5.3-flash"}, {"id": "glm-5.1"},
]}


class ShippedGlmLanePinTests(unittest.TestCase):
    def test_the_three_glm_lanes_pin_glm_5_4(self) -> None:
        for name in ("glm-implementer.md",
                     "glm-reviewer.md", "glm-planner.md"):
            with self.subTest(agent=name):
                self.assertEqual(_pin(name), f"{Z}glm-5.4{ONE_M_SUFFIX}")

    def test_the_flash_lanes_stay_on_glm_5_3_flash(self) -> None:
        flash = sorted(AGENTS.glob("glm-flash-*.md"))
        self.assertTrue(flash)
        for path in flash:
            with self.subTest(agent=path.name):
                self.assertEqual(_pin(path.name), f"{Z}glm-5.3-flash{ONE_M_SUFFIX}")

    def test_the_pin_validates_and_routes_to_zai(self) -> None:
        want = f"{Z}glm-5.4{ONE_M_SUFFIX}"
        ok, _, _ = routing.validate_model_id(want)
        self.assertTrue(ok)
        decision = routing.route(want)
        assert isinstance(decision, Route)
        self.assertEqual(decision.forward_model, "glm-5.4")
        self.assertEqual(decision.vendor.vendor_id, "zai")


class Glm54CatalogTests(unittest.TestCase):
    def test_it_is_a_verified_zai_id_and_glm_5_3_stays_verified(self) -> None:
        verified = VENDORS["zai"].verified_ids
        self.assertIn("glm-5.4", verified)
        self.assertIn("glm-5.3", verified)
        self.assertNotIn("glm-5.4", VENDORS["zai"].retired_ids)

    def test_latest_publishes_glm_5_4_and_reports_glm_5_3_hidden(self) -> None:
        union = _union(VENDORS["zai"], ZAI_LIVE_WITH_54, cat.CATALOG_FILTER_LATEST)
        published = [e.id for e in union.entries if e.id.startswith(Z)]
        self.assertEqual(
            published,
            [f"{Z}glm-5.4{ONE_M_SUFFIX}", f"{Z}glm-5.3-flash{ONE_M_SUFFIX}"],
        )
        self.assertIn(f"{Z}glm-5.3{ONE_M_SUFFIX}", union.hidden)

    def test_all_publishes_both_generations(self) -> None:
        union = _union(VENDORS["zai"], ZAI_LIVE_WITH_54, cat.CATALOG_FILTER_ALL)
        published = {e.id for e in union.entries if e.id.startswith(Z)}
        self.assertEqual(
            published,
            {f"{Z}glm-5.4{ONE_M_SUFFIX}", f"{Z}glm-5.3{ONE_M_SUFFIX}",
             f"{Z}glm-5.3-flash{ONE_M_SUFFIX}"},
        )

    def test_glm_5_3_stays_routable_by_name(self) -> None:
        decision = routing.route(f"{Z}glm-5.3{ONE_M_SUFFIX}")
        assert isinstance(decision, Route)
        self.assertEqual(decision.forward_model, "glm-5.3")

    def test_the_static_fallback_lists_it(self) -> None:
        static = json.loads(
            (REPO / "claude_mcp_servers" / "model_router" / "static_catalog.json")
            .read_text(encoding="utf-8"),
        )
        ids = [m["id"] for m in static["families"]["zai"]["models"]]
        self.assertIn("glm-5.4", ids)
        self.assertIn("glm-5.3", ids)


class Glm54SeedRowTests(unittest.TestCase):
    def test_the_seed_row_carries_the_vendor_figures(self) -> None:
        row = load_seed().lookup("glm-5.4", "zai")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.vendor, "zai")
        self.assertEqual(row.context_window, 1_000_000)
        self.assertEqual(row.max_output, 128_000)
        self.assertTrue(row.window_1m)
        self.assertEqual(row.source, "https://docs.z.ai/guides/llm/glm-5.4")

    def test_it_takes_images_unlike_glm_5_3(self) -> None:
        seed = load_seed()
        row = seed.lookup("glm-5.4", "zai")
        assert row is not None
        self.assertFalse(row.text_only)
        old = seed.lookup("glm-5.3", "zai")
        assert old is not None
        self.assertTrue(old.text_only)


if __name__ == "__main__":
    unittest.main()
