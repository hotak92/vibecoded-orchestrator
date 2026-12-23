# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Reusable helpers for safe Weaviate GraphQL interaction.

Centralizes the "inspect errors[] array BEFORE consuming data" pattern
that v0.2.42-v0.2.45's recurring re-embed bug was rooted in. See
knowledge/concepts/silent-zero-fallback-antipattern.md (instance #3) +
knowledge/concepts/mcp-loud-fail-error-pattern.md (GraphQL errors[]
sub-pattern).

By GraphQL convention, errors can be present even on HTTP 200 OK
responses. The bug pattern is:

    body = json.loads(resp.read())
    objs = body.get("data", {}).get("Get", {}).get(coll, []) or []
    # ^ silently coalesces (200 OK + errors[]) -> [] -> "0 objects found"

Callers should instead use ``post_graphql_safe`` (one-call wrapper) or
``check_graphql_errors`` (just the errors gate) so they inherit the
protection by default.

v0.2.92 W18 — this module is also the HOME OF RECORD for the tri-state
:class:`ProbeResult` (``present`` / ``absent`` / ``unknown``) and for the ONE
class-existence probe :func:`probe_class_listing`. The rule it exists to
enforce: *a check that cannot distinguish "I could not determine this" from
"this is fine" is not a check.* Three shipped helpers used to answer "which
classes exist?" by returning ``[]`` on a transport failure, so an unreachable
Weaviate and an empty Weaviate were the same answer — and one consumer of that
answer widened a destructive recommendation because of it.

It lives HERE, rather than in a module of its own, because
``weaviate_helpers`` is ``vco_lib``'s dependency-free leaf (stdlib imports
only), so every other ``vco_lib`` module — including the sqlite-only
``config_projection`` — can import it with no risk of an import cycle. The
merge lane may hoist :class:`ProbeResult` next to ``vco_lib.doctor``'s
``STATUS_*`` constants; the two vocabularies already share the word that
matters (``unknown``) and ``tests/test_v0292_wp2_class_probe_ssot.py`` pins
them equal so they cannot drift apart before that happens.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable, Generic, Optional, TypeVar
from vco_lib.service_probe_http import open_url

# Default Weaviate HTTP port. Single source of truth for the "no explicit
# WEAVIATE_URL" fallback across every Python caller (project_init,
# weaviate_schema, install.py all mirror this constant — converged here in
# v0.2.77 Part 7a so the fallback can never drift).
DEFAULT_WEAVIATE_PORT = 8081

# Default gRPC port for the weaviate-client v4 `connect_to_custom` calls.
DEFAULT_GRPC_PORT = 50052


# ═══════════════════════════════════════════════════════════════════════════
# v0.2.92 W18 — the tri-state probe result
# ═══════════════════════════════════════════════════════════════════════════
#
# Three states, never two:
#
#   present  the probe RAN and the thing is there (``_value`` carries it)
#   absent   the probe RAN and the thing is genuinely NOT there
#   unknown  the probe COULD NOT RUN — this is not evidence of anything
#
# ``unknown`` is the whole point. Before this type, "Weaviate is down" and
# "Weaviate has no such class" produced the identical value (``[]`` / ``None``
# / ``False``), so a guard that consumed it could not tell a missing thing
# from a missing answer.
#
# The state strings deliberately reuse ``vco_lib.doctor``'s vocabulary for the
# one word that carries the meaning: ``PROBE_UNKNOWN == doctor.STATUS_UNKNOWN``
# ("unknown"). The doctor answers a HEALTH question (ok/problem/unknown); this
# answers an EXISTENCE question (present/absent/unknown). Same third state,
# same rule, different domain — pinned equal by test so a future consolidation
# has nothing to reconcile.

#: The probe RAN; the thing exists.
PROBE_PRESENT = "present"
#: The probe RAN; the thing genuinely does not exist.
PROBE_ABSENT = "absent"
#: The probe COULD NOT RUN. NOT "absent". Same string as
#: ``vco_lib.doctor.STATUS_UNKNOWN`` by design.
PROBE_UNKNOWN = "unknown"

#: Every legal :attr:`ProbeResult.state` value.
PROBE_STATES = (PROBE_PRESENT, PROBE_ABSENT, PROBE_UNKNOWN)

T = TypeVar("T")


class ProbeUnavailable(RuntimeError):
    """A caller tried to consume a probe that could not run.

    Raised by :meth:`ProbeResult.require`. Carries ``what`` (the question the
    probe was asking) and ``reason`` (why it could not be answered) so the
    message a user eventually sees names both.
    """

    def __init__(self, what: str, reason: str) -> None:
        self.what = what
        self.reason = reason
        super().__init__(
            f"could not determine {what}: {reason} "
            "(this is NOT evidence of absence — refuse to act on it)"
        )


