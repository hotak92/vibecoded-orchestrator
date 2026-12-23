# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE home for which address VCO uses to CONNECT to this machine (v0.2.113).

``localhost`` is a name with two addresses. On Windows ``::1`` comes first and
a refused loopback connection is only reported after about 2 seconds, while
VCO's services listen on ``127.0.0.1``: every new connection to
``http://localhost:<port>`` cost 2 seconds there (measured: urllib 2.05 s,
requests 2.03 s, httpx 2.3 s; ``127.0.0.1``: 1-20 ms).

Two rules, both here:

* **A service VCO runs itself** is addressed as :data:`CONNECT_LOOPBACK`.
  VCO publishes it on ``127.0.0.1`` or ``0.0.0.0`` (``VCT_BIND_HOST``), never
  on ``::1`` alone. The endpoint row still says ``localhost``;
  ``vco_lib.service_endpoints.render_url`` renders the address.
* **An address the user configured with** ``localhost`` stays as written, in
  the files, in messages and in the ``Host`` header. :func:`install` makes this
  process try the address that answers first: at the first connection to a port
  both loopback addresses are tried at the same time, 127.0.0.1 wins when it
  answers, and the answer is remembered for the process. No address is ever
  dropped, only the order changes. Linux and macOS refuse a closed loopback port
  at once, so nothing is installed there.

On Windows ``vco_lib/__init__.py`` installs it, so every VCO Python process has it,
whatever client it uses (urllib, requests, httpx, aiohttp all ask
``socket.getaddrinfo``). gRPC resolves names on its own; its callers pass
:func:`connect_host`.

The Rust clients hold the same order in
``vct_launcher_core::services::loopback_http`` (reqwest races the two families
by itself, so only the order is set there).
"""
from __future__ import annotations

import socket
import time
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "CONNECT_LOOPBACK", "connect_host", "connect_spelling", "install", "is_localhost_name",
    "same_service_address",
]

#: The loopback address VCO connects to. MUST MATCH the Rust
#: ``service_endpoints::CONNECT_LOOPBACK``.
CONNECT_LOOPBACK = "127.0.0.1"

#: How long the first connection to a port may take to learn which loopback
#: address answers. A listening loopback port answers within a millisecond; the
#: cap is only reached when nothing listens (and Windows does not say so yet).
_PROBE_CAP_S = 0.25
#: How much longer 127.0.0.1 may take than ::1 and still win.
_V4_GRACE_S = 0.05

_V4 = socket.AF_INET
_V6 = socket.AF_INET6

#: port -> the address family that answered. Only real answers are kept.
_ANSWERED: "dict[int, int]" = {}

_system_getaddrinfo = socket.getaddrinfo


def is_localhost_name(host: object) -> bool:
    """Is *host* the NAME ``localhost`` (any case, optional final dot)? The
    literal addresses are not: there is nothing to choose for them."""
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return isinstance(host, str) and host.strip().rstrip(".").lower() == "localhost"


def _start(family: int, address: str, port: int) -> Optional[socket.socket]:
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return None
    try:
        sock.setblocking(False)
        sock.connect_ex((address, port))
    except OSError:
        sock.close()
        return None
    return sock


def _probe(port: int) -> Optional[int]:
    """The loopback family that accepts a connection on *port*, 127.0.0.1
    first; ``None`` when neither did within :data:`_PROBE_CAP_S`."""
    import selectors  # noqa: PLC0415 - only the first connection needs it

    pending = {family: sock for family, address in ((_V4, CONNECT_LOOPBACK), (_V6, "::1"))
               if (sock := _start(family, address, port)) is not None}
    if not pending:
        return None
    socks = list(pending.values())
    v6_answered = False
    deadline = time.monotonic() + _PROBE_CAP_S
    try:
        with selectors.DefaultSelector() as selector:
            for family, sock in pending.items():
                selector.register(sock, selectors.EVENT_WRITE, family)
            while pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                for key, _events in selector.select(left):
                    family = key.data
                    sock = pending.pop(family)
                    selector.unregister(sock)
                    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0:
                        continue
                    if family == _V4:
                        return _V4
                    v6_answered = True
                    deadline = min(deadline, time.monotonic() + _V4_GRACE_S)
    except (OSError, ValueError):
        return None
    finally:
        for sock in socks:
            sock.close()
    return _V6 if v6_answered else None


def _answering_family(port: int) -> int:
    """The family to try first on *port*; 127.0.0.1 when nothing answers."""
    known = _ANSWERED.get(port)
    if known is None:
        known = _probe(port)
        if known is None:
            return _V4
        _ANSWERED[port] = known
    return known


def _port_number(port: object) -> int:
    try:
        number = int(port)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0
    return number if 0 < number <= 65535 else 0


def _getaddrinfo(host: Any, port: Any, family: int = 0, type: int = 0,  # noqa: A002
                 proto: int = 0, flags: int = 0) -> "list[Any]":
    """``socket.getaddrinfo``; for ``localhost`` the answering address first."""
    infos = _system_getaddrinfo(host, port, family, type, proto, flags)
    if not is_localhost_name(host) or flags & socket.AI_PASSIVE:
        return infos  # another name, or a server choosing where to listen
    families = {info[0] for info in infos}
    if not {_V4, _V6} <= families:
        return infos
    number = _port_number(port) if type in (0, socket.SOCK_STREAM) else 0
    first = _answering_family(number) if number else _V4
    return sorted(infos, key=lambda info: info[0] != first)


def install() -> None:
    """Make this process try the answering loopback address first. Safe to
    call twice."""
    global _system_getaddrinfo
    if getattr(socket.getaddrinfo, "_vco_loopback_order", False):
        return
    _system_getaddrinfo = socket.getaddrinfo
    _getaddrinfo._vco_loopback_order = True  # type: ignore[attr-defined]
    socket.getaddrinfo = _getaddrinfo  # type: ignore[assignment]


def connect_host(host: str, port: int) -> str:
    """*host* for a client that resolves names itself (gRPC): the answering
    loopback address when *host* is ``localhost``, else *host* unchanged. An
    IPv6 address comes back in brackets."""
    if not is_localhost_name(host):
        return host
    return "[::1]" if _answering_family(port) == _V6 else CONNECT_LOOPBACK


def connect_spelling(url: str) -> str:
    """*url* with the host name ``localhost`` written as
    :data:`CONNECT_LOOPBACK`; any other text unchanged. Pure."""
    try:
        parts = urlsplit(url)
        if not is_localhost_name(parts.hostname or "") or "@" in parts.netloc:
            return url
        port = parts.port
    except ValueError:
        return url
    netloc = CONNECT_LOOPBACK if port is None else f"{CONNECT_LOOPBACK}:{port}"
    return urlunsplit(parts._replace(netloc=netloc))


def same_service_address(left: object, right: object) -> bool:
    """Are two recorded values the same address, ``localhost`` and
    ``127.0.0.1`` being two spellings of one? Any other difference counts.
    For values that are not URLs this is plain equality. Pure."""
    if left == right:
        return True
    return (isinstance(left, str) and isinstance(right, str)
            and connect_spelling(left) == connect_spelling(right))
