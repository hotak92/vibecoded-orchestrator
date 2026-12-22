# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Path, port and knob resolution for the gateway.

Every path resolves through :mod:`vco_lib.paths` — the state root is never
rebuilt inline from the user's home directory, there is no hardcoded
orchestrator root, and no venv is assumed. That matters because the gateway
runs on machines whose state root is redirected by ``VCT_STATE_DIR`` (dev
launchers) and whose home differs from the build host's.

(The forbidden inline form is deliberately not spelled out above: the
repo-wide gate ``tests/test_vct_root_dir_consolidation.py`` scans raw file
text and does not exempt docstrings, so naming the pattern in prose reads as
committing it.)

``vco_lib`` is imported at module scope on purpose. It is part of every healthy
install (``install.py`` runs ``pip install -e .`` for the root distribution
before installing this one), so a failing import means a BROKEN install and
must surface loudly rather than degrade to an inline copy of the resolver.

Environment knobs (all optional; every one is read by code in this package)
--------------------------------------------------------------------------
``VCT_MODEL_GATEWAY_PORT``
    TCP port, and the ONLY way to pin one: it is what ``--port`` sets, and an
    explicitly requested port is never moved (see :data:`FALLBACK_PORT_RANGE`).
    Unset, the port resolves through :func:`resolve_port`:
    ``<vct_root>/model-gateway.port`` (the running daemon's file, the same
    convention ``hub.port`` uses), then ``<vct_root>/model-gateway.last-port``
    (the record of the port a gateway was last STARTED on, which outlives the
    daemon), then :data:`DEFAULT_PORT`.
``VCT_MODEL_GATEWAY_HOST``
    Bind address. Defaults to ``127.0.0.1`` and is REFUSED unless it resolves
    to a loopback address — see :func:`resolve_host`.
``VCT_MODEL_GATEWAY_CREDENTIALS``
    Path to the Claude CLI's credentials file. Defaults to
    ``<claude_user_dir()>/.credentials.json``.
``VCT_MODEL_GATEWAY_CONTEXT_TABLE``
    Path to the exported chat-model context table. Defaults to
    ``<vct_root>/model-gateway/chat_model_context.json``.
``VCT_MODEL_GATEWAY_SECRET_PROJECT``
    Project scope passed to the vct-secrets resolver — the PER-PROJECT
    OVERRIDE. Unset (the default) leaves ``secret_project`` ``None``, and
    :class:`model_router.secrets.VendorKeyResolver` then resolves this
    install's orchestrator root at runtime, through which SHARED secrets
    answer. Set it when the vendor key was stored against a specific project:
    that project's own key outranks the shared one, in both stores.
``VCT_MODEL_GATEWAY_CATALOG``
    Which versions of a model family reach the ``/model`` picker:
    :data:`CATALOG_FILTER_LATEST` (the default — only the newest version of
    each family, so the picker is the list of models a user would actually
    choose from) or :data:`CATALOG_FILTER_ALL` (every version the upstreams
    return, except ids withheld on grounds this knob does not govern:
    ``verified_ids`` truth-withholding and ``catalog_hide_ids`` curation
    survive ``all``, and ``catalog_exclude_prefixes`` drops ids from the
    catalog entirely). Ids withheld BY THIS KNOB are reported in
    ``_vct_catalog_hidden`` and counted in ``/health``, never silently
    dropped. An unrecognised value is an
    error at startup (:func:`resolve_catalog_filter`) rather than a silent
    fall back to the default: a knob whose typo does nothing is the failure
    mode this project has paid for before.
``VCT_MODEL_GATEWAY_WINDOW_ROWS``
    Which spellings of a 1M FIRST-PARTY model reach the ``/model`` picker:
    :data:`WINDOW_ROWS_ONE_M_ONLY` (the default — the ``[1m]`` row alone, so
    one model is one row) or :data:`WINDOW_ROWS_BOTH` (also the plain id,
    which the client budgets at its smaller default window — the way to hold
    a 1M model to that budget deliberately). The withheld plain id is
    reported in ``_vct_catalog_hidden`` and stays routable by name: this
    knob decides what is ADVERTISED, never what the gateway will answer to.
    An unrecognised value is an error at startup
    (:func:`resolve_window_rows`), for the reason given just above.
``VCT_MODEL_GATEWAY_PICKER_USAGE``
    Whether a vendor row's ``/model`` picker label carries its
    subscription's usage, e.g. ``glm-5.3 · Z.ai subscription · 1M ctx · 5h
    10% · wk 72% used``: :data:`PICKER_USAGE_ON` (the default) or
    :data:`PICKER_USAGE_OFF` for clean labels — ``off`` also means
    ``/v1/models`` never schedules a usage refresh. ``1``/``true``/``yes``
    and ``0``/``false``/``no`` are accepted as the same two answers. Unlike
    the two enums above, an unrecognised value does NOT refuse startup: it is
    the one knob here that changes only TEXT, and a daemon that will not
    start takes every chat routed through it down with it. It WARNs, names
    the valid values, and runs with the default — and ``/health`` reports the
    mode actually in force as ``picker_usage``, so the typo is visible.
``VCT_MODEL_GATEWAY_CATALOG_TTL`` / ``VCT_MODEL_GATEWAY_STATIC_RETRY_TTL`` /
``VCT_MODEL_GATEWAY_KEY_TTL``
    Cache lifetimes in seconds. Present so the smoke tests can drive the
    cache without sleeping; documented because a knob nobody can find is a
    knob that gets re-invented.
