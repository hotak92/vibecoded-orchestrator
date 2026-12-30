#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""rl-doctor (v0.2.73 RL-12) — RL retrieval health diagnostic.

WHY THIS EXISTS
---------------
RL soft-fails everywhere by design (a down container / broken hub must never
break the user-facing KG search — the candidates are always returned in cosine
order). The cost of that discipline is DIAGNOSABILITY: when a user's reranker
silently stops reranking, every failure path is a
``logger.debug`` line the user never sees. "Why isn't RL reranking?" was, before
this tool, unanswerable without reading source.

``rl-doctor`` is the answer. It is a **read-only** diagnostic that reports every
gate and outcome on the RL path:

  0. Scoring state — ONE line: does search use the reranker right now, and
     if not, which gate says no (lock, project toggle — opt-in, off by
     default —, no container wired, container down / too old / wrong space,
     no trained weights, or this project's model not served by the
     container's per-project gate, with its reason)?
  1. Scoring lock + per-project toggle — is RL scoring unlocked
     (``vco_lib/rl_scoring_lock.toml``) and enabled for this project? (There
     is no licence gate since v0.2.106: the reranker ships with VCO.)
  2. Container reachability + negotiated protocol/embedding version (RL-10) —
     is the reranker container up, and does its wire contract + embedding
     space match this client?
  3. Last rerank outcome — did the last rerank RPC actually run, or fall back
     to cosine, and WHY (RL-3 fallback counter on disk)?
  4. Telemetry write status — can the hub-backed rl_events writer reach the hub?
  5. Retention status (RL-5) — is the append-only rl_events table being bounded?

It NEVER mutates anything by default: no writes, no container start, no config
change. It prints a human-readable report by default, or ``--json`` for machine
consumption (support tooling / CI). Every probe soft-fails to a clear
"unknown / can't determine" status rather than crashing — a diagnostic that
dies on a degraded system is useless.

ONE deliberate exception (v0.2.75 NEW-2): ``--prune`` runs a single
``rl_events`` retention pass NOW, bypassing the hourly throttle. It exists as
the explicit trigger for opted-out users (whose search path only drives the
throttled opportunistic prune) and for operators who just tightened
``RL_EVENTS_RETENTION_MAX_AGE_DAYS``. Deletion bounds and the
in-flight-citation floor are identical to the automatic path
(``rl_retention.maybe_run_retention`` — one home). Unlike that path, the
pass covers EVERY row on this machine, whatever project wrote it: it is a
person's explicit request.

USAGE
-----
    python claude_mcp_servers/scripts/rl_doctor.py            # human report
    python claude_mcp_servers/scripts/rl_doctor.py --json     # machine JSON
    python claude_mcp_servers/scripts/rl_doctor.py --project-root /path
    python claude_mcp_servers/scripts/rl_doctor.py --prune    # + one retention pass

Exit code: 0 when the RL path is healthy OR legitimately off (locked or
opted out — nothing to fix); 1 when RL is ENABLED but a fixable problem was
found (container down,
version mismatch, hub unreachable) so the tool is CI/script-friendly.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any, Dict, Optional

# Allow ``from claude_mcp_servers...`` imports when run as a bare script.
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
for _p in (_REPO_ROOT, os.path.join(_HERE, "..")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


# ── project-root resolution (shared with _bump_rl_counter) ─────────────


def _resolve_project_root(explicit: Optional[str] = None) -> str:
    """Explicit → ``search_pipeline.rl_counter_root()`` (the counter
    writer's own resolver, so rl-doctor reads the file the pipeline wrote) →
    the cwd, for display only: this is a read, and with no enclosing project
    the writer never wrote a counter anywhere, which the report then shows."""
    if explicit:
        return explicit
    from claude_mcp_servers.rl_client.search_pipeline import rl_counter_root

    return rl_counter_root() or os.getcwd()


# ── individual probes (each soft-fails to a status dict) ────────────────


def _probe_scoring_lock() -> Dict[str, Any]:
    """The shipped RL scoring lock (``vco_lib/rl_scoring_lock.toml``), read
    through the SAME resolver the MCP's scoring gate uses. While locked, RL
    scoring is off whatever the toggle says; logging is unaffected.
    """
    try:
        from claude_mcp_servers.rl_client.search_pipeline import _rl_scoring_lock_reason

        reason = _rl_scoring_lock_reason()
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "locked": True, "detail": f"lock probe raised: {exc}"}
    if reason is None:
        return {"status": "unlocked", "locked": False, "detail": "RL scoring is not locked."}
    return {"status": "locked", "locked": True, "detail": reason}


def _probe_per_project_toggle() -> Dict[str, Any]:
    """Per-project enable toggle (hub-resolved). Soft-fail → unknown.

    The hub serves the EFFECTIVE value: the project's own choice, else the
    host-wide one, else the bundled-weights default (v0.2.106, owner
    2026-11-12; ``vco_lib.rl_scoring_default``). Only ``True`` is on, exactly
    as ``search_pipeline._resolve_rl_enabled`` reads it; an unknown toggle
    means the search path keeps scoring off.
    """
    try:
        from claude_mcp_servers.weaviate_mcp.server import _try_resolve_project_config

        cfg = _try_resolve_project_config()
        if cfg is None:
            return {"status": "unknown", "enabled": None, "project_id": None,
                    "detail": "no project config resolved; RL scoring stays off until it can be read."}
        enabled = getattr(cfg, "rl_reranker_enabled_for_project", False) is True
        return {
            "status": "enabled" if enabled else "disabled_for_project",
            "enabled": enabled,
            "project_id": getattr(cfg, "project_id", None) or None,
            "detail": (
                "reranker turned on for this project."
                if enabled
                else "reranker off for this project (turn it on in the launcher's "
                     "Modules panel; with nothing chosen it follows the bundled-model "
                     "default)."
            ),
        }
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "enabled": None, "project_id": None,
                "detail": f"toggle probe raised: {exc}"}


