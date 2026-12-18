# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Per-chat token accounting, read off the bytes the gateway already relays.

**What this is for: CONTEXT, not cost.** The owner's requirement (2026-09-16)
is "the overall amount of tokens present in the current chat's context", per
chat, "even in presence of subagents or multiple chats going through the
gateway (each chat gets its own monitoring)" — for EVERY model the gateway
can reach, first-party or vendor. Cost telemetry was deliberately removed from
this daemon in the same cycle; nothing here prices anything, and no price
table may be added to it.

The key is a HEADER, not the body. Claude Code sends
``x-claude-code-session-id`` on every request (documented as the way "to
aggregate all requests from one session without parsing request bodies"),
``x-claude-code-agent-id`` on a subagent's requests and
``x-claude-code-parent-agent-id`` on a nested one. ``metadata.user_id`` — the
field a body-parsing implementation would reach for — carries no session id at
all, which is why this module never opens a request body to find one. Two
chats and their subagents therefore separate correctly and for free.

**The merge rule is the whole subtlety.** Anthropic's streaming API puts
``input_tokens`` / ``cache_creation_input_tokens`` / ``cache_read_input_tokens``
(and an initial ``output_tokens``) in ``message_start``, and the FINAL
``output_tokens`` in ``message_delta`` — where newer API versions may repeat
the input fields. The Anthropic-compatible endpoint of at least one shipped
vendor reports ZEROS in ``message_start`` and the real figures only in
``message_delta`` (third-party evidence; that endpoint's usage reporting is
undocumented). One reader cannot prefer either event, so
:class:`UsageAccumulator` merges them FIELD BY FIELD, taking the last non-null
value with one exception that both shapes need: **a later zero never overwrites
an earlier positive, and a later positive always replaces an earlier zero.**
Read either event alone and one of the two vendors reports nothing.

Two invariants this module owes the relay, both structural rather than
promised:

* **it never alters or delays a byte.** :meth:`UsageAccumulator.feed` takes a
  copy of what is already on its way to the client and returns nothing; the
  caller writes the same bytes it would have written if this module did not
  exist;
* **it never breaks a request.** Every entry point is called through
  :func:`model_router.server._guarded`, which abandons the pass on any
  exception, and the ledger's disk write happens off the handler's path — a
  full disk costs a row, never an answer.

The ledger is append-only JSONL under VCO's one metrics home
(``vco_lib.paths.vct_metrics_dir()`` — the same directory as
``failures.jsonl`` and ``compactions.jsonl``, steered by ``$VCT_STATE_DIR``),
truncated to its newest rows past :data:`LEDGER_MAX_BYTES` (through
``vco_lib.atomic.rotate_tail_lines``, the one home for that) so an always-on
daemon cannot fill a disk.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

# The SSE framing helpers live in ``tool_ids`` because the tool-id rewriter
# needed them first, and they are imported rather than re-typed: the boundary
# pattern in particular encodes two paid-for lessons (a lone CR is a
# terminator; a bare ``\r`` alternative backtracks a CRLF into two of them),
# and a second copy would be a second place for the next reader to get that
# wrong. v0.2.95 closed the last of it: the split LOOP moved there too
# (:func:`model_router.tool_ids.split_sse_frames`), so the rewriter and this
# reader share one implementation instead of one pattern and two loops.
from .routing import ONE_M_SUFFIX
from .tool_ids import _without_eol, split_sse_frames

logger = logging.getLogger(__name__)

#: The four usage fields both upstreams speak, in the order a reader thinks
#: about them: what was sent, what was cached, what came back.
USAGE_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)

#: The window the CLIENT budgets against, keyed on the id it requested. Claude
#: Code reads nothing else from a gateway's catalog to size its context bar:
#: an ``[1m]`` suffix means one million, anything else behind a custom base URL
#: means two hundred thousand. On ordinary traffic the client resolves the
#: suffix itself and signals the window with the ``anthropic-beta`` header
#: instead (a ``context-1m`` token) — that half of the detection is threaded
#: into :func:`build_record` as ``one_m_client``, since a pure function of the
#: id cannot see a header. Both are the CLIENT's arithmetic, which is why
#: they are constants here and not a lookup — a record that reported the real
#: window only could not answer "why did compaction fire at 20%?".
CLIENT_WINDOW_1M = 1_000_000
CLIENT_WINDOW_DEFAULT = 200_000

#: Where a completed request's row lands, under :func:`_metrics_dir`.
LEDGER_BASENAME = "gateway-usage.jsonl"

#: Rotate past this. A row with every field at its maximum measures
#: :data:`LEDGER_ROW_BYTES`, so this is at least ~52k requests — months of
#: ordinary use — and it is bounded at all because the daemon is long-lived
#: and nothing else prunes it. ONE file, never a ``.1`` sibling: this is a
#: context monitor, not an archive, and a scheme that keeps N generations is a
#: disk-usage decision the user never made.
LEDGER_MAX_BYTES = 50 * 1024 * 1024

#: One row with EVERY field at its maximum, MEASURED from a row
#: :func:`build_record` builds and :meth:`UsageRecord.to_json` serialises,
#: plus the newline — pinned by
#: ``tests/test_v0295_gateway_usage_ledger.py::test_the_row_size_constant_is_a_row_the_code_builds``,
#: so a new field or a longer id fails there instead of drifting here. It is
#: an UPPER BOUND, not one realistic request: the longest namespaced ``[1m]``
#: vendor id (``claude-gw/qwen/deepseek-v4.1-flash-1017[1m]``) shares the row
#: with the first-party account fields (a 32-character account id, the longest
#: fallback reason) and a compaction value at its 64-character cap; UUID
#: session/agent/parent ids, 7-digit counts in all four token fields, an
#: 8-digit ``request_bytes``, the longest ``fallback_from`` label, the
#: ``inherited:`` window source and the ``budget_tokens=8192`` effort pair.
#: Used only to turn a byte cap into a LINE count for
#: :func:`vco_lib.atomic.rotate_tail_lines`, which keeps lines rather than
#: bytes — every real row is smaller, so the surviving tail is at most a
#: quarter of the cap, never more. History: 545 (derived), 776 (v0.2.102, the
#: effort pair), 792 (v0.2.106, the dated DeepSeek id) — all arithmetic that
#: missed v0.2.105's compaction and account fields; v0.2.106 Q7 measures it
#: (1008); v0.2.111 adds the vendor key NAME at its 64-character cap and its
#: fallback flag (+107).
LEDGER_ROW_BYTES = 1115

#: What fraction of :data:`LEDGER_MAX_BYTES` survives a rotation. A quarter:
#: enough recent history that a monitor restarted after a rotation still has
#: context to show, and small enough that rotations are rare rather than one
#: per write. At the default cap that is ``(52428800 // 4) // 1115`` =
#: **11 755 lines**, about 12.5 MiB when every row is a maximal
#: :data:`LEDGER_ROW_BYTES` row — at most a quarter of the cap, as intended;
#: typical (smaller) rows keep the same LINE count and proportionally fewer
#: bytes.
#:
#: The ratio holds for a MAXIMAL row. An atypically long client-supplied model
#: id beyond even that makes the surviving tail proportionally larger; the
#: file is still bounded, because the next append re-checks the cap.
LEDGER_KEEP_FRACTION = 4

