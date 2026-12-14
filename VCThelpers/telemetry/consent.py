# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Per-category telemetry consent: ``~/.vibecoded/config.json``.

The file holds one boolean per opt-in category (``rl_data``, ...), the time
each GRANTED category was last granted (``granted_at_by_category``, epoch
seconds), and the per-install salt of the telemetry machine hash
(``machine_hash_salt``). Python and the launcher read the same file;
:func:`set_categories` is the one writer of the category flags (the
launcher's toggles reach it through ``python -m VCThelpers.telemetry consent``,
``services::vco_lib_bridge::telemetry_consent``).

A category's grant time bounds what may be uploaded: the uploader never sends
an event queued before its category's CURRENT grant, so a withdraw + re-grant
(or a backlog queued while telemetry was off before a re-grant) never sends
the older events. A category granted before v0.2.111, when no grant time was
kept, counts as granted from the start (:func:`category_grant_times`): no
v0.2.111 event can predate a withdrawal under such a grant, and the rows queued
before v0.2.111 are never uploaded anyway (they lack the envelope).

The live consent surfaces are the installer's telemetry question and the
launcher's Preferences / Telemetry page. :func:`prompt_consent_if_needed`
is an older terminal prompt that nothing calls.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

log = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".vibecoded"
CONFIG_FILE = CONFIG_DIR / "config.json"

CONSENT_VERSION = "1.0"

# Categories beyond the always-on baseline.
OPTIN_CATEGORIES = ("rl_data", "routing_data", "instinct_data", "hardware")

#: ``{category: epoch seconds}`` — when each granted category was last granted.
GRANTED_AT_KEY = "granted_at_by_category"
#: Hex of the per-install random salt of the telemetry machine hash
#: (collector._machine_hash). Generated once; never uploaded.
SALT_KEY = "machine_hash_salt"
_SALT_BYTES = 32

# RL-16 (v0.2.75): the rl_data line is deliberately verbose. The previous
# copy ("embeddings + similarity, no code/text") implied embeddings carry
# no content — they are mathematically derived from your text, and
# approximate content reconstruction from embeddings is possible in
# principle (inversion attacks are published literature). Consent copy
# must not undersell that; raw text itself is never uploaded.
# v0.2.111: uploads are real, so the copy lists everything an uploaded event
# carries — the same list as the installer question, Preferences, README and
# docs/TELEMETRY.md (the one full description of the data).
_PROMPT_TEXT = """\
VibeCoded Tools can upload usage data to help improve it. Nothing is sent
unless telemetry is on (the installer asks, default off; the launcher's
Preferences -> Privacy turns it on or off) AND you accept below.

Every uploaded event carries a keyed hash of a hardware identifier (salted
per install, so it cannot be traced back to the hardware or matched with a
licence activation) and your OS, Python and VibeCoded Tools versions.

Opt-in items:
  - RL training data. Per knowledge-graph search: the query embedding,
    the titles, embeddings and scores of the entries found, the project
    name, session and task ids and the query length. Per answer: the
    cited titles, the answer-chunk embeddings and an unsalted hash of
    each answer chunk. Embeddings are derived from your text and
    approximate reconstruction is possible in principle. Query and answer
    TEXT is never uploaded, and code searches are never uploaded.
  - Hardware specs (CPU, RAM, GPU)
  - Routing decisions metadata (agent selection, outcomes)
  - Tool usage patterns (tool names + timing, no content)
  (Today only the RL training data is recorded.)

Full details: docs/TELEMETRY.md and vibecodedtools.com/privacy
Opt out entirely: turn Telemetry off in the launcher (Preferences -> Privacy)

Accept opt-in items? [y/N]: """


def _default_consent(accept_optin: bool) -> Dict[str, Any]:
    """Build a consent record with all opt-in flags set to `accept_optin`."""
    return {
        "consent_version": CONSENT_VERSION,
        "granted_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "always_on": True,
        **{cat: bool(accept_optin) for cat in OPTIN_CATEGORIES},
    }