def _resolve_active_tag() -> str:
    """The active embedding tag: ``ACTIVE_EMBEDDING`` env → the server module
    constant (hub-resolved) → ``"qwen3"``. Never raises."""
    active = os.environ.get("ACTIVE_EMBEDDING", "") or ""
    if not active:
        try:
            from claude_mcp_servers.weaviate_mcp import server as _srv

            active = getattr(_srv, "ACTIVE_EMBEDDING", "") or ""
        except Exception:  # noqa: BLE001
            active = ""
    return active or "qwen3"


def _probe_scoring_default() -> Dict[str, Any]:
    """What RL scoring defaults to when nothing is chosen (v0.2.106, owner
    2026-11-12): ON only with a trained model bundled for the active profile.
    The one decision is ``vco_lib.rl_scoring_default``; the hub serves the
    effective value, this only reports the cause. Soft-fail → off."""
    profile = _resolve_active_tag()
    try:
        from vco_lib.rl_scoring_default import bundled_model_ships

        got = bundled_model_ships(profile)
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "default_on": False, "profile": profile,
                "detail": f"default probe raised: {exc} (treated as off)."}
    if got.default_on:
        detail = f"on — trained model bundled for {profile}."
    elif got.error:
        detail = f"off — no trained model could be confirmed for {profile} ({got.error})."
    else:
        detail = f"off — no trained model bundled yet for {profile}."
    return {"status": "on" if got.default_on else "off", "default_on": got.default_on,
            "profile": profile, "detail": detail}