#: How many sessions the in-memory "last row per chat" map holds. Bounded and
#: LRU because the process outlives any chat: a machine that opens a new
#: session every few minutes would otherwise grow this map for as long as the
#: daemon runs. 256 is far past the number of chats a person has open.
LEDGER_SESSIONS = 256

#: Largest NON-STREAMED response body buffered to read its ``usage`` block.
#: Deliberately its own constant rather than a reach into
#: :data:`model_router.tool_ids.JSON_BUFFER_LIMIT_BYTES`: that one bounds a
#: rewrite that must hold the body anyway, this one bounds a COPY taken purely
#: to read four integers, and the next reason to move one is not a reason to
#: move the other. Past the bound the copy stops and the row reports what it
#: had, which for a body this size is nothing — an honest gap, not a guess.
USAGE_BODY_LIMIT_BYTES = 8 * 1024 * 1024

#: Bytes-per-token used when the gateway has to answer ``count_tokens``
#: itself. The conventional English-text approximation, and deliberately a
#: coarse one: the claim being made is "a conversation with content in it does
#: not cost zero tokens", which is the claim the vendor's zero contradicts.
#: What the CLIENT estimates when an endpoint offers no counter at all is a
#: character count of its own, whose exact ratio is the client's business —
#: which is why the substituted figure is LABELLED
#: (:data:`COUNT_SOURCE_ESTIMATE`) rather than passed off as a vendor count.
ESTIMATE_BYTES_PER_TOKEN = 4

#: How much smaller a body must be than the last guard-REFUSED body for the
#: same identity before the guard resumes refusing (v0.2.102, review batch-2
#: MEDIUM-2). A reactive-compaction request carries ≈ the refused body — the
#: same history, the same density — so a guard that kept refusing it would
#: block its own recovery path. When the previous request for the identity
#: was refused by the guard and this body has NOT shrunk by at least
#: ``1 - GUARD_STAND_DOWN_FRACTION`` (5%), the guard stands down once and
#: lets the vendor answer; the overflow translation is the net. Read through
#: :meth:`UsageLedger.guard_stands_down`.
GUARD_STAND_DOWN_FRACTION = 0.95

#: The sane band a calibrated tokens-per-byte ratio is clamped to (v0.2.102
#: context guard). The calibration — the previous accepted turn's
#: vendor-reported input tokens over that turn's request-body bytes — is a
#: DENSITY, and a density measured on one turn can be skewed by a body that
#: was mostly tools, or mostly base64, or mostly cache. The band keeps a
#: skewed measurement from becoming an absurd estimate: English text sits
#: near 0.25 (:data:`ESTIMATE_BYTES_PER_TOKEN`), token-dense code can run
#: higher, and nothing real lives outside 0.15-0.5. Read through
#: :meth:`UsageLedger.token_ratio`.
TOKEN_RATIO_MIN = 0.15
TOKEN_RATIO_MAX = 0.5

#: The ``count_tokens`` provenance label. Present on a VENDOR answer only —
#: the first-party route is relayed verbatim, because adding a field to an
#: Anthropic response is exactly the "worse than native" this gateway refuses.
COUNT_SOURCE_FIELD = "_vct_count_source"
COUNT_SOURCE_VENDOR = "vendor"
COUNT_SOURCE_ESTIMATE = f"estimate:bytes/{ESTIMATE_BYTES_PER_TOKEN}"

#: Topic for the substitution warning in the ONE say-it-once registry
#: (:func:`model_router.catalog._log_once`). One line per process per
#: ``(vendor_id, model)`` pair: the substitution fires on EVERY count_tokens
#: call for an affected model, and Claude Code calls it constantly.
#:
#: This was a fourth parallel set until 2026-09-22. The other three were
#: consolidated that day and this one was missed, which is the exact shape
#: the consolidation exists to stop — the registry pattern was being copied
#: faster than it was being shared.
LOG_ONCE_COUNT_SUBSTITUTION = "count_substitution"

#: Set once, when the metrics home could not be resolved. See :func:`_metrics_dir`.
_METRICS_DIR_WARNED = False


def split_sse_events(buffer: bytes, *, final: bool) -> "tuple[list[bytes], bytes]":
    """Complete SSE events in ``buffer``, and whatever is left over.

    A PROJECTION of :func:`model_router.tool_ids.split_sse_frames`, which is
    the one home for the framing rule since v0.2.95: this reader only looks at
    events, so it drops the separator the rewriter needs to re-emit. Two
    callers, one loop — the duplicate loop that used to live here is gone, and
    a change to the rule now reaches both by construction.

    ``final`` is passed through and means what it means there: a buffer ending
    in ``\\r`` is ambiguous mid-stream and a terminator at EOF.
    """
    frames, rest = split_sse_frames(buffer, final=final)
    return [event for event, _separator in frames], rest


