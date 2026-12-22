# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.106: the QwenCloud and z.ai picker rows, fed their LIVE lists.

The QwenCloud picker rules and the dated DeepSeek checkpoints meet here.

* **DeepSeek flash moves to the dated build** ``deepseek-v4.1-flash-1214``
  (2026-12-14 checkpoint of the same Flash line). The undated id and legacy
  1017 are curated-hidden but stay routable by name; only 1214 publishes.
  Coordinator live probe 2026-12-19 (fixture
  ``medium-qwen-deepseek-1214-2026-12-19.body``): ``model`` echoed exactly,
  ``stop_reason=end_turn``, ``thinking`` + ``text`` blocks, text ``OK``, and
  the same usage shape as 1017.
* **Picker filters are RULES, not literal ids.** The live list of
  2026-11-10 (``qwen-models-live-2026-11-10.json``) carries a non-chat image
  model (``qwen-image-3.0-pro``) and a video model (``wan3.0-video``) that the
  old prefix list did not name, and two dated builds
  (``deepseek-v4-pro-0813``, ``deepseek-v4-flash-0731``) besides the pinned
  one. A dated build (``-MMDD`` / ``-YYYYMMDD`` tail) never reaches the
  picker unless the row explicitly offers it (owner ruling 2026-09-22; the
  offered DeepSeek builds are current 1214 and hidden legacy 1017); a
  non-chat modality (image / video / audio / asr / tts) never does.
* **z.ai's FlashX ids are not on the Coding Plan** (z.ai docs
  https://docs.z.ai/guides/vlm/glm-5.3-flash: "GLM-5.3-FlashX is not yet
  available on the plan"): never published, never forwarded.