def _resolve_active_text_embedding() -> "tuple[str, int]":
    """Resolve (active_embedding, text_dim) the way the LIVE pipeline does.

    v0.2.75 NEW-3: pre-fix this file hardcoded ``text_dim = 1024``, so on an
    openai-1536 (or any non-1024) install the doctor's negotiation probe
    reported ``embedding_space_mismatch`` against a perfectly-matched
    container — a false alarm — and would have reported ``compatible`` for a
    genuinely mismatched 1024 container. Mirror of the resolution in
    ``weaviate_mcp.rl_enrichment._get_rl_client`` (the client the pipeline
    actually pairs with the container — MUST MATCH that function):

      * active tag: ``ACTIVE_EMBEDDING`` env → server module constant
        (hub-resolved) → ``"qwen3"``.
      * text_dim: ``EmbeddingService.for_project().text_dim`` → 1024 floor.

    Every arm soft-fails to the next; never raises.
    """
    active = _resolve_active_tag()

    text_dim = 0
    try:
        from vco_lib.embedding_service import EmbeddingService

        svc = EmbeddingService.for_project()
        try:
            text_dim = int(svc.text_dim or 0)
            # Prefer the service's short id when it resolves — same override
            # the telemetry-writer triple applies.
            active = svc.text_model_short_id() or active
        finally:
            svc.close()
    except Exception:  # noqa: BLE001
        text_dim = 0
    return active, (text_dim or 1024)


def _probe_container() -> Dict[str, Any]:
    """Container reachability + RL-10 negotiation. Never raises."""
    try:
        from claude_mcp_servers.rl_client.client import RLClient
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "reachable": False, "detail": f"RLClient import raised: {exc}"}

    # Resolve the active embedding tag/dim the same way the MCP does, so the
    # RL-2b space check is meaningful (NEW-3: no more hardcoded 1024).
    active, text_dim = _resolve_active_text_embedding()

    # v0.2.106: resolve the base URL through the SAME resolver the MCP's
    # ``_get_rl_client`` uses (``rl_client.client.resolve_wired_base_url``:
    # env first, then the hub-resolved ``rl_server_port``), so the doctor
    # never reports "not wired" on an install where the MCP finds the
    # container through the hub (env is deliberately not propagated to MCP
    # subprocesses on the default install).
    hub_rl_server_port: Optional[int] = None
    try:
        from claude_mcp_servers.weaviate_mcp.server import _try_resolve_project_config

        _cfg = _try_resolve_project_config()
        if _cfg is not None:
            hub_rl_server_port = getattr(_cfg, "rl_server_port", None)
    except Exception:  # noqa: BLE001 — hub down: env-only resolution, as before
        hub_rl_server_port = None
    try:
        from claude_mcp_servers.rl_client.client import resolve_wired_endpoint

        # v0.2.111: the SAME endpoint (and env-pin fallback) the MCP builds.
        endpoint = resolve_wired_endpoint(hub_rl_server_port)
        base_url, port_source = endpoint.url, endpoint.source
        # Only pass ``base_url`` when something is actually wired: the plain
        # ``RLClient(text_dim=..., active_embedding=...)`` call shape is the
        # seam tests use to inject their own transport (and matches the
        # env-only resolution RLClient applies internally).
        if base_url is not None:
            client = RLClient(
                text_dim=text_dim, active_embedding=active, base_url=base_url,
                fallback_base_url=endpoint.fallback_url,
                pin_source=endpoint.source, pin_raw=endpoint.pin_raw,
            )
        else:
            client = RLClient(text_dim=text_dim, active_embedding=active)
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "reachable": False, "detail": f"RLClient construct raised: {exc}"}

    if not client.enabled:
        return {
            "status": "disabled",
            "reachable": False,
            "detail": (
                "no RL_SERVER_URL/RL_SERVER_PORT and no hub-resolved "
                "rl_server_port (container not wired)."
            ),
        }

    async def _run():
        try:
            neg = await client.negotiate()
        finally:
            await client.aclose()
        return neg

    try:
        neg = asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "reachable": False, "detail": f"negotiate raised: {exc}"}

    return {
        "status": neg.status,
        "reachable": neg.status not in ("unreachable", "disabled"),
        "compatible": neg.compatible,
        "server_protocol": neg.server_protocol,
        "server_embedding_dim": neg.server_embedding_dim,
        "server_embedding_space": neg.server_embedding_space,
        "client_base_url": client.base_url,
        # v0.2.111: WHERE the URL came from, so "unreachable" names the knob
        # that set the port (until v0.2.110 the hub's answer named a port no
        # container listened on, and nothing said so).
        "port_source": (
            "hub rl_server_port" if getattr(client, "pin_ignored", None) else port_source
        ),
        # v0.2.111: an env pin the client dropped for the hub's container (it
        # did not answer, or answered without protocol v2) — the pinned URL
        # and why. None when no pin was dropped. `vco doctor` names the file
        # that carries it (condition rl_server_env_pin_stale).
        "pinned_url_ignored": getattr(client, "pin_ignored", None),
        "pinned_url_ignored_reason": getattr(client, "pin_ignored_reason", None),
        "pin_source": port_source if getattr(client, "pin_ignored", None) else None,
        # NEW-3: surface what the CLIENT side resolved, so a mismatch report
        # shows both halves of the comparison.
        "client_text_dim": text_dim,
        "client_active_embedding": active,
        "trained": neg.trained,
        "weights_version": neg.weights_version,
        "linked_slots_masked": neg.linked_slots_masked,
        "per_project_gate": neg.per_project_gate,
        "detail": neg.detail,
    }