``VCT_MODEL_GATEWAY_KEY_STALE_MAX_S``
    How long the vendor-key resolver keeps serving the last-known-good key
    once resolution starts FAILING (issue 12, the 2026-09-20 update: the hub
    stop made the only route to an OS-keychain key unreachable for ~80
    minutes and nine 503 ``vendor_key_unavailable`` answers followed for a
    key that was fine). Default
    :data:`model_router.secrets.DEFAULT_SERVE_STALE_MAX_AGE_S` (6 h) — covers
    an update's hub-stop window with room to spare while a revoked key stops
    being served the same day. Not read in ``secrets.py`` itself: that module
    deliberately imports neither ``os`` nor ``subprocess`` (pinned by test),
    so the knob travels ``config`` → ``GatewayConfig`` → resolver
    constructor, exactly like ``VCT_MODEL_GATEWAY_KEY_TTL``.
``VCT_MODEL_GATEWAY_REWRITE_BUFFER_BYTES``
    How much of a request body the daemon will HOLD in order to rewrite ids
    in it, in bytes. Defaults to :data:`REWRITE_BUFFER_LIMIT_BYTES`. It is
    not a request ceiling — a body past it is forwarded upstream as a stream,
    unrewritten, never refused — so lowering it trades the rewrite for
    memory, and raising it does the reverse. A non-numeric or non-positive
    value falls back to the default (:func:`vco_lib.env_values.env_int`): an unbounded buffer
    is not a state a typo should be able to reach.
``VCT_MODEL_GATEWAY_UPSTREAM_HEADERS_TIMEOUT_S``
    Seconds from issuing an upstream request to the arrival of its response
    HEADERS. Unset, the bound is :attr:`GatewayConfig.upstream_idle_timeout_s`
    plus :data:`UPSTREAM_UPLOAD_ALLOWANCE_S` (1800 + 600 = 2400 s), so a
    non-streaming completion — whose headers arrive only when the whole
    answer is ready — keeps the full idle bound it always had, counted from
    the end of its upload. It is the backstop for a body UPLOAD that stalls
    (an upstream that stops reading), the one pre-header phase no other bound
    covers; DNS, the pool and the connect have their own 30 s bound. The
    streaming body AFTER the headers is never bounded by it. Accepted range:
    finite, above 0 and at most :data:`UPSTREAM_HEADERS_TIMEOUT_MAX_S`;
    anything else (garbage, ``0``, a negative, ``inf``, ``nan``, too large)
    keeps the default.
``VCT_MODEL_GATEWAY_UPSTREAM_RETRY_WINDOW_S``
    Seconds during which the gateway may START another attempt after a
    failure that provably sent nothing upstream — aiohttp's
    ``ClientConnectorError`` (DNS failure, connect refused or reset, no
    route; TLS certificate/handshake errors excepted, they are not
    transient) and ``ConnectionTimeoutError`` (the 30 s pool + DNS + connect
    bound) — before answering the retryable 502 (default
    :data:`DEFAULT_UPSTREAM_RETRY_WINDOW_S`, 75; ``0`` answers the first
    failure). Anything that can happen after the body was written (server
    disconnected, a reset after connect, the idle or headers bound) is
    NEVER retried here: the upstream may already have the request, so it is
    answered with the retryable 502 at once and the client's own retry
    decides. Only re-sendable byte bodies retry. The worst-case wait before
    the 502 is this window plus one connect bound (75 + 30 = 105 s with the
    defaults). Accepted range: finite, ``0`` to
    :data:`UPSTREAM_RETRY_WINDOW_MAX_S`; anything else keeps the default.
