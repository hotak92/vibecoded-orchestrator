# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The version-keyed chat-model context table.

Three properties, each with a concrete cost behind it.

**EXACT keys only.** ``lookup("glm-5.1-flash-x")`` must NOT resolve to
``glm-5.1``. Within the shipped vendor, one minor version has a 1M window and
the previous one has 200K, so a partial match would tell the client a model has
five times the context it does. This is the deliberate OPPOSITE of
``weaviate_mcp.chunking._num_ctx_for_model``, which partial-matches on purpose
because Ollama tags vary by quantisation while the architectural limit does
not — two questions with the same words and opposite lookup rules. The pair of
tests documents the asymmetry.

**Every row cites an official source.** A window without a citation is a guess,
and guessing is precisely what a version-keyed table exists to prevent, so an
uncited row is dropped from the advertising decision rather than trusted.

**Degradation is never silent.** Absent export -> seed. Malformed export ->
seed plus a warning naming the path. Unknown schema -> seed plus a different
warning. The source is reported in ``/health`` either way.
"""
from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path

from model_router import context_table as ct

#: The shipped project template whose model-routing note describes this table
#: to the reader of a rendered ``CLAUDE.md``. The prose and the seed must tell
#: the same story — a reader told the Claude rows are absent cannot reconcile
#: that with the first-party rows below.
TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "templates" / "CLAUDE.md.template"

#: The ten subscription-vendor rows the shipped seed must carry (glm-5.4
#: since v0.2.110: the GLM lanes pin it).
EXPECTED_VENDOR_SEED_IDS = {
    "glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.1", "glm-5",
    "glm-5-turbo", "glm-4.7", "glm-4.6", "glm-4.5", "glm-4.5-air",
}

#: The eleven Token-Plan rows (owner order 2026-09-21, expanded 2026-09-22
#: with the live compatible-mode probe's deepseek-v4.1-flash, 2026-11-10
#: with its dated build deepseek-v4.1-flash-1017, 2026-12-19 with 1214,
#: 2026-11-23 with
#: qwen4-max-preview — v0.2.108 — and v0.2.110, where that row became the
#: production qwen4-max after the vendor retired the preview). ``glm-5.3``
#: is NOT duplicated here although that endpoint serves
#: them too: lookup keys are bare ids and vendor-agnostic, and the rows
#: above already carry the verified windows — a second row under another
#: vendor could only disagree with them.
EXPECTED_QWEN_SEED_IDS = {
    "qwen3.8-max", "qwen3.8-flash", "qwen3.7-max", "qwen3.7-plus",
    "qwen3.6-flash", "deepseek-v4-pro", "deepseek-v4-flash-0731",
    "deepseek-v4.1-flash",
    # Dated DeepSeek rows: 1214 is current; legacy 1017 keeps its cited row
    # because the gateway still routes it for rollback.
    "deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1214",
    # v0.2.110: the production Qwen4-Max id, replacing v0.2.108's preview id
    # (vendor-retired 2026-11-25 and refused by name; it keeps no row, like
    # glm-5.2). The vendor's latest-model page states the figures.
    "qwen4-max",
}

#: The one Kimi Code row — K3.1 Pro only (owner ruling 2026-11-10, replacing
#: the 2026-10-07 K3 row): 1048576, from the vendor's models page and the
#: live /v1/models probe of the same day (pinned in
#: ``tests/test_v02102_kimi_vendor.py``).
EXPECTED_KIMI_SEED_IDS = {"k3.1-pro"}

#: The first-party rows, read by TWO consumers.
#: ``vco_lib.vscode_settings.decorate_1m`` reads ``window_1m``, so a
#: slot/default naming a 1M Claude model carries the client's own ``[1m]``
#: hint (a plain id is assumed 200K; field symptom: "0% context remaining"
#: right after compaction). The gateway's ``/v1/models`` reads
#: ``context_window`` — since v0.2.95 a first-party id is published verbatim
#: AND, when its resolved window is 1M, with an ``[1m]`` companion (pinned
#: below). An earlier version of this note said the gateway never read these
#: rows; that was true when it was written and is not true now. The 5.5
#: generation (v0.2.102, owner-confirmed 2026-10-07) carries its 5.0
#: siblings' figures and cites the models-overview index page — no per-model
#: page exists for it, the claude-fable-5-1 convention. ``claude-haiku-5-5``
#: (v0.2.102, 2026-10-08) is the current Haiku: the models-overview page
#: states its 1M window / 128K output directly. Its legacy predecessor
#: ``claude-haiku-4-5-20251001`` (200K) keeps NO row — the older-family rule.
EXPECTED_CLAUDE_SEED_IDS = {
    "claude-fable-5-1", "claude-fable-5", "claude-opus-5", "claude-sonnet-5",
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
}

#: The seed, and nothing else.
EXPECTED_SEED_IDS = (
    EXPECTED_VENDOR_SEED_IDS | EXPECTED_QWEN_SEED_IDS | EXPECTED_CLAUDE_SEED_IDS
    | EXPECTED_KIMI_SEED_IDS
)

#: The vendor page that states each Token-Plan model's OWN window and output
#: budget. The Claude Code integration page states the CLIENT's default (200K)
#: and describes raising it; it is deliberately NOT the citation for a window.
QWEN_PER_MODEL_SOURCE = (
    "https://docs.qwencloud.com/developer-guides/getting-started/"
    "text-generation-models"
)

#: qwen4-max's figures are cited to the vendor's latest-model page (v0.2.110),
#: which states its context, input and output limits.
QWEN4_MAX_SOURCE = (
    "https://docs.qwencloud.com/developer-guides/getting-started/latest-model"
)

DEEPSEEK_1214_SOURCE = (
    "https://www.alibabacloud.com/help/en/model-studio/deepseek-v4-1-flash"
)

#: Exactly the models whose official page states a 1M window.
EXPECTED_1M_IDS = (
    {"glm-5.4", "glm-5.3", "glm-5.3-flash"}
    | EXPECTED_CLAUDE_SEED_IDS
    | EXPECTED_QWEN_SEED_IDS
    | EXPECTED_KIMI_SEED_IDS
)

#: Official documentation prefixes per vendor id. A citation anywhere else
#: is not a vendor page. QwenCloud models may cite either the QwenCloud docs
#: or Alibaba Model Studio's official per-model pages.
#:
#: ``anthropic`` moved to ``platform.claude.com``: the four Claude rows used to
#: cite the bare ``https://docs.anthropic.com`` host (a citation that names no
#: page), and that host now redirects to ``platform.claude.com``. The rows cite
#: the real per-model pages there — ``claude-fable-5``/``claude-opus-5``/
#: ``claude-sonnet-5`` their own ``.../models/<id>/overview`` pages, and
#: ``claude-fable-5-1`` the ``.../about-claude/models/overview`` index page
#: because it has no page of its own (its note says so). This prefix is what
#: keeps a reverted bare-domain citation failing.
OFFICIAL_DOC_PREFIXES = {
    "zai": ("https://docs.z.ai/",),
    "qwen": (
        "https://docs.qwencloud.com/",
        "https://www.alibabacloud.com/help/en/model-studio/",
    ),
    "anthropic": ("https://platform.claude.com/",),
    "kimi": ("https://www.kimi.com/code/docs/",),
}


class SeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.seed = ct.load_seed()

    def test_seed_ships_beside_the_module(self) -> None:
        """It must travel inside the wheel, not be resolved from a checkout."""
        self.assertTrue(ct.SEED_PATH.is_file(), ct.SEED_PATH)
        self.assertEqual(ct.SEED_PATH.parent.name, "model_router")

    def test_seed_has_exactly_the_documented_rows(self) -> None:
        self.assertEqual(set(self.seed.rows), EXPECTED_SEED_IDS)

    def test_every_seed_row_cites_an_official_vendor_page(self) -> None:
        """A row without a citation is a test failure, not a data choice."""
        for model_id, row in self.seed.rows.items():
            with self.subTest(model=model_id):
                prefixes = OFFICIAL_DOC_PREFIXES.get(row.vendor)
                self.assertIsNotNone(prefixes, f"{model_id}: unknown vendor {row.vendor!r}")
                self.assertTrue(
                    row.source.startswith(prefixes or ("\0",)),
                    f"{model_id} cites {row.source!r}, which is not an official "
                    f"{row.vendor} documentation URL",
                )

    def test_no_seed_row_was_dropped_for_lack_of_a_citation(self) -> None:
        self.assertEqual(self.seed.uncited, ())

    def test_the_model_with_no_page_of_its_own_says_so(self) -> None:
        """Its page 404s; the citation points at the card that carries the spec
        and the note records that honestly rather than implying a page."""
        row = self.seed.rows["glm-4.5-air"]
        self.assertEqual(row.source, "https://docs.z.ai/guides/llm/glm-4.5")
        self.assertIn("404", row.source_note)

    def test_one_m_flags_match_the_official_windows(self) -> None:
        flagged = {mid for mid, row in self.seed.rows.items() if row.window_1m}
        self.assertEqual(flagged, EXPECTED_1M_IDS)

    def test_window_1m_agrees_with_context_window(self) -> None:
        """Two one-sided rules since v0.2.102, not equality.

        Equality held while the flag was redundant — every window was either
        the 200K default or a full 1M. qwen3.8-max broke that: its REAL
        ceiling is the live-verified 983,616 (a request above it is refused),
        and the flag must stay true because what it buys the client —
        "budget ~1M, not 200K" — is still the right budget at 983,616. The
        two failures the equality check existed for are still failures:

        * a 1M flag on a window at or below the client's 200K default — the
          5x overstatement, the reason the check exists;
        * a flag left OFF on a full 1M window — the understatement that
          hides the ``[1m]`` row the user is paying for.

        Between the default and 1M is curation territory: the flag says "the
          real ceiling sits just under 1M", and the row's citation says how
          far under.
        """
        for model_id, row in self.seed.rows.items():
            with self.subTest(model=model_id):
                if row.window_1m:
                    self.assertGreater(
                        row.context_window, 200_000,
                        f"{model_id}: window_1m=true but context_window="
                        f"{row.context_window} — a 1M flag on a "
                        "default-window model overstates it fivefold",
                    )
                else:
                    self.assertLess(
                        row.context_window, 1_000_000,
                        f"{model_id}: window_1m=false but context_window="
                        f"{row.context_window} — a full 1M window whose "
                        "flag hides the [1m] companion",
                    )

    def test_adjacent_versions_differ_which_is_why_keys_are_exact(self) -> None:
        """The concrete case the exact-key rule exists for."""
        self.assertEqual(self.seed.rows["glm-5.3"].context_window, 1_000_000)
        self.assertEqual(self.seed.rows["glm-5.1"].context_window, 200_000)

    def test_the_shared_ids_answer_from_the_one_row_that_exists(self) -> None:
        """``glm-5.3`` is served by BOTH shipped vendor endpoints, but the
        table keys on the bare id — so it has exactly ONE row (the one whose
        window is vendor-verified) and every consumer reads it, whatever
        endpoint serves it. Owner 2026-10-01: glm-5.3 is 1M on BOTH routes
        (the qwen route confirmed 1M), so there is no per-route override."""
        row = self.seed.rows["glm-5.3"]
        self.assertEqual(row.vendor, "zai", "the ONE cited row")
        self.assertEqual(row.context_window, 1_000_000)
        self.assertTrue(row.window_1m)
        for vendor_id in ("zai", "qwen", None):
            with self.subTest(vendor=vendor_id):
                got = self.seed.lookup("glm-5.3", vendor_id)
                assert got is not None
                self.assertEqual(got.context_window, 1_000_000)
                self.assertTrue(got.window_1m)
                self.assertTrue(got.source)
        self.assertFalse(
            row.vendor_overrides, "no route serves glm-5.3 at a smaller window",
        )

    def test_glm_5_2_is_not_in_the_table(self) -> None:
        """Retired by the owner (2026-10-01): no row, so nothing can
        advertise it as 1M."""
        self.assertNotIn("glm-5.2", self.seed.rows)
        self.assertIsNone(self.seed.lookup("glm-5.2"))
        self.assertFalse(self.seed.advertise_1m("glm-5.2"))

    def test_token_plan_rows_carry_the_vendors_per_model_windows(self) -> None:
        """Each row is pinned to the figure the vendor's OWN per-model table
        states.

        The Token-Plan page documents a 200K default and "1M where the model
        supports it" WITHOUT naming models, and these rows were read from it
        until v0.2.98 — claiming 200K for every one of them, a 5x
        understatement of a window the CLIENT then uses to decide when to
        compact. The earlier form of this test named the day it would change
        ("the day the vendor publishes per-model windows, these rows are the
        ones to update and this test with them"); the vendor has published
        them on the text-generation-models page, so both moved together. A
        silent return to 200K now fails here instead of in a user's session.
        """
        expected = {
            # v0.2.102 (S16-10): the REAL Claude Code ceiling on this
            # endpoint, not the page's architectural 1M — live-verified
            # 2026-10-06 by a 400 "Range of input length should be
            # [1, 983616]" at 983,981 ledger tokens, matching the vendor's
            # own CLAUDE_CODE_MAX_CONTEXT_TOKENS=983616. window_1m stays
            # true (the row still earns the [1m] companion; 983,616 is far
            # above the 200K default), and the gateway's context guard plus
            # the overflow translation enforce the 16,384-token delta.
            "qwen3.8-max": (983_616, 128_000),
            # v0.2.110: the same endpoint ceiling (the vendor's Claude Code
            # page sets CLAUDE_CODE_MAX_CONTEXT_TOKENS=983616; the latest-model
            # page states a 983,616 maximum input in thinking mode);
            # max_output is the vendor-stated thinking+answer budget.
            "qwen4-max": (983_616, 262_144),
            # The other rows keep the cited page's 1M: the vendor-wide
            # config value is stated for the endpoint, but only qwen3.8-max
            # is live-verified against it. The guard protects the rest.
            "qwen3.8-flash": (1_000_000, 128_000),
            "qwen3.7-max": (1_000_000, 64_000),
            "qwen3.7-plus": (1_000_000, 64_000),
            "qwen3.6-flash": (1_000_000, 64_000),
            # A SHARED output+thinking budget, not an output-only ceiling.
            "deepseek-v4-pro": (1_000_000, 393_216),
            "deepseek-v4-flash-0731": (1_000_000, 393_216),
            "deepseek-v4.1-flash": (1_000_000, 393_216),
            "deepseek-v4.1-flash-1017": (1_000_000, 393_216),
            "deepseek-v4.1-flash-1214": (1_000_000, 393_216),
        }
        self.assertEqual(set(expected), EXPECTED_QWEN_SEED_IDS)
        for model_id, (window, max_output) in expected.items():
            with self.subTest(model=model_id):
                row = self.seed.rows[model_id]
                self.assertEqual(row.vendor, "qwen")
                self.assertEqual(row.context_window, window)
                self.assertTrue(row.window_1m)
                self.assertEqual(row.max_output, max_output)
                expected_source = QWEN_PER_MODEL_SOURCE
                if model_id == "qwen4-max":
                    expected_source = QWEN4_MAX_SOURCE
                elif model_id == "deepseek-v4.1-flash-1214":
                    expected_source = DEEPSEEK_1214_SOURCE
                self.assertEqual(
                    row.source, expected_source,
                    "a window must cite the page that states the PER-MODEL "
                    "figure, not the page describing the client's default",
                )
                self.assertNotIn(
                    "UNVERIFIED", row.source_note,
                    f"{model_id}: the vendor publishes this window now, so a "
                    "note still calling it unverified contradicts the value",
                )

    def test_claude_rows_are_first_party_and_1m(self) -> None:
        """The Claude 5 rows exist so ``vco_lib.vscode_settings.decorate_1m``
        can append the client's own ``[1m]`` hint to a slot/default naming
        one of them. Every such row is vendor ``anthropic`` and 1M; every
        other ``claude``-named id is deliberately absent (the client knows
        the older families' windows natively, and a row could only disagree
        with it)."""
        from model_router.vendors import ANTHROPIC_FAMILY

        claude_rows = {mid for mid in self.seed.rows if "claude" in mid.lower()}
        self.assertEqual(claude_rows, EXPECTED_CLAUDE_SEED_IDS)
        for model_id in claude_rows:
            row = self.seed.rows[model_id]
            with self.subTest(model=model_id):
                self.assertEqual(row.vendor, ANTHROPIC_FAMILY.family_id)
                self.assertTrue(row.window_1m)
                self.assertEqual(row.context_window, 1_000_000)

    def test_template_routing_note_matches_the_shipped_rows(self) -> None:
        """The template's routing note must not call the Claude rows absent,
        because the seed ships the first-party ones.

        The false sentence ("Claude models are deliberately absent from that
        table") predated the rows: it was written when the table carried only
        vendor rows, and it survived v0.2.95/v0.2.96, which added the four
        ``anthropic`` rows and the two consumers that read them
        (``decorate_1m``'s ``[1m]`` hint and the gateway catalog companion).
        A rendered ``CLAUDE.md`` must tell its reader what the data says, so
        the absence claim is pinned out and the truth pinned in.
        """
        text = TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertNotIn(
            "Claude models are deliberately absent", text,
            "the template still claims the Claude rows are absent while the "
            "seed ships first-party ones; the prose must follow the data",
        )
        self.assertIn(
            "first-party", text,
            "the note must positively state the first-party rows ARE in the "
            "table, not merely drop the false sentence",
        )

    def test_claude_rows_add_a_1m_companion_to_the_gateway_catalog(self) -> None:
        """A first-party 1M row publishes its ``[1m]`` spelling, and under
        ``both`` the plain id beside it.

        Two inversions are folded into this one test, in order. v0.2.93
        pinned "a Claude row must NOT change what /v1/models advertises", on
        the theory that the client knows first-party windows natively; it
        does not when pointed at a custom base URL, where it budgeted 200K
        for a 1M model and compacted a session at a fifth of the window the
        user was paying for — hence the ``[1m]`` row. v0.2.96 then made that
        row the ONLY one published by default (one model, one row), which is
        why the plain id is asserted ABSENT here and present only under
        :data:`WINDOW_ROWS_BOTH`. The capability was not lost, it moved
        behind a knob, and both halves are pinned so neither can rot.

        Driven through the real ``CatalogService.union`` with the real SEED
        as its table, so the wiring is what is pinned, not a helper. (Since
        v0.2.95 the union reads the table itself rather than being handed an
        ``advertise_1m`` callable: the advert follows the resolved window,
        and a cited seed row is the first thing that resolution consults.)"""
        import asyncio

        from model_router import catalog as cat
        from model_router.vendors import ANTHROPIC_FAMILY, VENDORS

        seed = self.seed
        assert seed.advertise_1m("claude-opus-5"), "precondition: the seed row is 1M"

        async def fetch(url, _headers):
            if ANTHROPIC_FAMILY.upstream in url:
                return {"data": [{"id": "claude-opus-5", "display_name": "Opus 5"}]}
            return {"data": [{"id": "glm-5.3", "display_name": "GLM-5.3"}]}

        async def vendor_key(_vendor):
            return "key"

        service = cat.CatalogService(
            vendors=dict(VENDORS),
            anthropic=ANTHROPIC_FAMILY,
            fetch_json=fetch,
            oauth_token=lambda: "tok",
            vendor_key=vendor_key,
            live_ttl_s=3600,
            static_ttl_s=60,
            clock=lambda: 100.0,
        )
        catalog = asyncio.run(service.union(table=seed))
        ids = {e.id for e in catalog.entries}
        self.assertIn("claude-opus-5[1m]", ids, "the seed row decorates it")
        self.assertNotIn(
            "claude-opus-5", ids,
            "the plain row is withheld by default — one model, one row",
        )
        self.assertIn(
            "claude-opus-5", catalog.hidden,
            "withheld, not vanished: the picker's absence is reported",
        )
        self.assertIn("claude-gw/glm-5.3[1m]", ids, "the vendor row still does")
        companion = next(
            e for e in catalog.entries if e.id == "claude-opus-5[1m]"
        )
        self.assertIn("1M context", companion.display_name)
        self.assertTrue(companion.display_name.startswith("Opus 5"))

        both = asyncio.run(
            service.union(table=seed, window_rows=cat.WINDOW_ROWS_BOTH),
        )
        both_ids = {e.id for e in both.entries}
        self.assertIn(
            "claude-opus-5", both_ids,
            "the escape hatch restores the 200K row",
        )
        self.assertIn("claude-opus-5[1m]", both_ids, "without costing the 1M one")
        self.assertNotIn("claude-opus-5", both.hidden)

    def test_every_row_names_a_vendor_that_exists(self) -> None:
        from model_router.vendors import ANTHROPIC_FAMILY, VENDORS

        known = set(VENDORS) | {ANTHROPIC_FAMILY.family_id}
        for model_id, row in self.seed.rows.items():
            with self.subTest(model=model_id):
                self.assertIn(row.vendor, known)


class ExactLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.seed = ct.load_seed()

    def test_exact_id_resolves(self) -> None:
        self.assertIsNotNone(self.seed.lookup("glm-5.1"))

    def test_a_longer_id_does_not_partial_match(self) -> None:
        self.assertIsNone(self.seed.lookup("glm-5.1-flash-x"))
        self.assertFalse(self.seed.advertise_1m("glm-5.2-preview"))

    def test_a_family_prefix_does_not_match(self) -> None:
        self.assertIsNone(self.seed.lookup("glm"))
        self.assertIsNone(self.seed.lookup("glm-6"))
        # Positive control: "glm-5" resolves because it IS a row, not because
        # a prefix rule found it.
        self.assertIsNotNone(self.seed.lookup("glm-5"))

    def test_case_is_significant(self) -> None:
        self.assertIsNone(self.seed.lookup("GLM-5.3"))


class LoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp9-ctx-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.export = self.dir / "chat_model_context.json"

    def _write(self, payload: object) -> None:
        self.export.write_text(
            payload if isinstance(payload, str) else json.dumps(payload),
            encoding="utf-8",
        )

    def test_absent_export_falls_back_to_the_seed(self) -> None:
        table = ct.ContextTableLoader(self.export).current()
        self.assertEqual(table.source, ct.SOURCE_SEED_NO_EXPORT)
        self.assertEqual(set(table.rows), EXPECTED_SEED_IDS)

    def test_export_wins_when_present(self) -> None:
        self._write(
            {
                "schema_version": 1,
                "generated_at": "2026-09-02T00:00:00Z",
                "source": "launcher.db",
                "models": {
                    "acme-xl": {
                        "vendor": "acme",
                        "context_window": 1_000_000,
                        "max_output": 64_000,
                        "window_1m": True,
                        "source": "https://docs.acme.example/xl",
                    }
                },
            }
        )
        table = ct.ContextTableLoader(self.export).current()
        self.assertEqual(table.source, ct.SOURCE_EXPORT)
        self.assertEqual(set(table.rows), {"acme-xl"})
        self.assertTrue(table.advertise_1m("acme-xl"))

    def test_malformed_export_warns_and_uses_the_seed(self) -> None:
        self._write("{not json at all")
        loader = ct.ContextTableLoader(self.export)
        with self.assertLogs(ct.logger, level=logging.WARNING) as captured:
            table = loader.current()
        self.assertEqual(table.source, ct.SOURCE_SEED_MALFORMED)
        self.assertEqual(set(table.rows), EXPECTED_SEED_IDS)
        self.assertIn(str(self.export), "\n".join(captured.output))

    def test_unknown_schema_warns_distinctly_and_uses_the_seed(self) -> None:
        self._write({"schema_version": 99, "models": {}})
        loader = ct.ContextTableLoader(self.export)
        with self.assertLogs(ct.logger, level=logging.WARNING) as captured:
            table = loader.current()
        self.assertEqual(table.source, ct.SOURCE_SEED_UNSUPPORTED)
        self.assertIn("unsupported schema", "\n".join(captured.output))

    def test_uncited_export_row_is_dropped_and_named(self) -> None:
        self._write(
            {
                "schema_version": 1,
                "models": {
                    "cited": {
                        "vendor": "acme", "context_window": 1_000_000,
                        "max_output": 1, "window_1m": True,
                        "source": "https://docs.acme.example/cited",
                    },
                    "guessed": {
                        "vendor": "acme", "context_window": 1_000_000,
                        "max_output": 1, "window_1m": True, "source": "",
                    },
                },
            }
        )
        loader = ct.ContextTableLoader(self.export)
        with self.assertLogs(ct.logger, level=logging.WARNING) as captured:
            table = loader.current()
        self.assertEqual(set(table.rows), {"cited"})
        self.assertEqual(table.uncited, ("guessed",))
        self.assertFalse(table.advertise_1m("guessed"))
        self.assertIn("guessed", "\n".join(captured.output))

    def test_reload_on_mtime_change(self) -> None:
        self._write({"schema_version": 1, "models": {}})
        loader = ct.ContextTableLoader(self.export)
        self.assertEqual(set(loader.current().rows), set())
        self._write(
            {
                "schema_version": 1,
                "models": {
                    "acme-xl": {
                        "vendor": "acme", "context_window": 10, "max_output": 1,
                        "window_1m": False,
                        "source": "https://docs.acme.example/xl",
                    }
                },
            }
        )
        # Force a distinguishable stamp even on a coarse-resolution clock.
        import os

        os.utime(self.export, (1_000_000, 1_000_000))
        self.assertEqual(set(loader.current().rows), {"acme-xl"})

    def test_export_removal_returns_to_the_seed(self) -> None:
        self._write({"schema_version": 1, "models": {}})
        loader = ct.ContextTableLoader(self.export)
        self.assertEqual(loader.current().source, ct.SOURCE_EXPORT)
        self.export.unlink()
        table = loader.current()
        self.assertEqual(table.source, ct.SOURCE_SEED_NO_EXPORT)
        self.assertEqual(set(table.rows), EXPECTED_SEED_IDS)


class SeparateFromEmbeddingLimitsTests(unittest.TestCase):
    """The boundary against ``MODEL_TOKEN_LIMITS`` is real, not a comment."""

    def test_this_table_does_not_import_the_embedding_limits(self) -> None:
        """Prose may reference the other table (and does, to mark the
        boundary); CODE must not reach for it."""
        import ast

        tree = ast.parse(Path(ct.__file__).read_text(encoding="utf-8"))
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        for name in imported:
            self.assertFalse(
                name.startswith(("weaviate_mcp", "vco_lib.embedding")),
                f"context_table.py imports {name!r}; the chat-model table and "
                "the embedding num_ctx table are deliberately separate",
            )

    def test_the_two_lookup_rules_are_opposite(self) -> None:
        """One partial-matches by design; this one must not."""
        try:
            from weaviate_mcp.chunking import _num_ctx_for_model
        except Exception as exc:  # pragma: no cover - environment dependent
            self.skipTest(f"weaviate_mcp not importable here: {exc}")
        # The embedding side resolves a quantisation-tagged variant...
        self.assertIsNotNone(_num_ctx_for_model("qwen3-embedding:0.6b-q8_0"))
        # ...while the chat side refuses anything but an exact id.
        self.assertIsNone(ct.load_seed().lookup("glm-5.3-preview"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