def _probe_project_online(container: Dict[str, Any], toggle: Dict[str, Any]) -> Dict[str, Any]:
    """v0.2.106: this project's online learning + serving gate, read from the
    container's ``/project_status`` through the SAME base URL and embedding
    the container probe used (read-only). Never raises.

    ``serving`` / ``not_serving`` (with the container's reason, the last
    check on the project's prequential record and what the served searches
    got), or ``not_checked`` / ``unavailable`` with why.
    """
    if container.get("status") != "compatible":
        return {"status": "not_checked", "detail": "the container is not called (see above)."}
    if not container.get("per_project_gate"):
        return {"status": "not_checked", "detail": "the container has no per-project gate."}
    project_id = toggle.get("project_id")
    if not project_id:
        return {"status": "unavailable", "detail": "no project id resolved for this folder."}
    try:
        from claude_mcp_servers.rl_client.client import RLClient

        client = RLClient(
            text_dim=int(container.get("client_text_dim") or 1024),
            active_embedding=str(container.get("client_active_embedding") or ""),
            base_url=container.get("client_base_url"),
            project_id=str(project_id),
        )
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "detail": f"RLClient construct raised: {exc}"}

    async def _run():
        try:
            return await client.project_status()
        finally:
            await client.aclose()

    try:
        data = asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "detail": f"project_status raised: {exc}"}
    if not isinstance(data, dict) or not data.get("ok"):
        return {"status": "unavailable", "detail": "the container did not answer /project_status."}
    online = data.get("online") or {}
    last = online.get("last_check") or {}
    counters = online.get("counters") or {}
    record = online.get("record") or {}
    bar = online.get("bar") or {}
    served = online.get("served_searches") or {}

    def pct(v: Any) -> str:
        return "n/a" if not isinstance(v, (int, float)) else f"{100 * v:+.2f}%"

    def num(v: Any) -> str:
        return "n/a" if not isinstance(v, (int, float)) else f"{v:.3f}"

    served_txt = (
        f"served searches {served.get('queries', 0)} ({served.get('cited_queries', 0)} citing): "
        f"NDCG@10 {pct(served.get('ndcg_gain'))} vs plain cosine, cited-node MRR@10 "
        f"{num(served.get('mrr'))} vs {num(served.get('cos_mrr'))}"
        if served.get("queries") else "no search served by the model yet"
    )
    return {
        "status": "serving" if data.get("serving") else "not_serving",
        "reason": data.get("reason"),
        "detail": (
            f"{'SERVED' if data.get('serving') else 'not served'}: {data.get('reason')}; "
            f"{counters.get('events_seen', 0)} citation events, "
            f"{counters.get('queries_trained', 0)} trained on, prequential record "
            f"{record.get('queries', 0)} queries ({record.get('cited_queries', 0)} citing; "
            f"the first check needs {bar.get('min_queries', '?')} / "
            f"{bar.get('min_cited_queries', '?')}, a floor: a model that only ties plain "
            f"search on the cited node usually needs several hundred citing queries before "
            f"it is served), {online.get('checks', 0)} checks, "
            f"served-then-stopped {counters.get('serving_turned_off', 0)}x; {served_txt}"
        ),
        "last_check": last or None,
        "served_searches": served or None,
        "counters": counters or None,
        "training": online.get("training"),
    }