def event_payload(raw: bytes) -> Optional[dict]:
    """The JSON object carried by one SSE event's ``data:`` line(s), or ``None``.

    Multi-line ``data:`` is joined with newlines per the EventSource spec,
    which is what the upstream's own serialiser would have written — an event
    split over two ``data:`` lines is one document, not two.
    """
    lines = [
        _without_eol(line) for line in raw.splitlines(keepends=True)
    ]
    data = [line[len(b"data:"):].strip() for line in lines if line.startswith(b"data:")]
    if not data:
        return None
    try:
        payload = json.loads(b"\n".join(data).decode("utf-8", "replace"))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def usage_block(payload: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The ``usage`` mapping in one event or one non-streamed body.

    Top level first, then ``message.usage``: ``message_delta`` puts it at the
    top, ``message_start`` nests it inside the message it opens, and a
    non-streamed body puts it at the top. One reader for all three, because
    "which shape is this?" is a question whose wrong answer is silent.
    """
    direct = payload.get("usage")
    if isinstance(direct, Mapping):
        return direct
    message = payload.get("message")
    if isinstance(message, Mapping):
        nested = message.get("usage")
        if isinstance(nested, Mapping):
            return nested
    return None


def reported_model_id(payload: Mapping[str, Any]) -> Optional[str]:
    """The ``model`` id one event or one non-streamed body reports, or ``None``.

    Mirrors :func:`usage_block`'s walk on purpose: a stream puts the id inside
    ``message_start``'s nested message, a non-streamed body puts it at the
    top, and the two must not drift apart — issue 9's echo assertion reads
    this, and its whole value is comparing the SAME shapes the vendor writes.

    Empty string counts as absent: a vendor that echoes ``""`` said nothing,
    and silence must not read as a mismatch (the module's zero-versus-silence
    discipline, applied to an id).
    """
    direct = payload.get("model")
    if isinstance(direct, str) and direct:
        return direct
    message = payload.get("message")
    if isinstance(message, Mapping):
        nested = message.get("model")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _as_count(value: Any) -> Optional[int]:
    """A non-negative token count, or ``None`` for anything that is not one.

    ``bool`` is excluded explicitly: ``True`` is an ``int`` in Python and
    would be recorded as one token, which is a plausible-looking wrong number
    — the worst kind.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


class UsageTotals(dict):
    """The merged counts, plus WHICH of them the response actually reported.

    A plain ``dict[str, int]`` to every existing consumer — :func:`build_record`
    reads it with ``.get(name, 0)`` and the merged-view tests index it
    directly, so an unseen field is still a real zero here and nothing that
    reads this changes. ``reported`` is the one extra the access line needs:
    :func:`access_extra` reads it to print ``-`` for the fields the response
    never sent, because a vendor's default ``cache_c=0`` and a genuine
    cache-creation of zero must not read as the same six characters (the
    logging policy in :mod:`model_router.server`). The accumulator's ``_seen``
    set is the only thing that observed the bytes, so it is carried here.
    """

    def __init__(self, values: "dict[str, int]", reported: "frozenset[str]") -> None:
        super().__init__(values)
        self.reported = reported


class UsageAccumulator:
    """Merges the usage a response reports, whatever shape it reports it in.

    Fed the bytes ALREADY on their way to the client (see the module
    docstring): it copies, never edits and never holds. A stream is read event
    by event; a non-streamed body is buffered to
    :data:`USAGE_BODY_LIMIT_BYTES` and parsed at :meth:`close`.

    The merge is per FIELD, last-non-null-wins, with zero treated as "not
    reported yet" once a positive has been seen — the rule the module
    docstring derives from the two upstream shapes. A field is ``seen`` as
    soon as any non-null value arrives for it, INCLUDING a zero, which is what
    makes :attr:`complete` mean "the response told me about every field"
    rather than "every field is positive".
    """

    def __init__(self, *, stream: bool) -> None:
        self._stream = stream
        self._buffer = b""
        self._buffered_bytes = 0
        self._over_limit = False
        self._values: dict[str, int] = {}
        self._seen: set[str] = set()
        #: Did the response state its FINAL usage? See :attr:`complete`.
        self._final_seen = False
        #: The ``model`` id the response reports, last non-empty one wins
        #: (issue 9). ``None`` until an event or body carries one — absence
        #: is silence, never a mismatch.
        self._reported_model: Optional[str] = None

    # ── input ────────────────────────────────────────────────────────────
    def feed(self, chunk: bytes) -> None:
        """Observe bytes the caller is relaying. Returns nothing, by design."""
        if self._stream:
            self._buffer += chunk
            events, self._buffer = split_sse_events(self._buffer, final=False)
            for event in events:
                self._observe_event(event)
            if len(self._buffer) > USAGE_BODY_LIMIT_BYTES:
                # A stream with no event boundary in 8 MiB is malformed or
                # not SSE at all. Stop holding it: the relay is unaffected
                # (these bytes are already gone), and the row will simply say
                # what it had.
                self._over_limit = True
                self._buffer = b""
            return
        if self._over_limit:
            return
        room = USAGE_BODY_LIMIT_BYTES - self._buffered_bytes
        if len(chunk) > room:
            self._over_limit = True
            self._buffer = b""
            return
        self._buffer += chunk
        self._buffered_bytes += len(chunk)

    def close(self) -> None:
        """No more bytes are coming. Reads whatever the tail still holds.

        The leftover after the final split is read too. An event whose closing
        blank line never arrived is indistinguishable, byte for byte, from one
        whose JSON is still arriving — and the two are told apart by simply
        trying: a truncated document does not parse, so a genuinely cut stream
        contributes nothing, while a ``message_delta`` that lost only its
        terminator still reports the output tokens it carried. Those are the
        tokens the user was charged for either way.
        """
        if self._stream:
            events, self._buffer = split_sse_events(self._buffer, final=True)
            for event in events:
                self._observe_event(event)
            if self._buffer:
                self._observe_event(self._buffer)
            self._buffer = b""
            return
        if self._over_limit or not self._buffer:
            self._buffer = b""
            return
        raw, self._buffer = self._buffer, b""
        self.observe_body(raw)

    def observe_body(self, raw: bytes) -> None:
        """Read the ``usage`` of a body somebody else already buffered.

        The vendor-JSON relay path holds the whole response to rewrite tool
        ids in it, so handing those bytes straight here costs nothing and
        avoids a second copy of the same body.
        """
        try:
            payload = json.loads(raw) if raw else None
        except (ValueError, RecursionError):
            return
        if isinstance(payload, dict):
            # A non-streamed body IS the final word by construction: there is
            # no later event that could revise it.
            model = reported_model_id(payload)
            if model is not None:
                self._reported_model = model
            if self._merge(usage_block(payload)):
                self._final_seen = True

    # ── merge ────────────────────────────────────────────────────────────
    def _observe_event(self, raw: bytes) -> None:
        payload = event_payload(raw)
        if payload is None:
            return
        # Issue 9: capture the reported model wherever the event carries it —
        # ``message_start`` nests it in ``message``, some vendors repeat it at
        # the top of the delta. Last non-empty one wins.
        model = reported_model_id(payload)
        if model is not None:
            self._reported_model = model
        if self._merge(usage_block(payload)):
            # ``message_delta`` is where BOTH upstreams state the final
            # figures — Anthropic's final ``output_tokens``, the vendor's
            # everything. Its arrival is therefore the only evidence in the
            # stream that this row is the last word rather than a snapshot,
            # and it is what :attr:`complete` needs beyond the field census:
            # ``message_start`` alone reports all four fields for Anthropic,
            # so a census on its own calls a stream that died mid-answer
            # complete.
            if payload.get("type") == "message_delta":
                self._final_seen = True

    def _merge(self, usage: Optional[Mapping[str, Any]]) -> bool:
        """Merge one usage block. True when it carried at least one count."""
        if usage is None:
            return False
        merged = False
        for field_name in USAGE_FIELDS:
            value = _as_count(usage.get(field_name))
            if value is None:
                continue
            self._seen.add(field_name)
            merged = True
            if value == 0 and self._values.get(field_name):
                # The vendor that zeroes ``message_start`` and the API version
                # that repeats input fields in ``message_delta`` need opposite
                # things from a naive last-wins; this is the one rule that
                # serves both.
                continue
            self._values[field_name] = value
        return merged

    # ── output ───────────────────────────────────────────────────────────
    @property
    def complete(self) -> bool:
        """Is this row the LAST WORD on the turn's usage?

        Two conditions, and the second is the one a field census alone
        misses. Every field must have been reported at least once — and
        since v0.2.102 (G2) that census runs on the bytes the CLIENT
        received, which carry the gateway's cache-field completion: a cache
        field the vendor left unstated is present as an explicit 0
        (:func:`model_router.tool_ids.complete_cache_fields`), so a vendor
        whose cache model simply has no creation half no longer reads
        "incomplete" forever — the 0 is what the client was told, and this
        accumulator's covenant is to record the client's view. The value
        merge still cannot be poisoned by those zeros (a later positive
        replaces an earlier zero), so the FIGURES stay the vendor's own.
        AND the response must have stated its final usage: a
        non-streamed body always has, a stream has once ``message_delta``
        arrives.

        Without the second condition an Anthropic stream that died halfway
        would read complete, because ``message_start`` alone reports all four
        fields. That is exactly the case a context monitor must be able to
        distrust, so it is exactly the case this flag exists to mark.
        """
        return self._final_seen and all(
            field_name in self._seen for field_name in USAGE_FIELDS
        )

    def totals(self) -> "UsageTotals":
        """The merged counts, with unseen fields at zero.

        Returned as a :class:`UsageTotals`: still the plain
        ``dict[str, int]`` every consumer has always read (unseen fields are
        zero here), but carrying ``reported`` — the fields the response
        actually stated — so :func:`access_extra` can dash the ones it never
        sent instead of printing a default zero as if it were an observation.
        """
        return UsageTotals(
            {name: self._values.get(name, 0) for name in USAGE_FIELDS},
            frozenset(self._seen),
        )

    @property
    def saw_anything(self) -> bool:
        return bool(self._seen)

    @property
    def reported_model(self) -> Optional[str]:
        """The ``model`` id this response reported, or ``None`` for silence.

        Issue 9's echo assertion compares this against the forwarded id at
        the terminal ``access`` point in :mod:`model_router.server`. ``None``
        means no event or body carried the field — which is NOT a mismatch,
        for the same reason an unreported token count is not zero.
        """
        return self._reported_model


@dataclass(frozen=True)
class UsageRecord:
    """One completed request, as the ledger stores it.

    Frozen because a row is an observation: something that mutated after being
    handed to the writer would make the JSONL and the ``/usage`` snapshot
    disagree about the same request.

    Two windows, deliberately, and they answer different questions.
    ``window_client`` is what the CLIENT budgeted, detected from the id it
    asked for (an ``[1m]`` suffix, :func:`client_window`), from the
    ``anthropic-beta`` header it sent (a ``context-1m`` token — the spelling
    Claude Code actually uses on ordinary traffic, since it resolves the
    suffix itself and signals the window with the header; see
    :mod:`model_router.routing`'s docstring) or — v0.2.102, X1, first-party
    routes only — derived from the context table when neither signal is
    present, because the client budgets 1M for 1M-native first-party models
    without saying so on the wire. The header and table halves are threaded
    in as ``one_m_client`` / ``one_m_table`` by the caller, because this
    module never sees a request. ``window_actual`` is what the model really
    has, per :func:`model_router.catalog.resolve_window`. When they disagree
    the client is compacting at the wrong point, and ``pct_client`` versus
    ``pct_actual`` is that disagreement in one line.
    """

    ts: str
    session: Optional[str]
    agent: Optional[str]
    parent_agent: Optional[str]
    requested: str
    route: str
    forward: str
    stream: bool
    status: int
    input_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int
    output_tokens: int
    #: What the model was GIVEN this turn: fresh input plus both cache halves.
    context_tokens: int
    #: What the NEXT turn carries — this turn's input plus its output. The
    #: number a context monitor actually wants: it is the floor on the next
    #: request's ``context_tokens``.
    context_after: int
    window_client: int
    window_actual: Optional[int]
    #: Which step of the catalog resolver answered ``window_actual``.
    window_source: str
    pct_client: Optional[float]
    pct_actual: Optional[float]
    usage_complete: bool
    #: The request's own body size in BYTES (0 when the body was a consumed
    #: stream and could not be measured). Paired with ``context_tokens`` it
    #: is the context guard's CALIBRATION — how token-dense this chat's
    #: bodies are — read through :meth:`UsageLedger.token_ratio`. It rides
    #: the same record rather than a parallel store so the calibration, the
    #: floor and the row can never disagree about which turn they describe.
    request_bytes: int = 0
    #: v0.2.102 (A4/F2, OD-9): the rung this request ESCAPED, when the owner's
    #: fallback ladder served it — ``"<route label>:<forward model>"`` of the
    #: route whose qualifying refusal triggered the fallback. R15: no hidden
    #: remaps — ``requested`` stays the id the client asked for, ``forward``
    #: names the model that actually answered, and this field says the two
    #: differ because of a fallback (and from where). Empty on every ordinary
    #: row, so its absence means "no fallback", never "unknown".
    fallback_from: str = ""
    #: v0.2.102 (register item 2026-10-10): the effort selector this request
    #: carried, both directions. ``effort_requested`` is what the CLIENT sent
    #: (``output_config.effort``, or the older ``thinking.budget_tokens`` as
    #: ``budget_tokens=<n>``); ``effort_forwarded`` is what the gateway sent
    #: UPSTREAM after its per-vendor translation
    #: (:func:`model_router.effort.translate_effort`) and the other shaping
    #: passes. ``None`` — stored as ``null`` — when the payload carries no
    #: selector or was never parsed (over-buffer / unparseable bodies): absent
    #: is an observation, never a guess. Read through the ONE reader
    #: :func:`model_router.effort.requested_effort`, on both sides, so the
    #: pair can only disagree through a rewrite the gateway actually made.
    effort_requested: Optional[str] = None
    effort_forwarded: Optional[str] = None
    #: v0.2.105 (CL-4): the client's ``x-claude-code-compaction`` header, as
    #: sent (Claude Code 2.1.273+ marks its summarisation requests with it).
    #: ``None`` — stored as ``null`` — when the request carried no such header,
    #: which is every ordinary turn; the '' spelling is a header that was
    #: PRESENT and blank, and is recorded rather than folded into the null.
    #: Attribution only: nothing in the gateway branches on it, and its value
    #: is a client-supplied token bounded by
    #: :func:`read_compaction_header`, never a body.
    compaction: Optional[str] = None
    #: v0.2.105: the Claude account whose login served this request
    #: (``model_router.accounts``); ``None`` on a vendor route, where no
    #: Claude account answers. A row written before the field existed reads
    #: as ``primary`` on a first-party route.
    account: Optional[str] = None
    #: ``header`` (the project chose it) or ``default``.
    account_source: Optional[str] = None
    #: Why the request was served by a fallback account (``None`` when it
    #: was not): ``not_registered``, ``malformed_header``,
    #: ``registry_unreadable``, or the login state (``absent``/``expired``/
    #: ``unreadable``). The access line carries the same word.
    account_fallback: Optional[str] = None
    #: v0.2.111: the secret NAME of the vendor key that served this request —
    #: never the key, never a prefix of it. ``None`` unless the vendor has a
    #: key-name entry (``vco_lib.gateway_vendor_keys``); a vendor without one
    #: writes ``null`` here, exactly as every row before the field existed.
    vendor_key: Optional[str] = None
    #: ``true`` when that key is not the entry's primary (it served as a
    #: fallback); ``None`` otherwise.
    vendor_key_fallback: Optional[bool] = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))


