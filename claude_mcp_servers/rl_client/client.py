# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Async HTTP client for the vct-rl-reranker container
(``claude_mcp_servers/rl_reranker``, built locally from this repository).

The client is designed to be **always-safe to construct** even when
the container isn't installed or running. Behaviour without it:

  * ``RL_SERVER_URL`` / ``RL_SERVER_PORT`` env unset → "disabled mode":
    ``cache_nodes`` returns the input nodes truncated to ``top_k``;
    ``rl_update`` is a no-op; ``health`` returns
    ``HealthResponse(ok=False, model='disabled')``.
  * Env set but connection refused / 5xx → per-call fallback to
    "no rerank" (same as disabled mode) but the instance is NOT
    permanently disabled; subsequent calls retry.

Without the container, search gets plain Weaviate cosine ordering;
nothing crashes when the container is down.

Constructor takes ``text_dim`` (for query_emb sanity-checking) and
``active_embedding`` (forwarded on every request so the server can
log/tag the embedding source).
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, List, Optional

from vco_lib.rl_training_targets import LITERAL_RULE

try:
    import httpx
except ImportError:  # pragma: no cover (httpx is a hard dep)
    httpx = None  # type: ignore[assignment]

from .rerank_wire import (  # sanitize_project_id: re-exported (one home)
    RERANK_PROTOCOL_VERSION,
    encode_rerank_features,
    sanitize_project_id,
)
from .schemas import (
    HealthResponse,
    RLUpdateResponse,
)

logger = logging.getLogger(__name__)

# Default request timeout — tight, to never block Claude's response.
# Matches the existing ``aiohttp.ClientTimeout(total=3.0)`` in
# weaviate_mcp/server.py::_rl_cache_and_rerank.
_DEFAULT_TIMEOUT = 3.0
_DEFAULT_HEALTH_TIMEOUT = 1.0


# ─── v0.2.73 RL-10: container protocol version negotiation ────────────
#
# The MCP RL client and the bundled vct-rl-reranker container speak an HTTP
# wire contract (schemas.py). Historically the ONLY compatibility signal
# was ``ConfigDict(extra="allow")`` on both sides — a newer client's extra
# fields are silently ignored by an older container and vice-versa. That
# tolerance quietly hides genuine breakage: if the container's rerank
# response shape changes incompatibly, or the container assumes a
# different embedding space than the client feeds it (RL-2b: code
# citations are CodeSage 2048-dim while the container may assume qwen3
# 1024-dim), the client keeps POSTing and silently gets cosine order back
# with no signal to the user.
#
# ``PROTOCOL_VERSION`` is the wire-contract version THIS client implements.
# ``negotiate()`` probes ``/health`` and classifies the pairing:
#   * compatible          — container advertises a protocol the client
#                           supports (>= MIN_SERVER_PROTOCOL, <= our own).
#   * degraded_old_server — container is older than we require, OR omitted
#                           the field entirely (pre-RL-10). Since v0.2.106
#                           it is NOT called: such a container cannot score
#                           (see MIN_SERVER_PROTOCOL).
#   * incompatible_new_server — container advertises a protocol NEWER than
#                           this client understands. Refuse rerank, use
#                           cosine, surface loudly (upgrade the client).
#   * embedding_space_mismatch — container's advertised embedding space
#                           does not match the client's active space
#                           (RL-2b). Refuse rerank for that space rather
#                           than train/query the wrong network.
#   * not_trained         — (v0.2.106) the container's model is not a
#                           released, trained checkpoint; refuse rerank (its
#                           scores would be noise) without counting a fault.
#                           Not used for a container that advertises
#                           ``per_project_gate`` (v0.2.106, per-project online
#                           learning): it is ``compatible`` and hands a
#                           project its search order until that project's own
#                           model passes its own check.
# Bump PROTOCOL_VERSION when the request/response SHAPE changes in a way
# an older peer cannot tolerate. Additive optional fields do NOT need a
# bump (extra=allow handles them). v2 (v0.2.106): /cache_nodes carries the
# serve-time feature block (``rerank_wire``) and answers with ``order``.
PROTOCOL_VERSION = RERANK_PROTOCOL_VERSION
# The oldest container protocol this client will rerank with. A v1 (or
# non-advertising, pre-RL-10) container embedded the query through a
# function no caller ever wired, so it could not score: it is reported as
# ``degraded_old_server`` and NOT called.
MIN_SERVER_PROTOCOL = 2

# v0.2.106: after a "search order" answer (the project's model is not served)
# the client keeps the search order for this long without calling again. The
# serving state changes only after an online round (every few dozen citation
# events), so a minute of staleness costs nothing and spares sending every
# search's vectors to a container that will hand the order back.
NOT_SERVED_RECHECK_S = 60.0


@dataclass(frozen=True)
class NegotiationResult:
    """Outcome of a container version handshake (RL-10). Pure data.

    ``compatible`` is the single boolean the pipeline gates on. ``status``
    is a stable machine tag (compatible / degraded_old_server /
    incompatible_new_server / embedding_space_mismatch / not_trained /
    unreachable / disabled) for rl-doctor + logs. Only ``compatible``
    reranks. ``detail`` is a human-readable line
    (never carries user data). ``server_protocol`` / ``server_embedding_*``
    echo what the container advertised (None when it did not / unreachable).
    """

    compatible: bool
    status: str
    detail: str
    server_protocol: Optional[int] = None
    server_embedding_dim: Optional[int] = None
    server_embedding_space: Optional[str] = None
    # v0.2.106: what the container said about its model (None = not said /
    # not reached) — whether it is trained, the loaded weights version, and
    # whether its profile masks the linked slots.
    trained: Optional[bool] = None
    weights_version: Optional[str] = None
    linked_slots_masked: Optional[bool] = None
    # v0.2.106: the container gates each project's model on that project's
    # own prequential record (None = not said).
    per_project_gate: Optional[bool] = None


