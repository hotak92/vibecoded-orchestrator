# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE way VCO reaches a service endpoint over HTTP (probes: v0.2.97).

**A request to THIS machine never goes through a proxy** (v0.2.113, every call,
not only probes). VCO's services are addressed as ``127.0.0.1``, which the
Windows proxy exception ``<local>`` (names without a dot) and a
``NO_PROXY=localhost`` do not cover, so a healthy service looked dead. Every call
that can reach a local service uses one of these; any other host keeps the
user's proxy:

* urllib: :func:`open_url`; requests: :func:`service_session`, or
  ``proxies=proxies_for(url)`` on a single call; httpx: ``trust_env=not
  is_loopback_url(url)``. aiohttp reads no proxy unless told to.
* the weaviate client: its HTTP half reads no proxy; its gRPC half does, see
  ``vco_lib.weaviate_helpers.direct_grpc_config``.
* a child process that talks to a local service: :func:`add_loopback_to_no_proxy`.

``tests/test_v02113_loopback_proxy.py`` lists every remaining direct call with its
reason. Shell: ``curl --noproxy``, and in PowerShell a web session with an empty
``WebProxy``. Rust: ``vct_launcher_core::services::loopback_http``.

Probes
------

A probe asks one question — "does *this* endpoint answer as Weaviate /
Ollama / code-embed?" — so it must never be answered by some OTHER endpoint.
``urllib.request.urlopen`` follows 3xx redirects by default: an unrelated app
on 8080 (a dev proxy, a login page) answering ``302 https://elsewhere/…``
would make the probe leave the endpoint it was asked about — off loopback,
through whatever proxy the session exports — and read that answer as the
service's. Every service probe (the detector's ``default_fetch``, the
lifecycle's JSON health fetch, the adoption health check) opens its URL here
instead: a redirect is not followed, it surfaces as the 3xx
:class:`urllib.error.HTTPError` the callers already treat as "answers, but
not as the service".

The launcher/hub probe clients hold the same rule in Rust
(``vct_launcher_core::services::probe_http``).

