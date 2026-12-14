# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Telemetry collection for VibeCoded Tools Orchestrator.

Principles:
    - Nothing is uploaded unless the master switch VCT_TELEMETRY is on (an
      explicit off anywhere wins) AND the event's opt-in category is
      consented in ~/.vibecoded/config.json (consent.set_categories, the
      launcher's toggles). An event of no opt-in category is never uploaded.
    - Events are queued locally (SQLite) and uploaded in batches, so
      collection never blocks the orchestrator or fails on network error.
    - What a payload may carry is decided where it is built (the collect_*
      helpers' named fields, PII-scrubbed where they take free text; the RL
      writer's upload payloads — no query or answer text, nothing from a code
      search). docs/TELEMETRY.md lists everything an upload carries.

Public entry points:
    collect_session_start()           — local session heartbeat (never uploaded)
    collect_rl_retrieval(...)         — opt-in: embedding similarity data
    collect_qlearning_routing(...)    — opt-in: routing decisions metadata
    collect_instinct_event(...)       — opt-in: tool-use behavioral data
    collect_hardware()                — opt-in: CPU/RAM/GPU profile

    prompt_consent_if_needed()        — old terminal consent prompt (no caller)
    python -m VCThelpers.telemetry consent set --rl-data on|off …
                                      — the launcher's consent toggles
    upload_pending(endpoint)          — upload one batch
    python -m VCThelpers.telemetry    — one-shot upload of the whole queue
                                        (the Stop hook session-stop-telemetry-upload)

    TelemetryEvent                    — event schema
    TelemetryQueue                    — local SQLite queue
"""
from __future__ import annotations

from .collector import (
    TelemetryEvent,
    collect_hardware,
    collect_instinct_event,
    collect_qlearning_routing,
    collect_rl_retrieval,
    collect_session_start,
    telemetry_enabled,
)
from .consent import load_consent, prompt_consent_if_needed
from .queue import TelemetryQueue, get_queue
from .uploader import UploadResult, upload_pending

__all__ = [
    "TelemetryEvent",
    "TelemetryQueue",
    "UploadResult",
    "collect_hardware",
    "collect_instinct_event",
    "collect_qlearning_routing",
    "collect_rl_retrieval",
    "collect_session_start",
    "get_queue",
    "load_consent",
    "prompt_consent_if_needed",
    "telemetry_enabled",
    "upload_pending",
]
