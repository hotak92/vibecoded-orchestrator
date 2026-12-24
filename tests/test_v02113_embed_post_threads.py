# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: embed requests a backend never finishes cost only themselves.

``bounded_post`` ran every POST on a pool of four threads and abandoned the
thread when the deadline fired. A backend that dribbles its answer keeps such a
thread busy past the socket timeout, so after four of them every later request
waited in the queue and timed out without being sent; and because pool threads
are joined at interpreter exit, the process could not end either.
"""
from __future__ import annotations

import socket
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest
import requests

from tests.common.child_env import child_env
from vco_lib.embedding_providers._http import bounded_post

REPO_ROOT = Path(__file__).resolve().parent.parent


class _Backend:
    """Answers ``/ok`` at once and dribbles any other answer until closed: one
    byte at a time, so ``requests``' own read timeout never fires (``/head``:
    already in the headers; any other: in the body)."""

    def __init__(self) -> None:
        self.closed = threading.Event()
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}"
        self.ok_requests = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                head = conn.recv(65536)
                if b" /ok " in head.split(b"\r\n", 1)[0]:
                    self.ok_requests += 1
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                    conn.shutdown(socket.SHUT_WR)
                    while conn.recv(65536):  # closed with unread bytes, Windows resets it
                        pass
                    return
                in_head = b" /head " in head.split(b"\r\n", 1)[0]
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: " if in_head else
                             b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
                while not self.closed.wait(0.05):
                    conn.sendall(b" ")
            except OSError:
                return

    def close(self) -> None:
        self.closed.set()
        self.server.close()


@pytest.fixture
def backend():
    server = _Backend()
    yield server
    server.close()


def test_a_request_is_sent_although_many_others_never_finish(backend: _Backend) -> None:
    session = requests.Session()
    for _ in range(6):
        with pytest.raises(requests.Timeout):
            bounded_post(session, f"{backend.url}/embed", timeout=0.3, json={})
    assert bounded_post(session, f"{backend.url}/ok", timeout=20, json={}).status_code == 200
    assert backend.ok_requests == 1


@pytest.mark.parametrize("path", ["/embed", "/head"])
def test_an_abandoned_request_gives_back_its_thread_and_socket(backend: _Backend, path: str) -> None:
    before = set(threading.enumerate())
    session = requests.Session()
    for _ in range(5):
        with pytest.raises(requests.Timeout):
            bounded_post(session, backend.url + path, timeout=0.3, json={})
    parked = [t for t in threading.enumerate()
              if t not in before and t.name == "embed-bounded-post"]
    for thread in parked:
        thread.join(timeout=10)
    assert not any(t.is_alive() for t in parked), "the backend is still dribbling"
    assert bounded_post(session, f"{backend.url}/ok", timeout=20, json={}).status_code == 200


def test_a_request_that_never_finishes_does_not_keep_the_process_alive(backend: _Backend) -> None:
    code = textwrap.dedent(f"""
        import requests
        from vco_lib.embedding_providers._http import bounded_post
        try:
            bounded_post(requests.Session(), {backend.url + '/embed'!r}, timeout=0.3, json={{}})
        except requests.Timeout:
            print("timed out")
    """)
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True,
                          encoding="utf-8", timeout=60, env=child_env())
    assert done.stdout.strip() == "timed out", done.stderr
    assert done.returncode == 0


def test_an_error_of_the_request_itself_reaches_the_caller() -> None:
    with pytest.raises(requests.ConnectionError):
        bounded_post(requests.Session(), "http://127.0.0.1:9/x", timeout=5, json={})
