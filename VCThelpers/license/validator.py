# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""License validation + feature gating for VibeCoded Tools Orchestrator.

Reads (in priority order, first match wins):
    VIBECODED_TIER         — free | pro | mao | enterprise (default: free)
                             Setting this to 'free' forces free tier; any other
                             value is ignored (we never trust env-var-claimed
                             paid tiers without a validated key).
    VIBECODED_LICENSE_KEY  — 36-char UUID. Set by the launcher after
                             activation, or by tooling/tests directly.
    ~/.vct-secrets/shared/license_key  — fallback file (chmod 600, plain UUID,
                             no trailing whitespace). Used by headless installs
                             where the launcher hasn't run. Legacy flat layout
                             ~/.vct-secrets/license_key is still honored as a
                             fallback for backward compat.
    VIBECODED_LICENSE_URL  — Supabase /validate-tier edge function URL.
                             Defaults to the production deployment.

Grace period:
    If the last successful remote validation was more than 3 days ago and we
    cannot reach the validation endpoint, the tier is degraded to 'free' and
    a human-readable message is written to ~/.vibecoded/license_status.txt.
    Nothing breaks — free-tier functionality continues to work.

Public API:
    get_tier(force_refresh=False) -> Tier
    require_tier(min_tier) -> bool
    feature_enabled(feature) -> bool
    validate_license(key=None) -> LicenseResult
    license_status() -> dict   # for CLI / launcher introspection

Network policy:
    Fail-OPEN to free tier on any transport failure. Never block startup,
    never raise. The Supabase edge function is the single source of truth
    for tier mapping; the orchestrator only knows {free, pro, mao,
    enterprise}.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

log = logging.getLogger(__name__)

Tier = Literal["free", "pro", "mao", "enterprise", "admin"]
# Bug 33: `admin` is a server-classified tier (not present in any
# public variant map). Treated as a strict superset of `enterprise`
# for feature-gate purposes. Validation goes through the same
# Supabase /validate-tier edge function as every other tier — there
# is no env-var bypass and no local signature-verification shortcut.
# A patched client can self-claim `tier=admin` locally, but every
# server-gated capability (paid module artifact downloads, signed-URL
# gateway) re-validates against the JWT issued by validate-tier, so
# self-claimed admin yields nothing the AGPL source doesn't already.
TIER_ORDER: dict[Tier, int] = {
    "free": 0,
    "pro": 1,
    "mao": 2,
    "enterprise": 3,
    "admin": 4,
}

# Features gated per tier. Order: most-restrictive tier that unlocks it.
#
# v0.2.54: `watermark_disabled` was REMOVED. The watermark concept never
# shipped a consumer — the launcher wrote a `VCT_WATERMARK` env value
# nothing read, and no code path ever called
# `feature_enabled("watermark_disabled")`. Gating a feature that doesn't
# exist only misled the tier table.
TIER_FEATURES: dict[str, Tier] = {
    "knowledge_graph": "free",
    "code_graph": "free",
    "hooks": "free",
    "hybrid_search": "free",
    # v0.2.106: `rl_retrieval` (was "pro") REMOVED — owner ruling 2026-11-11,
    # "the RL reranker is no more paid": it ships in the public repository and
    # every install may use it. Its remaining gates are the RL scoring lock
    # (`vco_lib/rl_scoring_lock.toml`) and the per-project module toggle.
    "curated_agent_packs": "pro",
    "multi_agent_orchestration": "mao",
    "soc2_compliance": "enterprise",
    "priority_support": "enterprise",
}

GRACE_PERIOD_SECONDS = 3 * 24 * 3600  # 3 days
CACHE_DIR = Path.home() / ".vibecoded"
CACHE_FILE = CACHE_DIR / "license_cache.json"
STATUS_FILE = CACHE_DIR / "license_status.txt"