def _pct(used: int, window: Optional[int]) -> Optional[float]:
    """``used`` as a percentage of ``window``, 1 dp — ``None`` when unknown.

    ``None`` rather than ``0.0`` for an unknown window: a context monitor that
    reported 0% for "I do not know how big this model is" would read as
    "plenty of room left", which is the one wrong answer that costs the user
    something.
    """
    if not window or window <= 0:
        return None
    return round(used * 100.0 / window, 1)


def client_window(requested: str) -> int:
    """The window the CLIENT budgets for ``requested``. See :data:`CLIENT_WINDOW_1M`."""
    return (
        CLIENT_WINDOW_1M
        if requested.endswith(ONE_M_SUFFIX)
        else CLIENT_WINDOW_DEFAULT
    )


def build_record(
    *,
    session: Optional[str],
    agent: Optional[str],
    parent_agent: Optional[str],
    requested: str,
    route: str,
    forward: str,
    stream: bool,
    status: int,
    totals: Mapping[str, int],
    usage_complete: bool,
    window_actual: Optional[int],
    window_source: str,
    now: Optional[datetime] = None,
    one_m_client: bool = False,
    one_m_table: bool = False,
    request_bytes: int = 0,
    fallback_from: str = "",
    effort_requested: Optional[str] = None,
    effort_forwarded: Optional[str] = None,
    compaction: Optional[str] = None,
    account: Optional[str] = None,
    account_source: Optional[str] = None,
    account_fallback: Optional[str] = None,
    vendor_key: Optional[str] = None,
    vendor_key_fallback: Optional[bool] = None,
) -> UsageRecord:
    """Assemble one row. Pure — no clock unless the caller declines to pass one.

    ``one_m_client`` is the half of the client-window detection this module
    cannot derive from ``requested``: the INCOMING request's ``anthropic-beta``
    header carried a ``context-1m`` token. It only ever WIDENS the window to
    :data:`CLIENT_WINDOW_1M` — :func:`client_window` still answers the
    suffix half — so the two detections are one OR and cannot contradict.

    ``one_m_table`` (v0.2.102, X1) is the third detection, for the case the
    first two are blind to: Claude Code sends NEITHER the suffix nor the
    beta for a first-party 1M-native model (``claude-opus-5-5``) yet budgets
    1M against it — a session reached 791K while every row recorded
    ``window_client: 200000``. The caller computes it from the context
    table (a cited row whose flag or window says 1M), on the FIRST-PARTY
    route only: behind a custom base URL the client budgets a vendor id at
    200K unless it carries the suffix, whatever the model's real window is,
    so the table may never widen a vendor route's row. Like
    ``one_m_client`` it only ever widens: a table row saying 200K, or no
    row, keeps :data:`CLIENT_WINDOW_DEFAULT`.
    """
    moment = now or datetime.now(timezone.utc)
    input_tokens = int(totals.get("input_tokens", 0))
    cache_creation = int(totals.get("cache_creation_input_tokens", 0))
    cache_read = int(totals.get("cache_read_input_tokens", 0))
    output_tokens = int(totals.get("output_tokens", 0))
    context_tokens = input_tokens + cache_creation + cache_read
    context_after = context_tokens + output_tokens
    window_c = (
        CLIENT_WINDOW_1M
        if one_m_client or one_m_table
        else client_window(requested)
    )
    return UsageRecord(
        ts=moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        session=session,
        agent=agent,
        parent_agent=parent_agent,
        requested=requested,
        route=route,
        forward=forward,
        stream=stream,
        status=status,
        input_tokens=input_tokens,
        cache_creation_input_tokens=cache_creation,
        cache_read_input_tokens=cache_read,
        output_tokens=output_tokens,
        context_tokens=context_tokens,
        context_after=context_after,
        window_client=window_c,
        window_actual=window_actual,
        window_source=window_source,
        pct_client=_pct(context_after, window_c),
        pct_actual=_pct(context_after, window_actual),
        usage_complete=usage_complete,
        request_bytes=max(0, int(request_bytes)),
        fallback_from=str(fallback_from or ""),
        effort_requested=effort_requested,
        effort_forwarded=effort_forwarded,
        compaction=compaction,
        account=account,
        account_source=account_source,
        account_fallback=account_fallback,
        vendor_key=vendor_key,
        vendor_key_fallback=vendor_key_fallback,
    )


