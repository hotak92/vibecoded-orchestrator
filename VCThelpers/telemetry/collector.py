# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Collection layer for telemetry events.

Every `collect_*` helper:
    - checks the telemetry feature flag (VIBECODED_TELEMETRY env + consent),
    - builds a TelemetryEvent with scrubbed payload,
    - enqueues it to the local SQLite queue.

`enqueue_event` is the ONE way an event enters the queue: it wraps the
payload in the envelope the /telemetry edge function requires (machine
hash, orchestrator / OS / Python versions). The collect_* helpers and the
RL writer (claude_mcp_servers/rl_client/telemetry_writer.py) both call it.

No collector spawns threads or does network I/O. Uploads run from the
Stop hook session-stop-telemetry-upload.sh/.ps1 (`python -m
VCThelpers.telemetry`, see uploader.main).
"""
from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import hmac
import logging
import os
import platform
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

log = logging.getLogger(__name__)

# Local imports — kept at module level but used behind feature checks so
# import cost is negligible for telemetry-disabled runs.
from .consent import category_granted, install_salt  # noqa: E402 — deliberate, see comment above
from .queue import get_queue  # noqa: E402 — deliberate, see comment above

# ---- version ------------------------------------------------------------

try:
    # If a top-level version module exists, use it. Otherwise fall back.
    from VCThelpers import __version__ as _COMMERCIAL_VERSION  # type: ignore[attr-defined]
except Exception:  # pragma: no cover - optional attribute
    _COMMERCIAL_VERSION = None


@functools.lru_cache(maxsize=1)
def _pyproject_semver() -> Optional[str]:
    """The release version via the ONE version resolver (vco_lib.vco_version).

    VCThelpers has no ``__version__``, so before v0.2.111 every envelope said
    ``0.0.0-dev``. Cached: resolved once per process. None when vco_lib is not
    importable or the version is unknown.
    """
    try:
        from vco_lib.vco_version import resolve
    except Exception:  # noqa: BLE001 — the version is best-effort, never fatal
        return None
    return resolve(Path(__file__).resolve().parents[2]).semver


def _orchestrator_version() -> str:
    if _COMMERCIAL_VERSION:
        return str(_COMMERCIAL_VERSION)
    return _pyproject_semver() or os.environ.get("VIBECODED_VERSION", "0.0.0-dev")


# ---- event schema -------------------------------------------------------


@dataclass
class TelemetryEvent:
    """Schema for every event enqueued by a collect_* helper.

    Fields not relevant to a given event_type are simply left empty / None.
    The uploader serializes the `payload` dict; the outer fields
    (event_type, timestamp, orchestrator_version, etc.) are promoted to
    columns server-side for indexing.
    """
    event_type: str
    payload: Dict[str, Any]
    timestamp: str = field(default_factory=lambda: _dt.datetime.now(_dt.timezone.utc).isoformat())
    machine_hash: str = ""
    orchestrator_version: str = ""
    os_name: str = ""
    os_version: str = ""
    python_version: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---- feature flag -------------------------------------------------------


def environment_allows() -> bool:
    """The process-environment half of the master switch rule, from its one
    home (``vco_lib.telemetry_switch.environ_allows``): on only when
    ``VCT_TELEMETRY`` or its alias ``VIBECODED_TELEMETRY`` says on and
    neither says off. Off when vco_lib cannot be imported (fail closed).
    The uploader's ``_disabled()`` uses it too."""
    try:
        from vco_lib.telemetry_switch import environ_allows
    except Exception:  # noqa: BLE001 — no resolver, no telemetry
        return False
    return environ_allows()


def telemetry_enabled(category: Optional[str] = None) -> bool:
    """Return True if telemetry is enabled globally (and for this category).

    Default-OFF policy (README: "no telemetry unless you opt in"): the
    process environment must turn it on (:func:`environment_allows` — an
    explicit off in either variable wins, unset is off). No category given:
    that is all. Category given: also its consent in ~/.vibecoded/config.json
    (consent.category_granted).

    The installer asks about telemetry with the default answer No and writes
    ``VCT_TELEMETRY=false`` to the orchestrator's .env unless the user opts in.
    """
    if not environment_allows():
        return False
    if category is None:
        return True
    return category_granted(category)