A probe of THIS machine also never goes through a proxy (v0.2.97, R8 G10 —
the Python half of the launcher's R7b F19): urllib reads ``HTTP_PROXY`` and,
unlike a browser, does not exempt ``127.0.0.1`` / ``localhost`` on its own,
so with a proxy exported a loopback probe was answered by the proxy. A URL
whose host is loopback (:func:`is_loopback_host`) is opened without one; any
other host keeps the environment's proxy (it may be the only route to it).

A probe of the local model server's model listing carries its API key
(v0.2.111 NETX) ONLY when the URL's complete ``(scheme, host, port)`` origin
is the machine's own ``vco_managed`` ``local_models`` row and that origin is
loopback. The path alone is never evidence: old Ollama URLs, adopted external
rows, LAN candidates and foreign listeners on a local port are all probed
without the key. The listing paths are the server's
(:data:`vco_lib.local_model_server.llamacpp.KEY_GATED_PROBE_PATHS`). The
header comes from the one helper
(:func:`vco_lib.local_model_server.api_key.auth_headers`); a missing key for
the OWN endpoint raises
:class:`~vco_lib.local_model_server.api_key.LocalModelsKeyError` (the default
fetchers re-raise it — never a silent "not answering").
"""
from __future__ import annotations

import ipaddress
import urllib.parse
import urllib.request
from functools import lru_cache
from typing import Any, Mapping, MutableMapping, Optional, Union

__all__ = [
    "add_loopback_to_no_proxy", "is_loopback_host", "is_loopback_url", "key_origin_required",
    "open_no_redirect", "open_probe", "open_url", "probe_headers", "probe_key_required",
    "probe_reachable", "proxies_for", "proxy_variable_in_force", "service_session",
]


def is_loopback_host(host: str) -> bool:
    """Is *host* a loopback spelling (this machine)? ``localhost`` in any case
    (loopback by RFC 6761), any ``127.0.0.0/8`` address, ``::1`` with or
    without brackets, and the empty host (the rows' compiled default). Pure:
    no name is resolved — a name that merely RESOLVES to loopback
    (``localhost.localdomain``, an ``/etc/hosts`` alias) is not loopback here,
    so the answer never depends on the resolver at the moment of the call.

    MUST MATCH ``vct_launcher_core::services::service_endpoints::is_loopback_host``
    (Rust); ``tests/test_v0297_r8_g10_probe_loopback.py`` runs that function's
    own test table against this one."""
    bare = (host or "").strip().lstrip("[").rstrip("]")
    if not bare:
        return True
    if bare.isascii() and bare.lower() == "localhost":
        return True
    if "%" in bare:  # a zone id: Rust's address parser rejects it
        return False
    try:
        ip = ipaddress.ip_address(bare)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return ip == ipaddress.IPv6Address("::1")  # Rust: Ipv6Addr::is_loopback
    return ip.is_loopback


def is_loopback_url(url: str) -> bool:
    """Is *url*'s host this machine (:func:`is_loopback_host`)? A URL with no
    host (or that does not parse) is not."""
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        return False
    return bool(host) and is_loopback_host(host or "")


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Returning ``None`` from ``redirect_request`` makes urllib raise the
    3xx as an ``HTTPError`` instead of issuing a second request."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_RefuseRedirects())
#: For a loopback URL: no proxy (an empty ProxyHandler replaces the
#: environment's), no redirects.
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())


#: As ``urlopen`` (redirects followed), without a proxy.
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def open_url(request: "Union[str, urllib.request.Request]", timeout: float) -> Any:
    """``urllib.request.urlopen(request, timeout=…)``, never through a proxy when
    the host is this machine. With no proxy configured at all the two are the
    same, and ``urlopen`` is what is called."""
    url = request if isinstance(request, str) else request.full_url
    if is_loopback_url(url) and urllib.request.getproxies():
        return _DIRECT_OPENER.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - callers choose the scheme


def proxies_for(url: str) -> "Optional[dict[str, str]]":
    """``proxies=`` for one requests call: "no proxy" for this machine, else
    ``None`` (requests decides as usual)."""
    return {"http": "", "https": "", "all": ""} if is_loopback_url(url) else None


@lru_cache(maxsize=1)
def _service_session_class() -> Any:
    import requests  # noqa: PLC0415 - this module stays standard library only

    class ServiceSession(requests.Session):
        """Decides per URL: one session may reach a local service and a
        provider on the internet."""

        def merge_environment_settings(self, url: Any, proxies: Any, *args: Any,
                                       **kwargs: Any) -> Any:
            direct = None if proxies else proxies_for(str(url))
            return super().merge_environment_settings(url, direct or proxies, *args, **kwargs)

    return ServiceSession


def service_session() -> Any:
    """A ``requests.Session`` that never uses a proxy for this machine."""
    return _service_session_class()()


def proxy_variable_in_force(environ: Mapping[str, str]) -> bool:
    """Does *environ* set a proxy (any ``*_PROXY`` but ``NO_PROXY``)?"""
    return any(value and name.lower().endswith("_proxy") and name.lower() != "no_proxy"
               for name, value in environ.items())


def add_loopback_to_no_proxy(environ: MutableMapping[str, str]) -> None:
    """For the environment of a child that talks to a local service: add this
    machine's names to ``no_proxy`` / ``NO_PROXY``. The user's entries stay, in
    their order; both spellings are written, since a client that finds the
    lower-case one ignores the other.

    Does nothing when no proxy variable is in force, on purpose: any ``*_PROXY``
    variable makes urllib and requests ignore the Windows proxy setting
    altogether, and the child's internet calls would stop using it."""
    if not proxy_variable_in_force(environ):
        return
    lower, upper = environ.get("no_proxy"), environ.get("NO_PROXY")
    for name, value in (("no_proxy", lower if lower is not None else upper),
                        ("NO_PROXY", upper if upper is not None else lower)):
        entries = [e.strip() for e in (value or "").split(",") if e.strip()]
        if "*" not in entries:
            have = {e.lower() for e in entries}
            entries += [n for n in ("localhost", "127.0.0.1", "::1") if n not in have]
        environ[name] = ",".join(entries)


def _managed_local_models_row() -> Optional[Any]:
    """The recorded local-models row (``None`` before reconcile writes it)."""
    from vco_lib.service_endpoints import load_rows  # noqa: PLC0415

    return load_rows().get("local_models")


def key_origin_required(url: str, row: Optional[Any]) -> bool:
    """Whether *url* is exactly the own managed loopback local-models origin.

    Python SSOT for every keyed client as well as probes. The Rust mirror and
    both path-sensitive/path-independent decisions execute the shared fixture.
    The row's origin is the host it names or the address it is rendered at
    (``service_endpoints.render_host``: a ``localhost`` row is reached at
    127.0.0.1); no other loopback spelling counts.
    """
    if row is None or row.service != "local_models" or row.mode != "vco_managed":
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
        if port is None:
            port = {"http": 80, "https": 443}.get(parsed.scheme.lower())
        host = parsed.hostname
    except ValueError:
        return False
    if not host or port is None:
        return False
    from vco_lib.service_endpoints import render_host  # noqa: PLC0415

    row_host = str(row.host).strip().lstrip("[").rstrip("]")
    url_host = host.strip().lstrip("[").rstrip("]")
    return (
        parsed.scheme.lower() == str(row.scheme).lower()
        and url_host.casefold() in (row_host.casefold(), render_host(row))
        and port == row.port
        and is_loopback_host(row_host)
        and is_loopback_host(url_host)
    )


def probe_key_required(url: str, row: Optional[Any]) -> bool:
    """The own origin rule plus a local-models listing path."""
    from vco_lib.local_model_server.llamacpp import KEY_GATED_PROBE_PATHS  # noqa: PLC0415

    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return False
    return path.rstrip("/") in KEY_GATED_PROBE_PATHS and key_origin_required(url, row)


def probe_headers(url: str) -> dict[str, str]:
    """The key only for the own managed local-models listing origin."""
    if not probe_key_required(url, _managed_local_models_row()):
        return {}
    from vco_lib.local_model_server.api_key import auth_headers_for  # noqa: PLC0415

    return auth_headers_for(url)


def open_no_redirect(request: urllib.request.Request, timeout: float, *,
                     this_machine: bool = False) -> Any:
    """Open a prebuilt GET/POST request without EVER following a redirect.

    This is the one urllib transport rule for keyed requests as well as
    probes: a 3xx raises ``HTTPError`` at the original endpoint, so urllib
    cannot copy Authorization to another origin. Loopback bypasses proxies,
    and so does ``this_machine``: a host NAME the caller found to be loopback.
    """
    direct = this_machine or is_loopback_url(request.full_url)
    opener = _LOOPBACK_OPENER if direct else _OPENER
    return opener.open(request, timeout=timeout)  # noqa: S310 - scheme checked by callers


def open_probe(url: str, timeout: float) -> Any:
    """``urlopen(url, timeout=…)`` without following redirects, and without a
    proxy when *url* is loopback. Same return value and exceptions as
    ``urlopen`` (a 3xx raises ``HTTPError``); the local model server's listing
    carries its key (module docstring)."""
    request = urllib.request.Request(url, headers=probe_headers(url))
    return open_no_redirect(request, timeout)


def probe_reachable(url: str, timeout: float) -> Optional[str]:
    """*url* when it answers with a status below 400 through
    :func:`open_probe`, else ``None`` (refused, timed out, 4xx/5xx, a
    redirect). install.py's "is a service already running here?" check
    (``_detect_existing_services``). A missing local model server key is NOT
    "not running": :class:`~vco_lib.local_model_server.api_key.LocalModelsKeyError`
    propagates (v0.2.111 NETX)."""
    from vco_lib.local_model_server.api_key import LocalModelsKeyError  # noqa: PLC0415

    try:
        with open_probe(url, timeout) as resp:
            return url if int(resp.status) < 400 else None
    except LocalModelsKeyError:
        raise
    except Exception:  # noqa: BLE001 — every failure is "not answering"
        return None
