# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The aiohttp application: one Anthropic-shaped endpoint, two model families.

Routes (each also served with a trailing slash — see :func:`_add_route`)::

    GET  /health                    liveness; no auth, no blocking work
    GET  /usage                     per-chat token accounting, newest row per
                                    chat (``?session=<id>`` filters to one)
    GET  /usage/windows             subscription usage windows per vendor,
                                    from cache (``?format=line`` = one line of
                                    text; :mod:`model_router.usage_windows`)
    GET  /vendor-keys?model=<id>    can this model's vendor key resolve?
                                    names only, never a value (v0.2.105)
    GET  /v1/models                 union catalog
    POST /v1/messages               proxied, streaming or not
    POST /v1/messages/count_tokens  proxied

Four failure modes were each paid for once during the field proving of this
design. Every one has a named test so it cannot come back.

1. **Match on the QUERY-STRIPPED path.** The client calls
   ``/v1/models?limit=…``. A route that compares the raw request target
   against ``"/v1/models"`` never matches, and the connection closes with no
   response at all — which the client reports as "issue with the selected
   model", with ZERO requests logged upstream. aiohttp routes on the path and
   ignores the query, which is the correct behaviour; the test
   ``test_models_served_with_query_string`` pins it so a future hand-rolled
   dispatcher cannot silently reintroduce it. Trailing slashes are registered
   explicitly for the same reason.
2. **REWRITE the model in the forwarded body.** Stripping the namespace in the
   router while forwarding the original bytes makes the upstream reject a
   model code it has never heard of. The body is re-encoded with the routed
   name; ``test_prefix_is_rewritten_in_forwarded_body`` reads the bytes the
   stub upstream actually received.
3. **Default ``anthropic-version``.** Claude Code always sends it; curl, a
   test and a minimal SDK do not, and both upstreams reject a request without
   it. Defaulting it turns a confusing relayed 400 into a working call.
4. **``/health`` does no blocking work.** No secret resolution, no subprocess,
   no upstream probe — a short-timeout health probe must not be able to break
   its own pipe. It reports cached state plus one ``stat`` of the credentials
   file.

Relay policy: upstream 4xx/5xx are relayed VERBATIM (status and body) so the
vendor's own error text reaches the user. Only four statuses are the
gateway's own: 401 (host token or Claude login), 400 (routing or an unreadable
body), 403 (non-loopback peer), 502/503 (upstream unreachable, or no vendor
key resolvable) — plus ONE documented exception, a quota refusal from a
vendor: a 402/429, or a 403 whose body carries quota evidence (a vendor that
answers "You've reached your 5-hour usage limit" with HTTP 403 — the shape
that used to be misread as a bad key and strike it). Whichever status carried
it, the refusal becomes a 429 naming the vendor (:mod:`model_router.quota`
has the incident that bought it). A 403 that says the PLAN has ended or does
not include the model becomes one too (:mod:`model_router.plan_holds`).

Bodies are otherwise not EDITED, with two exceptions, both in the same spirit
and both confined to a vendor route:

* the tool ids in the response are normalised (:mod:`model_router.tool_ids`),
  because a vendor's ``call_…`` id in a ``server_tool_use`` block kills every
  LATER Anthropic request in that session and the transcript is append-only,
  so relaying it faithfully is relaying a booby trap;
* a ``count_tokens`` answer of zero tokens for a conversation that plainly has
  some is replaced by the gateway's own estimate and LABELLED with where the
  number came from (:func:`model_router.usage.guard_count_tokens`). A zero
  there is worse than having no counter at all, because the client's own
  fallback would have been positive — the proxy invariant breaking in the one
  direction this daemon may not allow.

Neither edit is ever made to a first-party response: adding or changing a
field Anthropic did not send is itself "worse than native".

One body is READ without being edited: the ``usage`` block of every relayed
answer — see the usage policy below.

Body-size policy: **the gateway never refuses a request for its size.** A
proxy that answers what the upstream would have served is a failure the user
cannot route around, and this one was exactly that on 2026-09-09: aiohttp's
DEFAULT ``client_max_size`` is 1 MiB and this handler buffers the body (it
rewrites ids in it), so every ``POST /v1/messages`` of a conversation past
roughly 250K tokens of context — far less with images — came back 413 from the
gateway itself while the same conversation worked natively. Claude Code renders
ANY 413 as "Request too large (max 32MB). Accumulated images and attachments…",
so the daemon's own refusal read as the user's transcript being at fault.

Hence two decisions that must be read together. The application is built with
:data:`UNBOUNDED_CLIENT_MAX_SIZE`, so aiohttp imposes no ceiling at all; and
the id rewrite — which needs the whole body in memory — is bounded instead by
:data:`model_router.config.REWRITE_BUFFER_LIMIT_BYTES`. A body past that bound
is NOT parsed and NOT held: the buffered head is forwarded followed by the rest
of the client's stream, and whatever the upstream answers (200, or its own 413)
reaches the client verbatim. The ONE edit on that path is the model id literal,
spliced to the routed name because the ``claude-gw/`` namespace and the ``[1m]``
suffix are the gateway's own invention and no upstream knows them. The tool-id
repair is skipped; it is a repair, and the request is the point.

Logging policy: never a body (DEBUG-only for a quota refusal), never a
credential. ONE line per request in ONE shape —
``requested=… route=… forward=… status=… ms=… stream=…`` — where ``requested``
is what the CLIENT asked for. Every line a relayed request writes then carries
the turn's token counts in the same five fields,
``in=… cache_c=… cache_r=… out=… ctx=…``, with a ``-`` for anything the
response did not report: a zero and a silence are different observations and
the log is the place that has to keep telling them apart. That field is the one the field incident could
not answer: the gateway logged only the forwarded name, so a session that
silently changed models left no evidence of what had been selected.

"Every request" includes the ones refused at the door. A 401 used to return
before any line was written, which made an unauthenticated probe the single
terminal outcome the log was silent about — and it is the one a user asks
about ("the gateway is not answering me"). It is logged in the same shape,
rate-capped per peer (:data:`UNAUTHORISED_LOG_WINDOW_S`) because it is the
only line a caller WITHOUT the host token can cause.

Usage policy: every 2xx that REPORTS tokens is accounted, per chat, for EVERY
model — :mod:`model_router.usage` reads the ``usage`` block out of the bytes
already being relayed and writes one JSONL row. The chat is identified by the
``x-claude-code-session-id`` header, so two conversations and their subagents
separate without a body ever being opened for it. That accounting is for
CONTEXT, never for cost: nothing in this daemon prices a token.

Three consequences are deliberate. A response that reports NO usage (a 204, a
body in a shape this gateway does not read) gets its access line and no row —
a row of zeros in a context monitor reads as "this chat is empty", which is
the one wrong answer that costs the user something. ``count_tokens`` is never
accounted: it is a question about a conversation, not a turn in one. And a
non-2xx is logged only, because the tokens a refusal reports are not context.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import os
import time
from dataclasses import dataclass, replace as _dc_replace
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
)

import aiohttp
from aiohttp import web

from . import __version__
from . import provider_switch
from vco_lib.gateway_accounts import PRIMARY_ID as PRIMARY_ACCOUNT_ID
# One log line per record: the one home of the CR/LF/control-char rule.
from vco_lib.log_setup import log_safe as _log_safe
from vco_lib.retry_after import parse_retry_after

from .account_notices import AnswerReader, ToldTurn, carry_notices
from .accounts import AccountChoice, AccountService
from .auth import OAuthReader, OAuthState, host_token_stamp, token_matches
from .catalog import (
    USER_AGENT_HEADER,
    CatalogEntry,
    CatalogService,
    FamilyFloor,
    resolve_window,
    to_models_response,
    with_usage_labels,
)
from .config import (
    PICKER_USAGE_ON,
    SERVICE_NAME,
    GatewayConfig,
    context_guard_margin,
)
from .context_table import (
    ONE_M_WINDOW,
    ContextTable,
    ContextTableLoader,
    ModelContext,
    load_seed,
)
from .fileperms import OwnerOnlyState
from .quota import (
    CLASS_EXHAUSTED,
    CLIENT_QUOTA_STATUS,
    QUOTA_STATUSES,
    _find_reset_value,
    _reset_distance_s,
    classify_quota,
    exhausted_error_body,
    find_reset_hint,
    find_wait_hint,
    is_quota_refusal,
    quota_error_body,
    quota_evidence_fields,
)
from .model_family import parse_model_id
from .plan_holds import PlanHold, PlanHolds, plan_message, plan_status
from .quota_retry import QuotaRetryStreaks
from .routing import (
    Route,
    RouteError,
    fallback_route,
    route as route_model,
)
from .secrets import TRANSIENT_RETRY_S, KeyResult, VendorKeyResolver, default_hub_reviver
from .source_identity import source_sha as _package_source_sha
from .vendor_keys import VendorKeysLoader
from .usage_windows import (
    EXHAUSTED_READING_MAX_AGE_S,
    UsageWindows,
    Window,
    label_suffixes,
    render_line,
    session_fetcher,
)
from .usage import (
    ESTIMATE_BYTES_PER_TOKEN,
    UsageAccumulator,
    UsageLedger,
    access_extra,
    build_record,
    count_tokens_estimate,
    effort_extra,
    guard_count_tokens,
    note_count_substitution,
    read_compaction_header,
    read_identity,
)
from .vendors import (
    ANTHROPIC_FAMILY,
    DEFAULT_ANTHROPIC_VERSION,
    OAUTH_BETA,
    VENDORS,
    AnthropicFamily,
    Vendor,
    context_overflow_maximum,
    is_plan_refusal,
    validate_registry,
    vendor_display_name,
)
from .effort import requested_effort, translate_effort
from .tool_ids import (
    COMPACT_JSON,
    JSON_BUFFER_LIMIT_BYTES,
    BoundedIdMap,
    RepairStats,
    SseIdRewriter,
    complete_cache_fields,
    normalise_vendor_response,
    restore_vendor_ids,
    sanitise_for_anthropic,
    sanitise_for_vendor,
    unmark_thinking_signatures,
)

logger = logging.getLogger(__name__)

#: Digest of the package source THIS process was started from, taken once at
#: import (``model_router.source_identity``). Reported on ``/health`` so the
#: host can PROVE whether a running gateway is behind its checkout after an
#: update rewrote the editable install underneath it
#: (``vco_lib.gateway_freshness``). Computed here, not per request: hashing the
#: files at request time would hash the NEW files and report a stale daemon as
#: current, which is the one answer this exists to never give.
SOURCE_SHA: Optional[str] = _package_source_sha(Path(__file__).resolve().parent)

#: Request headers never forwarded upstream. ``authorization`` / ``x-api-key``
#: are dropped because the client presents the LOCAL host token there, and
#: forwarding it upstream would leak it to the vendor. ``accept-encoding`` is
#: dropped so the client library's own negotiation governs, keeping the relayed
#: bytes and the relayed headers consistent. ``content-encoding`` is dropped
#: for the mirror-image reason on the REQUEST: aiohttp has already
#: decompressed the body by the time it reaches the handler, so forwarding
#: the header would tell the upstream to gunzip plain JSON — a 400 that only
#: happens through the gateway.
_HOP_BY_HOP_REQUEST = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "authorization",
        "x-api-key",
        "accept-encoding",
        "content-encoding",
        # v0.2.105: the gateway's own account selector (``x-vco-account``,
        # :mod:`model_router.accounts`). It chooses a login HERE and means
        # nothing to any upstream, first-party or vendor.
        "x-vco-account",
    }
)

#: Response headers never relayed back. ``content-encoding``/``content-length``
#: are dropped because the client library decompresses for us, so the bytes we
#: write no longer match those headers.
_HOP_BY_HOP_RESPONSE = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "content-encoding",
    }
)

_STREAM_CHUNK_HINT = "event-stream"

#: The beta header that actually buys the 1M context window. The ``[1m]``
#: suffix on a model id is a CLIENT-side spelling (see
#: :func:`model_router.routing.route`); ``api.anthropic.com`` 404s on it and
#: reads the window off this header instead. Added only when the requested id
#: carried the suffix and the client did not send the header itself.
CONTEXT_1M_BETA = "context-1m-2025-08-07"

#: The prefix every spelling of the 1M beta shares, including future-dated
#: ones. How the client's OWN request for the window is recognised — both on
#: the forward path (does the gateway need to add the header?) and on the
#: ledger path (did the client BUDGET 1M this turn?), so the two never drift
#: into two different spellings of the same question.
CONTEXT_1M_BETA_MARKER = "context-1m"

#: Passed to aiohttp as the application's ``client_max_size``. Zero is
#: aiohttp's "no limit" (``web_request.BaseRequest.read`` guards the size
#: check with ``if self._client_max_size:``), and no limit is the correct
#: value here: the gateway must never be the party that refuses a request for
#: its size — see the body-size policy in this module's docstring. What the
#: gateway BUFFERS is bounded separately, by
#: :data:`model_router.config.REWRITE_BUFFER_LIMIT_BYTES`, and overrunning
#: that bound streams the request instead of refusing it.
#:
#: ``tests/test_v0294_gateway_body_limit.py`` pins the BEHAVIOUR, not just the
#: value: a body well past aiohttp's 1 MiB default is served end to end, so an
#: aiohttp release that gave 0 some other meaning fails there.
UNBOUNDED_CLIENT_MAX_SIZE = 0

#: The access-line field that says a request was served WITHOUT the id
#: rewrite because it outgrew the buffer. One spelling, in one place: it is
#: what an operator greps for after "why did this call carry a namespaced
#: model id upstream?".
REWRITE_BUFFER_NOTE = "note=body_over_rewrite_buffer"

#: What :func:`_guarded` returns when a rewrite raised, so the caller can
#: tell "the pass produced nothing" from "the pass is broken". A unique
#: object, not ``None``: empty ``bytes`` is an ordinary result from
#: :meth:`SseIdRewriter.feed` (it holds a partial event back), and conflating
#: the two would abandon the rewrite on every buffered chunk.
_ABANDON = object()

#: How much of an over-buffer body is walked for the routing fields. The
#: top-level ``model`` sits in the flat head of every request a client
#: actually sends, so this is generous; it is bounded at all because the walk
#: is a Python-level scan and the buffer it runs on can be tens of MiB.
HEAD_SCAN_BYTES = 64 * 1024

#: How much of a vendor's quota-refusal body is read before it is replaced.
#: Bounded because the body is never relayed — it exists here only to find a
#: reset hint and to be logged at DEBUG, and an unbounded read of a body we
#: are going to discard is a denial-of-service surface for free.
_QUOTA_BODY_PEEK_BYTES = 64 * 1024

#: How much of a vendor 401/403 body is HELD while classifying it (the body
#: IS relayed — :func:`_auth_rejection_response` — so an overflow is not
#: discarded but streamed verbatim past the bound; the limit bounds memory,
#: not the relay).
_AUTH_BODY_LIMIT_BYTES = 64 * 1024

#: Same hold-and-relay bound, for a vendor 4xx body that may need
#: TRANSLATING (a native context-overflow refusal on a streamed answer —
#: see :func:`_vendor_stream_error_response`). Its own constant rather than
#: a share of :data:`_AUTH_BODY_LIMIT_BYTES` for the same reason that one
#: has: the two bound different decisions, and the day one moves is not the
#: day the other does.
_VENDOR_ERROR_BODY_LIMIT_BYTES = 64 * 1024

#: The fallback ladder's retry-after threshold, in seconds (OD-9): a 429 that
#: carries ``retry-after`` at or below this is retried ONCE on the same rung
#: before the ladder falls back; one without a retry-after, or with a
#: quota-exhausted body, falls back immediately. Above the threshold the
#: window is too long to hold a chat request for, so it falls back too — the
#: reading of OD-9 that keeps the ladder what it is for (chat continuity),
#: recorded here rather than in the ruling. Env-tunable because the right
#: wait is a per-workload judgement, like the context guard's margin.
FALLBACK_RETRY_AFTER_MAX_DEFAULT_S = 30

#: The env var that overrides :data:`FALLBACK_RETRY_AFTER_MAX_DEFAULT_S`.
FALLBACK_RETRY_AFTER_MAX_ENV = "VCT_GATEWAY_FALLBACK_RETRY_AFTER_MAX_S"


def fallback_retry_after_max_s() -> float:
    """The ladder's retry-after threshold, in seconds. Never raises.

    An unset, non-numeric or non-positive value answers the default — a typo
    in the knob must not disable the same-rung retry (which a ``0`` would:
    every short rate limit would fall straight through to the next vendor).
    """
    from vco_lib.env_values import env_float  # noqa: PLC0415 — the one env-float reader

    return env_float(FALLBACK_RETRY_AFTER_MAX_ENV, FALLBACK_RETRY_AFTER_MAX_DEFAULT_S, above=0)


#: The two answers :func:`_ladder_verdict` can give.
LADDER_FALLBACK = "fallback"
LADDER_RETRY = "retry"


def _ladder_verdict(
    status: int,
    body: bytes,
    headers: "Mapping[str, str] | None",
) -> "tuple[str, Optional[float]]":
    """OD-9's trigger, as one decision for a quota-status answer.

    Returns ``(LADDER_FALLBACK, None)`` or ``(LADDER_RETRY, delay_s)``. The
    owner's rule (2026-10-07): fall back when the answer is a 429 WITHOUT a
    readable ``retry-after``, or with a quota-exhausted body; on a 429 WITH
    ``retry-after`` <= :func:`fallback_retry_after_max_s`, retry the same
    rung once and fall back if it refuses again (the "once" is the caller's
    recursion bound, not this function's). A window LONGER than the threshold
    also falls back — waiting it out is what the ladder exists to spare the
    chat. The evidence reading is :mod:`model_router.quota`'s, through the
    same helpers ``_quota_response`` uses, so the ladder and the substituted
    quota message can never disagree about what a vendor said. 402 is a
    balance condition and classifies exhausted, so it falls back with the
    rest.
    """
    if classify_quota(status, body, headers) == CLASS_EXHAUSTED:
        return LADDER_FALLBACK, None
    distance = _reset_distance_s(_find_reset_value(body, headers))
    # ``0 <=`` on purpose (batch-6 B-2): a ``retry-after: 0`` means "retry
    # immediately" — a free same-rung retry — and must not be read as
    # no-retry-after, which would spend the next rung's quota where the same
    # vendor offered to serve a moment later. A NEGATIVE distance (a reset
    # epoch already in the past) still falls back: it is not a delay the
    # vendor quoted for a retry.
    if distance is None or not 0 <= distance <= fallback_retry_after_max_s():
        return LADDER_FALLBACK, None
    return LADDER_RETRY, distance


#: What a GATEWAY-side 502 carries. Anthropic's SDKs read ``x-should-retry``
#: to decide whether a status is worth another attempt, and every 502 this
#: daemon writes is transient by construction — the upstream refused the
#: connection, or went quiet. Native sees a connection error there and
#: retries; without this header the same condition through the gateway is a
#: hard failure, which is the invariant ("never worse than native") breaking
#: on the most ordinary flake there is.
RETRYABLE_HEADERS = {"x-should-retry": "true"}

#: What a gateway-side 502 for an UNREACHABLE upstream (never connected:
#: DNS, refused, the connect bound) carries, on top of
#: :data:`RETRYABLE_HEADERS`. The gateway has already spent its bounded retry
#: window inside itself (see :func:`_acquire_upstream`) when it writes one of
#: these, so a client that retries immediately would just hit the same
#: outage; a short ``retry-after`` paces the one it is going to do anyway.
#: Clients that ignore it are no worse off than before. A failure after the
#: connection existed is not retried in the gateway and carries
#: :data:`RETRYABLE_HEADERS` only.
UPSTREAM_RETRY_AFTER_S = 5
RETRYABLE_502_HEADERS = {
    **RETRYABLE_HEADERS,
    "Retry-After": str(UPSTREAM_RETRY_AFTER_S),
}

#: What the FAIL-FAST quota answer carries (owner, 2026-12-21): a refusal the
#: gateway's own usage reading corroborates — the vendor's window is at 100 %
#: used and resets at a known time still ahead. It is still a 429
#: ``rate_limit_error`` (it IS a quota refusal; only the advice changes), but
#: ``x-should-retry`` says ``false``, the value the SDKs read BEFORE the
#: status, and there is deliberately NO ``Retry-After``: a 30-second one
#: reproduces the very loop this answer exists to end, and a long one would
#: park a client on a banner for hours. The reset time is in the message.
QUOTA_FAIL_FAST_HEADERS = {"x-should-retry": "false"}

#: First backoff between in-gateway retries of a transient pre-header
#: failure, doubling per attempt up to the cap. Sub-second start so a
#: one-failure blip costs the chat well under a second.
_UPSTREAM_RETRY_BACKOFF_S = 0.5
_UPSTREAM_RETRY_BACKOFF_CAP_S = 5.0

#: WP-6 review MAJOR-1/MINOR-1 caps. Auth strikes: one 401 is a blip,
#: three consecutive is a dead key (rotated/revoked) that must not keep
#: serving from the last-good store. Echo-log cap: ``forwarded`` is
#: client-controlled, so the triple edge-set is bounded like ``_id_maps``.
VENDOR_AUTH_STRIKE_LIMIT = 3
_ECHO_LOG_CAP = 256

#: v0.2.111 key fallback: why the upstream refused a key (the cooldown
#: reason, the ``key_refused=<name>:<verdict>`` access field).
KEY_REFUSED_EXHAUSTED = "exhausted"
KEY_REFUSED_INVALID = "invalid"
#: v0.2.113: the key is accepted, its plan does not cover the model.
KEY_REFUSED_PLAN = "plan"
#: How long a refused key cools when no reset time is known. An exhausted or
#: rate-limited key with no ``Retry-After`` and no known quota-window reset
#: is tried again after 5 minutes; a key the vendor REJECTS (401, key-level
#: 403) after 30 — a rejected key rarely heals by itself, and the user who
#: fixes it can switch to it at once from the launcher. Nothing cools longer
#: than 8 days (a weekly window plus a margin): every cooldown ends by itself.
KEY_COOLDOWN_EXHAUSTED_S = 300.0
KEY_COOLDOWN_INVALID_S = 1800.0
KEY_COOLDOWN_MAX_S = 8 * 86400.0


def _error_body(kind: str, message: str) -> dict:
    """Anthropic-shaped error envelope, so the client renders our text."""
    return {"type": "error", "error": {"type": kind, "message": message}}


def _json_error(
    status: int,
    kind: str,
    message: str,
    headers: Optional[Mapping[str, str]] = None,
) -> web.Response:
    return web.json_response(
        _error_body(kind, message),
        status=status,
        headers=dict(headers) if headers else None,
    )


def _guarded(fn: Callable[..., Any], *args: Any, what: str) -> Any:
    """Run a REWRITE; on ANY exception log once and return :data:`_ABANDON`.

    Every rewrite in this module is optional by nature — it repairs somebody
    else's bytes so that a later request does not break. Unguarded, a bug in
    one leaves the handler with an unhandled exception, which aiohttp turns
    into a 500 ``text/plain``; Anthropic's SDK retries a 500 up to ten times,
    so one defect becomes ten vendor-billed requests and the user is told
    nothing useful. Native, against the same upstream, would simply have
    received the upstream's own answer.

    The caller therefore always has an answer to "what would I have had if
    this pass had never existed?", and gives it to the request.
    ``Exception`` deliberately, not a named list: the point is that NO defect
    in a repair may take a request down, and a repair cannot know in advance
    which bug it will have.
    """
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 — see the docstring: this is the point
        logger.exception(
            "model-gateway: %s failed; continuing without it", what,
        )
        return _ABANDON


def _peer_host(request: web.Request) -> Optional[str]:
    """The peer's address as a string, or ``None`` when it cannot be read."""
    transport = request.transport
    if transport is None:
        return None
    peer = transport.get_extra_info("peername")
    if not peer:
        return None
    host = peer[0] if isinstance(peer, (tuple, list)) else peer
    return host if isinstance(host, str) else None


def _peer_is_loopback(request: web.Request) -> Optional[bool]:
    """True / False / None when the peer address cannot be determined."""
    host = _peer_host(request)
    if host is None:
        return None
    # An IPv4-mapped IPv6 peer arrives as "::ffff:127.0.0.1".
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return bool(address.is_loopback)


@web.middleware
async def inflight_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Any],
) -> web.StreamResponse:
    """Count the request as in flight until its handler has fully returned —
    i.e. past its terminal point, where the usage row is submitted
    (:meth:`Gateway.quiesce`)."""
    gateway = request.app[APP_KEY]
    gateway.request_started()
    try:
        return await handler(request)
    finally:
        gateway.request_finished()


@web.middleware
async def loopback_only_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Any],
) -> web.StreamResponse:
    """Refuse any request whose peer is not, provably, loopback.

    The gateway binds loopback, so this is belt-and-braces — but the host
    token authorises proxying under the user's Claude login and paid vendor
    subscription, and a bind misconfiguration must not be the only thing
    standing between that and the network. Undeterminable peer is REFUSED,
    not allowed: a security gate that cannot confirm its precondition denies.
    """
    verdict = _peer_is_loopback(request)
    if verdict is True:
        return await handler(request)
    reason = (
        "the peer address is not a loopback address"
        if verdict is False
        else "the peer address could not be determined"
    )
    logger.warning("model-gateway: refused a request — %s", reason)
    return _json_error(
        403,
        "permission_error",
        f"the model gateway serves loopback clients only ({reason}).",
    )


class _UpstreamFlight:
    """Upstream requests currently waiting to reach response headers.

    The 2026-11-04 03:08 incident's signature was a request the gateway had
    ACCEPTED and then never mentioned again: no access line, no timeout, a
    TCP connection ESTABLISHED for hours. A counter plus the age of the
    oldest wait is what makes that state visible from ``/health`` while it
    is happening, instead of from a log afterwards.

    Tracks the ACQUISITION phase (pool + DNS + connect + response headers,
    including the bounded in-gateway retry window) — the phase that hung.
    A request already STREAMING a body has a real signal of its own (the
    idle bound, and an aborted connection when it breaks), so it is not
    counted here. Single-threaded by construction (one event loop); plain
    dict bookkeeping needs no lock.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._next_id = 0
        self._waiting: dict[int, "tuple[float, str]"] = {}

    def enter(self, label: str) -> int:
        self._next_id += 1
        self._waiting[self._next_id] = (self._clock(), label)
        return self._next_id

    def exit(self, token: int) -> None:
        self._waiting.pop(token, None)

    def report(self) -> "dict[str, object]":
        """Names and ages only — never a URL, key or header value."""
        now = self._clock()
        oldest: "tuple[float, str] | None" = None
        for started, label in self._waiting.values():
            if oldest is None or started < oldest[0]:
                oldest = (started, label)
        return {
            "count": len(self._waiting),
            "oldest_age_s": (
                None if oldest is None else round(now - oldest[0], 3)
            ),
            "oldest_label": None if oldest is None else oldest[1],
        }


#: Seconds without a pre-send failure on a route after which its outage
#: EPISODE is over: the next failure opens a new one with its own WARNING.
_UPSTREAM_OUTAGE_QUIET_S = 60.0


class _UpstreamOutages:
    """Outage EPISODES per route label: one WARNING when one opens, at most
    one INFO when the route answers again.

    An episode opens with a pre-send failure on a route that has had none for
    :data:`_UPSTREAM_OUTAGE_QUIET_S` seconds, and every failure inside it
    extends it (logged at DEBUG, so a minute of retries is one alarming line,
    not twenty). It ends on its own once the route has been quiet that long —
    whether or not any request succeeded — so an outage in which every
    request gave up (or the retry window is ``0``) can never swallow the
    WARNING of a later one. The first success inside an episode logs the
    recovery INFO once; a failure that follows soon after (another request
    of the same outage still failing) stays at DEBUG instead of producing
    WARNING/INFO pairs. Labels are family ids — NAMES, never URLs. One event
    loop, so plain dict bookkeeping needs no lock.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        #: label -> [time of the latest failure, recovery already logged]
        self._episodes: dict[str, list] = {}

    def failure(self, label: str, exc: BaseException) -> None:
        now = self._clock()
        episode = self._episodes.get(label)
        if episode is not None and now - episode[0] < _UPSTREAM_OUTAGE_QUIET_S:
            episode[0] = now
            logger.debug(
                "model-gateway: upstream %s still unreachable (%s)",
                label, type(exc).__name__,
            )
            return
        self._episodes[label] = [now, False]
        logger.warning(
            "model-gateway: upstream %s unreachable (%s, nothing was sent "
            "upstream); the gateway retries it only while the request's retry "
            "window has time left",
            label, type(exc).__name__,
        )

    def recovery(self, label: str) -> None:
        episode = self._episodes.get(label)
        if episode is None:
            return
        if self._clock() - episode[0] >= _UPSTREAM_OUTAGE_QUIET_S:
            # The episode ended unnoticed; nothing to announce.
            del self._episodes[label]
            return
        if not episode[1]:
            episode[1] = True
            logger.info("model-gateway: upstream %s reachable again", label)