# Why scoring is off, per container verdict (the negotiation statuses of
# rl_client.client.RLClient.negotiate).
_SCORING_OFF_REASONS = {
    "disabled": "no container wired (no RL_SERVER_URL / RL_SERVER_PORT and no "
                "hub-resolved rl_server_port): searches keep their search order "
                "and nothing is sent to a container.",
    "not_trained": "the container has no trained weights; it is not called until it has.",
    "unreachable": "a container is configured but does not answer; searches keep their "
                   "search order (counted as fallbacks).",
    "degraded_old_server": "the container is too old to score (protocol < 2); rebuild the "
                           "reranker image.",
    "incompatible_new_server": "the container is newer than this client; update the "
                               "orchestrator.",
    "embedding_space_mismatch": "the container's embedding space does not match this "
                                "project's.",
}


def _scoring_state(
    lock: Dict[str, Any], toggle: Dict[str, Any], container: Dict[str, Any],
    online: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Which scoring state applies, and why: the gates of the search path in
    its order (``search_pipeline._resolve_rl_enabled``, then the negotiation
    gate of ``_do_rerank``, then — v0.2.106 — the container's per-project
    serving gate, ``online``). Pure."""
    if lock.get("locked") is not False:
        return {"status": "off_locked", "scoring": False,
                "detail": f"scoring lock is set: {lock.get('detail') or 'locked'}"}
    if toggle.get("enabled") is False:
        return {"status": "off_project_disabled", "scoring": False,
                "detail": "the reranker is disabled for this project (opt-in: turn it on "
                          "in the launcher's Modules panel)."}
    if toggle.get("enabled") is not True:
        return {"status": "off_toggle_unknown", "scoring": False,
                "detail": "the project's RL toggle could not be read; RL scoring is opt-in, "
                          "so the search path keeps it off until it can."}
    status = container.get("status") or "unknown"
    if status == "compatible":
        o = online or {}
        online_status = o.get("status")
        if online_status == "not_serving":
            # v0.2.111: the container is reachable and in the right space —
            # say whether it also ships no trained base model, so "untrained"
            # reads as the cause rather than a connection problem.
            untrained = (
                " The container answers and is in this project's embedding space, but "
                "ships no trained base model: the project's own model must pass its "
                "check first."
                if container.get("trained") is False else ""
            )
            return {"status": "off_not_served", "scoring": False,
                    "detail": "searches keep their plain order: this project's model is not "
                              f"served ({o.get('reason') or 'it has not passed its check'})."
                              + untrained}
        if online_status == "serving":
            return {"status": "on", "scoring": True,
                    "detail": "searches are reranked by this project's own model "
                              f"({o.get('reason') or 'it passes its check'})."}
        version = container.get("weights_version") or "version not reported"
        if container.get("per_project_gate"):
            return {"status": "on", "scoring": True,
                    "detail": "the container is called; it reranks only with a project model "
                              "that passes its own check (this project's state "
                              f"could not be read: {o.get('detail') or 'unknown'})."}
        return {"status": "on", "scoring": True,
                "detail": f"searches are reranked by the container's trained model ({version})."}
    return {
        "status": f"off_{status}",
        "scoring": False,
        "detail": _scoring_off_detail(status, container),
    }


def _scoring_off_detail(status: str, container: Dict[str, Any]) -> str:
    """Why scoring is off, naming the TRUE cause (v0.2.111): which URL did not
    answer and which setting chose it; which two embedding spaces disagree —
    a container reporting ``legacy`` was started without ``ACTIVE_EMBEDDING``.
    Pure."""
    base = _SCORING_OFF_REASONS.get(
        status, f"container state unknown: {container.get('detail', '')}"
    )
    if status == "unreachable":
        url = container.get("client_base_url")
        if url:
            source = container.get("port_source") or "an unknown setting"
            base += (
                f" Nothing answers at {url}/health (the URL comes from {source}); "
                "check that the RL module container runs and is published on that port."
            )
    elif status == "embedding_space_mismatch":
        srv = container.get("server_embedding_space")
        mine = container.get("client_active_embedding")
        if srv or mine:
            base += f" The container serves {srv!r}; this project searches in {mine!r}."
        if srv == "legacy":
            base += (
                " 'legacy' means the container was started without ACTIVE_EMBEDDING: "
                "restart the RL module (the launcher passes the global embedding profile "
                "at start)."
            )
    return base


def _probe_fallback_counter(project_root: str) -> Dict[str, Any]:
    """Read the RL-3 rerank-fallback counter from disk (read-only)."""
    path = os.path.join(project_root, ".claude", "state", "rl_fallback_counter.json")
    if not os.path.exists(path):
        return {
            "status": "none",
            "count": 0,
            "success_count": 0,
            "fallback_rate": None,
            "detail": "no fallback counter file — no recorded rerank fallbacks.",
            "path": path,
        }
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        return {"status": "unreadable", "count": None, "detail": f"counter unreadable: {exc}", "path": path}
    count = int(data.get("count", 0) or 0) if isinstance(data, dict) else 0
    # NEW-3 (v0.2.75): the pipeline also counts SUCCESSFUL reranks in the
    # same file, so the fallback RATE is computable from disk.
    success = int(data.get("success_count", 0) or 0) if isinstance(data, dict) else 0
    total = count + success
    rate = (count / total) if total > 0 else None
    return {
        "status": "fallbacks_recorded" if count > 0 else "clean",
        "count": count,
        "success_count": success,
        "fallback_rate": rate,
        "last_reason": (data.get("last_reason") if isinstance(data, dict) else None),
        "last_ts": (data.get("last_ts") if isinstance(data, dict) else None),
        "detail": (
            f"{count} rerank fallback(s) / {success} success(es)"
            + (f" (fallback rate {rate:.0%})" if rate is not None else "")
            + f"; last reason: {data.get('last_reason', 'n/a')!r}"
            if count > 0
            else (
                f"no rerank fallbacks recorded ({success} successful rerank(s))."
                if success > 0
                else "no rerank fallbacks recorded."
            )
        ),
        "path": path,
    }


def _probe_telemetry_hub() -> Dict[str, Any]:
    """Can the telemetry writer reach the hub? Probes token presence + port.

    Read-only: does NOT post an event. Presence of hub.token = hub running."""
    try:
        from claude_mcp_servers.rl_client import hub_writer
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "reachable": False, "detail": f"hub_writer import raised: {exc}"}
    try:
        token = hub_writer._read_hub_token()
        port = hub_writer._read_hub_port()
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "reachable": False, "detail": f"hub probe raised: {exc}"}
    if token is None:
        return {
            "status": "hub_down",
            "reachable": False,
            "port": port,
            "detail": "no hub.token found → hub not running; telemetry writes are lost (soft-fail).",
        }
    return {
        "status": "hub_up",
        "reachable": True,
        "port": port,
        "detail": f"hub.token present; telemetry writes route to 127.0.0.1:{port}.",
    }


def _probe_quarantine() -> Dict[str, Any]:
    """RL-14 (v0.2.75): count quarantined rl_events rows via the hub.

    Read-only GET against ``/api/v1/rl/events/count?quarantined=true``.
    Quarantined rows are poisoned telemetry (e.g. the historical
    out-of-range-score class) that the one-time marking pass flagged —
    they stay on disk but are excluded from every training-data read.
    A non-zero count here is INFORMATIONAL, not unhealthy: it means the
    marker is doing its job.
    """
    try:
        from claude_mcp_servers.rl_client import hub_writer

        token = hub_writer._read_hub_token()
        port = hub_writer._read_hub_port()
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "count": None, "detail": f"hub probe raised: {exc}"}
    if token is None:
        return {
            "status": "hub_down",
            "count": None,
            "detail": "hub not running — quarantine count unavailable.",
        }
    import urllib.request

    from vco_lib.service_probe_http import open_url

    url = f"http://127.0.0.1:{port}/api/v1/rl/events/count?quarantined=true"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with open_url(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        count = int(data.get("count", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "count": None, "detail": f"count request failed: {exc}"}
    return {
        "status": "quarantined_rows" if count > 0 else "clean",
        "count": count,
        "detail": (
            f"{count} poisoned row(s) quarantined (marked, excluded from "
            "training reads — informational, not a fault)."
            if count > 0
            else "no quarantined rl_events rows."
        ),
    }


def _probe_retention() -> Dict[str, Any]:
    """RL-5 retention configuration + resolved plan (read-only, no prune)."""
    try:
        from claude_mcp_servers.rl_client import rl_retention
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "detail": f"rl_retention import raised: {exc}"}
    if rl_retention.retention_disabled():
        return {
            "status": "disabled",
            "detail": "RL_EVENTS_RETENTION_DISABLED set → rl_events grows unbounded (user opt-out).",
        }
    try:
        plan = rl_retention.compute_retention_plan()
    except Exception as exc:  # noqa: BLE001
        return {"status": "unknown", "detail": f"compute_retention_plan raised: {exc}"}
    return {
        "status": "noop" if plan.is_noop() else "active",
        "cutoff_ms": plan.cutoff_ms,
        "max_rows": plan.max_rows,
        "reason": plan.reason,
        "detail": (
            "no age or row bound configured → rl_events unbounded."
            if plan.is_noop()
            else f"retention active ({plan.reason})."
        ),
    }


# ── report assembly ─────────────────────────────────────────────────────


def run_diagnostics(project_root: str) -> Dict[str, Any]:
    """Run every probe and assemble the report dict. Pure aggregation."""
    lock = _probe_scoring_lock()
    toggle = _probe_per_project_toggle()
    default = _probe_scoring_default()
    container = _probe_container()
    fallback = _probe_fallback_counter(project_root)
    telemetry = _probe_telemetry_hub()
    retention = _probe_retention()
    quarantine = _probe_quarantine()

    # v0.2.100 W5R-02: the scoring lock wins over the toggle. v0.2.106: the
    # licence gate that sat between them is gone (the pipeline has none), and
    # the toggle is OPT-IN — only an explicit on counts (owner 2026-11-12).
    rl_enabled = lock.get("locked") is False and toggle.get("enabled") is True
    online = (_probe_project_online(container, toggle) if rl_enabled
              else {"status": "not_checked", "detail": "RL scoring is off for this project."})
    scoring = _scoring_state(lock, toggle, container, online)

    # Healthy iff: off (nothing to fix) OR (enabled AND container compatible
    # AND hub up). Version mismatch / container down / hub down on an ENABLED
    # install = unhealthy (fixable). A container without trained weights is
    # legitimately off (v0.2.106): nothing the user can fix there.
    healthy: bool
    if not rl_enabled:
        healthy = True  # locked / opted-out → legitimately search order
    elif container.get("status") == "not_trained":
        # No trained weights: the search path does not call the container
        # (search_pipeline._NEGOTIATION_OFF_STATUSES); not fixable here. "No
        # container wired" on an ENABLED install stays a finding, as before.
        healthy = telemetry.get("reachable") is True
    else:
        healthy = bool(container.get("compatible")) and telemetry.get("reachable") is True

    return {
        "rl_enabled": rl_enabled,
        "healthy": healthy,
        "project_root": project_root,
        "scoring": scoring,
        "scoring_lock": lock,
        "per_project_toggle": toggle,
        # v0.2.106: what an unset toggle resolves to, and why.
        "scoring_default": default,
        "container": container,
        # v0.2.106: the project's online learning + serving gate.
        "project_online": online,
        "last_fallback": fallback,
        "telemetry_hub": telemetry,
        "retention": retention,
        # RL-14: informational — a non-zero count means the poison marker
        # is working, so it deliberately does NOT affect `healthy`.
        "quarantine": quarantine,
    }


def format_human(report: Dict[str, Any]) -> str:
    """Render the report as a readable multi-line block."""
    lines = []
    lines.append("=== rl-doctor — RL retrieval health ===")
    lines.append(f"project root : {report['project_root']}")
    lines.append(f"RL enabled   : {report['rl_enabled']}")
    lines.append(f"OVERALL      : {'HEALTHY' if report['healthy'] else 'NEEDS ATTENTION'}")
    lines.append("")

    def _sec(title: str, d: Dict[str, Any]) -> None:
        lines.append(f"[{title}] {d.get('status', '?')}")
        lines.append(f"    {d.get('detail', '')}")

    _sec("scoring state", report.get("scoring", {"status": "unknown", "detail": ""}))
    _sec("scoring lock", report.get("scoring_lock", {"status": "unknown", "detail": ""}))
    _sec("per-project toggle", report["per_project_toggle"])
    _sec("scoring default", report.get("scoring_default", {"status": "unknown", "detail": ""}))
    _sec("container / negotiation", report["container"])
    # .get: tolerate pre-v0.2.106 report dicts.
    _sec("per-project online learning", report.get(
        "project_online", {"status": "unknown", "detail": ""}))
    _sec("last rerank fallback", report["last_fallback"])
    _sec("telemetry hub", report["telemetry_hub"])
    _sec("retention (RL-5)", report["retention"])
    # .get: tolerate pre-RL-14 report dicts (older JSON consumers / fixtures).
    _sec("quarantine (RL-14)", report.get("quarantine", {"status": "unknown", "detail": ""}))
    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rl-doctor",
        description=(
            "Read-only RL retrieval health diagnostic (v0.2.73 RL-12). "
            "The single mutating exception is --prune (v0.2.75 NEW-2)."
        ),
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument(
        "--project-root",
        default=None,
        help="override project root (default: CLAUDE_PROJECT_DIR → KG_BASE_DIR → cwd)",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help=(
            "run ONE rl_events retention pass now (bypasses the hourly "
            "throttle). The only mutating flag on this otherwise read-only "
            "tool — explicit trigger for opted-out users / freshly-tightened "
            "retention bounds (v0.2.75 NEW-2). Covers the rows of EVERY "
            "project on this machine, with the retention settings of the shell "
            "it runs in: with RL_EVENTS_RETENTION_DISABLED set there, it does nothing."
        ),
    )
    args = parser.parse_args(argv)

    project_root = _resolve_project_root(args.project_root)
    report = run_diagnostics(project_root)

    if args.prune:
        report["prune_run"] = _run_prune_now()

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(format_human(report))
        if args.prune:
            pr = report["prune_run"]
            print(
                f"\n[prune (--prune)] ran={pr.get('ran')} "
                f"deleted={pr.get('deleted')} skipped={pr.get('skipped')} "
                f"reason={pr.get('reason')}"
            )

    return 0 if report["healthy"] else 1


def _run_prune_now() -> Dict[str, Any]:
    """NEW-2 (v0.2.75): one forced retention pass. Same single home as the
    automatic drivers (``rl_retention.maybe_run_retention``) — the
    in-flight-citation floor and the no-bounds no-op guard apply identically.
    The whole machine, every project's rows: a person's explicit request, where
    an automatic pass without a known project takes the unowned rows only.
    Soft-fails to a status dict; never raises."""
    try:
        from claude_mcp_servers.rl_client.rl_retention import maybe_run_retention
    except Exception as exc:  # noqa: BLE001
        return {"ran": False, "skipped": "import_failed", "deleted": None, "reason": str(exc)}
    try:
        return maybe_run_retention(force=True, scope="all")
    except Exception as exc:  # noqa: BLE001
        return {"ran": False, "skipped": "prune_error", "deleted": None, "reason": str(exc)}


if __name__ == "__main__":
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    raise SystemExit(main())
