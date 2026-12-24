# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Bounded HTTP helper shared by every embedding adapter.

v0.2.70 FIX A — total per-request deadline for embed POSTs
==========================================================

Background — the wedge this fixes
---------------------------------
Each embed adapter (:mod:`ollama`, :mod:`codeembed`, :mod:`openai`)
used to call ``session.post(url, ..., timeout=self.timeout)`` directly.
``requests`` interprets a scalar ``timeout`` as ``(connect, read)`` where
the *read* component is the **maximum gap between received bytes**, NOT a
total wall-clock deadline for the whole request. A backend that keeps the
socket open and dribbles a byte (or a TCP keep-alive) more often than
``timeout`` seconds therefore **resets the read clock on every dribble and
never trips the timeout** — the request hangs forever.

That is exactly what was observed on the ``install.py --update`` seed path:
an arctic re-embed of 2587 shared-KG nodes on CPU sat in I/O-wait on Ollama
for ~34 min (sockets open, no forward progress) until a manual kill, because
the scalar 180s read-gap timeout could not catch a no-forward-progress wedge.

The fix (per the maintainer's standing ruling)
-----------------------------------------------
The maintainer forbids any process/node/file-level timeout (a process kill
on a slow-but-healthy seed strands the user mid-install — worse than slow).
The ONLY permitted guard granularity is the single embed HTTP request — i.e.
ONE chunk (KG single-text embed) or ONE batch (docs/code batch embed). Both
are a single ``session.post`` call. A node may contain ~1000 chunks; each
chunk is a SEPARATE POST, so bounding the POST bounds the chunk/batch and is
never per-node, per-file, or per-process.

:func:`bounded_post` runs the ``session.post`` under a hard *total* wall-clock
deadline on a daemon thread of its own + :meth:`concurrent.futures.Future.result`.
If the full request (connect + send + receive headers + receive body) has not
completed within ``timeout`` seconds, the call abandons the in-flight socket
and raises ``requests.Timeout`` — which every adapter already wraps as
``RuntimeError`` and surfaces to the caller. The sync loop then logs that one
chunk's failure and moves on, instead of hanging the whole process.

Why this does NOT kill a slow-but-progressing chunk
---------------------------------------------------
The deadline is the SAME generous value the scalar timeout used (default 660s
since v0.2.102 r2 — it must EXCEED the CodeEmbed server's queue wait
(``CODE_EMBED_QUEUE_WAIT_SECS``, 600s default; see ``vco_lib/retry_after.py``),
and remains far above the observed ~30s/chunk arctic-on-CPU boundary; raisable
via ``VCT_EMBED_REQUEST_TIMEOUT_SECS``). A chunk that *completes* under the
deadline returns its real response before the future deadline elapses — it is
never aborted. Only a request that makes no forward progress past the deadline
(the dribble/hung-socket wedge) is failed. The original scalar
``(connect, read)`` timeout is still passed to ``requests`` underneath as a
faster floor for the clean connection-refused / fully-silent-socket cases.

Thread-abandonment caveat
--------------------------
When the deadline fires we cannot forcibly kill the thread (Python has no safe
thread-cancel); it is parked in I/O-wait. Its socket is shut down
(:func:`_hang_up`), so the read it waits in ends and the thread unwinds: a run
against a backend that never finishes holds a thread and a socket per request in
flight, not per request ever sent. It holds no locks the caller needs.

Each POST gets its OWN daemon thread (v0.2.113), not a slot in a pool. Before,
a pool of four served every POST: after four abandoned ones each later request
waited in the queue for the whole deadline and failed without being sent. Pool
threads are also joined at interpreter exit, so a single abandoned request kept
the process from ending. A thread is created at most once per embed request,
which costs microseconds against a request of milliseconds to minutes.
"""

from __future__ import annotations

import concurrent.futures
import socket
import sys
import threading

import requests

#: How long :func:`_hang_up` looks for the read an abandoned thread waits in.
_HANG_UP_TRIES = 50
_HANG_UP_PAUSE_S = 0.01


def _hang_up(thread: threading.Thread) -> None:
    """Shut down the socket *thread* is reading its HTTP answer from.

    Every such read, of the headers or the body, plain or TLS, waits inside
    ``socket.SocketIO.readinto``, whose frame names the socket. Neither
    ``requests`` nor ``urllib3`` hands it out before the headers are in, and
    closing the response from here would wait for the lock that read holds. The
    thread is outside that call only for the moment it takes in a byte, hence
    the few tries. A thread not found reading (still connecting or sending) is
    ended by the timeout ``requests`` was given.
    """
    for _ in range(_HANG_UP_TRIES):
        frame = sys._current_frames().get(thread.ident or 0)
        while frame is not None:
            reader = frame.f_locals.get("self") if frame.f_code.co_name == "readinto" else None
            if isinstance(reader, socket.SocketIO):
                try:
                    reader._sock.shutdown(socket.SHUT_RDWR)  # type: ignore[attr-defined]
                except (OSError, AttributeError):
                    pass  # closed in this very moment
                return
            frame = frame.f_back
        thread.join(_HANG_UP_PAUSE_S)
        if not thread.is_alive():
            return


def bounded_post(
    session: requests.Session,
    url: str,
    *,
    timeout: float,
    **post_kwargs: object,
) -> requests.Response:
    """POST ``url`` on ``session`` under a TOTAL per-request wall-clock deadline.

    This is a drop-in replacement for ``session.post(url, timeout=timeout,
    **kwargs)`` that additionally bounds the *whole* request (not just the
    inter-byte read gap) by ``timeout`` seconds. See the module docstring for
    why the scalar ``requests`` timeout alone cannot catch a dribbling-socket
    wedge.

    The underlying ``session.post`` still receives ``timeout`` as its scalar
    ``(connect, read)`` value — that remains the fast floor for clean failures
    (connection refused, fully-silent socket). The added Future-deadline is the
    backstop for the no-forward-progress case.

    Args:
        session: The (pooled) ``requests.Session`` to issue the POST on.
        url: Target URL.
        timeout: Total wall-clock deadline in seconds for the entire request.
            Must be positive (callers resolve it from
            ``VCT_EMBED_REQUEST_TIMEOUT_SECS`` / the shipped default — 660s
            since v0.2.102 r2 — both guaranteed positive).
        **post_kwargs: Forwarded verbatim to ``session.post`` (``json=``,
            ``headers=``, ``data=``, ...). A caller-supplied ``timeout`` in
            ``post_kwargs`` is ignored in favour of the explicit ``timeout``
            argument (one deadline, no ambiguity).

    Returns:
        The :class:`requests.Response` from the completed POST.

    Raises:
        requests.Timeout: If the full request does not complete within
            ``timeout`` seconds (the wedge case). Also raised when the
            underlying ``requests`` scalar timeout fires first.
        requests.RequestException: Any other transport error raised by
            ``session.post`` (connection refused, DNS failure, ...), propagated
            unchanged so adapters' existing ``except RequestException`` handlers
            keep working.
    """
    # The scalar timeout floor still applies inside requests; drop any stray
    # timeout kwarg so we control it from one place.
    post_kwargs.pop("timeout", None)

    def _do_post() -> requests.Response:
        return session.post(url, timeout=timeout, **post_kwargs)  # type: ignore[arg-type]

    future: "concurrent.futures.Future[requests.Response]" = concurrent.futures.Future()

    def _run() -> None:
        try:
            future.set_result(_do_post())
        except BaseException as exc:  # noqa: BLE001 — re-raised by future.result()
            future.set_exception(exc)

    thread = threading.Thread(target=_run, name="embed-bounded-post", daemon=True)
    thread.start()
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError as exc:
        # The request made no forward progress within the total deadline.
        # Hang up, so the worker's read ends and it unwinds, and surface a
        # Timeout the adapters already handle. We do NOT call future.cancel():
        # the worker is mid-blocking-IO and cannot be cancelled.
        _hang_up(thread)
        raise requests.Timeout(
            f"embed request to {url} exceeded total deadline of {timeout}s "
            "(no forward progress — wedged/dribbling backend); failing this "
            "request so the sync can continue"
        ) from exc
