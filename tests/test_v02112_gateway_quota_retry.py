# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.112 — what the gateway tells a client that was refused on vendor quota.

The owner's banner (2026-12-21): ``Retrying in 33s · attempt 1 of 10`` — a
vendor quota 429 with ``Retry-After: 30``, relayed unchanged and obeyed, so a
chat stayed pinned on one provider for a whole exhausted window, half a
minute at a time. Two changes, both at the ONE quota answer builder:

* the vendor's wait is ESCALATED on a per-(vendor, key) consecutive-retry
  streak — 2x first, 1.2x each next, capped;
* a refusal the gateway's own usage reading DEFINITIVELY explains (a window
  at 100 % USED, resetting at a known time still ahead) is answered at once,
  naming that time, with nothing that tells the client to retry.

Every act has its leave-alone twin. Everything here runs against stub
upstreams and a faked usage fetch: no network, no vendor, no real clock.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
import unittest
from datetime import datetime, timezone
from typing import Any

from aiohttp import ClientResponse, web
from aiohttp.test_utils import TestClient, TestServer

from model_router import quota
from model_router import server as srv
from model_router import usage_windows as uw
from model_router.auth import OAuthReader
from model_router.quota_retry import (
    QUOTA_RETRY_AFTER_CAP_S,
    QUOTA_RETRY_FIRST_FACTOR,
    QUOTA_RETRY_GROWTH,
    QUOTA_RETRY_STREAK_IDLE_S,
    QuotaRetryStreaks,
    escalated_wait_s,
)
from model_router.secrets import VendorKeyResolver
from model_router.server import APP_KEY, create_app
from model_router.vendors import VENDORS, vendor_display_name
from tests.test_model_router_server import FAKE_VENDOR_KEY, GatewayTestBase, _Upstream
from tests.test_v02102_gateway_routing import (
    EXHAUSTED,
    HAIKU,
    RATE_LIMITED,
    _SeqUpstream,
)
from tests.test_v02111_gateway_key_fallback import KEYS, OK_BODY

KEY_A = "wp9-synthetic-zai-key-a-0000"
KEY_B = "wp9-synthetic-zai-key-b-0000"
QUOTA_URL = "https://quota.invalid/api/monitor/usage/quota/limit"
ZAI_KEY_NAME = VENDORS["zai"].secret_keys[0]
QWEN_KEY_NAME = VENDORS["qwen"].secret_keys[0]
assert KEYS["zai_a"] == KEY_A and KEYS["zai_b"] == KEY_B  # the stub's own names
LOGGER = "model_router.server"
VENDOR = vendor_display_name(VENDORS["zai"])

#: A plain rate limit (no exhaustion evidence): the gateway's own exhausted
#: re-probe never adds a request the assertions would count.
LIMIT_BODY = {"type": "error", "error": {"type": "rate_limit_error",
                                         "message": "too many requests"}}
#: The z.ai 1310 shape — classified EXHAUSTED, which is what triggers the
#: one in-gateway re-probe.
EXHAUSTED_DICT = {"error": {"code": "1310", "message": "Weekly/Monthly Limit Exhausted"}}
INVALID_401 = {"type": "error", "error": {"type": "authentication_error",
                                          "message": "invalid x-api-key"}}
MODEL_403 = {"type": "error", "error": {"type": "access_denied", "code": "access_denied",
                                        "message": "model not available"}}
QUOTA_403 = {"error": {"message": "You've reached your 5-hour usage limit"}}


def refuse(status: int, body: dict, retry_after: str | None = "30") -> tuple[int, dict, dict]:
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return (status, body, headers)


def zai_quota(
    five_hour: float | None, *, reset_epoch: float | None, weekly: float | None = 40.0,
) -> dict:
    """A Z.ai monitor answer: unit 3 = hours (``3,5`` is the 5h window),
    unit 6 = weeks. ``None`` OMITS the field, which the parser reads as
    unknown — never as 0 % and never as 100 %."""
    def window(unit: int, number: int, percent: float | None, reset: float | None) -> dict:
        row: dict[str, Any] = {"type": "CREDIT_LIMIT", "unit": unit, "number": number}
        if percent is not None:
            row["percentage"] = percent
        if reset is not None:
            row["nextResetTime"] = int(reset * 1000)
        return row
    return {"code": 200, "data": {"level": "pro", "limits": [
        window(3, 5, five_hour, reset_epoch),
        window(6, 1, weekly, reset_epoch),
    ]}}


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).isoformat().replace("+00:00", "Z")


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# ══════════════════════════════════════════════════════════════════════════
# The ladder itself — pure
# ══════════════════════════════════════════════════════════════════════════
class EscalatedWaitTests(unittest.TestCase):
    def test_the_first_wait_is_exactly_twice_the_vendor_value(self) -> None:
        for vendor_wait in (1.0, 5.0, 30.0, 120.5):
            self.assertEqual(escalated_wait_s(vendor_wait, 1), vendor_wait * QUOTA_RETRY_FIRST_FACTOR)
        self.assertEqual(QUOTA_RETRY_FIRST_FACTOR, 2.0)

    def test_each_next_wait_is_exactly_the_growth_times_the_one_before(self) -> None:
        # Below the cap only: the tenth wait of a 30 s limit is the cap.
        waits = [escalated_wait_s(30.0, n) for n in range(1, 10)]
        self.assertEqual(len(waits), 9)
        for previous, current in zip(waits, waits[1:]):
            self.assertAlmostEqual(current / previous, QUOTA_RETRY_GROWTH, places=12)
            self.assertGreaterEqual(current, QUOTA_RETRY_GROWTH * previous * (1 - 1e-12))
        self.assertEqual(QUOTA_RETRY_GROWTH, 1.2)
        # The numbers a 30-second vendor limit produces, unrounded.
        self.assertEqual([round(w, 6) for w in waits[:5]], [60.0, 72.0, 86.4, 103.68, 124.416])
        self.assertEqual(round(waits[8], 6), 257.989018)

    def test_the_cap_is_named_bounded_and_held(self) -> None:
        self.assertEqual(QUOTA_RETRY_AFTER_CAP_S, 300.0)
        waits = [escalated_wait_s(30.0, n) for n in range(1, 40)]
        self.assertLess(waits[8], QUOTA_RETRY_AFTER_CAP_S)
        self.assertEqual(waits[9], QUOTA_RETRY_AFTER_CAP_S)
        self.assertTrue(all(w == QUOTA_RETRY_AFTER_CAP_S for w in waits[9:]))
        # A vendor value above the cap is handed on: neither lengthened, nor
        # shortened into a retry the vendor has said it will refuse.
        for step in (1, 5, 40):
            self.assertEqual(escalated_wait_s(1000.0, step), 1000.0)
        self.assertEqual(escalated_wait_s(200.0, 1), QUOTA_RETRY_AFTER_CAP_S)

    def test_nothing_to_escalate_answers_the_vendor_value(self) -> None:
        self.assertEqual(escalated_wait_s(30.0, 0), 30.0)
        self.assertEqual(escalated_wait_s(30.0, -3), 30.0)
        self.assertEqual(escalated_wait_s(0.0, 1), 0.0)
        self.assertEqual(escalated_wait_s(-5.0, 4), -5.0)


class QuotaRetryStreaksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock(1000.0)
        self.streaks = QuotaRetryStreaks(clock=self.clock)

    def advise(self, vendor: str = "zai", key: str = "k", wait: float = 30.0) -> float:
        """One refusal, answered by a client that then waits as told."""
        advised = self.streaks.advise(vendor, key, wait)
        self.clock.now += advised
        return advised

    def test_a_refusal_before_the_advised_wait_has_passed_repeats_the_step(self) -> None:
        self.assertEqual(self.streaks.advise("zai", "k", 30.0), 60.0)
        self.clock.now += 59
        self.assertEqual(self.streaks.advise("zai", "k", 30.0), 60.0)
        self.assertEqual(self.streaks.streak("zai", "k"), 1)
        # Repeating did not push the end of the wait further away.
        self.clock.now += 1
        self.assertEqual(self.streaks.advise("zai", "k", 30.0), 72.0)

    def test_consecutive_refusals_escalate_and_the_streak_is_readable(self) -> None:
        self.assertEqual(self.advise(), 60.0)
        self.assertEqual(self.advise(), 72.0)
        self.assertEqual(self.streaks.streak("zai", "k"), 2)
        self.assertAlmostEqual(self.advise(), 86.4)
        self.assertAlmostEqual(self.advise(), 103.68)

    def test_a_streak_is_per_vendor_and_per_key(self) -> None:
        self.advise("zai", "a")
        self.advise("zai", "a")
        self.assertEqual(self.streaks.streak("zai", "a"), 2)
        # Another key of the same vendor, and the same key name elsewhere.
        self.assertEqual(self.advise("zai", "b"), 60.0)
        self.assertEqual(self.advise("kimi", "a"), 60.0)
        self.assertEqual(self.streaks.streak("zai", "a"), 2)
        self.assertEqual(self.streaks.streak("zai", "b"), 1)
        self.assertEqual(self.streaks.streak("kimi", "a"), 1)
        self.assertEqual(self.streaks.streak("zai", "never"), 0)

    def test_reset_makes_the_next_refusal_a_first_one(self) -> None:
        for _ in range(6):
            self.advise()
        self.streaks.reset("zai", "k")
        self.assertEqual(self.streaks.streak("zai", "k"), 0)
        self.assertEqual(self.advise(), 60.0)
        # Resetting a key with no streak is a no-op, never an error.
        self.streaks.reset("zai", "nobody")

    def test_a_streak_ends_by_itself_after_the_idle_bound(self) -> None:
        for _ in range(6):
            advised = self.advise()
        # Inside the bound, counted from the last refusal, the streak holds —
        # the whole point of a long episode.
        self.clock.now += QUOTA_RETRY_STREAK_IDLE_S - advised
        self.assertAlmostEqual(self.advise(), 179.15904)  # the seventh, unbroken
        # Past it: no refusal came for four caps, so that episode is over.
        self.clock.now += QUOTA_RETRY_STREAK_IDLE_S + 1
        self.assertEqual(self.streaks.streak("zai", "k"), 0)
        self.assertEqual(self.advise(), 60.0)


class QuotaRetryStreaksConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_chats_refused_together_are_told_the_same_wait(self) -> None:
        """A burst is one event: nobody has retried yet, so nobody pays for
        the others (ten chats on a 30 s limit used to be told 60 s to 300 s)."""
        clock = _Clock(1000.0)
        streaks = QuotaRetryStreaks(clock=clock)

        async def a_chat() -> float:
            await asyncio.sleep(0)  # the loop is free to interleave the chats
            return streaks.advise("zai", "k", 30.0)

        waits = await asyncio.gather(*(a_chat() for _ in range(12)))
        self.assertEqual(set(waits), {60.0})
        self.assertEqual(streaks.streak("zai", "k"), 1)
        # They all come back, are refused again together: one step, not twelve.
        clock.now += 60
        self.assertEqual(set(await asyncio.gather(*(a_chat() for _ in range(12)))), {72.0})
        self.assertEqual(streaks.streak("zai", "k"), 2)

        async def a_reset() -> None:
            await asyncio.sleep(0)
            streaks.reset("zai", "k")

        await asyncio.gather(a_chat(), a_reset(), a_chat())
        # Whatever the order, the state is one whole number of advances —
        # never a half-written entry.
        self.assertIn(streaks.streak("zai", "k"), (0, 1, 2))