# ---- PII scrubbing ------------------------------------------------------

# Run all patterns over every collected string. Order matters: scrub paths
# before emails (usernames may appear inside both).

_USER_HOME_PATTERN = re.compile(
    r"(?P<prefix>/home/|/Users/|C:\\Users\\|/root/)([^/\\\s]+)",
    re.IGNORECASE,
)
_EMAIL_PATTERN = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
# Common tokens: GitHub PAT, OpenAI, Anthropic, generic bearer + jwt.
_TOKEN_PATTERNS = [
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9\-_]{20,}"),
    re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),  # Slack
    re.compile(r"\bey[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}"),  # JWT
    re.compile(r"(?i)(?:bearer\s+)[A-Za-z0-9\-_\.=]{16,}"),
]
# IPv4 and IPv6.
_IPV4_PATTERN = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_PATTERN = re.compile(r"\b(?:[A-Fa-f0-9]{1,4}:){2,7}[A-Fa-f0-9]{1,4}\b")

_MAX_ARGS_LEN = 500


def _scrub_pii(text: str) -> str:
    """Replace common PII/secret patterns with redaction markers.

    Never raises. Input that isn't a str is coerced via str().
    """
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = str(text)
        except Exception:
            return "<redacted>"

    # 1. User-home paths → /home/<user>/ etc.
    text = _USER_HOME_PATTERN.sub(r"\g<prefix><user>", text)
    # 2. Emails.
    text = _EMAIL_PATTERN.sub("<email>", text)
    # 3. Tokens (check each pattern in order).
    for pat in _TOKEN_PATTERNS:
        text = pat.sub("<token>", text)
    # 4. IPs.
    text = _IPV4_PATTERN.sub("<ip>", text)
    text = _IPV6_PATTERN.sub("<ip>", text)
    return text


def _scrub_args(args: Any, max_len: int = _MAX_ARGS_LEN) -> str:
    """Summarize tool args into a scrubbed, length-limited string.

    Accepts dicts, lists, strings, or anything stringifiable. Structural
    details (keys) survive; values get scrubbed and the whole thing is
    truncated.
    """
    try:
        if isinstance(args, dict):
            # Keep keys (non-sensitive structural info) but scrub values.
            parts = []
            for k, v in args.items():
                parts.append(f"{k}={_scrub_pii(str(v))}")
            out = ", ".join(parts)
        elif isinstance(args, (list, tuple)):
            out = ", ".join(_scrub_pii(str(x)) for x in args)
        else:
            out = _scrub_pii(str(args))
    except Exception:
        return "<redacted>"
    if len(out) > max_len:
        out = out[: max_len - 3] + "..."
    return out


def _hash_session_id(session_id: str) -> str:
    """Stable sha256 hash of a session id. Never logs the raw value."""
    if not session_id:
        return ""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


# ---- common event envelope ---------------------------------------------


@functools.lru_cache(maxsize=1)
def _machine_hash() -> str:
    """A KEYED hash of the network hardware address (``uuid.getnode()``):
    ``HMAC-SHA256(install salt, address)``.

    The salt is 32 random bytes generated once per install and kept in
    ``~/.vibecoded/config.json`` (consent.install_salt); it is never
    uploaded. So the hash is stable per install, but the address cannot be
    recovered by enumerating hardware addresses (a bare SHA-256 of a 48-bit
    address can be — until v0.2.111 this was one), and no telemetry row can be
    joined to a licence activation (the licence validator hashes the platform
    host id, VCThelpers/license/validator.py::_machine_id_hash). Changing it
    is a privacy decision, not a refactor.
    """
    node = uuid.getnode()
    return hmac.new(install_salt(), node.to_bytes(8, "big"), hashlib.sha256).hexdigest()