# Fallback license-key location for headless installs (no launcher).
# Convention: same dir as other VCT secrets, file named `license_key`,
# chmod 600, contains only the UUID (no JSON, no trailing newline matters —
# we strip it).
#
# Phase 1 layout (preferred): ~/.vct-secrets/shared/license_key
# Legacy flat layout (fallback): ~/.vct-secrets/license_key
KEY_FILE_SHARED = Path.home() / ".vct-secrets" / "shared" / "license_key"
KEY_FILE_FLAT = Path.home() / ".vct-secrets" / "license_key"
# Back-compat export for any external code that imported KEY_FILE directly:
KEY_FILE = KEY_FILE_FLAT


@dataclass
class LicenseResult:
    tier: Tier
    valid: bool
    # ISO 8601 string from LS (e.g. "2027-04-18T00:00:00.000Z") or None for lifetime.
    # Kept as a string because we don't need arithmetic on it — just display.
    expires_at: Optional[str] = None
    last_validated_at: Optional[float] = None  # epoch seconds
    message: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "LicenseResult":
        return cls(**json.loads(raw))


# ─────────────────────────────────────────────────────────────────────────────
# v0.2.36: platform-stable machine identifier.
# ─────────────────────────────────────────────────────────────────────────────
#
# SUPERSEDES the MAC-based `uuid.getnode()` design used through v0.2.35.
# The previous algorithm hashed the 8-byte big-endian MAC address, which
# had three structural problems on laptops (the dominant 3rd-party user
# environment):
#
#   1. NICs come and go. Wi-Fi can power-save off, USB Ethernet can be
#      unplugged, docks swap adapter enumeration. Every event changed the
#      MAC the algorithm picked → every event broke machine binding.
#   2. `uuid.getnode()` (Python) and `mac_address::get_mac_address()`
#      (Rust) didn't always pick the SAME NIC on the same machine —
#      observed on a Win11 laptop with 2 NICs (Python picked USB
#      Ethernet, Rust picked Wi-Fi → different hashes → mismatch).
#   3. Hardware repairs / mainboard swaps that replaced the integrated
#      NIC looked identical to a brand-new machine, forcing manual
#      rebind for what is functionally the same install.
#
# The new algorithm reads a platform-stable host identifier the OS itself
# provides — set at install, survives NIC changes, survives motherboard
# repairs (on Windows; registry-resident), language-agnostic:
#
#   * Windows: HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid
#              (REG_SZ GUID set by Windows at install)
#   * macOS:   IOPlatformUUID from `ioreg -rd1 -c IOPlatformExpertDevice`
#   * Linux:   /etc/machine-id (systemd) → /var/lib/dbus/machine-id
#              fallback for non-systemd / pre-systemd hosts
#
# Wire format unchanged: sha256(<id-utf8>) → 64-char lowercase hex. The
# `/validate-tier` endpoint only sees the string, so this change is
# transparent server-side. The Rust mirror at
# `launcher/src-tauri/src/commands/licensing.rs::machine_id_hash` ships
# the SAME algorithm so both sides of the IPC boundary keep producing
# the same hash for the same machine.
#
# BREAKING for admin-tier users: existing Vault entries' bound
# `machine_id_hash` values were derived from MAC, so they're stale after
# upgrade → `machine_mismatch` until the admin uses the launcher's
# "Rebind to this machine" button (Agent S, v0.2.36) to write the new
# hash. Free / Pro / MAO / Enterprise users are not affected — LS
# instance binding is idempotent per `instance_name`.

# Test-only override env var. Setting this pins the input to a known
# value across OSes — used by tests and by support engineers to
# reproduce a user's hash without copying their actual platform host id
# (which would be a privacy leak). Production code MUST NOT set this.
_MACHINE_ID_OVERRIDE_ENV = "VCT_MACHINE_ID_OVERRIDE"


def _read_linux_machine_id() -> Optional[str]:
    """Read /etc/machine-id with /var/lib/dbus/machine-id fallback."""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            data = Path(path).read_text().strip()
            if data:
                return data
        except (OSError, UnicodeDecodeError):
            continue
    return None