class Gateway:
    """Everything the handlers need, built once at startup."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        vendors: Mapping[str, Vendor] = VENDORS,
        anthropic: AnthropicFamily = ANTHROPIC_FAMILY,
        oauth_reader: Optional[OAuthReader] = None,
        key_resolver: Optional[VendorKeyResolver] = None,
        token_permissions: OwnerOnlyState = "unknown",
        token_file_stamp: Optional[Mapping[str, object]] = None,
    ) -> None:
        validate_registry(vendors)
        self.config = config
        self.vendors = vendors
        self.anthropic = anthropic
        # The user's own login: on macOS its Keychain item is named after the
        # CLAUDE_CONFIG_DIR the user's `claude` runs with (none, normally).
        self.oauth = oauth_reader or OAuthReader(
            config.credentials_file,
            keychain_config_dir=os.environ.get("CLAUDE_CONFIG_DIR") or None)
        #: v0.2.105: the Claude accounts (``primary`` is :attr:`oauth`, the
        #: login this gateway has always used). With no registry file every
        #: request is served by ``primary`` exactly as before.
        self.accounts = AccountService(
            self.oauth, config.accounts_file,
            notice_ledger_path=config.notice_ledger_file)
        #: The background login keeper (:mod:`model_router.account_refresh`),
        #: attached by the DAEMON only — ``create_app`` starts nothing.
        self.account_refresher: Optional[Any] = None
        #: v0.2.111: the user's per-vendor key-NAME choice
        #: (``vendor-keys.json``, exported by the launcher). Read by the
        #: resolver on every vendor key lookup — one stat, re-parsed only on a
        #: changed stamp — which is what makes a switch take effect on the
        #: next request. An injected resolver does not read it.
        self.vendor_keys = VendorKeysLoader(config.vendor_keys_file)
        self.keys = key_resolver or VendorKeyResolver(
            project=config.secret_project,
            ttl_s=config.key_ttl_s,
            # The DAEMON wants its secret scope diagnosed when a key comes
            # back empty (R5b); an injected resolver keeps the quiet default,
            # so nothing a test or an embedder builds reaches the hub on its
            # own. See `VendorKeyResolver.probe_scope`.
            probe_scope_on_miss=True,
            # Issue 12: keep answering with the last-known-good key while a
            # failed resolution is within this bound — the 2026-09-20 update
            # stopped the hub (by design) and nine 503s followed for a key
            # that was fine. An injected resolver keeps its own default.
            serve_stale_max_age_s=config.key_stale_max_age_s,
            # v0.2.105: a key read that finds the hub refusing connections
            # starts it (detached, rate-limited, never during an update), so
            # vendor keys come back without a human. An injected resolver
            # starts nothing.
            hub_reviver=default_hub_reviver,
            key_plan=self.vendor_keys.plan,
        )
        self.context = ContextTableLoader(config.context_table_file)
        self.token_permissions = token_permissions
        #: The token file stamp sampled by the DAEMON at startup (issue 10).
        #: ``create_app`` stays pure — binds nothing, stats nothing — so the
        #: caller that has already read the token takes this one extra
        #: observation, exactly like ``token_permissions``.
        self._token_file_stamp: Optional[Mapping[str, object]] = token_file_stamp
        self._session: Optional[aiohttp.ClientSession] = None
        #: v0.2.105 (2026-11-04 incident): upstream acquisitions waiting for
        #: response headers, reported by ``/health`` as
        #: ``upstream_in_flight``. See :class:`_UpstreamFlight`.
        self.upstream_flight = _UpstreamFlight()
        #: Per-route outage EPISODES — gates the per-episode (not
        #: per-attempt) WARNING and the one INFO on recovery. See
        #: :class:`_UpstreamOutages`.
        self.upstream_outages = _UpstreamOutages()
        #: Per-vendor rewritten-id -> vendor-id maps. Per PROCESS and bounded:
        #: the client echoes an id back one turn later, so the map only has to
        #: outlive a request, and an unbounded one would grow with uptime.
        self._id_maps: dict[str, BoundedIdMap] = {}
        #: peer -> (when its last 401 line was written, how many since).
        self._unauthorised_seen: dict[str, tuple[float, int]] = {}
        #: Issue 9: vendor responses whose reported ``model`` was not the id
        #: this daemon forwarded. Bounded WARN edge-state beside it.
        self._model_echo_mismatches = 0
        # WP-6 review MINOR-1: ``forwarded`` is client-controlled, so the
        # triple set is unbounded across uptime. Dict-as-ordered-set with a
        # FIFO cap mirrors the ``_id_maps`` bounding rationale one field up.
        self._echo_logged: dict[tuple[str, str, str], None] = {}
        # WP-6 review MAJOR-1: consecutive per-vendor auth rejections. At
        # VENDOR_AUTH_STRIKE_LIMIT the last-good key is invalidated —
        # serve-stale must not outlive a key the vendor itself rejects. A
        # single 401 does NOT invalidate (an auth blip would become an
        # outage); VENDOR_AUTH_STRIKE_LIMIT consecutive do, and any 2xx
        # resets the count.
        self._vendor_auth_strikes: dict[str, int] = {}
        #: v0.2.112: consecutive client-visible quota retries, per (vendor
        #: id, key NAME) — the escalation ladder of the quota ``Retry-After``
        #: the gateway hands the client (:mod:`model_router.quota_retry`).
        #: The same pattern as the strikes above: one dict, mutated on the
        #: event loop in a single synchronous step.
        self.quota_retries = QuotaRetryStreaks()
        #: v0.2.113: models a vendor refused because the plan has ended or
        #: does not include them (:mod:`model_router.plan_holds`). On the
        #: resolver's wall clock, like the key cooldowns beside it.
        self.plan_holds = PlanHolds(clock=lambda: self.keys.wall_now())
        #: Per-chat token accounting. Built here rather than in ``create_app``
        #: so a handler reaches it the same way it reaches every other piece
        #: of shared state, and so a test can swap it on the gateway object.
        #: It resolves its own file path lazily and never on the request path.
        self.usage = UsageLedger()
        #: v0.2.102 W6-B2 last round: handlers still running. A request's
        #: ledger row is submitted at its terminal point, which runs AFTER the
        #: client has the whole body — so "drain the queued appends" alone
        #: could run before that submit and miss the row (a shutdown racing a
        #: last turn; the gateway tests' flake). :meth:`quiesce` waits for
        #: these first. Counted by :func:`inflight_middleware`.
        self._inflight = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self.catalog = CatalogService(
            vendors=vendors,
            anthropic=anthropic,
            fetch_json=self._fetch_json,
            oauth_token=lambda: self.oauth.read().token,
            vendor_key=self._catalog_vendor_key,
            live_ttl_s=config.catalog_ttl_s,
            static_ttl_s=config.static_retry_ttl_s,
        )
        #: Subscription usage windows (``/usage/windows``). Its secrets come
        #: through THIS gateway's reader and resolver — no second resolver —
        #: and its fetches run in a background task a read schedules, never
        #: on a request path. See :mod:`model_router.usage_windows`.
        self.usage_windows = UsageWindows(
            anthropic_upstream=anthropic.upstream,
            vendors=vendors,
            oauth_token=lambda: self.oauth.read().token,
            vendor_key=self._catalog_vendor_key,
            fetch=session_fetcher(lambda: self.session),
            ledger_path=lambda: self.usage.path,
            accounts=self._usage_accounts,
            # v0.2.111: quota windows are read with the key IN USE and kept
            # per key NAME; a vendor's other keys show their last reading.
            vendor_key_named=self._usage_vendor_key,
            key_names=lambda vendor_id: (self.keys.plan_of(vendor_id) or ((), False))[0],
        )

    def _usage_accounts(self) -> "tuple[str, list[tuple[str, str, Optional[str]]]]":
        """The user's own login's label and every ADDED Claude account with its
        current bearer, for the per-account usage rows (v0.2.105). Runs off
        the event loop (a macOS Keychain read may be a subprocess)."""
        reg = self.accounts.registry()
        extras: list[tuple[str, str, Optional[str]]] = []
        for acct in reg.accounts:
            reader = self.accounts.reader(acct.id, reg)
            extras.append((acct.id, reg.label_of(acct.id),
                           reader.read().token if reader is not None else None))
        return reg.label_of(PRIMARY_ACCOUNT_ID), extras

    # ── lifecycle ────────────────────────────────────────────────────────
    async def start(self) -> None:
        if self._session is None or self._session.closed:
            # Resolver choice (2026-11-04 incident review): the DEFAULT
            # ThreadedResolver stays. getaddrinfo runs on the loop's default
            # executor, so a stalled lookup pins one worker thread until the
            # OS resolver's own timeout reclaims it (glibc: 5 s x 2 attempts
            # by default — the ~10 s the incident's failures took). Cancelling
            # the await (which the bounded `connect` timeout in
            # `_acquire_upstream` now does) abandons the future, not the
            # thread, but threads are bounded by in-flight requests and the
            # executor's own size, so the queue can degrade during an outage
            # without hanging a request or growing without bound. Switching
            # to AsyncResolver would need the aiodns dependency (c-ares) this
            # repo does not ship; an unbounded private pool would trade a
            # bounded wait for unbounded threads. Neither is justified while
            # every request is bounded by `connect` + the headers timeout.
            self._session = aiohttp.ClientSession()

    def request_started(self) -> None:
        self._inflight += 1
        self._idle.clear()

    def request_finished(self) -> None:
        self._inflight = max(0, self._inflight - 1)
        if self._inflight == 0:
            self._idle.set()

    async def quiesce(self, timeout_s: float = 10.0) -> None:
        """Wait for in-flight handlers (bounded), then for queued ledger
        appends — after this every finished request's row is on disk."""
        try:
            await asyncio.wait_for(self._idle.wait(), timeout_s)
        except asyncio.TimeoutError:
            logger.warning("model-gateway: %d request(s) still in flight after %.0fs; "
                           "draining the ledger without them", self._inflight, timeout_s)
        await self.usage.drain()

    async def stop(self) -> None:
        # Queued ledger appends first: they are scheduled on the loop's
        # executor and a shutdown that tore the loop down under them would
        # drop the last rows of the session — the ones a user looking at a
        # context monitor cares most about. In-flight handlers are waited for
        # first (bounded): their rows are submitted after their responses.
        await self.quiesce()
        # Before the session closes: an in-flight usage refresh holds it.
        await self.usage_windows.stop()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise RuntimeError(
                "model-gateway: HTTP session used before start(); the app "
                "factory registers start() as an on_startup hook",
            )
        return self._session

    # ── helpers used by the catalog ──────────────────────────────────────
    async def _fetch_json(
        self, url: str, headers: Mapping[str, str],
    ) -> Optional[dict]:
        try:
            async with self.session.get(
                url,
                headers=dict(headers),
                # A `total` bound covers every phase — DNS and pool
                # included — which is the right bound for a catalog fetch:
                # unlike a relayed completion (see `_acquire_upstream`) no
                # part of this call is allowed to run long.
                timeout=aiohttp.ClientTimeout(total=self.config.catalog_timeout_s),
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        "model-gateway: catalog fetch %s returned HTTP %s",
                        url, resp.status,
                    )
                    return None
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            logger.warning("model-gateway: catalog fetch %s failed: %s", url, exc)
            return None

    async def _catalog_vendor_key(self, vendor: Vendor) -> Optional[str]:
        result = await self.keys.aresolve(vendor)
        return result.key

    async def _usage_vendor_key(self, vendor: Vendor) -> "tuple[Optional[str], Optional[str]]":
        """``(key, its NAME)`` for a quota-window read: the key IN USE, so a
        vendor with several keys has its windows read for the one serving."""
        result = await self.keys.aresolve(vendor)
        return result.key, result.resolved_from

    def vendor_key_health(self) -> dict:
        """``/health``'s ``vendor_key_choice``: the contract file's state and,
        per vendor with an entry, its keys by NAME with ok/cooling. Reads
        memory only (the plan the last lookup read)."""
        vendors: dict[str, Any] = {}
        for vendor_id, vendor in self.vendors.items():
            states = self.keys.key_states(vendor)
            if not states:
                continue
            plan = self.keys.plan_of(vendor_id)
            in_use = next((s["name"] for s in states if s["in_use"]), None)
            vendors[vendor_id] = {
                "fallback": bool(plan and plan[1]),
                "in_use": in_use,
                "in_use_is_fallback": bool(in_use and plan and in_use != plan[0][0]),
                "keys": states,
            }
        return {"file": self.vendor_keys.health(), "vendors": vendors}

    def plan_hold_of(self, vendor: Vendor, model: str = "") -> Optional[PlanHold]:
        """The hold that takes ``model`` (or, with no model, the whole vendor)
        off offer, or ``None``. Where the vendor's keys may stand in for each
        other, only a hold on ALL of them does."""
        fallback = self.keys.fallback_allowed(vendor)
        plan = self.keys.plan_of(vendor.vendor_id)
        names = plan[0] if fallback and plan else self.keys.candidate_names(vendor)
        holds = []
        for name in names:
            hold = self.plan_holds.plan_ended(vendor.vendor_id, name)
            if model:
                hold = self.plan_holds.held(vendor.vendor_id, name, model) or hold
            if hold is not None:
                holds.append(hold)
            elif fallback:
                return None
        return holds[0] if holds else None

    # ── issue 9: model echo assertion ────────────────────────────────────
    def note_model_echo_mismatch(
        self, vendor_id: str, forwarded: str, reported: str,
    ) -> None:
        """Count one vendor answer whose reported ``model`` is not the id
        this daemon forwarded (issue 9).

        The shape is the alias trap (see the zai row in
        :mod:`model_router.vendors`): a vendor that maps a requested name
        onto a different model server-side still answers 200, so routing
        alone cannot see it — only comparing the echoed id can. The
        comparison is made in the terminal ``access`` closure of
        :func:`_proxy`, so it covers both the streamed and the buffered
        vendor shapes, and it deliberately does NOT fire when the response
        carries no ``model`` at all: absence is silence, not a mismatch
        (same discipline as usage).

        The COUNTER increments on every occurrence — a rate over time is
        the whole point — while the WARN is EDGE-TRIGGERED per
        ``(vendor, forwarded, reported)``: a vendor that aliases does so on
        every request, and a per-request WARN is a storm wearing a warning
        label. The mismatch is never repaired; the answer already went out.
        """
        self._model_echo_mismatches += 1
        triple = (vendor_id, forwarded, reported)
        if triple in self._echo_logged:
            return
        if len(self._echo_logged) >= _ECHO_LOG_CAP:
            self._echo_logged.pop(next(iter(self._echo_logged)), None)
        self._echo_logged[triple] = None
        logger.warning(
            "model-gateway: vendor %s was forwarded %s and its response "
            "reports model %s — the alias-trap shape (see the zai row in "
            "model_router.vendors). The answer was already relayed; "
            "counting it as model_echo_mismatches in /health.",
            vendor_id,
            _log_safe(forwarded),
            _log_safe(reported),
        )

    @property
    def model_echo_mismatches(self) -> int:
        """How many vendor answers echoed a model this daemon did not send.

        Zero on a healthy daemon; surfaced in ``/health`` beside the ledger
        counters.
        """
        return self._model_echo_mismatches

    # ── WP-6 review MAJOR-1: vendor auth rejections vs the last-good key ──
    def note_vendor_auth_rejection(self, vendor_id: str) -> None:
        """Count one KEY-level vendor auth rejection; at the strike limit,
        invalidate the last-good key.

        Serve-stale exists for the hub-down window (issue 12), where the
        key is FINE and resolution is what failed. The mirror-image case
        is a key the VENDOR is rejecting while resolution also fails
        (rotated or revoked): without this, the stale key serves until the
        6 h bound — ``invalidate()`` was a credited mechanism with no
        production caller. One 401 does not invalidate (an auth blip would
        become a hard outage); ``VENDOR_AUTH_STRIKE_LIMIT`` consecutive
        do, with one WARN per invalidation. After invalidation the strikes
        reset, so a persistently-rejected key re-fires every
        ``VENDOR_AUTH_STRIKE_LIMIT`` requests — visible, not silent.

        The caller classifies first: only KEY-level rejections
        (:func:`_auth_rejection_is_key_level`) reach this method. A 403
        whose body says the MODEL is access-denied is not evidence about
        the key and must not feed this counter — three requests for
        deprecated-but-listed models would otherwise invalidate a healthy
        key.
        """
        n = self._vendor_auth_strikes.get(vendor_id, 0) + 1
        if n < VENDOR_AUTH_STRIKE_LIMIT:
            self._vendor_auth_strikes[vendor_id] = n
            return
        self.keys.invalidate(vendor_id)
        self._vendor_auth_strikes.pop(vendor_id, None)
        logger.warning(
            "model-gateway: vendor %s rejected the key %d consecutive "
            "times — last-good store invalidated (serve-stale cannot "
            "outlive a key the vendor rejects)",
            _log_safe(vendor_id), n,
        )

    def note_vendor_success(self, vendor_id: str) -> None:
        """A 2xx from the vendor clears its auth-strike count (a blip
        never accumulates across an interleaved success)."""
        self._vendor_auth_strikes.pop(vendor_id, None)

    # ── issue 10: host-token file diagnostic ─────────────────────────────
    def host_token_file_report(self) -> Optional[dict]:
        """The token file stamp THIS process loaded, beside the current one.

        Decides among the three 401 shapes of issue 10 without restarting
        anything:

        * ``path`` differs from the file the failing client read → the
          starter and the client resolved different ``VCT_STATE_DIR``s
          (shape 1); reconcile the env, restart.
        * same ``path``, loaded stamp differs from ``current_mtime_ns``/
          ``current_size`` → the file was deleted and regenerated AFTER this
          daemon started (shape 2; the single-instance guard never fires for
          it because the port never left). Remedy: restart the gateway —
          honest message, deliberately no auto-heal.
        * same stamp → the client presented wrong content (shape 3).

        ``None`` for an app built without a sampled stamp (every test, any
        embedder): the diagnostic is the daemon's to give.
        """
        loaded = self._token_file_stamp
        if not loaded:
            return None
        report: dict[str, object] = dict(loaded)
        current = host_token_stamp(Path(str(loaded.get("path", ""))))
        report["current_mtime_ns"] = current["mtime_ns"] if current else None
        report["current_size"] = current["size"] if current else None
        return report

    # ── request plumbing ─────────────────────────────────────────────────
    def authorised(self, request: web.Request) -> bool:
        presented = request.headers.get("Authorization", "")
        if presented.startswith("Bearer "):
            presented = presented[len("Bearer "):].strip()
        if token_matches(presented, self.config.token):
            return True
        return token_matches(
            request.headers.get("x-api-key", "").strip(), self.config.token,
        )

    @staticmethod
    def forward_headers(request: web.Request) -> dict[str, str]:
        return {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in _HOP_BY_HOP_REQUEST
        }

    def note_unauthorised(self, peer: str, now: float) -> Optional[int]:
        """Rate gate for the 401 access line. See :data:`UNAUTHORISED_LOG_WINDOW_S`.

        Returns ``None`` to stay silent, or the number of refusals suppressed
        since this peer's last logged one (0 when none) — so the caller can
        say so on the line it does write.

        Per GATEWAY, not per process: two apps in one interpreter (the test
        suite) must not share a window, and the state is keyed by peer, which
        on a loopback-only daemon is a set of at most two.
        """
        last, suppressed = self._unauthorised_seen.get(peer, (0.0, 0))
        if last and now - last < UNAUTHORISED_LOG_WINDOW_S:
            self._unauthorised_seen[peer] = (last, suppressed + 1)
            return None
        self._unauthorised_seen[peer] = (now, 0)
        return suppressed

    def id_map(self, vendor: Vendor) -> BoundedIdMap:
        """The rewritten-id -> vendor-id map for ``vendor``, created on demand."""
        existing = self._id_maps.get(vendor.vendor_id)
        if existing is None:
            existing = BoundedIdMap()
            self._id_maps[vendor.vendor_id] = existing
        return existing

    @staticmethod
    def relay_headers(upstream: aiohttp.ClientResponse) -> dict[str, str]:
        return {
            key: value
            for key, value in upstream.headers.items()
            if key.lower() not in _HOP_BY_HOP_RESPONSE
        }


#: Typed application key (aiohttp warns on bare-string keys since 3.9).
APP_KEY: web.AppKey[Gateway] = web.AppKey("vct_model_gateway", Gateway)

#: Handle on the one-shot secret-scope probe the DAEMON schedules at startup
#: (``model_router.__main__._probe_secret_scope_at_startup``). It lives here,
#: beside :data:`APP_KEY`, for two reasons: every app key this package uses is
#: typed and declared in ONE home — a bare string raises ``NotAppKeyWarning``
#: and the gateway's gate set runs warnings as errors — and ``__main__``
#: deliberately imports nothing heavier than the stdlib at module scope, so it
#: cannot name a ``web.AppKey`` of its own without breaking ``--version`` on a
#: half-installed machine. A reference must be held at all: an un-referenced
#: task can be garbage-collected mid-run and the probe would silently never
#: happen.
SCOPE_PROBE_TASK_KEY: "web.AppKey[asyncio.Task]" = web.AppKey(
    "vct_secret_scope_probe", asyncio.Task,
)


def _add_route(
    app: web.Application,
    method: str,
    path: str,
    handler: Callable[[web.Request], Any],
    *,
    name: str,
) -> None:
    """Register ``path`` AND ``path + '/'``.

    aiohttp already ignores the query string when matching, which is what
    keeps ``/v1/models?limit=20`` working; the trailing-slash variant is not
    automatic, and a client that sends one would otherwise get a 404 that
    looks like "the gateway does not implement models".
    """
    app.router.add_route(method, path, handler, name=name)
    app.router.add_route(method, path + "/", handler, name=f"{name}_slash")


def _expires_in_s(expires_at_ms: int) -> Optional[int]:
    """Seconds until an epoch-millisecond expiry, or ``None`` when unstated.

    Signed: a login that expired ten minutes ago reports ``-600``, which is
    information, where a floor at zero would make "just expired" and "expired
    yesterday" the same reading. ``None`` means the credentials file states no
    expiry at all — not "expires now".
    """
    if not expires_at_ms:
        return None
    return int(expires_at_ms / 1000 - time.time())


async def health_handler(request: web.Request) -> web.Response:
    """Liveness. Cached state plus one ``stat``; never blocks.

    Emitted fields — this list and the code below are kept in step by
    ``test_health_reports_exactly_the_documented_fields``:

    ``ok`` (bool), ``service``, ``version``,
    ``source_sha`` (sha256 of the package source this process was started
    from, hashed once at import by ``model_router.source_identity``; ``null``
    when it could not be read, which callers treat as unknown. Its PRESENCE is
    itself evidence: every daemon since it was added emits the key, so a
    ``/health`` without it is positively an older daemon),
    ``port``, ``host``,
    ``catalog_source`` (family -> ``live``/``static``/``declared``/
    ``unfetched``/``unavailable``),
    ``catalog_filter`` (``latest``/``all`` — which versions of a family reach
    the picker), ``window_rows`` (``one_m_only``/``both`` — whether a 1M
    first-party model shows its plain row beside its ``[1m]`` one),
    ``picker_usage`` (``on``/``off`` — whether vendor rows in ``/v1/models``
    carry their subscription's usage in the label; the mode IN FORCE, so an
    unrecognised knob value that fell back to the default shows here),
    ``catalog_hidden`` (int, how many rows the last catalog build
    withheld under that filter; ``0`` before the picker has ever opened, which
    reads the same as "nothing hidden" and correctly so),
    ``context_table_source``, ``context_table_path``, ``oauth_present``
    (bool), ``oauth_state`` (``present``/``expired``/``absent``/
    ``unreadable``), ``oauth_expires_in_s`` (int seconds, negative once past,
    ``null`` when the file states no expiry), ``vendor_key_choice``
    (v0.2.111: the ``vendor-keys.json`` state and, per vendor with a key-name
    entry, which key NAME serves, whether it is a fallback, and each key's
    ``ok``/``cooling`` state with its end — names and times only),
    ``plan_holds`` (v0.2.113: per vendor and key NAME, the models the vendor
    refused because the plan has ended or does not include them, each with the
    time it is asked again; empty normally), ``vendors``,
    ``vendor_keys_cached``,
    ``vendor_keys_stale`` (vendor ids currently answered from the
    last-known-good store — issue 12's serve-stale state; empty on a healthy
    daemon, non-empty exactly while resolution fails for a vendor whose key
    resolved recently enough to keep serving),
    ``secret_scope`` (``project`` — the scope vendor keys resolve in, which is
    the pin when there is one and this process's working directory when there
    is not, because that is what the resolver itself falls back to;
    ``resolvable`` — ``true`` when that scope maps to a hub project id,
    ``false`` when it does not, ``null`` when nothing has probed it yet, which
    is a different claim and is reported as one; ``reason`` — why, in key names
    and paths only. Read from CACHE: the verdict is produced at startup and
    refreshed on a key miss, never by this route, so a scope probe can never
    make a liveness check block. It exists because ``vendors`` beside an empty
    ``vendor_keys_cached`` reads like "no key configured yet", while the actual
    2026-09-10 state was "this daemon's scope cannot see any key you
    configure"),
    ``model_echo_mismatches`` (int, how many vendor answers reported a
    ``model`` that is not the id this daemon forwarded — issue 9's
    alias-trap counter. Zero on a healthy daemon; each distinct
    ``(vendor, forwarded, reported)`` also WARNs once),
    ``token_file_permissions`` (``owner_only``/``broader``/``unknown``,
    sampled at startup — probing it here would shell out on Windows),
    ``host_token_file`` (the token file THIS process loaded — ``path``,
    ``mtime_ns``, ``size`` sampled at startup, beside ``current_mtime_ns`` /
    ``current_size`` from one fresh ``stat``. The pair distinguishes the three
    401 shapes of issue 10: a ``path`` the failing client does not recognise
    means starter and client resolved different ``VCT_STATE_DIR``s; the same
    path with a different stamp means the file was deleted and regenerated
    after this daemon started (restart to fix); the same stamp means the client
    presented wrong content. ``null`` when no stamp was sampled at startup),
    ``usage_ledger`` (``path`` — where per-chat token rows land, ``null`` on
    an install where the metrics home could not be resolved; ``rows_written``,
    how many rows THIS process has appended; ``last_write_ts``, the ``ts`` of
    the newest one, ``null`` before the first. Two in-memory counters and a
    path string that is resolved once and remembered: no file is opened, no
    directory is created and nothing is probed, which is what lets a liveness
    probe carry it),
    ``accounts`` (v0.2.105, :mod:`model_router.accounts`: ``default``,
    ``selector_header``, ``registry`` — ``path``/``source``
    (``file``/``absent``)/``error`` — and one row per Claude account: ``id``,
    ``label``, ``config_dir``, ``is_default``, ``oauth_state``,
    ``oauth_expires_in_s``, ``usable``, ``fallbacks`` / ``last_fallback_at`` /
    ``last_fallback_reason`` (how often a request asking for it was served by
    another account, and why), ``refresh`` (the login keeper's last attempt,
    ``null`` when none). One ``stat`` per account and cached parses — no
    subprocess. The top-level ``oauth_*`` fields stay the ``primary`` login's),
    ``upstream_in_flight`` (v0.2.105, 2026-11-04 incident: upstream requests
    currently waiting to reach RESPONSE HEADERS — ``count``, ``oldest_age_s``
    and ``oldest_label``, the last two ``null`` when nothing is waiting. A
    healthy daemon shows ``count: 0``; a request stuck in DNS or connect
    shows up here by NAME and AGE while it is stuck, which is what the
    incident lacked — its hung request was visible only as a TCP connection
    ESTABLISHED for hours. Covers the acquisition phase (the one that hung;
    a streaming body has the idle bound as its own signal) and reads pure
    in-memory counters, so the liveness promise holds).
    """
    gateway: Gateway = request.app[APP_KEY]
    # cached_only: /health never runs a subprocess (the macOS Keychain answer
    # is the one the request path / login keeper cached).
    oauth = gateway.oauth.read(cached_only=True)
    table = gateway.context.current()
    return web.json_response(
        {
            "ok": True,
            # From config, not a literal: the startup probe compares against
            # the same constant to tell this daemon from any other listener.
            "service": SERVICE_NAME,
            "version": __version__,
            # Taken at import, never recomputed: see SOURCE_SHA.
            "source_sha": SOURCE_SHA,
            "port": gateway.config.port,
            "host": gateway.config.host,
            "catalog_source": gateway.catalog.sources(),
            # Both read from CACHED state — neither builds a catalog. A
            # liveness probe that could block on two upstream fetches is the
            # thing /health exists not to be.
            "catalog_filter": gateway.config.catalog_filter,
            "window_rows": gateway.config.window_rows,
            "picker_usage": gateway.config.picker_usage,
            "catalog_hidden": gateway.catalog.hidden_count(),
            "context_table_source": table.source,
            "context_table_path": str(table.path) if table.path else None,
            "oauth_present": oauth.present,
            "oauth_state": oauth.state,
            # The number the launcher card needs to warn BEFORE the gateway
            # goes dark. A panel pointed here presents a host token, not the
            # Claude login, so nothing in this process refreshes that login —
            # only a native client does. Reporting "present" up to the second
            # it expires is therefore true and useless; the countdown is what
            # lets the GUI say "re-login within 25 minutes" while there is
            # still time to act.
            "oauth_expires_in_s": _expires_in_s(oauth.expires_at_ms),
            "vendors": sorted(gateway.vendors.keys()),
            "vendor_keys_cached": list(gateway.keys.cached_vendor_ids()),
            # Issue 12: the vendors currently served from the last-known-good
            # store. One cached set read — no store is touched, and the
            # negative-cache / serve-stale state stays visible through a hub
            # blip instead of reading as "no key".
            "vendor_keys_stale": list(gateway.keys.serving_stale_ids()),
            # v0.2.111: per vendor WITH a key-name entry, which key serves and
            # each key's state (ok / cooling until when). Memory only — names
            # and times, never a value.
            "vendor_key_choice": gateway.vendor_key_health(),
            "plan_holds": gateway.plan_holds.report(),
            # Cached verdict only — `scope_status` touches no store. The two
            # fields above say WHICH vendors exist and which have a live key;
            # this one says whether a key could be found at all.
            "secret_scope": gateway.keys.scope_status().to_dict(),
            # In-memory counter — the alias-tripwire of issue 9.
            "model_echo_mismatches": gateway.model_echo_mismatches,
            "token_file_permissions": gateway.token_permissions,
            # One fresh `stat` beside the startup-sampled stamp: the pair is
            # the issue-10 diagnostic (loaded vs current), and a stat is the
            # only filesystem work /health does besides the credentials one.
            "host_token_file": gateway.host_token_file_report(),
            # Cached counters and a resolved path — no directory is created
            # and no file is opened, so /health's "never blocks" holds.
            "usage_ledger": gateway.usage.health(),
            "accounts": gateway.accounts.health(
                gateway.account_refresher.status()
                if gateway.account_refresher is not None else None
            ),
            # Pure in-memory counters — see :class:`_UpstreamFlight`. Names
            # and ages only, never a URL: /health is unauthenticated.
            "upstream_in_flight": gateway.upstream_flight.report(),
        }
    )


