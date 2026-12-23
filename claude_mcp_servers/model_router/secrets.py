# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Vendor keys, resolved at request time through the sanctioned chain.

Three properties this module exists to guarantee:

**A key never reaches argv.** ``/proc/<pid>/cmdline`` is world-readable on
Linux and the equivalent is queryable on Windows, which is why VCO has a
secrets primitive at all. Resolution happens in-process through
``vco_lib.agent_secrets.get`` (hub -> file store -> project ``.env``); no
subprocess is spawned, so there is no command line to leak.

**A key never reaches a log, an error or a file under a project tree.** The
value is returned to exactly one caller, which puts it in one outbound header.
:class:`KeyResult` carries the value and, separately, a ``problem`` string
built only from key NAMES and store locations. ``tests/test_model_router_secrets.py``
asserts that a synthetic value never appears in any message this module
produces, in the log record it emits, or in ``repr()`` of the result.

**Resolution is LAZY and never blocks the event loop.** The first vendor
request resolves the key, not startup — so the daemon comes up on a machine
whose hub is down, and picks the key up later without a restart.
``agent_secrets.get`` performs blocking HTTP and file I/O, so the server calls
:meth:`VendorKeyResolver.aresolve`, which runs it on a worker thread. A
blocking call in the handler would stall ``/health`` for every concurrent
request — the exact failure the non-blocking-health rule exists to prevent.

**The scope is SHARED by default; a project may override it.** (Owner ruling,
2026-09-17.) The gateway is a machine-level daemon, and the two stores that
hold a vendor key both resolve project-first-then-shared for whoever asks —
the hub's ``/env`` route walks per-project, shared, global (first wins, each
gated on the ASKING project), and the file store tries
``projects/<NAME>/<key>`` then ``shared/<key>``. So "shared by default,
overridable per project" needs no new mechanism: it needs the daemon to ask as
a REGISTERED project, which is what :func:`_default_install_root` supplies and
``VCT_MODEL_GATEWAY_SECRET_PROJECT`` replaces. Nothing here reaches past those
two stores, and the hub's auth surface is untouched by this.

The import of ``vco_lib.agent_secrets`` is deliberately deferred to first use
rather than done at module scope, so that importing this module (for the
packaging smoke check, or on a machine mid-install) cannot fail on it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .vendors import Vendor

logger = logging.getLogger(__name__)

#: Failures are cached for at most this long, so a burst of parallel requests
#: on a keyless machine does not become a burst of resolver calls, while a key
#: the user adds in the GUI is still picked up within seconds.
NEGATIVE_TTL_CAP_S = 30

#: How long a key that PREVIOUSLY resolved keeps being served once resolution
#: starts failing (issue 12, the 2026-09-20 update). The update stops vct-hub
#: by design; the hub's per-project route is the only way to an OS-keychain
#: key; and nine 503 ``vendor_key_unavailable`` answers followed during the
#: ~80-minute hub-stop window for a key that was fine the whole time. The
#: resolver's single cache slot holds last-ATTEMPT, so the first failed
#: re-resolution erased the good key — the fix is a SECOND, success-only
#: ``_last_good`` store, and this is the bound it serves within. 6 h covers an
#: update's hub-stop window with room to spare while still expiring a key
#: REVOKED this morning within the evening. The env knob
#: (``VCT_MODEL_GATEWAY_KEY_STALE_MAX_S``) is read by
#: :mod:`model_router.config`, never here: this module deliberately imports
#: neither ``os`` nor ``subprocess``.
DEFAULT_SERVE_STALE_MAX_AGE_S = 6 * 3600

#: How long a TRANSIENT failure (the hub answered 503 ``keychain_unavailable``:
#: a keychain operation timed out, the key may well exist) is cached before the
#: next request asks again. Matches the hub's ``Retry-After``. Deliberately not
#: ``NEGATIVE_TTL_CAP_S``: that cap is for "no such key", and holding a busy
#: keychain's answer for 30 s is what kept a brand-new key unservable (v0.2.102).
TRANSIENT_RETRY_S = 2

#: Class names of the resolver's RETRYABLE "could not look" errors:
#: ``vco_lib.agent_secrets.SecretStoreUnavailable`` (v0.2.102 W6-AB — the hub
#: is running but did not answer in time, or answered 5xx) and its subclass
#: ``KeychainUnavailable`` (the hub's 503 ``keychain_unavailable``). Matched by
#: name across the exception's MRO rather than imported: the resolver is
#: imported lazily (``_default_getter``) and tests inject their own getters.
_STORE_UNAVAILABLE_TYPES = frozenset({"SecretStoreUnavailable", "KeychainUnavailable"})


def _is_store_unavailable(exc: BaseException) -> bool:
    """Is ``exc`` one of the resolver's TRANSIENT store-unavailability errors?"""
    return any(c.__name__ in _STORE_UNAVAILABLE_TYPES for c in type(exc).__mro__)


#: The ONE resolver exception that means "there is no hub to ask"
#: (``vco_lib.project_config.HubNotRunning``: no ``hub.token``, or a refused
#: connection). Its parent ``HubUnreachable`` is deliberately NOT matched: that
#: family also covers a hub that is RUNNING — a 401 after a token rotation, a
#: 200 whose body is not JSON, an unrecognised status — and none of those may
#: unlock the unbounded serve-stale arm or the "start the hub" message.
_HUB_NOT_RUNNING_TYPES = frozenset({"HubNotRunning"})


def _is_hub_unreachable(exc: BaseException) -> bool:
    """Did this failure happen because there was NO HUB to ask at all?

    Two spellings, both real on this chain:

    * the exception IS a ``HubNotRunning`` — what ``agent_secrets.get``
      raises when the file-store fallback is disabled;
    * the exception is the ``SecretNotFound`` a full-chain miss raises, which
      ``agent_secrets.get`` marks with a ``hub_unreachable`` attribute (set
      for ``HubNotRunning`` only) — with the fallback enabled (the gateway's
      case) a hub that is not running is reported as a miss by the time it
      reaches here, and the TYPE alone cannot tell "the key is not stored"
      from "nothing was asked".

    The ``__cause__`` chain is walked (bounded), so a wrapper that re-raises
    ``from`` the resolver error is classified the same way. Matched by NAME
    across the MRO for the same reason as :func:`_is_store_unavailable`: the
    resolver is imported lazily and every test injects its own getter.
    """
    cur: Optional[BaseException] = exc
    for _ in range(8):
        if cur is None:
            return False
        if getattr(cur, "hub_unreachable", False):
            return True
        if any(c.__name__ in _HUB_NOT_RUNNING_TYPES for c in type(cur).__mro__):
            return True
        cur = cur.__cause__
    return False



def default_hub_reviver() -> Optional[str]:
    """Start vct-hub if it is DOWN — the gateway's half of "the hub must stay
    up" (v0.2.105). Delegates to the ONE revive home,
    :func:`vco_lib.hub_ensure.revive_if_down` (pid-file liveness check, update
    gate, a machine-wide once-a-minute rate limit, a detached spawn). Imported
    lazily so this module keeps importing neither ``os`` nor ``subprocess``.
    Returns the revive state's word."""
    from vco_lib.hub_ensure import revive_if_down

    return revive_if_down(source="gateway").state.value


#: Called (no arguments) when a key read found the hub refusing connections;
#: returns the revive state's word, or ``None``. See :func:`default_hub_reviver`.
HubReviver = Callable[[], Optional[str]]