# ══════════════════════════════════════════════════════════════════════════
# The fail-fast evidence — UsageWindows.exhausted_windows
# ══════════════════════════════════════════════════════════════════════════
def _windows(now: float = 1000.0) -> uw.UsageWindows:
    return uw.UsageWindows(
        anthropic_upstream="http://x",
        vendors={"zai": VENDORS["zai"]},
        oauth_token=lambda: None,
        vendor_key=None, fetch=None, ledger_path=lambda: None,  # type: ignore[arg-type]
        clock=lambda: now, key_names=lambda vid: ("zai_a", "zai_b"),
        resets_path=lambda: None,
    )


def _full(reset: float | None = 4600.0, *, percent: float | None = 100.0,
          observed: float = 1000.0) -> uw.Window:
    return uw.Window("5h", "5h", percent, reset, "endpoint", observed)


class ExhaustedWindowsTests(unittest.TestCase):
    def test_definitive_exhaustion_with_a_known_reset_is_returned(self) -> None:
        windows = _windows()
        windows._key_readings[("zai", "zai_a")] = ([_full()], None, 1000.0)
        self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [_full()])

    def test_below_full_is_never_exhausted_however_close(self) -> None:
        for percent in (0.0, 40.2, 99.4, 99.5, 99.9):
            windows = _windows()
            windows._key_readings[("zai", "zai_a")] = ([_full(percent=percent)], None, 1000.0)
            self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [], percent)

    def test_an_unknown_percent_is_never_exhausted(self) -> None:
        windows = _windows()
        windows._key_readings[("zai", "zai_a")] = ([_full(percent=None)], None, 1000.0)
        self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [])

    def test_an_unknown_reset_is_never_exhausted(self) -> None:
        windows = _windows()
        windows._key_readings[("zai", "zai_a")] = ([_full(reset=None)], None, 1000.0)
        self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [])

    def test_a_reset_already_passed_is_never_exhausted(self) -> None:
        for reset in (999.0, 1000.0):
            windows = _windows()
            windows._key_readings[("zai", "zai_a")] = ([_full(reset=reset)], None, 1000.0)
            self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [], reset)

    def test_a_stale_reading_is_never_exhausted(self) -> None:
        age = uw.EXHAUSTED_READING_MAX_AGE_S
        self.assertEqual(age, uw.DEFAULT_REFRESH_S + uw.DEFAULT_JITTER_S)
        self.assertLess(age, uw.STALE_AFTER_S)
        at_the_bound = _windows()
        at_the_bound._key_readings[("zai", "zai_a")] = ([_full(observed=1000.0 - age)], None, 0.0)
        self.assertEqual(len(at_the_bound.exhausted_windows("zai", "zai_a")), 1)
        one_second_older = _windows()
        one_second_older._key_readings[("zai", "zai_a")] = (
            [_full(observed=1000.0 - age - 1.0)], None, 0.0,
        )
        self.assertEqual(one_second_older.exhausted_windows("zai", "zai_a"), [])
        # Still well inside the SHOW-staleness bound: the fail-fast bar is
        # its own, stricter one.
        self.assertLess(age + 1.0, uw.STALE_AFTER_S)

    def test_a_reading_from_the_future_is_never_exhausted(self) -> None:
        windows = _windows()
        windows._key_readings[("zai", "zai_a")] = ([_full(observed=1001.0)], None, 1000.0)
        self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [])

    def test_only_the_full_windows_are_returned_among_others(self) -> None:
        windows = _windows()
        rows = [_full(), uw.Window("weekly", "wk", 100.0, 9000.0, "endpoint", 1000.0),
                uw.Window("monthly", "mo", 40.0, 9000.0, "endpoint", 1000.0)]
        windows._key_readings[("zai", "zai_a")] = (rows, None, 1000.0)
        self.assertEqual(windows.exhausted_windows("zai", "zai_a"), rows[:2])

    def test_no_reading_is_no_evidence(self) -> None:
        windows = _windows()
        self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [])
        self.assertEqual(windows.exhausted_windows("nobody", "zai_a"), [])

    def test_another_keys_reading_does_not_condemn_this_key(self) -> None:
        """A named key with no reading of its own is "not checked": the
        vendor row was read with a DIFFERENT key."""
        windows = _windows()
        windows._key_readings[("zai", "zai_b")] = ([_full()], None, 1000.0)
        windows._usage["zai"].windows = [_full()]
        windows._usage["zai"].state = uw.STATE_OK
        self.assertEqual(windows.exhausted_windows("zai", "zai_a"), [])
        self.assertEqual(windows.exhausted_windows("zai", "zai_b"), [_full()])

    def test_a_vendor_with_no_key_names_reads_its_vendor_row(self) -> None:
        windows = _windows()
        self.assertEqual(windows.exhausted_windows("zai", ""), [])
        self.assertEqual(windows.exhausted_windows("nowhere", ""), [])
        windows._usage["zai"].windows = [_full(reset=4700.0)]
        self.assertEqual(windows.exhausted_windows("zai", ""), [_full(reset=4700.0)])

    def test_the_explicit_clock_decides_staleness_and_the_reset(self) -> None:
        windows = _windows(now=1000.0)
        windows._key_readings[("zai", "zai_a")] = ([_full(reset=4600.0)], None, 1000.0)
        self.assertEqual(len(windows.exhausted_windows("zai", "zai_a", now=1200.0)), 1)
        self.assertEqual(windows.exhausted_windows("zai", "zai_a", now=1301.0), [])
        self.assertEqual(windows.exhausted_windows("zai", "zai_a", now=4600.0), [])


