# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A vendor plan that has ended, or does not include a model (v0.2.113).

Seen live 2026-12-23: when the QwenCloud plan ended, every model answered HTTP
403 with code ``AccessDenied.Unpurchased``. The gateway read that as a bad key
(an auth strike, "Failed to authenticate" in the chat) and kept offering the
models. It is neither a bad key nor a quota window: the key is accepted, the
plan behind it does not cover the model. Only a renewal ends it, and nothing
announces the renewal, so the gateway asks again now and then.

What is remembered, per ``(vendor id, key NAME)``:

* **a refused MODEL is held** for :data:`PLAN_RECHECK_S`. Requests for it are
  answered by the gateway (or by the vendor's next key / the fallback ladder)
  without asking the vendor; after that the next request asks again, which is
  how a renewed plan comes back by itself;
* **the usage card says so** only when at least :data:`PLAN_ENDED_MODELS`
  different models are held at once and none was served in between, and it
  names them. Whether the plan ended or never included them is not known.

ONLY a model that is itself held is answered locally, hidden from the picker or
refused at an agent launch: a living plan that leaves out two models must not
take a covered one away.

One plain dict, mutated on the event loop with no ``await`` in between (the
pattern of ``Gateway._vendor_auth_strikes``). Names and times only.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional

from .quota import _utc_iso

#: How long a refused model is held before the vendor is asked again. Slow
#: enough not to repeat a sure refusal on every request, short enough that a
#: user who has just renewed is served again within minutes.
PLAN_RECHECK_S = 600.0
#: Different models that must be held at once before the usage card says so.
PLAN_ENDED_MODELS = 2


@dataclass(frozen=True)
class PlanHold:
    """One refusal in force. ``until`` is wall-clock epoch seconds, ``None``
    for a refusal that was not remembered (a ``count_tokens`` call)."""

    model: str
    until: Optional[float]


class PlanHolds:
    """Models the vendor refused as not covered by the plan."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        #: (vendor id, key name) -> model (lower case) -> (held until, is it
        #: evidence that the PLAN ended: refused since the key last served)
        self._held: dict[tuple[str, str], dict[str, tuple[float, bool]]] = {}

    def _live(self, vendor_id: str, key_name: str) -> dict[str, tuple[float, bool]]:
        """The holds still in force for one key; expired ones are dropped."""
        now = self._clock()
        held = self._held.get((vendor_id, key_name), {})
        live = {m: entry for m, entry in held.items() if entry[0] > now}
        if live:
            self._held[(vendor_id, key_name)] = live
        else:
            self._held.pop((vendor_id, key_name), None)
        return live

    def note_refused(self, vendor_id: str, key_name: str, model: str) -> PlanHold:
        """The vendor refused ``model`` as not covered by this key's plan."""
        until = self._clock() + PLAN_RECHECK_S
        live = {**self._live(vendor_id, key_name), model.lower(): (until, True)}
        self._held[(vendor_id, key_name)] = live
        return PlanHold(model, until)

    def note_served(self, vendor_id: str, key_name: str, model: str) -> None:
        """``model`` answered, so the plan is alive: its own hold ends, and
        the other models' refusals stop counting as evidence that it ended."""
        live = self._live(vendor_id, key_name)
        if not live:
            return
        live.pop(model.lower(), None)
        self._held[(vendor_id, key_name)] = {m: (u, False) for m, (u, _) in live.items()}

    def held(self, vendor_id: str, key_name: str, model: str) -> Optional[PlanHold]:
        """The hold on ``model``, or ``None`` when the vendor must be asked."""
        live = self._live(vendor_id, key_name)
        entry = live.get(model.lower())
        return None if entry is None else PlanHold(model, entry[0])

    def plan_ended(self, vendor_id: str, key_name: str) -> Optional[str]:
        """The usage card's line when this key's plan looks ended, else ``None``."""
        live = self._live(vendor_id, key_name)
        if sum(evidence for _until, evidence in live.values()) < PLAN_ENDED_MODELS:
            return None
        again = _utc_iso(min(until for until, _ in live.values()))
        return (f"the plan has ended or does not include {', '.join(sorted(live))}; "
                f"asked again after {again}")

    def report(self) -> list[dict]:
        """``/health``'s rows: vendor, key NAME, held models."""
        rows = []
        for vendor_id, key_name in sorted(self._held):
            live = self._live(vendor_id, key_name)
            if live:
                rows.append({
                    "vendor": vendor_id,
                    "key": key_name,
                    "models": {m: _utc_iso(until) for m, (until, _) in sorted(live.items())},
                })
        return rows


def plan_message(vendor_display_name: str, hold: PlanHold) -> str:
    """The sentence a user reads: the plan, never the key."""
    again = (
        f"The gateway asks {vendor_display_name} again after {_utc_iso(hold.until)}, "
        "so it comes back by itself once the plan is renewed. "
        if hold.until is not None else ""
    )
    return (
        f"Your {vendor_display_name} plan has ended or does not include {hold.model!r}; "
        f"your key is fine. {again}"
        "Pick another model with /model (this request was not billed to Anthropic)"
    )


__all__ = [
    "PLAN_ENDED_MODELS",
    "PLAN_RECHECK_S",
    "PlanHold",
    "PlanHolds",
    "plan_message",
]