def access_extra(totals: Mapping[str, int], *, seen: bool) -> str:
    """The usage fields appended to the access line, in ONE shape.

    ``-`` for a field the response never reported, because a zero and a
    silence are different observations and the log is the place that has to
    keep telling them apart. :meth:`UsageAccumulator.totals` says which fields
    those are: the :class:`UsageTotals` it returns carries ``reported``, the
    set of fields the response actually stated — INCLUDING an explicit zero,
    which is a reading and is printed as ``0``. ``ctx`` is the sum of the
    reported context fields only, and ``-`` when none of them was reported.

    A plain mapping from a caller that has only numbers carries no per-field
    provenance, so it falls back to the historical rule: a field counts as
    reported when it is present and non-null, and an empty/``seen=False``
    mapping dashes the whole group.
    """
    reported = getattr(totals, "reported", None)
    if reported is None:
        reported = (
            {name for name in USAGE_FIELDS if totals.get(name) is not None}
            if seen
            else frozenset()
        )

    def show(name: str) -> str:
        if name not in reported:
            return "-"
        value = totals.get(name)
        return "-" if value is None else str(value)

    context_fields = (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    )
    context = (
        str(sum(totals.get(name, 0) for name in context_fields))
        if any(name in reported for name in context_fields)
        else "-"
    )
    return (
        f"in={show('input_tokens')} "
        f"cache_c={show('cache_creation_input_tokens')} "
        f"cache_r={show('cache_read_input_tokens')} "
        f"out={show('output_tokens')} "
        f"ctx={context}"
    )


def effort_extra(
    effort_requested: Optional[str], effort_forwarded: Optional[str],
) -> str:
    """The effort pair on the access line, in ONE shape (v0.2.102).

    ``effort_req=<value|-> effort_fwd=<value|->`` — both fields always
    present on a proxied line, for the same reason :func:`access_extra`
    always prints its five: an absent field could not be told apart from a
    counter that never ran, and ``-`` is the honest spelling of "this
    request carried no effort selector" (or its body was never parsed — the
    over-buffer and unparseable paths, where neither value is known). The
    ``budget_tokens=<n>`` spelling is the older client build's selector, so
    a value that is not one of :data:`model_router.effort.EFFORT_VALUES` is
    still an observation, never a formatting error.
    """
    return (
        f"effort_req={effort_requested or '-'} "
        f"effort_fwd={effort_forwarded or '-'}"
    )


# ── count_tokens: never worse than native ────────────────────────────────
def count_tokens_estimate(
    payload: Optional[Mapping[str, Any]] = None,
    *,
    raw: Optional[bytes] = None,
) -> Optional[int]:
    """A bytes/4 floor for the countable content of a request, or ``None``.

    ``None`` means "there is nothing to count" — no ``messages`` and no
    ``system`` — and in that case a vendor's zero is the right answer and is
    relayed. Everything else gets at least 1: a request carrying content
    cannot cost zero tokens, and an endpoint that says so is telling the
    client something the client's own fallback would have contradicted.

    Two ways to measure the SAME floor, and the caller picks the cheap one.
    ``raw`` is the request body EXACTLY as the client sent it, which the
    request path already holds: ``len(raw) / ESTIMATE_BYTES_PER_TOKEN`` is
    the floor without re-serialising the parsed conversation, so a streamed
    multi-MB transcript is never ``json.dumps``-ed on the event loop for it.
    It measures the WHOLE body — tools, model id, sampling params included —
    and so is a slightly HIGHER floor than the ``messages`` + ``system``
    serialisation below; that is the correct direction for a floor, and the
    client's own fallback counts the whole request too. Without ``raw`` (the
    unit-test and count-body path) only ``messages`` and ``system`` are
    serialised explicitly, and tools, metadata and sampling parameters stay
    out of it so this remains "a floor the client already trusts" rather than
    a competing estimate.
    """
    if not isinstance(payload, Mapping):
        return None
    countable: dict[str, Any] = {}
    for key in ("messages", "system"):
        value = payload.get(key)
        if value:
            countable[key] = value
    if not countable:
        return None
    if raw is not None:
        size = len(raw)
    else:
        size = len(
            json.dumps(countable, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8",
            )
        )
    return max(1, math.ceil(size / ESTIMATE_BYTES_PER_TOKEN))