The expected lists are WRITTEN OUT, never derived from the shipped rows —
deriving them would compare the row against itself.
"""
from __future__ import annotations

import asyncio
import json
import re
import unittest
from pathlib import Path

from tests.common.hosts import in_domain, url_host

from model_router import catalog as cat
from model_router import effort as E
from model_router import routing
from model_router.context_table import load_seed
from model_router.model_family import parse_model_id
from model_router.routing import ONE_M_SUFFIX, Route, RouteError
from model_router.vendors import ANTHROPIC_FAMILY, VENDORS, Vendor

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "model_router"
QWEN_LIVE = json.loads(
    (FIXTURES / "qwen-models-live-2026-11-10.json").read_text(encoding="utf-8"),
)
# Extend a copy of the historical list, not the fixture: 1214's availability
# comes from the coordinator's live Messages probe on 2026-12-19, not a claim
# that the November /v1/models response already carried it.
QWEN_LIVE["data"].append({"id": "deepseek-v4.1-flash-1214"})
# The live list also carries two unversioned non-chat ids since (owner report
# 2026-12-22): dropped by the row's catalog_require_version rule.
QWEN_LIVE["data"].extend([{"id": "decision-model"}, {"id": "happywan"}])
ZAI_LIVE = json.loads(
    (FIXTURES / "zai-models-live-2026-11-10.json").read_text(encoding="utf-8"),
)

Q = "claude-gw/qwen/"
Z = "claude-gw/"

#: Never published AND never reported hidden: non-chat modalities, the router
#: alias, dated builds the row does not offer, and the retired glm-5.2.
QWEN_NEVER_LISTED = (
    "auto", "decision-model", "happywan", "wan2.7-image", "wan2.7-image-pro", "wan3.0-video",
    "qwen-image-3.0-pro", "qwen-audio-3.0-tts-plus",
    "qwen-audio-3.0-realtime-plus", "qwen-audio-3.0-asr-flash",
    "deepseek-v4-flash-0731", "deepseek-v4-pro-0813",
    "glm-5.2",
)

#: Curated-hidden: reported in ``hidden``, routable by name.
QWEN_CURATED_HIDDEN = (
    f"{Q}glm-5.3{ONE_M_SUFFIX}",   # by prefix (glm), owner 2026-12-22
    f"{Q}qwen3.7-plus{ONE_M_SUFFIX}",
    f"{Q}deepseek-v4-pro{ONE_M_SUFFIX}",
    f"{Q}deepseek-v4.1-flash{ONE_M_SUFFIX}",
    f"{Q}deepseek-v4.1-flash-1017{ONE_M_SUFFIX}",
)

QWEN_PUBLISHED_ALL = (
    f"{Q}qwen3.7-max{ONE_M_SUFFIX}",
    f"{Q}qwen3.6-flash{ONE_M_SUFFIX}",
    f"{Q}qwen3.8-max{ONE_M_SUFFIX}",
    f"{Q}qwen3.8-flash{ONE_M_SUFFIX}",
    f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}",
)

QWEN_PUBLISHED_LATEST = (
    f"{Q}qwen3.8-max{ONE_M_SUFFIX}",
    f"{Q}qwen3.8-flash{ONE_M_SUFFIX}",
    f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}",
)

ZAI_PUBLISHED = (f"{Z}glm-5.3{ONE_M_SUFFIX}", f"{Z}glm-5.3-flash{ONE_M_SUFFIX}")
#: Withheld by the z.ai row's truth filter (listed ids that reroute
#: server-side): reported hidden, bare spelling.
ZAI_WITHHELD = tuple(
    f"{Z}{m}" for m in (
        "glm-4.5", "glm-4.5-air", "glm-4.6", "glm-4.7",
        "glm-5", "glm-5-turbo", "glm-5.1",
    )
)
ZAI_NOT_PROVIDED = ("glm-5.2", "glm-5.3-flashx", "glm-5.3-flashx-legal")


def _service(vendor: Vendor, payload: dict) -> cat.CatalogService:
    async def fetch(url, headers):
        if in_domain(url_host(url), "anthropic.com"):
            return {"data": []}
        return payload

    async def vendor_key(_vendor):
        return "key"

    return cat.CatalogService(
        vendors={vendor.vendor_id: vendor},
        anthropic=ANTHROPIC_FAMILY,
        fetch_json=fetch,
        oauth_token=lambda: "tok",
        vendor_key=vendor_key,
        live_ttl_s=3600,
        static_ttl_s=60,
        clock=lambda: 100.0,
    )


def _union(vendor: Vendor, payload: dict, catalog_filter: str) -> cat.CatalogUnion:
    return asyncio.run(
        _service(vendor, payload).union(
            table=load_seed(), catalog_filter=catalog_filter,
        ),
    )


def _spellings(model_id: str, namespace: str) -> tuple[str, ...]:
    return (
        model_id, f"{namespace}{model_id}", f"{namespace}{model_id}{ONE_M_SUFFIX}",
    )


class QwenLiveListTests(unittest.TestCase):
    """The 2026-11-10 live list plus current 1214, through the real path."""

    def _check(self, catalog_filter: str, published: tuple[str, ...],
               extra_hidden: tuple[str, ...]) -> None:
        union = _union(VENDORS["qwen"], QWEN_LIVE, catalog_filter)
        self.assertEqual(union.sources["qwen"], cat.SOURCE_LIVE)
        self.assertEqual(
            sorted(e.id for e in union.entries if e.id.startswith(Q)),
            sorted(published),
        )
        self.assertEqual(
            sorted(h for h in union.hidden if h.startswith(Q)),
            sorted(QWEN_CURATED_HIDDEN + extra_hidden),
        )
        listed = {e.id for e in union.entries} | set(union.hidden)
        for model_id in QWEN_NEVER_LISTED:
            for spelling in _spellings(model_id, Q):
                self.assertNotIn(spelling, listed)

    def test_all_filter_publishes_exactly_the_chat_rows(self) -> None:
        self._check(cat.CATALOG_FILTER_ALL, QWEN_PUBLISHED_ALL, ())

    def test_latest_filter_publishes_the_newest_of_each_family(self) -> None:
        self._check(
            cat.CATALOG_FILTER_LATEST, QWEN_PUBLISHED_LATEST,
            (f"{Q}qwen3.7-max{ONE_M_SUFFIX}", f"{Q}qwen3.6-flash{ONE_M_SUFFIX}"),
        )

    def test_latest_filter_publishes_1214_over_legacy_1017(self) -> None:
        """The four-digit tails are versions: (4, 1, 1214) is newer than
        (4, 1, 1017). The older checkpoint stays routable for rollback but
        is curated out of the picker, like the undated id before it."""
        payload = QWEN_LIVE
        union = _union(VENDORS["qwen"], payload, cat.CATALOG_FILTER_LATEST)
        published = {e.id for e in union.entries}
        current = f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}"
        legacy = f"{Q}deepseek-v4.1-flash-1017{ONE_M_SUFFIX}"
        self.assertGreater(
            parse_model_id(current).version,
            parse_model_id(legacy).version,
        )
        self.assertIn(current, published)
        self.assertNotIn(legacy, published)
        self.assertIn(legacy, union.hidden)
        decision = routing.route(legacy)
        self.assertIsInstance(decision, Route)
        assert isinstance(decision, Route)
        self.assertEqual(decision.forward_model, "deepseek-v4.1-flash-1017")

    def test_the_keyless_fallback_publishes_the_same_flash(self) -> None:
        """No key: declared 1214 publishes; undated and 1017 stay hidden."""
        async def no_key(_vendor):
            return None

        service = _service(VENDORS["qwen"], QWEN_LIVE)
        service._vendor_key = no_key  # noqa: SLF001 - the injected seam
        union = asyncio.run(
            service.union(table=load_seed(), catalog_filter=cat.CATALOG_FILTER_ALL),
        )
        ids = {e.id for e in union.entries}
        self.assertIn(f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}", ids)
        self.assertNotIn(f"{Q}deepseek-v4.1-flash{ONE_M_SUFFIX}", ids)
        self.assertIn(f"{Q}deepseek-v4.1-flash{ONE_M_SUFFIX}", union.hidden)
        self.assertNotIn(f"{Q}deepseek-v4.1-flash-1017{ONE_M_SUFFIX}", ids)
        self.assertIn(f"{Q}deepseek-v4.1-flash-1017{ONE_M_SUFFIX}", union.hidden)


class QwenPickerCleanupTests(unittest.TestCase):
    """Owner 2026-12-22: no GLM on the QwenCloud picker, no unversioned
    non-chat ids, and one qwen max generation at a time. Older ids stay
    routable by name; only the picker changes."""

    PAYLOAD = {"data": [{"id": m} for m in (
        "qwen4-max", "qwen3.8-max", "qwen3.7-max", "qwen3.8-flash",
        "qwen3.6-flash", "glm-5.3", "glm-5.5", "deepseek-v4.1-flash-1214",
        "deepseek-v4.1-flash-1017", "decision-model", "happywan",
        "decision-model-pro",
    )]}

    def test_the_latest_picker_for_a_live_list_with_these_ids(self) -> None:
        union = _union(VENDORS["qwen"], self.PAYLOAD, cat.CATALOG_FILTER_LATEST)
        self.assertEqual(
            sorted(e.id for e in union.entries if e.id.startswith(Q)),
            sorted([
                f"{Q}qwen4-max{ONE_M_SUFFIX}",
                f"{Q}qwen3.8-flash{ONE_M_SUFFIX}",
                f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}",
            ]),
        )
        hidden = set(union.hidden)
        for model_id in ("qwen3.8-max", "qwen3.7-max", "qwen3.6-flash", "glm-5.3",
                         "deepseek-v4.1-flash-1017"):
            self.assertIn(f"{Q}{model_id}{ONE_M_SUFFIX}", hidden, model_id)
        # An undeclared future GLM is hidden by the same prefix rule.
        self.assertTrue(any(h.startswith(f"{Q}glm-5.5") for h in hidden))
        listed = {e.id for e in union.entries} | hidden
        for model_id in ("decision-model", "happywan", "decision-model-pro"):
            for spelling in _spellings(model_id, Q):
                self.assertNotIn(spelling, listed, "excluded, not hidden")

    def test_the_glm_ids_are_hidden_under_the_all_filter_too(self) -> None:
        union = _union(VENDORS["qwen"], self.PAYLOAD, cat.CATALOG_FILTER_ALL)
        published = {e.id for e in union.entries}
        self.assertFalse(any(i.startswith(f"{Q}glm") for i in published))
        self.assertIn(f"{Q}qwen3.8-max{ONE_M_SUFFIX}", published)

    def test_hidden_ids_stay_routable_by_name(self) -> None:
        for model_id in ("glm-5.3", "qwen3.8-max"):
            decision = routing.route(f"{Q}{model_id}{ONE_M_SUFFIX}")
            self.assertIsInstance(decision, Route, model_id)
            assert isinstance(decision, Route)
            self.assertEqual(decision.forward_model, model_id)

    def test_a_qwen_generation_supersedes_the_previous_one(self) -> None:
        q4, q38 = parse_model_id("qwen4-max"), parse_model_id("qwen3.8-max")
        self.assertEqual(q4.family, q38.family)
        self.assertGreater(q4.version, q38.version)
        # Other families keep their own lines.
        self.assertNotEqual(parse_model_id("qwen3.8-flash").family, q4.family)
        self.assertEqual(parse_model_id("glm-5.3-flash").family, "glm-flash")
        self.assertGreater(parse_model_id("deepseek-v4.1-flash-1214").version,
                           parse_model_id("deepseek-v4.1-flash-1017").version)
        self.assertEqual(parse_model_id("gpt-4o").family, "gpt-4o")

    def test_the_version_rule_is_per_row(self) -> None:
        """An unversioned CHAT id on a row without the flag is untouched."""
        self.assertFalse(GenericRuleTests.ACME.catalog_require_version)
        payload = {"data": [{"id": "acme-chat-2"}, {"id": "acme-coder"}]}
        union = _union(GenericRuleTests.ACME, payload, cat.CATALOG_FILTER_ALL)
        listed = {e.id for e in union.entries} | set(union.hidden)
        self.assertIn("claude-acme/acme-coder", listed)


class GenericRuleTests(unittest.TestCase):
    """The two rules on a vendor row the shipped data never names."""

    ACME = Vendor(
        vendor_id="acme", display_suffix=" · Acme", namespace="claude-acme/",
        upstream="https://api.acme.example", secret_keys=("acme_key",),
        bare_id_prefixes=("acme",),
        catalog_url="https://lists.acme.example/v1/models",
        static_ids=("acme-chat-2", "acme-chat-2-0915"),
    )

    def test_dated_and_non_chat_ids_are_dropped_by_rule(self) -> None:
        payload = {"data": [{"id": m} for m in (
            "acme-chat-2",
            "acme-chat-2-0915",        # dated, but offered by the row: kept
            "acme-chat-2-1101",        # dated MMDD, not offered: dropped
            "acme-chat-1-20251231",    # dated YYYYMMDD, not offered: dropped
            "acme-chat-3-1399",        # not a valid MMDD: a version, kept
            "acme-image-2",            # image modality: dropped
            "acme-video-1.5",          # video modality: dropped
            "acme-voice-tts-1",        # tts modality: dropped
            "acme-asr-flash",          # asr modality: dropped
            "acme-audio-2",            # audio modality: dropped
        )]}
        union = _union(self.ACME, payload, cat.CATALOG_FILTER_ALL)
        listed = {e.id for e in union.entries} | set(union.hidden)
        self.assertEqual(
            sorted(i for i in listed if i.startswith("claude-acme/")),
            sorted([
                "claude-acme/acme-chat-2", "claude-acme/acme-chat-2-0915",
                "claude-acme/acme-chat-3-1399",
            ]),
        )


class ZaiLiveListTests(unittest.TestCase):
    """z.ai's live list (2026-11-10): what the picker shows, and FlashX."""

    def test_publishes_exactly_the_two_verified_ids(self) -> None:
        for catalog_filter in (cat.CATALOG_FILTER_ALL, cat.CATALOG_FILTER_LATEST):
            with self.subTest(catalog_filter=catalog_filter):
                union = _union(VENDORS["zai"], ZAI_LIVE, catalog_filter)
                self.assertEqual(union.sources["zai"], cat.SOURCE_LIVE)
                self.assertEqual(
                    sorted(e.id for e in union.entries if e.id.startswith(Z)),
                    sorted(ZAI_PUBLISHED),
                )
                self.assertEqual(
                    sorted(h for h in union.hidden if h.startswith(Z)),
                    sorted(ZAI_WITHHELD),
                )
                listed = {e.id for e in union.entries} | set(union.hidden)
                for model_id in ZAI_NOT_PROVIDED:
                    for spelling in _spellings(model_id, Z):
                        self.assertNotIn(spelling, listed)

    def test_flashx_ids_are_refused_by_name_on_every_spelling(self) -> None:
        for model_id in (
            "claude-gw/glm-5.3-flashx", "claude-gw/glm-5.3-flashx[1m]",
            "glm-5.3-flashx", "claude-gw/glm-5.3-flashx-legal",
            "glm-5.3-flashx-legal", "claude-gw/qwen/glm-5.3-flashx",
        ):
            with self.subTest(model_id=model_id):
                decision = routing.route(model_id)
                self.assertIsInstance(decision, RouteError)
                assert isinstance(decision, RouteError)
                self.assertEqual(decision.reason, "unknown_model")
                if not model_id.startswith(Q):
                    self.assertIn(
                        "claude-gw/glm-5.3-flash",
                        [routing.strip_1m(s) for s in decision.suggestions],
                        "the refusal points at the plan's flash",
                    )
        # The plan's flash still routes.
        self.assertNotIsInstance(routing.route("claude-gw/glm-5.3-flash"), RouteError)