class ExhaustedWindowsRefreshTests(unittest.IsolatedAsyncioTestCase):
    """The same bar, reached through the real refresh with a faked fetch."""

    def _service(self, clock: _Clock) -> uw.UsageWindows:
        return uw.UsageWindows(
            anthropic_upstream="http://x",
            vendors={"zai": dataclasses.replace(VENDORS["zai"], quota_url=QUOTA_URL)},
            oauth_token=lambda: None,
            vendor_key=None,  # type: ignore[arg-type]
            fetch=None,  # type: ignore[arg-type]
            ledger_path=lambda: None,
            clock=clock,
            vendor_key_named=lambda vendor: _async(("wp9-synthetic-key", "zai_a")),
            key_names=lambda vid: ("zai_a",),
            resets_path=lambda: None,
        )

    async def test_a_good_reading_qualifies_and_a_malformed_one_never_does(self) -> None:
        clock = _Clock(1_900_000_000.0)
        service = self._service(clock)
        reset = clock.now + 7200

        async def good(url: str, headers: Any) -> tuple[int | None, Any]:
            return 200, zai_quota(100.0, reset_epoch=reset)

        service._fetch = good  # type: ignore[assignment]
        await service.refresh()
        found = service.exhausted_windows("zai", "zai_a")
        self.assertEqual([(w.id, w.percent, w.resets_at) for w in found],
                         [("5h", 100.0, reset)])
        self.assertEqual(service.exhausted_windows("zai", "zai_b"), [])  # not checked

        async def malformed(url: str, headers: Any) -> tuple[int | None, Any]:
            return 200, {"data": {"limits": "not a list"}}

        service._fetch = malformed  # type: ignore[assignment]
        await service.refresh()
        # A malformed answer replaces nothing: the last good reading stays,
        # aged by its own observation time.
        self.assertEqual(service.exhausted_windows("zai", "zai_a"), found)

    async def test_a_malformed_first_answer_leaves_no_evidence(self) -> None:
        clock = _Clock(1_900_000_000.0)
        service = self._service(clock)

        async def malformed(url: str, headers: Any) -> tuple[int | None, Any]:
            return 200, {"data": {"limits": [{"type": "CREDIT_LIMIT", "unit": 3,
                                              "number": 5, "nextResetTime": 1}]}}

        service._fetch = malformed  # type: ignore[assignment]
        await service.refresh()
        self.assertEqual(service.exhausted_windows("zai", "zai_a"), [])

    async def test_a_non_200_answer_leaves_no_evidence(self) -> None:
        clock = _Clock(1_900_000_000.0)
        service = self._service(clock)

        async def refused(url: str, headers: Any) -> tuple[int | None, Any]:
            return 403, {"data": {"limits": [{"type": "CREDIT_LIMIT", "unit": 3, "number": 5,
                                              "percentage": 100, "nextResetTime": 1}]}}

        service._fetch = refused  # type: ignore[assignment]
        await service.refresh()
        self.assertEqual(service.exhausted_windows("zai", "zai_a"), [])


async def _async(value: Any) -> Any:
    return value


# ══════════════════════════════════════════════════════════════════════════
# The two builders, unit
# ══════════════════════════════════════════════════════════════════════════
class ClientRetryAfterTests(unittest.TestCase):
    def test_without_state_the_vendor_value_is_relayed_verbatim(self) -> None:
        for value in ("30", "0", "soon", "Wed, 21 Oct 2015 07:28:00 GMT", "120.7"):
            self.assertEqual(srv._client_retry_after(value, None, "zai", "k"), value)

    def test_a_readable_positive_wait_is_escalated_and_rounded_up(self) -> None:
        clock = _Clock(1000.0)
        streaks = QuotaRetryStreaks(clock=clock)
        out = []
        for _ in range(4):
            out.append(srv._client_retry_after("30", streaks, "zai", "k"))
            clock.now += float(out[-1] or 0)
        self.assertEqual(out, ["60", "72", "87", "104"])
        self.assertEqual(srv._client_retry_after("7.2", QuotaRetryStreaks(clock=_Clock(1.0)),
                                                 "zai", "k"), "15")  # 14.4, rounded UP

    def test_an_http_date_wait_is_escalated_as_seconds(self) -> None:
        stamp = datetime.now(timezone.utc).timestamp() + 40.0
        http_date = datetime.fromtimestamp(stamp, timezone.utc).strftime(
            "%a, %d %b %Y %H:%M:%S GMT")
        value = srv._client_retry_after(http_date, QuotaRetryStreaks(clock=_Clock(1.0)),
                                        "zai", "k")
        self.assertIsInstance(value, str)
        self.assertTrue(value.isdigit(), value)
        self.assertGreaterEqual(int(value), 78)  # ~80 less at most a second of drift
        self.assertLessEqual(int(value), 82)

    def test_nothing_to_escalate_is_relayed_verbatim(self) -> None:
        streaks = QuotaRetryStreaks(clock=_Clock(1000.0))
        for value in ("0", "0.0", "-3", "soon", "", "later"):
            self.assertEqual(srv._client_retry_after(value, streaks, "zai", "k"), value)
        # None of them spent a streak advance.
        self.assertEqual(streaks.streak("zai", "k"), 0)
        self.assertEqual(srv._client_retry_after("30", streaks, "zai", "k"), "60")