def _read_raw() -> Dict[str, Any]:
    """The file's JSON object as stored; ``{}`` when missing or unreadable."""
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.debug("Could not read consent file: %s", e)
        return {}
    return data if isinstance(data, dict) else {}


def load_consent() -> Dict[str, Any]:
    """Load consent flags from ~/.vibecoded/config.json.

    Returns a dict with always_on=True and all opt-in flags defaulting to
    False if the file is missing or unreadable. Never raises.
    """
    # Backfill missing keys with conservative defaults.
    merged = _default_consent(accept_optin=False)
    merged.update(_read_raw())
    return merged


def _write_raw(data: Dict[str, Any]) -> None:
    """Replace the file with ``data``: a same-directory temp file and an
    atomic rename, so a concurrent reader never sees half a file. Raises
    ``OSError``."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONFIG_DIR, prefix=".config.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        os.replace(tmp, CONFIG_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save_consent(consent: Dict[str, Any]) -> None:
    """:func:`_write_raw` for the best-effort writes (a failure is logged)."""
    try:
        _write_raw(consent)
    except OSError as e:
        log.debug("Could not save consent file: %s", e)


def _grant_times(data: Mapping[str, Any]) -> Dict[str, float]:
    raw = data.get(GRANTED_AT_KEY)
    if not isinstance(raw, dict):
        return {}
    return {
        k: float(v) for k, v in raw.items()
        if k in OPTIN_CATEGORIES and isinstance(v, (int, float)) and not isinstance(v, bool)
    }


def category_grant_times() -> Dict[str, float]:
    """{category: epoch seconds} of every GRANTED category's current grant.

    A granted category with no recorded time was granted before v0.2.111 kept
    times, and has not been withdrawn since (a v0.2.111 re-grant records its
    time): it counts as granted from the start (``0.0``), and nothing is
    written on a read. Stamping it "now" at the first read would discard every
    event queued up to that read (found by the live end-to-end check,
    2026-12-14). Never raises.
    """
    data = _read_raw()
    times = _grant_times(data)
    return {
        c: times.get(c, 0.0)
        for c in OPTIN_CATEGORIES if data.get(c) is True
    }


def category_granted(category: str) -> bool:
    """Whether ``category`` is granted (a pre-v0.2.111 grant counts from the
    start — see :func:`category_grant_times`)."""
    return category in category_grant_times()


def set_categories(flags: Mapping[str, bool]) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Grant or withdraw opt-in categories — the ONE writer of the flags.

    ``flags`` maps categories to the wanted state; categories it does not name
    keep theirs. A category turned ON from off gets a new grant time (now); one
    already on keeps its time. A category turned OFF loses its grant time and
    its queued events are discarded AT ONCE (whatever state it was in before),
    so nothing it queued can be uploaded later. Every other key of the file
    (the machine-hash salt, the launcher's fields) is kept.

    Returns ``(the consent as load_consent now reads it, {category: events
    discarded})``. Raises ``ValueError`` for an unknown category.
    """
    unknown = sorted(set(flags) - set(OPTIN_CATEGORIES))
    if unknown:
        raise ValueError(f"unknown consent categories: {', '.join(unknown)}")
    data = _read_raw()
    times = _grant_times(data)
    now = time.time()
    withdrawn = []
    for category, on in flags.items():
        if on:
            if data.get(category) is not True or category not in times:
                times[category] = now
            data[category] = True
        else:
            data[category] = False
            times.pop(category, None)
            withdrawn.append(category)
    data[GRANTED_AT_KEY] = times
    data["consent_version"] = CONSENT_VERSION
    data["always_on"] = True
    data.setdefault("granted_at", _dt.datetime.now(_dt.timezone.utc).isoformat())
    _write_raw(data)
    discarded: Dict[str, int] = {}
    if withdrawn:
        # Lazy: the collector imports this module.
        from .collector import discard_category_events

        for category in withdrawn:
            discarded[category] = discard_category_events(category)
    return load_consent(), discarded