async def usage_handler(request: web.Request) -> web.Response:
    """Per-chat token accounting: the newest row for every chat seen.

    ``{"sessions": {<session-id>: <row>}, "ledger_path": …, "rows_written": N}``
    where a row is one :class:`model_router.usage.UsageRecord`.
    ``?session=<id>`` narrows it to one chat, which is what a monitor watching
    a single conversation should ask for rather than fetching every chat and
    discarding all but one.

    Host-token authorised like ``/v1/models`` and ``/v1/messages``, and behind
    the same loopback middleware: the rows name model ids, chat ids and token
    counts for every conversation on this machine. ``/health`` is the only
    unauthenticated route and it deliberately carries counters, not rows.

    Answers from MEMORY. The ledger's map is updated synchronously as each
    request finishes while the file append is scheduled off the request path,
    so a poll immediately after a turn sees that turn — the ``rows_written``
    counter beside it is the one that lags, and it says what it means: rows
    that have reached the FILE.

    A chat that sent no ``x-claude-code-session-id`` header is absent here and
    present in the file: its tokens are real, but "no chat" is not a key, and
    bucketing every such request under one synthetic id would merge unrelated
    callers into a conversation that never happened.
    """
    gateway: Gateway = request.app[APP_KEY]
    started = time.monotonic()
    if not gateway.authorised(request):
        _log_unauthorised(gateway, request, started=started)
        return _unauthorised()
    only = request.query.get("session") or None
    ledger = gateway.usage
    path = ledger.path
    return web.json_response(
        {
            "sessions": ledger.sessions(only),
            "ledger_path": str(path) if path is not None else None,
            "rows_written": ledger.rows_written,
        }
    )


async def usage_windows_handler(request: web.Request) -> web.Response:
    """Subscription usage windows per vendor, from the gateway's cache.

    JSON by default (:meth:`model_router.usage_windows.UsageWindows.snapshot`);
    ``?format=line`` answers ``text/plain`` with the ONE rendering the
    status-line scripts print verbatim (empty when nothing is known yet).

    Host-token authorised and loopback-only like ``/usage``: it names the
    user's subscription plan and consumption. Answers from MEMORY: a read that
    finds the cache due schedules one background refresh and returns what is
    cached now, so this route can never wait on a vendor.

    The JSON also carries ``agents`` (v0.2.102, G3): one compact attribution
    row per (session, agent) identity from the usage ledger
    (:meth:`model_router.usage.UsageLedger.agent_rows`), naming the model
    that ANSWERED each identity's last turn — the per-agent model the
    harness's agents GUI cannot show (its row displays the session model for
    every lane, anthropics/claude-code#93324). It rides THIS route because
    the launcher's usage card already polls it; it is absent from the
    ``?format=line`` rendering, which is a windows-only one-liner.
    """
    gateway: Gateway = request.app[APP_KEY]
    started = time.monotonic()
    if not gateway.authorised(request):
        _log_unauthorised(gateway, request, started=started)
        return _unauthorised()
    windows = gateway.usage_windows
    windows.request_refresh(
        # The reading client's own user-agent, relayed — a quota vendor
        # whose edge gates on it (the kimi row) is asked as this client.
        request.headers.get(USER_AGENT_HEADER) or None,
    )
    snapshot = windows.snapshot()
    for row in snapshot["vendors"]:
        # v0.2.113: the usage card says so when a vendor's plan has ended.
        vendor = gateway.vendors.get(row["id"])
        hold = gateway.plan_hold_of(vendor) if vendor is not None else None
        if vendor is not None and hold is not None:
            row["state"] = "plan_ended"
            row["problem"] = plan_status(hold)
    if request.query.get("format") == "line":
        return web.Response(text=render_line(snapshot), content_type="text/plain")
    try:
        snapshot["agents"] = gateway.usage.agent_rows()
    except Exception as exc:  # a monitor read must never fail the route
        logger.warning("usage/windows: agent attribution rows unavailable: %s", exc)
        snapshot["agents"] = []
    return web.json_response(snapshot)


#: Seconds ``/vendor-keys`` waits for a FIRST key resolution before it answers
#: ``pending``. Below the Agent-launch hook's own 10 s budget; a resolution
#: still running keeps going in the background and lands in the cache.
VENDOR_KEY_PROBE_TIMEOUT_S = 3.0