SecretGetter = Callable[..., str]

#: Maps a project PATH (or id) to the hub's project id. Raises on every
#: failure mode, exactly like the getter.
ScopeProber = Callable[[str], str]

#: Answers "which orchestrator clone does this process belong to", or ``None``
#: when none does. Injectable so a test can drive the DEFAULT scope without
#: standing up a real clone on disk.
InstallRootResolver = Callable[[], Optional[str]]

#: v0.2.111: the user's per-vendor choice of key NAMES —
#: ``vendor_id -> (names in order, fallback)``, or ``None`` for "no entry"
#: (the vendor's declared ``secret_keys``, exactly as before). The daemon
#: passes :meth:`model_router.vendor_keys.VendorKeysLoader.plan`, which costs
#: one stat of the contract file; ``None`` (every test and embedder that does
#: not ask for it) keeps the declared names.
KeyPlanSource = Callable[[str], Optional[tuple[tuple[str, ...], bool]]]

#: Env var that pins the scope, named in every message that asks the user to
#: change it. Spelled once here; ``vco_lib.boot_service`` holds the same name
#: for the RENDER side (``GATEWAY_SECRET_PROJECT_ENV``).
SCOPE_ENV = "VCT_MODEL_GATEWAY_SECRET_PROJECT"


@dataclass
class KeyResult:
    """Outcome of one resolution attempt.

    ``key`` is the only place a value ever appears. ``problem`` is built from
    key names and store paths exclusively.
    """

    key: Optional[str] = None
    problem: Optional[str] = None
    #: ``resolved`` / ``cached`` / ``stale`` / ``missing``. ``stale`` is the
    #: last-known-good key served through a FAILED resolution (issue 12) —
    #: still the same key value, only its provenance changed.
    state: str = "missing"
    #: Which declared key name answered. Names are not secrets.
    resolved_from: Optional[str] = None
    #: v0.2.102: the failure was TRANSIENT — the OS keychain was temporarily
    #: unavailable (hub 503 ``keychain_unavailable``), so this is NOT a "no key"
    #: answer. Cached for ``TRANSIENT_RETRY_S`` only, and never logged as a miss.
    transient: bool = False
    #: v0.2.105: tier 1 (the hub) could not be REACHED, so the OS keychain was
    #: never consulted. Distinct from :attr:`transient` (the hub answered, or
    #: did not answer in time) because it needs a different message — the
    #: misleading hint in the 2026-10-21 field report named a stale secret
    #: scope for what was a hub outage — and because the hub being gone says
    #: nothing about a key's validity, which is what keeps a resolved key
    #: usable for the whole outage.
    hub_unreachable: bool = False

    def __repr__(self) -> str:  # pragma: no cover - exercised via assertions
        # Never let a value reach a traceback, a pytest diff or a log record
        # that formats the object.
        return (
            f"KeyResult(state={self.state!r}, resolved_from={self.resolved_from!r}, "
            f"key={'<set>' if self.key else None!r}, problem={self.problem!r})"
        )


@dataclass
class ScopeStatus:
    """Whether this daemon's SECRET SCOPE can reach the keychain tier at all.

    The 2026-09-10 defect this exists to make visible: a boot unit runs with
    ``WorkingDirectory=<VCT_STATE_DIR>``, which is not a registered project, so
    ``agent_secrets`` skipped tier 1 (the hub's ``/env`` route — the ONLY route
    to an OS-keychain key) for every request. ``/health`` listed the configured
    vendors beside an empty ``vendor_keys_cached``, which reads like "no key
    configured yet" and was actually "this daemon cannot see any key you
    configure".

    Since v0.2.95 the default scope is this install's orchestrator root rather
    than the cwd (owner ruling 2026-09-17: gateway secrets are SHARED, a
    project may override), so the failure above needs a machine with no
    resolvable clone — but the field stays, because that machine exists and
    the daemon must say so rather than answer 503 in silence.

    ``resolvable`` is deliberately TRI-STATE. ``None`` means "not probed yet",
    which is not the same claim as ``False``: a probe that has not run is not
    evidence of absence, and reporting one as the other is the exact defect
    the doctor's "not evaluated" arms were written for.
    """

    #: The effective scope — the pin, else this install's orchestrator root
    #: (the v0.2.95 default, through which SHARED secrets resolve), else the
    #: daemon's cwd when no clone resolves at all.
    project: Optional[str] = None
    #: True = it maps to a hub project id; False = it does not; None = unknown.
    resolvable: Optional[bool] = None
    #: Always populated when ``resolvable`` is not True. Names and paths only.
    reason: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "project": self.project,
            "resolvable": self.resolvable,
            "reason": self.reason,
        }


@dataclass
class _CacheEntry:
    result: KeyResult
    fetched_at: float


def _default_getter() -> SecretGetter:
    """Import ``vco_lib.agent_secrets.get`` on first use.

    A failure here means a broken install (``install.py`` pip-installs the
    root distribution before this one), so it is raised, not swallowed.
    """
    from vco_lib.agent_secrets import get as _get  # noqa: PLC0415 — deliberate

    return _get


def _default_install_root() -> Optional[str]:
    """The orchestrator clone this daemon is running out of, or ``None``.

    This is the DEFAULT secret scope (v0.2.95, owner ruling 2026-09-17:
    "gateway secrets should be shared in the VCO system, but user can override
    per-project"). It is not "a project whose keys the gateway wants" — it is
    the REQUESTER IDENTITY the shared scope has to be asked through:

      * tier 1, the hub's ``/api/v1/projects/{id}/env``, is the only route to
        an OS-keychain key and it takes a registered project id. Shared keys
        live in their own keychain bucket (``_user_shared_``), owned by no
        project, and the hub resolves them for WHOEVER asks — bucket order
        per-project, then shared, then global, first wins, each gated on the
        asking project as requester. So "shared by default, a project may
        override" is already the rule; it just needs a registered asker.
      * the orchestrator root is the one project that is always registered
        (the launcher auto-registers it under the ``orchestrator-root`` slug),
        which is what makes it the honest machine-level identity.

    Resolved at RUNTIME rather than baked into the boot unit: a path frozen at
    render time is the same defect as the hand-written systemd drop-in this
    replaces — it keeps naming an install that may since have moved. The
    daemon runs out of the install's own venv, so asking the running process
    is both current and self-healing. The render side is held to that too, not
    merely documented as agreeing with it:
    ``vco_lib.boot_service.resolve_gateway_secret_project`` renders an EMPTY
    assignment for this variable and never derives a value, so a non-empty
    ``VCT_MODEL_GATEWAY_SECRET_PROJECT`` in a unit is always a scope somebody
    CHOSE — which is why it is honoured ahead of this default rather than
    reconciled with it.

    Never raises: a machine with no resolvable clone falls back to the
    pre-v0.2.95 cwd behaviour, and :meth:`VendorKeyResolver.probe_scope` then
    reports that scope as unresolvable with the remediation in it.
    """
    try:
        from vco_lib.python_exe import resolve_install_root  # noqa: PLC0415

        root = resolve_install_root()
    except Exception:  # noqa: BLE001 — a missing clone is an answer, not a crash
        return None
    return str(root) if root is not None else None