# ─── per-project routing header sanitization ─────────────────────────
# The rule (and its history) lives with the wire format both sides share:
# ``rerank_wire.sanitize_project_id``. The client drops an unsafe id (no
# header is sent: the container serves the base model); the container
# refuses a request that carries one anyway (400).


def _deprecation_warning() -> Optional[str]:
    """Build a one-line deprecation banner for inclusion in rerank-adjacent
    responses (v0.2.31 module-deprecation surface, Layer 2 — Claude-visible).

    Reads the four ``VCT_RL_MODULE_*`` env vars the launcher writes into
    ``.claude/settings.json env`` via
    ``commands::module_deprecation::apply_deprecation_state_impl`` (driven by the deprecation poller). The four
    keys (set together; stripped together) are:

      * ``VCT_RL_MODULE_DEPRECATED=1`` (or absent)
      * ``VCT_RL_MODULE_DEPRECATION_MESSAGE=...`` (human-readable line)
      * ``VCT_RL_MODULE_DEPRECATION_DATE=YYYY-MM-DD`` (optional ISO date)
      * ``VCT_RL_MODULE_DEPRECATION_URL=https://...``  (optional URL)

    Returns:
        ``None`` when ``VCT_RL_MODULE_DEPRECATED`` is unset or not ``"1"``.
        Otherwise a single-line banner string ready to prepend to the
        retrieval response. The MCP server's hybrid_search formatter adds
        the actual separator before the JSON body.

    Throttling: NONE. Claude's context is per-turn, so the warning must
    appear on EVERY rerank-related response while deprecation is active.
    Suppressing repeats inside one process would silently drop the
    warning on every subsequent turn of the same Claude session.
    """
    if os.getenv("VCT_RL_MODULE_DEPRECATED") != "1":
        return None
    msg = os.getenv(
        "VCT_RL_MODULE_DEPRECATION_MESSAGE",
        "RL Reranker module is deprecated.",
    )
    date = os.getenv("VCT_RL_MODULE_DEPRECATION_DATE", "")
    url = os.getenv("VCT_RL_MODULE_DEPRECATION_URL", "")
    parts = [f"[DEPRECATION WARNING] {msg}"]
    if date:
        parts.append(f"EOL: {date}.")
    if url:
        parts.append(f"Migration guide: {url}")
    return " ".join(parts)


class RLClientError(Exception):
    """Base class for RL client errors."""


class RLClientUnreachableError(RLClientError):
    """Raised when the RL server cannot be reached.

    Distinct from generic ``RLClientError`` so callers that want to
    alert on persistent unavailability (vs a one-off 5xx) can branch.
    """


def _slim_node(node: Any) -> dict:
    """What ``/cache_nodes`` needs of a candidate besides its vectors (those
    travel in the ``features`` block): its title and type, as strings."""
    if not isinstance(node, dict):
        return {"title": "", "node_type": ""}
    return {
        "title": str(node.get("title") or ""),
        "node_type": str(node.get("node_type") or ""),
    }


def _resolve_base_url() -> Optional[str]:
    """Resolve the RL server base URL from env vars.

    Reads ``RL_SERVER_URL`` first (canonical), then composes from
    ``RL_SERVER_PORT`` if only that's set (launcher writes both per
    the ``allocate_rl_port`` flow). Returns None for "disabled mode".
    """
    return resolve_wired_base_url(None)


def resolve_wired_base_url(
    hub_rl_server_port: Optional[int] = None,
) -> Optional[str]:
    """The ONE base-URL resolver every ``RLClient`` wiring path shares
    (v0.2.106): the MCP's ``_get_rl_client`` and ``rl_doctor`` both call
    this, so the doctor can never say "not wired" when the MCP would find
    the container. Precedence (V52-AA):

      1. ``RL_SERVER_URL`` env (canonical override; full URL incl. host)
      2. ``RL_SERVER_PORT`` env (composed against 127.0.0.1)
      3. hub-resolved ``rl_server_port`` from the project config (the
         supervisor-allocated container port; env is deliberately not
         propagated to MCP subprocesses on the default install)
      4. ``None`` → "disabled mode"
    """
    return resolve_wired_base_url_with_source(hub_rl_server_port)[0]


def resolve_wired_base_url_with_source(
    hub_rl_server_port: Optional[int] = None,
) -> "tuple[Optional[str], Optional[str]]":
    """:func:`resolve_wired_base_url` plus WHICH rung chose the URL
    (``"env RL_SERVER_URL"`` / ``"env RL_SERVER_PORT"`` /
    ``"hub rl_server_port"`` / ``None``) — what ``rl_doctor`` names when
    nothing answers at that URL (v0.2.111)."""
    url, source, _raw = env_pin(os.environ)
    if url:
        return url, source
    if hub_rl_server_port:
        return hub_base_url(hub_rl_server_port), HUB_PORT_SOURCE
    return None, None


#: The env keys that PIN the RL server (they outrank the hub's answer), in
#: precedence order. The ONE list: the resolver below, the MCP wiring and the
#: doctor's stale-pin scan (``vco_lib.rl_legacy``) all read it.
RL_PIN_ENV_KEYS = ("RL_SERVER_URL", "RL_SERVER_PORT")

#: The ``source`` tag of the hub rung.
HUB_PORT_SOURCE = "hub rl_server_port"


def hub_base_url(hub_rl_server_port: int) -> str:
    """The URL of the hub-resolved RL container port."""
    return f"http://127.0.0.1:{int(hub_rl_server_port)}"