def guard_count_tokens(
    body: Any, estimate: Optional[int],
) -> "tuple[Any, bool]":
    """Label a vendor ``count_tokens`` answer; substitute a zero for ``estimate``.

    The incident this closes is measured, not hypothetical: on one shipped
    vendor's Anthropic-compatible endpoint, ``count_tokens`` answers
    ``{"input_tokens": 0}`` deterministically for a body the client would
    itself have estimated at a dozen tokens, while a sibling model on the same
    endpoint answers a real figure. A zero is WORSE than native — Claude Code
    falls back to a character estimate when an endpoint has no counter at all,
    so relaying the zero replaces a usable guess with a number that says the
    conversation is empty. That is the proxy invariant ("never worse than
    native") breaking, so the gateway answers with the same estimate the
    client would have made and says so in the body.

    Returns ``(body, substituted)``. Non-2xx bodies and first-party answers
    never reach here; a body that is not an object is returned untouched,
    because a shape this function does not understand is not one it may label.
    """
    if not isinstance(body, dict):
        return body, False
    reported = _as_count(body.get("input_tokens"))
    if reported is None:
        # The endpoint answered something that is not a token count. Relaying
        # it unlabelled is right: the label is a claim about a number, and
        # there is no number.
        return body, False
    if reported > 0 or estimate is None:
        patched = dict(body)
        patched[COUNT_SOURCE_FIELD] = COUNT_SOURCE_VENDOR
        return patched, False
    patched = dict(body)
    patched["input_tokens"] = estimate
    patched[COUNT_SOURCE_FIELD] = COUNT_SOURCE_ESTIMATE
    return patched, True


def note_count_substitution(vendor_id: str, model: str) -> bool:
    """Log the substitution ONCE per vendor+model. True when this call logged.

    Claude Code calls ``count_tokens`` before most turns, so an unconditional
    warning would be one log line per keystroke-scale interaction for as long
    as the model is selected.
    """
    from .catalog import _log_once

    return _log_once(
        LOG_ONCE_COUNT_SUBSTITUTION,
        (vendor_id, model),
        logging.WARNING,
        "model-gateway: %s answered count_tokens with 0 input tokens for %s on "
        "a non-empty body; substituting the gateway's own bytes/%d estimate so "
        "the client is not told its conversation is empty. Further "
        "substitutions for this model are not logged.",
        vendor_id, model, ESTIMATE_BYTES_PER_TOKEN,
        logger_=logger,
    )


# ── the ledger ───────────────────────────────────────────────────────────
def _metrics_dir() -> Optional[Path]:
    """VCO's one metrics home, or ``None`` when it cannot be resolved.

    Imported lazily, like :func:`model_router.secrets._default_getter`, for the
    reason the packaging test pins: this module must import in a venv holding
    only the ``model_router`` wheel, and ``vco_lib`` is not in it.

    An ``ImportError`` here means a BROKEN install rather than a supported
    configuration — every path that starts this daemon puts ``vco_lib`` in the
    same venv — so it is reported loudly, ONCE. It is not, however, allowed to
    take a request down: this is a context monitor, and a proxy that refused
    to proxy because it could not open its own logbook would be the worse
    failure by far. ``$VCT_STATE_DIR`` still answers if it is set, which is
    what makes the degraded state recoverable without a reinstall.

    There is deliberately no inline ``~/.vct`` reconstruction here: that
    resolver has ONE home (``vco_lib.paths.vct_root_dir``) and
    ``tests/test_vct_root_dir_consolidation.py`` enforces it.
    """
    global _METRICS_DIR_WARNED
    try:
        from vco_lib.paths import vct_metrics_dir  # noqa: PLC0415 — deliberate

        return vct_metrics_dir()
    except ImportError:
        custom = os.environ.get("VCT_STATE_DIR", "").strip()
        if custom:
            return Path(custom) / "metrics"
        if not _METRICS_DIR_WARNED:
            _METRICS_DIR_WARNED = True
            logger.warning(
                "model-gateway: vco_lib is not importable, so the usage "
                "ledger has no home and token accounting is OFF for this "
                "process. That is a broken install — reinstall, or set "
                "$VCT_STATE_DIR to choose a state root. Proxying is "
                "unaffected.",
            )
        return None