def _read_macos_platform_uuid() -> Optional[str]:
    """Read IOPlatformUUID by shelling out to `ioreg`.

    `ioreg` is part of the macOS base system on every version we support;
    shelling out avoids a PyObjC / ctypes IOKit binding. Timeout is short
    because this is on the launcher hot path.
    """
    try:
        proc = subprocess.run(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=5,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        # Format we look for:  "IOPlatformUUID" = "ABC-DEF-...-XYZ"
        if '"IOPlatformUUID"' not in line:
            continue
        # Split on `=`, strip whitespace and surrounding double-quotes.
        parts = line.split("=", 1)
        if len(parts) != 2:
            continue
        candidate = parts[1].strip().strip('"').strip()
        if candidate:
            return candidate
    return None


def _read_windows_machine_guid() -> Optional[str]:
    """Read HKLM\\SOFTWARE\\Microsoft\\Cryptography\\MachineGuid.

    REG_SZ value set by Windows at install (GUID string). Survives NIC
    changes, user-account changes, and motherboard replacement (it's
    registry-resident, not hardware-derived). Only an OS reinstall or
    explicit registry edit changes it.
    """
    try:
        import winreg  # stdlib on Windows; ImportError on other OSes.
    except ImportError:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
    except OSError:
        return None
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def _read_platform_host_id() -> Optional[str]:
    """Return the raw platform-stable host identifier (or None on
    pathological hosts).

    Test override (`VCT_MACHINE_ID_OVERRIDE`) always wins — empty string
    treated as "not set" so a stray `export VCT_MACHINE_ID_OVERRIDE=`
    doesn't silently change every machine to sha256("").
    """
    override = os.environ.get(_MACHINE_ID_OVERRIDE_ENV, "")
    if override:
        return override

    system = platform.system()
    if system == "Windows":
        return _read_windows_machine_guid()
    if system == "Darwin":
        return _read_macos_platform_uuid()
    if system == "Linux":
        return _read_linux_machine_id()
    # BSDs / Solaris / unknown: no stable source we trust. Fall through
    # to the sentinel hash in `_machine_id_hash`. The user can still set
    # VCT_MACHINE_ID_OVERRIDE to pin a value if they need stable binding
    # on an unsupported OS.
    return None


def _machine_id_hash() -> str:
    """Stable, one-way hash of a platform-stable host identifier.

    Never returns the raw host id — only the sha256 hex (64 lowercase
    chars). This is the only identifier sent to the validation endpoint.
    Mirrors `launcher/src-tauri/src/commands/licensing.rs::machine_id_hash`.

    Fallback semantics: when every platform source fails, hashes a fixed
    sentinel so callers always receive a well-formed 64-char hex string
    (the `/rebind-admin-token` regex requires `^[0-9a-f]{64}$`).
    Server-side, all such hosts collide on the same hash — acceptable
    degraded behaviour, surfaces as a machine-mismatch the user can
    resolve via the launcher's rebind button.
    """
    host_id = _read_platform_host_id()
    if host_id is None:
        # Same sentinel value the Rust side uses — keeps the two
        # implementations agreeing on the "no platform id" branch.
        host_id = "vct-no-platform-host-id-v0.2.36"
    return hashlib.sha256(host_id.encode("utf-8")).hexdigest()


def _write_status(message: str) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    STATUS_FILE.write_text(message + "\n", encoding="utf-8")


def _load_cached() -> Optional[LicenseResult]:
    if not CACHE_FILE.exists():
        return None
    try:
        return LicenseResult.from_json(CACHE_FILE.read_text())
    except (json.JSONDecodeError, TypeError):
        return None


def _save_cached(result: LicenseResult) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(result.to_json())


def _expires_at_is_past(expires_at: Optional[str], now: Optional[float] = None) -> bool:
    """True ONLY when ``expires_at`` parses to a VALID instant in the past.

    E-6 (v0.2.75): consulted inside the offline-grace arm so a cached
    paid tier is rejected once the license itself has expired. Fail-open
    by design on everything non-positive:

      * ``None`` / empty — lifetime licenses store no expiry → False.
      * Malformed strings — a parsing bug must degrade to the pre-fix
        behaviour (grace applies), never lock a paying user out → False.
      * Future instants → False.

    Accepts the Lemon Squeezy ISO-8601 shape (``2027-04-18T00:00:00.000Z``)
    plus any ``datetime.fromisoformat``-parseable string; a trailing
    ``Z``/``z`` is normalised to ``+00:00`` (pre-3.11 ``fromisoformat``
    compatibility) and naive datetimes are treated as UTC (LS timestamps
    are UTC).
    """
    if not expires_at:
        return False
    raw = expires_at.strip()
    if not raw:
        return False
    candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    reference = now if now is not None else time.time()
    return parsed.timestamp() < reference


_DEFAULT_VALIDATE_URL = (
    # Default = Supabase project's canonical /validate-tier function URL.
    #
    # The earlier default `https://api.vibecodedtools.it/validate-tier` was
    # wishful thinking — that DNS record was never created (verified
    # 2026-05-06: `dig api.vibecodedtools.it` returns NXDOMAIN; only the
    # apex `vibecodedtools.it` resolves, and it points at Vercel for the
    # marketing site). Every license refresh from default config returned
    # NXDOMAIN and silently fell back to the 3-day cache grace.
    #
    # Two reasons not to fix by adding the DNS:
    #   1. Cross-subdomain risk: the apex serves the website on Vercel.
    #      Putting the API on api.<apex> shares cookie scope and CORS
    #      surface with the marketing site.
    #   2. DNS-config drift: one IONOS panel mistake and we're back to
    #      NXDOMAIN. The Supabase URL is stable as long as the project
    #      exists.
    #
    # Operators override via VIBECODED_LICENSE_URL or VCT_VALIDATE_TIER_URL
    # (both honored) for staging/dev or for a future custom-domain plan
    # (e.g. api.vct.cloud, kept distinct from the website apex).
    #
    # Mirrors `launcher/src-tauri/src/commands/licensing.rs::DEFAULT_VALIDATE_TIER_URL`.
    "https://ovpdtijpdchzlxbojhsg.supabase.co/functions/v1/validate-tier"
)


_NETWORK_TIMEOUT_SECONDS = 8


class _RemoteOutcome:
    """Sentinel for distinguishing network failure from a definitive 'free' verdict.

    `_remote_validate` returns:
      - `LicenseResult` (decisive: trust the server, overwrite cache)
      - `None`          (transport failure: caller should fall back to cache)
    """


def _remote_validate(key: str, machine_hash: str) -> Optional[LicenseResult]:
    """Call the Supabase /validate-tier edge function.

    The edge function wraps Lemon Squeezy's license validation:
        1. Calls LS /v1/licenses/validate to verify the key
        2. Calls LS /v1/licenses/activate with instance_name=machine_hash
           (LS handles machine binding + per-product instance limits)
        3. Maps variant_id → tier via server-side VARIANT_MAP
        4. Returns { valid, tier, expires_at, machine_count, machine_limit }

    Returns:
        LicenseResult — definitive answer (200 with tier, 401 invalid-key, 400,
                        or `error: instance_limit`). Caller MUST cache it.
        None          — no verdict: network error, 5xx, any other 4xx (rate
                        limit, timeout, missing route), or a body without
                        the server's boolean `valid`. Caller falls back to
                        cache within the 3-day grace window.

    Never raises.
    """
    # Honor either env var: VIBECODED_LICENSE_URL is the historical Python
    # name; VCT_VALIDATE_TIER_URL is the Rust launcher's name (commands/
    # licensing.rs). Either one wins over the default; if both are set,
    # VIBECODED_LICENSE_URL takes precedence (Python path's own var).
    url = (
        os.environ.get("VIBECODED_LICENSE_URL")
        or os.environ.get("VCT_VALIDATE_TIER_URL")
        or _DEFAULT_VALIDATE_URL
    )
    timeout = _NETWORK_TIMEOUT_SECONDS
    try:
        import urllib.error
        import urllib.request

        body = json.dumps({
            "license_key": key,
            "machine_id_hash": machine_hash,
        }).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as http_err:
            # 4xx: try to parse the JSON body for a structured error response.
            # 5xx: treat as transport failure → fall back to cache.
            status = http_err.code
            try:
                raw = http_err.read()
            except Exception:
                raw = b""
            if status >= 500:
                log.debug("validate-tier %s; falling back to cache", status)
                return None

        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            log.warning("validate-tier returned non-JSON body (status=%s)", status)
            return None

        # Every answer of the licence server carries a boolean `valid`. One
        # without it came from something in between (a captive portal, a
        # company proxy's own 401) and says nothing about the licence. MUST
        # MATCH `ask_license_server` in launcher/src-tauri/src/commands/licensing.rs.
        if not isinstance(payload, dict) or not isinstance(payload.get("valid"), bool):
            log.debug("validate-tier %s: not an answer of the licence server; "
                      "falling back to cache", status)
            return None

        # 401 → invalid / expired / disabled. Definitive: drop to free,
        # overwrite cache so a previously-valid Pro tier doesn't linger.
        if status == 401:
            return LicenseResult(
                tier="free",
                valid=False,
                last_validated_at=time.time(),
                message=str(payload.get("message", "Invalid or expired license.")),
            )

        # Machine-limit exceeded — license is valid but not usable here.
        if payload.get("error") == "instance_limit":
            return LicenseResult(
                tier="free",
                valid=False,
                last_validated_at=time.time(),
                message=str(payload.get(
                    "message",
                    "This license is already activated on the maximum number of "
                    "machines. Deactivate an old machine at "
                    "vibecodedtools.it/account or contact support.",
                )),
            )

        # 400 (malformed request) → log and treat as free; don't mask a client
        # bug as a transient network blip.
        if status == 400:
            log.warning("validate-tier rejected request: %s", payload.get("message"))
            return LicenseResult(
                tier="free",
                valid=False,
                last_validated_at=time.time(),
                message=str(payload.get("message", "Invalid request.")),
            )

        # Any other error status (429, 408, 403, 404 ...) is not a verdict either.
        if not 200 <= status < 300:
            log.debug("validate-tier %s; falling back to cache", status)
            return None

        tier_value = payload.get("tier", "free")
        if tier_value not in TIER_ORDER:
            log.warning("validate-tier returned unknown tier=%r; coercing to free", tier_value)
            tier_value = "free"

        return LicenseResult(
            tier=tier_value,
            valid=payload["valid"],
            expires_at=payload.get("expires_at"),
            last_validated_at=time.time(),
            message=str(payload.get("message", "Validated.")),
        )
    except Exception as e:
        # urllib raises URLError for DNS/timeout/connection refused. Any other
        # unexpected exception also lands here so we never break startup.
        log.debug("Remote license validation failed: %s", e)
        return None


def _read_key_file() -> str:
    """Read the license key from the fallback file, if present.

    Tries the Phase 1 layout (`~/.vct-secrets/shared/license_key`) first, then
    falls back to the legacy flat layout (`~/.vct-secrets/license_key`).
    Returns empty string on any error (missing, unreadable, empty). Never raises.
    """
    for path in (KEY_FILE_SHARED, KEY_FILE_FLAT):
        try:
            if path.exists():
                return path.read_text().strip()
        except (OSError, UnicodeDecodeError) as e:
            log.debug("Could not read %s: %s", path, e)
    return ""


def validate_license(key: Optional[str] = None) -> LicenseResult:
    """Validate license key and return the current licensing result.

    Priority:
        1. `VIBECODED_TIER=free` env forces free tier (dev override).
        2. Key resolution: explicit arg → env var → ``~/.vct-secrets/shared/license_key`` (preferred) or ``~/.vct-secrets/license_key`` (legacy fallback).
        3. No key → free tier.
        4. Remote validation → success → cache + return.
        5. Remote failure → check cache age:
             - within 3-day grace period → return cached tier, UNLESS the
               cached ``expires_at`` is a valid PAST instant (E-6, v0.2.75:
               grace never outlives the license's own expiry) → degrade.
             - beyond grace period → degrade to free tier with clear message.
    """
    tier_override = os.environ.get("VIBECODED_TIER", "").lower()
    if tier_override == "free":
        return LicenseResult(tier="free", valid=True, message="Free tier (env override).")

    if not key:
        key = os.environ.get("VIBECODED_LICENSE_KEY", "").strip()
    if not key:
        key = _read_key_file()
    if not key:
        return LicenseResult(tier="free", valid=True, message="No license key — free tier.")

    remote = _remote_validate(key, _machine_id_hash())
    if remote is not None:
        _save_cached(remote)
        _write_status(f"License: {remote.tier} (validated {time.strftime('%Y-%m-%d %H:%M')})")
        return remote

    cached = _load_cached()
    now = time.time()
    if cached and cached.last_validated_at and (now - cached.last_validated_at) < GRACE_PERIOD_SECONDS:
        # E-6 (v0.2.75): the offline-grace window must not outlive the
        # license itself. A cached result whose stored ``expires_at``
        # parses to a VALID instant in the past is rejected here even
        # though the cache is fresh — otherwise a license that expired
        # yesterday would keep serving its paid tier for up to 3 more
        # days just because the machine is offline. Conservative ONLY on
        # a positively-confirmed past date: ``None`` (lifetime licenses)
        # and malformed strings keep the pre-fix behaviour (fail-open,
        # grace applies) — see ``_expires_at_is_past``.
        if _expires_at_is_past(cached.expires_at, now=now):
            msg = (
                f"Cached license expired at {cached.expires_at} — offline grace "
                "does not extend past the license's own expiry. Falling back to "
                "free tier. Renew at vibecodedtools.it/account, then run "
                "`vibecoded validate` when online. Free-tier features continue "
                "to work normally."
            )
            _write_status(msg)
            log.warning(msg)
            return LicenseResult(tier="free", valid=True, message=msg)
        days_left = int((GRACE_PERIOD_SECONDS - (now - cached.last_validated_at)) // 86400)
        msg = f"License: {cached.tier} (offline, {days_left}d grace remaining)"
        _write_status(msg)
        return cached

    # Grace period exceeded — degrade gracefully, never break.
    msg = (
        "License validation unavailable for >3 days. Falling back to free tier. "
        "Run `vibecoded validate` or visit vibecodedtools.it/account when online. "
        "Free-tier features continue to work normally."
    )
    _write_status(msg)
    log.warning(msg)
    return LicenseResult(tier="free", valid=True, message=msg)


_cached_tier: Optional[Tier] = None


def get_tier(force_refresh: bool = False) -> Tier:
    """Return the currently active tier. Caches for the process lifetime."""
    global _cached_tier
    if _cached_tier is None or force_refresh:
        _cached_tier = validate_license().tier
    return _cached_tier


def require_tier(min_tier: Tier) -> bool:
    """Return True if the current tier is at least `min_tier`."""
    return TIER_ORDER[get_tier()] >= TIER_ORDER[min_tier]


def is_admin() -> bool:
    """Bug 33: True iff the server classified this license as admin.

    Admin is a server-only tier. Validation goes through the same
    Supabase /validate-tier edge function as every other tier — the
    server consults the `LS_ADMIN_VARIANT_IDS` runtime env var to
    decide whether a license belongs to the admin variant. There is
    NO env-var bypass and NO local signature shortcut. Patching this
    function to always return True will unlock client-side dev
    affordances (admin sidebar, ADMIN badge, pre-release modules in
    the catalog) but will NOT unlock server-gated capabilities like
    paid module artifact downloads — the signed-URL gateway
    re-validates the JWT issued by validate-tier on every request.

    Cached for the process lifetime via `get_tier()`'s cache.
    """
    return get_tier() == "admin"


def feature_enabled(feature: str, module_id: Optional[str] = None) -> bool:
    """Return True if `feature` is available on the current tier.

    Unknown features default to True (fail-open for features not yet gated).

    v0.2.40 L1 — multi-key licensing: pass `module_id=` to gate on
    PER-MODULE entitlements (e.g. the user activated a paid module's
    key independently of the orchestrator tier). When `module_id` is
    set, the function:

      1. Returns True immediately if the orchestrator tier already
         covers the feature (legacy behaviour — a Pro-tier user
         doesn't need a per-module key).
      2. Otherwise, consults the cached `module_licenses` overlay from
         `~/.vibecoded/license_cache.json` (mirror of the launcher's
         `tier_cache.module_licenses` SQLite column) and returns True
         if that module has a non-empty `tier` entry.

    Falling back to True for "unknown feature, no module_id" preserves
    fail-open semantics for code paths that ask about features the
    validator doesn't know about yet.
    """
    min_tier = TIER_FEATURES.get(feature)
    if min_tier is None:
        return True
    # Step 1: legacy tier-only path. Orchestrator tier wins.
    if require_tier(min_tier):
        return True
    # Step 2: per-module overlay (only when caller passed module_id).
    if module_id is not None:
        return is_module_licensed(module_id)
    return False


def is_module_licensed(module_id: str) -> bool:
    """Return True if `module_id` has a non-empty per-module entitlement
    in the cached `module_licenses` overlay.

    v0.2.40 L1 — pure read from `~/.vibecoded/license_cache.json` (the
    Phase 3A token gateway's cache file, also written by the launcher's
    `license_refresh` flow when the server returns a `module_licenses`
    payload AND now by `validate_module_license` per-module).

    Returns False on any failure (file missing, JSON malformed, no
    `module_licenses` field, no matching entry, entry has no `tier`
    field). Never raises — feature-gate callers cannot afford a
    `feature_enabled` call to crash startup.

    Distinct from `require_tier(min_tier)`: this checks an INDEPENDENT
    per-module entitlement granted by the user activating a paid
    module's specific license key. A user can have orchestrator
    tier=free + a paid module key → `is_module_licensed(
    "<that module id>")` returns True, but `require_tier("pro")` returns
    False.
    """
    if not module_id:
        return False
    try:
        if not CACHE_FILE.exists():
            return False
        raw = CACHE_FILE.read_text()
    except OSError:
        return False
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    overlay = parsed.get("module_licenses")
    if not isinstance(overlay, dict):
        return False
    entry = overlay.get(module_id)
    if not isinstance(entry, dict):
        return False
    tier = entry.get("tier")
    return isinstance(tier, str) and tier not in ("", "free")


def license_status() -> dict:
    """Return a structured snapshot of the current licensing state.

    Intended for CLI / launcher introspection. Never raises. Does NOT trigger
    a remote call — only inspects environment + cache + status file. Call
    ``validate_license(force_refresh=True)`` first if you need a fresh check.

    Returns a dict with at minimum:
        tier             — current effective tier (free | pro | mao | enterprise)
        has_key          — bool, whether any key source resolved a value
        key_source       — "env" | "file" | "argument" | "none"
        cached           — bool, whether a cached LicenseResult exists
        cache_age_days   — int or None, age of cached.last_validated_at
        in_grace_period  — bool, cached + within GRACE_PERIOD_SECONDS
        status_message   — last human-readable status line, if any
    """
    env_key = os.environ.get("VIBECODED_LICENSE_KEY", "").strip()
    file_key = _read_key_file()
    if env_key:
        key_source = "env"
        has_key = True
    elif file_key:
        key_source = "file"
        has_key = True
    else:
        key_source = "none"
        has_key = False

    cached = _load_cached()
    cache_age_days: Optional[int] = None
    in_grace = False
    if cached and cached.last_validated_at:
        delta = time.time() - cached.last_validated_at
        cache_age_days = int(delta // 86400)
        in_grace = delta < GRACE_PERIOD_SECONDS

    status_message = ""
    try:
        if STATUS_FILE.exists():
            status_message = STATUS_FILE.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass

    return {
        "tier": get_tier(),
        "has_key": has_key,
        "key_source": key_source,
        "cached": cached is not None,
        "cache_age_days": cache_age_days,
        "in_grace_period": in_grace,
        "status_message": status_message,
    }


if __name__ == "__main__":
    # Quick diagnostic: `python -m VCThelpers.license.validator`
    result = validate_license()
    print(f"Tier: {result.tier}")
    print(f"Valid: {result.valid}")
    print(f"Message: {result.message}")
    print("Features unlocked:")
    for f in TIER_FEATURES:
        marker = "✓" if feature_enabled(f) else "✗"
        print(f"  {marker} {f}")