def _default_scope_prober() -> ScopeProber:
    """Import the path→project-id mapper ``agent_secrets`` itself uses.

    Imported FROM ``agent_secrets`` rather than from ``project_config``, even
    though that is where it is defined: this module must ask the question the
    secrets chain asks, and following the same import keeps the two from
    drifting apart if that chain ever changes its resolver.
    """
    from vco_lib.agent_secrets import _resolve_project_id  # noqa: PLC0415

    return _resolve_project_id


class VendorKeyResolver:
    """Per-vendor key resolution with a small time-bounded cache."""

    def __init__(
        self,
        *,
        project: Optional[str] = None,
        ttl_s: int = 300,
        getter: Optional[SecretGetter] = None,
        clock: Callable[[], float] = time.monotonic,
        scope_prober: Optional[ScopeProber] = None,
        probe_scope_on_miss: bool = False,
        install_root: Optional[InstallRootResolver] = None,
        serve_stale_max_age_s: int = DEFAULT_SERVE_STALE_MAX_AGE_S,
        miss_log_level: int = logging.WARNING,
        hub_reviver: Optional[HubReviver] = None,
        key_plan: Optional[KeyPlanSource] = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._project = project
        #: v0.2.111: ``(vendor_id, key NAME) -> (until, reason)`` for a key
        #: the upstream refused (exhausted, rate limited, invalid). Wall
        #: clock, because the ends come from vendor reset times. Keyed on the
        #: NAME: the value is never held anywhere but the cache entry.
        self._cooling: dict[tuple[str, str], tuple[float, str]] = {}
        self._wall_clock = wall_clock
        #: vendor_id -> the name that served its last request (``/health``).
        self._last_served: dict[str, str] = {}
        #: v0.2.111: the per-vendor key-name choice (see :data:`KeyPlanSource`)
        #: and what it last said per vendor. ``_names_in_force`` is what
        #: resolution tries; a change in it is the LIVE SWITCH
        #: (:meth:`_sync_plan`). ``_generation`` is bumped on every switch so
        #: a resolution that started before it cannot cache the old answer.
        self._key_plan = key_plan
        self._plans: dict[str, Optional[tuple[tuple[str, ...], bool]]] = {}
        self._names_in_force: dict[str, tuple[str, ...]] = {}
        self._generation: dict[str, int] = {}
        #: v0.2.105: started when a key read finds the hub refusing
        #: connections, so vendor keys come back without a human. ``None`` (the
        #: library default — every test and embedder) starts nothing; the
        #: daemon passes :func:`default_hub_reviver`.
        self._hub_reviver = hub_reviver
        #: Level of the once-per-vendor "no key" line. WARNING for the daemon
        #: (a request for that vendor fails). A PRESENCE probe passes DEBUG:
        #: asking "is this vendor's key set?" on a machine where it never
        #: was is an ordinary answer, not a fault — the caller reports what
        #: matters (``vco_lib.model_selection.reachable_providers`` warns when
        #: a vendor whose key DID resolve stops resolving).
        self._miss_log_level = int(miss_log_level)
        self._ttl_s = max(1, int(ttl_s))
        self._getter = getter
        self._clock = clock
        self._cache: dict[str, _CacheEntry] = {}
        #: Success-only store (issue 12). ``_cache`` above holds the last
        #: ATTEMPT — a failed re-resolution overwrites it — so the
        #: last-known-good key needs its own home that only a success writes.
        self._last_good: dict[str, _CacheEntry] = {}
        #: Vendors currently served from ``_last_good``; drives the
        #: EDGE-TRIGGERED WARN pair (enter stale once, leave stale once) and
        #: ``serving_stale_ids`` for ``/health``.
        self._serving_stale: set[str] = set()
        #: Vendors whose last-known-good key aged PAST the serve-stale bound.
        #: A third state, tracked separately because leaving stale service
        #: through the bound is not recovery — the vendor is answering
        #: failures again, and the operator who read that line is still owed
        #: the one that says it resolves again (it was never emitted: the
        #: bound path discarded the vendor from ``_serving_stale``, so
        #: :meth:`_leave_stale` had nothing to react to).
        self._past_stale_bound: set[str] = set()
        #: Vendors already named in a "no key" WARN. Edge-triggered for the
        #: same reason as the pair above: this line fired once per ATTEMPT,
        #: so an 80-minute hub stop wrote ~160 identical warnings — the 503
        #: storm rebuilt as a WARN storm, which is what issue 12 set out to
        #: stop.
        self._no_key_logged: set[str] = set()
        #: v0.2.102: vendors whose TRANSIENT keychain-unavailable line was logged.
        self._transient_logged: set[str] = set()
        #: v0.2.105: vendors whose "tier 1 (the hub) is not reachable" line was
        #: logged. Edge-triggered for the same reason as every other set here:
        #: a 2-day hub outage must not become a log nobody can read.
        self._hub_down_logged: set[str] = set()
        #: v0.2.102 (W6-AB): in-flight BACKGROUND refreshes, one per vendor
        #: (single flight). See :meth:`aresolve`.
        self._refreshing: dict[str, "asyncio.Task[KeyResult]"] = {}
        self._serve_stale_max_age_s = max(1, int(serve_stale_max_age_s))
        self._scope_prober = scope_prober
        #: Resolves the DEFAULT scope when nothing is pinned. Memoized on
        #: first use rather than called here, because ``create_app`` promises
        #: to start no I/O and this one stats the filesystem.
        self._install_root = install_root or _default_install_root
        self._derived_scope: Optional[str] = None
        self._derived_probed = False
        #: The last verdict written to the LOG, so a stable state is stated
        #: once (at startup) and a genuine change is stated again.
        self._logged_scope: Optional[tuple] = None
        #: Diagnose the SCOPE when a key comes back empty — the daemon turns
        #: this on; a caller that injects its own resolver (every test, and
        #: any embedder) gets the quiet default, because a probe reaches the
        #: hub and a library must not do that behind its caller's back.
        self._probe_on_miss = bool(probe_scope_on_miss)
        #: ``project=None`` deliberately: ``scope_status`` returns a fresh
        #: unprobed status whenever the cached one is about a different scope,
        #: so this reads identically to a pre-resolved one WITHOUT making the
        #: constructor touch the filesystem.
        self._scope: ScopeStatus = ScopeStatus(project=None)
        self._scope_at: Optional[float] = None

    # ── secret SCOPE ─────────────────────────────────────────────────────
    @property
    def effective_project(self) -> str:
        """The scope a key lookup will actually use.

        Three cases, in order, each reported by :meth:`scope_origin`:

        1. the PIN — ``VCT_MODEL_GATEWAY_SECRET_PROJECT``. A user who names a
           project means it, and that project's own key then outranks the
           shared one through the ordinary first-wins rule in every tier. This
           is the per-project override; there is no second mechanism.
        2. the INSTALL ROOT this daemon runs out of — the default. See
           :func:`_default_install_root` for why a machine-level daemon needs
           a registered project identity at all in order to read a SHARED key.
        3. this process's WORKING DIRECTORY, only when no clone resolves.
           ``agent_secrets._hub_get`` resolves ``project or Path.cwd()``, so
           this is what the daemon used to do unconditionally — and for a boot
           unit the cwd is the state root, which is not a registered project,
           so tier 1 was skipped and every OS-keychain key was unreachable
           (the 2026-09-10 "no key found for vendor …" defect).

        ``Path.cwd()`` rather than ``os.getcwd()``: identical answer, and this
        module deliberately imports neither ``os`` nor ``subprocess`` — the
        structural half of "a key never reaches argv", pinned by
        ``test_the_secrets_module_does_not_import_subprocess``.
        """
        if self._project:
            return self._project
        if not self._derived_probed:
            self._derived_probed = True
            self._derived_scope = self._install_root()
        return self._derived_scope or str(Path.cwd())

    def scope_origin(self) -> str:
        """``pin`` / ``install_root`` / ``cwd`` — where the scope came from.

        Messages that ask a user to change something must name what is in
        force now; "project 'X'" alone never said whether X was chosen or
        derived, and that is the difference between "your pin is wrong" and
        "this machine has no clone".
        """
        if self._project:
            return "pin"
        # Resolve through the property so the memo is populated exactly once.
        self.effective_project
        return "install_root" if self._derived_scope else "cwd"

    def describe_scope(self) -> str:
        """One truthful phrase for the scope in force. Names only."""
        origin = self.scope_origin()
        scope = self.effective_project
        if origin == "pin":
            return f"{scope!r}, pinned by {SCOPE_ENV}"
        if origin == "install_root":
            return (
                f"{scope!r}, this install's orchestrator root (the default: "
                "shared secrets resolve through it, and a project pinned with "
                f"{SCOPE_ENV} overrides them)"
            )
        return (
            f"{scope!r}, this process's working directory — no orchestrator "
            f"clone resolved, so NOTHING sets the default scope. Set {SCOPE_ENV} "
            "to a registered project, or re-run `python install.py`"
        )

    def _stale_pin_hint(self) -> str:
        """Name the value to set, when a PIN has gone stale. ``""`` otherwise.

        A pin is written into the boot unit at registration, and a re-render
        PRESERVES whatever the installed artefact already carried — it cannot
        tell a value the user chose from one a previous render derived. So an
        install root that MOVES leaves the unit naming the old path forever,
        which is the same shape as the hand-written systemd drop-in this
        release retires. The daemon cannot safely overrule an explicit pin (it
        may name a project that is merely unmounted today), but it can see
        that its own clone lives somewhere else and say which value would
        work. A remedy the user can copy is worth three lines.
        """
        if not self._project:
            return ""
        root = self._install_root()
        if not root or root == self._project:
            return ""
        return (
            f" This daemon is running out of {root!r}, which is a different "
            f"path from the pin — if the pin is a stale one baked by an "
            f"earlier registration, clearing {SCOPE_ENV} (or setting it to "
            "that path) restores the default."
        )

    def scope_status(self) -> ScopeStatus:
        """The cached scope verdict. Touches NO store — ``/health`` calls it.

        Never probes: a liveness route that could reach the hub is a liveness
        route that can hang when the hub is down, which is precisely what
        ``/health`` exists not to do.
        """
        current = self.effective_project
        if self._scope.project != current:
            # The cwd moved (or a pin was injected) — the cached verdict is
            # about a different question now.
            return ScopeStatus(project=current)
        return self._scope

    def probe_scope(self) -> ScopeStatus:
        """Resolve the scope to a hub project id. BLOCKING — never on the loop.

        No secret is fetched: this asks only whether the scope NAMES something
        the hub knows, which is the precondition the keychain tier needs. The
        answer is cached under the same TTL rules as a key (a failure expires
        fast, so a hub that comes up later flips the verdict without a
        restart).
        """
        now = self._clock()
        current = self.effective_project
        if self._scope_at is not None and self._scope.project == current:
            ttl = (
                self._ttl_s if self._scope.resolvable
                else min(self._ttl_s, NEGATIVE_TTL_CAP_S)
            )
            if now - self._scope_at < ttl:
                return self._scope

        prober = self._scope_prober
        if prober is None:
            try:
                prober = _default_scope_prober()
            except Exception as exc:  # noqa: BLE001 — reported, never swallowed
                status = ScopeStatus(
                    project=current,
                    resolvable=False,
                    reason=(
                        "the vct-secrets resolver could not be imported "
                        f"({exc}). This is a broken install: re-run "
                        "`python install.py`."
                    ),
                )
                self._record_scope(status, now)
                return status
            self._scope_prober = prober

        try:
            project_id = prober(current)
        except Exception as exc:  # noqa: BLE001 — every failure is one answer
            status = ScopeStatus(
                project=current,
                resolvable=False,
                reason=(
                    f"{type(exc).__name__}: {exc}. Vendor keys held in the OS "
                    "keychain (everything the launcher's Secrets panel saves, "
                    "shared scope included) are reachable ONLY through the "
                    "hub's per-project route, so with an unresolvable scope "
                    "only the file store is consulted. The scope in force is "
                    f"{self.describe_scope()}. Either start the launcher (so "
                    "the hub can answer and the orchestrator root is "
                    f"registered), or set {SCOPE_ENV} to a registered "
                    f"project and restart the gateway.{self._stale_pin_hint()}"
                ),
            )
        else:
            status = ScopeStatus(
                project=current,
                resolvable=bool(project_id),
                reason=None if project_id else "the resolver returned no project id",
            )
        self._record_scope(status, now)
        return status

    def _record_scope(self, status: ScopeStatus, now: float) -> None:
        """Cache a verdict AND say it out loud the first time it is true.

        A daemon whose scope cannot reach the keychain answers every vendor
        request 503 and, before this, wrote nothing at all to its log until
        one arrived — the user's first evidence was a failure inside Claude
        Code with no local trace. The log is where they look, so the verdict
        goes there.

        EDGE-TRIGGERED on ``(project, resolvable)``: stated once at startup,
        again only if it genuinely changes (a hub that comes up later flips it
        without a restart, and that flip is worth a line). A probe re-run on a
        key miss every 30 s must not become a log nobody can read.
        """
        self._scope, self._scope_at = status, now
        fingerprint = (status.project, status.resolvable)
        if fingerprint == self._logged_scope:
            return
        self._logged_scope = fingerprint
        if status.resolvable:
            logger.info(
                "model-gateway: vendor-key scope %s resolves to a registered "
                "project — shared secrets are reachable",
                self.describe_scope(),
            )
        elif status.resolvable is False:
            logger.warning(
                "model-gateway: vendor-key scope %s DOES NOT resolve: %s "
                "Vendor requests will fail until this is fixed.",
                self.describe_scope(),
                status.reason,
            )

    async def aprobe_scope(self) -> ScopeStatus:
        """:meth:`probe_scope` off the event loop."""
        return await asyncio.to_thread(self.probe_scope)

    def cached_vendor_ids(self) -> tuple[str, ...]:
        """Vendor ids with a live key in cache. Used by ``/health``; touches
        no store, so it cannot block."""
        now = self._clock()
        return tuple(
            sorted(
                vendor_id
                for vendor_id, entry in self._cache.items()
                if entry.result.key and now - entry.fetched_at < self._ttl_s
            )
        )

    def serving_stale_ids(self) -> tuple[str, ...]:
        """Vendor ids currently answered from the last-known-good store.

        ``/health`` reads this beside :meth:`cached_vendor_ids`. A
        stale-served vendor is deliberately NOT listed as cached — its
        ordinary cache slot holds a failure — so this is the only surface
        where the issue-12 state is visible.
        """
        return tuple(sorted(self._serving_stale))

    def invalidate(self, vendor_id: Optional[str] = None) -> None:
        """Drop cached state — INCLUDING the last-known-good store.

        An explicit invalidation (a key was rotated or revoked on purpose)
        must not be undone by serve-stale, so it clears ``_last_good`` too.
        """
        if vendor_id is None:
            self._cache.clear()
            self._last_good.clear()
            self._serving_stale.clear()
            self._past_stale_bound.clear()
            self._no_key_logged.clear()
            self._transient_logged.clear()
            self._hub_down_logged.clear()
        else:
            self._cache.pop(vendor_id, None)
            self._last_good.pop(vendor_id, None)
            self._serving_stale.discard(vendor_id)
            self._past_stale_bound.discard(vendor_id)
            self._no_key_logged.discard(vendor_id)
            self._transient_logged.discard(vendor_id)
            self._hub_down_logged.discard(vendor_id)

    def _serve_stale(
        self, vendor: Vendor, now: float, *, fresh: KeyResult
    ) -> Optional[KeyResult]:
        """Answer a FAILED resolution with the last-known-good key (issue 12).

        Field evidence: the 2026-09-20 update stopped vct-hub by design, the
        hub's per-project route is the only way to an OS-keychain key, and
        nine 503 ``vendor_key_unavailable`` answers followed during the
        ~80-minute hub-stop window for a key that was fine the whole time.
        Only a SUCCESS ever writes ``_last_good``, so the failed
        re-resolution that overwrote the ordinary cache slot cannot erase
        it here.

        The serve is bounded — past ``_serve_stale_max_age_s`` the resolver
        answers failures again, so a key REVOKED this morning stops being
        served the same day. EXCEPT when the fresh failure is TRANSIENT
        (v0.2.102, W6-AB: the store could not be ASKED — hub timed out, keychain
        busy): a store that could not answer said nothing about revocation, so
        the last-known-good key keeps being served whatever its age. (A key
        revoked at the VENDOR is refused by the vendor either way.)

        v0.2.105 adds the second unbounded arm: TIER 1 UNREACHABLE
        (``fresh.hub_unreachable``). Field evidence 2026-10-20/22 — the hub
        was down for ~2 days while sessions ran, which is 8× the 6 h bound, so
        a key resolved before the outage stopped being served partway through
        it and the vendor answered 503 for a key nobody had touched. A daemon
        that cannot reach the hub has learned nothing about the key, and the
        6 h bound exists to expire a REVOKED key — a fact only a reachable
        store can report. The same rule applies to EVERY vendor: in that
        report one vendor's key kept being served and another 503'd, and the
        difference was RESOLUTION HISTORY — the first had resolved earlier in
        the process, the second had not. Nothing here is per-vendor, and
        nothing should become so: a key this process never read is one it
        cannot hold.

        Both WARNs are EDGE-TRIGGERED per vendor: one line entering stale
        service, one line leaving it. Per-request warnings would rebuild the
        503 storm as a WARN storm.
        """
        entry = self._last_good.get(vendor.vendor_id)
        if entry is not None and entry.result.key:
            age = now - entry.fetched_at
            # Inclusive on purpose, and the only inclusive bound in this
            # module: this asks "is the key WITHIN the serve-stale bound",
            # while the TTL checks elsewhere ask "is the entry YOUNGER than
            # its TTL" and are therefore exclusive. Two questions, two
            # comparisons — not a drift to normalise away.
            if (
                age <= self._serve_stale_max_age_s
                or fresh.transient
                or fresh.hub_unreachable
            ):
                if vendor.vendor_id not in self._serving_stale:
                    self._serving_stale.add(vendor.vendor_id)
                    logger.warning(
                        "model-gateway: vendor %s key resolution failed; "
                        "serving the last-known-good key (resolved %ds ago, "
                        "serve-stale bound %ds%s). Fresh resolution said: %s. "
                        "Expected while the hub is stopped — an update stops "
                        "it by design — and self-heals on the next success.",
                        vendor.vendor_id,
                        int(age),
                        self._serve_stale_max_age_s,
                        (
                            ", not applied: vct-hub is not running, which "
                            "says nothing about the key"
                            if fresh.hub_unreachable
                            else ""
                        ),
                        fresh.problem or "no key found",
                    )
                return KeyResult(
                    key=entry.result.key,
                    state="stale",
                    resolved_from=entry.result.resolved_from,
                )
        if vendor.vendor_id in self._serving_stale:
            self._serving_stale.discard(vendor.vendor_id)
            self._past_stale_bound.add(vendor.vendor_id)
            logger.warning(
                "model-gateway: vendor %s has no fresh key and its "
                "last-known-good one is past the serve-stale bound (%ds); "
                "answering failures again",
                vendor.vendor_id,
                self._serve_stale_max_age_s,
            )
        return None

    def _leave_stale(self, vendor_id: str) -> None:
        """State a RECOVERY once, whichever failure state it ends.

        Two states end here, and until 2026-09-22 only the first did: a
        vendor served from ``_last_good``, and a vendor whose last-good key
        aged past the bound and was answering failures again. The second was
        the louder one to be left in — the operator read "answering failures
        again" and was never told it stopped.
        """
        recovered = (
            vendor_id in self._serving_stale
            or vendor_id in self._past_stale_bound
        )
        was_stale = vendor_id in self._serving_stale
        self._serving_stale.discard(vendor_id)
        self._past_stale_bound.discard(vendor_id)
        self._no_key_logged.discard(vendor_id)
        self._transient_logged.discard(vendor_id)
        self._hub_down_logged.discard(vendor_id)
        if recovered:
            logger.info(
                "model-gateway: vendor %s key resolves again%s",
                vendor_id,
                "; no longer serving the last-known-good one" if was_stale
                else " after answering failures",
            )

    # ── v0.2.111: which key NAMES a vendor uses ─────────────────────────
    def candidate_names(self, vendor: Vendor) -> tuple[str, ...]:
        """The names resolution tries for ``vendor``, in order.

        With no entry (or no plan source) these are ``vendor.secret_keys``,
        exactly as before. With an entry: its names when fallback is allowed,
        else its PRIMARY only — "fallback off" means the other names are not
        tried even when the primary is not in any store."""
        return self._names_in_force.get(vendor.vendor_id) or tuple(vendor.secret_keys)

    def plan_of(self, vendor_id: str) -> Optional[tuple[tuple[str, ...], bool]]:
        """The entry last read for ``vendor_id`` (``None`` = no entry)."""
        return self._plans.get(vendor_id)

    def _names_for(self, vendor: Vendor) -> tuple[str, ...]:
        """The names in force: :func:`vco_lib.gateway_vendor_keys.candidate_names`'s
        rule, minus the names that are COOLING when fallback is allowed. When
        every name is cooling the whole list is used, in order — the gateway
        never refuses a request locally for a cooldown it inferred."""
        plan = self._plans.get(vendor.vendor_id)
        if plan is None:
            return tuple(vendor.secret_keys)
        names, fallback = plan
        if not fallback:
            return tuple(names[:1])
        live = tuple(n for n in names if self.cooling_until(vendor.vendor_id, n) is None)
        return live or tuple(names)

    def _sync_plan(self, vendor: Vendor) -> None:
        """Read the vendor's entry (one stat of the contract file) and apply
        a change at once — the LIVE SWITCH. Called once per lookup, before
        the cache is consulted, so the request after the file changed is the
        first one served by the new name. No plan source: nothing happens."""
        if self._key_plan is None:
            return
        vendor_id = vendor.vendor_id
        try:
            plan = self._key_plan(vendor_id)
        except Exception as exc:  # noqa: BLE001 — a reader bug must never fail a chat
            logger.error(
                "model-gateway: reading the key-name choice for vendor %s failed: %s; "
                "keeping the names in force", vendor_id, exc,
            )
            return
        self._plans[vendor_id] = plan
        self._apply_names(vendor, "the key-name choice changed")

    def _apply_names(self, vendor: Vendor, why: str) -> None:
        """Recompute the names in force (the plan, minus cooling names) and
        switch when they changed. No I/O: a cooldown that ENDED is noticed
        here, on the next lookup, which is how a cooled key comes back
        without a restart."""
        vendor_id = vendor.vendor_id
        names = self._names_for(vendor)
        previous = self._names_in_force.get(vendor_id)
        self._names_in_force[vendor_id] = names
        if previous is not None and previous != names:
            self._switch_names(vendor, previous, names, why=why)

    # ── v0.2.111: a refused key cools; the next one serves ───────────────
    def fallback_allowed(self, vendor: Vendor) -> bool:
        """True when the vendor's entry lists more than one name and allows
        them to serve as fallbacks. With no entry: False (nothing changes)."""
        plan = self._plans.get(vendor.vendor_id)
        return plan is not None and bool(plan[1]) and len(plan[0]) > 1

    def wall_now(self) -> float:
        """The wall clock cooldowns are measured on (injectable for tests)."""
        return self._wall_clock()

    def cooling_until(self, vendor_id: str, name: str) -> Optional[float]:
        """Wall-clock end of ``name``'s cooldown, or ``None`` when it is not
        cooling (an expired cooldown is dropped here — it ends by itself)."""
        entry = self._cooling.get((vendor_id, name))
        if entry is None:
            return None
        if self._wall_clock() >= entry[0]:
            self._cooling.pop((vendor_id, name), None)
            return None
        return entry[0]

    def next_name(self, vendor: Vendor, after: str) -> Optional[str]:
        """The name a retry after ``after`` was refused would use: the first
        name in force that is not ``after`` and not cooling, or ``None``."""
        if not self.fallback_allowed(vendor):
            return None
        for name in self._plans[vendor.vendor_id][0]:  # type: ignore[index]
            if name != after and self.cooling_until(vendor.vendor_id, name) is None:
                return name
        return None

    def mark_cooling(self, vendor: Vendor, name: str, *, until: float, reason: str) -> None:
        """Remember that the upstream refused ``name`` (exhausted, rate
        limited or invalid) until ``until`` (wall clock), and move the vendor
        to the next name at once. Names and times only are logged."""
        vendor_id = vendor.vendor_id
        self._cooling[(vendor_id, name)] = (float(until), reason)
        logger.warning(
            "model-gateway: vendor %s key %r refused by the upstream (%s); cooling "
            "until %s — requests use the next key meanwhile",
            vendor_id, name, reason,
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until)),
        )
        self._apply_names(vendor, f"key {name!r} is cooling ({reason})")

    def key_states(self, vendor: Vendor) -> list[dict]:
        """``/health``'s per-key rows for a vendor WITH an entry: name, role,
        ``ok``/``cooling`` and until when. Names and times only."""
        plan = self._plans.get(vendor.vendor_id)
        if plan is None:
            return []
        in_use = self._last_served.get(vendor.vendor_id)
        rows = []
        for index, name in enumerate(plan[0]):
            until = self.cooling_until(vendor.vendor_id, name)
            reason = self._cooling.get((vendor.vendor_id, name), (0.0, None))[1]
            rows.append({
                "name": name,
                "primary": index == 0,
                "state": "cooling" if until is not None else "ok",
                "cooling_until": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
                    if until is not None else None
                ),
                "reason": reason if until is not None else None,
                "in_use": name == in_use,
                "used": index == 0 or bool(plan[1]),
            })
        return rows

    def note_served(self, vendor_id: str, name: Optional[str]) -> None:
        """Record which name served the vendor's last request (``/health``)."""
        if name:
            self._last_served[vendor_id] = name

    def _switch_names(
        self, vendor: Vendor, previous: tuple[str, ...], names: tuple[str, ...],
        *, why: str = "the key-name choice changed",
    ) -> None:
        """Drop what was resolved under the old names.

        The ordinary cache slot goes, so the next lookup resolves the new
        names. The last-known-good key is kept ONLY when the name it came from
        is still one of the new names: then serving it through a hub outage
        serves a key the user still allows, and the first successful
        resolution replaces it with the new primary. A key whose name was
        removed is never served again — not even stale.
        """
        vendor_id = vendor.vendor_id
        self._generation[vendor_id] = self._generation.get(vendor_id, 0) + 1
        self._cache.pop(vendor_id, None)
        good = self._last_good.get(vendor_id)
        if good is not None and good.result.resolved_from not in names:
            self._last_good.pop(vendor_id, None)
            self._serving_stale.discard(vendor_id)
            self._past_stale_bound.discard(vendor_id)
        self._no_key_logged.discard(vendor_id)
        self._transient_logged.discard(vendor_id)
        self._hub_down_logged.discard(vendor_id)
        logger.info(
            "model-gateway: vendor %s now uses key names %s (were %s) — %s; the "
            "next request resolves %r, no restart",
            vendor_id, ", ".join(names), ", ".join(previous), why, names[0],
        )

    def resolve(self, vendor: Vendor) -> KeyResult:
        """Blocking resolution. Callers on the event loop use :meth:`aresolve`."""
        self._sync_plan(vendor)
        return self._resolve_synced(vendor)

    def _resolve_synced(self, vendor: Vendor) -> KeyResult:
        """:meth:`resolve` once the key-name choice has been read."""
        now = self._clock()
        entry = self._cache.get(vendor.vendor_id)
        if entry is not None:
            if entry.result.key:
                ttl = self._ttl_s
            elif entry.result.transient:
                ttl = min(self._ttl_s, TRANSIENT_RETRY_S)
            else:
                ttl = min(self._ttl_s, NEGATIVE_TTL_CAP_S)
            if now - entry.fetched_at < ttl:
                if entry.result.key:
                    return KeyResult(
                        key=entry.result.key,
                        state="cached",
                        resolved_from=entry.result.resolved_from,
                    )
                # A cached failure still serves the last-known-good key while
                # within the bound (issue 12): the negative cache exists to
                # stop resolver storms, not to 503 requests through them.
                stale = self._serve_stale(vendor, now, fresh=entry.result)
                if stale is not None:
                    return stale
                return entry.result

        generation = self._generation.get(vendor.vendor_id, 0)
        result = self._resolve_uncached(vendor)
        if self._generation.get(vendor.vendor_id, 0) != generation:
            # The key names changed WHILE this resolution ran (a background
            # refresh racing a live switch): its answer is about names no
            # longer in force, so it is returned to its own caller and never
            # cached, never made last-known-good.
            return result
        self._cache[vendor.vendor_id] = _CacheEntry(result=result, fetched_at=now)
        if result.key:
            self._last_good[vendor.vendor_id] = _CacheEntry(result=result, fetched_at=now)
            self._leave_stale(vendor.vendor_id)
            return result
        stale = self._serve_stale(vendor, now, fresh=result)
        if stale is not None:
            return stale
        return result

    async def aresolve(self, vendor: Vendor) -> KeyResult:
        """Resolve off the event loop.

        A cache hit is answered inline (no thread hop) so the common path
        costs nothing; only a real store lookup is offloaded. The key-name
        choice is read first (v0.2.111 — one stat of the contract file when
        the daemon supplies it), so a changed choice is never answered from
        the cache.
        """
        self._sync_plan(vendor)
        now = self._clock()
        entry = self._cache.get(vendor.vendor_id)
        if entry is not None and entry.result.key:
            if now - entry.fetched_at < self._ttl_s:
                return KeyResult(
                    key=entry.result.key,
                    state="cached",
                    resolved_from=entry.result.resolved_from,
                )
        # v0.2.102 (W6-AB): STALE-WHILE-REVALIDATE. When a last-known-good key
        # exists, a request never waits on the store: the expired entry is
        # refreshed on a background thread (one per vendor) and this request
        # is answered with the key it would have been served anyway if the
        # store were slow. A secret read may take tens of seconds on a busy
        # keychain (``SECRET_READ_TIMEOUT_SECONDS``) — that wait belongs to
        # the refresh, never to a chat. Only a vendor with NO good key yet
        # waits for its first resolution. Scoped to an entry that merely
        # EXPIRED (a key) or whose last attempt was TRANSIENT: after a
        # DEFINITE miss the synchronous path below runs, so the serve-stale
        # bound still stops serving a key the store says is gone. A hub that
        # is NOT THERE (v0.2.105) belongs to that same "the store could not be
        # asked" family: the key is served from the last-known-good store and
        # the next hub attempt happens on the refresh thread.
        good = self._last_good.get(vendor.vendor_id)
        if (
            entry is not None
            and (entry.result.key or entry.result.transient
                 or entry.result.hub_unreachable)
            and good is not None
            and good.result.key
        ):
            self._start_refresh(vendor)
            return KeyResult(
                key=good.result.key,
                state="cached",
                resolved_from=good.result.resolved_from,
            )
        return await asyncio.to_thread(self._resolve_synced, vendor)

    def _start_refresh(self, vendor: Vendor) -> None:
        """Start (at most one) background re-resolution for ``vendor``."""
        task = self._refreshing.get(vendor.vendor_id)
        if task is not None and not task.done():
            return
        task = asyncio.get_running_loop().create_task(
            asyncio.to_thread(self._resolve_synced, vendor),
            name=f"model-gateway-key-refresh-{vendor.vendor_id}",
        )
        self._refreshing[vendor.vendor_id] = task

        def _done(t: "asyncio.Task[KeyResult]", vendor_id: str = vendor.vendor_id) -> None:
            if self._refreshing.get(vendor_id) is t:
                del self._refreshing[vendor_id]
            if not t.cancelled() and t.exception() is not None:
                # `resolve` reports its own failures; an exception escaping it
                # is a bug — logged, never raised into the event loop.
                logger.error(
                    "model-gateway: background key refresh for vendor %s failed: %s",
                    vendor_id,
                    t.exception(),
                )

        task.add_done_callback(_done)

    async def wait_for_refreshes(self) -> None:
        """Await every in-flight background refresh (tests, shutdown)."""
        pending = [t for t in self._refreshing.values() if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def aresolve_named(self, vendor: Vendor, name: str) -> KeyResult:
        """Read the ONE key ``name``, past the cache and the names in force.

        For a request that must use another key than the vendor's current one
        without moving every other request to it: a key whose plan lacks one
        MODEL still serves the rest, so it is not cooled."""
        return await asyncio.to_thread(self._resolve_uncached, vendor, (name,))

    def _resolve_uncached(
        self, vendor: Vendor, only: Optional[tuple[str, ...]] = None,
    ) -> KeyResult:
        getter = self._getter
        if getter is None:
            try:
                getter = _default_getter()
            except Exception as exc:  # noqa: BLE001 — reported, never swallowed
                logger.error(
                    "model-gateway: secrets resolver unavailable for vendor %s: %s",
                    vendor.vendor_id,
                    exc,
                )
                return KeyResult(
                    problem=(
                        "the vct-secrets resolver could not be imported "
                        f"({exc}). This is a broken install: re-run "
                        "`python install.py`."
                    ),
                )
            self._getter = getter

        # The EFFECTIVE scope, not the raw pin. With no pin `agent_secrets`
        # would fall back to `Path.cwd()` itself — which for a boot unit is
        # the state root, not a registered project, so tier 1 (the hub's
        # per-project `/env`, the ONLY route to an OS-keychain key) was
        # skipped and every shared key the user saved in the launcher was
        # unreachable. Passing the resolved default makes the DEFAULT scope
        # this daemon's own install root, through which the shared bucket
        # resolves. Resolved once per call so a moved cwd cannot make two
        # keys in the same request answer from two different scopes.
        scope_arg = self.effective_project
        failures: list[str] = []
        unavailable: list[str] = []
        hub_down: list[str] = []
        revive_asked = False
        # v0.2.111: the names IN FORCE — the user's choice for this vendor
        # when there is one, else its declared `secret_keys` (unchanged).
        names = only or self.candidate_names(vendor)
        for key_name in names:
            try:
                value = getter(key_name, project=scope_arg)
            except Exception as exc:  # noqa: BLE001 — every resolver error is a miss
                if _is_hub_unreachable(exc):
                    # v0.2.105: tier 1 was not REACHED at all — the key was
                    # never consulted. Distinct from a busy store, and the
                    # distinction is what the 503 message has to carry. It is
                    # also the one trigger for the hub revive (once per call).
                    hub_down.append(key_name)
                    if not revive_asked:
                        revive_asked = True
                        self._revive_hub(vendor)
                if _is_store_unavailable(exc):
                    # v0.2.102: NOT a miss — the store could not be read right
                    # now (hub timed out / keychain busy). The next name is still tried (it may live in
                    # the file store), but a total failure is reported as
                    # transient below, never as "no key found".
                    unavailable.append(key_name)
                # agent_secrets raises a family of typed errors (not found,
                # access denied, hub unreachable, keychain locked). All of them
                # mean "no key from this name"; the TYPE is preserved in the
                # message so the user sees whether it was absent or refused.
                # Relaying the exception text is safe on the value axis: every
                # message that family constructs is built from key NAMES, store
                # PATHS and hub state (read in vco_lib/agent_secrets.py), never
                # from a resolved value — and on this branch no value exists.
                failures.append(f"{key_name}: {type(exc).__name__}: {exc}")
                continue
            if value and value.strip():
                logger.info(
                    "model-gateway: resolved key %r for vendor %s",
                    key_name,
                    vendor.vendor_id,
                )
                return KeyResult(
                    key=value.strip(),
                    state="resolved",
                    resolved_from=key_name,
                )
            failures.append(f"{key_name}: resolved but empty")

        if unavailable:
            return self._transient_result(vendor, unavailable, failures)

        if hub_down:
            return self._hub_outage_result(vendor, hub_down, failures)

        scope = self.describe_scope()
        # The scope is diagnosed only HERE, on the miss: a resolution that
        # answered needs no diagnosis, and the hub round-trip this costs is
        # exactly the one a user staring at "no key found" wants paid. It also
        # makes /health definitive from the first failed vendor request
        # onwards, without /health itself ever touching a store.
        scope_note = ""
        if self._probe_on_miss:
            verdict = self.probe_scope()
            if verdict.resolvable is False:
                scope_note = (
                    f" THE SCOPE ITSELF DOES NOT RESOLVE ({verdict.project!r}): "
                    f"{verdict.reason} Until that is fixed no key stored in the "
                    "OS keychain can be found, whatever its name."
                )
        # Name the two places a key can actually BE PUT, not merely the fact
        # that none was found. Both write the SHARED scope — the gateway's
        # default, and what the owner's 2026-09-17 ruling asks for; the
        # per-project override comes last because it is the exception.
        problem = (
            f"no key found for vendor {vendor.vendor_id!r}. Tried "
            f"{', '.join(repr(k) for k in names)} in {scope}. "
            "Put it in the SHARED scope: the launcher's Secrets panel with "
            "scope 'shared' (OS keychain), or `vct set --shared --key "
            f"{names[0]}` (file store, ~/.vct-secrets/shared/). "
            f"To use one project's OWN key instead, set {SCOPE_ENV}=<that "
            "project's path> for the gateway — a project key outranks the "
            "shared one. The gateway picks any of these up "
            "within its key-cache TTL without a restart. "
            f"Resolver detail: {'; '.join(failures) if failures else 'no attempt made'}"
            f"{scope_note}"
        )
        if vendor.vendor_id not in self._no_key_logged:
            self._no_key_logged.add(vendor.vendor_id)
            logger.log(
                self._miss_log_level,
                "model-gateway: no key for vendor %s (tried %s). Said once "
                "per vendor until it resolves again, not once per attempt.",
                vendor.vendor_id,
                ", ".join(names),
            )
        return KeyResult(problem=problem)

    def _revive_hub(self, vendor: Vendor) -> None:
        """Ask the reviver to start the hub (v0.2.105). Never raises.

        Once per resolution; the reviver itself rate-limits machine-wide and
        does nothing while the hub is alive or an update holds the gate, so a
        burst of failing requests costs one pid-file read each. A spawn is
        logged at WARNING — it is the one line that explains why keys come
        back a few seconds later."""
        reviver = self._hub_reviver
        if reviver is None:
            return
        try:
            state = reviver()
        except Exception as exc:  # noqa: BLE001 — a revive is best-effort
            logger.warning(
                "model-gateway: vct-hub is not reachable and starting it failed: %s",
                exc,
            )
            return
        if state == "started":
            logger.warning(
                "model-gateway: vct-hub was not running (vendor %s key read); "
                "started it — keychain keys resolve again once it is up",
                vendor.vendor_id,
            )
        elif state == "failed":
            logger.warning(
                "model-gateway: vct-hub is not running and could not be started; "
                "see <vct_root>/logs/hub-revive.log",
            )

    def _transient_result(
        self, vendor: Vendor, unavailable: list[str], failures: list[str]
    ) -> KeyResult:
        """The answer for "the secret store could not be asked right now" (the
        hub's 503 ``keychain_unavailable``, or — v0.2.102 W6-AB — a hub that did
        not answer in time) — a retryable condition, not a missing key. Logged
        once per vendor until it resolves again, like the miss line."""
        if vendor.vendor_id not in self._transient_logged:
            self._transient_logged.add(vendor.vendor_id)
            logger.warning(
                "model-gateway: vendor %s key: secret store temporarily unavailable "
                "(the OS keychain is busy or vct-hub did not answer in time); "
                "retrying every %ds. Said once per vendor until it resolves again.",
                vendor.vendor_id,
                TRANSIENT_RETRY_S,
            )
        return KeyResult(
            problem=(
                f"vendor {vendor.vendor_id!r} key: secret store busy — the store "
                "is temporarily unavailable (the OS keychain is busy or vct-hub did "
                "not answer in time), so the key may well exist; retrying is safe "
                f"(asked for {', '.join(repr(k) for k in unavailable)}); the gateway "
                f"asks the store again within {TRANSIENT_RETRY_S}s. "
                f"Resolver detail: {'; '.join(failures)}"
            ),
            transient=True,
        )

    def _hub_outage_result(
        self, vendor: Vendor, hub_down: list[str], failures: list[str]
    ) -> KeyResult:
        """The answer for "vct-hub could not be reached at all" (v0.2.105).

        The 2026-10-21/22 field report is the spec. The hub had been down for
        ~2 days; a subagent's request answered 503 whose text was the
        SCAFFOLDING of the scope diagnostic — "this daemon is running out of
        <path>, a different path from the pin … clearing
        ``VCT_MODEL_GATEWAY_SECRET_PROJECT`` restores the default" — for a
        cause that had nothing to do with the scope. An operator reading that
        edits a variable; the hub stays down.

        So this message names the outage FIRST, says plainly that the keychain
        was never consulted and that the key therefore may well exist, and
        carries NO scope remedy at all: while tier 1 is unreachable no scope
        can help, and offering one is the misleading hint this replaces. The
        scope is still REPORTED (as an observation, in
        :attr:`KeyResult.problem`'s tail), never prescribed.

        ``hub_unreachable`` is set so :meth:`_serve_stale` can answer with the
        last-known-good key whatever its age, and so the caller
        (:meth:`aresolve`) can keep serving it without waiting on a store that
        is not there.
        """
        if vendor.vendor_id not in self._hub_down_logged:
            self._hub_down_logged.add(vendor.vendor_id)
            from vco_lib.update_gate import hub_stopped_for_update  # noqa: PLC0415

            # An update stopped the hub on purpose: expected, so not a warning
            # (it buried the update's real error in its stderr tail).
            logger.log(
                logging.INFO if hub_stopped_for_update() else logging.WARNING,
                "model-gateway: vendor %s key: vct-hub is NOT RUNNING, so the "
                "OS keychain was never consulted (tried %s). This is a hub "
                "outage, not a missing key — start it (the launcher starts it "
                "automatically, or run `vct-hub --start-if-not-running`) and "
                "the gateway answers within seconds, with no restart. Said "
                "once per vendor until the hub answers again.",
                vendor.vendor_id,
                ", ".join(self.candidate_names(vendor)),
            )
        first_key = self.candidate_names(vendor)[0]
        return KeyResult(
            problem=(
                f"vendor {vendor.vendor_id!r} key: vct-hub is NOT RUNNING — "
                "the hub is the only route to a key held in the OS keychain, "
                "so the keychain was never consulted and the key MAY WELL "
                "EXIST there. This is "
                "not a missing key and not a scope problem: start the hub "
                "(the launcher starts it automatically, or run "
                "`vct-hub --start-if-not-running`) and the gateway picks the "
                "key up within seconds — no restart, no re-entry, no config "
                "change. If it is not in any store yet, put it in the SHARED "
                "scope: the launcher's Secrets panel with scope 'shared' (OS "
                "keychain), or `vct set --shared --key "
                f"{first_key}` (file store, ~/.vct-secrets/shared/ — this one "
                "works without the hub). "
                f"(asked for {', '.join(repr(k) for k in hub_down)}; "
                # Reported, never prescribed: no remedy here may point at the
                # secret scope while the scope could not be consulted.
                f"scope in force: {self.effective_project!r} "
                f"[{self.scope_origin()}]) "
                f"Resolver detail: {'; '.join(failures)}"
            ),
            hub_unreachable=True,
        )


__all__ = [
    "DEFAULT_SERVE_STALE_MAX_AGE_S",
    "HubReviver",
    "default_hub_reviver",
    "InstallRootResolver",
    "KeyPlanSource",
    "KeyResult",
    "NEGATIVE_TTL_CAP_S",
    "SCOPE_ENV",
    "ScopeProber",
    "ScopeStatus",
    "SecretGetter",
    "TRANSIENT_RETRY_S",
    "VendorKeyResolver",
]