class ProbeResult(Generic[T]):
    """Tri-state answer to an existence question.

    Construct through :meth:`present` / :meth:`absent` / :meth:`unknown`;
    consume through :meth:`require` (loud) or :meth:`or_none` (the
    ``Optional`` view). ``.state`` is one of :data:`PROBE_STATES`.

    **The value is deliberately not a public attribute** and the three
    accidental collapses are deliberately fatal:

        if listing: ...        -> TypeError  (was: unknown reads as truthy)
        if not listing: ...    -> TypeError  (was: unknown reads as empty)
        for c in listing: ...  -> TypeError  (was: unknown iterates as empty)
        len(listing)           -> TypeError  (was: unknown measures as 0)
        listing or []          -> TypeError

    A caller that has not decided what "could not determine" means for its own
    decision therefore fails loudly at the first use, instead of quietly
    reading the unknown state as "fine". That is the mechanism; the docstring
    is only the explanation.
    """

    __slots__ = ("state", "what", "_value", "_reason")

    def __init__(
        self,
        state: str,
        what: str,
        value: Optional[T] = None,
        reason: str = "",
    ) -> None:
        if state not in PROBE_STATES:
            raise ValueError(
                f"ProbeResult state must be one of {PROBE_STATES!r}, "
                f"got {state!r}"
            )
        self.state = state
        self.what = what
        self._value = value
        self._reason = reason

    # ── construction ────────────────────────────────────────────────────

    @classmethod
    def present(cls, value: T, *, what: str) -> "ProbeResult[T]":
        """The probe ran and found ``value``."""
        return cls(PROBE_PRESENT, what, value=value)

    @classmethod
    def absent(
        cls, *, what: str, value: Optional[T] = None
    ) -> "ProbeResult[T]":
        """The probe ran and the thing is genuinely not there.

        ``value`` is the canonical "nothing" for the domain — ``[]`` for a
        listing (so :meth:`require` stays iterable), ``None`` for a scalar.
        """
        return cls(PROBE_ABSENT, what, value=value)

    @classmethod
    def unknown(cls, reason: str, *, what: str) -> "ProbeResult[T]":
        """The probe could NOT run. ``reason`` says why, for the user."""
        return cls(PROBE_UNKNOWN, what, reason=reason)

    # ── queries ─────────────────────────────────────────────────────────

    def is_present(self) -> bool:
        return self.state == PROBE_PRESENT

    def is_absent(self) -> bool:
        """True only when the probe RAN and proved the thing is not there."""
        return self.state == PROBE_ABSENT

    def is_unknown(self) -> bool:
        """True when the probe could not run. Never conflate with absence."""
        return self.state == PROBE_UNKNOWN

    def is_known(self) -> bool:
        """True when the probe ran at all (present OR absent)."""
        return self.state != PROBE_UNKNOWN

    @property
    def reason(self) -> str:
        """Why the probe could not run. ``""`` when it ran."""
        return self._reason

    # ── consumption ─────────────────────────────────────────────────────

    def require(self) -> T:
        """Return the value, or raise :class:`ProbeUnavailable` if unknown.

        The default consumption path: a caller that has no answer for "could
        not determine" gets an exception rather than a wrong answer.
        """
        if self.state == PROBE_UNKNOWN:
            raise ProbeUnavailable(self.what, self._reason)
        return self._value  # type: ignore[return-value]

    def or_none(self) -> Optional[T]:
        """The ``Optional`` view: ``None`` means COULD NOT CHECK.

        This is the ``Optional[list]`` convention the guard lane arrived at
        independently (``None`` = query failed, ``[]`` = read and empty) —
        reuse it rather than inventing another.

        Only correct where the ABSENT value is itself not ``None`` (a listing,
        whose absent value is ``[]``). For a SCALAR probe whose absent value
        is ``None`` this re-creates the very conflation the type removes, so
        branch on :meth:`is_unknown` there instead.
        """
        if self.state == PROBE_UNKNOWN:
            return None
        return self._value

    # ── the collapse guards (the mechanism) ─────────────────────────────

    def __bool__(self) -> bool:
        raise TypeError(
            f"ProbeResult({self.what!r}) is tri-state and has no truth value: "
            "`if probe:` would read 'could not determine' as 'fine'. "
            "Use .is_present() / .is_absent() / .is_unknown()."
        )

    def __iter__(self) -> Any:
        raise TypeError(
            f"ProbeResult({self.what!r}) is not iterable: iterating would read "
            "'could not determine' as 'empty'. Use .require() (raises when "
            "unknown) or .or_none()."
        )

    def __len__(self) -> int:
        raise TypeError(
            f"ProbeResult({self.what!r}) has no length: len() would read "
            "'could not determine' as 0. Use .require() or .or_none()."
        )

    # ── plumbing ────────────────────────────────────────────────────────

    def __repr__(self) -> str:
        if self.state == PROBE_UNKNOWN:
            return f"ProbeResult(unknown, what={self.what!r}, reason={self._reason!r})"
        return (
            f"ProbeResult({self.state}, what={self.what!r}, "
            f"value={self._value!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ProbeResult):
            return NotImplemented
        return (
            self.state == other.state
            and self.what == other.what
            and self._value == other._value
            and self._reason == other._reason
        )

    __hash__ = None  # type: ignore[assignment]  # mutable-by-convention


#: The question :func:`probe_class_listing` answers, used in every message.
WHAT_CLASS_LISTING = "which classes exist in Weaviate"


def probe_class_listing(
    weaviate_url: Optional[str] = None,
    *,
    timeout: float = 10.0,
    request: Optional[Callable[..., tuple[int, bytes]]] = None,
) -> "ProbeResult[list[str]]":
    """ONE ``GET /v1/schema`` -> a tri-state listing of every class name.

    This is the single home for "which classes exist on this server?". Every
    other class-existence question in ``vco_lib`` routes through it, so no
    caller can re-invent the ``[]``-on-transport-failure shape.

    Returns:
        * ``present`` — the schema was read and names at least one class;
          :meth:`~ProbeResult.require` gives the names in server order.
        * ``absent`` — the schema was read and holds no classes;
          :meth:`~ProbeResult.require` gives ``[]``.
        * ``unknown`` — the schema could NOT be read: transport failure,
          non-200, unparsable body, or a payload with no ``classes`` array.
          **Never** rendered as an empty listing.

    A payload without a usable ``classes`` array is deliberately ``unknown``
    rather than ``absent``: a live Weaviate always answers ``{"classes": [...]}``
    (empty array on a fresh server), so a missing array means we did not
    understand the response — and "conservative" here means refusing, not
    reporting an empty server. Same choice
    ``project_init.probe_classes_exist`` already makes.

    ``request`` is a test seam with the :func:`http_request` signature; the
    default is resolved at call time so ``mock.patch`` on this module's
    ``http_request`` also works. Never raises.
    """
    base = (weaviate_url or weaviate_url_default()).rstrip("/")
    url = f"{base}/v1/schema"
    req = request or http_request
    try:
        status, body = req("GET", url, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — could not check != absent
        return ProbeResult.unknown(
            f"GET {url} failed: {type(exc).__name__}: {exc}",
            what=WHAT_CLASS_LISTING,
        )
    if status != 200:
        return ProbeResult.unknown(
            f"GET {url} -> HTTP {status}", what=WHAT_CLASS_LISTING,
        )
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return ProbeResult.unknown(
            f"GET {url} -> unparsable response: {type(exc).__name__}: {exc}",
            what=WHAT_CLASS_LISTING,
        )
    classes = payload.get("classes") if isinstance(payload, dict) else None
    if not isinstance(classes, list):
        return ProbeResult.unknown(
            f"GET {url} -> response carries no 'classes' array",
            what=WHAT_CLASS_LISTING,
        )
    names = schema_class_names_ordered({"classes": classes})
    if not names:
        return ProbeResult.absent(what=WHAT_CLASS_LISTING, value=[])
    return ProbeResult.present(names, what=WHAT_CLASS_LISTING)


def schema_class_names_ordered(schema: object) -> "list[str]":
    """Class names in a Weaviate ``/v1/schema`` payload, in PAYLOAD ORDER.

    The order-preserving shape of :func:`schema_class_names` — same rule, one
    implementation. :func:`probe_class_listing` needs it because its result is
    shown to a human and Weaviate's own ordering is the least surprising one;
    every other caller compares membership and takes the set.
    """
    if not isinstance(schema, dict):
        return []
    entries = schema.get("classes")
    if not isinstance(entries, list):
        return []
    out: "list[str]" = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("class")
        if isinstance(name, str) and name:
            out.append(name)
    return out


def schema_class_names(schema: object) -> "set[str]":
    """Every class NAME in a Weaviate ``/v1/schema`` payload, as ``set[str]``.

    ONE home for "read the class names out of a schema response" (v0.2.96).
    The comprehension had grown to five hand-written copies in ``install.py``
    alone plus this module, ``codegraph_ref_dedup``, ``install_weaviate`` and
    ``doctor`` — each with a slightly different filter, and three of them
    yielding ``str | None`` because ``c.get("class")`` is untyped. That is not
    a cosmetic difference: a ``None`` in the set flows into ``sorted()`` and
    into class-name comparisons, which is where three of the ``install.py``
    type errors came from when that file joined the pyright gate.

    Every non-conforming entry is dropped rather than represented: a schema
    entry that is not a dict, or whose ``class`` is missing / not a string /
    empty, is not a class name. Returns an empty set for any payload shape
    this cannot read (no ``classes`` array, not a dict) — callers already
    treat "no classes" as "nothing of ours is here", and inventing a
    distinction they do not consume would be the wrong kind of precision.
    """
    return set(schema_class_names_ordered(schema))


def weaviate_url_default() -> str:
    """Resolve the base Weaviate HTTP URL from the environment.

    **This function is the FLOOR of the resolution chain, not a competitor to
    it.** Every call-site spells ``weaviate_url or weaviate_url_default()``,
    so an explicitly-resolved URL always wins and this is reached only when
    the layers above are silent. Those layers are, and must stay, above it:

    * The Weaviate **instance** is machine-global, not per-project. The hub
      serves, and the env projection writes, ONE machine resolution
      (:mod:`vco_lib.service_endpoints`, mirrored in Rust — v0.2.97).
      ``launcher.db`` does carry
      a per-row ``project_kg_bindings.weaviate_url`` ("override; NULL = use
      launcher default"), but **no resolver reads it** — it is only ever
      PRESERVED across rewrites. That is stated in
      ``launcher/src-tauri/src/commands/binding_reconcile.rs``, which also
      records what must change on the day it becomes a real resolver leg.
    * The launcher does not *compete* with the env — it **writes** the env.
      ``vco_lib/config_projection.py`` projects the DB-resolved port into
      ``.claude/settings.json`` and ``.claude/env`` as ``WEAVIATE_URL`` AND
      ``WEAVIATE_PORT`` together, and ``install.py``'s two env writers emit
      the same pair from one port. The resolver that produces them never
      reads them back. So these variables are the *transport* of
      the DB value, which is why reading them here cannot invert it.
    * The MACHINE resolvers read no env at all (v0.2.97): Python
      :mod:`vco_lib.service_endpoints` and its Rust mirror
      ``vct-launcher-core/src/services/service_endpoints.rs`` resolve the
      launcher.db ``service_endpoints`` row → compiled default.
      ``vct-launcher-core/src/config.rs`` carries no endpoint any more and
      reads neither ``vct-config.toml``'s ``weaviate_url`` nor
      ``VCT_WEAVIATE_URL``; it only WARNS at startup when the retired
      ``VCT_WEAVIATE_URL`` is still exported. ``WEAVIATE_URL`` /
      ``WEAVIATE_PORT`` are therefore purely the client-side transport of
      the row, which is the only thing this function reads.

    Do NOT make this function reach into ``launcher.db`` or the hub. It is
    ``vco_lib``'s stdlib-only leaf and is called from hooks and shipped
    templates; the DB is consulted by the resolver layer above (see
    ``vco_lib/collection_repair.py::_resolve_project_context``, which is
    hub-first and reports which source answered).

    **Precedence — highest first. Both knobs may be set at once; the more
    specific statement wins:**

    1. ``WEAVIATE_URL`` — a complete URL the user stated. It names the scheme,
       the host AND the port, so it outranks a bare port. Used verbatim.
    2. ``WEAVIATE_PORT`` — a port for the canonical localhost host, i.e.
       ``http://127.0.0.1:<port>``. This is the knob a user reaches for when
       Weaviate is merely on a different port of the same machine (the
       ``.env`` / compose surface documents it that way), and it is the level
       that was BROKEN until v0.2.96: the fallback jumped straight to (3), so
       every caller but ``install.py`` addressed the wrong port — at best a
       connection refused, at worst a DIFFERENT install's Weaviate listening
       on 8081.
    3. :data:`DEFAULT_WEAVIATE_PORT` — ``http://127.0.0.1:8081``.

    So ``WEAVIATE_URL`` set ⇒ (2) and (3) are never consulted, *including*
    when ``WEAVIATE_PORT`` disagrees with the port inside the URL. That case
    is not a conflict to reconcile: a full URL is the stronger statement, and
    silently rewriting its port would make ``WEAVIATE_URL`` unable to mean
    what it says.

    An **empty or whitespace-only** value at either level is treated as
    UNSET, not as a literal. ``WEAVIATE_URL=""`` in a ``.env`` is a
    mis-populated variable, never a request for the empty URL — the same
    coercion ``KG_COLLECTION`` already gets. Surrounding whitespace is
    stripped (a ``.env`` written on Windows and sourced on Linux carries a
    trailing ``\\r``, which would otherwise be pasted into the URL).

    A ``WEAVIATE_PORT`` that is not a number is interpolated ANYWAY rather
    than being discarded back to (3). A typo'd port must fail loudly at
    connect time; quietly resolving it to 8081 would send the caller to
    whatever else is on the canonical port, which is the exact harm this
    function's level (2) exists to prevent.

    Read from the environment on EACH call (never cached at import) so tests
    and hooks that mutate ``os.environ`` between calls see the live value.
    """
    url = (os.environ.get("WEAVIATE_URL") or "").strip()
    if url:
        return url
    port = (os.environ.get("WEAVIATE_PORT") or "").strip()
    return f"http://127.0.0.1:{port or DEFAULT_WEAVIATE_PORT}"


def http_request(
    method: str,
    url: str,
    *,
    body: Optional[dict] = None,
    timeout: float = 30.0,
) -> tuple[int, bytes]:
    """Thin urllib wrapper. Returns ``(status, body_bytes)``. Never raises on
    non-2xx — the caller decides what to do.

    On an :class:`urllib.error.HTTPError` the error body is drained and
    returned alongside the HTTP code so the caller can inspect Weaviate's
    reason. Transport errors (connection refused, DNS, timeout) still raise —
    callers that want a soft-fail wrap the call in try/except themselves
    (matching the historical project_init / weaviate_schema contract).
    """
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with open_url(req, timeout=timeout) as resp:
            return (resp.status, resp.read())
    except urllib.error.HTTPError as e:
        # Drain the error body so the caller can inspect Weaviate's reason.
        try:
            return (e.code, e.read())
        except Exception:
            return (e.code, b"")


def fetch_schema(
    name: str, weaviate_url: Optional[str] = None
) -> Optional[dict]:
    """GET /v1/schema/<name>. Returns the schema dict on 200, None on 404,
    raises :class:`RuntimeError` on any other status.

    Transport errors (server unreachable) propagate from :func:`http_request`
    — the caller catches them when it wants a soft-fail.
    """
    base = (weaviate_url or weaviate_url_default()).rstrip("/")
    status, body = http_request("GET", f"{base}/v1/schema/{name}")
    if status == 200:
        return json.loads(body.decode("utf-8"))
    if status == 404:
        return None
    raise RuntimeError(
        f"GET /v1/schema/{name} → HTTP {status}: {body[:200]!r}"
    )


# v0.2.92 W18: ``list_classes`` (``[]`` on any transport failure) was REMOVED,
# not re-homed. It was the fourth copy of the class-listing question and the
# only one with no caller at all — a loaded gun kept for a user who never
# arrived. :func:`probe_class_listing` above answers the same question without
# the conflation; ``.require()`` reproduces the old shape for anyone who wants
# a plain list, minus the silent lie.


def _split_http_url_parts(url: str) -> "tuple[str, str, int]":
    """``(scheme, host, port)`` — the one parse behind :func:`split_http_url`
    and :func:`connect_v4`. The scheme comes from ``urlsplit`` and is
    therefore lower-cased (``HTTPS://h`` is https); the host is the bare
    hostname (IPv6 without brackets)."""
    from urllib.parse import urlsplit

    text = url.strip()
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    scheme = parts.scheme or "http"
    host = parts.hostname or "localhost"
    try:
        port = parts.port
    except ValueError:
        return scheme, host, DEFAULT_WEAVIATE_PORT
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def split_http_url(url: str) -> "tuple[str, int]":
    """``(host, port)`` of a Weaviate HTTP URL.

    v0.2.100 WP-18B: the service-endpoint render
    (:func:`vco_lib.service_endpoints.render_url`) ELIDES a scheme's default
    port (``https://weaviate.example.com``, ``http://gpu.lan``), and brackets
    an IPv6 host (``http://[::1]:8090``). The old inline parse took the text
    after the last ``:`` as the port, so both shapes fell back to 8081 — and
    ``[::1]`` split into host ``[``. A URL without a port now means its
    scheme's default (443 / 80, scheme case-insensitive), as it does
    everywhere else; a scheme-less ``host:port`` is read as ``http``; an
    unparsable port still falls back to :data:`DEFAULT_WEAVIATE_PORT`. The
    host is returned BARE (``::1``); :func:`connect_v4` re-brackets it for
    the client, which formats ``f"{host}:{port}"`` itself.
    """
    _scheme, host, port = _split_http_url_parts(url)
    return host, port


def _client_host(host: str) -> str:
    """``host`` as weaviate-client needs it: an IPv6 literal bracketed, since
    the client builds ``f"{scheme}://{host}:{port}"`` / ``f"{host}:{port}"``
    unbracketed (review R18-11)."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


_PYPI_CHECK_PATCHED = False


def disable_weaviate_client_pypi_check() -> bool:
    """No-op weaviate-client's PyPI version lookup (v0.2.102 W4-E).

    weaviate-client 4.x's ``ConnectionV4.connect`` runs
    ``GET https://pypi.org/pypi/weaviate-client/json`` on EVERY connect that
    does not pass ``skip_init_checks=True`` — a network round-trip to pypi.org
    per MCP start / CLI connect that VCO does not need (version pinning is
    requirements' job). The client has NO dedicated flag for it (checked
    against the installed 4.21.0 source: ``skip_init_checks`` is the only
    knob, and it also drops the gRPC startup ping), so the NARROWEST disable
    is replacing ``_ConnectionBase._check_package_version`` with a no-op.
    Everything else is untouched: the server meta/version fetch, the
    readiness checks, and — for the callers that deliberately pass
    ``skip_init_checks=False`` (kg-sync batch paths, the query CLI) — the
    gRPC startup ping.

    Idempotent per process; returns True when the patch is (already) in
    place. Soft-fail: an unexpected client layout returns False and the
    connect proceeds exactly as before (the lookup is best-effort in the
    client too — its failure changes nothing).
    """
    global _PYPI_CHECK_PATCHED
    if _PYPI_CHECK_PATCHED:
        return True
    try:
        from weaviate.connect import v4 as _v4

        conn = getattr(_v4, "_ConnectionBase", None)
        if conn is None or not hasattr(conn, "_check_package_version"):
            return False

        def _no_pypi_check(self, colour):  # noqa: ANN001
            # Match the ORIGINAL's sync/async result SHAPE (review E1,
            # v0.2.102): weaviate-client 4.x's ``connect`` runs the return
            # value through ``executor.result`` (sync — asserts NOT an
            # Awaitable) or ``executor.aresult`` (async — ASSERTS it IS an
            # Awaitable). A bare ``None`` crashes every async connect with
            # ``skip_init_checks=False``; the original returns a coroutine
            # on the async leg (``weaviate/connect/v4.py``:
            # ``_check_package_version``), so the no-op must too.
            if colour == "async":

                async def _done() -> None:
                    return None  # best-effort warning skipped — see docstring

                return _done()
            return None  # best-effort warning skipped — see docstring

        conn._check_package_version = _no_pypi_check  # type: ignore[method-assign]
        _PYPI_CHECK_PATCHED = True
        return True
    except Exception:
        return False


def direct_grpc_config(host: str) -> Any:
    """``additional_config=`` for a weaviate client: gRPC to this machine never
    goes through a proxy (gRPC reads ``http_proxy`` by itself; the client's HTTP
    half does not). ``None``, the client's default, when *host* is another
    machine or no proxy variable is set."""
    from vco_lib.service_probe_http import (  # noqa: PLC0415
        is_loopback_host, proxy_variable_in_force,
    )

    if not is_loopback_host(host) or not proxy_variable_in_force(os.environ):
        return None
    from weaviate.classes.init import AdditionalConfig, GrpcConfig  # noqa: PLC0415

    return AdditionalConfig(
        grpc_config=GrpcConfig(channel_options=[("grpc.enable_http_proxy", 0)]))


def connect_v4(
    weaviate_url: Optional[str] = None,
    *,
    grpc_port: Optional[int] = None,
    grpc_secure: bool = False,
    http_secure: Optional[bool] = None,
    skip_init_checks: bool = True,
):
    """Late-import weaviate-client v4 and return a connected client.

    Single factory for the ``weaviate.connect_to_custom`` pattern that used
    to be hand-rolled in project_init, sync_knowledge_graph, and the MCP
    server with slightly divergent parameters. Converged here in v0.2.77
    Part 7a. The weaviate dependency is imported lazily so non-Weaviate code
    paths don't pull it.

    v0.2.102 W4-E: every connect through this factory also disables the
    client's PyPI version lookup (see
    :func:`disable_weaviate_client_pypi_check`) — one network call per
    connect that VCO does not need.

    Args:
        weaviate_url: e.g. ``http://127.0.0.1:8081``. Defaults to
            :func:`weaviate_url_default`.
        grpc_port: gRPC port. Defaults to ``$GRPC_PORT`` env or
            :data:`DEFAULT_GRPC_PORT` (50052). Callers with a different
            historical default MUST pass it explicitly.
        grpc_secure: TLS for the gRPC channel. Default False.
        http_secure: TLS for the HTTP channel. When None (default), derived
            from whether ``weaviate_url``'s scheme is ``https``
            (case-insensitive).
        skip_init_checks: pass-through to weaviate-client. Default True
            (matches the migrate/bootstrap contract — avoids a startup probe
            round-trip on every connect).
    """
    import weaviate  # noqa: WPS433  (intentional lazy import)

    from vco_lib.loopback_address import connect_host  # noqa: PLC0415

    disable_weaviate_client_pypi_check()
    url = weaviate_url or weaviate_url_default()
    scheme, host, port = _split_http_url_parts(url)
    host = _client_host(host)
    if grpc_port is None:
        grpc_port = int(os.environ.get("GRPC_PORT", str(DEFAULT_GRPC_PORT)))
    if http_secure is None:
        # From the PARSED scheme, so ``HTTPS://h`` is secure on the port
        # (443) that split chose for it (review R18-11).
        http_secure = scheme == "https"
    return weaviate.connect_to_custom(
        http_host=host,
        http_port=port,
        http_secure=http_secure,
        grpc_host=connect_host(host, port),
        grpc_port=grpc_port,
        grpc_secure=grpc_secure,
        skip_init_checks=skip_init_checks,
        additional_config=direct_grpc_config(host),
    )


#: Exception class-name fragments (lowercased) of weaviate-client failures that
#: ARE about reaching the server but whose names do not say "connect":
#: ``WeaviateStartUpError`` (the readiness probe failed),
#: ``WeaviateGRPCUnavailableError``, ``WeaviateTimeoutError``.
_CONNECT_SHAPED_CLASS_FRAGMENTS: tuple[str, ...] = ("startup", "unavailable", "timeout")


def is_connect_failure(exc: BaseException) -> bool:
    """True when ``exc`` (raised by :func:`connect_v4`) means Weaviate could
    not be REACHED — refused, reset, unreachable host, readiness probe failed,
    gRPC unavailable, timed out.

    v0.2.105: callers used to print "Failed to connect to Weaviate" for ANY
    exception raised near a connect, and one of them printed its own success
    line inside the same ``try`` — so a Windows ``'charmap' codec can't encode
    character '✅'`` from that print was reported to the user as a connection
    failure. The transport rule is :func:`vco_lib.retry_after.is_connection_error`
    (one home); this adds the weaviate-client class names it cannot know.
    ``OSError`` covers socket-level failures (``ConnectionError`` is one).
    """
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    for klass in type(exc).__mro__:
        name = klass.__name__.lower()
        if any(fragment in name for fragment in _CONNECT_SHAPED_CLASS_FRAGMENTS):
            return True
    from vco_lib.retry_after import is_connection_error  # noqa: PLC0415 - keep this module a leaf

    return is_connection_error(exc)


def describe_connect_failure(exc: BaseException, weaviate_url: Optional[str] = None) -> str:
    """The ONE user-facing sentence for an exception :func:`connect_v4` raised.

    A transport failure (:func:`is_connect_failure`) reads "Failed to connect
    to Weaviate at <url>"; anything else names its type and says it is NOT a
    connection failure, so a client bug or a bad argument is never sent off
    chasing a Weaviate that is up.
    """
    url = weaviate_url or weaviate_url_default()
    if is_connect_failure(exc):
        return f"Failed to connect to Weaviate at {url}: {exc}"
    return (
        f"Weaviate client setup failed at {url} with {type(exc).__name__}: {exc} "
        "(this is not a connection failure - Weaviate may well be up)"
    )


def parse_aggregate_count(status: int, body: bytes, class_name: str) -> Optional[int]:
    """The count carried by one ``{ Aggregate { <class> { meta { count } } } }``
    reply, or ``None`` when the reply does not carry one.

    Pure (no I/O) so every transport shares ONE reading of the reply. Only an
    integer ``meta.count`` in a reply WITHOUT a GraphQL ``errors`` array is a
    count. Everything else is "could not read", never 0:

    * a non-200 status;
    * a body that is not JSON, or not an object;
    * HTTP 200 with a non-empty ``errors`` array - the shape a resolver error
      produces (shard not ready, memory pressure, a timeout inside the server,
      a class that does not exist), usually with the class field ``null``;
    * the class field absent, ``null``, or an empty list;
    * a ``meta.count`` that is not a non-negative integer.

    v0.2.107 (DESTRUCTIVE-02): four copies of this parse returned 0 for a null
    or empty class field, and 0 is exactly what the destructive callers take as
    the licence to drop.
    """
    if status != 200:
        return None
    try:
        payload = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body)
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("errors"):
        return None
    data = payload.get("data")
    agg = data.get("Aggregate") if isinstance(data, dict) else None
    rows = agg.get(class_name) if isinstance(agg, dict) else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    meta = rows[0].get("meta")
    count = meta.get("count") if isinstance(meta, dict) else None
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    return count


def http_count_objects(
    class_name: str,
    weaviate_url: Optional[str] = None,
    *,
    absent_is_zero: bool = False,
    timeout: float = 10.0,
    request: Optional[Callable[..., "tuple[int, bytes]"]] = None,
) -> Optional[int]:
    """THE object count of a Weaviate class - the one home every VCO count
    goes through (v0.2.107, DESTRUCTIVE-02). One unfiltered GraphQL Aggregate;
    never a listing.

    Returns:
        int   - the server answered with an integer ``meta.count`` (0 = the
                class exists and is empty).
        None  - the count could NOT be read: Weaviate unreachable, a timeout,
                any exception, a non-200, an ``errors`` array on a 200, a null
                or empty class field, a malformed body, a class name that is
                not ``[A-Za-z0-9_]+``. See :func:`parse_aggregate_count`.

    CONTRACT FOR CALLERS: ``None`` is "unknown", never "empty". A caller that
    deletes, drops, verifies a copy, recovers a staging class or stamps a
    version on the strength of a count MUST leave the data alone on ``None``
    (and say so in a log line). Write ``if n is None: refuse`` - never
    ``if not n`` and never ``n or 0`` on a path that gates a delete.

    A class that does not exist also reads ``None`` (the server answers a
    missing class with an ``errors`` array). A caller that must tell "absent"
    from "unreadable" passes ``absent_is_zero=True``: when the Aggregate gave
    no count, ``GET /v1/schema/<class>`` is asked and exactly HTTP 404 - the
    server positively saying the class is not there - returns 0. Any other
    outcome of that probe stays ``None``.

    ``request`` is the transport, ``(method, url, *, body, timeout) ->
    (status, body_bytes)``; default :func:`http_request`. Modules that keep a
    module-local transport for their tests pass it. Never raises.
    """
    if not class_name or not class_name.replace("_", "").isalnum():
        return None
    send = request or http_request
    try:
        base = (weaviate_url or weaviate_url_default()).rstrip("/")
        query = "{ Aggregate { " f"{class_name} {{ meta {{ count }} }}" " } }"
        status, body = send("POST", f"{base}/v1/graphql", body={"query": query}, timeout=timeout)
        count = parse_aggregate_count(status, body, class_name)
    except Exception:
        return None
    if count is not None or not absent_is_zero:
        return count
    try:
        status, _ = send("GET", f"{base}/v1/schema/{class_name}", timeout=timeout)
    except Exception:
        return None
    return 0 if status == 404 else None


class WeaviateGraphQLError(Exception):
    """Raised when a Weaviate GraphQL response carries a non-empty errors array.

    Carries the full errors list for caller inspection. HTTP status is
    irrelevant — by GraphQL convention errors can be present even on 200 OK.
    """

    def __init__(self, errors: list[dict[str, Any]], ctx: str = ""):
        self.errors = errors
        self.ctx = ctx
        first = errors[0].get("message", "unknown") if errors else "unknown"
        super().__init__(f"{ctx}: {first[:200]}")


def check_graphql_errors(
    body: dict[str, Any],
    ctx: str = "graphql",
    on_error: Optional[Callable[[list[dict[str, Any]]], None]] = None,
) -> bool:
    """Returns True if errors array present (and calls on_error if given).
    Returns False if errors absent (caller should consume data normally).

    Pattern:
        body = json.loads(resp.read())
        if check_graphql_errors(body, ctx="ci10_diff_gate"):
            return {}  # or whatever the failure-path return is
        data = body["data"]  # safe to consume now

    on_error callback receives the errors list; useful for logging via
    the caller's _log_install_event or similar. Exceptions raised by the
    callback are swallowed so logging failure can never block the caller.
    """
    errors = body.get("errors")
    if not errors:
        return False
    if on_error:
        try:
            on_error(errors)
        except Exception:
            pass  # logging failure should never block the caller
    return True


def post_graphql_safe(
    weaviate_url: str,
    gql: dict[str, Any],
    ctx: str = "graphql",
    timeout: float = 30.0,
    on_error: Optional[Callable[[list[dict[str, Any]]], None]] = None,
) -> Optional[dict[str, Any]]:
    """POST a GraphQL query to Weaviate; return the ``data`` field on success,
    None on errors-array OR HTTP failure (caller decides recovery).

    ``on_error`` is called with the errors list when present. ``on_error`` is
    also called with a synthetic error-list when the HTTP transport fails
    (e.g., ``[{"message": "transport: <details>"}]``) so the caller has a
    single observability path.

    Example caller:
        def _batch_query_weaviate_content_hashes(coll, url):
            gql = {"query": f"{{ Get {{ {coll}(limit: 10000) "
                            f"{{ file_path content_hash }} }} }}"}
            data = post_graphql_safe(url, gql, ctx=f"hash-query-{coll}",
                                     on_error=lambda errs: log_warn(coll, errs))
            if data is None:
                return {}
            objs = data.get("Get", {}).get(coll) or []
            return {o["file_path"]: o.get("content_hash", "") for o in objs if o.get("file_path")}
    """
    try:
        req = urllib.request.Request(
            f"{weaviate_url}/v1/graphql",
            data=json.dumps(gql).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with open_url(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
    except Exception as exc:
        if on_error:
            try:
                on_error([{"message": f"transport: {exc}"}])
            except Exception:
                pass
        return None

    if check_graphql_errors(body, ctx=ctx, on_error=on_error):
        return None

    return body.get("data")