def _envelope(event_type: str, payload: Dict[str, Any]) -> TelemetryEvent:
    return TelemetryEvent(
        event_type=event_type,
        payload=payload,
        machine_hash=_machine_hash(),
        orchestrator_version=_orchestrator_version(),
        os_name=platform.system() or "",
        os_version=platform.release() or "",
        python_version=platform.python_version() or "",
    )


def _enqueue(event: TelemetryEvent) -> bool:
    try:
        q = get_queue()
        return q.enqueue(event.event_type, event.to_dict())
    except Exception as e:
        log.debug("Telemetry enqueue error: %s", e)
        return False


# The consent category of every event type a client queues. Only an event of
# an opt-in category (consent.OPTIN_CATEGORIES) is ever uploaded, so both
# switches are needed by construction: None (session_start) is never
# uploadable — the uploader removes such a row with a warning. The uploader
# re-checks the category before sending, and withdrawing a category discards
# its queued events at once (discard_category_events); a type missing here is
# never sent. Keys must match KNOWN_EVENT_TYPES in
# launcher/supabase/functions/telemetry/index.ts (pinned by
# tests/test_telemetry_upload_e2e.py).
EVENT_CATEGORY: Dict[str, Optional[str]] = {
    "session_start": None,
    "rl_retrieval": "rl_data",
    "rl_citations": "rl_data",
    "qlearning_routing": "routing_data",
    "instinct_event": "instinct_data",
    "hardware": "hardware",
}


def discard_category_events(category: str) -> int:
    """Delete every queued, not yet uploaded event of ``category`` — called
    when its consent is withdrawn (consent.set_categories). Returns the count."""
    types = [t for t, c in EVENT_CATEGORY.items() if c == category]
    removed = get_queue().remove_event_types(types)
    if removed:
        log.warning(
            "telemetry: consent %r withdrawn; discarded %d queued event(s) unsent",
            category, removed,
        )
    return removed


def enqueue_event(event_type: str, payload: Dict[str, Any]) -> bool:
    """Queue ``payload`` as a ``event_type`` event, wrapped in the envelope.

    The envelope is attached HERE, at enqueue, so the queue holds exactly
    what the uploader sends (the dashboard and ``vct-cli telemetry pending``
    show the real wire shape) and the uploader never computes a machine hash
    itself. Callers gate on consent BEFORE calling; this function does not.
    The event type must be in KNOWN_EVENT_TYPES of
    launcher/supabase/functions/telemetry/index.ts or the server drops it
    (pinned by tests/test_telemetry_upload_e2e.py).
    """
    return _enqueue(_envelope(event_type, payload))


# ---- always-on ---------------------------------------------------------


def collect_session_start(
    *,
    license_valid: Optional[bool] = None,
    license_tier: Optional[str] = None,
    session_id: Optional[str] = None,
) -> bool:
    """Session heartbeat, kept LOCAL: nothing calls it, and an event of no
    opt-in category is never uploaded (EVENT_CATEGORY — the uploader removes
    it with a warning).

    Collects: OS, Python, orchestrator version, machine hash, license
    validation status (NOT the key itself), and a hashed session id.
    Respects VCT_TELEMETRY (environment_allows).
    """
    if not telemetry_enabled():
        return False

    payload: Dict[str, Any] = {
        "license_valid": bool(license_valid) if license_valid is not None else None,
        "license_tier": license_tier or "",
        "session_id_hash": _hash_session_id(session_id or ""),
        "started_at": time.time(),
    }
    return enqueue_event("session_start", payload)


# ---- opt-in: RL retrieval ----------------------------------------------


def _round_vec(vec: Sequence[float], ndigits: int = 4) -> List[float]:
    try:
        return [round(float(x), ndigits) for x in vec]
    except (TypeError, ValueError):
        return []