"""

from __future__ import annotations

import logging
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from vco_lib.env_values import env_float, env_int
from vco_lib.gateway_accounts import accounts_path
from vco_lib.gateway_vendor_keys import vendor_keys_path
from vco_lib.intfile import read_int_line
from vco_lib.paths import claude_user_dir, vct_root_dir

# The filter VOCABULARY lives beside the code that applies it, and this
# module imports it rather than declaring a second copy. The direction
# matters and is not arbitrary: ``catalog`` must stay importable without
# ``vco_lib`` (the wheel ships it without the root distribution, and
# ``tests/test_model_router_packaging.py`` installs exactly that), so the
# dependency can only run this way.
from .catalog import (
    CATALOG_FILTER_ALL,
    CATALOG_FILTER_LATEST,
    CATALOG_FILTERS,
    DEFAULT_CATALOG_FILTER,
    DEFAULT_WINDOW_ROWS,
    WINDOW_ROW_MODES,
    WINDOW_ROWS_BOTH,
    WINDOW_ROWS_ONE_M_ONLY,
)
# No import cycle: ``secrets`` depends only on ``vendors``. The default is
# declared beside the resolver state it bounds, and this module — the one
# that owns every ``VCT_MODEL_GATEWAY_*`` env read — re-exports it so the
# knob's default and its reader cannot drift apart.
from .secrets import DEFAULT_SERVE_STALE_MAX_AGE_S

logger = logging.getLogger(__name__)

#: Picker labels carry each vendor subscription's usage (the default).
PICKER_USAGE_ON = "on"
#: Clean picker labels, and no usage refresh scheduled by ``/v1/models``.
PICKER_USAGE_OFF = "off"
PICKER_USAGE_MODES = (PICKER_USAGE_ON, PICKER_USAGE_OFF)
DEFAULT_PICKER_USAGE = PICKER_USAGE_ON
#: The boolean spellings a shell user types first, mapped to the two modes.
_PICKER_USAGE_ALIASES = {
    "1": PICKER_USAGE_ON, "true": PICKER_USAGE_ON, "yes": PICKER_USAGE_ON,
    "0": PICKER_USAGE_OFF, "false": PICKER_USAGE_OFF, "no": PICKER_USAGE_OFF,
}

#: Documented in CLAUDE.md as the model-router port. The field prototype ran
#: on 8787; the shipped daemon uses the documented port and the collision with
#: a hand-run prototype is resolved by retiring the prototype.
DEFAULT_PORT = 11436

DEFAULT_HOST = "127.0.0.1"

#: What ``/health`` puts in its ``service`` field, and therefore the ONE
#: string that identifies an answering process as this daemon. It lives here
#: rather than beside the handler because two callers need it and they must
#: not be able to drift: the handler that WRITES it
#: (:func:`model_router.server.health_handler`) and the startup probe that
#: READS it (:func:`model_router.__main__._probe_running_gateway`), which
#: decides whether a foreign listener on the gateway's port is this daemon
#: already running or somebody else's service.
SERVICE_NAME = "vct-model-gateway"

#: Live catalogs are re-fetched at most this often.
DEFAULT_CATALOG_TTL_S = 6 * 3600

#: When a live fetch FAILS and the static fallback is serving, retry this much
#: sooner. The prototype cached the fallback for the full 6 h, so a vendor
#: outage of one minute cost six hours of a stale picker.
DEFAULT_STATIC_RETRY_TTL_S = 300

#: Vendor keys are re-resolved at most this often, so a rotation is picked up
#: without restarting and a hub that was down at boot is retried.
DEFAULT_KEY_TTL_S = 300

#: Default seconds of upstream SILENCE tolerated on a relayed response. See
#: :attr:`GatewayConfig.upstream_idle_timeout_s` — this is an idle bound, and
#: there is deliberately no total one.
DEFAULT_UPSTREAM_IDLE_TIMEOUT_S = 1800.0

#: Seconds to wait for reaching an upstream — connection-pool acquisition,
#: DNS RESOLUTION and the TCP connect together. Short and separate from the
#: idle bound: failing to CONNECT is a different condition from a slow
#: answer, and it is the one that should fail fast — a wrong or dead upstream
#: must surface as a 502 the client can retry, not as a half-hour hang. Not a
#: knob: no machine needs a different value, and the one thing that could go
#: wrong (a network that takes 40 s to connect) is better reported than
#: waited on.
#:
#: The 2026-11-04 03:08 incident is why this now has to cover DNS and the
#: pool too, not just the socket connect: the old value was passed as
#: aiohttp's ``sock_connect`` alone, which bounds ONLY the TCP handshake. A
#: DNS resolution that stalled instead of failing (and a connection-pool
#: wait, which aiohttp bounds only through ``connect``) therefore had NO
#: bound at all while ``total`` was deliberately ``None`` — one client retry
#: was accepted, never answered, and held its connection open for hours
#: until VS Code was restarted. ``connect=`` bounds every phase before the
#: socket exists; tests set it per-gateway through
#: :attr:`GatewayConfig.upstream_connect_timeout_s` (still not an env knob —
#: no machine needs a different value).
UPSTREAM_CONNECT_TIMEOUT_S = 30

#: Seconds of body UPLOAD the response-headers bound allows for, on top of
#: the idle bound. The headers of a NON-streaming completion arrive only when
#: the whole answer is ready, and before v0.2.105 the only bound on that wait
#: was ``sock_read`` (the idle bound), which aiohttp starts AFTER the body is
#: written. A headers bound counted from issuing the request therefore has to
#: be the idle bound PLUS the upload time, or it cuts a completion the old
#: code let finish. 600 s uploads a 32 MiB body (the rewrite buffer's
#: ceiling) at about 450 kbit/s.
UPSTREAM_UPLOAD_ALLOWANCE_S = 600.0

#: Default seconds from ISSUING an upstream request to the arrival of its
#: response HEADERS: the idle bound plus the upload allowance (2400 s), see
#: :meth:`GatewayConfig.headers_timeout_s`. What it bounds that nothing else
#: does is a body upload that STALLS (the upstream accepted the connection
#: and stopped reading): aiohttp has no bound on the body write when
#: ``total`` is ``None``. Pool + DNS + connect are bounded by
#: :data:`UPSTREAM_CONNECT_TIMEOUT_S`, and the wait after the upload by
#: ``sock_read`` — the 2026-11-04 hang was the connect-phase gap, closed by
#: ``connect=``. The body AFTER the headers is never bounded by this (a
#: healthy completion may stream for many minutes; the 2026-09-09 incident
#: cut one at 601 s), so it is enforced around the acquisition only, never as
#: a ``total``. Env-tunable (``VCT_MODEL_GATEWAY_UPSTREAM_HEADERS_TIMEOUT_S``)
#: because the chaos suite and tests need sub-second bounds.
DEFAULT_UPSTREAM_HEADERS_TIMEOUT_S = (
    DEFAULT_UPSTREAM_IDLE_TIMEOUT_S + UPSTREAM_UPLOAD_ALLOWANCE_S
)

#: The env var that overrides :meth:`GatewayConfig.headers_timeout_s`.
UPSTREAM_HEADERS_TIMEOUT_ENV = "VCT_MODEL_GATEWAY_UPSTREAM_HEADERS_TIMEOUT_S"

#: Largest accepted headers bound (2 h). Above it — and for ``inf`` / ``nan``
#: — the env value is ignored: an unbounded wait is the incident's symptom
#: and must not be reachable through a typo.
UPSTREAM_HEADERS_TIMEOUT_MAX_S = 7200.0

#: Default seconds the gateway may start another attempt after a PRE-SEND
#: network failure — one where aiohttp provably wrote nothing to the
#: upstream: ``ClientConnectorError`` (DNS failure, connect refused, no
#: route) and ``ConnectionTimeoutError`` (pool + DNS + connect bound). A brief
#: outage is then invisible to the chat, which is the owner's rule ("the
#: gateway must NEVER cause chat failures"; an error the client retries is
#: survivable, a silent hang is not). A failure AFTER the connection exists
#: (server disconnected, reset, a read or headers timeout) is never retried
#: here, because the upstream may already hold — and bill — the request;
#: that is answered with the retryable 502 at once. 75 s: inside the 60–90 s
#: window the owner named. The window gates STARTING an attempt, so the
#: worst-case wait before the 502 is the window plus one connect bound
#: (105 s). ``0`` answers the first failure, which is what the test suite
#: configures so a dead stub upstream fails fast. Env-tunable
#: (``VCT_MODEL_GATEWAY_UPSTREAM_RETRY_WINDOW_S``).
UPSTREAM_RETRY_WINDOW_ENV = "VCT_MODEL_GATEWAY_UPSTREAM_RETRY_WINDOW_S"
DEFAULT_UPSTREAM_RETRY_WINDOW_S = 75.0

#: Largest accepted retry window (10 min); larger, ``inf`` or ``nan`` keeps
#: the default — ``monotonic() + inf`` would retry a dead DNS forever.
UPSTREAM_RETRY_WINDOW_MAX_S = 600.0

#: How much of a request body the gateway will HOLD in memory so it can
#: rewrite ids inside it. **Not a request ceiling**: nothing is refused for
#: being bigger — a body past this bound is forwarded upstream as a stream,
#: unrewritten, and the upstream's own answer is relayed (see the body-size
#: policy in :mod:`model_router.server`).
#:
#: A bound has to exist because the gateway is not a pass-through: it rewrites
#: the model id, and a vendor's tool ids, inside the body, which means holding
#: it. 32 MiB is chosen to sit just ABOVE Anthropic's documented 32 MB Messages
#: API request ceiling — the limit behind the 413 ``request_too_large`` in
#: https://docs.claude.com/en/api/errors, and the number Claude Code quotes
#: back at the user ("Request too large (max 32MB)"). Rounding UP to MiB is the
#: safe direction: every body the first-party upstream can accept is one the
#: gateway rewrites, and only bodies that upstream would refuse anyway reach
#: the streaming path.
#:
#: The 2026-09-09 field defect is why the distinction is spelled out. aiohttp's
#: DEFAULT ``client_max_size`` is 1 MiB, and with the body buffered that
#: default made the gateway answer 413 to every ``POST /v1/messages`` of a
#: conversation past roughly 250K tokens of context — far less with images —
#: while the same conversation worked natively against Anthropic. The client
#: renders any 413 as an accumulated-attachments problem, so the gateway's own
#: refusal read as the user's fault. A buffer bound must therefore never be
#: reachable as a refusal.
#:
#: The same NUMBER as :data:`model_router.tool_ids.SSE_BUFFER_LIMIT_BYTES` and
#: deliberately not shared with it: that one bounds an unframed RESPONSE
#: stream and is ours to re-tune, this one is pinned to a PUBLISHED request
#: limit and moves only when Anthropic's documentation does. Same value today,
#: different reasons to change, so they are two constants rather than one with
#: two meanings.
REWRITE_BUFFER_LIMIT_BYTES = 32 * 1024 * 1024

#: The context guard's default safety margin, in tokens. The guard refuses a
#: vendor-routed request whose ESTIMATED input exceeds ``context_window -
#: margin`` with Anthropic's ``prompt is too long`` envelope, so the client
#: compacts instead of retrying a request the vendor will always refuse (the
#: 2026-10-06 incident: 983,981 tokens against qwen3.8-max's real 983,616
#: ceiling, agent stuck). The margin exists because the guard's estimate is a
#: FLOOR-biased figure (the previous turn's vendor-reported context, else a
#: bytes/4 body estimate), not a token count: 8192 is one small turn of
#: headroom. Env-tunable through :data:`CONTEXT_GUARD_MARGIN_ENV` because the
#: right headroom is a per-workload judgement, not a constant the gateway can
#: measure. Documented in ``docs/CONFIGURATION.md`` (gateway section).
CONTEXT_GUARD_MARGIN_DEFAULT = 8192

#: The env var that overrides :data:`CONTEXT_GUARD_MARGIN_DEFAULT`.
CONTEXT_GUARD_MARGIN_ENV = "VCT_GATEWAY_CONTEXT_GUARD_MARGIN"


def context_guard_margin() -> int:
    """The context guard's margin, in tokens. Never raises.

    An unset, non-numeric or non-positive value answers the default — the
    knob is a tuning surface, and a typo in it must not turn the guard off
    (``0`` would refuse at exactly the ceiling) or into an always-fire trap.
    """
    return env_int(CONTEXT_GUARD_MARGIN_ENV, CONTEXT_GUARD_MARGIN_DEFAULT, minimum=1)

_TOKEN_BASENAME = "model-gateway.token"
_PID_BASENAME = "model-gateway.pid"
_PORT_BASENAME = "model-gateway.port"

#: The daemon's recorded bind host: the effective ``resolve_host()`` it
#: bound, written beside the port file at the same moment and, like it,
#: never deleted. The ONE place the daemon's effective host exists: no boot
#: registration carries ``VCT_MODEL_GATEWAY_HOST``, and a reader that assumes
#: its own environment equals the daemon's probes an address the gateway may
#: not serve (``localhost`` and ``::1`` are valid hosts). Read by the Rust
#: side — ``launcher/src-tauri/vct-launcher-core/src/services/
#: model_gateway_port.rs`` (``HOST_BASENAME``, pinned there by its parity
#: test), the hub's gateway watchdog and the launcher's port check.
_HOST_BASENAME = "model-gateway.host"

#: Record of the port a gateway was last STARTED on. Written on every
#: successful bind and NEVER deleted — unlike the port file, which is the
#: running daemon's own and answers "where is it now?". This one answers
#: "where was it last?", and that is the question a resolver has after the
#: daemon has exited. MUST MATCH ``LAST_PORT_BASENAME`` in
#: ``launcher/src-tauri/src/commands/model_gateway.rs`` and the constant of
#: the same name in ``vco_lib/vscode_settings.py`` — both are declared in the
#: switch lane (v0.2.94) and land at merge, so a tree in which only this
#: declaration exists is an expected intermediate state, not a drift.
LAST_PORT_BASENAME = "model-gateway.last-port"

#: Ports tried, in order, when the resolved port is taken and no port was
#: explicitly requested. MUST MATCH ``FALLBACK_PORT_RANGE`` in
#: ``launcher/src-tauri/src/commands/model_gateway.rs`` (``11460..=11468``);
#: the range is inclusive there and this ``range`` stops one past its end.
#:
#: The 2026-09-08 machine is why it exists: a legacy container owned the
#: documented default, so a login-started daemon died on a bind error every
#: time and the only visible symptom was a gateway that "does not start".
#: Nine ports is enough for any plausible number of local services and small
#: enough to stay a documented, predictable list rather than a scan.
#:
#: It sits at 11460 rather than just above the default because the ports
#: immediately after it are already SPOKEN FOR by this codebase:
#:
#: ===== ==================================================================
#: 11439 legacy RL server (``RL_SERVER_URL``, ``weaviate_mcp/server.py``)
#: 11440 code-embedding service (``vco_lib.code_embed_image.DEFAULT_PORT``)
#: 11442 orchestrator-root RL (``ORCHESTRATOR_ROOT_RL_PORT``, Rust)
#: 11450 global RL (``GLOBAL_RL_PORT``, Rust; the RL module container)
#: ===== ==================================================================
#:
#: A fallback that lands on a reserved port either loses the race to that
#: service or WINS it and takes the service's port away; both reproduce, one
#: layer along, exactly the collision this range exists to escape. 11460-11468
#: is clear of every port literal shipped in this repo and sits below the
#: per-project RL window (11500-11900).
FALLBACK_PORT_RANGE = range(11460, 11469)
_STATE_SUBDIR = "model-gateway"
_EXPORT_BASENAME = "chat_model_context.json"
_USAGE_RESETS_BASENAME = "usage_window_resets.json"
_NOTICE_LEDGER_BASENAME = "account_notices.json"
_LOG_BASENAME = "model-gateway.log"


def token_path() -> Path:
    return vct_root_dir() / _TOKEN_BASENAME


def pid_path() -> Path:
    return vct_root_dir() / _PID_BASENAME


def port_path() -> Path:
    return vct_root_dir() / _PORT_BASENAME


def host_path() -> Path:
    """The daemon's recorded bind host. Beside the port file by design:
    same directory, one more field of the same record."""
    return vct_root_dir() / _HOST_BASENAME


def export_path() -> Path:
    """Where this daemon LOOKS for an exported chat-model context table.

    The schema is documented in :mod:`model_router.context_table`. No writer
    of this file exists in the tree yet; absence is the normal state and the
    shipped seed covers it. This path and that schema are the requirement any
    future writer has to meet.
    """
    custom = (os.environ.get("VCT_MODEL_GATEWAY_CONTEXT_TABLE") or "").strip()
    if custom:
        return Path(custom)
    return vct_root_dir() / _STATE_SUBDIR / _EXPORT_BASENAME


def usage_resets_path() -> Path:
    """Where :mod:`model_router.usage_windows` keeps the last 5h reset time a
    vendor reported (owner-only), so the Kimi 5h ledger estimate survives a
    daemon restart. Removed by the uninstall with the other state files
    (``vco_lib.boot_service.GATEWAY_STATE_FILES``)."""
    return vct_root_dir() / _STATE_SUBDIR / _USAGE_RESETS_BASENAME


def notice_ledger_path() -> Path:
    """Where :class:`model_router.account_notices.NoticeLedger` keeps
    which turns carried an account-fallback notice, and their answers' digests
    (owner-only), so the notice is re-appended after a daemon restart.
    Removed by the uninstall with the other state files
    (``vco_lib.boot_service.GATEWAY_STATE_FILES``)."""
    return vct_root_dir() / _STATE_SUBDIR / _NOTICE_LEDGER_BASENAME


def log_path() -> Path:
    return vct_root_dir() / "logs" / _LOG_BASENAME


def credentials_path() -> Path:
    """The file the Claude CLI writes and refreshes its OAuth token into.

    HARNESS-OWNED: this package only ever READS it, never writes it, and never
    copies its contents anywhere.
    """
    custom = (os.environ.get("VCT_MODEL_GATEWAY_CREDENTIALS") or "").strip()
    if custom:
        return Path(custom)
    return claude_user_dir() / ".credentials.json"


def last_port_path() -> Path:
    """Beside the port file, by design: same directory, different question."""
    return vct_root_dir() / LAST_PORT_BASENAME


def explicit_port() -> Optional[int]:
    """The port the USER asked for, or ``None``.

    ``--port`` writes ``VCT_MODEL_GATEWAY_PORT`` before anything reads it, so
    "explicit" is exactly "that variable holds a usable port". The distinction
    is load-bearing: an explicit port is a pin and is never moved, while a
    RESOLVED one is a best guess and may fall back.
    """
    return env_int("VCT_MODEL_GATEWAY_PORT", None, minimum=1, maximum=65535)


def _read_port_file(path: Path) -> Optional[int]:
    """A port from ``path``, or ``None``. Never raises.

    One home for both files, and the READING itself is one home further out:
    :func:`vco_lib.intfile.read_int_line` is the single "first line of a
    small state file, as an int" reader that the pid, port and lock files all
    go through. Corrupt, empty, out-of-range and missing all answer the same
    way — ``None``, meaning "no evidence here" — because these are read on
    every status poll and a damaged one must fall through to the next source
    rather than blank the answer.
    """
    return read_int_line(path, minimum=1, maximum=65535)


def port_candidates() -> list[int]:
    """Every port there is EVIDENCE a gateway may be on, best first.

    The same chain :func:`resolve_port` walks, kept whole instead of reduced
    to its head, because two callers want different ends of it. A caller that
    must CHOOSE a port wants the best single guess. A caller that must FIND a
    daemon somebody else started wants all of them: the port file and the
    last-port record can name different ports — a start that fell back
    rewrites both, but one that died leaves a stale file beside a record
    naming the port before it — and the daemon is on exactly one.

    Deduplicated, order preserved, so the common case (every source agreeing)
    probes one port rather than four.
    """
    ordered = [
        explicit_port(),
        _read_port_file(port_path()),
        _read_port_file(last_port_path()),
        DEFAULT_PORT,
    ]
    unique: list[int] = []
    for value in ordered:
        if value is not None and value not in unique:
            unique.append(value)
    return unique


def resolve_port() -> int:
    """env -> port file -> last-port record -> :data:`DEFAULT_PORT`.

    The HEAD of :func:`port_candidates`, so the order cannot exist in two
    versions. Each step is EVIDENCE and the default is the answer only when
    there is none. The third step is what keeps a gateway that fell back off
    the documented port findable after it has stopped: the port file belongs
    to a RUNNING daemon, so on its own the chain forgets a stopped one and
    answers with a default that, on the machine this was written for, is
    somebody else's service. MUST MATCH ``resolve_port`` in
    ``launcher/src-tauri/src/commands/model_gateway.rs`` and
    ``vco_lib.vscode_settings.resolve_gateway_ports`` — both of those read
    the last-port record too; they are authored in the switch lane (v0.2.94)
    and land at merge, so a tree in which only this implementation walks the
    full chain is a staging state rather than a divergence.
    """
    return port_candidates()[0]


class CatalogFilterError(ValueError):
    """``VCT_MODEL_GATEWAY_CATALOG`` names a filter that does not exist."""


def resolve_catalog_filter() -> str:
    """Which catalog filter is in force, or an error naming the real ones.

    Unset or empty is the default. Anything else must be a value this module
    implements — a typo REFUSES to start rather than running as ``latest``
    and leaving the user to discover, some hours later, that the setting they
    made never took. That is the same judgement :func:`resolve_host` makes
    and the opposite of :func:`vco_lib.env_values.env_int`'s, deliberately: a bad number has a
    safe value to fall back to, while a bad ENUM has only a wrong one.

    Case and surrounding space are forgiven; ``LATEST`` from a shell script
    is not a typo, it is a shell script.
    """
    raw = (os.environ.get("VCT_MODEL_GATEWAY_CATALOG") or "").strip().lower()
    if not raw:
        return DEFAULT_CATALOG_FILTER
    if raw not in CATALOG_FILTERS:
        raise CatalogFilterError(
            f"VCT_MODEL_GATEWAY_CATALOG={raw!r} is not a catalog filter. Use "
            f"one of: {', '.join(CATALOG_FILTERS)}. "
            f"{CATALOG_FILTER_LATEST!r} (the default) publishes only the "
            f"newest version of each model family; {CATALOG_FILTER_ALL!r} "
            "publishes every version the upstreams return.",
        )
    return raw


class WindowRowsError(ValueError):
    """``VCT_MODEL_GATEWAY_WINDOW_ROWS`` names a mode that does not exist."""


def resolve_window_rows() -> str:
    """Which spellings of a 1M first-party model reach the picker.

    Same judgement as :func:`resolve_catalog_filter`, for the same reason: a
    typo REFUSES to start rather than running as the default and leaving the
    user to discover, some hours later, that the setting they made never
    took. A bad ENUM has no safe value to fall back to.
    """
    raw = (os.environ.get("VCT_MODEL_GATEWAY_WINDOW_ROWS") or "").strip().lower()
    if not raw:
        return DEFAULT_WINDOW_ROWS
    if raw not in WINDOW_ROW_MODES:
        raise WindowRowsError(
            f"VCT_MODEL_GATEWAY_WINDOW_ROWS={raw!r} is not a window-rows "
            f"mode. Use one of: {', '.join(WINDOW_ROW_MODES)}. "
            f"{WINDOW_ROWS_ONE_M_ONLY!r} (the default) publishes only the "
            f"'[1m]' row of a 1M first-party model; {WINDOW_ROWS_BOTH!r} "
            "also publishes its plain row, which the client budgets at the "
            "smaller default window.",
        )
    return raw


def resolve_picker_usage() -> str:
    """Whether picker labels carry subscription usage: ``on`` or ``off``.

    Unset or empty is the default. An unrecognised value WARNs and runs with
    the default instead of refusing to start — the deliberate exception to
    :func:`resolve_catalog_filter`'s rule, because this knob changes label
    text only and the gateway must never cause a chat failure over a label.
    The warning names the valid values, and ``/health`` reports the mode in
    force, so the typo is not silent.
    """
    raw = (os.environ.get("VCT_MODEL_GATEWAY_PICKER_USAGE") or "").strip().lower()
    if not raw:
        return DEFAULT_PICKER_USAGE
    if raw in PICKER_USAGE_MODES:
        return raw
    if raw in _PICKER_USAGE_ALIASES:
        return _PICKER_USAGE_ALIASES[raw]
    logger.warning(
        "model-gateway: VCT_MODEL_GATEWAY_PICKER_USAGE=%r is not a picker-usage "
        "mode; using %r. Use one of: %s (or 1/true/yes, 0/false/no).",
        raw, DEFAULT_PICKER_USAGE, ", ".join(PICKER_USAGE_MODES),
    )
    return DEFAULT_PICKER_USAGE


class HostNotLoopbackError(ValueError):
    """A non-loopback bind address was requested."""


def is_loopback(host: str) -> bool:
    """True when every address ``host`` resolves to is loopback.

    ``ipaddress`` alone is not enough: ``localhost`` is a name. Resolution
    failure is NOT loopback — an unknown name must not be bound.
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    if not infos:
        return False
    import ipaddress

    for info in infos:
        address = info[4][0]
        try:
            if not ipaddress.ip_address(address).is_loopback:
                return False
        except ValueError:
            return False
    return True