class QuotaAnswerUnitTests(unittest.TestCase):
    def _answer(self, **kwargs: Any) -> tuple[web.Response, list[str]]:
        lines: list[str] = []

        def access(status: int, *, stream: bool, extra: str = "") -> None:
            lines.append(f"{status} {extra}")

        return srv._quota_answer(
            429, b'{"error":{"code":"1310"}}', {"Retry-After": "30"},
            VENDORS["zai"], False, access, **kwargs,
        ), lines

    def test_the_fail_fast_answer_names_the_reset_time_and_says_do_not_retry(self) -> None:
        streaks = QuotaRetryStreaks(clock=_Clock(1000.0))
        streaks.advise("zai", "zai_a", 30.0)
        full = uw.Window("5h", "5h", 100.0, 4600.0, "endpoint", 1000.0)
        response, lines = self._answer(
            retries=streaks, key_name="zai_a", exhausted=[full],
        )
        self.assertEqual(response.status, quota.CLIENT_QUOTA_STATUS)
        self.assertEqual(response.headers["x-should-retry"], "false")
        self.assertNotIn("Retry-After", response.headers)
        body = body_of(response)
        self.assertEqual(body["error"]["type"], "rate_limit_error")
        message = body["error"]["message"]
        self.assertEqual(
            message,
            f"{VENDOR} quota exhausted (HTTP 429): 5h 100% used, resets "
            f"{iso(4600.0)}. Retrying before {iso(4600.0)} cannot succeed, so "
            "this request was not retried — pick a Claude model with /model, "
            "or try again after it (this request was not billed to Anthropic)",
        )
        self.assertIn("pick a Claude model with /model", message)
        self.assertIn("not billed to Anthropic", message)
        self.assertNotIn("retry shortly", message)
        self.assertEqual(lines, ["429 note=vendor_quota upstream_status=429 "
                                 "quota_class=exhausted quota_fail_fast=5h:100%"])
        # The answer closes the episode: the streak ends with it.
        self.assertEqual(streaks.streak("zai", "zai_a"), 0)

    def test_several_exhausted_windows_are_all_named_and_sorted(self) -> None:
        rows = [uw.Window("weekly", "wk", 100.0, 90000.0, "endpoint", 1000.0),
                uw.Window("5h", "5h", 100.0, 4600.0, "endpoint", 1000.0)]
        response, lines = self._answer(exhausted=rows)
        message = body_of(response)["error"]["message"]
        self.assertIn(f"5h 100% used, resets {iso(4600.0)}", message)
        self.assertIn(f"wk 100% used, resets {iso(90000.0)}", message)
        self.assertLess(message.index("5h 100%"), message.index("wk 100%"))
        self.assertIn(f"Retrying before {iso(90000.0)} cannot succeed", message)
        self.assertIn("quota_fail_fast=5h:100% quota_fail_fast=weekly:100%", lines[0])

    def test_without_evidence_the_wait_is_escalated_on_the_streak(self) -> None:
        clock = _Clock(1000.0)
        streaks = QuotaRetryStreaks(clock=clock)
        first, lines = self._answer(retries=streaks, key_name="zai_a")
        clock.now += 60
        second, _ = self._answer(retries=streaks, key_name="zai_a")
        self.assertEqual((first.headers["Retry-After"], second.headers["Retry-After"]),
                         ("60", "72"))
        for response in (first, second):
            self.assertEqual(response.headers["x-should-retry"], "true")
            # The sentence is the shipped one for this body (a 1310 code is
            # EXHAUSTED), whatever the wait: the pause the vendor asked for is
            # never called a reset (v0.2.113).
            self.assertEqual(
                body_of(response)["error"]["message"],
                quota.quota_error_body(VENDOR, None, status=429, wait_hint="30s",
                                       classification=quota.CLASS_EXHAUSTED,
                                       )["error"]["message"],
            )
            self.assertNotIn("resets in", body_of(response)["error"]["message"])
        self.assertIn("quota_class=exhausted", lines[0])
        self.assertNotIn("quota_fail_fast", lines[0])

    def test_without_state_the_wait_is_relayed_as_before(self) -> None:
        response, _ = self._answer()
        self.assertEqual(response.headers["Retry-After"], "30")
        self.assertEqual(response.headers["x-should-retry"], "true")


def body_of(response: web.Response) -> dict:
    """A server-side answer's JSON envelope (``.text`` is ``None`` only for a
    streamed body, which no answer here is)."""
    return json.loads(response.text or "")


async def message_of(resp: ClientResponse) -> str:
    return (await resp.json())["error"]["message"]