class UsageLedger:
    """Append-only JSONL of completed requests, plus the last row per chat.

    Three properties the caller relies on:

    * **it never raises into a handler.** :meth:`submit` catches everything;
      the append itself runs on the loop's executor and its failure is logged
      by the done-callback, not by the request;
    * **it is bounded in both directions.** Past :data:`LEDGER_MAX_BYTES` the
      file is truncated to its newest rows by
      :func:`vco_lib.atomic.rotate_tail_lines` — one file, no generations, the
      recent history kept; the in-memory map is LRU-capped at
      :data:`LEDGER_SESSIONS`, so a daemon with a year of uptime holds the
      same amount either way;
    * **the in-memory view is truthful IMMEDIATELY.** ``/usage`` answers from
      the map, which :meth:`submit` updates synchronously, so a monitor polling
      right after a turn never sees a stale chat because a disk write is still
      queued. ``rows_written`` counts rows that actually reached the file,
      which is the opposite convention and the honest one for a field whose
      whole job is to say whether the file has them.
    """

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        max_bytes: int = LEDGER_MAX_BYTES,
        max_sessions: int = LEDGER_SESSIONS,
    ) -> None:
        self._explicit_path = path
        self._resolved: Optional[Path] = path
        self._resolve_attempted = path is not None
        self._max_bytes = max_bytes
        self._max_sessions = max_sessions
        self._lock = threading.Lock()
        self._rows_written = 0
        self._last_write_ts: Optional[str] = None
        self._dropped = 0
        self._rotation_warned = False
        self._last_by_session: "OrderedDict[str, UsageRecord]" = OrderedDict()
        #: Last row per ``(session, agent)`` identity, for
        #: :meth:`context_floor`. A SECOND index rather than a second scan:
        #: the floor must match BOTH halves exactly, and the per-chat map
        #: holds one row per chat (last submit wins, any agent), so it cannot
        #: answer "this agent's row" once a sibling has written. LRU-capped
        #: like the per-chat map, by the same count.
        self._last_by_identity: (
            "OrderedDict[tuple[str, Optional[str]], UsageRecord]"
        ) = OrderedDict()
        #: Last guard-refused body size per identity, for the guard's
        #: stand-down (:meth:`guard_stands_down`). Bounded by the SAME
        #: ``max_sessions`` LRU cap as the row maps — a daemon that outlives
        #: its chats must not grow an unbounded refusal memory either.
        self._guard_refusals: (
            "OrderedDict[tuple[str, Optional[str]], int]"
        ) = OrderedDict()
        self._pending: set = set()

    # ── paths ────────────────────────────────────────────────────────────
    @property
    def path(self) -> Optional[Path]:
        """Where rows land, or ``None`` when no metrics home could be found.

        Resolved once and remembered, including the ``None``: the answer is a
        property of the install, and re-deriving it per request would repeat
        the import failure (and its warning) on every turn.
        """
        if not self._resolve_attempted:
            self._resolve_attempted = True
            home = _metrics_dir()
            self._resolved = None if home is None else home / LEDGER_BASENAME
        return self._resolved

    # ── writing ──────────────────────────────────────────────────────────
    def submit(self, record: UsageRecord, *, loop: Any = None) -> None:
        """Record ``record`` now, append it soon. Never raises, ever.

        ``loop`` is the running event loop when there is one. Without it — a
        unit test, a synchronous caller — the append happens inline, which is
        the same work on the same thread and is only unacceptable on the
        request path.
        """
        try:
            self._remember(record)
            if loop is None:
                self._append(record)
                return
            future = loop.run_in_executor(None, self._append, record)
            self._pending.add(future)
            future.add_done_callback(self._settled)
        except Exception:  # noqa: BLE001 — a monitor may never break a relay
            logger.exception(
                "model-gateway: usage ledger failed; continuing without it",
            )

    def _settled(self, future: Any) -> None:
        self._pending.discard(future)
        try:
            future.result()
        except Exception:  # noqa: BLE001 — see submit()
            logger.exception("model-gateway: usage ledger write failed")

    async def drain(self) -> None:
        """Wait for queued appends. Used at shutdown and by the tests."""
        import asyncio  # noqa: PLC0415 — only this method needs a loop

        while self._pending:
            pending = list(self._pending)
            await asyncio.gather(*pending, return_exceptions=True)
            self._pending.difference_update(pending)

    def _remember(self, record: UsageRecord) -> None:
        if record.session is None:
            # A request with no session header still reaches the FILE — it is
            # a real turn and its tokens are real. It is absent from the
            # per-chat map because that map is keyed by chat, and "no chat"
            # is not a key: bucketing every such request under one synthetic
            # id would merge unrelated callers into a fictional conversation.
            return
        with self._lock:
            self._last_by_session.pop(record.session, None)
            self._last_by_session[record.session] = record
            while len(self._last_by_session) > self._max_sessions:
                self._last_by_session.popitem(last=False)
            identity = (record.session, record.agent)
            self._last_by_identity.pop(identity, None)
            self._last_by_identity[identity] = record
            while len(self._last_by_identity) > self._max_sessions:
                self._last_by_identity.popitem(last=False)

    def _append(self, record: UsageRecord) -> None:
        target = self.path
        if target is None:
            return
        line = record.to_json() + "\n"
        with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed(target)
            # Text mode with an explicit encoding and newline: on Windows the
            # default would translate the "\n" above into "\r\n" and every row
            # would carry a stray CR for a reader that splits on "\n".
            with open(target, "a", encoding="utf-8", newline="") as handle:
                handle.write(line)
            self._rows_written += 1
            self._last_write_ts = record.ts

    def _rotate_if_needed(self, target: Path) -> None:
        """Keep the newest :meth:`_keep_lines` rows, drop the rest. One file.

        The truncation is :func:`vco_lib.atomic.rotate_tail_lines`, which is
        the HOME for "shrink an append-only log to its tail, atomically" —
        `~/.vct/logs` and the resolver-warning logs already rotate through it.
        A second implementation here would be a second place deciding what
        data to DISCARD, which is the one kind of routine that must not drift.

        ``in_place=False`` (the default) is correct for this caller: every
        append opens and closes the file, so no descriptor outlives the
        rotation and the inode swap costs nothing — and the atomic replace
        leaves no window in which a reader sees a half-written log. The
        ``in_place=True`` case exists for a process that holds the file open,
        which this one never does.

        Soft-fail throughout, including the import: rotation is housekeeping
        and the ROW is the point. ``rotate_tail_lines`` already answers
        ``False`` rather than raising on any ``OSError``.
        """
        try:
            from vco_lib.atomic import (  # noqa: PLC0415 — deliberate, see _metrics_dir
                rotate_tail_lines,
            )
        except ImportError:
            self._warn_no_rotation()
            return
        rotate_tail_lines(
            target,
            max_bytes=self._max_bytes,
            keep_lines=self._keep_lines(),
            in_place=False,
        )

    def _keep_lines(self) -> int:
        """How many rows survive a rotation. See :data:`LEDGER_KEEP_FRACTION`.

        A LINE count, because that is what the shared rotator takes, derived
        from the byte cap through the measured row size. At least one: a cap
        smaller than a single row still has to leave the newest row readable,
        and a ``keep_lines`` of zero would empty the file on every write.
        """
        return max(
            1, (self._max_bytes // LEDGER_KEEP_FRACTION) // LEDGER_ROW_BYTES,
        )

    def _warn_no_rotation(self) -> None:
        """Say ONCE that the ledger will grow unbounded, and why."""
        if self._rotation_warned:
            return
        self._rotation_warned = True
        logger.warning(
            "model-gateway: vco_lib is not importable, so the usage ledger at "
            "%s cannot be rotated and will grow without bound. That is a "
            "broken install — reinstall. Rows are still being written and "
            "proxying is unaffected.",
            self.path,
        )

    # ── reading ──────────────────────────────────────────────────────────
    @property
    def rows_written(self) -> int:
        with self._lock:
            return self._rows_written

    @property
    def last_write_ts(self) -> Optional[str]:
        with self._lock:
            return self._last_write_ts

    def sessions(
        self, only: Optional[str] = None,
    ) -> "dict[str, dict[str, Any]]":
        """The last row per chat, newest last. ``only`` filters to one chat."""
        with self._lock:
            items: Iterable[tuple[str, UsageRecord]] = list(
                self._last_by_session.items(),
            )
        return {
            key: asdict(record)
            for key, record in items
            if only is None or key == only
        }

    def agent_rows(self) -> "list[dict[str, Any]]":
        """One compact attribution row per (session, agent) identity.

        The v0.2.102 (G3) answer to the harness's agents-GUI row showing the
        SESSION model for every lane (anthropics/claude-code#93324): each
        entry names the model that actually ANSWERED this identity's last
        turn — ``forward``, with ``fallback_from`` beside it when the
        owner's ladder served the turn (R15: no hidden remaps) — so a
        surface that cannot see the wire can still say which model did the
        work. ``agent`` is ``None`` for the main chat, which is an identity
        like any other.

        A PROJECTION of the same in-memory rows :meth:`sessions` serves,
        keyed by identity rather than by chat, and reduced to the fields
        attribution needs: who (session, agent), what answered (model,
        route, fallback_from) and when (at). Newest last, LRU-bounded with
        the rest of the ledger's memory. Reads the lock-protected map only;
        never touches the file.
        """
        with self._lock:
            items: Iterable[UsageRecord] = list(self._last_by_identity.values())
        return [
            {
                "session": record.session,
                "agent": record.agent,
                "parent_agent": record.parent_agent,
                "model": record.forward,
                "route": record.route,
                "fallback_from": record.fallback_from,
                "at": record.ts,
            }
            for record in items
        ]

    def context_floor(
        self, *, session: Optional[str], agent: Optional[str],
    ) -> Optional[int]:
        """The ledger floor for exactly this identity, or ``None``.

        A FLOOR, not a prediction: the matching record's ``context_after`` is
        what the next turn carries at MINIMUM (last turn's input plus its
        output), which is exactly the property the ``message_start`` usage
        fill needs — a positive figure that is never an overestimate of the
        conversation the request is continuing.

        The match is EXACT on BOTH halves of the identity: the session AND
        the agent, where ``None`` is a value like any other — a main-chat
        request (``agent is None``) matches only a row that also carried no
        agent. There is deliberately NO fallback: the per-chat map holds one
        row per chat (last submit wins, whatever agent wrote it), so a
        sibling subagent's newer turn would otherwise stand in for this one —
        and a forked conversation's size is not a floor for the main chat. A
        request with NO session has no conversation to key on, so it gets no
        ledger floor at all and the caller's own estimate applies.

        Cheap by construction: one ``(session, agent)`` lookup in the
        LRU-bounded index — no scan of the map and no file read. ``None``
        when nothing matches or the match is non-positive; the caller then
        falls back to its own estimate rather than inventing a number here.
        """
        if session is None:
            return None
        with self._lock:
            record = self._last_by_identity.get((session, agent))
        if record is None or record.context_after <= 0:
            return None
        return record.context_after

    def token_ratio(
        self, *, session: Optional[str], agent: Optional[str],
    ) -> Optional[float]:
        """This identity's tokens-per-byte calibration, or ``None``.

        The previous accepted turn's vendor-reported ``context_tokens``
        divided by that turn's ``request_bytes``, clamped to the
        :data:`TOKEN_RATIO_MIN`/:data:`TOKEN_RATIO_MAX` band. The context
        guard multiplies it by the CURRENT request's own body size to
        estimate that request — a DENSITY, not an absolute, so a compaction
        (whose request body shrinks with the conversation) shrinks the
        estimate on the very next request, which an absolute floor
        (``context_after``) cannot do: it only ever rises, because a refused
        request writes no record. Exact identity match, same rule as
        :meth:`context_floor`; ``None`` when nothing calibrated exists, and
        the caller falls back to its own estimate rather than guessing here.
        """
        if session is None:
            return None
        with self._lock:
            record = self._last_by_identity.get((session, agent))
        if record is None or record.request_bytes <= 0:
            return None
        if record.context_tokens <= 0:
            return None
        ratio = record.context_tokens / record.request_bytes
        return min(max(ratio, TOKEN_RATIO_MIN), TOKEN_RATIO_MAX)

    def note_guard_refusal(
        self, *, session: Optional[str], agent: Optional[str],
        body_bytes: int,
    ) -> None:
        """Record that the context guard REFUSED a body of this size.

        The guard's stand-down evidence: the NEXT request for this identity
        is compared against this size (:meth:`guard_stands_down`). Last
        refusal wins, LRU-bounded like the row maps.
        """
        if session is None:
            return
        with self._lock:
            self._guard_refusals.pop((session, agent), None)
            self._guard_refusals[(session, agent)] = max(0, int(body_bytes))
            while len(self._guard_refusals) > self._max_sessions:
                self._guard_refusals.popitem(last=False)

    def guard_stands_down(
        self, *, session: Optional[str], agent: Optional[str],
        body_bytes: int,
    ) -> bool:
        """Should the guard stand down for this body? CONSUMES the evidence.

        True when the PREVIOUS request for this identity was refused by the
        guard and this body is not at least
        ``1 - :data:`GUARD_STAND_DOWN_FRACTION`` smaller — the shape of the
        client's reactive compaction, which carries ≈ the refused history.
        Standing down forwards the request to the vendor, whose own overflow
        refusal is then translated into the envelope the client recovers
        from; a guard that refused its own recovery request would brick the
        session it exists to save (review batch-2 MEDIUM-2).

        The evidence is consumed either way, so "previous request" always
        means the immediately preceding one: a stand-down forwards, and a
        genuinely smaller body has simply moved on — a NEW refusal re-notes
        itself.
        """
        if session is None or body_bytes <= 0:
            return False
        with self._lock:
            refused_bytes = self._guard_refusals.pop((session, agent), None)
        if refused_bytes is None or refused_bytes <= 0:
            return False
        return body_bytes >= refused_bytes * GUARD_STAND_DOWN_FRACTION

    def health(self) -> "dict[str, Any]":
        """The ``/health`` block. Cached state only — never touches the disk."""
        target = self.path
        return {
            "path": str(target) if target is not None else None,
            "rows_written": self.rows_written,
            "last_write_ts": self.last_write_ts,
        }


#: Request headers that identify a chat. Read case-insensitively by the
#: caller (aiohttp's ``CIMultiDict`` does that for free); named here so the
#: three spellings live in one place rather than three string literals in a
#: handler.
SESSION_HEADER = "x-claude-code-session-id"
AGENT_HEADER = "x-claude-code-agent-id"
PARENT_AGENT_HEADER = "x-claude-code-parent-agent-id"
#: v0.2.105 (CL-4): Claude Code 2.1.273 sends this on the requests it spends
#: summarising a conversation. Recorded so compaction calls can be attributed
#: in the ledger — a row that says "this turn was a compaction" answers why a
#: chat's context jumped without any user turn having been long.
COMPACTION_HEADER = "x-claude-code-compaction"

#: Longest compaction-header value kept. The client's real spelling is a short
#: word; the cap exists because the value is client-controlled and lands in a
#: file, exactly like the ids in :func:`read_identity`.
_COMPACTION_MAX_CHARS = 64


def read_compaction_header(headers: Mapping[str, str]) -> Optional[str]:
    """The ``x-claude-code-compaction`` value, or ``None`` when the header is
    absent.

    THREE answers, not two, because they are three observations:
    ``None`` = the client did not mark this request as a compaction; ``""`` =
    it did, with a blank value; anything else = the value it sent. Only
    whitespace and length are normalised — the token is an observation, so it
    is not validated against a vocabulary the client is free to extend (a
    future ``"manual"`` must reach the ledger rather than be dropped as
    unknown). Control characters are stripped so a header can never carry a
    line break into a log-adjacent file.
    """
    raw = headers.get(COMPACTION_HEADER)
    if not isinstance(raw, str):
        return None
    value = "".join(ch for ch in raw if ch.isprintable()).strip()
    return value[:_COMPACTION_MAX_CHARS]

#: Longest id kept. Generous next to a UUID (36) and small next to anything
#: abusive — see :func:`read_identity` for why a cap exists at all.
_ID_MAX_CHARS = 200


def read_identity(
    headers: Mapping[str, str],
) -> "tuple[Optional[str], Optional[str], Optional[str]]":
    """``(session, agent, parent_agent)`` from the request headers.

    Empty is absent: a header present with a blank value identifies nothing,
    and recording ``""`` as a session id would collect every such request into
    one fictional chat.

    Values are LENGTH-CAPPED. They are client-controlled and they become keys
    in a bounded map and fields in a log-adjacent file; an id of a megabyte is
    not a session, and truncating it keeps the row readable while still
    separating chats (the client's own ids are UUIDs).
    """
    def read(name: str) -> Optional[str]:
        raw = headers.get(name)
        if not isinstance(raw, str):
            return None
        value = raw.strip()
        if not value:
            return None
        return value[:_ID_MAX_CHARS]

    return read(SESSION_HEADER), read(AGENT_HEADER), read(PARENT_AGENT_HEADER)


__all__ = [
    "AGENT_HEADER",
    "COMPACTION_HEADER",
    "CLIENT_WINDOW_1M",
    "CLIENT_WINDOW_DEFAULT",
    "COUNT_SOURCE_ESTIMATE",
    "GUARD_STAND_DOWN_FRACTION",
    "COUNT_SOURCE_FIELD",
    "COUNT_SOURCE_VENDOR",
    "LEDGER_BASENAME",
    "LEDGER_KEEP_FRACTION",
    "LEDGER_MAX_BYTES",
    "LEDGER_ROW_BYTES",
    "LEDGER_SESSIONS",
    "PARENT_AGENT_HEADER",
    "SESSION_HEADER",
    "TOKEN_RATIO_MAX",
    "TOKEN_RATIO_MIN",
    "USAGE_BODY_LIMIT_BYTES",
    "USAGE_FIELDS",
    "UsageAccumulator",
    "UsageLedger",
    "UsageRecord",
    "access_extra",
    "build_record",
    "client_window",
    "count_tokens_estimate",
    "effort_extra",
    "event_payload",
    "guard_count_tokens",
    "note_count_substitution",
    "read_compaction_header",
    "read_identity",
    "reported_model_id",
    "split_sse_events",
    "usage_block",
]