def resolve_host() -> str:
    """Bind address, refused unless loopback.

    The host token authorises proxying under the user's Claude login and
    vendor subscription. Binding it to a routable interface would expose both
    to the network, so a non-loopback value is an error at startup rather than
    a footgun that only shows up in someone else's traffic.
    """
    host = (os.environ.get("VCT_MODEL_GATEWAY_HOST") or "").strip() or DEFAULT_HOST
    if not is_loopback(host):
        raise HostNotLoopbackError(
            f"VCT_MODEL_GATEWAY_HOST={host!r} is not a loopback address. The "
            "gateway proxies under your Claude login and vendor subscription "
            "and is authorised by a local file token; it binds loopback only.",
        )
    return host


@dataclass
class GatewayConfig:
    """Everything the app factory needs. Built once, at startup."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token: str = ""
    credentials_file: Path = field(default_factory=credentials_path)
    context_table_file: Path = field(default_factory=export_path)
    #: v0.2.105: the Claude account registry the launcher exports
    #: (``vco_lib.gateway_accounts.accounts_path`` — one home for the path and
    #: the format). Absent is the normal single-account state.
    accounts_file: Path = field(default_factory=accounts_path)
    #: The account-fallback notice ledger (:func:`notice_ledger_path`).
    notice_ledger_file: Path = field(default_factory=notice_ledger_path)
    #: v0.2.111: the per-vendor key-NAME choice the launcher exports
    #: (``vco_lib.gateway_vendor_keys.vendor_keys_path``). Absent = every
    #: vendor uses its declared ``secret_keys``, exactly as before.
    vendor_keys_file: Path = field(default_factory=vendor_keys_path)
    seed_context_table: Path | None = None
    static_catalog_file: Path | None = None
    catalog_ttl_s: int = DEFAULT_CATALOG_TTL_S
    static_retry_ttl_s: int = DEFAULT_STATIC_RETRY_TTL_S
    key_ttl_s: int = DEFAULT_KEY_TTL_S
    #: Bound on serving the last-known-good vendor key through FAILED
    #: resolutions (issue 12). Threaded into ``VendorKeyResolver`` by
    #: ``Gateway.__init__`` — see the ``VCT_MODEL_GATEWAY_KEY_STALE_MAX_S``
    #: paragraph in the module docstring for why the read lives here.
    key_stale_max_age_s: int = DEFAULT_SERVE_STALE_MAX_AGE_S
    secret_project: str | None = None
    #: Seconds of SILENCE from the upstream before the relay gives up — an
    #: IDLE timeout, never a total one. The distinction is the 2026-09-09
    #: 04:18 incident: a ``total`` of 600 s cut a stream that was still
    #: delivering, at 601 s, and the client saw the gateway end a working
    #: answer that native would have finished. A total budget cannot be
    #: correct here — a long completion legitimately runs for as long as it
    #: runs — so the only sound question is "has the upstream gone quiet?".
    #:
    #: 1800 s is deliberately above the client's own idle clamp, so when both
    #: are waiting the CLIENT is the one that gives up first and reports it in
    #: its own words. It is never a first-byte limit in practice either: the
    #: client's own first-byte window for a 30 MB body is ~599 s.
    #:
    #: Float, not int: the chaos suite drives sub-second idleness, and a knob
    #: that cannot express 0.2 s cannot be tested without sleeping for
    #: minutes.
    upstream_idle_timeout_s: float = DEFAULT_UPSTREAM_IDLE_TIMEOUT_S
    #: Seconds from issuing an upstream request to its response HEADERS, or
    #: ``None`` (the default) for the idle bound plus the upload allowance —
    #: read it through :meth:`headers_timeout_s`, never directly. ``None``
    #: keeps the bound tied to :attr:`upstream_idle_timeout_s`, so a
    #: non-streaming completion is never cut before the idle bound would have
    #: cut it. Read by :func:`model_router.server._acquire_upstream`.
    upstream_headers_timeout_s: Optional[float] = None
    #: Seconds during which a PRE-SEND failure may be retried before the
    #: retryable 502 is answered (see
    #: :data:`DEFAULT_UPSTREAM_RETRY_WINDOW_S`). ``0`` fails fast on the
    #: first attempt — what the test suite configures against dead stub
    #: upstreams. Read by :func:`model_router.server._acquire_upstream`.
    upstream_retry_window_s: float = DEFAULT_UPSTREAM_RETRY_WINDOW_S
    #: The connect bound — pool + DNS + TCP, enforced as aiohttp's
    #: ``connect`` (see :data:`UPSTREAM_CONNECT_TIMEOUT_S`). NOT an env knob;
    #: a dataclass field only so the chaos suite and tests can set
    #: sub-second bounds. Read by :func:`model_router.server._acquire_upstream`.
    upstream_connect_timeout_s: float = UPSTREAM_CONNECT_TIMEOUT_S
    #: Seconds to wait for a catalog fetch. Short: ``/v1/models`` is the
    #: picker's blocking call, and a stalled vendor must fall back to the
    #: static catalog rather than hang the picker open.
    catalog_timeout_s: int = 10
    #: How much of a request body is held for the id rewrite, in bytes. Read
    #: by :func:`model_router.server.messages_handler`; a body past it is
    #: streamed upstream unrewritten rather than refused. See
    #: :data:`REWRITE_BUFFER_LIMIT_BYTES`.
    rewrite_buffer_bytes: int = REWRITE_BUFFER_LIMIT_BYTES
    #: Which versions of a model family reach the picker. Read by
    #: :func:`model_router.server.models_handler` and handed to
    #: ``CatalogService.union``; reported in ``/health`` so the answer to "why
    #: is my picker short?" does not require knowing the knob exists.
    catalog_filter: str = DEFAULT_CATALOG_FILTER
    #: Which spellings of a 1M first-party model reach the picker. Handed to
    #: ``CatalogService.union`` alongside :attr:`catalog_filter`; reported in
    #: ``/health`` for the same reason — "why is there only one Opus row?"
    #: should be answerable without knowing the knob exists.
    window_rows: str = DEFAULT_WINDOW_ROWS
    #: Whether vendor picker labels carry subscription usage. Read by
    #: :func:`model_router.server.models_handler`; reported in ``/health``.
    picker_usage: str = DEFAULT_PICKER_USAGE

    def headers_timeout_s(self) -> float:
        """The response-headers bound in force: the explicit value, else the
        idle bound plus :data:`UPSTREAM_UPLOAD_ALLOWANCE_S`.

        Derived rather than a fixed constant so the DEFAULT bound is never
        shorter than the idle bound it backs up — a non-streaming completion
        waits for its headers as long as the whole answer takes, and before
        v0.2.105 only the idle bound (counted from the end of the upload)
        limited that wait. An explicit value is used as given (it may be
        shorter), and an upload longer than
        :data:`UPSTREAM_UPLOAD_ALLOWANCE_S` eats into the default's margin.
        """
        if self.upstream_headers_timeout_s is not None:
            return self.upstream_headers_timeout_s
        return self.upstream_idle_timeout_s + UPSTREAM_UPLOAD_ALLOWANCE_S

    @classmethod
    def from_env(cls, *, token: str = "") -> "GatewayConfig":
        return cls(
            host=resolve_host(),
            port=resolve_port(),
            token=token,
            credentials_file=credentials_path(),
            context_table_file=export_path(),
            accounts_file=accounts_path(),
            notice_ledger_file=notice_ledger_path(),
            vendor_keys_file=vendor_keys_path(),
            # Positive ints; 0, negatives and garbage keep the default.
            catalog_ttl_s=env_int(
                "VCT_MODEL_GATEWAY_CATALOG_TTL", DEFAULT_CATALOG_TTL_S, minimum=1,
            ),
            static_retry_ttl_s=env_int(
                "VCT_MODEL_GATEWAY_STATIC_RETRY_TTL", DEFAULT_STATIC_RETRY_TTL_S, minimum=1,
            ),
            key_ttl_s=env_int("VCT_MODEL_GATEWAY_KEY_TTL", DEFAULT_KEY_TTL_S, minimum=1),
            key_stale_max_age_s=env_int(
                "VCT_MODEL_GATEWAY_KEY_STALE_MAX_S", DEFAULT_SERVE_STALE_MAX_AGE_S, minimum=1,
            ),
            # Floats on purpose (sub-second bounds for the chaos suite);
            # unset/blank/garbage/non-finite/too large keeps the default
            # (``None``: the idle bound plus the upload allowance), and a bad
            # headers bound must never disable itself by falling through to
            # 0 or become unbounded through ``inf``.
            upstream_headers_timeout_s=env_float(
                UPSTREAM_HEADERS_TIMEOUT_ENV,
                None,
                above=0,
                maximum=UPSTREAM_HEADERS_TIMEOUT_MAX_S,
                finite=True,
            ),
            # minimum=0: 0 is the legitimate "answer the first failure"
            # setting, not a typo. finite + maximum: ``inf`` would retry a
            # dead DNS forever — the incident's own symptom.
            upstream_retry_window_s=env_float(
                UPSTREAM_RETRY_WINDOW_ENV,
                DEFAULT_UPSTREAM_RETRY_WINDOW_S,
                minimum=0,
                maximum=UPSTREAM_RETRY_WINDOW_MAX_S,
                finite=True,
            ),
            rewrite_buffer_bytes=env_int(
                "VCT_MODEL_GATEWAY_REWRITE_BUFFER_BYTES",
                REWRITE_BUFFER_LIMIT_BYTES,
                minimum=1,
            ),
            secret_project=(
                (os.environ.get("VCT_MODEL_GATEWAY_SECRET_PROJECT") or "").strip()
                or None
            ),
            catalog_filter=resolve_catalog_filter(),
            window_rows=resolve_window_rows(),
            picker_usage=resolve_picker_usage(),
        )


__all__ = [
    "CATALOG_FILTERS",
    "CATALOG_FILTER_ALL",
    "CATALOG_FILTER_LATEST",
    "DEFAULT_CATALOG_FILTER",
    "CatalogFilterError",
    "resolve_catalog_filter",
    "DEFAULT_WINDOW_ROWS",
    "WINDOW_ROW_MODES",
    "WINDOW_ROWS_BOTH",
    "WINDOW_ROWS_ONE_M_ONLY",
    "WindowRowsError",
    "resolve_window_rows",
    "DEFAULT_PICKER_USAGE",
    "PICKER_USAGE_MODES",
    "PICKER_USAGE_OFF",
    "PICKER_USAGE_ON",
    "resolve_picker_usage",
    "DEFAULT_CATALOG_TTL_S",
    "DEFAULT_HOST",
    "DEFAULT_KEY_TTL_S",
    "DEFAULT_PORT",
    "DEFAULT_SERVE_STALE_MAX_AGE_S",
    "DEFAULT_STATIC_RETRY_TTL_S",
    "FALLBACK_PORT_RANGE",
    "DEFAULT_UPSTREAM_IDLE_TIMEOUT_S",
    "DEFAULT_UPSTREAM_HEADERS_TIMEOUT_S",
    "UPSTREAM_HEADERS_TIMEOUT_ENV",
    "UPSTREAM_HEADERS_TIMEOUT_MAX_S",
    "UPSTREAM_UPLOAD_ALLOWANCE_S",
    "DEFAULT_UPSTREAM_RETRY_WINDOW_S",
    "UPSTREAM_RETRY_WINDOW_ENV",
    "UPSTREAM_RETRY_WINDOW_MAX_S",
    "REWRITE_BUFFER_LIMIT_BYTES",
    "CONTEXT_GUARD_MARGIN_DEFAULT",
    "CONTEXT_GUARD_MARGIN_ENV",
    "UPSTREAM_CONNECT_TIMEOUT_S",
    "SERVICE_NAME",
    "LAST_PORT_BASENAME",
    "GatewayConfig",
    "HostNotLoopbackError",
    "accounts_path",
    "vendor_keys_path",
    "context_guard_margin",
    "credentials_path",
    "explicit_port",
    "export_path",
    "is_loopback",
    "host_path",
    "last_port_path",
    "log_path",
    "pid_path",
    "port_candidates",
    "port_path",
    "resolve_host",
    "resolve_port",
    "token_path",
]