# ══════════════════════════════════════════════════════════════════════════
# End to end, through the gateway
# ══════════════════════════════════════════════════════════════════════════
class _KeyedUpstream(_Upstream):
    """Answers ``refuse[<key value>]`` — ``(status, body, headers)`` — for
    that key, else a 200."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse: dict[str, tuple[int, dict, dict]] = {}

    async def _messages(self, request: web.Request) -> web.StreamResponse:
        await self._record(request)
        auth = request.headers.get("Authorization", "")
        for key, (status, body, headers) in self.refuse.items():
            if auth == f"Bearer {key}":
                return web.json_response(body, status=status, headers=headers)
        return web.json_response(OK_BODY)

    def keys_seen(self) -> list[str]:
        out = []
        for r in self.message_requests:
            auth = r["headers"].get("Authorization", "")
            out.append(next((n for n, v in KEYS.items() if auth == f"Bearer {v}"), "?"))
        return out


class RetryAfterBase(GatewayTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.up = _KeyedUpstream()
        url = await self.up.start()
        self.addAsyncCleanup(self.up.stop)
        self.vendor = dataclasses.replace(
            VENDORS["zai"], upstream=url, quota_url=QUOTA_URL,
        )
        self.plan: Any = (("zai_a",), False)
        self.wall = _Clock(time.time())
        self.client = await self.client_for(self.plan)

    async def client_for(self, plan: Any, **vendor: Any) -> TestClient:
        self.plan = plan
        resolver = VendorKeyResolver(
            getter=lambda key, project=None: KEYS[key],
            key_plan=lambda vendor_id: self.plan,
            wall_clock=self.wall,
        )
        row = dataclasses.replace(self.vendor, **vendor) if vendor else self.vendor
        app = create_app(
            self.config,
            vendors={row.vendor_id: row},
            anthropic=self.anthropic,
            oauth_reader=OAuthReader(self.credentials),
            key_resolver=resolver,
            token_permissions="owner_only",
        )
        # The streak clock is the gateway's monotonic one in production; a
        # test that moves time drives it through this one clock.
        app[APP_KEY].quota_retries = QuotaRetryStreaks(clock=self.wall)
        # Same for the usage readings: stamped by the real clock, a refresh in
        # the background dated them after the test's "now" on a slow machine.
        app[APP_KEY].usage_windows._clock = self.wall
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    @property
    def gateway(self) -> Any:
        return self.client.app[APP_KEY]

    async def read_usage(self, payload: Any, *, status: int = 200) -> None:
        """A real background refresh with a faked fetch: the reading is
        remembered per key name exactly as the daemon remembers it."""
        async def fetch(url: str, headers: Any) -> tuple[int | None, Any]:
            if url == QUOTA_URL:
                return status, payload
            return None, None

        self.gateway.usage_windows._fetch = fetch  # type: ignore[assignment]
        await self.gateway.usage_windows.refresh()
        self.wall.now += 0.01  # a request arrives a moment later

    async def ask(self, model: str = "claude-gw/glm-5.3") -> ClientResponse:
        return await self.client.post(
            "/v1/messages",
            headers=self.auth(),
            json={"model": model, "messages": [{"role": "user", "content": "x"}]},
        )

    async def ask_then_wait(self) -> str:
        """The wait a refused client is told, and that client obeying it."""
        advised = (await self.ask()).headers["Retry-After"]
        self.wall.now += float(advised)
        return advised

    async def ask_and_log(self) -> tuple[ClientResponse, list[str]]:
        with self.assertLogs(LOGGER, level=logging.INFO) as cap:
            resp = await self.ask()
        return resp, [line for line in cap.output if "status=" in line]


class EscalationRelayTests(RetryAfterBase):
    async def test_the_first_wait_is_twice_then_each_next_is_1_2x(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        waits = [await self.ask_then_wait() for _ in range(5)]
        self.assertEqual(waits, ["60", "72", "87", "104", "125"])
        # One relay per request: this is advice to the client, not a retry.
        self.assertEqual(self.up.keys_seen(), ["zai_a"] * 5)

    async def test_the_wait_is_capped(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        waits = [await self.ask_then_wait() for _ in range(11)]
        self.assertEqual(waits, ["60", "72", "87", "104", "125", "150", "180", "215",
                                 "258", "300", "300"])

    async def test_a_vendor_value_below_one_second_still_escalates(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "0.4")
        waits = [await self.ask_then_wait() for _ in range(3)]
        self.assertEqual(waits, ["1", "1", "2"])  # 0.8, 0.96, 1.152 — rounded UP

    async def test_the_answer_is_otherwise_what_it_was(self) -> None:
        """Only the wait changed: same status, same type, same sentence, the
        same retryable mark."""
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        resp, access = await self.ask_and_log()
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.headers["x-should-retry"], "true")
        message = await message_of(resp)
        self.assertIn(f"{VENDOR} rate-limited or out of quota (HTTP 429)", message)
        self.assertIn("retry shortly", message)
        self.assertTrue(any("note=vendor_quota" in a and "quota_class=rate_limited" in a
                            for a in access), access)

    async def test_a_success_resets_the_streak(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        await self.ask()
        await self.ask()
        self.up.refuse.clear()
        self.assertEqual((await self.ask()).status, 200)
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual((await self.ask()).headers["Retry-After"], "60")

    async def test_any_non_quota_answer_resets_the_streak(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual((await self.ask()).headers["Retry-After"], "60")
        self.up.refuse[KEY_A] = (400, {"error": "bad request"}, {})
        self.assertEqual((await self.ask()).status, 400)
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual((await self.ask()).headers["Retry-After"], "60")

    async def test_an_answer_that_proves_nothing_about_quota_keeps_the_streak(self) -> None:
        """A rejected key and a failing vendor are not an open quota gate."""
        for status, body in ((401, INVALID_401), (403, MODEL_403),
                             (500, {"error": "boom"}), (529, {"error": "overloaded"})):
            with self.subTest(status=status):
                self.gateway.quota_retries.reset("zai", "zai_a")
                self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
                self.assertEqual(await self.ask_then_wait(), "60")
                self.up.refuse[KEY_A] = (status, body, {})
                self.assertGreaterEqual((await self.ask()).status, 400)
                self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
                self.assertEqual(await self.ask_then_wait(), "72")

    async def test_a_token_count_answer_keeps_the_streak(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual(await self.ask_then_wait(), "60")
        self.up.refuse.clear()
        counted = await self.client.post(
            "/v1/messages/count_tokens",
            headers=self.auth(),
            json={"model": "claude-gw/glm-5.3",
                  "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(counted.status, 200)
        self.assertEqual(self.gateway.quota_retries.streak("zai", "zai_a"), 1)

    async def test_a_quota_403_in_disguise_is_part_of_the_same_streak(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual(await self.ask_then_wait(), "60")
        self.up.refuse[KEY_A] = refuse(403, QUOTA_403, "30")
        resp = await self.ask()
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.headers["Retry-After"], "72")

    async def test_the_streak_is_per_key_not_per_vendor(self) -> None:
        """A's refusals are absorbed by the key fallback and never reach the
        client, so B's client-visible streak is B's own — and A's starts at
        its own first refusal, inside the SAME gateway."""
        self.client = await self.client_for((("zai_a", "zai_b"), True))
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual((await self.ask()).status, 200)  # B served: nothing told to the client
        self.up.refuse[KEY_B] = refuse(429, LIMIT_BODY, "30")
        self.wall.now += 31  # past the 30-second cooldown of each refused key
        self.assertEqual((await self.ask()).headers["Retry-After"], "60")  # B's first
        self.assertEqual(self.gateway.quota_retries.streak("zai", "zai_b"), 1)
        self.wall.now += 60
        self.assertEqual((await self.ask()).headers["Retry-After"], "72")  # B's second
        self.assertEqual(self.gateway.quota_retries.streak("zai", "zai_a"), 0)
        # Make B primary: its refusal is absorbed, A's reaches the client —
        # A's FIRST (60), where a per-vendor streak would answer third (87).
        self.wall.now += 31
        self.plan = (("zai_b", "zai_a"), True)
        self.assertEqual((await self.ask()).headers["Retry-After"], "60")
        self.assertEqual(self.up.keys_seen()[-2:], ["zai_b", "zai_a"])

    async def test_a_streak_ends_after_the_idle_bound(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual(await self.ask_then_wait(), "60")
        self.assertEqual(await self.ask_then_wait(), "72")
        self.wall.now += QUOTA_RETRY_STREAK_IDLE_S + 1
        self.assertEqual((await self.ask()).headers["Retry-After"], "60")

    async def test_two_concurrent_chats_get_the_same_wait(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        first, second = await asyncio.gather(self.ask(), self.ask())
        self.assertEqual(sorted((first.headers["Retry-After"], second.headers["Retry-After"])),
                         ["60", "60"])

    async def test_a_vendor_wait_above_the_cap_is_never_shortened(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "3600")
        self.assertEqual((await self.ask()).headers["Retry-After"], "3600")


class NonQuotaRetryAfterTests(RetryAfterBase):
    """Leave-alone: every ``Retry-After`` that is not a vendor quota wait."""

    async def test_a_quota_429_without_a_wait_still_carries_none(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, None)
        resp = await self.ask()
        self.assertNotIn("Retry-After", resp.headers)
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertNotIn("Retry-After", (await self.ask()).headers)

    async def test_a_zero_wait_is_relayed_as_zero(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "0")
        self.assertEqual((await self.ask()).headers["Retry-After"], "0")
        self.assertEqual((await self.ask()).headers["Retry-After"], "0")

    async def test_an_unparseable_wait_is_relayed_verbatim(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "soon")
        self.assertEqual((await self.ask()).headers["Retry-After"], "soon")

    async def test_a_first_party_429_is_relayed_verbatim(self) -> None:
        seq = _SeqUpstream()
        seq.script = [(429, {"Retry-After": "7"}, EXHAUSTED)]
        url = await seq.start()
        self.addAsyncCleanup(seq.stop)
        self.anthropic = dataclasses.replace(self.anthropic, upstream=url)
        client = await self.client_for(None)
        resp = await client.post("/v1/messages", headers=self.auth(),
                                 json={"model": "claude-opus-5-5", "messages": []})
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.headers["Retry-After"], "7")
        self.assertNotIn("x-should-retry", resp.headers)
        self.assertEqual(await resp.read(), EXHAUSTED)

    async def test_an_unreachable_upstream_keeps_its_short_pacing(self) -> None:
        client = await self.client_for((("zai_a",), False), upstream="http://127.0.0.1:9")
        resp = await client.post("/v1/messages", headers=self.auth(),
                                 json={"model": "claude-gw/glm-5.3", "messages": []})
        self.assertEqual(resp.status, 502)
        self.assertEqual(resp.headers["Retry-After"], str(srv.UPSTREAM_RETRY_AFTER_S))
        self.assertEqual(resp.headers["x-should-retry"], "true")

    async def test_the_ladders_terminal_answer_is_escalated_on_its_own_key(self) -> None:
        """The last rung's refusal reaches the same builder — the wait is
        charged to the key THAT rung used."""
        zai = _SeqUpstream()
        zai_url = await zai.start()
        self.addAsyncCleanup(zai.stop)
        qwen = _SeqUpstream()
        qwen_url = await qwen.start()
        self.addAsyncCleanup(qwen.stop)
        zai.script = [(429, {"Retry-After": "31"}, RATE_LIMITED)]
        qwen.script = [(429, {"Retry-After": "31"}, RATE_LIMITED)]
        self.anthropic_up.messages_status = 429
        self.anthropic_up.messages_raw = EXHAUSTED
        qwen_row = dataclasses.replace(VENDORS["qwen"], upstream=qwen_url)
        app = create_app(
            self.config,
            vendors={"zai": dataclasses.replace(VENDORS["zai"], upstream=zai_url), "qwen": qwen_row},
            anthropic=self.anthropic,
            oauth_reader=OAuthReader(self.credentials),
            key_resolver=VendorKeyResolver(
                getter=lambda key, project=None: FAKE_VENDOR_KEY,
                key_plan=lambda vendor_id: None,
            ),
            token_permissions="owner_only",
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        body = {"model": HAIKU, "messages": [{"role": "user", "content": "x"}]}
        resp = await client.post("/v1/messages", headers=self.auth(), json=body)
        self.assertEqual(resp.status, 429)
        self.assertIn("QwenCloud", await message_of(resp))
        self.assertEqual(resp.headers["Retry-After"], "62")
        streaks = client.app[APP_KEY].quota_retries
        self.assertEqual(streaks.streak("qwen", QWEN_KEY_NAME), 1)
        self.assertEqual(streaks.streak("zai", ZAI_KEY_NAME), 0)


class FailFastRelayTests(RetryAfterBase):
    async def test_a_definitive_reading_answers_at_once_with_the_reset_time(self) -> None:
        reset = int(self.wall.now) + 7200
        await self.read_usage(zai_quota(100.0, reset_epoch=reset))
        # The z.ai 1310 shape: pre-change this was re-probed once and then
        # answered with the vendor's own 30-second wait.
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp, access = await self.ask_and_log()
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.headers["x-should-retry"], "false")
        self.assertNotIn("Retry-After", resp.headers)
        body = await resp.json()
        self.assertEqual(body["error"]["type"], "rate_limit_error")
        message = body["error"]["message"]
        self.assertIn(f"{VENDOR} quota exhausted (HTTP 429): 5h 100% used, resets {iso(reset)}",
                      message)
        self.assertIn("was not retried", message)
        self.assertNotIn("retry shortly", message)
        self.assertIn("quota_fail_fast=5h:100%", " ".join(access))
        self.assertIn("quota_class=exhausted", " ".join(access))
        # No re-probe: a corroborated verdict has nothing to repair.
        self.assertEqual(self.up.keys_seen(), ["zai_a"])

    async def test_a_rate_limit_shape_is_answered_at_once_too(self) -> None:
        reset = int(self.wall.now) + 7200
        await self.read_usage(zai_quota(100.0, reset_epoch=reset))
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "false")
        self.assertNotIn("Retry-After", resp.headers)
        self.assertIn(iso(reset), await message_of(resp))
        self.assertEqual(self.up.keys_seen(), ["zai_a"])

    async def test_the_reading_must_be_current(self) -> None:
        reset = int(self.wall.now) + 7200
        await self.read_usage(zai_quota(100.0, reset_epoch=reset))
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        # No newer reading arrives: the vendor's usage page stops answering.
        async def silent(url: str, headers: Any) -> tuple[int | None, Any]:
            return None, None

        self.gateway.usage_windows._fetch = silent  # type: ignore[assignment]
        self.wall.now += uw.EXHAUSTED_READING_MAX_AGE_S + 1
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertEqual(resp.headers["Retry-After"], "60")
        # v0.2.113: too old to refuse a retry on, but its reset is the honest
        # answer to "when?" — not "retry shortly".
        message = await message_of(resp)
        self.assertIn(f"5h 100% used, resets {iso(reset)}", message)
        self.assertNotIn("retry shortly", message)

    async def test_a_reading_below_full_never_fails_fast(self) -> None:
        for percent in (0.0, 50.5, 99.9):
            with self.subTest(percent=percent):
                await self.read_usage(zai_quota(percent, reset_epoch=self.wall.now + 7200))
                self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
                resp = await self.ask()
                self.assertEqual(resp.headers["x-should-retry"], "true", percent)
                self.assertIn("Retry-After", resp.headers)

    async def test_an_unknown_percent_never_fails_fast(self) -> None:
        await self.read_usage(zai_quota(None, reset_epoch=self.wall.now + 7200))
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertIn("Retry-After", resp.headers)

    async def test_an_unknown_reset_never_fails_fast(self) -> None:
        await self.read_usage(zai_quota(100.0, reset_epoch=None))
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertIn("Retry-After", resp.headers)

    async def test_a_reset_already_passed_never_fails_fast(self) -> None:
        await self.read_usage(zai_quota(100.0, reset_epoch=self.wall.now - 5))
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertIn("Retry-After", resp.headers)

    async def test_no_reading_never_fails_fast(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertEqual(resp.headers["Retry-After"], "60")

    async def test_a_malformed_reading_never_fails_fast(self) -> None:
        await self.read_usage({"data": {"limits": "not a list"}})
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertIn("Retry-After", resp.headers)

    async def test_a_refused_usage_source_never_fails_fast(self) -> None:
        await self.read_usage(
            zai_quota(100.0, reset_epoch=self.wall.now + 7200), status=403,
        )
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertIn("Retry-After", resp.headers)

    async def test_the_alternate_key_still_serves(self) -> None:
        """Fail-fast only where the pre-change flow had nothing left: with a
        second key that answers, the reading changes nothing."""
        self.client = await self.client_for((("zai_a", "zai_b"), True))
        await self.read_usage(zai_quota(100.0, reset_epoch=self.wall.now + 7200))
        self.up.refuse[KEY_A] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.up.keys_seen(), ["zai_a", "zai_b"])

    async def test_the_alternate_vendor_still_serves_through_the_ladder(self) -> None:
        zai = _SeqUpstream()
        zai_url = await zai.start()
        self.addAsyncCleanup(zai.stop)
        zai.script = [(429, {"Retry-After": "31"}, EXHAUSTED)]
        self.anthropic_up.messages_status = 429
        self.anthropic_up.messages_raw = EXHAUSTED
        qwen = _SeqUpstream()
        qwen_url = await qwen.start()
        self.addAsyncCleanup(qwen.stop)
        qwen.script = [(200, {}, json.dumps(OK_BODY).encode())]
        app = create_app(
            self.config,
            vendors={
                "zai": dataclasses.replace(VENDORS["zai"], upstream=zai_url,
                                           quota_url=QUOTA_URL),
                "qwen": dataclasses.replace(VENDORS["qwen"], upstream=qwen_url),
            },
            anthropic=self.anthropic,
            oauth_reader=OAuthReader(self.credentials),
            key_resolver=VendorKeyResolver(
                getter=lambda key, project=None: FAKE_VENDOR_KEY,
                key_plan=lambda vendor_id: None,
            ),
            token_permissions="owner_only",
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)

        async def fetch(url: str, headers: Any) -> tuple[int | None, Any]:
            if url == QUOTA_URL:
                return 200, zai_quota(100.0, reset_epoch=time.time() + 7200)
            return None, None

        client.app[APP_KEY].usage_windows._fetch = fetch  # type: ignore[assignment]
        await client.app[APP_KEY].usage_windows.refresh()
        resp = await client.post(
            "/v1/messages", headers=self.auth(),
            json={"model": HAIKU, "messages": [{"role": "user", "content": "x"}]},
        )
        self.assertEqual(resp.status, 200)

    async def test_another_keys_reading_does_not_fail_fast_for_this_key(self) -> None:
        await self.read_usage(zai_quota(100.0, reset_epoch=self.wall.now + 7200))  # zai_a's
        self.client = await self.client_for((("zai_b",), False))  # zai_b: never read
        self.up.refuse[KEY_B] = refuse(429, EXHAUSTED_DICT, "30")
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertIn("Retry-After", resp.headers)

    async def test_the_fail_fast_answer_closes_the_streak(self) -> None:
        self.up.refuse[KEY_A] = refuse(429, LIMIT_BODY, "30")
        self.assertEqual(await self.ask_then_wait(), "60")
        self.assertEqual((await self.ask()).headers["Retry-After"], "72")
        await self.read_usage(zai_quota(100.0, reset_epoch=self.wall.now + 7200))
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "false")
        # The window resets, the reading with it; the next refusal is a new
        # episode's first — not the third of the one the answer closed.
        self.wall.now += 7201
        resp = await self.ask()
        self.assertEqual(resp.headers["x-should-retry"], "true")
        self.assertEqual(resp.headers["Retry-After"], "60")



if __name__ == "__main__":  # pragma: no cover
    unittest.main()