async def vendor_keys_handler(request: web.Request) -> web.Response:
    """Can this gateway serve ``?model=<id>`` right now? NAMES ONLY (v0.2.105).

    The pre-flight a subagent launch asks before it starts a lane on a
    gateway model (``vco_lib.gateway_preflight``, from the Agent|Task
    PreToolUse hook), so a lane whose vendor key cannot resolve is refused at
    launch instead of dying on its first request ("503 no key found for
    vendor 'qwen'", 2026-10-21). The answer::

        {"model": <id>, "route": "vendor" | "anthropic" | "refused",
         "vendor": <vendor id or null>, "state": resolved | cached | stale |
         missing | pending | disabled | plan_ended, "usable": bool, "transient": bool,
         "problem": <text built from key NAMES and store paths, or null>}

    ``usable`` is true when a key is in hand (``stale`` included — that key
    is served), false only on a DEFINITE miss; a transient failure or a
    resolution still running reads ``usable: null`` (unknown — the caller
    must not refuse on it). A vendor switched off in the launcher (Home →
    Model providers) answers ``state: "disabled"`` with ``usable: false``
    BEFORE any key read (v0.2.106 — the switch is a definite "cannot", and a
    switched-off subscription is never probed for it). A model the vendor just
    refused because the plan has ended or does not include it answers
    ``state: "plan_ended"``, ``usable: false`` (v0.2.113). The key VALUE never
    appears: :class:`KeyResult` is read for its state, never serialised.
    Host-token authorised and loopback-only like ``/usage``. A miss here runs
    the same resolution a request would — including the v0.2.105 hub revive
    when the hub refuses.
    """
    gateway: Gateway = request.app[APP_KEY]
    started = time.monotonic()
    if not gateway.authorised(request):
        _log_unauthorised(gateway, request, started=started)
        return _unauthorised()
    model = (request.query.get("model") or "").strip()
    decision = route_model(
        model, gateway.vendors, gateway.anthropic,
        known_ids=gateway.catalog.known_vendor_ids(),
    )
    base: dict[str, Any] = {"model": model, "vendor": None, "state": None,
                            "usable": None, "transient": False, "problem": None}
    if isinstance(decision, RouteError):
        base.update(route="refused", usable=False, problem=decision.message)
        return web.json_response(base)
    if decision.vendor is None:
        # First-party Claude route: no vendor key involved.
        base.update(route="anthropic", usable=True)
        return web.json_response(base)
    vendor = decision.vendor
    base.update(route="vendor", vendor=vendor.vendor_id)
    # v0.2.106: a vendor the user switched OFF (launcher Home → Model
    # providers) is answered at once — ``usable: false`` with the switch as
    # the problem, so the subagent pre-flight refuses the launch with the
    # cause AND the remedy, and the key is never even probed (a switched-off
    # subscription must not be read for it).
    if vendor.vendor_id in provider_switch.disabled_vendors():
        base.update(
            state="disabled",
            usable=False,
            problem=provider_switch.refusal_text(
                vendor.vendor_id, vendor_display_name(vendor)),
        )
        return web.json_response(base)
    try:
        result = await asyncio.wait_for(
            asyncio.shield(gateway.keys.aresolve(vendor)),
            timeout=VENDOR_KEY_PROBE_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        base.update(
            state="pending",
            problem=(
                f"the key for vendor {vendor.vendor_id!r} is still being read "
                f"(more than {VENDOR_KEY_PROBE_TIMEOUT_S:g} s — typically a busy "
                "OS keychain); the result lands in the gateway's cache"
            ),
        )
        return web.json_response(base)
    hold = gateway.plan_hold_of(vendor, decision.forward_model) if result.key else None
    if hold is not None:
        base.update(
            state="plan_ended", usable=False,
            problem=plan_message(vendor_display_name(vendor), hold),
        )
        return web.json_response(base)
    usable: Optional[bool] = True if result.key else (None if result.transient else False)
    base.update(
        state=result.state,
        usable=usable,
        transient=bool(result.transient),
        problem=None if result.key else result.problem,
    )
    return web.json_response(base)


def _outside_plan(gateway: "Gateway", entry: CatalogEntry) -> bool:
    """Is this picker row's model held as not covered by the vendor's plan?"""
    vendor = gateway.vendors.get(entry.vendor_id or "")
    if vendor is None:
        return False
    model = parse_model_id(entry.id, gateway.vendors).bare_id
    return gateway.plan_hold_of(vendor, model) is not None


async def models_handler(request: web.Request) -> web.Response:
    """The picker catalog; vendor labels carry subscription usage when known.

    The usage text (``picker_usage``, on by default) comes from the
    :class:`model_router.usage_windows.UsageWindows` CACHE and nothing else:
    this route may schedule a background refresh but never awaits one, so a
    stalled vendor quota endpoint cannot delay the picker. A cold or stale
    cache answers without the text. The refresh is requested BEFORE the
    catalog is built, so on a daemon whose catalog needs fetching the usage
    reading gets that long to land and the answer may already carry it.
    Claude Code fetches this route once per session start, so the label is a
    snapshot of that moment (see :func:`model_router.usage_windows.label_suffix`).
    """
    gateway: Gateway = request.app[APP_KEY]
    started = time.monotonic()
    if not gateway.authorised(request):
        # The SAME line as the messages route's refusal: leaving this one
        # silent would move the gap one endpoint along rather than close it,
        # and the picker's catalog call is the request a misconfigured
        # client makes FIRST.
        _log_unauthorised(gateway, request, started=started)
        return _unauthorised()
    usage_labels = gateway.config.picker_usage == PICKER_USAGE_ON
    # The picker fetch goes out as the client that asked for it — the
    # same identity the /v1/messages relay forwards. A vendor whose edge
    # refuses library user-agents (the kimi row) answers its list only
    # to that; it is relayed, never invented. The usage refresh scheduled
    # by the same request relays it too, for the same reason.
    client_user_agent = request.headers.get(USER_AGENT_HEADER) or None
    if usage_labels:
        gateway.usage_windows.request_refresh(client_user_agent)
    # v0.2.106: vendors the user switched OFF (launcher Home → Model
    # providers) leave the picker entirely — no rows, and their upstream model
    # list is not even fetched (a switched-off subscription is never called
    # for it). TTL-cached, fail-open: an unreadable setting hides nothing.
    switched_off = provider_switch.disabled_vendors()
    table = gateway.context.current()
    catalog = await gateway.catalog.union(
        table=table,
        catalog_filter=gateway.config.catalog_filter,
        window_rows=gateway.config.window_rows,
        user_agent=client_user_agent,
        disabled_vendors=switched_off,
    )
    # v0.2.113: a model the vendor refused as outside the plan (all of the
    # vendor's, when the plan ended) is not offered until it is asked again.
    entries = [e for e in catalog.entries if not _outside_plan(gateway, e)]
    if len(entries) != len(catalog.entries):
        logger.info(
            "model-gateway: %d picker row(s) withheld: outside the vendor's plan",
            len(catalog.entries) - len(entries),
        )
    if usage_labels:
        entries = with_usage_labels(
            entries, label_suffixes(gateway.usage_windows.snapshot()),
        )
    logger.info(
        "model-gateway: /v1/models -> %d entries (%s)%s",
        len(catalog.entries),
        ", ".join(f"{k}={v}" for k, v in sorted(catalog.sources.items())),
        # Named in the SAME line as the counts, because "the picker is short"
        # and "the gateway hid some rows" are the same observation and
        # reading them from two places is how they get blamed on each other.
        # A vendor hidden by the PROVIDER SWITCH is named too (its source is
        # recorded as provider-off), for exactly the same reason.
        (
            f", {len(catalog.hidden)} hidden by "
            f"catalog={gateway.config.catalog_filter}"
            f"/rows={gateway.config.window_rows}"
            if catalog.hidden else ""
        ) + (
            f", providers switched off: {','.join(sorted(switched_off))}"
            if switched_off else ""
        ),
    )
    return web.json_response(
        to_models_response(entries, catalog.sources, catalog.hidden),
    )


#: The one route that is a QUESTION about a conversation rather than a turn
#: in it. Named once, because two things key off it — the usage ledger skips
#: it, and the vendor zero-guard fires only on it — and a second spelling is
#: how those two would drift apart.
COUNT_TOKENS_PATH = "/v1/messages/count_tokens"


def _canonical_path(request: web.Request) -> str:
    """The request path without the trailing slash a lenient client may send."""
    return request.path.rstrip("/") or request.path


@dataclass(frozen=True)
class RequestFacts:
    """What the handler learned that the RELAY needs after the fact.

    Assembled once in :func:`messages_handler` and carried into
    :func:`_proxy`, because both things in here are read out of the REQUEST
    (its headers, its body) and acted on when the RESPONSE ends — and a relay
    that had to re-derive them would be re-reading a body it has already
    forwarded.

    Frozen: these are observations of one request, and a mutable carrier is
    how the second request in a keep-alive connection ends up labelled with
    the first one's chat.
    """

    #: ``x-claude-code-session-id`` — the chat. ``None`` when the client sent
    #: none (curl, an SDK, a probe), which is recorded rather than invented.
    session: Optional[str]
    #: ``x-claude-code-agent-id`` — present only on a SUBAGENT's requests.
    agent: Optional[str]
    #: ``x-claude-code-parent-agent-id`` — present on a nested agent's.
    parent_agent: Optional[str]
    #: This request is :data:`COUNT_TOKENS_PATH`.
    count_tokens: bool
    #: The gateway's own bytes/4 floor over the request's body bytes.
    #: Two readers, one value: the vendor ``count_tokens`` zero-guard, and the
    #: ``message_start`` ``input_tokens`` floor for a vendor flagged
    #: ``partial_message_start_usage`` (streamed requests only — a
    #: non-streamed body carries its real usage natively). ``None`` when there
    #: is nothing to count, when the body was never parsed (the over-buffer
    #: path), or when this request has no reader for it.
    count_estimate: Optional[int]
    #: The client budgeted the 1M window this turn: the requested id carried
    #: the ``[1m]`` suffix OR the request's OWN ``anthropic-beta`` header (as
    #: the client sent it, before the gateway adds anything) carried a
    #: ``context-1m`` token. Read off the INCOMING headers, not the forwarded
    #: ones — the gateway's own :data:`CONTEXT_1M_BETA` addition must never
    #: count as the client's choice. Carried because ``requested`` alone
    #: cannot answer it: Claude Code strips the suffix itself and signals the
    #: window with the header, on every route, first-party and vendor alike.
    one_m_client: bool = False
    #: The parsed body carries image/document (base64) blocks. The context
    #: guard's density calibration is a text property; a body like this is
    #: estimated UNCALIBRATED and is not recorded as a calibration sample
    #: (:func:`_carries_binary_blocks`, review batch-2 MEDIUM-1). ``False``
    #: when the body was not parsed — the ordinary text path.
    binary_body: bool = False
    #: v0.2.105 (CL-4): the client's ``x-claude-code-compaction`` header, or
    #: ``None`` when it sent none. Read through
    #: :func:`model_router.usage.read_compaction_header` (one home for the
    #: sanitising) and written to the ledger row so a compaction call can be
    #: attributed instead of looking like a turn the user never typed.
    compaction: Optional[str] = None
    #: v0.2.105: which Claude login served this first-party request, and
    #: whether it was a fallback (:mod:`model_router.accounts`). ``None`` on
    #: a vendor route, where no Claude account answers.
    account: Optional[AccountChoice] = None
    #: This request tells the model about an account fallback: its answer is
    #: what later requests recognise the told turn by
    #: (:mod:`model_router.account_notices`).
    told: Optional[ToldTurn] = None


async def _read_login(reader: OAuthReader) -> OAuthState:
    """One login read, with the bounded wait for a CLI mid-rewrite (the
    2026-10-28 incident; see :mod:`model_router.auth`)."""
    oauth = reader.read()
    if oauth.token is None and oauth.retry_soon:
        oauth = await reader.aread_with_brief_wait()
    return oauth


async def _choose_account(
    gateway: "Gateway", headers: Mapping[str, str],
) -> "tuple[AccountChoice, OAuthState, int]":
    """The account that serves a first-party request, its login, and the
    fallback episode (``0`` when there is no fallback).

    Never refuses (owner ruling 2026-11-03): an account that cannot be used
    is replaced by the fallback account and the fallback is recorded LOUDLY
    (:meth:`AccountService.note_fallback`). Only when the fallback's own login
    is unusable does the caller answer 401 — exactly today's behaviour for
    the single-account install.
    """
    accounts = gateway.accounts
    requested, source, early = accounts.requested(headers)
    if early is None:
        reader = accounts.reader(requested)
        assert reader is not None  # noqa: S101 — `requested` resolved it
        oauth = await _read_login(reader)
        if oauth.token is not None:
            accounts.note_usable(requested)
            return AccountChoice(requested, source, requested), oauth, 0
        if requested == PRIMARY_ACCOUNT_ID:
            # The last resort itself: nothing to fall back to.
            return AccountChoice(requested, source, requested), oauth, 0
        reason = oauth.state
    else:
        reason = early
    served = accounts.fallback_for(requested)
    reader = accounts.reader(served)
    assert reader is not None  # noqa: S101 — the fallback always resolves
    oauth = await _read_login(reader)
    choice = AccountChoice(requested, source, served, reason)
    episode = accounts.note_fallback(choice)
    return choice, oauth, episode


def _route_label(decision: Route) -> str:
    """``anthropic`` or ``vendor:<id>`` — the field the access log turns on."""
    return "anthropic" if decision.is_anthropic else f"vendor:{decision.family_id}"


def _actual_window(
    gateway: "Gateway", requested: str,
) -> "tuple[Optional[int], str]":
    """The REAL window of ``requested``, and which step of the resolver said so.

    Routed through :func:`model_router.catalog.resolve_window` rather than
    re-reading the table here, so a tombstone, a damaged row and the
    positive-integer rule all mean the same thing on this path as they do in
    the picker.

    The entry is SYNTHETIC — id only — which confines the answer to the
    table steps: the tombstone check, the exact row, and (v0.2.102) the
    family floor, supplied TABLE-ONLY through
    :meth:`model_router.context_table.ContextTable.older_sibling_floor`. That
    closes the first-party gap this function shipped with: a brand-new Claude
    id the seed has not tabulated yet read ``unknown`` here — ``null``
    ``window_actual`` on every one of its rows — while the picker, whose floor
    is built over a fetched catalog, advertised the inherited window. The
    floor here reads the SAME table the resolver already holds, so it still
    fetches nothing. Only the upstream step stays out of reach, deliberately:
    it needs a built catalog, and building one can fetch two upstreams; a
    request path that could do that would put a vendor's outage inside every
    user turn. A model the table knows nothing about AT ALL therefore still
    reads ``unknown`` and the row's ``pct_actual`` is ``null``, which is the
    honest answer rather than a guessed one.
    """
    table = gateway.context.current()
    entry = CatalogEntry(id=requested, display_name=requested)
    floor_row = table.older_sibling_floor(requested)
    family_floor = (
        FamilyFloor(
            model_id=floor_row.model_id,
            window=floor_row.context_window,
            max_output=floor_row.max_output or None,
        )
        if floor_row is not None
        else None
    )
    resolution = resolve_window(entry, table=table, family_floor=family_floor)
    return resolution.window, resolution.source


def _submit_usage(
    gateway: "Gateway",
    decision: Route,
    facts: Optional[RequestFacts],
    *,
    requested: str,
    route: str,
    status: int,
    stream: bool,
    totals: Mapping[str, int],
    usage_complete: bool,
    request_bytes: int = 0,
    fallback_from: str = "",
    effort_requested: Optional[str] = None,
    effort_forwarded: Optional[str] = None,
    vendor_key: str = "",
    vendor_key_fallback: bool = False,
) -> None:
    """Write one ledger row for a finished request, or decline to.

    Declines in three cases, each for its own reason (the module docstring's
    usage policy states them together): a ``count_tokens`` call, which is a
    question about a conversation and not a turn in one; a non-2xx, whose
    numbers are not context; and a 2xx that reported no usage at all, because
    a row of zeros in a context monitor reads as "this chat is empty".
    """
    if facts is None or facts.count_tokens:
        return
    if not 200 <= status < 300:
        return
    window_actual, window_source = _actual_window(gateway, requested)
    record = build_record(
        session=facts.session,
        agent=facts.agent,
        parent_agent=facts.parent_agent,
        requested=requested,
        route=route,
        forward=decision.forward_model,
        stream=stream,
        status=status,
        totals=totals,
        usage_complete=usage_complete,
        window_actual=window_actual,
        window_source=window_source,
        one_m_client=facts.one_m_client,
        one_m_table=_one_m_table(gateway, decision, facts, requested),
        request_bytes=request_bytes,
        fallback_from=fallback_from,
        effort_requested=effort_requested,
        effort_forwarded=effort_forwarded,
        compaction=facts.compaction,
        account=facts.account.served if facts.account is not None else None,
        account_source=facts.account.source if facts.account is not None else None,
        account_fallback=(
            facts.account.fallback_reason if facts.account is not None else None
        ),
        vendor_key=vendor_key or None,
        vendor_key_fallback=True if vendor_key and vendor_key_fallback else None,
    )
    try:
        loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover — handlers always have a loop
        loop = None
    gateway.usage.submit(record, loop=loop)


def _one_m_table(
    gateway: "Gateway",
    decision: Route,
    facts: RequestFacts,
    requested: str,
) -> bool:
    """Should the TABLE answer for the client's 1M budget? (v0.2.102, X1.)

    The case: Claude Code budgets 1M for a first-party 1M-native model
    (``claude-opus-5-5``) while sending NEITHER the ``[1m]`` suffix nor the
    ``context-1m`` beta — the two explicit signals are blind to it, and the
    ledger recorded ``window_client: 200000`` for a session that reached
    791K. When no explicit signal fired, the context table is the gateway's
    one cited source for "the client natively knows this model is 1M", so
    its answer is derived here: a row whose flag or window says 1M widens
    the recorded client window.

    Two guards, both the point:

    * **first-party routes only.** Behind a custom base URL the client
      budgets an id it does not natively know at 200K unless the id carries
      the suffix — a vendor route's row must therefore NEVER be widened by
      the table, whatever the model's real window is. The derivation stands
      in for the client's NATIVE knowledge, which exists on the first-party
      route alone.
    * **an explicit signal wins.** When the client said something itself
      (``facts.one_m_client``) there is nothing to derive — and the
      derivation only ever widens, so a table row saying 200K, or no row,
      keeps the 200K default rather than guessing.
    """
    if facts.one_m_client or not decision.is_anthropic:
        return False
    try:
        row = gateway.context.current().lookup_id(requested)
    except Exception:  # noqa: BLE001 — a monitor may never break a relay
        return False
    if row is None:
        return False
    return bool(row.window_1m) or row.context_window >= ONE_M_WINDOW


def _message_start_usage_estimate(
    gateway: "Gateway", facts: Optional[RequestFacts],
) -> Optional[int]:
    """A positive ``input_tokens`` floor for a vendor that under-reports it.

    Read by the SSE rewriter's ``message_start`` splice on a vendor flagged
    ``partial_message_start_usage`` (data, ``vendors.py``). Two sources, both
    FLOORS rather than guesses, and the larger one wins:

    * the ledger's last real input+cache total for this request's own
      identity (:meth:`model_router.usage.UsageLedger.context_floor` —
      the row matching BOTH the request's session and its agent, so a
      sibling subagent's turn never stands in for the main chat). Its
      ``context_after`` is what this turn carries at minimum;
    * the request's own bytes/4 floor (``count_estimate``), which covers the
      growth since that row — the new user turn and tool results — and a
      chat whose first turn has no ledger row yet.

    ``None`` when neither has anything to say, and then the rewriter leaves
    the vendor's event untouched: the splice must lift to a measured floor or
    not at all, never to an invented number, and "not at all" is today's
    behaviour — so a failure here can never be worse than the status quo.
    """
    if facts is None:
        return None
    candidates: list[int] = []
    floor = gateway.usage.context_floor(
        session=facts.session, agent=facts.agent,
    )
    if floor is not None and floor > 0:
        candidates.append(floor)
    if facts.count_estimate is not None and facts.count_estimate > 0:
        candidates.append(facts.count_estimate)
    return max(candidates) if candidates else None


def _prompt_too_long_error(used: int, maximum: int, note: str) -> web.Response:
    """Anthropic's prompt-too-long refusal, HTTP 400, verbatim in shape.

    This exact envelope — ``invalid_request_error`` with the message
    ``prompt is too long: N tokens > M maximum`` — is what Claude Code's
    error classifier maps to its ``prompt_too_long`` class and answers with a
    REACTIVE compaction (once per turn). A vendor's native overflow error
    does not match the class, which is how a subagent ran to 983,981 tokens
    against a 983,616 ceiling and then retried the same request forever
    (2026-10-06): no compaction, no way out. Both the guard and the vendor
    overflow translation answer through THIS one builder so the shape cannot
    drift between them.

    ``note`` is appended AFTER ``maximum`` and must stay free of the
    ``N tokens > M`` shape — the client parses the message with a regex that
    stops at the second number, so anything after ``maximum`` is commentary.
    """
    return _json_error(
        400,
        "invalid_request_error",
        f"prompt is too long: {used} tokens > {maximum} maximum {note}",
    )


def _context_guard_estimate(
    gateway: "Gateway",
    facts: Optional[RequestFacts],
    payload: Optional[dict],
    raw: bytes,
) -> "tuple[Optional[int], bool]":
    """THIS request's estimated input tokens, and whether it is calibrated.

    The estimate must describe the request on the wire, not the chat's
    history: the previous turn's vendor-reported ``context_after`` is an
    ABSOLUTE that only ever rises (a refused request writes no record), so
    keying the guard on it deadlocks a session the moment one turn crosses
    the ceiling — it refuses the post-compaction request and the compaction
    request itself, forever (review CRITICAL-1, probe-verified). What the
    ledger DOES provide honestly is a DENSITY: the last accepted turn's
    vendor-reported input tokens over that turn's own body bytes
    (:meth:`model_router.usage.UsageLedger.token_ratio`, clamped to a sane
    band, stored beside the floor in the same record — no parallel tracker).
    This request's estimate is its OWN body size times that ratio, so a
    compaction — whose request body shrinks with the conversation — shrinks
    the estimate on the very next request and the guard is self-correcting.

    Returns ``(estimate, calibrated)``. Uncalibrated — no ledger row, no
    measurable body, OR a body carrying image/document blocks
    (:attr:`RequestFacts.binary_body`: base64 bytes are ~1000× denser than
    the text the ratio was measured on, so a text calibration applied to a
    vision request is a false refusal by construction, review batch-2
    MEDIUM-1) — falls back to the bytes/4 floor
    (:func:`model_router.usage.count_tokens_estimate`; on the over-buffer
    path the whole body's length over the same divisor) and the caller
    applies a LOOSER threshold — the fallback over-estimates, and the
    vendor-overflow translation is the safety net for what it lets through.
    ``(None, False)`` when nothing can be said: forward.
    """
    body_bytes = len(raw) if raw else 0
    if (
        facts is not None
        and body_bytes > 0
        and not facts.binary_body
    ):
        ratio = gateway.usage.token_ratio(
            session=facts.session, agent=facts.agent,
        )
        if ratio is not None:
            return int(body_bytes * ratio), True
    estimate = count_tokens_estimate(payload, raw=raw)
    if estimate is None and raw:
        return (
            max(
                1,
                (len(raw) + ESTIMATE_BYTES_PER_TOKEN - 1)
                // ESTIMATE_BYTES_PER_TOKEN,
            ),
            False,
        )
    return estimate, False


#: Log-once topic for the guard's table-vs-seed note (see
#: :func:`_note_guard_table_override`).
LOG_ONCE_GUARD_TABLE_OVERRIDE = "guard_table_override"

#: The shipped seed, read once for :func:`_note_guard_table_override`. The
#: seed is a static file that ships with the process, so caching it is a
#: property of the install, not of any request.
_SEED_TABLE: Optional[ContextTable] = None


def _note_guard_table_override(
    gateway: "Gateway", requested_model: str, row: ModelContext,
) -> None:
    """Say ONCE when the active table's guard window differs from the seed's.

    The guard reads ``gateway.context.current()`` — the ACTIVE table — and
    on an upgraded install the launcher's exported table (Preferences →
    Chat model context) can still carry a pre-v0.2.102 figure for a model
    the seed has since corrected (qwen3.8-max: an export with 1,000,000
    guards at 991,808 where the shipped seed says 975,424). The export wins
    per row BY DESIGN and the converge pass will refresh it on the next
    launcher boot; this note only makes the state visible, once per model
    per process, naming both values. It changes nothing.
    """
    global _SEED_TABLE
    from .catalog import _log_once  # noqa: PLC0415 — same deliberate lazy import as usage.py

    if _SEED_TABLE is None:
        _SEED_TABLE = load_seed()
    seed_row = _SEED_TABLE.lookup_id(requested_model)
    if seed_row is None or seed_row.context_window == row.context_window:
        return
    _log_once(
        LOG_ONCE_GUARD_TABLE_OVERRIDE,
        requested_model.lower(),
        logging.INFO,
        "model-gateway: context guard: the active chat-model context table "
        "gives %s a window of %d, but the shipped seed says %d — the "
        "launcher's exported table (Preferences -> Chat model context) wins "
        "per row, so the guard is using %d. Correct the row in the launcher "
        "to change this.",
        requested_model, row.context_window, seed_row.context_window,
        row.context_window,
        logger_=logger,
    )


def _context_guard(
    gateway: "Gateway",
    decision: Route,
    requested_model: str,
    payload: Optional[dict],
    raw: bytes,
    facts: Optional[RequestFacts],
) -> Optional[web.Response]:
    """Refuse, BEFORE the vendor is called, a request that cannot fit.

    Vendor-routed only, and only for a model whose REAL window the context
    table cites: the client budgets 1,000,000 tokens for any ``[1m]`` id, a
    vendor's real ceiling can be lower (qwen3.8-max: 983,616), and the delta
    is invisible until the vendor refuses it in a shape the client cannot
    recover from. The first-party route is NEVER guarded — the upstream
    answers natively with this very envelope. ``count_tokens`` calls are
    exempt too: they are questions about the conversation, not turns in it,
    and refusing one would break the client's own context probing rather
    than save a request.

    The refusal IS the recovery: the exact prompt-too-long envelope, so the
    client compacts this turn instead of spending it on a vendor 400 it will
    replay unchanged. The bias is toward FORWARDING, because the
    vendor-overflow translation (:func:`_translate_context_overflow`) is the
    safety net for what the guard lets through: a CALIBRATED estimate (this
    body's size times the chat's measured tokens-per-byte) is refused past
    ``window − margin``; an UNCALIBRATED one (bytes/4, which over-estimates
    on code) only past the RAW window. A body carrying image/document
    (base64) blocks is NOT JUDGED AT ALL — every estimate the guard can make
    for it is a text arithmetic that over-states base64 by orders of
    magnitude, so on a 200K-window model a single screenshot would be
    falsely refused and compaction cannot shrink an image to fix it (review
    batch-3 MEDIUM-R; "when in doubt, forward"). And the guard STANDS DOWN
    for a body that follows a guard refusal without meaningfully shrinking —
    the shape of the client's reactive compaction, whose body carries ≈ the
    refused history; refusing it would block this very recovery path (review
    batch-2 MEDIUM-2). Returns ``None`` to forward, response to refuse.
    """
    vendor = decision.vendor
    if vendor is None or decision.is_anthropic:
        return None
    if facts is not None and facts.count_tokens:
        return None
    row = gateway.context.current().lookup_id(requested_model)
    if row is None or row.context_window <= 0:
        return None
    _note_guard_table_override(gateway, requested_model, row)
    if facts is not None and facts.binary_body:
        # Not judged: see the docstring. Checked BEFORE the stand-down so an
        # intervening image turn does not consume a text refusal's evidence.
        return None
    body_bytes = len(raw) if raw else 0
    if facts is not None and body_bytes > 0:
        if gateway.usage.guard_stands_down(
            session=facts.session, agent=facts.agent, body_bytes=body_bytes,
        ):
            logger.info(
                "model-gateway: context guard stood down for %s on %s: the "
                "previous request for this chat was refused and this body "
                "has not shrunk — forwarding, likely the client's compaction "
                "or a retry; a vendor overflow refusal will be translated",
                _log_safe(requested_model), _log_safe(vendor.vendor_id),
            )
            return None
    estimate, calibrated = _context_guard_estimate(
        gateway, facts, payload, raw,
    )
    if estimate is None:
        return None
    margin = context_guard_margin()
    ceiling = row.context_window - margin if calibrated else row.context_window
    if estimate <= ceiling:
        return None
    if facts is not None:
        gateway.usage.note_guard_refusal(
            session=facts.session, agent=facts.agent, body_bytes=body_bytes,
        )
    logger.warning(
        "model-gateway: context guard refused %s on %s: estimated %d input "
        "tokens (%s) against a cited window of %d, threshold %d — answering "
        "prompt_too_long so the client compacts; a vendor refusal that "
        "still comes back is translated",
        _log_safe(requested_model), _log_safe(vendor.vendor_id),
        estimate,
        "calibrated: this body's bytes x the chat's token density"
        if calibrated else "uncalibrated bytes/4 floor",
        row.context_window, ceiling,
    )
    return _prompt_too_long_error(
        estimate, ceiling,
        f"(gateway guard: {vendor.short_name or vendor.vendor_id} serves "
        f"{_log_safe(decision.forward_model)} at a real ceiling of "
        f"{row.context_window} tokens — compact now)",
    )


def _translate_context_overflow(
    vendor: Vendor,
    body: bytes,
    *,
    gateway: "Gateway",
    facts: Optional[RequestFacts],
) -> Optional[web.Response]:
    """Re-emit a vendor's native context-overflow refusal as prompt-too-long.

    The second half of the incident's fix, for the requests the guard's
    estimate let through: the vendor DID refuse, in its own words
    (QwenCloud: ``"Range of input length should be [1, 983616]"``), and that
    shape is not one Claude Code maps to ``prompt_too_long`` — so without
    this translation the client retries a request the vendor will always
    refuse. Detection and the ceiling figure come from the vendor row
    (:func:`model_router.vendors.context_overflow_maximum`) — a shape this
    module never spells inline. ``None`` means "not an overflow refusal":
    the caller relays the vendor's own answer verbatim, the behaviour every
    unlisted vendor keeps.

    ``N tokens`` is the BEST known estimate — the previous turn's
    vendor-reported ``context_after`` for this ``(session, agent)`` when the
    ledger has one, else the vendor's own ceiling, which is at least a true
    sentence about the request ("at least this big") and always parses.
    """
    maximum = context_overflow_maximum(vendor, body)
    if maximum is None:
        return None
    used: Optional[int] = None
    if facts is not None:
        used = gateway.usage.context_floor(
            session=facts.session, agent=facts.agent,
        )
    if used is None or used <= 0:
        used = maximum
    logger.warning(
        "model-gateway: translated %s's native context-overflow refusal "
        "(ceiling %d per the vendor's own message) into the prompt-too-long "
        "envelope so the client compacts",
        _log_safe(vendor.vendor_id), maximum,
    )
    return _prompt_too_long_error(
        used, maximum,
        f"(gateway: {vendor.short_name or vendor.vendor_id} refused the "
        f"context size; this model's real ceiling is {maximum} tokens — "
        "compact now)",
    )


#: The access-line field for a request whose image blocks could not be
#: counted — an unparseable body, a body past the rewrite buffer, or a defect
#: in the counter. It is a VALUE, not an omission: "carried no image" reads
#: ``images=0`` and only "could not count" reads ``images=?``, so after the
#: fact the two can never be confused.
IMAGES_UNCOUNTED = "images=?"


def _count_blocks_of_type(blocks: Any, types: tuple[str, ...]) -> int:
    """Count blocks whose ``type`` is in ``types``, walking every nested
    ``content``.

    A subagent that read an image file does not put the block at the top of a
    message: it arrives inside a ``tool_result`` block's own ``content[]``
    array, so a top-level-only scan would report 0 for exactly the requests
    this count exists to identify. Any block that carries a ``content`` list
    is walked (message and ``tool_result`` shapes alike, so the count does not
    depend on where the client nested it).
    """
    if not isinstance(blocks, list):
        return 0
    total = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") in types:
            total += 1
        if "content" in block:
            total += _count_blocks_of_type(block["content"], types)
    return total


def _count_image_blocks(blocks: Any) -> int:
    """Count ``type == "image"`` blocks (the access line's ``images=N``)."""
    return _count_blocks_of_type(blocks, ("image",))


#: Content-block types whose payload is base64/binary rather than text — a
#: handful of bytes of base64 per token, where a text body carries ~2-4. The
#: context guard's density calibration is a TEXT property, so a body carrying
#: any of these is estimated UNCALIBRATED and never used to calibrate
#: (review batch-2 MEDIUM-1: a text-calibrated density applied to a vision
#: request over-estimates its tokens by orders of magnitude and refuses a
#: request the vendor would serve).
BINARY_BLOCK_TYPES = ("image", "document")


def _carries_binary_blocks(payload: Any) -> bool:
    """Whether the parsed request carries image/document (base64) blocks.

    ``False`` on anything but a positive count — this feeds a forwarding
    decision, and it must fail toward the ordinary text path; the
    vendor-overflow translation remains the net for whatever the raw-window
    rule lets through. Nested blocks are walked by the shared counter
    (:func:`_count_blocks_of_type`), so a ``tool_result``-nested screenshot
    counts too.
    """
    try:
        if not isinstance(payload, dict):
            return False
        return (
            _count_blocks_of_type(payload.get("messages"), BINARY_BLOCK_TYPES)
            > 0
        )
    except Exception:  # noqa: BLE001 — see _images_field: never cost a chat
        return False


def _images_field(payload: Any) -> str:
    """The access line's ``images=N`` — a COUNT, never a content byte.

    Whether a request carried an image is the one question the access log
    could not previously answer, and it is decisive: the gateway forwards the
    body verbatim, so an image the client never sent cannot be lost on the
    way through — but nothing recorded whether one arrived at all. A count
    answers that after the fact without logging, formatting or even reading
    a single byte of image data or message text.

    Always returns a field — ``images=?`` included — so the line can never be
    read as "no image" when the truth is "not counted"; the sentinel is the
    difference between evidence and silence. And a failure to count must not
    fail or delay the request: a diagnostic never costs a chat, so every
    defect lands on the sentinel.
    """
    try:
        if not isinstance(payload, dict):
            return IMAGES_UNCOUNTED
        return f"images={_count_image_blocks(payload.get('messages'))}"
    except Exception:  # noqa: BLE001 — a diagnostic must never cost a chat
        return IMAGES_UNCOUNTED


# ── item (f): text-only models get a text note where an image block was ──────
#: The text block that REPLACES an image when the routed model is text-only
#: (``chat_model_context.seed.json``'s ``text_only`` flag). ``{model}`` is the
#: bare forwarded id. Short and honest: it tells the model an image was there
#: and was dropped for a named reason, instead of letting it answer as though
#: nothing were attached — the silent degrade the live ``zai-image.body``
#: capture shows (glm-5.3: "I cannot see images from URLs").
TEXT_ONLY_IMAGE_NOTE = (
    "[image omitted — {model} is a text-only model and cannot see images]"
)


def _replace_image_blocks(blocks: Any, note: str) -> tuple[Any, int]:
    """Replace every ``type == "image"`` block with a text ``note``.

    Mirrors :func:`_count_image_blocks`'s traversal exactly — walking into any
    nested ``content`` list, because a subagent that read an image file puts
    the block inside a ``tool_result``'s own ``content[]``, not at the top of a
    message. Returns ``(blocks, replaced_count)``; the input is returned
    UNCHANGED (same object) when nothing was replaced, so an image-free
    request is never re-serialised.
    """
    if not isinstance(blocks, list):
        return blocks, 0
    count = 0
    out: list[Any] = []
    for block in blocks:
        if not isinstance(block, dict):
            out.append(block)
            continue
        if block.get("type") == "image":
            out.append({"type": "text", "text": note})
            count += 1
            continue
        new_block = block
        if "content" in block:
            new_content, nested = _replace_image_blocks(block["content"], note)
            if nested:
                new_block = dict(block)
                new_block["content"] = new_content
                count += nested
        out.append(new_block)
    return (out, count) if count else (blocks, 0)


def _strip_images_for_text_only(payload: Any, model_id: str) -> tuple[Any, int]:
    """Replace image blocks in ``payload['messages']`` for a text-only model.

    Returns ``(payload, replaced_count)``; ``payload`` is the same object when
    there was nothing to replace. The caller decides whether the model is
    text-only (from the catalog row) — this is the mechanism, not the policy.
    """
    if not isinstance(payload, dict):
        return payload, 0
    note = TEXT_ONLY_IMAGE_NOTE.format(model=model_id)
    messages, count = _replace_image_blocks(payload.get("messages"), note)
    if not count:
        return payload, 0
    patched = dict(payload)
    patched["messages"] = messages
    return patched, count


def _apply_text_only_images(
    payload: Any, gateway: "Gateway", model_id: str,
) -> tuple[Any, int]:
    """Replace image blocks IFF ``model_id`` is a text-only model.

    One guarded call covers both the capability lookup and the rewrite, so a
    defect in either abandons the whole step and the client's own bytes go on
    unchanged (:func:`_guarded`). ``text_only`` is a property of the MODEL,
    resolved from the shipped seed via
    :meth:`model_router.context_table.ContextTable.is_text_only` — so the one
    ``glm-5.3`` row answers for both the z.ai and the qwen route that serve it,
    and neither a launcher export that predates the field nor a per-vendor
    window override can silently reset it (review S3). Returns
    ``(payload, replaced_count)``.
    """
    if not gateway.context.current().is_text_only(model_id):
        return payload, 0
    return _strip_images_for_text_only(payload, model_id)


def _apply_clear_thinking(
    payload: Any, gateway: "Gateway", model_id: str,
) -> "tuple[Any, bool]":
    """Set ``thinking.clear_thinking`` IFF a cited seed row carries the field.

    v0.2.102 item A8 (OD-10): the value comes from the shipped seed row —
    :meth:`model_router.context_table.ContextTable.clear_thinking`, the same
    carry discipline as ``text_only`` — and ``None`` (the default, a row the
    seed does not flag) means NOT SENT. The field is only ever MERGED into a
    ``thinking`` param the request already carries: adding a ``thinking``
    param to a request that had none would turn a plain completion into a
    thinking one (and trip every validator that comes with that), which is a
    different request, not a shaping of it. Returns ``(payload, changed)``.
    """
    if not isinstance(payload, dict):
        return payload, False
    value = gateway.context.current().clear_thinking(model_id)
    if value is None:
        return payload, False
    thinking = payload.get("thinking")
    if not isinstance(thinking, dict):
        return payload, False
    if thinking.get("clear_thinking") == value:
        return payload, False
    new_thinking = dict(thinking)
    new_thinking["clear_thinking"] = value
    new_payload = dict(payload)
    new_payload["thinking"] = new_thinking
    return new_payload, True


def _access_line(
    *,
    requested: str,
    route: str,
    forward: str,
    status: int,
    started: float,
    stream: bool,
    extra: str = "",
) -> str:
    """One line per request, in ONE shape, with no body and no credential.

    The incident this closes had a gateway that logged nothing per request:
    when a session started answering from the wrong upstream there was no
    record of which model the CLIENT had asked for, so a four-hour model flip
    could only be reconstructed from a 951 MB transcript. ``requested`` is
    therefore the first field — it is the one the log could not previously
    answer, and it differs from ``forward`` exactly when the gateway did
    something (namespace stripped, ``[1m]`` removed).
    """
    elapsed_ms = int((time.monotonic() - started) * 1000)
    # repr(), not the bare string: the model id is CLIENT-controlled, and a
    # newline in it would forge a second log line — a request could then
    # write a convincing "requested=… status=200" entry for a call that never
    # happened. repr escapes the newline and quotes the value, so a forged id
    # is visible AS an id.
    line = (
        f"model-gateway: requested={(requested or '-')!r} route={route} "
        f"forward={(forward or '-')!r} status={status} ms={elapsed_ms} "
        f"stream={str(bool(stream)).lower()}"
    )
    # The scrub lives HERE, on the one builder every access line goes through,
    # rather than at the five call sites — ``extra`` is assembled by callers
    # out of request paths, methods and refusal reasons, and "one request, one
    # line" has to hold for all of them or it holds for none. repr() above
    # already escapes a newline inside the model ids; this closes the fields
    # it does not reach.
    return _log_safe(f"{line} {extra}" if extra else line)


#: How often ONE peer's unauthorised refusals reach the log.
#:
#: Every other access line in this file is caused by a caller that ALREADY
#: holds the host token, so it is self-limiting: to make the daemon write a
#: line you must first have the capability. A 401 line is the only one an
#: uncredentialed local process can cause, and the daemon's own log is not
#: rotated while it runs — so without a cap, "make the refusal visible" is
#: also "let anything on this machine grow my log for free". One line per
#: peer per minute keeps a probe visible and bounds the amplification.
#:
#: Nothing is dropped silently: the next line that IS emitted carries
#: ``suppressed=N``, so a burst reads as a burst rather than as one probe.
UNAUTHORISED_LOG_WINDOW_S = 60.0


def _log_unauthorised(
    gateway: "Gateway", request: web.Request, *, started: float,
) -> None:
    """ONE access line for a request refused at the door. Rate-capped.

    The same shape as every other terminal outcome, which is the whole
    point: "one line per request" has to include the request that never got
    past the token check, or an unauthenticated probe is the single thing
    the log stays silent about — and that is the one a user asks about.

    Carries the METHOD and the PATH and nothing else. No header values, no
    token bytes (not a prefix, not a length), no body — on this path the
    body is never even read. The path is ``repr``'d for the same reason the
    model id is: it is client-controlled, and a newline in it would forge a
    second log line.
    """
    peer = _peer_host(request) or "-"
    suppressed = gateway.note_unauthorised(peer, time.monotonic())
    if suppressed is None:
        return
    extra = f"reason=unauthorised method={request.method} path={request.path!r}"
    if suppressed:
        extra = f"{extra} suppressed={suppressed}"
    logger.info(
        _access_line(
            requested="-",
            route="refused",
            forward="-",
            status=401,
            started=started,
            stream=False,
            extra=extra,
        )
    )


def _unauthorised() -> web.Response:
    return _json_error(
        401,
        "authentication_error",
        "missing or wrong model-gateway host token. Point the client at this "
        "gateway through the launcher, or read the token path with "
        "`vct-model-gateway --print-token-path`.",
    )


def _read_json_string(
    buf: bytes, start: int, end: int,
) -> "tuple[Optional[str], int]":
    """The JSON string literal starting at ``buf[start]``, and where it ends.

    ``start`` must be the opening quote. Escapes are honoured while looking
    for the closing one — an escaped quote inside a value must not end it —
    and the literal is decoded by :mod:`json` itself rather than by hand, so
    an escaped id is read exactly as the upstream will read it. Returns
    ``(None, …)`` when the literal is truncated or invalid, which is a normal
    outcome here: the buffer is a PREFIX of the body.
    """
    i = start + 1
    while i < end:
        c = buf[i]
        if c == 0x5C:  # backslash — the next byte is escaped, whatever it is
            i += 2
            continue
        if c == 0x22:  # the closing quote
            try:
                text = json.loads(buf[start:i + 1])
            except (ValueError, UnicodeDecodeError):
                return None, i + 1
            return (text if isinstance(text, str) else None), i + 1
        i += 1
    return None, end


class HeadField(NamedTuple):
    """A top-level field read out of a body the gateway did not parse.

    ``value`` is the decoded text. ``start`` and ``end`` bound the RAW literal
    inside the buffer — quotes included for a string — so a caller can splice
    a replacement into the bytes without re-encoding, or even parsing, the
    body around it. That is the whole reason the span is carried: on the
    over-buffer path there is no parsed body to edit, and the one edit the
    gateway still owes the request is a substitution of exactly this literal
    (see :func:`_splice_literal`).
    """

    value: str
    start: int
    end: int


def _splice_literal(buf: bytes, field: HeadField, replacement: str) -> bytes:
    """``buf`` with ``field``'s literal replaced by ``replacement``, encoded.

    The ONE edit made to a body that outgrew the rewrite buffer, and it is
    made because the thing being replaced is the GATEWAY's own invention: the
    ``claude-gw/`` namespace and Claude Code's ``[1m]`` suffix are client-side
    spellings that no upstream has ever heard of (see
    :mod:`model_router.routing`). Forwarding them verbatim would be forwarding
    a request only the gateway could have broken — the opposite of the reason
    this path exists. Everything else stays untouched: the tool-id repair is a
    correction of a VENDOR's output and skipping it costs a cosmetic id, not
    the request.

    ``json.dumps`` writes the replacement, so an id needing escapes is encoded
    the way the upstream's parser reads it rather than by string surgery.
    """
    return (
        buf[:field.start]
        + json.dumps(replacement).encode("utf-8")
        + buf[field.end:]
    )


def _shallow_top_level_fields(head: bytes) -> "dict[str, HeadField]":
    """The top-level scalar fields of a JSON object, read from its head.

    Used on ONE path: a request body too big to hold, where the gateway still
    has to know which upstream and which credential it is for. It reads only
    what it can prove is at the top level — a ``"model"`` nested inside a
    message, or one inside a string, is at a depth this walk tracks and is
    never mistaken for the request's own. That exactness is the point: a
    regex would send somebody's conversation to the wrong vendor, with the
    wrong key, on a body it never parsed.

    Duplicate top-level keys are read LAST-wins, which matches every JSON
    parser an upstream will use — but only within the scanned window: a
    second ``"model"`` sitting past :data:`HEAD_SCAN_BYTES` is invisible here
    while the upstream would honour it. A body with two top-level ``model``
    keys is malformed by convention rather than by grammar, and the outcome
    (the first one routes, the upstream sees the second) is documented rather
    than guarded, because guarding it would mean parsing the whole body —
    which is the thing this path exists to avoid.

    Values come back as :class:`HeadField` — the decoded text plus the span
    of the raw literal, which is what makes a splice possible (a string's
    contents, quotes excluded, but a span that INCLUDES them; a bare literal's
    spelling, e.g. ``"true"``). Containers are skipped, so nothing nested is
    returned. Missing is missing: a field sitting after a container longer
    than :data:`HEAD_SCAN_BYTES` is simply not found, and the caller decides
    what an absence means.
    """
    out: "dict[str, HeadField]" = {}
    end = min(len(head), HEAD_SCAN_BYTES)
    i = 0
    while i < end and head[i] in b" \t\r\n":
        i += 1
    if i >= end or head[i] != 0x7B:  # not a JSON object
        return out
    i += 1
    depth = 1
    expect_key = True
    key: Optional[str] = None
    while i < end:
        c = head[i]
        if c in b" \t\r\n":
            i += 1
            continue
        if c == 0x22:  # a string literal
            literal_start = i
            text, i = _read_json_string(head, i, end)
            if depth != 1:
                continue  # inside a container: read past it, keep nothing
            if text is None:
                return out  # truncated mid-literal; nothing after it is sound
            if expect_key:
                key = text
            else:
                if key is not None:
                    out[key] = HeadField(text, literal_start, i)
                key = None
            continue
        if depth == 1:
            if c == 0x3A:  # ':'
                expect_key = False
                i += 1
                continue
            if c == 0x2C:  # ','
                expect_key = True
                key = None
                i += 1
                continue
            if c == 0x7D:  # '}' — the whole object fit inside the head
                return out
            if c in b"{[":
                depth += 1
                i += 1
                continue
            start = i  # a bare literal: number, true, false, null
            while i < end and head[i] not in b",}] \t\r\n":
                i += 1
            if i == start:
                # NO PROGRESS. The byte here is one this scan has no branch
                # for and the literal scan stops on immediately — a ``]`` at
                # depth 1, i.e. a malformed body (``{"a":1]``, ``{"model":]``).
                # Continuing would re-examine the same byte forever, on the
                # EVENT LOOP: one such request froze the whole daemon, every
                # other session included. A body this broken has no readable
                # model, which is the caller's "cannot route" case, so
                # stopping here is also the honest answer.
                return out
            if key is not None and not expect_key:
                out[key] = HeadField(
                    head[start:i].decode("ascii", "replace"), start, i,
                )
            key = None
            continue
        if c in b"{[":
            depth += 1
        elif c in b"}]":
            depth -= 1
            if depth == 1:
                key = None  # the value that opened it is finished
        i += 1
    return out


async def _drain(content: aiohttp.StreamReader) -> int:
    """Read and discard whatever is left of a request body. Never raises.

    Precautionary, and measured rather than assumed: answering while the
    client is still uploading is the classic way a carefully-worded error is
    replaced by a connection reset in the client's write path. Against
    aiohttp's OWN client it is NOT reproducible — 8 MiB and 24 MiB bodies
    answered early both arrive complete, with no ``Connection: close`` — so
    this is not credited with fixing a symptom seen here. It is kept because
    the clients that actually talk to this daemon are not aiohttp (Node's
    undici, curl, the Python SDK), the cost is one pass over bytes already on
    the wire, and "finish reading the request before answering it" is the
    behaviour every HTTP client is written against.

    Errors are swallowed on purpose: the client hanging up mid-drain is the
    normal way this ends, and there is nothing left to report it to.
    """
    dropped = 0
    try:
        async for chunk in content.iter_any():
            dropped += len(chunk)
    except (
        ConnectionResetError,
        ConnectionAbortedError,
        aiohttp.ClientError,
        asyncio.TimeoutError,
    ):
        pass
    return dropped


async def _stream_after(
    head: bytes, content: aiohttp.StreamReader,
) -> AsyncIterator[bytes]:
    """The bytes already buffered, then the rest of the client's body.

    :func:`_buffer_bounded` stops holding at the chunk that crossed the bound
    and leaves the remainder in the reader, so this replays the head and then
    follows the stream: no byte is read twice and none is dropped.
    """
    if head:
        yield head
    async for chunk in content.iter_any():
        yield chunk


def _rung_key(route: Any) -> tuple:
    """A ladder rung's identity: ``(vendor id, forwarded model)`` — two
    models of ONE vendor are two rungs (review C-L5)."""
    vendor = getattr(route, "vendor", None)
    vendor_id = vendor.vendor_id if vendor is not None else ""
    return (vendor_id, str(getattr(route, "forward_model", "") or "").lower())


def _first_servable_rung(
    decision: Any,
    first: Any,
    switched_off: "frozenset[str] | set[str]",
    next_rung: Callable[[Any], Any],
    *,
    on_skip: Optional[Callable[[Any], None]] = None,
) -> Any:
    """The first rung from ``first`` on whose vendor is NOT switched off, or
    ``None``. Pure walk (review C-L5): a rung of the same vendor as the failed
    route is a legitimate next rung — only the SKIP walk guards against a
    cyclic table, keyed on ``(vendor, model)``, so it can never stand a real
    rung down."""
    seen = {_rung_key(decision)}
    rung = first
    while rung is not None:
        vendor_id = rung.vendor.vendor_id if rung.vendor is not None else ""
        if vendor_id not in switched_off:
            return rung
        key = _rung_key(rung)
        if key in seen:
            return None  # a cyclic table: stand the walk down
        seen.add(key)
        if on_skip is not None:
            on_skip(rung)
        rung = next_rung(rung)
    return None


def _ladder_escalation(
    *,
    request: web.Request,
    gateway: "Gateway",
    decision: Route,
    payload: Optional[dict],
    requested_model: str,
    stream_requested: bool,
    started: float,
    images: str,
    facts: Optional[RequestFacts],
    fallback_from: str = "",
) -> "Optional[Callable[[str], Awaitable[Optional[web.StreamResponse]]]]":
    """The OD-9 escalation for one rung, as a callable the proxy can invoke.

    Returns ``None`` when this route has no next rung
    (:func:`model_router.routing.fallback_route`), the body was never parsed
    (an unparseable or over-buffer request cannot be re-shaped for a different
    model, so the ladder stands down and the refusal is relayed), or — batch-6
    B-1, coordinator 2026-10-07 — the route is a VENDOR route the request did
    not arrive at by fallback (``fallback_from`` empty): the vendor→vendor
    edges belong to the ladder's own chain, never to a model the user picked.
    The returned
    callable takes the failed rung's quota EVIDENCE (``quota_evidence_fields``
    plus the upstream status, as one string) and answers the NEXT rung's
    response, or ``None`` when the rung could not be served at all — no vendor
    key, or the context guard refuses the request for the rung's model — in
    which case the caller falls back to its own refusal path. Never raises
    past ``_guarded``: a shaping failure sends the UNshaped bytes on rather
    than failing the rung.

    The escalation re-runs the SAME vendor shaping the ordinary path runs
    (id restoration, thinking-signature restoration, effort translation,
    ``clear_thinking``, text-only images, context guard) against the RUNG's
    model — a fallback request is a full request, not a patched relay — and
    it carries ITS OWN escalation for the rung after it, so the ladder is
    walked to its end or not at all. R15: the escalated attempt's access
    line and ledger row both say it was a fallback (``fallback_from`` names
    the rung that was left; ``forward`` names the model that answered), so no
    remap is ever silent.
    """
    next_decision = fallback_route(decision, vendors=gateway.vendors)
    if next_decision is not None and payload is not None:
        # v0.2.106: a rung whose vendor the user switched OFF (launcher Home →
        # Model providers) is SKIPPED — a disabled subscription's quota is
        # never spent by a fallback either, and its key is not probed for it.
        # The chain is walked to the first servable rung (the caller relays
        # the ORIGINAL refusal when none is left — the ladder never
        # fabricates a success). The seen-set stands the walk down on a
        # cyclic table rather than looping forever. TTL-cached and fail-open
        # like every read of the switch (model_router.provider_switch).
        def _skipped(rung: Route) -> None:
            rung_vendor = rung.vendor.vendor_id if rung.vendor is not None else ""
            logger.info(
                "model-gateway: fallback ladder skips %s %s for %s: %s",
                rung_vendor, rung.forward_model, _log_safe(requested_model),
                provider_switch.refusal_text(
                    rung_vendor,
                    vendor_display_name(rung.vendor)
                    if rung.vendor is not None else rung_vendor),
            )

        next_decision = _first_servable_rung(
            decision, next_decision, provider_switch.disabled_vendors(),
            lambda rung: fallback_route(rung, vendors=gateway.vendors),
            on_skip=_skipped)
    if next_decision is None or payload is None:
        return None
    if facts is not None and facts.count_tokens:
        # A count_tokens call is a question about the conversation, not a
        # turn in it (the same exemption the context guard makes): spending
        # another vendor's quota to answer one is a cost with no reader.
        return None
    if decision.vendor is not None and not fallback_from:
        # Batch-6 B-1 (coordinator, 2026-10-07): the vendor→vendor edges are
        # the LADDER's, not a general proxy. A vendor route is armed only
        # when the attempt ARRIVED there by fallback (``fallback_from`` is
        # the rung it escaped); a user who PICKED this vendor model made a
        # deliberate capability/cost choice, and its refusal is relayed for
        # the client's own retry to own. The first-party haiku-slot entry
        # edge above stays route-keyed, so the ladder's chain is walked in
        # full for the slot it exists for.
        return None
    vendor = next_decision.vendor
    assert vendor is not None  # noqa: S101 — guaranteed by fallback_route
    from_label = f"{_route_label(decision)}:{decision.forward_model}"

    async def escalate(evidence: str) -> "Optional[web.StreamResponse]":
        key_result = await gateway.keys.aresolve(vendor)
        if not key_result.key:
            logger.info(
                "model-gateway: fallback ladder cannot use %s %s for %s: no "
                "vendor key resolved (%s); relaying the original refusal",
                vendor.vendor_id, next_decision.forward_model,
                _log_safe(requested_model), key_result.problem or "-",
            )
            return None
        shaped = dict(payload)
        shaped["model"] = next_decision.forward_model
        headers = gateway.forward_headers(request)
        headers[vendor.auth_header] = f"{vendor.auth_scheme}{key_result.key}"
        headers["Content-Type"] = "application/json"
        headers.setdefault("anthropic-version", DEFAULT_ANTHROPIC_VERSION)
        # The same guarded passes the ordinary vendor path runs, against the
        # RUNG's model and id map. Each degrades to "send the client's bytes"
        # on failure — a fallback that shapes worse than the main path would
        # be a fallback that fails differently, not better.
        restored = _guarded(
            restore_vendor_ids, shaped, gateway.id_map(vendor),
            what="fallback vendor id restoration",
        )
        if restored is not _ABANDON:
            shaped, _changed = restored
        unmarked = _guarded(
            unmark_thinking_signatures, shaped,
            what="fallback thinking-signature restoration",
        )
        if unmarked is not _ABANDON:
            shaped, _changed = unmarked
        effort = _guarded(
            translate_effort, shaped, vendor.vendor_id,
            next_decision.forward_model, what="fallback effort translation",
        )
        if effort is not _ABANDON:
            shaped, _changed = effort
        cleared = _guarded(
            _apply_clear_thinking, shaped, gateway,
            next_decision.forward_model, what="fallback clear_thinking shaping",
        )
        if cleared is not _ABANDON:
            shaped, _changed = cleared
        images_pair = _guarded(
            _apply_text_only_images, shaped, gateway,
            next_decision.forward_model,
            what="fallback text-only image replacement",
        )
        if images_pair is not _ABANDON:
            shaped, _changed = images_pair
        # The guard judges the request against the RUNG's real window, before
        # the rung is called — the same pre-emption the ordinary path gives
        # every vendor request. A refusal here means the rung cannot serve
        # this conversation at its size; the caller relays the ORIGINAL
        # refusal rather than swapping one dead end for another.
        raw = json.dumps(shaped, **COMPACT_JSON).encode("utf-8")
        guard = _context_guard(
            gateway, next_decision, next_decision.forward_model, shaped, raw,
            facts,
        )
        if guard is not None:
            logger.info(
                "model-gateway: fallback ladder skipped %s %s for %s: the "
                "context guard refuses the request at that model's window",
                vendor.vendor_id, next_decision.forward_model,
                _log_safe(requested_model),
            )
            return None
        url = f"{next_decision.upstream}{_canonical_path(request)}"
        if request.query_string:
            url = f"{url}?{request.query_string}"
        # v0.2.102: the escalated attempt gets its OWN effort pair — the
        # request is the client's (``payload``), but the rung's shaping above
        # (including ITS effort translation) is what goes upstream, and a
        # fallback row must not record the rung the request escaped.
        escalation_effort_requested = _guarded(
            requested_effort, payload, what="effort observability",
        )
        escalation_effort_forwarded = _guarded(
            requested_effort, shaped, what="effort observability",
        )
        return await _proxy(
            request,
            gateway,
            next_decision,
            url,
            headers,
            raw,
            requested_model=requested_model,
            stream_requested=stream_requested,
            started=started,
            note=(
                f"note=model_fallback fallback_from={from_label} {evidence}"
            ).strip(),
            images=images,
            facts=facts,
            allow_oauth_retry=False,
            # v0.2.111: the rung's own key name — its vendor's entry decides
            # whether that key may fall back to the vendor's next one.
            key_name=key_result.resolved_from or "",
            effort_requested=(
                escalation_effort_requested
                if escalation_effort_requested is not _ABANDON
                else None
            ),
            effort_forwarded=(
                escalation_effort_forwarded
                if escalation_effort_forwarded is not _ABANDON
                else None
            ),
            ladder_escalate=_ladder_escalation(
                request=request,
                gateway=gateway,
                decision=next_decision,
                payload=shaped,
                requested_model=requested_model,
                stream_requested=stream_requested,
                started=started,
                images=images,
                facts=facts,
                # The rung attempt DID arrive by fallback — this is what arms
                # its own next edge (B-1): the chain continues from here.
                fallback_from=from_label,
            ),
            fallback_from=from_label,
        )

    return escalate


def _carry_fallback_notices(
    gateway: "Gateway", choice: AccountChoice, episode: int, forward_payload: dict,
) -> tuple:
    """:func:`model_router.account_notices.carry_notices` for this request:
    its history's own notices back in place, and a new one on its last turn
    when a fallback serves it and the conversation was not told yet."""
    return carry_notices(
        gateway.accounts.notices,
        forward_payload,
        (lambda: (choice.requested, episode, gateway.accounts.notice_for(choice)))
        if choice.fell_back else None,
    )


async def messages_handler(request: web.Request) -> web.StreamResponse:
    """Proxy ``/v1/messages`` and ``/v1/messages/count_tokens``.

    The body is BUFFERED, not streamed through: the routed model name has to
    be in the forwarded bytes, and on a vendor route the tool ids have to be
    restored, so on the ordinary path the gateway is not a pass-through. What
    it will hold to do that is
    :attr:`model_router.config.GatewayConfig.rewrite_buffer_bytes` (default
    :data:`model_router.config.REWRITE_BUFFER_LIMIT_BYTES`, 32 MiB — above
    Anthropic's own documented request ceiling, so every body the first-party
    upstream can accept is rewritten).

    Past that bound the request is still SERVED, because the gateway refuses
    nothing for size (see the body-size policy in the module docstring). The
    body is not parsed and not held: the buffered head is forwarded and the
    rest of the client's stream follows it, with no rewrite, and the upstream's
    own answer is relayed. Two consequences, both deliberate:

    * only the routing fields are read out of the head
      (:func:`_shallow_top_level_fields`) — enough to choose the upstream and
      the credential, and nothing more. A body whose ``model`` is not readable
      there cannot be routed at all and is the ONE size-related refusal left
      (400, ``reason=model_unreadable_in_head``): it is unroutable, not too
      big;
    * the body is forwarded as it arrived apart from ONE substitution: the
      model id literal is spliced to the routed name
      (:func:`_splice_literal`), because the ``claude-gw/`` namespace and the
      ``[1m]`` suffix are the gateway's OWN spellings and no upstream knows
      them. The tool-id repair does not run — it needs the whole body, and it
      corrects a vendor's output rather than the request. So an oversized
      request is answered by the upstream, on its merits, which is the point
      of this path.
    """
    gateway: Gateway = request.app[APP_KEY]
    # Taken BEFORE the auth check, so every outcome below — including the
    # two that answer without reading the body — measures the same thing:
    # elapsed since this request reached the handler.
    started = time.monotonic()
    if not gateway.authorised(request):
        _log_unauthorised(gateway, request, started=started)
        return _unauthorised()
    # "Warm while chats flow" (owner, 2026-09-23): a synchronous O(1) signal
    # that may schedule ONE background usage refresh per interval. Nothing is
    # awaited here, and a defect in it is guarded like every optional pass —
    # it can never delay, fail or alter this request. The client's own
    # user-agent rides along, relayed: a quota vendor whose edge gates on it
    # (the kimi row) is asked as the client whose chat scheduled the refresh.
    _guarded(
        gateway.usage_windows.note_activity,
        request.headers.get(USER_AGENT_HEADER) or None,
        what="usage-window activity signal",
    )

    buffer_limit = gateway.config.rewrite_buffer_bytes
    raw, over_buffer = await _buffer_bounded(request.content, buffer_limit)
    payload: Optional[dict] = None
    #: The body could not be parsed at all, so nothing about it is known and
    #: nothing about it is changed — see the ``except`` below.
    unparseable = False
    #: Where the model id sits in ``raw``, on the over-buffer path only. The
    #: span is what lets the routed name reach the upstream without the body
    #: being parsed — see :func:`_splice_literal`.
    model_field: Optional[HeadField] = None
    #: The access line's image-block count. The sentinel until a parsed body
    #: says otherwise: an over-buffer or unparseable body is never parsed a
    #: second time just to count it, and "not counted" must not read as "0".
    images_field = IMAGES_UNCOUNTED
    #: The effort selector the CLIENT sent (v0.2.102, register item
    #: 2026-10-10), read off the parsed body BEFORE any shaping pass can
    #: touch it — this is the observation, and ``effort_forwarded`` below is
    #: what actually goes upstream after the rewrites. ``None`` until a
    #: parsed body says otherwise: the over-buffer and unparseable paths
    #: never learn it, and absent stays absent rather than becoming a guess.
    effort_requested: Optional[str] = None
    if over_buffer:
        # Deliberately NOT parsed and deliberately NOT refused: the body is
        # past what this daemon will hold, so it goes upstream as a stream and
        # only the fields that decide WHERE are read out of the head.
        head = _shallow_top_level_fields(raw)
        model_field = head.get("model")
        requested_model = model_field.value if model_field is not None else ""
        # Best effort, and only for the log: on a real oversized body the
        # ``stream`` flag usually sits after the messages array, past the
        # window this scan looks at.
        stream_field = head.get("stream")
        stream_requested = (
            stream_field is not None and stream_field.value == "true"
        )
        if not requested_model:
            logger.info(
                _access_line(
                    requested="-",
                    route="refused",
                    forward="-",
                    status=400,
                    started=started,
                    stream=stream_requested,
                    extra=(
                        f"reason=model_unreadable_in_head "
                        f"bytes>={buffer_limit} scan={HEAD_SCAN_BYTES}"
                    ),
                )
            )
            # Finish reading before answering — see `_drain` for what that
            # is and is not evidenced to prevent.
            await _drain(request.content)
            return _json_error(
                400,
                "invalid_request_error",
                "this request body is larger than the model gateway will "
                f"hold ({buffer_limit} bytes) and its `model` field is not in "
                f"the first {HEAD_SCAN_BYTES} bytes, so there is no way to "
                "tell which upstream it is for. Nothing here is refused for "
                "its size — a body this large is forwarded unrewritten as "
                "soon as the model can be read. Send `model` as an early "
                "field.",
            )
    else:
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("body is not a JSON object")
        except (ValueError, RecursionError) as exc:
            # NOT a gateway 400. Native sends whatever the client produced and
            # the API judges it, so a body this daemon cannot parse — a
            # truncated write, a 2000-deep structure that blows the recursive
            # decoder, an encoding the client and json disagree about — is
            # forwarded to the first-party upstream exactly as it arrived,
            # with the client's own headers, and ITS verdict is relayed. The
            # gateway inventing a 400 here would be the one thing that cannot
            # happen natively: a refusal the user cannot appeal to anyone.
            logger.info(
                "model-gateway: request body not parseable (%s); forwarding "
                "it to the first-party upstream unread", _log_safe(exc),
            )
            unparseable = True
            requested_model = ""
            stream_requested = False
        else:
            payload = parsed
            requested_model = payload.get("model") or ""
            stream_requested = bool(payload.get("stream"))
            # Counted from the ALREADY-PARSED body — no second parse, and the
            # bytes that go upstream are untouched by it either way.
            images_field = _images_field(payload)
            # Same discipline: read the effort off the body the CLIENT sent,
            # before the shaping passes below can rewrite it. A defect in the
            # reader costs the OBSERVATION (stays None), never the request.
            effort_read = _guarded(
                requested_effort, payload, what="effort observability",
            )
            if effort_read is not _ABANDON:
                effort_requested = effort_read

    decision: "Route | RouteError"
    if unparseable:
        # There is no model to route on, so the route is the one that needs
        # none: the user's own first-party account, which is where an
        # unrouted Claude Code request goes natively.
        decision = Route(
            upstream=gateway.anthropic.upstream,
            forward_model="",
            vendor=None,
            family_id=gateway.anthropic.family_id,
            is_anthropic=True,
        )
    else:
        decision = route_model(
            requested_model, gateway.vendors, gateway.anthropic,
            known_ids=gateway.catalog.known_vendor_ids(),
        )
    if isinstance(decision, RouteError):
        logger.info(
            _access_line(
                requested=str(requested_model),
                route="refused",
                forward="-",
                status=decision.status,
                started=started,
                stream=stream_requested,
                # ``images_field`` leads, exactly as it does on a proxied
                # line. A refusal is still a request that CARRIED images, and
                # omitting the field here would leave the one reader who most
                # needs the count — someone asking why a request was refused —
                # unable to tell "carried none" from "was never counted", the
                # exact confusion the sentinel exists to remove.
                extra=f"{images_field} reason={decision.reason}",
            )
        )
        return _json_error(decision.status, "invalid_request_error", decision.message)

    def log_local(status: int, reason: str) -> None:
        """A gateway-side refusal, in the SAME shape as every other outcome.

        "One line per request" has to mean every terminal outcome, refusals
        included — a request that dies here (no Claude login, no vendor key)
        is exactly the kind that gets reported as "the gateway is broken",
        and it must not be the one case the log is silent about.
        """
        logger.info(
            _access_line(
                requested=str(requested_model),
                route=_route_label(decision),
                forward=decision.forward_model,
                status=status,
                started=started,
                stream=stream_requested,
                # Same field set as every other terminal outcome, for the
                # same reason: "in the SAME shape" has to include the fields,
                # or the shape claim is only about the field ORDER.
                extra=f"{images_field} reason={reason}",
            )
        )

    # v0.2.106: a vendor the user switched OFF (launcher Home → Model
    # providers) is refused HERE, locally — never forwarded, never a key
    # probe, never a ladder rung. The picker already hides its rows, so the
    # request that still arrives named one (a stale picker, a pinned
    # definition, a hand-written id) gets the cause and the remedy in words.
    # First-party routes carry no vendor and are never touched. The read is
    # TTL-cached and fails OPEN (an unreadable setting disables nothing — see
    # model_router.provider_switch).
    if decision.vendor is not None:
        vendor_id = decision.vendor.vendor_id
        if vendor_id in provider_switch.disabled_vendors():
            log_local(403, "provider_disabled")
            return _json_error(
                403,
                "permission_error",
                f"{provider_switch.refusal_text(vendor_id, vendor_display_name(decision.vendor))} "
                f"The request for {str(requested_model)!r} was not forwarded.",
            )

    # Everything the RELAY will need about this request once the RESPONSE
    # ends. Assembled here because this is the last point at which both the
    # client's headers and its parsed body are in hand.
    session, agent, parent_agent = read_identity(request.headers)
    is_count_tokens = _canonical_path(request) == COUNT_TOKENS_PATH
    facts = RequestFacts(
        session=session,
        agent=agent,
        parent_agent=parent_agent,
        count_tokens=is_count_tokens,
        # Only two vendor-routed shapes can need it — a count_tokens call
        # (the zero-guard) and a STREAMED request to a vendor measured to
        # under-report its message_start usage (the floor splice) — and
        # computing it otherwise would run for an answer nobody reads. The
        # floor is read off the request's OWN body bytes (``raw``, already in
        # hand), not a fresh ``json.dumps`` of the parsed conversation: one
        # computation per request, nothing per streamed event.
        count_estimate=(
            count_tokens_estimate(payload, raw=raw)
            if not decision.is_anthropic
            and (
                is_count_tokens
                or (
                    stream_requested
                    and decision.vendor is not None
                    and decision.vendor.partial_message_start_usage
                )
            )
            else None
        ),
        # The client's OWN 1M signal, read off the INCOMING headers: the
        # suffix half the router already caught, plus the beta header the
        # client sends on ordinary traffic (it resolves the suffix itself).
        # Both spellings, every route — a vendor id is budgeted against the
        # same client arithmetic.
        one_m_client=(
            decision.one_m_requested
            or CONTEXT_1M_BETA_MARKER in request.headers.get(
                "anthropic-beta", "",
            )
        ),
        binary_body=_carries_binary_blocks(payload),
        # CL-4: attribution only — nothing routes or shapes on this value.
        compaction=read_compaction_header(request.headers),
    )

    headers = gateway.forward_headers(request)
    # ``None`` on the over-buffer path — there is no parsed body to rewrite,
    # and every rewrite below is guarded by that rather than by re-testing the
    # size.
    forward_payload: Optional[dict] = payload
    mutated = False
    #: A repair pass was abandoned (:func:`_guarded`). It rides to the access
    #: line in ``note`` rather than being logged separately, so one request
    #: still means one line.
    rewrite_failed = False
    #: Per-transform access-line counters (items a/f). Each rides in ``note``
    #: so an operator can see WHICH request-shaping fired without the gateway
    #: logging any body. Zero/False on the first-party route and on the
    #: over-buffer path, where the vendor transforms do not run.
    effort_translated = False
    text_only_images_omitted = 0
    clear_thinking_applied = False
    #: v0.2.111: the secret NAME of the vendor key sent (vendor route only).
    vendor_key_name = ""
    account_note = ""
    if decision.is_anthropic:
        # v0.2.105: WHICH login serves this request (``x-vco-account``, else
        # the default account), with the loud fallback when it cannot be
        # used. The bounded re-read for a CLI mid-rewrite (2026-10-28: three
        # minutes of 401 ``claude_login_unavailable``) happens inside, per
        # account — see `_read_login`.
        choice, oauth, episode = await _choose_account(gateway, request.headers)
        facts = _dc_replace(facts, account=choice)
        account_note = choice.access_fields()
        if oauth.token is None:
            log_local(401, f"claude_login_unavailable {account_note}")
            return _json_error(401, "authentication_error", oauth.problem or "")
        headers["Authorization"] = f"Bearer {oauth.token}"
        beta = headers.get("anthropic-beta", "")
        if OAUTH_BETA not in beta:
            beta = f"{beta},{OAUTH_BETA}" if beta else OAUTH_BETA
        # The 1M window is a beta header, not a model name (routing strips the
        # suffix). Every beta the client sent is kept; this only ADDS, and only
        # when the client did not already ask for the window itself.
        if decision.one_m_requested and CONTEXT_1M_BETA_MARKER not in beta:
            beta = f"{beta},{CONTEXT_1M_BETA}" if beta else CONTEXT_1M_BETA
        if beta:
            headers["anthropic-beta"] = beta

        # An older session can still carry vendor-shaped tool blocks in its
        # HISTORY. Anthropic's validator rejects the whole request for them,
        # with a message naming a message index the user cannot act on — and
        # since the transcript is append-only the session never recovers. So
        # they are repaired in flight rather than relayed into a dead end.
        if forward_payload is not None:
            repaired = _guarded(
                sanitise_for_anthropic,
                forward_payload,
                what="first-party tool-block repair",
            )
            if repaired is _ABANDON:
                # The client's own bytes go on unchanged and Anthropic's
                # validator gets the last word — which is what native gets.
                rewrite_failed = True
            else:
                forward_payload, repair = repaired
                if repair.changed or repair.thinking_param_dropped:
                    mutated = True
                    logger.info(
                        "model-gateway: repaired inherited tool/thinking "
                        "blocks before the first-party route (%s) at message "
                        "index(es) %s",
                        repair.summary(),
                        ", ".join(str(i) for i in repair.touched_indexes) or "-",
                    )

        # Account-fallback notices: the ones this history contains go back
        # where the model saw them, or the thinking prefix check refuses the
        # request; and (owner ruling 2026-11-03) the MODEL is told about a
        # fallback, once per conversation, appended LAST so the cached prompt
        # prefix is untouched. See `model_router.account_notices`.
        if forward_payload is not None and not is_count_tokens:
            carried = _guarded(
                _carry_fallback_notices,
                gateway, choice, episode, forward_payload,
                what="account fallback notice",
            )
            if carried is _ABANDON:
                rewrite_failed = True
            else:
                patched, kept, told = carried
                if kept:
                    account_note = f"{account_note} note=account_notice_kept:{kept}"
                if told is not None:
                    facts = _dc_replace(facts, told=told)
                    account_note = f"{account_note} note=account_notice_injected"
                if kept or told is not None:
                    forward_payload = dict(patched)
                    mutated = True
    else:
        vendor = decision.vendor
        assert vendor is not None  # noqa: S101 — guaranteed by Route

        # The context guard, BEFORE the vendor is called: a request the
        # table says cannot fit the model's real window is refused here, in
        # the envelope the client can recover from by compacting, instead of
        # becoming a vendor 400 it would retry unchanged (see
        # :func:`_context_guard` for the incident).
        guard = _context_guard(
            gateway, decision, requested_model, payload, raw, facts,
        )
        if guard is not None:
            log_local(400, "context_guard")
            return guard

        # Anthropic server tools (``web_search_*`` and friends) are forwarded
        # to the vendor UNCHANGED, and the vendor's own answer — including any
        # error — is relayed verbatim. Live evidence 2026-10-04 overturns the
        # parity audit's hand-built probe: Claude Code's WebSearch sub-request,
        # sent by real agents on the z.ai and qwen routes, is answered 200 with
        # genuine search-result blocks by the agent's own vendor model. A
        # gateway refusal or strip here would break a working feature, so the
        # gateway stays out of the request's ``tools`` entirely.

        key_result = await gateway.keys.aresolve(vendor)
        if not key_result.key:
            log_local(503, "vendor_key_unavailable")
            # v0.2.102 (W6-AB): a TRANSIENT miss (the secret store was busy —
            # keychain or hub — not a missing key) carries Retry-After, so the
            # client's own retry (Anthropic SDK / Claude Code honour it on a
            # 503) lands once the gateway has asked the store again.
            return _json_error(
                503, "api_error", key_result.problem or "no vendor key available",
                headers=(
                    {"Retry-After": str(TRANSIENT_RETRY_S)}
                    if key_result.transient else None
                ),
            )
        headers[vendor.auth_header] = f"{vendor.auth_scheme}{key_result.key}"
        vendor_key_name = key_result.resolved_from or ""
        # Sanitise inherited history BEFORE restoring ids: a block converted
        # to text must not leave a mapped id behind, and no vendor may receive
        # another vendor's server-only block type.
        if forward_payload is not None:
            sanitised_pair = _guarded(
                sanitise_for_vendor,
                forward_payload,
                what="vendor-bound block sanitising",
            )
            if sanitised_pair is _ABANDON:
                rewrite_failed = True
            else:
                forward_payload, sanitised = sanitised_pair
                if sanitised.changed:
                    mutated = True
                    logger.info(
                        "model-gateway: sanitised inherited blocks before "
                        "the vendor route (%s) at message index(es) %s",
                        sanitised.summary(),
                        ", ".join(str(i) for i in sanitised.touched_indexes) or "-",
                    )

        # Hand the vendor back its OWN ids: we rewrote them on the way out.
        if forward_payload is not None:
            restored_pair = _guarded(
                restore_vendor_ids,
                forward_payload,
                gateway.id_map(vendor),
                what="vendor id restoration",
            )
            if restored_pair is _ABANDON:
                rewrite_failed = True
            else:
                forward_payload, restored = restored_pair
                if restored:
                    mutated = True

            # item (c): hand the vendor back its OWN thinking signatures too —
            # strip the gateway marker the response seam added, so the vendor
            # sees its own bytes and never our prefix.
            unmarked_pair = _guarded(
                unmark_thinking_signatures,
                forward_payload,
                what="vendor thinking-signature restoration",
            )
            if unmarked_pair is _ABANDON:
                rewrite_failed = True
            else:
                forward_payload, unmarked = unmarked_pair
                if unmarked:
                    mutated = True

            # item (a): translate an effort value THIS (vendor, model) rejects
            # (e.g. medium on qwen-route glm-5.3, a live 400). Accepted values
            # are left byte-identical; a route with no policy is untouched.
            effort_pair = _guarded(
                translate_effort,
                forward_payload,
                vendor.vendor_id,
                decision.forward_model,
                what="effort translation",
            )
            if effort_pair is _ABANDON:
                rewrite_failed = True
            else:
                forward_payload, effort_changed = effort_pair
                if effort_changed:
                    mutated = True
                    effort_translated = True

            # item (f): a text-only model gets a short text note where each
            # image block was, instead of silently ignoring the image.
            images_pair = _guarded(
                _apply_text_only_images,
                forward_payload,
                gateway,
                decision.forward_model,
                what="text-only image replacement",
            )
            if images_pair is _ABANDON:
                rewrite_failed = True
            else:
                forward_payload, omitted = images_pair
                if omitted:
                    mutated = True
                    text_only_images_omitted = omitted

            # item (g) (A8, OD-10): a cited seed row's clear_thinking value
            # rides the request's own thinking param. Only rows that carry
            # the field; a request without a thinking param is untouched.
            clear_pair = _guarded(
                _apply_clear_thinking,
                forward_payload,
                gateway,
                decision.forward_model,
                what="clear_thinking shaping",
            )
            if clear_pair is _ABANDON:
                rewrite_failed = True
            else:
                forward_payload, clear_changed = clear_pair
                if clear_changed:
                    mutated = True
                    clear_thinking_applied = True

    # The effort selector as it stands AFTER every shaping pass — this is the
    # value the upstream is about to receive, read off the same payload the
    # bytes below are serialised from, so the recorded pair can only ever
    # disagree through a rewrite the gateway actually made (translation, or a
    # first-party thinking-param drop). ``None`` on the over-buffer and
    # unparseable paths, where there is no parsed payload to read: unknown,
    # never guessed.
    effort_forwarded: Optional[str] = (
        _guarded(
            requested_effort, forward_payload, what="effort observability",
        )
        if forward_payload is not None
        else None
    )
    if effort_forwarded is _ABANDON:
        effort_forwarded = None

    headers["Content-Type"] = "application/json"
    headers.setdefault("anthropic-version", DEFAULT_ANTHROPIC_VERSION)

    body: "bytes | AsyncIterator[bytes]"
    note = "note=rewrite_failed" if rewrite_failed else ""
    if account_note:
        note = f"{note} {account_note}".strip()
    # Per-transform notes (items a/f). Each says a request-shaping fired,
    # with the count where one is meaningful, and none of them logs a body
    # byte. Assembled here so they ride EVERY access line this request writes.
    if effort_translated:
        note = f"{note} note=effort_translated".strip()
    if clear_thinking_applied:
        note = f"{note} note=clear_thinking_applied".strip()
    if text_only_images_omitted:
        note = (
            f"{note} "
            f"note=text_only_images_omitted={text_only_images_omitted}".strip()
        )
    if unparseable:
        # Byte for byte, headers and all. The upstream is the only party that
        # can say whether these bytes are a request.
        body = raw
        note = f"{note} note=unparseable_body_forwarded".strip()
    elif forward_payload is None:
        # Streamed on, with ONE edit. The tool-id repair does not run (that is
        # what ``forwarded_unrewritten`` says), because it needs the whole body
        # and skipping it costs a cosmetic id. The model id IS fixed, because
        # the namespace and the ``[1m]`` suffix are the gateway's own
        # client-side spellings and no upstream knows them: leaving them in
        # would make the gateway the author of the failure it is here to
        # avoid. ``decision.forward_model`` is the same value the ordinary
        # path writes into the body, so both paths send the upstream the same
        # id — and on the first-party route the ``[1m]`` window travels as the
        # ``anthropic-beta`` header set above, which this path already gets.
        head_bytes = raw
        model_note = "model_id=verbatim"
        if model_field is not None and decision.forward_model != requested_model:
            head_bytes = _splice_literal(
                raw, model_field, decision.forward_model,
            )
            model_note = "model_id=spliced"
        body = _stream_after(head_bytes, request.content)
        note = (
            f"{REWRITE_BUFFER_NOTE} bytes>={buffer_limit} "
            f"forwarded_unrewritten {model_note}"
        )
        if (
            decision.is_anthropic
            and not is_count_tokens
            and len(gateway.accounts.notices)
        ):
            # Not parsed, so a notice this history may contain is not put
            # back; said here because the upstream's 400 would not say it.
            note = f"{note} note=account_notice_unchecked"
    else:
        # The routed name must be in the BYTES, not only in the router's copy.
        if decision.forward_model != requested_model:
            forward_payload = dict(forward_payload)
            forward_payload["model"] = decision.forward_model
            mutated = True
        body = (
            json.dumps(forward_payload, **COMPACT_JSON).encode("utf-8")
            if mutated
            else raw
        )

    # Canonical path, i.e. the trailing slash a lenient client may have sent
    # is not passed upstream. Query string IS passed through untouched.
    url = f"{decision.upstream}{_canonical_path(request)}"
    if request.query_string:
        url = f"{url}?{request.query_string}"

    # The fallback ladder (OD-9): armed only for a route with a next rung AND
    # a parsed body the escalation can re-shape. ``None`` for every ordinary
    # request, so the proxy's ladder branch is unreachable and behaviour is
    # byte-for-byte what it was.
    ladder_hook = _ladder_escalation(
        request=request,
        gateway=gateway,
        decision=decision,
        payload=payload,
        requested_model=str(requested_model),
        stream_requested=stream_requested,
        started=started,
        images=images_field,
        facts=facts,
    )
    return await _proxy(
        request,
        gateway,
        decision,
        url,
        headers,
        body,
        requested_model=str(requested_model),
        stream_requested=stream_requested,
        started=started,
        note=note,
        images=images_field,
        facts=facts,
        ladder_escalate=ladder_hook,
        effort_requested=effort_requested,
        effort_forwarded=effort_forwarded,
        key_name=vendor_key_name,
    )


def _reread_oauth_headers(
    gateway: "Gateway", headers: dict[str, str],
    account: "Optional[AccountChoice]" = None,
) -> "Optional[dict[str, str]]":
    """Headers carrying a NEWER Claude login, or ``None`` if nothing changed.

    The gateway never refreshes the login itself — it only reads the file the
    Claude CLI writes (see :mod:`model_router.auth`) — but a native client on
    the same machine refreshes it roughly every eight hours, and it does so
    behind a lock and a compare-and-swap that a second implementation must
    not race. What this daemon CAN do is what the native client does after a
    401 of its own: read the file again and adopt whatever is there now.

    That closes the ordinary case — a long-lived gateway holding a token that
    expired mid-session while a native window had already rotated it —
    without owning any part of the refresh protocol. ``None`` means the file
    still holds the token we just used, so a retry would only repeat the 401.
    """
    # v0.2.105: the SAME account's file — a 401 on one login is never
    # answered with another login's token.
    reader = (
        gateway.accounts.reader(account.served) if account is not None else None
    ) or gateway.oauth
    fresh = reader.read(fresh=True)
    if not fresh.token:
        return None
    presented = headers.get("Authorization", "")
    if presented == f"Bearer {fresh.token}":
        return None
    updated = dict(headers)
    updated["Authorization"] = f"Bearer {fresh.token}"
    return updated


class UpstreamHeadersTimeout(asyncio.TimeoutError):
    """The response-headers bound (:meth:`GatewayConfig.headers_timeout_s`)
    expired. Its own class so the caller can tell it from aiohttp's
    ``ServerTimeoutError`` family, which is ALSO an ``asyncio.TimeoutError``
    and means something else (connect bound, idle bound)."""


def _is_pre_send_failure(exc: BaseException) -> bool:
    """True only for failures where aiohttp provably wrote NOTHING upstream.

    ``ClientConnectorError`` (DNS failure, refused, no route) and
    ``ConnectionTimeoutError`` are raised only from ``connector.connect()``,
    before ``req.send()`` (aiohttp 3.13 ``client.py``
    ``_connect_and_send_request``), so a second attempt cannot duplicate a
    request. TLS failures (``ClientSSLError``, a ``ClientConnectorError``
    subclass) are pre-send too but not transient: a certificate does not fix
    itself in 75 s, so they are answered at once.

    Everything else — ``ServerDisconnectedError``, ``ClientOSError`` after
    connect (a reset), ``SocketTimeoutError`` (idle bound), the headers bound
    — can happen after the body was fully written, so the upstream may
    already hold (and bill) the request. aiohttp itself refuses to retry a
    POST there (``retry_persistent_connection`` is idempotent methods only).
    """
    if isinstance(exc, aiohttp.ClientSSLError):
        return False
    return isinstance(
        exc, (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError),
    )



def _classify_upstream_error(exc: BaseException) -> "tuple[str, str, dict]":
    """``(reason, access note, response headers)`` for an upstream failure
    that reached the client (after any in-gateway retry).

    * ``ClientConnectorError`` — unreachable (DNS, refused, no route, TLS):
      never connected, so after the in-gateway retry window where one
      applies (:func:`_acquire_upstream`); ``retry-after`` paces the client's
      retry because the window is spent.
    * ``ClientPayloadError`` — the GATEWAY's own streamed request body (the
      over-buffer path) failed while being sent: not the upstream's fault,
      and the client's retry decides.
    * anything else — disconnected or reset after the connection existed:
      the upstream may have the request, so the gateway did NOT re-send it.
    """
    if isinstance(exc, aiohttp.ClientConnectorError):
        return "unreachable", "upstream_unreachable", RETRYABLE_502_HEADERS
    if isinstance(exc, aiohttp.ClientPayloadError):
        return ("failed while the gateway was sending the request body",
                "request_body_failed", RETRYABLE_HEADERS)
    return ("dropped the connection before answering", "upstream_dropped",
            RETRYABLE_HEADERS)

async def _acquire_upstream(
    gateway: Gateway,
    url: str,
    body: "bytes | bytearray | AsyncIterator[bytes]",
    headers: "Mapping[str, str]",
    *,
    label: str,
) -> aiohttp.ClientResponse:
    """Open ONE upstream request and wait for its response headers.

    Every phase before the headers is bounded (2026-11-04 03:08 incident:
    a DNS resolution that stalled instead of failing was accepted and never
    answered — ``sock_connect`` covers only the TCP handshake, DNS and the
    connection pool were bounded only by ``connect``, which was unset, and
    ``total`` was deliberately ``None``):

    * pool + DNS + TCP connect — aiohttp's ``connect`` (set here);
    * the wait after the upload — ``sock_read`` (the idle bound), which
      aiohttp starts once the body is written;
    * the whole acquisition, a stalled UPLOAD included — the headers bound
      (:meth:`GatewayConfig.headers_timeout_s`, the idle bound plus an upload
      allowance by default, so it never cuts a non-streaming completion the
      idle bound would have let finish).

    What is deliberately NOT bounded is the streaming body after the
    headers: a healthy completion may run for many minutes, and the idle
    bound (``sock_read``) stays the only body bound.

    Retried — with bounded backoff while ``upstream_retry_window_s`` lasts —
    are ONLY failures where nothing was sent upstream
    (:func:`_is_pre_send_failure`), so a brief DNS or connect outage is
    invisible to the chat and a request is never delivered twice. Any other
    failure raises on its first occurrence for the caller to answer the
    retryable 502; the client's own retry decides. A body that is not
    re-sendable bytes (the over-buffer streaming path) is never retried.

    Returns the response with headers received; the CALLER owns it (``async
    with``). Raises ``RuntimeError`` (session not started — a programming
    error), :class:`UpstreamHeadersTimeout`, or an ``aiohttp.ClientError`` /
    ``OSError`` (transport).
    """
    config = gateway.config
    headers_bound = config.headers_timeout_s()
    resendable = isinstance(body, (bytes, bytearray))
    deadline = (
        time.monotonic() + config.upstream_retry_window_s
        if resendable and config.upstream_retry_window_s > 0
        else None
    )
    token = gateway.upstream_flight.enter(label)
    attempt = 0
    try:
        while True:
            attempt += 1
            try:
                ctx = gateway.session.post(
                    url,
                    data=body,
                    headers=dict(headers),
                    # NO total budget, on purpose: a completion runs as long
                    # as it runs, and a total one cut a healthy 601 s stream
                    # on 2026-09-09. What is bounded is every phase before
                    # the body: REACHING the upstream (`connect`, which
                    # unlike `sock_connect` also covers DNS resolution and
                    # connection-pool acquisition — the 2026-11-04 hang was
                    # exactly a phase only `connect` bounds) and going quiet
                    # (`sock_read`). The whole acquisition is bounded by the
                    # `asyncio.timeout` below.
                    timeout=aiohttp.ClientTimeout(
                        total=None,
                        connect=config.upstream_connect_timeout_s,
                        sock_connect=config.upstream_connect_timeout_s,
                        sock_read=config.upstream_idle_timeout_s,
                    ),
                )
                # `await ctx` runs the request INLINE in this task (no inner
                # Task, unlike `wait_for` on 3.11), so a cancellation either
                # lands inside aiohttp — whose own `except BaseException`
                # closes the response and the connection — or after the
                # response is ours, at the caller's next await, by which time
                # the caller holds it in `async with`. Nothing can drop a
                # received response unreleased in between.
                bound = asyncio.timeout(headers_bound)
                try:
                    async with bound:
                        response = await ctx
                except TimeoutError as exc:
                    if bound.expired():
                        raise UpstreamHeadersTimeout() from exc
                    raise
            except RuntimeError:
                # `gateway.session` raised before start() — a programming
                # error, not a network condition; the caller's own branch
                # answers it.
                raise
            except (aiohttp.ClientError, OSError) as exc:
                if not _is_pre_send_failure(exc):
                    # The upstream may already have this request: never
                    # re-send it. (`UpstreamHeadersTimeout` — a TimeoutError,
                    # hence an OSError — lands here too and is re-raised by
                    # this check, for the same reason.)
                    raise
                now = time.monotonic()
                gateway.upstream_outages.failure(label, exc)
                if deadline is None or now >= deadline:
                    if attempt > 1:
                        logger.warning(
                            "model-gateway: upstream %s unreachable after %d "
                            "attempt(s) (%.0fs retry window); answering 502",
                            label, attempt, config.upstream_retry_window_s,
                        )
                    raise
                backoff = min(
                    _UPSTREAM_RETRY_BACKOFF_CAP_S,
                    _UPSTREAM_RETRY_BACKOFF_S * 2 ** (attempt - 1),
                    max(0.0, deadline - now),
                )
                if backoff > 0:
                    await asyncio.sleep(backoff)
                continue
            gateway.upstream_outages.recovery(label)
            return response
    finally:
        gateway.upstream_flight.exit(token)


async def _proxy(
    request: web.Request,
    gateway: Gateway,
    decision: Route,
    url: str,
    headers: dict[str, str],
    body: "bytes | AsyncIterator[bytes]",
    *,
    requested_model: str = "",
    stream_requested: bool = False,
    started: Optional[float] = None,
    note: str = "",
    images: str = IMAGES_UNCOUNTED,
    allow_oauth_retry: bool = True,
    allow_quota_reprobe: bool = True,
    facts: Optional[RequestFacts] = None,
    ladder_escalate: Optional[Callable[[str], Awaitable[Optional[web.StreamResponse]]]] = None,
    fallback_from: str = "",
    allow_ladder_retry: bool = True,
    effort_requested: Optional[str] = None,
    effort_forwarded: Optional[str] = None,
    key_name: str = "",
    keys_tried: tuple[str, ...] = (),
) -> web.StreamResponse:
    """Forward one request upstream and relay the answer.

    ``key_name`` (v0.2.111) is the secret NAME of the vendor key in this
    attempt's headers — never the key — and ``keys_tried`` the names earlier
    attempts of the same request were refused with. Together they drive the
    KEY FALLBACK branch below and the ``key=`` access field / ledger column.

    ``body`` is bytes on the ordinary path and an async iterator when the
    request outgrew the rewrite buffer — aiohttp sends the latter chunked,
    which is one reason ``content-length`` is dropped from the forwarded
    headers in every case. ``note`` rides along on every access line this call
    writes, so a streamed-through request is identifiable from the log alone
    rather than only from the absence of a rewrite.

    Exactly two conditions are retried, and each only when the body is bytes:
    a first-party 401 whose credentials file has since changed
    (:func:`_reread_oauth_headers`), and a VENDOR QUOTA refusal that claims
    the allowance is used up (:func:`_quota_reprobe`, and the reasoning is in
    :func:`_quota_response`). A streamed body is already consumed and cannot
    be sent twice, so such a request carries the 401 — or the refusal — to
    the client, which is what native does when its own retry is impossible.
    ``allow_oauth_retry`` and ``allow_quota_reprobe`` are the recursion
    bounds: each retried call clears its own, so a genuinely dead login, and
    a vendor that answers "exhausted" to every attempt alike, answer the
    client instead of looping.

    A third, bounded recovery exists beside those two: the owner's fallback
    ladder (OD-9, ``ladder_escalate``). On a quota-status answer for a route
    that has a next rung, with the body still in hand as bytes, the ladder
    branch (:func:`_ladder_quota_branch`) retries the same rung once on a
    short ``retry-after`` and otherwise escalates to the rung
    :func:`model_router.routing.fallback_route` names — every escalation
    visible in the access line and the ledger (``fallback_from``), and the
    last rung's refusal passed to the client unchanged. The entry edge is the
    first-party haiku slot; a vendor→vendor edge is armed only for an attempt
    that reached its rung BY fallback (batch-6 B-1), so a vendor model the
    user picked is never rerouted.

    On a stream, the SSE rewriter's held tail is flushed after the last
    upstream chunk — except on the client-disconnect path, where it is
    deliberately dropped: there is no longer a client to deliver it to, and
    writing to a closed transport would replace a routine "user hit Esc" with
    an exception in the log.

    ``facts`` carries the chat id and the ``count_tokens`` flags the ledger
    and the zero-guard need; ``None`` means "do not account this request",
    which is what an internal caller without a client request gets.
    Accounting reads a COPY of the bytes already going to the client — after
    the rewriter, so it observes exactly what the client observes — and every
    entry point is behind :func:`_guarded`, so a defect in it abandons the
    accounting and not the stream.
    """
    started = time.monotonic() if started is None else started
    route_label = _route_label(decision)
    # v0.2.111: which key served, recorded ONLY for a vendor whose entry
    # names its keys — a vendor with no entry writes the same line and row
    # as before. The name, never a value or a prefix of one.
    served_key, served_key_fallback = _served_key_fields(gateway, decision, key_name)
    if served_key and decision.vendor is not None:
        gateway.keys.note_served(decision.vendor.vendor_id, served_key)
    #: Set when a RESPONSE-side repair was abandoned (:func:`_guarded`). A
    #: plain local read by the closure below, because the failure can happen
    #: at any point of the relay while the line is written at the end — and
    #: one request must still mean one line.
    rewrite_failed = False
    #: Reads the ``usage`` block out of the relayed bytes. ``None`` until the
    #: response's content type says whether it is a stream, and ``None`` again
    #: the moment a :func:`_guarded` call abandons it.
    accumulator: Optional[UsageAccumulator] = None

    def access(status: int, *, stream: bool, extra: str = "") -> None:
        nonlocal accumulator
        # ``images`` FIRST and always, including 0: it is the one field that
        # must be readable on every line, so it cannot ride in ``extra``,
        # where each caller decides what appears — an absent field could not
        # be told apart from a counter that never ran.
        parts = [images]
        parts.extend(part for part in (extra, note) if part)
        # Once, however many passes were abandoned: the handler may already
        # have put it in `note` for a REQUEST-side failure, and one line
        # saying the same thing twice reads as two events.
        if rewrite_failed and "note=rewrite_failed" not in note:
            parts.append("note=rewrite_failed")
        # v0.2.102: the effort pair, in the ONE shape every proxied line
        # carries (``effort_req=… effort_fwd=…``, ``-`` for absent). Here
        # rather than in the handler so the recursive paths below — the
        # oauth retry, a quota reprobe, a ladder escalation — each record
        # the pair for THEIR attempt without every caller re-adding it.
        parts.append(effort_extra(effort_requested, effort_forwarded))
        if served_key:
            parts.append(f"key={served_key}")
            if served_key_fallback:
                parts.append("key_fallback=1")
        # THE terminal point of this request, so it is also where the
        # accounting is closed: one access line and at most one ledger row,
        # written from the same place, can never disagree about how a request
        # ended. A truncated stream and a client that walked away both arrive
        # here, and both are real token spends.
        totals: Mapping[str, int] = {}
        seen = False
        complete = False
        if accumulator is not None:
            if _guarded(accumulator.close, what="usage accounting") is _ABANDON:
                accumulator = None
            else:
                totals = accumulator.totals()
                seen = accumulator.saw_anything
                complete = accumulator.complete
        parts.append(access_extra(totals, seen=seen))
        logger.info(
            _access_line(
                requested=requested_model or decision.forward_model,
                route=route_label,
                forward=decision.forward_model,
                status=status,
                started=started,
                stream=stream,
                extra=" ".join(parts),
            )
        )
        if seen:
            # A lambda because ``_guarded`` forwards positional arguments
            # only, and every argument here is keyword-named on purpose:
            # ``status``/``stream``/``totals`` are three values a positional
            # call would be free to transpose.
            _guarded(
                lambda: _submit_usage(
                    gateway,
                    decision,
                    facts,
                    requested=requested_model or decision.forward_model,
                    route=route_label,
                    status=status,
                    stream=stream,
                    totals=totals,
                    usage_complete=complete,
                    # The body's own size, for the context guard's
                    # tokens-per-byte calibration (UsageRecord.request_bytes).
                    # Zero when it cannot be measured (the over-buffer path,
                    # where the body is a consumed iterator) AND when the
                    # body carried image/document blocks — base64 bytes are
                    # not a text-density sample, and a turn that carried them
                    # must not calibrate later text turns (batch-2 MEDIUM-1).
                    # Either way the guard then runs uncalibrated for that
                    # chat.
                    request_bytes=(
                        len(body)
                        if isinstance(body, (bytes, bytearray))
                        and not (facts is not None and facts.binary_body)
                        else 0
                    ),
                    # R15: the rung this request escaped, when the ladder
                    # served it — empty (never omitted) on ordinary rows.
                    fallback_from=fallback_from,
                    # v0.2.102: the effort pair for THIS attempt, the same
                    # observation the access line above just recorded.
                    effort_requested=effort_requested,
                    effort_forwarded=effort_forwarded,
                    vendor_key=served_key,
                    vendor_key_fallback=served_key_fallback,
                ),
                what="usage ledger",
            )
        # Issue 9 — model echo assertion, at the ONE terminal point every
        # response ends at, so both the streamed and the buffered vendor
        # shapes are covered. Compared here rather than in ``_submit_usage``
        # because that fires only under ``seen`` (a usage-less 2xx would
        # escape the assertion) and only after the decline gates. Absence of
        # the field is silence, not mismatch — the same discipline the usage
        # block uses — so a vendor that does not echo a model never counts.
        # First-party answers are exempt: the alias trap is a vendor
        # property (``vendors.py``), and native is the definition of correct.
        if (
            accumulator is not None
            and 200 <= status < 300
            and decision.vendor is not None
            and decision.forward_model
        ):
            reported = accumulator.reported_model
            if reported is not None and reported != decision.forward_model:
                gateway.note_model_echo_mismatch(
                    decision.vendor.vendor_id,
                    decision.forward_model,
                    reported,
                )

    async def _next_key(key: KeyResult, verdict: str) -> web.StreamResponse:
        """The SAME request again, with the vendor's next key."""
        vendor = decision.vendor
        assert vendor is not None and key.key  # noqa: S101 — the callers' condition
        retry_headers = dict(headers)
        retry_headers[vendor.auth_header] = f"{vendor.auth_scheme}{key.key}"
        return await _proxy(
            request,
            gateway,
            decision,
            url,
            retry_headers,
            body,
            requested_model=requested_model,
            stream_requested=stream_requested,
            started=started,
            note=(f"{note} note=key_fallback "
                  f"key_refused={key_name}:{verdict}").strip(),
            images=images,
            facts=facts,
            allow_oauth_retry=False,
            allow_quota_reprobe=allow_quota_reprobe,
            ladder_escalate=ladder_escalate,
            fallback_from=fallback_from,
            allow_ladder_retry=allow_ladder_retry,
            effort_requested=effort_requested,
            effort_forwarded=effort_forwarded,
            key_name=key.resolved_from or "",
            keys_tried=(*keys_tried, key_name),
        )

    async def _plan_refused(hold: PlanHold, upstream_status: str) -> web.StreamResponse:
        """The vendor's plan does not cover this model (v0.2.113): the
        vendor's next key, else the fallback ladder, else the sentence that
        says so. Never an auth strike — the key was accepted."""
        vendor = decision.vendor
        assert vendor is not None  # noqa: S101 — a hold exists only on a vendor route
        evidence = (
            f"upstream_status={upstream_status} "
            f"plan_refused={'plan' if hold.plan_ended else 'model'}"
        )
        if isinstance(body, (bytes, bytearray)):
            key = await _key_covering_model(
                gateway, vendor, decision.forward_model, (*keys_tried, key_name),
            )
            if key is not None:
                return await _next_key(key, KEY_REFUSED_PLAN)
            if ladder_escalate is not None:
                escalated = await ladder_escalate(evidence)
                if escalated is not None:
                    return escalated
        access(
            CLIENT_QUOTA_STATUS, stream=stream_requested,
            extra=f"note=vendor_plan {evidence}",
        )
        # 429 and "do not retry", like an exhausted window: a 403 would make
        # the client ask for a new login, and a wait would not help.
        return _json_error(
            CLIENT_QUOTA_STATUS, "rate_limit_error",
            plan_message(vendor_display_name(vendor), hold),
            headers=QUOTA_FAIL_FAST_HEADERS,
        )

    if decision.vendor is not None:
        standing = gateway.plan_holds.held(
            decision.vendor.vendor_id, key_name, decision.forward_model,
        )
        if standing is not None:
            return await _plan_refused(standing, "not_asked")

    try:
        upstream = await _acquire_upstream(
            gateway, url, body, headers, label=decision.family_id,
        )
    except RuntimeError as exc:  # session not started — a programming error
        logger.error("model-gateway: %s", exc)
        access(502, stream=stream_requested)
        return _json_error(502, "api_error", str(exc), headers=RETRYABLE_HEADERS)
    except UpstreamHeadersTimeout:
        # The headers bound (2026-11-04): the request was issued but no
        # response headers arrived within the bound — a stalled upload, or
        # an upstream that kept the connection busy without committing to a
        # status. Never retried: the upstream may hold the request.
        bound = gateway.config.headers_timeout_s()
        logger.warning(
            "model-gateway: %s -> %s sent no response headers within %ss",
            _log_safe(decision.forward_model), decision.family_id, bound,
        )
        access(502, stream=stream_requested, extra="note=upstream_timeout")
        return _json_error(
            502,
            "api_error",
            f"upstream {decision.upstream} sent no response headers within "
            f"{bound}s",
            headers=RETRYABLE_HEADERS,
        )
    except aiohttp.ConnectionTimeoutError:
        # The connect bound: pool + DNS + TCP did not complete — the
        # upstream was never reached (the 2026-11-04 incident's phase). Must
        # precede the idle branch below: both are `ServerTimeoutError`s.
        bound = gateway.config.upstream_connect_timeout_s
        logger.warning(
            "model-gateway: %s -> %s unreachable: no connection within %ss "
            "(connection pool, DNS or TCP connect)",
            _log_safe(decision.forward_model), decision.family_id, bound,
        )
        access(502, stream=stream_requested, extra="note=upstream_unreachable")
        return _json_error(
            502,
            "api_error",
            f"upstream {decision.upstream} unreachable: no connection within "
            f"{bound}s (connection pool, DNS or TCP connect)",
            headers=RETRYABLE_502_HEADERS,
        )
    except asyncio.TimeoutError:
        # aiohttp's `sock_read` (the idle bound) BEFORE the headers: the
        # request went out and the upstream then said nothing for the whole
        # idle bound — the same condition, and the same words, as going
        # quiet mid-body below.
        logger.warning(
            "model-gateway: %s -> %s went quiet for %ss",
            _log_safe(decision.forward_model), decision.family_id,
            gateway.config.upstream_idle_timeout_s,
        )
        access(502, stream=stream_requested, extra="note=upstream_timeout")
        return _json_error(
            502,
            "api_error",
            f"upstream {decision.upstream} sent nothing for "
            f"{gateway.config.upstream_idle_timeout_s}s",
            headers=RETRYABLE_HEADERS,
        )
    except (aiohttp.ClientError, OSError) as exc:
        reason, note, retry_headers = _classify_upstream_error(exc)
        logger.warning(
            "model-gateway: %s -> %s %s: %s",
            _log_safe(decision.forward_model), decision.family_id, reason,
            _log_safe(exc),
        )
        access(502, stream=stream_requested, extra=f"note={note}")
        return _json_error(
            502,
            "api_error",
            f"upstream {decision.upstream} {reason}: {exc}",
            headers=retry_headers,
        )

    try:
        async with upstream:
            if (
                allow_oauth_retry
                and decision.is_anthropic
                and upstream.status == 401
                and isinstance(body, (bytes, bytearray))
            ):
                # The login may have been refreshed by a native client while
                # this request was in flight, and the credentials file is the
                # shared truth: re-reading it costs one stat. Bytes only,
                # because a streamed body is already consumed and cannot be
                # sent twice — that request carries the 401 to the client,
                # which is what native does when its own retry is impossible.
                # `allow_oauth_retry=False` below is what bounds this at one.
                refreshed = _reread_oauth_headers(
                    gateway, headers, facts.account if facts is not None else None,
                )
                if refreshed is not None:
                    return await _proxy(
                        request,
                        gateway,
                        decision,
                        url,
                        refreshed,
                        body,
                        requested_model=requested_model,
                        stream_requested=stream_requested,
                        started=started,
                        note=f"{note} note=oauth_reread_retry".strip(),
                        images=images,
                        # `facts` is what _submit_usage counts FROM: without
                        # it the retry's successful turn writes no ledger row
                        # (server.py::_submit_usage returns early on
                        # `facts is None`), so the repaired request answered
                        # the client but vanished from the usage record.
                        facts=facts,
                        allow_oauth_retry=False,
                        ladder_escalate=ladder_escalate,
                        fallback_from=fallback_from,
                        allow_ladder_retry=allow_ladder_retry,
                        effort_requested=effort_requested,
                        effort_forwarded=effort_forwarded,
                    )
            vendor = decision.vendor
            # v0.2.112: a 2xx, or a 4xx about the request itself, proves the
            # vendor admitted this key past its quota gate, so the key's
            # client-visible retry streak is over
            # (:mod:`model_router.quota_retry`). A 401/403 (key not admitted,
            # or quota in disguise), a 5xx and a ``count_tokens`` answer prove
            # nothing about it; a quota status is the streak's own subject,
            # advanced only where its wait is handed on.
            if (
                vendor is not None
                and 200 <= upstream.status < 500
                and upstream.status not in QUOTA_STATUSES
                and upstream.status not in (401, 403)
                and not (facts is not None and facts.count_tokens)
            ):
                gateway.quota_retries.reset(vendor.vendor_id, key_name)
            # v0.2.111: KEY FALLBACK. When the vendor's entry lets its other
            # keys serve (``vco_lib.gateway_vendor_keys``) and the upstream
            # refuses THIS key — a quota status (429/402, the statuses the
            # quota machinery below already owns), a 401, or a key-level 403
            # (exhausted when it carries quota evidence, else invalid) — the
            # key is marked cooling and the SAME request is sent again with
            # the next key, once per key (``keys_tried``). A retry is
            # possible ONLY HERE, before the first byte of the answer has been
            # forwarded to the client, and only for a bytes body (a streamed
            # body is consumed). With fallback off, or no entry, this block
            # does nothing and every branch below runs exactly as before. A
            # 403 read to classify it is handed on (``held_auth``) so nothing
            # below reads the body twice.
            held_auth: Optional[tuple[bytes, bool]] = None
            if vendor is not None and upstream.status == 403 and vendor.plan_refusal_markers:
                # v0.2.113: the PLAN refusal is told apart first — it is
                # neither a bad key nor a quota window.
                held_auth = await _buffer_bounded(
                    upstream.content, _AUTH_BODY_LIMIT_BYTES,
                )
                if is_plan_refusal(vendor, held_auth[0]):
                    if facts is not None and facts.count_tokens:
                        # A token count is no evidence about the model's turns.
                        hold = PlanHold(decision.forward_model, None)
                    else:
                        hold = gateway.plan_holds.note_refused(
                            vendor.vendor_id, key_name, decision.forward_model,
                        )
                        logger.warning(
                            "model-gateway: vendor %s refused %s: %s (key %r is "
                            "accepted; no auth strike)",
                            vendor.vendor_id, _log_safe(decision.forward_model),
                            "the plan looks ended" if hold.plan_ended
                            else "outside the plan", key_name,
                        )
                        if hold.until is not None and hold.plan_ended and (
                            gateway.keys.fallback_allowed(vendor)
                        ):
                            gateway.keys.mark_cooling(
                                vendor, key_name, until=hold.until,
                                reason=f"plan ended (HTTP {upstream.status})",
                            )
                    return await _plan_refused(hold, str(upstream.status))
            if (
                vendor is not None
                and key_name
                and isinstance(body, (bytes, bytearray))
                and (upstream.status in QUOTA_STATUSES or upstream.status in (401, 403))
                and gateway.keys.fallback_allowed(vendor)
            ):
                verdict: Optional[str] = None
                if upstream.status in QUOTA_STATUSES:
                    verdict = KEY_REFUSED_EXHAUSTED
                elif upstream.status == 401:
                    verdict = KEY_REFUSED_INVALID
                else:
                    if held_auth is None:
                        held_auth = await _buffer_bounded(
                            upstream.content, _AUTH_BODY_LIMIT_BYTES,
                        )
                    raw403, over403 = held_auth
                    if not over403 and _auth_rejection_is_key_level(403, raw403):
                        verdict = (
                            KEY_REFUSED_EXHAUSTED
                            if is_quota_refusal(403, raw403, upstream.headers)
                            else KEY_REFUSED_INVALID
                        )
                if verdict is not None:
                    gateway.keys.mark_cooling(
                        vendor, key_name,
                        until=_key_cooling_until(gateway, vendor, key_name, verdict,
                                                 upstream.headers),
                        reason=f"{verdict} (HTTP {upstream.status})",
                    )
                    tried = (*keys_tried, key_name)
                    nxt = await gateway.keys.aresolve(vendor)
                    if nxt.key and nxt.resolved_from and nxt.resolved_from not in tried:
                        return await _next_key(nxt, verdict)
                    logger.warning(
                        "model-gateway: vendor %s refused key %r and no other key "
                        "can serve (tried %s); relaying the refusal",
                        vendor.vendor_id, key_name, ", ".join(tried),
                    )
            # The owner's fallback ladder (OD-9). Armed only for a route
            # with a next rung and a body that can be re-sent. Defined before
            # the branches that may need it — the quota-status arm below and
            # the quota-in-disguise route a vendor 403 can take through
            # ``_auth_rejection_response``. ``allow_ladder_retry`` is the
            # same-rung retry's recursion bound, cleared in the retry below
            # exactly as the oauth and quota bounds are.
            async def _ladder_retry(evidence: str) -> web.StreamResponse:
                return await _proxy(
                    request,
                    gateway,
                    decision,
                    url,
                    headers,
                    body,
                    requested_model=requested_model,
                    stream_requested=stream_requested,
                    started=started,
                    note=f"{note} note=ladder_retry {evidence}".strip(),
                    images=images,
                    facts=facts,
                    allow_oauth_retry=False,
                    allow_quota_reprobe=False,
                    ladder_escalate=ladder_escalate,
                    fallback_from=fallback_from,
                    allow_ladder_retry=False,
                    effort_requested=effort_requested,
                    effort_forwarded=effort_forwarded,
                    key_name=key_name,
                    keys_tried=keys_tried,
                )

            async def _quota_in_disguise(
                held: bytes,
            ) -> web.StreamResponse:
                # v0.2.102 fix round: what a vendor 403 carrying quota
                # evidence gets — EXACTLY what a 429/402 gets. The ladder
                # when armed and the body is re-sendable bytes; else the
                # substituted envelope, with the held body handed over (the
                # stream is consumed by the classification that routed here,
                # and a second read would answer empty).
                assert vendor is not None  # noqa: S101 — the auth branch runs only for a vendor route
                if (
                    ladder_escalate is not None
                    and isinstance(body, (bytes, bytearray))
                ):
                    return await _ladder_quota_branch(
                        upstream,
                        gateway,
                        decision,
                        access,
                        stream_requested=stream_requested,
                        escalate=ladder_escalate,
                        retry=_ladder_retry if allow_ladder_retry else None,
                        raw=held,
                        key_name=key_name,
                    )
                return await _quota_response(
                    upstream,
                    vendor,
                    stream_requested,
                    access,
                    gateway=gateway,
                    key_name=key_name,
                    reprobe=(
                        _quota_reprobe(
                            request,
                            gateway,
                            decision,
                            url,
                            headers,
                            body,
                            requested_model=requested_model,
                            stream_requested=stream_requested,
                            started=started,
                            note=note,
                            images=images,
                            facts=facts,
                            fallback_from=fallback_from,
                            effort_requested=effort_requested,
                            effort_forwarded=effort_forwarded,
                            key_name=key_name,
                            keys_tried=keys_tried,
                        )
                        if allow_quota_reprobe
                        and isinstance(body, (bytes, bytearray))
                        else None
                    ),
                    raw=held,
                )

            # WP-6 review MAJOR-1, refined by the no-discovery-vendor
            # addendum: a vendor 401/403 must be CLASSIFIED before it can
            # touch the strike counter, and classifying means reading the
            # body — which consumes it. So this branch owns the whole
            # response: it counts key-level rejections (three consecutive
            # invalidate the last-good key; any 2xx resets via the elif
            # below), exempts the documented model-level access-denial
            # shape, and relays the vendor's own answer verbatim either
            # way. Status sets here are disjoint from the quota branch's —
            # with ONE carve-out, decided INSIDE from the held body: a 403
            # whose body carries quota evidence is routed to the quota
            # machinery above (``_quota_in_disguise``) with no strike.
            if vendor is not None and upstream.status in (401, 403):
                return await _auth_rejection_response(
                    request, gateway, vendor, upstream, access,
                    quota_route=_quota_in_disguise,
                    held=held_auth,
                    key_name=key_name,
                )
            if vendor is not None and 200 <= upstream.status < 300:
                gateway.note_vendor_success(vendor.vendor_id)
                if not (facts is not None and facts.count_tokens):
                    gateway.plan_holds.note_served(
                        vendor.vendor_id, key_name, decision.forward_model,
                    )
            if (
                ladder_escalate is not None
                and isinstance(body, (bytes, bytearray))
                and upstream.status in QUOTA_STATUSES
            ):
                # The ladder branch owns the response because deciding means
                # reading the body.
                return await _ladder_quota_branch(
                    upstream,
                    gateway,
                    decision,
                    access,
                    stream_requested=stream_requested,
                    escalate=ladder_escalate,
                    retry=_ladder_retry if allow_ladder_retry else None,
                    key_name=key_name,
                )
            if vendor is not None and upstream.status in QUOTA_STATUSES:
                return await _quota_response(
                    upstream,
                    vendor,
                    stream_requested,
                    access,
                    gateway=gateway,
                    key_name=key_name,
                    # Only when a SECOND attempt is possible at all: the
                    # body must still be sendable (bytes, not the consumed
                    # iterator) and this attempt must not already be one.
                    # Whether the re-probe is actually WORTH taking is
                    # decided inside, on the evidence — see _quota_response.
                    reprobe=(
                        _quota_reprobe(
                            request,
                            gateway,
                            decision,
                            url,
                            headers,
                            body,
                            requested_model=requested_model,
                            stream_requested=stream_requested,
                            started=started,
                            note=note,
                            images=images,
                            facts=facts,
                            fallback_from=fallback_from,
                            effort_requested=effort_requested,
                            effort_forwarded=effort_forwarded,
                            key_name=key_name,
                            keys_tried=keys_tried,
                        )
                        if allow_quota_reprobe
                        and isinstance(body, (bytes, bytearray))
                        else None
                    ),
                )

            relay = gateway.relay_headers(upstream)
            if decision.is_anthropic:
                # Passive read of the unified rate-limit headers the answer
                # already carries: a dict parse, no I/O, guarded like every
                # other optional pass so it can never cost the request.
                _guarded(
                    gateway.usage_windows.observe_anthropic_headers,
                    upstream.headers,
                    # Filed under the account that SERVED it (v0.2.105).
                    facts.account.served
                    if facts is not None and facts.account is not None else None,
                    what="usage-window header capture",
                )
            content_type = upstream.headers.get("Content-Type", "application/json")
            is_stream = _STREAM_CHUNK_HINT in content_type

            # Built here, where the framing is finally known: an SSE body is
            # read event by event, a JSON one is buffered (bounded) and parsed
            # at the end. Not built at all when ``facts`` says this request is
            # not accounted — the work is small, but so is the reason to do it.
            if facts is not None and not facts.count_tokens:
                accumulator = UsageAccumulator(stream=is_stream)
            # The answer to a turn that carries a new account notice is read
            # for its identity. First-party 2xx only: a ladder rung was sent
            # the client's own body, and a refusal is no answer.
            answer: Optional[AnswerReader] = None
            if (
                facts is not None
                and facts.told is not None
                and decision.is_anthropic
                and 200 <= upstream.status < 300
            ):
                answer = facts.told.answer_reader(stream=is_stream)

            if (
                vendor is not None
                and not is_stream
                and upstream.status not in (204, 304)
                and "json" in content_type.lower()
            ):
                return await _relay_vendor_json(
                    request,
                    gateway,
                    vendor,
                    upstream,
                    relay,
                    access,
                    decision=decision,
                    facts=facts,
                    accumulator=accumulator,
                )

            # A streamed vendor 4xx may be a native context-overflow refusal
            # wearing an ``event: error`` body. Reading it to find out means
            # owning the response, so this branch (vendors with a DECLARED
            # overflow shape only) translates when it is one and relays the
            # vendor's own bytes verbatim when it is not — the same
            # own-the-response shape the 401/403 branch below uses.
            if (
                vendor is not None
                and is_stream
                and 400 <= upstream.status < 500
                and vendor.context_overflow_markers
            ):
                return await _vendor_stream_error_response(
                    request, gateway, vendor, upstream, access, facts=facts,
                )

            rewriter = None
            if vendor is not None and is_stream:
                # A vendor flagged ``partial_message_start_usage`` (data,
                # ``vendors.py``) gets a positive floor estimate for its
                # ``message_start`` ``input_tokens``. Guarded like every
                # optional pass: a failure to estimate relays the vendor's
                # event untouched, which is today's behaviour — the splice
                # can degrade to the status quo and never below it.
                fill: Optional[int] = None
                if vendor.partial_message_start_usage:
                    guarded_fill = _guarded(
                        _message_start_usage_estimate, gateway, facts,
                        what="message_start usage estimate",
                    )
                    fill = None if guarded_fill is _ABANDON else guarded_fill
                rewriter = SseIdRewriter(
                    id_map=gateway.id_map(vendor),
                    message_start_usage=fill,
                )

            response = web.StreamResponse(status=upstream.status, headers=relay)
            # The relayed Content-Type header carries the type; we only choose
            # the framing. Chunked is invalid for a body-less status, so it is
            # enabled only where a body is legal.
            if upstream.status not in (204, 304):
                response.enable_chunked_encoding()
            await response.prepare(request)

            # Past prepare(), the status line is on the wire: an error here
            # can no longer become a JSON error response. Stop honestly and
            # log instead — an SSE stream that ends early is what the client
            # sees, which is the truth.
            total = 0

            async def send(data: bytes) -> bool:
                """Write to the CLIENT. ``False`` once it has gone away."""
                try:
                    await response.write(data)
                except (
                    ConnectionResetError,
                    ConnectionAbortedError,
                    aiohttp.ClientConnectionError,
                ):
                    return False
                return True

            # Reading upstream and writing to the client are separated on
            # purpose, because the SAME exception type means opposite things
            # on the two sides and one `try` around both cannot tell them
            # apart. `ServerTimeoutError` is an `asyncio.TimeoutError` AND an
            # `aiohttp.ClientConnectionError`, so an upstream that went quiet
            # was being logged as "the client left" and answered with a CLEAN
            # end — the silent truncation this whole path exists to prevent.
            # Which side raised is the only reliable discriminator, and it is
            # structural.
            chunks = upstream.content.iter_any().__aiter__()
            try:
                while True:
                    try:
                        chunk = await chunks.__anext__()
                    except StopAsyncIteration:
                        break
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        # The UPSTREAM broke or went quiet mid-stream. Returning
                        # the prepared response here would let aiohttp finish it
                        # NORMALLY — the chunked terminator goes out and the
                        # client reads a clean 200 that merely has no
                        # ``message_stop``: a truncated answer it has no reason to
                        # retry, which is strictly worse than native, where the
                        # same failure arrives as a premature close and IS
                        # retried. So the connection is aborted, which is that
                        # premature close.
                        logger.warning(
                            "model-gateway: %s -> %s stream ended early after %dB: %s",
                            _log_safe(decision.forward_model), decision.family_id,
                            total, _log_safe(exc),
                        )
                        access(
                            upstream.status,
                            stream=is_stream,
                            extra=f"bytes={total} note=upstream_ended_early",
                        )
                        _abort_connection(request)
                        return response

                    if rewriter is None:
                        out = chunk
                    else:
                        out = _guarded(rewriter.feed, chunk, what="SSE id rewrite")
                        if out is _ABANDON:
                            # Abandon the REWRITE, not the stream: what the
                            # rewriter was holding is upstream's, already off the
                            # socket, so it goes out ahead of this chunk and
                            # everything after is relayed verbatim.
                            out = rewriter.take_pending() + chunk
                            rewriter = None
                            rewrite_failed = True
                    if out:
                        # AFTER the rewrite and BEFORE the write: the
                        # accumulator must see exactly the bytes the client
                        # sees, and it must not be able to delay them. It
                        # returns nothing — these bytes are already committed.
                        if accumulator is not None and _guarded(
                            accumulator.feed, out, what="usage accounting",
                        ) is _ABANDON:
                            accumulator = None
                        # Before the write as well: the client's next request
                        # may follow the last byte of this answer at once.
                        if answer is not None and _guarded(
                            answer.feed, out, what="account notice answer",
                        ) is _ABANDON:
                            answer = None
                        if not await send(out):
                            # The CLIENT went away (closed a tab, hit Esc). Routine,
                            # not an error, and NOT something to abort over: there
                            # is no longer anyone to tell.
                            access(
                                upstream.status,
                                stream=is_stream,
                                extra=f"bytes={total} note=client_disconnected",
                            )
                            return response
                        total += len(out)

                if rewriter is not None:
                    tail = _guarded(rewriter.flush, what="SSE id flush")
                    if tail is _ABANDON:
                        tail = rewriter.take_pending()
                        rewrite_failed = True
                    if tail:
                        if accumulator is not None and _guarded(
                            accumulator.feed, tail, what="usage accounting",
                        ) is _ABANDON:
                            accumulator = None
                        if not await send(tail):
                            access(
                                upstream.status,
                                stream=is_stream,
                                extra=f"bytes={total} note=client_disconnected",
                            )
                            return response
                        total += len(tail)

                if answer is not None:
                    _guarded(answer.close, what="account notice answer")
                try:
                    await response.write_eof()
                except (
                    ConnectionResetError,
                    ConnectionAbortedError,
                    aiohttp.ClientConnectionError,
                ):
                  access(
                      upstream.status,
                      stream=is_stream,
                      extra=f"bytes={total} note=client_disconnected",
                  )
                  return response
            except asyncio.CancelledError:
                # ``handler_cancellation=True`` (see ``run_app`` in
                # ``model_router.__main__``) cancels this handler the moment
                # the CLIENT goes away — which is the whole point, it drops
                # the upstream request instead of burning quota on an answer
                # nobody will read. But ``CancelledError`` is a
                # BaseException: it passes straight through every
                # ``except (ClientError, TimeoutError)`` below, so without
                # this the most common real-world ending — the user hit Esc —
                # was the ONE outcome that wrote no access line at all, and
                # the `client_disconnected` branches only ever fired in
                # tests. Logged, then re-raised: swallowing a cancellation
                # would leave the task running against a dead connection.
                access(
                    upstream.status,
                    stream=is_stream,
                    extra=f"bytes={total} note=client_disconnected",
                )
                raise
            if rewriter is not None:
                _log_repair(
                    decision.family_id, rewriter.stats, rewriter.blocks_suppressed,
                )
            access(upstream.status, stream=is_stream, extra=f"bytes={total}")
            return response
    except asyncio.TimeoutError:
        logger.warning(
            "model-gateway: %s -> %s went quiet for %ss",
            _log_safe(decision.forward_model), decision.family_id,
            gateway.config.upstream_idle_timeout_s,
        )
        access(502, stream=stream_requested, extra="note=upstream_timeout")
        return _json_error(
            502,
            "api_error",
            f"upstream {decision.upstream} sent nothing for "
            f"{gateway.config.upstream_idle_timeout_s}s",
            headers=RETRYABLE_HEADERS,
        )
    except aiohttp.ClientError as exc:
        logger.warning(
            "model-gateway: %s -> %s unreachable: %s",
            _log_safe(decision.forward_model), decision.family_id, _log_safe(exc),
        )
        access(502, stream=stream_requested, extra="note=upstream_unreachable")
        return _json_error(
            502,
            "api_error",
            f"upstream {decision.upstream} unreachable: {exc}",
            headers=RETRYABLE_HEADERS,
        )


def _abort_connection(request: web.Request) -> None:
    """Kill the connection so a half-written response READS as half-written.

    The only honest ending for a response whose body stopped arriving after
    the status line went out. aiohttp would otherwise close the chunked body
    cleanly, and a truncated SSE stream ending in a well-formed EOF is
    indistinguishable, to the client, from a complete one — it stops, shows a
    partial answer and never retries. An aborted transport surfaces as
    ``ClientPayloadError`` / a premature close, which is what the same
    upstream failure looks like natively and what every client already knows
    how to handle.

    Best-effort by design: no transport (a test double, a connection already
    gone) means there is nothing left to abort.
    """
    transport = request.transport
    if transport is None:
        return
    try:
        transport.abort()
    except Exception:  # noqa: BLE001 — a cleanup path may never raise
        logger.debug("model-gateway: transport abort failed", exc_info=True)


def _log_repair(family_id: str, stats: RepairStats, suppressed: int = 0) -> None:
    """One line per RESPONSE that needed repairing — not one per block.

    Both response paths (buffered JSON and SSE) come through here, so "log
    once" is a property of one function rather than a convention two call
    sites happen to share.
    """
    if not stats.changed:
        return
    logger.info(
        "model-gateway: normalised vendor tool ids on %s (%s suppressed_blocks=%d)",
        family_id, stats.summary(), suppressed,
    )


def _key_cooling_until(
    gateway: "Gateway", vendor: Vendor, name: str, verdict: str,
    headers: "Mapping[str, str]",
) -> float:
    """When a refused key may serve again (wall clock), v0.2.111.

    Exhausted / rate limited: the reset of the quota window the gateway last
    read FOR THAT KEY (:meth:`UsageWindows.known_reset` — no new quota call),
    else the upstream's ``Retry-After``, else :data:`KEY_COOLDOWN_EXHAUSTED_S`.
    Rejected (invalid): :data:`KEY_COOLDOWN_INVALID_S`. Always bounded by
    :data:`KEY_COOLDOWN_MAX_S`, so a cooldown always ends by itself.
    """
    now = gateway.keys.wall_now()
    if verdict == KEY_REFUSED_EXHAUSTED:
        reset = gateway.usage_windows.known_reset(vendor.vendor_id, name, now=now)
        wait = parse_retry_after(headers.get("Retry-After"))
        if reset is not None:
            until = reset
        elif wait is not None and wait > 0:
            until = now + wait
        else:
            until = now + KEY_COOLDOWN_EXHAUSTED_S
    else:
        until = now + KEY_COOLDOWN_INVALID_S
    return min(until, now + KEY_COOLDOWN_MAX_S)


async def _key_covering_model(
    gateway: "Gateway", vendor: Vendor, model: str, tried: "tuple[str, ...]",
) -> Optional[KeyResult]:
    """The vendor's next key for a model that key's plan may cover, or
    ``None``: only where the user lets the keys stand in for each other, and
    never one already tried, cooling, or held for this model."""
    plan = gateway.keys.plan_of(vendor.vendor_id)
    if plan is None or not gateway.keys.fallback_allowed(vendor):
        return None
    for name in plan[0]:
        if (
            name in tried
            or gateway.keys.cooling_until(vendor.vendor_id, name) is not None
            or gateway.plan_holds.held(vendor.vendor_id, name, model) is not None
        ):
            continue
        result = await gateway.keys.aresolve_named(vendor, name)
        if result.key:
            return result
    return None


def _served_key_fields(
    gateway: "Gateway", decision: Route, key_name: str,
) -> "tuple[str, bool]":
    """``(name, is_fallback)`` to record for this attempt — ``("", False)``
    unless the attempt is on a vendor route whose vendor HAS an entry, so a
    vendor without one writes the access line and ledger row it always did.
    ``is_fallback``: the name is not the entry's primary."""
    vendor = decision.vendor
    if vendor is None or not key_name:
        return "", False
    plan = gateway.keys.plan_of(vendor.vendor_id)
    if plan is None:
        return "", False
    return key_name, key_name != plan[0][0]


def _auth_rejection_is_key_level(status: int, raw: bytes) -> bool:
    """Is a vendor 401/403 about the KEY, or about the MODEL?

    The two feed different machinery and must not be conflated:

    * KEY-level (401, or a 403 about the credential) increments the
      auth-strike counter — three consecutive and the last-good key store is
      invalidated, because a key the VENDOR rejects must not keep serving
      stale.
    * MODEL-level (HTTP 403 ``AccessDenied``, error code ``access_denied``)
      means the model is gated or deprecated while the key is perfectly
      good. Feeding those to the strike counter would invalidate a healthy
      key after three requests for models the vendor itself still lists —
      the exact trap this classifier exists to defuse.

    Only the DOCUMENTED model-level shape is exempted: the vendor's own
    client docs describe deprecated models answering 403 with that code, and
    :mod:`model_router.quota` established the house rule that a claim of
    this size needs positive evidence in the body. An unparseable body, or a
    403 whose error shape is unrecognised, counts as key-level — which is
    the pre-addendum behaviour, no worse — because the strike counter's
    purpose (protecting the last-good store) must not silently switch off on
    a body the gateway could not read.
    """
    if status == 401:
        return True
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        return True
    if not isinstance(payload, dict):
        return True
    error = payload.get("error")
    if not isinstance(error, dict):
        return True
    code = str(error.get("code") or "").strip().lower()
    error_type = str(error.get("type") or "").strip().lower()
    return "access_denied" not in (code, error_type)


async def _vendor_stream_error_response(
    request: web.Request,
    gateway: "Gateway",
    vendor: Vendor,
    upstream: aiohttp.ClientResponse,
    access: Callable[..., None],
    *,
    facts: Optional[RequestFacts] = None,
) -> web.StreamResponse:
    """A streamed vendor 4xx: translated if it is a context overflow, else
    the vendor's own bytes verbatim.

    An SSE ``event: error`` body cannot be classified without reading it,
    and an aiohttp ``StreamReader`` cannot be un-read — so this branch owns
    the response end to end, the same shape
    :func:`_auth_rejection_response` uses for 401/403. Reached only for a
    vendor that DECLARES an overflow shape
    (:attr:`Vendor.context_overflow_markers`); every other vendor's streamed
    4xx takes the ordinary relay below, byte for byte as before.

    Past :data:`_VENDOR_ERROR_BODY_LIMIT_BYTES` the held bytes are written
    and the remainder streamed verbatim: the bound is on what is HELD, not
    on the relay, and a body that large is not an error envelope anyone
    recognises anyway.
    """
    relay = gateway.relay_headers(upstream)
    raw, overflowed = await _buffer_bounded(
        upstream.content, _VENDOR_ERROR_BODY_LIMIT_BYTES,
    )
    translated = (
        None if overflowed else _translate_context_overflow(
            vendor, raw, gateway=gateway, facts=facts,
        )
    )
    if translated is not None:
        access(
            400,
            stream=True,
            extra=(
                f"bytes={len(raw)} note=context_overflow "
                f"upstream_status={upstream.status}"
            ),
        )
        return translated
    if overflowed:
        logger.warning(
            "model-gateway: %s streamed error exceeds %d bytes; relayed "
            "verbatim without overflow translation",
            vendor.vendor_id, _VENDOR_ERROR_BODY_LIMIT_BYTES,
        )
    response = web.StreamResponse(status=upstream.status, headers=relay)
    response.enable_chunked_encoding()
    await response.prepare(request)
    total = len(raw)
    await response.write(raw)
    async for chunk in upstream.content.iter_any():
        await response.write(chunk)
        total += len(chunk)
    await response.write_eof()
    access(
        upstream.status,
        stream=True,
        extra=f"bytes={total} note=vendor_error_relayed",
    )
    return response


async def _auth_rejection_response(
    request: web.Request,
    gateway: "Gateway",
    vendor: Vendor,
    upstream: aiohttp.ClientResponse,
    access: Callable[..., None],
    *,
    quota_route: Optional[Callable[[bytes], Awaitable[web.StreamResponse]]] = None,
    held: Optional[tuple[bytes, bool]] = None,
    key_name: str = "",
) -> web.StreamResponse:
    """Classify a vendor 401/403, then relay the vendor's own answer verbatim.

    ``key_name`` (v0.2.112): the secret NAME this attempt used — a 403 that is
    NOT quota in disguise is not a quota refusal, so it ends that key's
    client-visible retry streak (``_proxy`` resets every other non-quota
    status itself; this one had to wait for the classification here).

    ``held`` (v0.2.111): the ``(prefix, overflowed)`` the key-fallback
    branch of :func:`_proxy` already read to classify a 403 — used instead of
    reading the stream again, which would answer empty.

    The body has to be read to classify it (see
    :func:`_auth_rejection_is_key_level`), and an aiohttp ``StreamReader``
    cannot be un-read — so this branch OWNS the response end to end, exactly
    like :func:`_quota_response` owns the quota statuses. Past the hold bound
    the held bytes are written and the remainder streamed, verbatim, the
    relay shape :func:`_relay_vendor_json` uses for oversized bodies: the
    classification is ours, the answer is the vendor's, and neither editing
    the other is the bug this whole function avoids.

    BEFORE the auth classification, a 403 whose held body reads as a QUOTA
    refusal (``is_quota_refusal`` — the same evidence helpers the classifier
    uses) is a quota refusal in disguise and takes ``quota_route`` — the
    exact route a 429/402 takes (fallback ladder when armed, else the
    substituted envelope) with NO auth strike: a "You've reached your 5-hour
    usage limit" 403 is about the ALLOWANCE, not the credential, and
    striking the key would disable a healthy one (observed live with a
    vendor answering that shape four times, 2026-10-07..11). A 401 is never
    quota-routed, a 403 without quota evidence classifies exactly as
    before, and the documented MODEL-level shape (``access_denied``) keeps
    its verbatim relay even if its message happens to use quota words: the
    model exemption takes precedence over the quota carve-out.
    """
    relay = gateway.relay_headers(upstream)
    raw, overflowed = held if held is not None else await _buffer_bounded(
        upstream.content, _AUTH_BODY_LIMIT_BYTES,
    )
    if (
        upstream.status == 403
        and quota_route is not None
        and not overflowed
        and _auth_rejection_is_key_level(403, raw)
        and is_quota_refusal(403, raw, upstream.headers)
    ):
        # Overflow stays OUT of this branch: past the hold bound the body is
        # a prefix, and the auth relay below streams it whole — the quota
        # evidence in a giant body is not worth losing the verbatim relay
        # for. The one access line is quota_route's to write.
        logger.info(
            "model-gateway: vendor %s answered 403 with quota evidence "
            "(a quota refusal in disguise) — routed to the quota answer, "
            "no auth strike",
            _log_safe(vendor.vendor_id),
        )
        return await quota_route(raw)
    key_level = _auth_rejection_is_key_level(upstream.status, raw)
    if key_level:
        gateway.note_vendor_auth_rejection(vendor.vendor_id)
        auth_class = "key"
    else:
        logger.info(
            "model-gateway: vendor %s refused the MODEL, not the key "
            "(access_denied 403; likely a deprecated id the vendor still "
            "lists) — relayed without an auth strike",
            _log_safe(vendor.vendor_id),
        )
        auth_class = "model_access_denied"
    if overflowed:
        logger.warning(
            "model-gateway: %s auth rejection exceeds %d bytes; classified "
            "from the held prefix and relayed verbatim",
            vendor.vendor_id, _AUTH_BODY_LIMIT_BYTES,
        )
        response = web.StreamResponse(status=upstream.status, headers=relay)
        response.enable_chunked_encoding()
        await response.prepare(request)
        total = len(raw)
        await response.write(raw)
        async for chunk in upstream.content.iter_any():
            await response.write(chunk)
            total += len(chunk)
        await response.write_eof()
        access(
            upstream.status, stream=False,
            extra=f"note=vendor_auth auth_class={auth_class}",
        )
        return response
    access(
        upstream.status,
        stream=False,
        extra=f"bytes={len(raw)} note=vendor_auth auth_class={auth_class}",
    )
    return web.Response(status=upstream.status, headers=relay, body=raw)


def _exhausted_reading(
    gateway: "Gateway", vendor: Vendor, key_name: str,
    max_age_s: float = EXHAUSTED_READING_MAX_AGE_S,
) -> list[Window]:
    """The vendor windows that DEFINITIVELY explain refusing this key, or
    ``[]`` (:meth:`UsageWindows.exhausted_windows` holds the bar: 100 % USED,
    a reset still ahead, a current reading). The clock is the resolver's wall
    clock, as for the key cooldown. Guarded like every optional pass: a
    defect in the reading is "no evidence" — the refusal is then relayed as
    it always was — never a request lost."""
    now = gateway.keys.wall_now()
    # ``_guarded`` forwards positional arguments only, and ``now`` is
    # keyword-only on purpose (a positional clock beside a key name would be
    # free to transpose) — hence the lambda.
    return _guarded(
        lambda: gateway.usage_windows.exhausted_windows(
            vendor.vendor_id, key_name, now=now, max_age_s=max_age_s,
        ),
        what="quota fail-fast reading",
    ) or []


def _quota_answer(
    status: int,
    raw: bytes,
    headers: "Mapping[str, str]",
    vendor: Vendor,
    stream_requested: bool,
    access: Callable[..., None],
    *,
    retries: Optional[QuotaRetryStreaks] = None,
    key_name: str = "",
    exhausted: Sequence[Window] = (),
    last_full: Sequence[Window] = (),
) -> web.Response:
    """The ONE quota answer builder, from ``(status, body, headers)``.

    Substituted envelope (naming the vendor, carrying the reset hint) +
    access line + the vendor's own machine-readable wait relayed. Shared by
    :func:`_quota_response` (which owns the body read, the DEBUG log and the
    re-probe) and the quota-in-disguise route a vendor 403 can take through
    :func:`_auth_rejection_response`, so the sentence a user receives cannot
    depend on WHICH status carried the quota evidence.

    Reached only once the gateway's own alternatives are spent (key fallback
    and the ladder both run before it), which is what makes this the one
    place for the client-facing advice (owner, 2026-12-21):

    * ``exhausted`` — the gateway's usage reading says this key's window is
      full and names when it resets: the FAIL-FAST answer
      (:data:`QUOTA_FAIL_FAST_HEADERS`, the reset time in the sentence, no
      wait handed on) and the key's retry streak ends with the episode.
    * otherwise the vendor's ``Retry-After`` is handed on, ESCALATED on the
      key's consecutive-retry streak when ``retries`` is given (2x first,
      1.2x each next, capped — :mod:`model_router.quota_retry`), verbatim
      without it. A wait that does not parse to a positive number of seconds
      is always relayed verbatim: there is nothing to escalate.

    ``last_full`` (v0.2.113) — the full windows of an OLDER reading of this
    key, reset still ahead: too old to refuse a retry on, but the only honest
    "when?" there is, so the sentence states them.
    """
    # One order for both — by label, so ``5h`` reads before ``wk``. The
    # sentence says the LABEL, the access line the window ID (the stable
    # spelling a log is grepped by).
    ordered = sorted(exhausted or last_full, key=lambda w: w.label)
    windows = [(w.label, w.percent or 0.0, w.resets_at or 0.0) for w in ordered]
    if exhausted:
        evidence = " ".join(
            f"quota_fail_fast={w.id}:{(w.percent or 0.0):.0f}%" for w in ordered
        )
        access(
            CLIENT_QUOTA_STATUS,
            stream=stream_requested,
            extra=(
                f"note=vendor_quota upstream_status={status} "
                f"quota_class={CLASS_EXHAUSTED} {evidence}"
            ),
        )
        if retries is not None:
            # The episode is closed by this very answer: whatever the vendor
            # says after the reset is a new one.
            retries.reset(vendor.vendor_id, key_name)
        return web.json_response(
            exhausted_error_body(vendor_display_name(vendor), windows, status=status),
            status=CLIENT_QUOTA_STATUS,
            headers=QUOTA_FAIL_FAST_HEADERS,
        )
    hint = find_reset_hint(raw, headers)
    classification = classify_quota(status, raw, headers)
    body = quota_error_body(
        vendor_display_name(vendor),
        hint,
        status=status,
        classification=classification,
        wait_hint=find_wait_hint(raw, headers),
        windows=windows,
    )
    access(
        CLIENT_QUOTA_STATUS,
        stream=stream_requested,
        # The classification is in the LOG as well as in the message: when a
        # user reports "it told me to switch models", the line says whether
        # the gateway had evidence for that or fell back to the weaker
        # sentence, without needing the body it deliberately did not keep.
        extra=" ".join(
            part
            for part in (
                f"note=vendor_quota upstream_status={status} "
                f"quota_class={classification}",
                # WHICH evidence carried the verdict, beside the verdict
                # itself — see quota_evidence_fields. A support question
                # ("it told me to switch models") is answerable from this
                # line alone, without the body deliberately not kept.
                quota_evidence_fields(raw, headers),
            )
            if part
        ),
    )
    # The vendor's own wait, relayed: the BODY is replaced (that is this
    # builder's whole job), but "when may I try again?" is machine-readable
    # advice the client acts on, and dropping it turns a 30 s rate limit into
    # a guess. ``x-should-retry`` says the same thing to an SDK that reads it
    # rather than the header. ESCALATED on the key's retry streak when the
    # gateway holds one (v0.2.112): whole seconds, rounded UP, so a client
    # never retries before the advised wait.
    quota_headers = dict(RETRYABLE_HEADERS)
    retry_after = headers.get("Retry-After")
    if retry_after:
        quota_headers["Retry-After"] = _client_retry_after(
            retry_after, retries, vendor.vendor_id, key_name,
        )
    return web.json_response(
        body, status=CLIENT_QUOTA_STATUS, headers=quota_headers,
    )


def _client_retry_after(
    retry_after: str,
    retries: Optional[QuotaRetryStreaks],
    vendor_id: str,
    key_name: str,
) -> str:
    """The ``Retry-After`` value to hand the client for one quota refusal.

    The vendor's own string, verbatim, unless the gateway holds the streak
    state AND the string parses to a positive number of seconds (a
    delta-seconds or HTTP-date value — :func:`parse_retry_after`): then the
    escalated wait (:meth:`QuotaRetryStreaks.advise`) as whole seconds
    rounded up. A ``0`` ("retry immediately"), a negative, a non-numeric or
    an absent value has nothing to escalate and is relayed as the vendor
    wrote it — the pre-escalation behaviour, byte for byte.
    """
    if retries is None:
        return retry_after
    # Never raises by contract (:func:`parse_retry_after`): an unparseable
    # value is ``None``, never an exception on the refusal path.
    vendor_wait_s = parse_retry_after(retry_after)
    if vendor_wait_s is None or vendor_wait_s <= 0:
        return retry_after
    return str(math.ceil(retries.advise(vendor_id, key_name, vendor_wait_s)))


async def _quota_response(
    upstream: aiohttp.ClientResponse,
    vendor: Vendor,
    stream_requested: bool,
    access: Callable[..., None],
    reprobe: Optional[Callable[[str], Awaitable[web.StreamResponse]]] = None,
    *,
    raw: Optional[bytes] = None,
    gateway: Optional["Gateway"] = None,
    key_name: str = "",
) -> web.StreamResponse:
    """Replace a vendor's quota refusal with one that names the vendor.

    ONE of the two documented exceptions to relaying a vendor's ERROR
    verbatim (the other is the context-overflow translation,
    :func:`_translate_context_overflow`, which swaps a native "input too
    long" shape for the prompt-too-long envelope the client recovers from).
    The upstream body is read —
    bounded — for a reset hint and then logged at DEBUG, so support can still
    see the vendor's own words without them reaching a user who would read
    them as an Anthropic limit.

    The same body decides WHICH sentence is sent:
    :func:`model_router.quota.classify_quota` claims exhaustion only on
    positive evidence, so a thirty-second rate limit no longer tells the user
    to abandon the model family.

    JSON for a streaming request too, deliberately: an error status is not
    part of the stream. The SDK parses any non-2xx body as JSON whatever the
    request asked for, so an SSE frame here would surface as a parser
    exception with the typed ``rate_limit_error`` lost — the opposite of the
    point. ``stream_requested`` survives only as a field in the access line.

    An EXHAUSTED verdict is re-probed once before it is passed on, via
    ``reprobe`` (see :func:`_quota_reprobe`). It is the one verdict that tells
    a user to leave the model family, and it is reached from a single vendor
    answer that may describe a condition already gone. The 2026-09-25 log
    holds the shape: at 18:24:11.772 the same vendor answered the same model
    with 200 (277 KB), and at 18:24:12.852 came a refusal this module
    classifies EXHAUSTED — 1.1 SECONDS apart, and the sentence that reached
    the user told them to switch families. What CARRIED that verdict is not
    recoverable: the deciding body is written at DEBUG only, so nothing in
    the log separates the vendor's own error code from a reset time an hour
    out. That is the argument for the re-probe, and for
    :func:`quota_evidence_fields` on the access line. A rate-limited verdict
    is NOT re-probed: it sends the user nowhere, and a double request on
    every thirty-second throttle is a cost with no reader.

    The retried attempt writes the access line (with ``note=quota_reprobe``),
    so the caller must not also write one: one client request, one line.

    ``gateway`` and ``key_name`` (v0.2.112) bring the two facts the answer
    needs and this function did not have: whose key was refused, and the
    usage reading and retry streak to judge it by. When the reading
    DEFINITIVELY explains the refusal (:func:`_exhausted_reading` — a window
    at 100 % used with its reset still ahead) the re-probe is SKIPPED: it
    exists to repair a verdict reached from a single answer, and this one is
    corroborated by a second, independent source, so a re-send could only
    spend a request to be told the same thing. Without ``gateway`` (a caller
    with no state) everything runs exactly as before.
    """
    # A PEEK via the ONE shared home (:func:`_peek_quota_body`); ``raw`` lets
    # a caller that already read the body (the fallback ladder's branch,
    # which had to read it to decide) hand it over — reading a consumed
    # stream back would answer empty and silently downgrade the
    # classification below.
    if raw is None:
        raw = await _peek_quota_body(upstream)
    logger.debug(
        "model-gateway: %s quota refusal HTTP %d body=%s",
        vendor.vendor_id, upstream.status,
        # A body the gateway did not author, on a log line: same forging shape
        # as a client-controlled model id, one actor further out.
        _log_safe(raw.decode("utf-8", "replace")),
    )
    classification = classify_quota(upstream.status, raw, upstream.headers)
    exhausted = _exhausted_reading(gateway, vendor, key_name) if gateway is not None else []
    if not exhausted and reprobe is not None and classification == CLASS_EXHAUSTED:
        # No delay, deliberately. What is stale here is the VERDICT, not the
        # wait since it was issued — the evidence above is that the same
        # vendor answered the same model a second before — so waiting would
        # spend the client's request on the one thing that is not in doubt.
        # If the second attempt also refuses, the refusal below is the
        # vendor's own answer twice over, and it is sent.
        # The verdict being repaired rides the REPAIR's own line. Without
        # it, the log shows a request that took two upstream attempts and
        # says nothing about what the first one decided — and that first
        # verdict is the entire reason this re-probe exists. It is still one
        # client request and one line: the evidence joins the line the
        # re-probe writes rather than opening a second one.
        return await reprobe(quota_evidence_fields(raw, upstream.headers))
    return _quota_answer(
        upstream.status, raw, upstream.headers, vendor, stream_requested, access,
        retries=gateway.quota_retries if gateway is not None else None,
        key_name=key_name,
        exhausted=exhausted,
        last_full=(
            _exhausted_reading(gateway, vendor, key_name, max_age_s=math.inf)
            if gateway is not None else ()
        ),
    )


async def _peek_quota_body(upstream: aiohttp.ClientResponse) -> bytes:
    """The ONE bounded quota-body read, shared by every reader that mines a
    refusal for evidence (:func:`_quota_response`, :func:`_ladder_quota_branch`).

    A PEEK, deliberately, and the one place ``read(n)``'s real semantics (what
    has ARRIVED, trimmed to n — see :func:`_buffer_bounded`) are harmless:
    these bodies are mined and logged, not relayed whole (the first-party
    ladder terminal relays what it read — bounded, and the rarer case by far),
    so a short read costs at most a hint that was still in flight. Kept as
    ONE home so the "no unbounded read of a discarded body" asymmetry stays
    checkable (``tests/test_v0294_gateway_relay_buffer.py``).
    """
    return await upstream.content.read(_QUOTA_BODY_PEEK_BYTES)


async def _ladder_quota_branch(
    upstream: aiohttp.ClientResponse,
    gateway: "Gateway",
    decision: Route,
    access: Callable[..., None],
    *,
    stream_requested: bool,
    escalate: Callable[[str], Awaitable[Optional[web.StreamResponse]]],
    retry: Optional[Callable[[str], Awaitable[web.StreamResponse]]],
    raw: Optional[bytes] = None,
    key_name: str = "",
) -> web.StreamResponse:
    """Own a quota-status answer on a fallback-ladder-armed attempt (OD-9).

    ``key_name`` (v0.2.112) rides on to the terminal vendor quota answer, so
    the fail-fast reading is of the key that was refused and the escalated
    wait is charged to its own streak.

    Entered only when the caller armed the ladder AND holds the body as bytes
    (a streamed body cannot be re-sent, so its refusal goes to the client,
    exactly like the quota re-probe's own bound). This branch therefore OWNS
    the response: it reads the body to decide, and a body read is a body
    consumed. Also entered — with the body handed over in ``raw`` — for a
    vendor 403 whose body carries quota evidence (the quota-in-disguise
    route through :func:`_auth_rejection_response`): such an answer gets
    EXACTLY the ladder a 429/402 would have got.

    The order of its three outcomes is OD-9 verbatim:

    * a rate-limited 429 with ``retry-after`` within the threshold and a
      retry still available → sleep the STATED delay, then re-send the same
      bytes to the same rung (the caller's ``retry`` carries the recursion
      bound; the second refusal comes back here with ``retry=None`` and
      falls through);
    * otherwise → escalate to the next rung (``escalate``), which answers the
      next rung's response or ``None`` when it could not be served;
    * neither possible → the rung's OWN refusal, unchanged: the vendor quota
      envelope via :func:`_quota_response` (no re-probe — this request's
      recovery budget already went to the escalation attempt that failed, and
      a second same-rung send after that would be a third upstream request
      for one client turn), or — on the first-party route, which has no
      vendor to name — the original status and body relayed as read. Never a
      fabricated success.

    One access line per client request still holds: a retry or escalation
    writes the line that answers, carrying the verdict it repaired on its
    ``note`` (the ``quota_reprobe`` discipline); only the terminal case where
    this branch answers writes its own.
    """
    # A PEEK via the ONE shared home, unless a caller that already had to
    # read the body (the 403-in-disguise route through
    # ``_auth_rejection_response``, which classifies before it can know)
    # hands it over — reading a consumed stream back would answer empty and
    # silently downgrade the classification below.
    if raw is None:
        raw = await _peek_quota_body(upstream)
    classification = classify_quota(upstream.status, raw, upstream.headers)
    evidence = " ".join(
        part
        for part in (
            f"upstream_status={upstream.status}",
            f"quota_class={classification}",
            quota_evidence_fields(raw, upstream.headers),
        )
        if part
    )
    action, delay = _ladder_verdict(upstream.status, raw, upstream.headers)
    if action == LADDER_RETRY and retry is not None and delay is not None:
        # The vendor said when it will serve again and the window is short;
        # the sleep is the STATED delay (never longer than the threshold the
        # verdict already applied) so the retry is not spent against a limit
        # that is still in force.
        await asyncio.sleep(delay)
        return await retry(evidence)
    escalated = await escalate(evidence)
    if escalated is not None:
        return escalated
    if decision.vendor is not None:
        return await _quota_response(
            upstream, decision.vendor, stream_requested, access, raw=raw,
            gateway=gateway, key_name=key_name,
        )
    # First-party terminal: the original refusal, relayed as read. The peek
    # is bounded, so an error body longer than the bound truncates — logged,
    # and rarer than the case it serves (the ladder ended because the next
    # rung had no key, and the honest answer is the one the upstream gave).
    logger.info(
        "model-gateway: fallback ladder exhausted at the first-party rung "
        "(%s); relaying the original refusal %s",
        _log_safe(decision.forward_model), evidence,
    )
    access(
        upstream.status,
        stream=stream_requested,
        extra=f"note=ladder_exhausted {evidence}".strip(),
    )
    return web.Response(
        status=upstream.status,
        body=raw,
        headers=gateway.relay_headers(upstream),
    )


def _quota_reprobe(
    request: web.Request,
    gateway: Gateway,
    decision: Route,
    url: str,
    headers: dict[str, str],
    body: bytes,
    *,
    requested_model: str,
    stream_requested: bool,
    started: float,
    note: str,
    images: str = IMAGES_UNCOUNTED,
    facts: Optional[RequestFacts] = None,
    fallback_from: str = "",
    effort_requested: Optional[str] = None,
    effort_forwarded: Optional[str] = None,
    key_name: str = "",
    keys_tried: tuple[str, ...] = (),
) -> Callable[[str], Awaitable[web.StreamResponse]]:
    """A single re-send of a request whose quota refusal is being re-checked.

    Returns a callable rather than a response, so the decision to spend the
    second attempt stays where the evidence is (:func:`_quota_response`)
    while the machinery for sending it stays where every other send lives
    (:func:`_proxy`). Its one argument is REQUIRED and is the replaced
    verdict's evidence: a default would let a caller drop it silently, which
    is the very omission this parameter was added to close.

    ``body`` is BYTES and is reused verbatim — the same request, not a new
    one — which is why the caller builds this only when it holds bytes: a
    streamed body is already consumed and the refusal has to go to the client
    instead.

    ``allow_quota_reprobe=False`` is the recursion bound, and
    ``allow_oauth_retry=False`` is deliberate too: this attempt is already a
    repair, so it does not open a second front on the same request. A vendor
    that answers "exhausted" to everything therefore costs exactly two
    upstream requests and then answers the client.

    ``first_verdict`` is what the replaced verdict decided, as ``key=value``
    fields (:func:`model_router.quota.quota_evidence_fields`), and it rides
    this attempt's access line. A re-probe that SUCCEEDS is the only record of
    the verdict it repaired, so without it the log keeps the repair and drops
    the thing repaired — the same evidence loss the re-probe was added to
    close, one step later.

    ``facts`` is threaded through for the same reason it is on the first
    attempt: it is the evidence :func:`_submit_usage` counts FROM, so a
    re-probe that SUCCEEDS is a real turn for the user and must land in the
    usage ledger. Dropping it here made the repair invisible — the request
    answered, and the record said nothing happened. ``fallback_from`` rides
    along for the same reason (batch-7 B-1R): the re-probe is reachable from
    a fallback-ladder rung (the LAST rung has no escalation, so its exhausted
    verdict takes the shipped re-probe), and a re-probe that succeeds there
    is still the remapped request — without the field its ledger row would
    say an ordinary qwen turn answered, the one place a fallback could land
    invisible (R15).
    """
    async def resend(first_verdict: str) -> web.StreamResponse:
        return await _proxy(
            request,
            gateway,
            decision,
            url,
            headers,
            body,
            requested_model=requested_model,
            stream_requested=stream_requested,
            started=started,
            note=f"{note} note=quota_reprobe {first_verdict}".strip(),
            images=images,
            facts=facts,
            allow_oauth_retry=False,
            allow_quota_reprobe=False,
            fallback_from=fallback_from,
            effort_requested=effort_requested,
            effort_forwarded=effort_forwarded,
            key_name=key_name,
            keys_tried=keys_tried,
        )

    return resend


async def _buffer_bounded(
    content: aiohttp.StreamReader, limit: int,
) -> tuple[bytes, bool]:
    """Accumulate up to ``limit`` bytes; report whether the body outgrew it.

    ``StreamReader.read(n)`` is NOT "n bytes". aiohttp 3.x waits only until
    the buffer is non-empty and then returns what is BUFFERED, trimmed to n
    (``_read_nowait``), so a body still arriving in TCP segments comes back
    at whatever boundary the first wakeup found — and a truncated JSON body
    either fails to parse (the rewrite is skipped and a HALF document is
    relayed) or, worse, parses as a prefix that happens to be valid.
    Iterating to EOF is the only shape that means "at most n bytes" rather
    than "as much as had arrived".

    Returns ``(buffer, overflowed)``. On overflow the buffer holds everything
    read so far INCLUDING the chunk that crossed the bound, so the caller can
    write it and then stream the remainder: no byte is read twice, none is
    dropped, and the bound is on what is HELD, not on what is relayed.
    """
    buffer = bytearray()
    async for chunk in content.iter_any():
        buffer += chunk
        if len(buffer) > limit:
            return bytes(buffer), True
    return bytes(buffer), False


async def _relay_vendor_json(
    request: web.Request,
    gateway: Gateway,
    vendor: Vendor,
    upstream: aiohttp.ClientResponse,
    relay: dict[str, str],
    access: Callable[..., None],
    *,
    decision: Optional[Route] = None,
    facts: Optional[RequestFacts] = None,
    accumulator: Optional[UsageAccumulator] = None,
) -> web.StreamResponse:
    """Buffer a vendor's JSON response, normalise its tool ids, relay it.

    Buffering is confined to this branch — a vendor route, a JSON
    content-type — and bounded by
    :data:`model_router.tool_ids.JSON_BUFFER_LIMIT_BYTES`. Past the bound the
    bytes are relayed unrewritten with a warning: a proxy must not become a
    memory sink over a cosmetic id, and the streaming path (which is what
    Claude Code actually uses) has no such buffer at all.

    The accumulation goes through :func:`_buffer_bounded` rather than one
    ``read(limit + 1)`` because that call reads ONE chunk, not ``limit + 1``
    bytes: a response split across TCP segments came back truncated, which is
    a relayed half-document, not a missed rewrite.

    Two things ride on the body already being held here, and neither is worth
    a second copy of it:

    * the ``usage`` block is handed to ``accumulator`` rather than re-buffered;
    * a ``count_tokens`` answer is checked for the vendor zero (see
      :func:`model_router.usage.guard_count_tokens`) and labelled with where
      its number came from. That label is added on the VENDOR route only —
      decorating a first-party response with a field Anthropic never sent is
      the "worse than native" this gateway exists not to be.
    """
    raw, overflowed = await _buffer_bounded(
        upstream.content, JSON_BUFFER_LIMIT_BYTES,
    )
    if overflowed:
        logger.warning(
            "model-gateway: %s response exceeds %d bytes; relayed without "
            "tool-id normalisation",
            vendor.vendor_id, JSON_BUFFER_LIMIT_BYTES,
        )
        response = web.StreamResponse(status=upstream.status, headers=relay)
        response.enable_chunked_encoding()
        await response.prepare(request)
        total = len(raw)
        await response.write(raw)
        async for chunk in upstream.content.iter_any():
            await response.write(chunk)
            total += len(chunk)
        await response.write_eof()
        access(upstream.status, stream=False, extra=f"bytes={total}")
        return response

    # A native context-overflow refusal is TRANSLATED before anything else
    # touches the body: the vendor's own envelope is not one the client can
    # recover from, and no id normalisation or usage read of a refusal
    # matters once the answer is being replaced. Vendors without a declared
    # overflow shape (:attr:`Vendor.context_overflow_markers`) never enter
    # the branch — their 4xx bodies relay exactly as before.
    if 400 <= upstream.status < 500 and vendor.context_overflow_markers:
        translated = _translate_context_overflow(
            vendor, raw, gateway=gateway, facts=facts,
        )
        if translated is not None:
            access(
                400,
                stream=False,
                extra=(
                    f"bytes={len(raw)} note=context_overflow "
                    f"upstream_status={upstream.status}"
                ),
            )
            return translated

    out = raw
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        payload = None
    #: The body as it currently stands, through the edits below. ``out`` is
    #: only re-serialised when this object stops being the one ``raw``
    #: decoded to, which is what keeps an untouched response byte-identical.
    body_obj: Any = payload
    if (
        isinstance(payload, dict)
        and 200 <= upstream.status < 300
        and not (facts is not None and facts.count_tokens)
    ):
        # v0.2.102 (G2): the SAME cache-field completion the SSE rewriter
        # applies to message_start/message_delta, so a buffered vendor body
        # tells the client's prompt-cache indicator what the vendor said —
        # its figures, its other cache dialect mapped, zeros when it said
        # nothing. Done BEFORE the usage accounting below so the ledger and
        # the client see the same block, the invariant the streamed path
        # already keeps (the accumulator feeds on post-rewrite bytes there).
        usage_block = payload.get("usage")
        if isinstance(usage_block, dict):
            completed = _guarded(
                complete_cache_fields, usage_block,
                what="cache-field completion",
            )
            if completed is True:
                body_obj = payload
                out = json.dumps(payload, **COMPACT_JSON).encode("utf-8")
    if accumulator is not None:
        # The bytes are already in hand, so this is a parse and not a copy.
        _guarded(accumulator.observe_body, out, what="usage accounting")
    normalised = _guarded(
        normalise_vendor_response,
        payload,
        gateway.id_map(vendor),
        what="vendor response normalisation",
    ) if isinstance(payload, dict) else None
    failed = normalised is _ABANDON
    if normalised is not None and not failed:
        patched, stats = normalised
        if stats.changed:
            _log_repair(vendor.vendor_id, stats)
            body_obj = patched
            out = json.dumps(patched, **COMPACT_JSON).encode("utf-8")
    note = " note=rewrite_failed" if failed else ""
    if (
        facts is not None
        and facts.count_tokens
        and 200 <= upstream.status < 300
    ):
        guarded = _guarded(
            guard_count_tokens,
            body_obj,
            facts.count_estimate,
            what="count_tokens zero-guard",
        )
        if guarded is not _ABANDON:
            labelled, substituted = guarded
            if labelled is not body_obj:
                body_obj = labelled
                out = json.dumps(labelled, **COMPACT_JSON).encode("utf-8")
            if substituted:
                note = f"{note} note=count_tokens_estimated"
                _guarded(
                    note_count_substitution,
                    vendor.vendor_id,
                    decision.forward_model if decision is not None else "-",
                    what="count_tokens substitution notice",
                )
    # Relaying the vendor's own bytes is the fallback: a cosmetic id costs
    # the NEXT request a repair, a 500 costs this one entirely.
    access(
        upstream.status,
        stream=False,
        extra=f"bytes={len(out)}{note}",
    )
    return web.Response(status=upstream.status, headers=relay, body=out)


async def hello_handler(request: web.Request) -> web.Response:
    """The client's preconnect probe: ``HEAD /api/hello``, answered 200 empty.

    Claude Code opens the connection and warms DNS/TCP with this before the
    first real call. Against ``api.anthropic.com`` it gets a 200; here it used
    to land on the catch-all 404, which the client counts as a failed
    endpoint check on every session start — a difference from native visible
    in the client's own diagnostics for no reason at all.

    No auth: it carries no information and reveals none. It is answered for
    GET as well, because a probe that guesses the verb should not get a
    different verdict.
    """
    return web.Response(status=200)


async def not_found_handler(request: web.Request) -> web.Response:
    return _json_error(
        404,
        "not_found_error",
        f"the model gateway has no route for {request.path!r}. It serves "
        "/health, /usage, /usage/windows, /vendor-keys, /v1/models, /v1/messages and "
        "/v1/messages/count_tokens.",
    )


def create_app(
    config: GatewayConfig,
    *,
    vendors: Mapping[str, Vendor] = VENDORS,
    anthropic: AnthropicFamily = ANTHROPIC_FAMILY,
    oauth_reader: Optional[OAuthReader] = None,
    key_resolver: Optional[VendorKeyResolver] = None,
    token_permissions: OwnerOnlyState = "unknown",
    token_file_stamp: Optional[Mapping[str, object]] = None,
) -> web.Application:
    """Build the application. Pure: binds nothing, starts no I/O."""
    gateway = Gateway(
        config,
        vendors=vendors,
        anthropic=anthropic,
        oauth_reader=oauth_reader,
        key_resolver=key_resolver,
        token_permissions=token_permissions,
        token_file_stamp=token_file_stamp,
    )
    app = web.Application(
        middlewares=[loopback_only_middleware, inflight_middleware],
        client_max_size=UNBOUNDED_CLIENT_MAX_SIZE,
    )
    app[APP_KEY] = gateway

    _add_route(app, "GET", "/health", health_handler, name="health")
    _add_route(app, "GET", "/usage", usage_handler, name="usage")
    _add_route(
        app, "GET", "/usage/windows", usage_windows_handler, name="usage_windows",
    )
    _add_route(app, "HEAD", "/api/hello", hello_handler, name="hello_head")
    _add_route(app, "GET", "/api/hello", hello_handler, name="hello_get")
    _add_route(app, "GET", "/vendor-keys", vendor_keys_handler, name="vendor_keys")
    _add_route(app, "GET", "/v1/models", models_handler, name="models")
    _add_route(app, "POST", "/v1/messages", messages_handler, name="messages")
    _add_route(
        app,
        "POST",
        "/v1/messages/count_tokens",
        messages_handler,
        name="count_tokens",
    )
    app.router.add_route("*", "/{tail:.*}", not_found_handler)

    async def _on_startup(_: web.Application) -> None:
        await gateway.start()

    async def _on_cleanup(_: web.Application) -> None:
        await gateway.stop()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


__all__ = [
    "APP_KEY",
    "COUNT_TOKENS_PATH",
    "RETRYABLE_HEADERS",
    "REWRITE_BUFFER_NOTE",
    "SCOPE_PROBE_TASK_KEY",
    "UNBOUNDED_CLIENT_MAX_SIZE",
    "Gateway",
    "RequestFacts",
    "create_app",
    "loopback_only_middleware",
    "usage_handler",
    "usage_windows_handler",
]