class DeepSeekFlashRoutingTests(unittest.TestCase):
    def test_the_dated_build_routes_as_itself(self) -> None:
        decision = routing.route(f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}")
        assert isinstance(decision, Route), decision
        self.assertEqual(decision.forward_model, "deepseek-v4.1-flash-1214")
        valid, reason, _ = routing.validate_model_id(
            f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}",
        )
        self.assertTrue(valid, reason)

    def test_the_undated_id_stays_answerable_by_name(self) -> None:
        decision = routing.route(f"{Q}deepseek-v4.1-flash{ONE_M_SUFFIX}")
        assert isinstance(decision, Route), decision
        self.assertEqual(decision.forward_model, "deepseek-v4.1-flash")

    def test_effort_policy_covers_the_dated_build(self) -> None:
        dated = E.EFFORT_POLICIES[("qwen", "deepseek-v4.1-flash-1214")]
        self.assertEqual(dated.translate, {})
        self.assertEqual(
            dated.collapses, {"low": "high", "medium": "high", "xhigh": "max"},
        )
        self.assertIn("medium", dated.accepted)

    def test_live_probe_fixture_echoes_the_dated_id(self) -> None:
        # Source: coordinator live check through the running gateway,
        # 2026-12-19. Only the fields reported by that probe are transcribed.
        body = json.loads(
            (FIXTURES / "medium-qwen-deepseek-1214-2026-12-19.body").read_text(
                encoding="utf-8",
            ),
        )
        self.assertEqual(body["type"], "message")
        self.assertEqual(body["model"], "deepseek-v4.1-flash-1214")
        self.assertEqual(body["stop_reason"], "end_turn")
        self.assertEqual(
            [b["type"] for b in body["content"]], ["thinking", "text"],
        )
        self.assertEqual(body["content"][1]["text"], "OK")
        self.assertEqual(
            body["usage"],
            {
                "input_tokens": 35,
                "output_tokens": 16,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
        )

    def test_legacy_1017_keeps_its_route_policy_and_live_fixture(self) -> None:
        decision = routing.route(f"{Q}deepseek-v4.1-flash-1017{ONE_M_SUFFIX}")
        assert isinstance(decision, Route), decision
        self.assertEqual(decision.forward_model, "deepseek-v4.1-flash-1017")
        policy = E.EFFORT_POLICIES[("qwen", "deepseek-v4.1-flash-1017")]
        self.assertEqual(policy.collapses["medium"], "high")
        body = json.loads(
            (FIXTURES / "medium-qwen-deepseek-1017.body").read_text(encoding="utf-8"),
        )
        self.assertEqual(body["model"], "deepseek-v4.1-flash-1017")
        self.assertEqual(
            [b["type"] for b in body["content"]], ["thinking", "text"],
        )

    def test_seed_cites_1m_text_and_image_rows_for_current_and_legacy(self) -> None:
        for model_id in ("deepseek-v4.1-flash-1214", "deepseek-v4.1-flash-1017"):
            with self.subTest(model_id=model_id):
                row = load_seed().lookup(model_id, "qwen")
                self.assertIsNotNone(row)
                assert row is not None
                self.assertEqual(row.context_window, 1_000_000)
                self.assertEqual(row.max_output, 393_216)
                self.assertTrue(row.window_1m)
                self.assertFalse(row.text_only)


class ShippedAgentPinTests(unittest.TestCase):
    PIN = re.compile(r"^model:\s*(\S+)\s*$", re.MULTILINE)

    def test_every_shipped_deepseek_agent_pins_the_dated_build(self) -> None:
        agents = sorted(
            (REPO / "templates" / "agents" / "module-gateway").glob("deepseek-*.md"),
        )
        self.assertTrue(agents)
        for path in agents:
            with self.subTest(agent=path.name):
                match = self.PIN.search(path.read_text(encoding="utf-8"))
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(
                    match.group(1), f"{Q}deepseek-v4.1-flash-1214{ONE_M_SUFFIX}",
                )


class ShippedQwen4MaxPinTests(unittest.TestCase):
    """v0.2.110: the shipped qwen implementer pins the production Qwen4-Max
    id (v0.2.108 pinned the preview id, which the vendor retired on
    2026-11-25), and that id must resolve everywhere a pin is checked — the
    keyless static fallback, the context seed, and the router's own
    validation (the check ``vco doctor`` runs over agent definitions). The
    flash sweeper stays on qwen3.8-flash."""

    PIN = re.compile(r"^model:\s*(\S+)\s*$", re.MULTILINE)
    WANT = f"{Q}qwen4-max{ONE_M_SUFFIX}"

    def _pin(self, name: str) -> str:
        path = REPO / "templates" / "agents" / "module-gateway" / name
        match = self.PIN.search(path.read_text(encoding="utf-8"))
        assert match is not None, f"no model pin in {name}"
        return match.group(1)

    def test_every_shipped_qwen_implementer_pins_qwen4_max(self) -> None:
        for name in ("qwen-implementer.md",):
            with self.subTest(agent=name):
                self.assertEqual(self._pin(name), self.WANT)

    def test_the_flash_sweeper_stays_on_qwen38_flash(self) -> None:
        self.assertEqual(
            self._pin("qwen-flash-sweeper.md"),
            f"{Q}qwen3.8-flash{ONE_M_SUFFIX}",
        )

    def test_the_pin_resolves_in_the_static_fallback(self) -> None:
        vendor = VENDORS["qwen"]
        self.assertIn("qwen4-max", vendor.static_ids)
        self.assertNotIn("qwen4-max", vendor.catalog_hide_ids)
        self.assertNotIn("qwen4-max", vendor.retired_ids)

    def test_the_pin_resolves_in_the_context_seed(self) -> None:
        row = load_seed().lookup("qwen4-max", "qwen")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.context_window, 983_616)
        self.assertEqual(row.max_output, 262_144)
        self.assertTrue(row.window_1m)
        self.assertFalse(row.text_only)

    def test_the_router_validates_and_routes_the_pinned_id(self) -> None:
        ok, _, _ = routing.validate_model_id(self.WANT)
        self.assertTrue(ok)
        decision = routing.route(self.WANT)
        assert isinstance(decision, Route)
        self.assertEqual(decision.forward_model, "qwen4-max")


