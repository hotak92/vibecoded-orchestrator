# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Per-(vendor, key) escalation of the client-facing quota ``Retry-After``.

Why this exists (owner, 2026-12-21). A vendor quota 429 carries
``Retry-After: 30``, the gateway relayed that value unchanged, and the client
obeyed it: the banner read ``Retrying in 33s · attempt 1 of 10`` and every
later attempt read the same. Thirty seconds is the VENDOR's pacing hint for a
per-minute limiter; when the window is really exhausted, repeating it keeps a
chat pinned on one provider for the whole episode, one half-minute at a time.

What it does — and only this. Each quota refusal the gateway hands the client
WITH a vendor wait belongs to a consecutive-retry streak keyed by
``(vendor id, key name)`` and the wait it hands on is:

* the first refusal of a streak: ``2 x`` the vendor's value;
* each next step: ``1.2 x`` the previous value. A step is taken only by a
  refusal that arrives once the wait last advised has PASSED: refusals that
  arrive together (a main chat and its subagents on one key) are one event,
  nobody has retried yet, and all of them are told the same wait;
* never more than :data:`QUOTA_RETRY_AFTER_CAP_S` — unless the vendor itself
  asks for longer, which is handed on as it is. The wait is never SHORTER
  than the vendor's own: that would send the client back to a sure refusal.

For a vendor value of 30 s that is ``60, 72, 87, 104, 125, 150, 180, 215,
258, 300`` (unrounded ``60 x 1.2^n`` until the tenth wait crosses the cap;
the header is whole seconds, rounded UP so a client never retries before the
advised wait), then 300 for as long as the streak lasts.

The streak ENDS — the next refusal is a first one again — on:

* an answer from that vendor key which shows the quota gate open: a 2xx, or
  a 4xx about the request itself. A 401/403 (the key was not admitted), a 5xx
  (the vendor failed) and any ``count_tokens`` answer show nothing about it;
* the gateway telling the client NOT to retry at all (the fail-fast answer
  on a definitively exhausted window — that closes the episode);
* :data:`QUOTA_RETRY_STREAK_IDLE_S` passing without a refusal from that key.
  Inside an episode of capped waits no gap is longer than the cap plus the
  client's own slack, so a quiet spell of four caps means the episode is over and a later
  refusal belongs to a new one (tomorrow's exhausted window must not open at
  the cap because tonight's never saw a success).

Jitter: the gateway adds NONE. The vendor's value is deterministic, this
escalation is a deterministic function of it, and the client's own retry
jitter (what turns an advised 30 s into a 33 s banner) is applied on top by
the client. The numbers here are the ADVISED waits, exact.

What it is not. Not a retry engine: the gateway still relays one answer per
request. The in-gateway recovery paths — the fallback ladder's one same-rung
retry, the key fallback, the exhausted-verdict re-probe — sleep the vendor's
STATED delay and are untouched; this only changes what the CLIENT is told when
the gateway's own alternatives are spent and the refusal is passed on.

Concurrency: one plain dict, mutated on the event loop with no ``await``
between the read and the write — the pattern of ``Gateway._vendor_auth_strikes``
beside it, so no update is lost.
"""
from __future__ import annotations

import time
from typing import Callable

#: The first wait of a streak, as a multiple of the vendor's own value.
QUOTA_RETRY_FIRST_FACTOR = 2.0
#: Each later wait, as a multiple of the one before it.
QUOTA_RETRY_GROWTH = 1.2
#: The longest wait the escalation ever PRODUCES (a longer vendor value is
#: still honoured). Five minutes: past it
#: a chat is better served by the fail-fast answer (a known reset time) than
#: by a banner counting down, and every wait the growth produces below it is
#: still one a client retries inside.
QUOTA_RETRY_AFTER_CAP_S = 300.0
#: No refusal from a (vendor, key) for this long and its streak is over.
QUOTA_RETRY_STREAK_IDLE_S = 4 * QUOTA_RETRY_AFTER_CAP_S


def escalated_wait_s(vendor_wait_s: float, streak: int) -> float:
    """The ADVISED wait for the ``streak``-th consecutive refusal (1-based).

    ``streak < 1`` or a non-positive vendor value answers the vendor value
    unchanged — there is nothing to escalate. Unrounded on purpose: the
    header is rounded by the caller, and a test of "exactly 2x, then at least
    1.2x" must be able to read the real number.
    """
    if streak < 1 or vendor_wait_s <= 0:
        return vendor_wait_s
    grown = vendor_wait_s * QUOTA_RETRY_FIRST_FACTOR * QUOTA_RETRY_GROWTH ** (streak - 1)
    return max(vendor_wait_s, min(grown, QUOTA_RETRY_AFTER_CAP_S))


class QuotaRetryStreaks:
    """Consecutive client-visible quota retries, per ``(vendor id, key name)``.

    Keyed by NAME (never a value or a prefix of one). Bounded by the number of
    vendor keys the install names; an entry lives only while its streak does.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        #: key -> (step, time of the last refusal, when the advised wait ends)
        self._streaks: dict[tuple[str, str], tuple[int, float, float]] = {}

    def advise(self, vendor_id: str, key_name: str, vendor_wait_s: float) -> float:
        """Record one client-visible refusal and answer the wait to advise.

        ONE synchronous step (read, advance, write) so a concurrent refusal
        for the same key cannot interleave and lose an advance. A refusal
        that arrives before the last advised wait has passed repeats the
        current step instead of taking the next one.
        """
        now = self._clock()
        count, last, wait_ends = self._streaks.get((vendor_id, key_name), (0, now, now))
        if count and now - last > QUOTA_RETRY_STREAK_IDLE_S:
            count = 0
        if count == 0 or now >= wait_ends:
            count += 1
            wait_ends = now + escalated_wait_s(vendor_wait_s, count)
        self._streaks[(vendor_id, key_name)] = (count, now, wait_ends)
        return escalated_wait_s(vendor_wait_s, count)

    def reset(self, vendor_id: str, key_name: str) -> None:
        """The quota episode of this key is over: its next refusal is a first."""
        self._streaks.pop((vendor_id, key_name), None)

    def streak(self, vendor_id: str, key_name: str) -> int:
        """The streak in force, or ``0``. A read: the idle bound is applied
        here too, so a reader never reports a streak that is already over."""
        count, last, _ = self._streaks.get((vendor_id, key_name), (0, 0.0, 0.0))
        if count and self._clock() - last > QUOTA_RETRY_STREAK_IDLE_S:
            return 0
        return count


__all__ = [
    "QUOTA_RETRY_AFTER_CAP_S",
    "QUOTA_RETRY_FIRST_FACTOR",
    "QUOTA_RETRY_GROWTH",
    "QUOTA_RETRY_STREAK_IDLE_S",
    "QuotaRetryStreaks",
    "escalated_wait_s",
]