def collect_rl_retrieval(
    query_emb: Sequence[float],
    node_embs: Sequence[Sequence[float]],
    scores: Sequence[float],
    latency_ms: float,
    *,
    result_count: Optional[int] = None,
) -> bool:
    """Opt-in: RL retrieval training data.

    Collects embeddings (rounded to 4 decimals) + similarity scores +
    latency. Never any query text, code, or file paths.
    """
    if not telemetry_enabled("rl_data"):
        return False

    try:
        q = _round_vec(query_emb)
        nodes = [_round_vec(v) for v in node_embs]
        sc = [round(float(s), 6) for s in scores]
    except Exception as e:
        log.debug("RL retrieval scrub failed: %s", e)
        return False

    payload = {
        "query_embedding": q,
        "node_embeddings": nodes,
        "scores": sc,
        "result_count": int(result_count if result_count is not None else len(nodes)),
        "latency_ms": float(latency_ms),
    }
    return enqueue_event("rl_retrieval", payload)


# ---- opt-in: Q-learning routing ----------------------------------------


def collect_qlearning_routing(
    *,
    task_type: str,
    chosen_agent: str,
    outcome: str,
    reward_signal: float,
    model_tier: str,
    available_agents: Optional[Sequence[str]] = None,
    agent_load: Optional[Dict[str, float]] = None,
    task_complexity_estimate: Optional[float] = None,
    routing_latency_ms: Optional[float] = None,
    fallback_used: bool = False,
) -> bool:
    """Opt-in: routing decision metadata.

    Generous metadata intended as training data for a future routing NN.
    Strings (task_type, chosen_agent, outcome, model_tier) are not scrubbed
    — callers are expected to pass enum-like labels, not user content.
    If you need to pass free text, scrub it first.
    """
    if not telemetry_enabled("routing_data"):
        return False

    payload = {
        "task_type": str(task_type),
        "chosen_agent": str(chosen_agent),
        "outcome": str(outcome),
        "reward_signal": float(reward_signal),
        "model_tier": str(model_tier),
        "available_agents": [str(a) for a in (available_agents or [])],
        "agent_load": {str(k): float(v) for k, v in (agent_load or {}).items()},
        "task_complexity_estimate": (
            float(task_complexity_estimate) if task_complexity_estimate is not None else None
        ),
        "routing_latency_ms": (
            float(routing_latency_ms) if routing_latency_ms is not None else None
        ),
        "fallback_used": bool(fallback_used),
    }
    return enqueue_event("qlearning_routing", payload)


# ---- opt-in: Instinct pipeline -----------------------------------------


def collect_instinct_event(
    *,
    tool_name: str,
    args: Any,
    outcome: str,
    session_id: Optional[str] = None,
    duration_ms: Optional[float] = None,
) -> bool:
    """Opt-in: tool-use behavioral event.

    `args` is summarized + scrubbed via _scrub_args (PII stripped,
    truncated to 500 chars). `tool_name` and `outcome` are passed through
    as-is — callers should use enum-like values.
    """
    if not telemetry_enabled("instinct_data"):
        return False

    payload = {
        "tool_name": str(tool_name),
        "args_summary": _scrub_args(args),
        "outcome": str(outcome),
        "session_id_hash": _hash_session_id(session_id or ""),
        "duration_ms": (float(duration_ms) if duration_ms is not None else None),
        "ts": time.time(),
    }
    return enqueue_event("instinct_event", payload)


# ---- opt-in: Hardware --------------------------------------------------


def collect_hardware(*, force: bool = False) -> bool:
    """Opt-in: hardware profile snapshot.

    Runs at most once per week via hardware.detect_hardware cache unless
    `force=True`. Pairs well with execution-time events (enqueued
    separately by the caller — this function just stores the profile).
    """
    if not telemetry_enabled("hardware"):
        return False

    try:
        from .hardware import detect_hardware
        data = detect_hardware(use_cache=not force)
    except Exception as e:
        log.debug("Hardware probe failed: %s", e)
        return False

    # "hardware" (was "hardware_profile" until v0.2.111): the name the
    # /telemetry function's allow-list carries — any other name is dropped.
    return enqueue_event("hardware", {"hardware": data})