def env_pin(env: "Any") -> "tuple[Optional[str], Optional[str], Optional[str]]":
    """The RL server a mapping of env vars PINS: ``(base_url, source, raw)``.

    ``source`` is ``"env RL_SERVER_URL"`` / ``"env RL_SERVER_PORT"``; ``raw``
    the value as written. ``(None, None, None)`` when neither key is set. Used
    on ``os.environ`` by the resolver and on a project's settings ``env`` block
    by ``vco_lib.rl_legacy`` (so the doctor names exactly the pin the MCP
    would follow).
    """
    url = str(env.get("RL_SERVER_URL", "") or "").strip()
    if url:
        return url.rstrip("/"), "env RL_SERVER_URL", url
    port = str(env.get("RL_SERVER_PORT", "") or "").strip()
    if port:
        return f"http://127.0.0.1:{port}", "env RL_SERVER_PORT", port
    return None, None, None


def health_speaks_protocol(payload: "Any") -> bool:
    """Does a ``/health`` JSON body come from a server this client can rerank
    with (it advertises ``protocol_version`` >= :data:`MIN_SERVER_PROTOCOL`)?

    The pre-container per-project RL servers answer ``{"ok": true, "model":
    ...}`` with no protocol at all — False. The doctor's stale-pin scan applies
    this same rule to a pinned URL."""
    if not isinstance(payload, dict) or payload.get("ok") is False:
        return False
    proto = payload.get("protocol_version")
    return isinstance(proto, int) and not isinstance(proto, bool) and proto >= MIN_SERVER_PROTOCOL


@dataclass(frozen=True)
class WiredEndpoint:
    """Where an ``RLClient`` should talk (v0.2.111): the resolved ``url`` and
    its ``source``, plus ``fallback_url`` — the hub-resolved container — when
    an env PIN chose ``url``. A pin that does not answer, or answers without
    the protocol this client needs (a legacy per-project server), is treated
    as a misconfiguration and the client moves to ``fallback_url``."""

    url: Optional[str]
    source: Optional[str]
    fallback_url: Optional[str] = None
    pin_raw: Optional[str] = None


def resolve_wired_endpoint(hub_rl_server_port: Optional[int] = None) -> WiredEndpoint:
    """:func:`resolve_wired_base_url_with_source` plus the hub fallback for an
    env pin. The MCP's ``_get_rl_client`` and ``rl_doctor`` both build their
    client from this, so they follow the same pin and the same fallback."""
    url, source = resolve_wired_base_url_with_source(hub_rl_server_port)
    if not url or source == HUB_PORT_SOURCE or not hub_rl_server_port:
        return WiredEndpoint(url=url, source=source)
    hub_url = hub_base_url(hub_rl_server_port)
    _url, _source, raw = env_pin(os.environ)
    if hub_url == url:
        return WiredEndpoint(url=url, source=source, pin_raw=raw)
    return WiredEndpoint(url=url, source=source, fallback_url=hub_url, pin_raw=raw)


# Pins already warned about in this process (one warning per pin).
_WARNED_PINS: "set[str]" = set()

#: Negotiation verdicts that make an env pin a misconfiguration: nothing
#: answers there, or what answers cannot score (pre-protocol-2 server).
_PIN_REJECT_STATUSES = ("unreachable", "degraded_old_server")


