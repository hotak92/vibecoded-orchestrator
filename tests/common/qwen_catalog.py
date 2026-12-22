# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The QwenCloud Token-Plan model list, as the tests expect to see it.

One home for three lists that were copied between test modules until
2026-09-22 — `test_model_router_catalog.py` and `test_model_router_server.py`
each carried a verbatim fifteen-id payload, which is the same shape
``tests/common/module_gateway.py`` was created this cycle to end.

**These lists are written out by hand on purpose.** They are the EXPECTED
side of the assertions that check the shipped row (``VENDORS["qwen"]``), so
deriving them from that row — applying its own exclusion rules to the payload
to compute the other lists — would make every one of those assertions
tautological: the row would be compared against itself and any change to it
would stay green. The pin lives in :func:`assert_matches_shipped_row`; call it
from one test rather than re-deriving.
"""

from __future__ import annotations

#: The twenty ids from the live 2026-11-10 ``/v1/models`` probe (preserved
#: with ``created`` values in ``qwen-models-live-2026-11-10.json``), plus
#: 1214, whose availability and response shape the coordinator live-probed
#: through the gateway on 2026-12-19. The historical fixture is unchanged.
#: ``decision-model`` and ``happywan``: unversioned non-chat ids the live list
#: carries since (owner report 2026-12-22).
QWEN_LIVE_IDS = (
    "auto", "decision-model", "happywan",
    "deepseek-v4-flash-0731", "deepseek-v4-pro", "deepseek-v4-pro-0813",
    "deepseek-v4.1-flash", "deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1214",
    "glm-5.2", "glm-5.3",
    "qwen3.6-flash", "qwen3.7-max", "qwen3.7-plus",
    "qwen3.8-flash", "qwen3.8-max",
    "qwen-audio-3.0-asr-flash", "qwen-audio-3.0-realtime-plus",
    "qwen-audio-3.0-tts-plus", "qwen-image-3.0-pro",
    "wan2.7-image", "wan2.7-image-pro", "wan3.0-video",
)

#: That current test payload in the endpoint's envelope.
QWEN_LIVE_MODELS = {"data": [{"id": model_id} for model_id in QWEN_LIVE_IDS]}

#: The ten chat ids the picker may publish from that payload. Both dated
#: DeepSeek builds are offered; only 1214 publishes because 1017 is hidden.
QWEN_CHAT_IDS = (
    "qwen3.8-max", "qwen3.8-flash", "qwen3.7-max", "qwen3.7-plus",
    "qwen3.6-flash", "glm-5.3", "deepseek-v4.1-flash-1214",
    "deepseek-v4.1-flash-1017", "deepseek-v4.1-flash", "deepseek-v4-pro",
)

#: Declared-only ids: in the shipped row's ``static_ids`` (the keyless /
#: fetch-failed fallback) but NOT in the current test payload above.
#: ``qwen4-max`` (v0.2.110) postdates the 2026-11-10 live probe.
QWEN_DECLARED_ONLY_IDS = ("qwen4-max",)

#: The curated-hidden four among them (``catalog_hide_ids``): reported
#: hidden, routable by name, never published. 1017 is the legacy rollback.
QWEN_HIDDEN_IDS = (
    "qwen3.7-plus", "deepseek-v4-pro", "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-1017",
)

#: Curated-hidden BY PREFIX (``catalog_hide_prefixes``, owner 2026-12-22):
#: every GLM id on this row — the z.ai row is GLM's picker home. Reported
#: hidden, routable by name.
QWEN_HIDDEN_PREFIXES = ("glm",)

#: Live ids the endpoint still carries that the gateway does NOT provide at
#: all (owner ruling 2026-10-01): the row's ``retired_ids``. Neither published
#: nor reported hidden, and refused by name. ``qwen4-max-preview`` (v0.2.110)
#: postdates the live probe, so it is retired-only (not in QWEN_LIVE_IDS).
QWEN_RETIRED = ("glm-5.2",)

#: Every id the row retires: the live-listed ones above plus the vendor-
#: retired preview id (v0.2.110), refused by name with qwen4-max suggested.
QWEN_RETIRED_IDS = QWEN_RETIRED + ("qwen4-max-preview",)

#: The twelve ids the catalog drops before anything sees them: the router
#: alias and the ``wan`` family (``catalog_exclude_prefixes``), the non-chat
#: modalities (image / video / audio / asr / tts — the modality rule), the
#: two dated builds the row does not offer (the dated-build rule, owner
#: ruling 2026-09-22), and the unversioned non-chat ids (the row's
#: ``catalog_require_version`` rule, owner 2026-12-22).
QWEN_EXCLUDED = (
    "auto", "decision-model", "happywan", "wan2.7-image", "wan2.7-image-pro", "wan3.0-video",
    "qwen-audio-3.0-asr-flash", "qwen-audio-3.0-realtime-plus",
    "qwen-audio-3.0-tts-plus", "qwen-image-3.0-pro",
    "deepseek-v4-flash-0731", "deepseek-v4-pro-0813",
)


def assert_matches_shipped_row(test, vendor) -> None:
    """Tie these hand-written expectations to the row that actually ships.

    Every id is accounted for exactly once, the excluded set is what the
    catalog's exclusion (prefixes + rules) selects for this row, and the
    row's declared fallback is the chat ten plus the declared-only
    ids (newest first). Pass ``VENDORS["qwen"]``.
    """
    from model_router import catalog as cat

    live = set(QWEN_LIVE_IDS)
    test.assertEqual(len(QWEN_LIVE_IDS), len(live), "duplicate id in the payload")
    test.assertEqual(
        live, set(QWEN_CHAT_IDS) | set(QWEN_EXCLUDED) | set(QWEN_RETIRED),
        "every live id is either published, excluded or retired",
    )
    test.assertEqual(
        (set(QWEN_CHAT_IDS) & set(QWEN_EXCLUDED))
        | (set(QWEN_CHAT_IDS) & set(QWEN_RETIRED)), set(),
        "and never both",
    )
    entries = tuple(cat.CatalogEntry(id=m, display_name=m) for m in QWEN_LIVE_IDS)
    kept = cat._exclude_by_rule(  # noqa: SLF001 - the real exclusion path
        cat._exclude_by_prefix(entries, vendor.catalog_exclude_prefixes),  # noqa: SLF001
        vendor,
    )
    test.assertEqual(
        live - {e.id for e in kept}, set(QWEN_EXCLUDED),
        "the shipped prefixes and rules select exactly the excluded twelve "
        "(glm-5.2 survives them; the retired filter drops it after)",
    )
    test.assertEqual(
        tuple(vendor.retired_ids), QWEN_RETIRED_IDS,
        "the row retires exactly glm-5.2 and qwen4-max-preview",
    )
    test.assertEqual(
        tuple(vendor.static_ids), QWEN_DECLARED_ONLY_IDS + QWEN_CHAT_IDS,
        "the row's declared fallback is the chat ten plus the "
        "declared-only qwen4-max, newest first",
    )
    test.assertEqual(
        tuple(vendor.catalog_hide_ids), QWEN_HIDDEN_IDS,
        "the row curates exactly four ids out of the picker",
    )
    test.assertEqual(
        tuple(vendor.catalog_hide_prefixes), QWEN_HIDDEN_PREFIXES,
        "and every glm-* id by prefix",
    )