def install_salt() -> bytes:
    """The per-install salt of the telemetry machine hash, created on first
    use (32 random bytes, stored hex in the consent file). Never uploaded."""
    data = _read_raw()
    value = data.get(SALT_KEY)
    if isinstance(value, str):
        try:
            salt = bytes.fromhex(value)
        except ValueError:
            salt = b""
        if len(salt) == _SALT_BYTES:
            return salt
    salt = secrets.token_bytes(_SALT_BYTES)
    data[SALT_KEY] = salt.hex()
    _save_consent(data)
    # Two first uses racing: the salt that reached the file is the install's.
    stored = _read_raw().get(SALT_KEY)
    if isinstance(stored, str) and stored != salt.hex():
        try:
            return bytes.fromhex(stored)
        except ValueError:
            pass
    return salt


def _stdin_is_interactive() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def prompt_consent_if_needed(*, force: bool = False) -> Dict[str, Any]:
    """Prompt the user for opt-in consent on first launch.

    NOT a live consent surface: nothing calls it. The live ones are the
    installer's telemetry question and the launcher's Preferences / Telemetry
    page (which write through :func:`set_categories`).

    Behavior:
        - If VIBECODED_TELEMETRY=false → writes always-on-only consent and
          returns immediately (opt-in flags still False; collector will
          short-circuit anyway).
        - If config file already has current consent_version → returns it
          unchanged (no re-prompt) unless `force=True`.
        - If stdin is not a tty → writes always-on-only consent (no block).
        - Otherwise, print prompt and read one line. Only an answer of
          'y' / 'yes' accepts all; anything else — Enter included — declines.

    Returns the consent dict that was ultimately persisted.
    """
    # B7 (2026-05-01): VCT_TELEMETRY is canonical; VIBECODED_TELEMETRY is a
    # read-time alias kept for ~3 releases of back-compat. Prefer canonical.
    env_opt_out = (os.environ.get("VCT_TELEMETRY") or os.environ.get("VIBECODED_TELEMETRY", "")).strip().lower()
    if env_opt_out in ("false", "0", "no", "off"):
        consent, _ = set_categories({cat: False for cat in OPTIN_CATEGORIES})
        return consent

    existing = load_consent()
    if not force and existing.get("consent_version") == CONSENT_VERSION and CONFIG_FILE.exists():
        return existing

    if not _stdin_is_interactive():
        consent, _ = set_categories({cat: False for cat in OPTIN_CATEGORIES})
        log.debug("Non-interactive stdin — defaulting to always-on-only telemetry.")
        return consent

    try:
        print(_PROMPT_TEXT, end="", flush=True)
        answer = sys.stdin.readline().strip().lower()
    except (OSError, KeyboardInterrupt):
        answer = "n"

    accept = answer in ("y", "yes")
    consent, _ = set_categories({cat: accept for cat in OPTIN_CATEGORIES})

    if accept:
        print("Thanks — opt-in categories enabled. Turn them off in the launcher (Preferences -> Privacy).")
    else:
        print("OK — no opt-in data will be recorded for upload. Turn categories on in the launcher (Preferences -> Privacy).")
    return consent


def _main(argv: "Optional[list[str]]" = None) -> int:
    """``python -m VCThelpers.telemetry consent set --rl-data on|off ...`` —
    the launcher's consent toggles (``services::vco_lib_bridge::telemetry_consent``).
    One JSON object on stdout: ``{"ok": true, "consent": {...}, "discarded":
    {category: n}}``, or ``{"ok": false, "error": "set_failed", "message": ...}``
    with exit status 4."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m VCThelpers.telemetry consent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_set = sub.add_parser("set", help="grant or withdraw opt-in categories")
    for cat in OPTIN_CATEGORIES:
        p_set.add_argument("--" + cat.replace("_", "-"), dest=cat, choices=("on", "off"))
    args = parser.parse_args(argv)
    flags = {cat: getattr(args, cat) == "on" for cat in OPTIN_CATEGORIES if getattr(args, cat)}
    try:
        consent, discarded = set_categories(flags)
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": "set_failed", "message": str(exc)}))
        return 4
    public = {k: v for k, v in consent.items() if k != SALT_KEY}
    print(json.dumps({"ok": True, "consent": public, "discarded": discarded}))
    return 0