class RLClient:
    """Async HTTP client for ``vct-rl-reranker``.

    Instance is **lightweight to construct**; the underlying
    ``httpx.AsyncClient`` is created lazily on first use and torn
    down via ``aclose()`` (or use as an async context manager).

    Attributes:
        base_url: Resolved server URL, or None when in disabled mode.
        text_dim: Configured text-embedding dim (for query_emb checks).
        active_embedding: Tag (qwen3 / arctic / openai / codesage)
            forwarded on every request so the server can keep its
            per-source log tagging in sync.
    """

    def __init__(
        self,
        *,
        text_dim: int = 1024,
        active_embedding: str = "qwen3",
        base_url: Optional[str] = None,
        timeout: float = _DEFAULT_TIMEOUT,
        client: Optional[Any] = None,  # httpx.AsyncClient or test mock
        project_id: Optional[str] = None,
        fallback_base_url: Optional[str] = None,
        pin_source: Optional[str] = None,
        pin_raw: Optional[str] = None,
    ) -> None:
        # Allow explicit override of base_url (tests + advanced callers);
        # otherwise derive from env (None → disabled mode).
        self.base_url: Optional[str] = (
            base_url.rstrip("/") if base_url else _resolve_base_url()
        )
        # v0.2.111: when an env PIN (RL_SERVER_URL / RL_SERVER_PORT) chose
        # ``base_url`` and the hub resolves the RL container elsewhere, this is
        # the container's URL. ``negotiate`` moves to it when the pin does not
        # answer or answers without the protocol this client needs (a legacy
        # per-project server) and records ``pin_ignored`` (the pinned URL)
        # plus one warning naming the pin. A pin to a valid server is kept.
        self._fallback_base_url: Optional[str] = (
            fallback_base_url.rstrip("/") if fallback_base_url else None
        )
        self._pin_source: Optional[str] = pin_source
        self._pin_raw: Optional[str] = pin_raw
        self.pin_ignored: Optional[str] = None
        self.pin_ignored_reason: Optional[str] = None
        self.text_dim = int(text_dim)
        self.active_embedding = str(active_embedding or "qwen3")
        self._timeout = float(timeout)
        # Injected client (test mocks); real client lazily constructed.
        self._client = client
        self._owns_client = client is None

        # v0.2.73 RL-3: per-call rerank outcome surface. ``last_call_ok`` is
        # True only when the LAST cache_nodes call genuinely got a reranked
        # list back from the container; ``last_error`` carries the failure
        # tag otherwise ("disabled" / unreachable / HTTP 4xx text). The
        # pipeline reads these to (a) report ``rl_used`` accurately and (b)
        # surface + count fallbacks — a user silently degraded to
        # cosine by a container 4xx (e.g. the env-pin 409) now gets a signal.
        self.last_call_ok: bool = False
        self.last_error: Optional[str] = None
        # Model score per node of the last successful rerank (None = the
        # node carried no vector and kept its search position).
        self.last_scores: List[Optional[float]] = []
        # v0.2.106: False when the last call got the project's SEARCH ORDER
        # back because its model is not served (it has not passed its own
        # check) — a healthy answer, not a fault; the reason is in
        # ``last_not_served_reason``. While ``_not_served_until`` (monotonic
        # seconds) is in the future, cache_nodes answers that from memory
        # without sending the vectors again: the serving state only changes
        # after an online round.
        self.last_served: bool = True
        self.last_not_served_reason: Optional[str] = None
        self._not_served_until: float = 0.0
        self._warned_4xx: bool = False

        # v0.2.49: per-project routing header. Stored as the sanitized
        # value (or None if input was unsafe). The header is only sent
        # when this is non-None; container falls back to base model when
        # absent, which is the safe behaviour for malformed input.
        #
        # See sanitize_project_id() for the accepted character set.
        self._project_id: Optional[str] = sanitize_project_id(project_id)
        if project_id and self._project_id is None:
            logger.warning(
                "RLClient: rejected unsafe project_id %r; "
                "X-VCT-Project-ID header will NOT be sent (container "
                "will fall back to base model)",
                project_id,
            )

        if self.base_url is None:
            logger.debug(
                "RLClient: disabled mode (no RL_SERVER_URL/RL_SERVER_PORT). "
                "cache_nodes will return inputs unchanged; rl_update is a no-op."
            )

    # ---- lifecycle ----------------------------------------------------

    async def __aenter__(self) -> "RLClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying httpx client if we own it."""
        if self._client is not None and self._owns_client:
            try:
                await self._client.aclose()
            except Exception:  # pragma: no cover (defensive)
                pass
        self._client = None

    def __repr__(self) -> str:
        if self.base_url is None:
            return (
                f"RLClient(disabled, text_dim={self.text_dim}, "
                f"active_embedding={self.active_embedding!r})"
            )
        return (
            f"RLClient(base_url={self.base_url!r}, text_dim={self.text_dim}, "
            f"active_embedding={self.active_embedding!r})"
        )

    @property
    def project_id(self) -> Optional[str]:
        """The project every request is routed to (``None`` = none sent)."""
        return self._project_id

    @property
    def enabled(self) -> bool:
        """Whether the client is wired to a real server (not disabled mode)."""
        return self.base_url is not None

    # ---- public API ---------------------------------------------------

    async def cache_nodes(
        self,
        query: str,
        nodes: List[Any],
        top_k: int,
        *,
        task_id: str,
        query_emb: Optional[List[float]] = None,
        session_id: str = "",
        include_linked: bool = True,
    ) -> List[Any]:
        """Rerank ``nodes`` with the container's model and return the top-k.

        The container scores from the vectors the candidates already carry
        (the ones the retrieval event logs): ``query_emb`` plus each node's
        ``emb`` / ``linked_embs`` / ``linked_type_names`` / ``node_type``,
        sent as float16 (``rerank_wire.encode_rerank_features``). The nodes
        themselves travel slim (``title`` + ``node_type``); the returned list
        holds the caller's own dicts, in the container's order.

        Behavior (``last_call_ok`` / ``last_error`` describe the outcome):
            * Disabled mode -> ``nodes[:top_k]``, no HTTP call.
            * Nothing scorable (no ``text_dim``-long query vector, or no node
              with a vector) -> ``nodes[:top_k]``, no HTTP call.
            * 200 with a valid ``order`` -> the reranked top-k
              (``last_scores`` holds the model score per returned node,
              None = not scored).
            * Connection refused / timeout / 5xx / 4xx / malformed answer ->
              ``nodes[:top_k]``. Never raises, so the KG search keeps working.

        Args:
            query: Search query text (forwarded for the container's logs).
            nodes: The candidates, in search order.
            top_k: How many to return after reranking.
            task_id: Identifier linking this retrieval to a later
                ``rl_update``. Required.
            query_emb: The search's query vector (the active search vector,
                the same one the retrieval event logs).
            session_id: Claude Code session id, forwarded for grouping.
            include_linked: False leaves the linked vectors out (the
                container reported that its profile masks them).
        """
        # v0.2.73 RL-3: reset the per-call outcome surface up front so a
        # caller reading it after this call sees THIS call's result.
        self.last_call_ok = False
        self.last_error = None
        self.last_scores = []
        self.last_served = True

        if not self.enabled:
            self.last_error = "disabled"
            return list(nodes[:top_k])

        if time.monotonic() < self._not_served_until:
            # The project's model was not served a moment ago; keep the
            # search order without another round trip.
            self.last_call_ok = True
            self.last_served = False
            return list(nodes[:top_k])

        features = encode_rerank_features(
            query_emb, nodes, dim=self.text_dim, include_linked=include_linked,
        )
        if features is None:
            self.last_error = (
                "nothing to score: no query vector of the configured dimension "
                "or no candidate carries a vector"
            )
            return list(nodes[:top_k])

        payload = {
            "task_id": task_id,
            "query": query,
            "nodes": [_slim_node(n) for n in nodes],
            "limit": int(top_k),
            "features": features,
            "embedding_source": self.active_embedding,
            "active_embedding": self.active_embedding,
            "session_id": str(session_id or ""),
        }

        try:
            data = await self._post_json("/cache_nodes", payload, timeout=self._timeout)
        except RLClientUnreachableError as exc:
            # Routine transient class (container starting / stopped / 5xx /
            # timeout) — keep at debug; the pipeline counts the fallback and
            # warns once per session.
            self.last_error = str(exc)
            logger.debug("RLClient.cache_nodes: unreachable (%s); falling back to no-rerank", exc)
            return list(nodes[:top_k])
        except RLClientError as exc:
            # v0.2.73 RL-3: a 4xx is NOT transient — it means the container
            # actively refused (env-pin 409, contract mismatch, bad request)
            # and every subsequent call will refuse too. Surface loudly once
            # per client instance, then degrade to debug.
            self.last_error = str(exc)
            if not self._warned_4xx:
                self._warned_4xx = True
                logger.warning(
                    "RLClient.cache_nodes: container REFUSED the rerank "
                    "request (%s). RL reranking is falling back to search "
                    "order and will keep doing so until the container/config "
                    "mismatch is resolved.", exc,
                )
            else:
                logger.debug("RLClient.cache_nodes: error (%s); falling back to no-rerank", exc)
            return list(nodes[:top_k])

        if data.get("scored") is False and data.get("serving") == "search_order":
            # v0.2.106 per-project gate: the project's model has not passed
            # its own check (or no longer does) — the search order
            # stands. A healthy answer, not a fallback.
            self.last_call_ok = True
            self.last_served = False
            reason = data.get("reason")
            self.last_not_served_reason = str(reason) if reason else None
            self._not_served_until = time.monotonic() + NOT_SERVED_RECHECK_S
            return list(nodes[:top_k])

        order = data.get("order")
        if (
            data.get("scored") is not True
            or not isinstance(order, list)
            or not all(isinstance(o, int) and not isinstance(o, bool) for o in order)
            or sorted(order) != list(range(len(nodes)))
        ):
            self.last_error = "malformed rerank answer (no valid order)"
            logger.debug("RLClient.cache_nodes: malformed answer (%r); falling back", order)
            return list(nodes[:top_k])
        scores = data.get("scores")
        if not isinstance(scores, list) or len(scores) != len(nodes):
            scores = [None] * len(nodes)

        self.last_call_ok = True
        self.last_not_served_reason = None
        ranked_idx = order[: max(0, int(top_k))]
        self.last_scores = [
            float(scores[i]) if isinstance(scores[i], (int, float)) else None
            for i in ranked_idx
        ]
        return [nodes[i] for i in ranked_idx]

    async def rl_update(
        self,
        task_ids: List[str],
        agent_output: str,
        *,
        task_type: Optional[str] = None,
    ) -> RLUpdateResponse:
        """Submit Claude's agent output for citation detection + online training.

        Disabled mode / unreachable / 5xx → returns
        ``RLUpdateResponse(ok=False)`` without raising. The caller
        treats this as fire-and-forget.

        Args:
            task_ids: One or more retrieval task_ids that share this
                agent output (e.g. multiple KG calls in one turn).
            agent_output: Claude's response text after the KG search.
            task_type: Optional category tag (logged server-side).
        """
        if not self.enabled:
            return RLUpdateResponse(ok=False, skipped="disabled")

        if not task_ids or not agent_output:
            return RLUpdateResponse(ok=True, skipped="no task_ids or agent_output")

        payload = {
            "task_ids": list(task_ids),
            "agent_output": agent_output,
            # v0.2.40 F1 — silent-correctness fix: mirror the cache_nodes
            # contract so the server can verify the training signal came
            # from the same embedding source that produced the original
            # retrieval candidates. Without this, an arctic2-sourced
            # /rl_update would silently train the qwen3-tagged network
            # (or vice versa). The server's RLUpdateRequest accepts the
            # field as an extra (ConfigDict(extra="allow")), so older
            # servers tolerate it; newer ones gate on it.
            "embedding_source": self.active_embedding,
            "active_embedding": self.active_embedding,
        }
        if task_type:
            payload["task_type"] = task_type

        try:
            data = await self._post_json("/rl_update", payload, timeout=self._timeout)
        except RLClientUnreachableError as exc:
            logger.debug("RLClient.rl_update: unreachable (%s)", exc)
            return RLUpdateResponse(ok=False, error=str(exc))
        except RLClientError as exc:
            logger.debug("RLClient.rl_update: error (%s)", exc)
            return RLUpdateResponse(ok=False, error=str(exc))

        try:
            return RLUpdateResponse.model_validate(data)
        except Exception as exc:  # noqa: BLE001 — keep response permissive
            logger.debug("RLClient.rl_update: response shape mismatch (%s)", exc)
            return RLUpdateResponse(ok=bool(data.get("ok", False)))

    async def rl_update_v3(
        self,
        task_id: str,
        *,
        nodes_packed: List[dict],
        query_emb: List[float],
        cosine_sims: dict,
        literal_cited: dict,
        cross_encoder_cited: Optional[dict] = None,
        task_type: Optional[str] = None,
    ) -> RLUpdateResponse:
        """v0.2.9 (C8) pre-packed payload contract for /rl_update.

        Container is pure-train: MCP supplies everything the container
        needs to apply the unified-target formula and step the gradient,
        with NO embedding/chunking/data-logger writes happening
        container-side. This client method is the mirror of the
        container's ``_rl_update`` handler + ``schedule_update`` +
        ``_update`` signatures (see retrieval_rl.py / rl_server.py in
        ``claude_mcp_servers/rl_reranker/``).

        Disabled mode / unreachable / 5xx → returns
        ``RLUpdateResponse(ok=False)`` without raising. Caller treats
        as fire-and-forget.

        Args:
            task_id: Single retrieval task_id this training event
                pertains to. (The wire still uses ``task_ids: List``
                for forward compatibility — multi-task batching is
                deferred to v0.2.10+.)
            nodes_packed: Per-node training records, each with
                ``{title, node_type (string name), n_emb,
                linked_embs, linked_type_names}``. Embeddings are
                already in the active source's space.
            query_emb: Query embedding vector in the active source's
                space.
            cosine_sims: ``{title: cos(answer_chunks, n_emb)}`` map.
                Computed by MCP from the completed answer.
            literal_cited: ``{title: bool}`` map — whether the node's
                title/slug/wikilink/file_path appears in the agent's
                answer (word-boundary regex). Training signal — boosts
                the BCE target via the unified-target formula.
            cross_encoder_cited: Optional ``{title: bool}`` map from a
                cross-encoder reranker (Qwen3-Reranker-4B). Optional; no
                caller fills it today (always ``None``). Composes with
                literal_cited via the same bonus.
            task_type: Optional category tag (logged server-side).
        """
        if not self.enabled:
            return RLUpdateResponse(ok=False, skipped="disabled")

        if not task_id or not nodes_packed or not query_emb:
            return RLUpdateResponse(ok=True, skipped="no task_id or nodes or query_emb")

        task_block: dict = {
            "nodes_packed": list(nodes_packed),
            "query_emb": list(query_emb),
            "cosine_sims": dict(cosine_sims),
            "literal_cited": dict(literal_cited),
            "literal_rule": LITERAL_RULE,
            "cross_encoder_cited": dict(cross_encoder_cited) if cross_encoder_cited else None,
        }
        payload: dict = {
            "task_ids": [task_id],
            "tasks": {task_id: task_block},
            # v0.2.40 F1 cross-source guard (kept identical to
            # ``rl_update``): the server rejects if its active
            # embedding source doesn't match this field.
            "embedding_source": self.active_embedding,
            "active_embedding": self.active_embedding,
        }
        if task_type:
            payload["task_type"] = task_type

        try:
            data = await self._post_json("/rl_update", payload, timeout=self._timeout)
        except RLClientUnreachableError as exc:
            logger.debug("RLClient.rl_update_v3: unreachable (%s)", exc)
            return RLUpdateResponse(ok=False, error=str(exc))
        except RLClientError as exc:
            logger.debug("RLClient.rl_update_v3: error (%s)", exc)
            return RLUpdateResponse(ok=False, error=str(exc))

        try:
            return RLUpdateResponse.model_validate(data)
        except Exception as exc:  # noqa: BLE001 — keep response permissive
            logger.debug("RLClient.rl_update_v3: response shape mismatch (%s)", exc)
            return RLUpdateResponse(ok=bool(data.get("ok", False)))

    async def health(self) -> HealthResponse:
        """Probe the server's ``/health`` endpoint.

        Disabled mode → ``HealthResponse(ok=False, model='disabled')``.
        Unreachable → ``HealthResponse(ok=False, model='unreachable')``.
        """
        if not self.enabled:
            return HealthResponse(ok=False, model="disabled")

        try:
            data = await self._get_json("/health", timeout=_DEFAULT_HEALTH_TIMEOUT)
        except RLClientUnreachableError as exc:
            logger.debug("RLClient.health: unreachable (%s)", exc)
            return HealthResponse(ok=False, model="unreachable")
        except RLClientError as exc:
            logger.debug("RLClient.health: error (%s)", exc)
            return HealthResponse(ok=False, model="error")

        try:
            return HealthResponse.model_validate(data)
        except Exception:
            return HealthResponse(ok=bool(data.get("ok", False)),
                                  model=str(data.get("model", "unknown")))

    async def project_status(self) -> Optional[dict]:
        """This project's online learning + serving gate (``GET
        /project_status``, v0.2.106), or ``None`` when it cannot be read
        (disabled mode, container down / too old). Read-only; never raises.
        """
        if not self.enabled:
            return None
        try:
            data = await self._get_json(
                "/project_status", timeout=_DEFAULT_HEALTH_TIMEOUT * 3, routed=True,
            )
        except RLClientError as exc:
            logger.debug("RLClient.project_status: unavailable (%s)", exc)
            return None
        return data if isinstance(data, dict) else None

    async def negotiate(
        self,
        *,
        health: Optional[HealthResponse] = None,
    ) -> NegotiationResult:
        """RL-10: negotiate wire-contract + embedding-space compatibility.

        Probes ``/health`` (unless a pre-fetched ``health`` is passed — lets
        rl-doctor reuse a single probe) and classifies the client↔container
        pairing into a ``NegotiationResult``. This is READ-ONLY: it never
        mutates the client or the container, only reports whether the client
        should engage the reranker.

        Compatibility rules:
          * Disabled mode → ``disabled`` (compatible=False; nothing to talk to).
          * Unreachable / health not ok → ``unreachable`` (compatible=False).
          * Container protocol > this client's PROTOCOL_VERSION →
            ``incompatible_new_server`` (compatible=False): the container speaks
            a newer contract we don't understand; refuse rather than misparse.
          * Container protocol advertised but < MIN_SERVER_PROTOCOL, OR not
            advertised at all (pre-RL-10) → ``degraded_old_server``
            (compatible=True): we still talk to it via extra=allow tolerance,
            but flag the pairing so a Pro user can see it's on an old container.
          * Container advertises an embedding space that DISAGREES with this
            client's configured space (dim or source tag) →
            ``embedding_space_mismatch`` (compatible=False): the RL-2b hazard.
            Feeding a 2048-dim CodeSage query into a container whose head
            expects 1024-dim qwen3 (or vice-versa) trains/queries the wrong
            network; refuse for that space.
          * Otherwise → ``compatible`` (compatible=True).

        Never raises. A probe failure degrades to ``unreachable``.

        v0.2.111 — env pin fallback: when an env pin chose ``base_url`` and a
        hub-resolved container URL was given (``fallback_base_url``), a pin
        whose verdict is ``unreachable`` or ``degraded_old_server`` is a
        misconfiguration (the pre-container per-project servers answer
        without a protocol). The client then moves to the container for its
        whole life, records ``pin_ignored`` / ``pin_ignored_reason``, logs
        ONE warning naming the pin, and returns the container's verdict.
        """
        result = await self._negotiate_once(health=health)
        fallback = self._fallback_base_url
        if fallback is None or result.status not in _PIN_REJECT_STATUSES:
            return result
        pinned = self.base_url
        why = (
            "nothing answers there" if result.status == "unreachable"
            else "the server there is a pre-protocol-2 RL server that cannot rerank"
        )
        self._fallback_base_url = None
        self.pin_ignored = pinned
        self.pin_ignored_reason = why
        self.base_url = fallback
        if self._owns_client and self._client is not None:
            await self.aclose()
        key = (self._pin_source or "env pin").replace("env ", "")
        pin = f"{key}={self._pin_raw or pinned}"
        if pin not in _WARNED_PINS:
            _WARNED_PINS.add(pin)
            logger.warning(
                "RLClient: ignoring the RL server pin %s (%s: %s); using the "
                "VCO RL reranker container at %s instead. Remove the key from "
                "the project's .claude/settings.json / settings.local.json env "
                "(`vco doctor` names the file).",
                pin, pinned, why, fallback,
            )
        moved = await self._negotiate_once()
        return NegotiationResult(
            compatible=moved.compatible,
            status=moved.status,
            detail=f"{moved.detail} (env pin {pin} ignored: {why})",
            server_protocol=moved.server_protocol,
            server_embedding_dim=moved.server_embedding_dim,
            server_embedding_space=moved.server_embedding_space,
            trained=moved.trained,
            weights_version=moved.weights_version,
            linked_slots_masked=moved.linked_slots_masked,
            per_project_gate=moved.per_project_gate,
        )

    async def _negotiate_once(
        self,
        *,
        health: Optional[HealthResponse] = None,
    ) -> NegotiationResult:
        """One negotiation against the current ``base_url`` (the body of
        :meth:`negotiate` before the v0.2.111 pin fallback)."""
        if not self.enabled:
            return NegotiationResult(
                compatible=False,
                status="disabled",
                detail="RL client is in disabled mode (no RL_SERVER_URL/PORT).",
            )

        h = health if health is not None else await self.health()
        if not h.ok:
            return NegotiationResult(
                compatible=False,
                status="unreachable",
                detail=f"container health not ok (model={h.model!r}).",
            )

        server_proto = h.protocol_version  # None ⇒ pre-RL-10 container
        srv_dim = h.embedding_dim
        srv_space = h.embedding_space

        # Newer server than we understand → refuse (don't misparse a contract
        # we don't know).
        if server_proto is not None and server_proto > PROTOCOL_VERSION:
            return NegotiationResult(
                compatible=False,
                status="incompatible_new_server",
                detail=(
                    f"container protocol v{server_proto} is newer than this "
                    f"client's v{PROTOCOL_VERSION}; update the MCP/orchestrator."
                ),
                server_protocol=server_proto,
                server_embedding_dim=srv_dim,
                server_embedding_space=srv_space,
            )

        # RL-2b embedding-space guard. Only fires when BOTH sides declare a
        # space (the container advertised it AND the client has a non-default
        # text_dim/active_embedding). A container that doesn't advertise its
        # space is handled by the degraded path below (can't check → trust).
        if srv_dim is not None and srv_dim != self.text_dim:
            return NegotiationResult(
                compatible=False,
                status="embedding_space_mismatch",
                detail=(
                    f"container embedding dim {srv_dim} != client text_dim "
                    f"{self.text_dim} (RL-2b: mismatched embedding space; "
                    f"refusing rerank to avoid the wrong network)."
                ),
                server_protocol=server_proto,
                server_embedding_dim=srv_dim,
                server_embedding_space=srv_space,
            )
        if (
            srv_space is not None
            and self.active_embedding
            and srv_space != self.active_embedding
        ):
            return NegotiationResult(
                compatible=False,
                status="embedding_space_mismatch",
                detail=(
                    f"container embedding space {srv_space!r} != client "
                    f"active_embedding {self.active_embedding!r} (RL-2b)."
                ),
                server_protocol=server_proto,
                server_embedding_dim=srv_dim,
                server_embedding_space=srv_space,
            )

        trained = h.trained
        weights = getattr(h, "weights", None)
        weights_version = (
            weights.get("loaded_version") if isinstance(weights, dict) else None
        )
        per_project_gate = h.per_project_gate
        model_fields = {
            "server_protocol": server_proto,
            "server_embedding_dim": srv_dim,
            "server_embedding_space": srv_space,
            "trained": trained,
            "weights_version": weights_version,
            "linked_slots_masked": h.linked_slots_masked,
            "per_project_gate": per_project_gate,
        }

        # Old / non-advertising container: it embedded the query through a
        # function nothing wired, so it cannot score — do not call it.
        if server_proto is None or server_proto < MIN_SERVER_PROTOCOL:
            return NegotiationResult(
                compatible=False,
                status="degraded_old_server",
                detail=(
                    "container did not advertise a protocol version (pre-RL-10)"
                    if server_proto is None
                    else f"container protocol v{server_proto} < required "
                    f"v{MIN_SERVER_PROTOCOL}"
                )
                + " — it cannot score; rebuild the reranker image.",
                **model_fields,
            )

        # v0.2.106 (owner 2026-11-12, per-project online adaptation): the
        # container gates each project's model on that project's own
        # prequential record and hands back the search order until it passes, so it is
        # safe to call without a trained base model.
        if per_project_gate is True:
            return NegotiationResult(
                compatible=True,
                status="compatible",
                detail=(
                    f"container protocol v{server_proto} compatible with client "
                    f"v{PROTOCOL_VERSION}; per-project gate: a project's own model "
                    "reranks only once it beats plain search on that project's "
                    "recent queries, its search order is kept until then."
                ),
                **model_fields,
            )

        # Not a released, trained checkpoint (or the container did not say):
        # its scores would be noise, so reranking stays off. Not a fault.
        if trained is not True:
            return NegotiationResult(
                compatible=False,
                status="not_trained",
                detail=(
                    "the container's model is not a trained checkpoint "
                    f"(model={h.model!r}); reranking stays off until trained "
                    "weights are loaded."
                ),
                **model_fields,
            )

        return NegotiationResult(
            compatible=True,
            status="compatible",
            detail=(
                f"container protocol v{server_proto} compatible with client "
                f"v{PROTOCOL_VERSION}; trained weights "
                f"{weights_version or '(version not reported)'}."
            ),
            **model_fields,
        )

    # ---- transport ----------------------------------------------------

    async def _ensure_client(self) -> Any:
        """Lazily construct the underlying httpx.AsyncClient."""
        if self._client is not None:
            return self._client
        if httpx is None:  # pragma: no cover
            raise RLClientError("httpx not installed; cannot make RL server requests")
        from vco_lib.service_probe_http import is_loopback_url  # noqa: PLC0415

        # ``trust_env`` is what reads a proxy; never for a server on this machine
        # (``negotiate`` may move this client to the fallback URL).
        local = any(is_loopback_url(url or "") for url in (self.base_url, self._fallback_base_url))
        self._client = httpx.AsyncClient(timeout=self._timeout, trust_env=not local)
        return self._client

    async def _post_json(
        self,
        path: str,
        json_body: dict,
        *,
        timeout: float,
    ) -> dict:
        """POST JSON, return parsed dict, or raise RLClientError on failure.

        Raises:
            RLClientUnreachableError: connect/timeout errors.
            RLClientError: HTTP non-2xx or JSON decode errors.
        """
        assert self.base_url is not None  # enabled-mode invariant
        client = await self._ensure_client()
        url = f"{self.base_url}{path}"

        # v0.2.49: per-project routing header. Sent only when the
        # constructor received a project_id that passed
        # sanitize_project_id(). The container uses this to look up
        # per-project fine-tuned model heads; absent → base model.
        #
        # v0.2.73 RL-10: ALWAYS advertise this client's wire-contract
        # protocol version so a container that DOES negotiate can pick a
        # compatible response shape (or reject an unsupported client). An
        # older, pre-RL-10 container simply ignores the header. Additive —
        # never breaks an existing peer.
        headers = self._request_headers()

        # v0.2.74 T5-1b (BLOCKER-2): coerce the body to a JSON-safe dict at the
        # single POST choke point BEFORE httpx serializes it. ``rl_update``
        # bodies carry caller-built node dicts (and, until v0.2.106 slimmed
        # them, ``cache_nodes`` sent candidate dicts verbatim), and such a
        # dict may embed a ``uuid.UUID`` (a links / wikilink / enrichment
        # field). httpx's ``json=`` path uses the stdlib
        # encoder, which raises ``TypeError: Object of type UUID is not JSON
        # serializable`` — the POST then fails, RLClient falls back to cosine
        # order, and the user is silently demoted per query.
        #
        # A ``json.dumps(..., default=str)`` → ``json.loads`` round-trip
        # coerces EVERY non-natively-serializable value (UUID, datetime, Path,
        # Decimal, …) to its ``str()`` — covering ALL POST bodies (cache_nodes
        # AND both rl_update variants), not just the one field we know about
        # today — while STILL handing httpx a plain dict via ``json=`` so the
        # content-type, length, and the test mocks' ``json=`` contract are all
        # unchanged. Already-string wire fields (session_id / task_id /
        # embedding_source) hit the native path and are byte-identical.
        try:
            safe_body = json.loads(json.dumps(json_body, default=str))
        except (TypeError, ValueError) as exc:
            # A value not even ``default=str`` can coerce (e.g. a bytes blob or
            # a circular ref) — treat as a client-side bad request so the
            # caller falls back to cosine rather than crashing the search.
            raise RLClientError(f"POST {url}: body not serializable: {exc}") from exc

        try:
            resp = await client.post(url, json=safe_body, headers=headers, timeout=timeout)
        except Exception as exc:
            # httpx.ConnectError / TimeoutException / ReadError — all
            # treated as "unreachable" so callers can branch.
            raise RLClientUnreachableError(f"POST {url} failed: {exc}") from exc

        if resp.status_code >= 500:
            raise RLClientUnreachableError(
                f"POST {url}: server error {resp.status_code}"
            )
        if resp.status_code >= 400:
            raise RLClientError(
                f"POST {url}: HTTP {resp.status_code}: {resp.text[:200]}"
            )
        try:
            return resp.json()
        except Exception as exc:
            raise RLClientError(f"POST {url}: invalid JSON: {exc}") from exc

    def _request_headers(self) -> dict:
        """Headers of every request: this client's wire protocol and, when
        the constructor got a safe project id, the routing header."""
        headers: dict = {"X-VCT-RL-Protocol": str(PROTOCOL_VERSION)}
        if self._project_id is not None:
            headers["X-VCT-Project-ID"] = self._project_id
        return headers

    async def _get_json(self, path: str, *, timeout: float, routed: bool = False) -> dict:
        """GET JSON, same error semantics as ``_post_json``.

        ``routed``: send the routing headers (``/project_status`` answers for
        the routed project; ``/health`` is project-independent and goes
        without them, as it always has).
        """
        assert self.base_url is not None
        client = await self._ensure_client()
        url = f"{self.base_url}{path}"
        try:
            if routed:
                resp = await client.get(url, timeout=timeout, headers=self._request_headers())
            else:
                resp = await client.get(url, timeout=timeout)
        except Exception as exc:
            raise RLClientUnreachableError(f"GET {url} failed: {exc}") from exc
        if resp.status_code >= 500:
            raise RLClientUnreachableError(
                f"GET {url}: server error {resp.status_code}"
            )
        if resp.status_code >= 400:
            raise RLClientError(
                f"GET {url}: HTTP {resp.status_code}: {resp.text[:200]}"
            )
        try:
            return resp.json()
        except Exception as exc:
            raise RLClientError(f"GET {url}: invalid JSON: {exc}") from exc
