# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""First-launch consent flow for opt-in telemetry categories.

Consent is written to ~/.vibecoded/config.json and never re-prompted once
the version marker is present. Users can edit that file manually for
per-category granularity; the interactive prompt is binary (accept-all or
deny-all) to minimize friction.

Never blocks non-interactive runs (CI, cron, piped stdin) — defaults to
'always-on only' with no opt-in categories.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict

log = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".vibecoded"
CONFIG_FILE = CONFIG_DIR / "config.json"

CONSENT_VERSION = "1.0"

# Categories beyond the always-on baseline.
OPTIN_CATEGORIES = ("rl_data", "routing_data", "instinct_data", "hardware")

# RL-16 (v0.2.75): the rl_data line is deliberately verbose. The previous
# copy ("embeddings + similarity, no code/text") implied embeddings carry
# no content — they are mathematically derived from your text, and
# approximate content reconstruction from embeddings is possible in
# principle (inversion attacks are published literature). Consent copy
# must not undersell that; raw text itself is never uploaded.
# v0.2.111: uploads are real now, so the copy lists what an uploaded event
# actually carries (the envelope + the RL payload's titles, project name and
# ids) and drops the [ALWAYS] lines — nothing records those events, and
# nothing at all is sent without VCT_TELEMETRY. One description of the data:
# docs/TELEMETRY.md.
_PROMPT_TEXT = """\
VibeCoded Tools can upload usage data to help improve it. Nothing is sent
unless telemetry is on (the installer asks, default off; the launcher's
Preferences -> Privacy turns it on or off) AND you accept below.

Every uploaded event carries a hashed machine ID (SHA-256 of a network
hardware address) and your OS, Python and VibeCoded Tools versions.

Opt-in items:
  - RL training data: per search, the query embedding, the titles and
    embeddings of the knowledge-graph entries returned, their scores,
    which titles the reply cited, the project name and session ids
    (embeddings are mathematically derived from your text;
    approximate content reconstruction is possible in principle
    — raw query and answer text are never uploaded)
  - Hardware specs (CPU, RAM, GPU)
  - Routing decisions metadata (agent selection, outcomes)
  - Tool usage patterns (tool names + timing, no content)
  (Today only the RL training data is recorded.)

Full details: docs/TELEMETRY.md and vibecodedtools.com/privacy
Opt out entirely: turn Telemetry off in the launcher (Preferences -> Privacy)

Accept opt-in items? [Y/n]: """


def _default_consent(accept_optin: bool) -> Dict[str, Any]:
    """Build a consent record with all opt-in flags set to `accept_optin`."""
    return {
        "consent_version": CONSENT_VERSION,
        "granted_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "always_on": True,
        **{cat: bool(accept_optin) for cat in OPTIN_CATEGORIES},
    }


def load_consent() -> Dict[str, Any]:
    """Load consent flags from ~/.vibecoded/config.json.

    Returns a dict with always_on=True and all opt-in flags defaulting to
    False if the file is missing or unreadable. Never raises.
    """
    if not CONFIG_FILE.exists():
        return _default_consent(accept_optin=False)
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        log.debug("Could not read consent file: %s", e)
        return _default_consent(accept_optin=False)

    # Backfill missing keys with conservative defaults.
    merged = _default_consent(accept_optin=False)
    for k, v in data.items():
        merged[k] = v
    return merged


def _save_consent(consent: Dict[str, Any]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with CONFIG_FILE.open("w", encoding="utf-8") as fh:
            json.dump(consent, fh, indent=2, sort_keys=True)
    except OSError as e:
        log.debug("Could not save consent file: %s", e)


def _stdin_is_interactive() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def prompt_consent_if_needed(*, force: bool = False) -> Dict[str, Any]:
    """Prompt the user for opt-in consent on first launch.

    Behavior:
        - If VIBECODED_TELEMETRY=false → writes always-on-only consent and
          returns immediately (opt-in flags still False; collector will
          short-circuit anyway).
        - If config file already has current consent_version → returns it
          unchanged (no re-prompt) unless `force=True`.
        - If stdin is not a tty → writes always-on-only consent (no block).
        - Otherwise, print prompt and read one line. Any answer starting
          with 'y' (or empty / Enter) is treated as accept-all; 'n' as
          deny-all. Invalid input defaults to deny-all.

    Returns the consent dict that was ultimately persisted.
    """
    # B7 (2026-05-01): VCT_TELEMETRY is canonical; VIBECODED_TELEMETRY is a
    # read-time alias kept for ~3 releases of back-compat. Prefer canonical.
    env_opt_out = (os.environ.get("VCT_TELEMETRY") or os.environ.get("VIBECODED_TELEMETRY", "")).strip().lower()
    if env_opt_out in ("false", "0", "no", "off"):
        consent = _default_consent(accept_optin=False)
        _save_consent(consent)
        return consent

    existing = load_consent()
    if not force and existing.get("consent_version") == CONSENT_VERSION and CONFIG_FILE.exists():
        return existing

    if not _stdin_is_interactive():
        consent = _default_consent(accept_optin=False)
        _save_consent(consent)
        log.debug("Non-interactive stdin — defaulting to always-on-only telemetry.")
        return consent

    try:
        print(_PROMPT_TEXT, end="", flush=True)
        answer = sys.stdin.readline().strip().lower()
    except (OSError, KeyboardInterrupt):
        answer = "n"

    accept = answer in ("", "y", "yes")
    consent = _default_consent(accept_optin=accept)
    _save_consent(consent)

    if accept:
        print("Thanks — opt-in categories enabled. Edit ~/.vibecoded/config.json to change.")
    else:
        print("OK — no opt-in data will be recorded for upload. Edit ~/.vibecoded/config.json to change.")
    return consent