class RetiredQwen4PreviewTests(unittest.TestCase):
    """v0.2.110: ``qwen4-max-preview`` is retired (the vendor retired it on
    2026-11-25 and routes the old id to qwen4-max). An agent file or slot
    still naming it is refused by name — never forwarded under a name that
    is no longer the model — with the production id as the suggestion, and
    it keeps no seed row (the glm-5.2 precedent)."""

    PREVIEW = f"{Q}qwen4-max-preview{ONE_M_SUFFIX}"

    def test_the_row_retires_it_and_no_longer_declares_it(self) -> None:
        vendor = VENDORS["qwen"]
        self.assertIn("qwen4-max-preview", vendor.retired_ids)
        self.assertNotIn("qwen4-max-preview", vendor.static_ids)
        self.assertNotIn("qwen4-max-preview", vendor.catalog_hide_ids)

    def test_a_request_for_it_is_refused_with_qwen4_max_suggested(self) -> None:
        decision = routing.route(self.PREVIEW)
        self.assertIsInstance(decision, RouteError)
        assert isinstance(decision, RouteError)
        self.assertEqual(decision.status, 400)
        self.assertEqual(decision.reason, "unknown_model")
        self.assertEqual(decision.suggestions[0], f"{Q}qwen4-max{ONE_M_SUFFIX}")
        self.assertIn("qwen4-max[1m]", decision.message)

    def test_a_config_naming_it_fails_validation_with_the_suggestion(self) -> None:
        ok, _, suggestions = routing.validate_model_id(self.PREVIEW)
        self.assertFalse(ok)
        self.assertIn(f"{Q}qwen4-max{ONE_M_SUFFIX}", suggestions)

    def test_a_live_list_that_still_carries_it_does_not_publish_it(self) -> None:
        catalog = _union(
            VENDORS["qwen"],
            {"data": [{"id": "qwen4-max-preview"}, {"id": "qwen4-max"}]},
            cat.CATALOG_FILTER_ALL,
        )
        listed = {e.id for e in catalog.entries} | set(catalog.hidden)
        self.assertNotIn(self.PREVIEW, listed)
        self.assertNotIn(f"{Q}qwen4-max-preview", listed)
        self.assertIn(f"{Q}qwen4-max{ONE_M_SUFFIX}", {e.id for e in catalog.entries})

    def test_it_keeps_no_seed_row(self) -> None:
        self.assertIsNone(load_seed().lookup("qwen4-max-preview", "qwen"))


if __name__ == "__main__":
    unittest.main()
