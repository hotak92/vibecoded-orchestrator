# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which address VCO connects to on this machine (v0.2.113).

``localhost`` is ``::1`` first; VCO's services listen on ``127.0.0.1``, and on
Windows a refused loopback connection is reported after 2 seconds. These tests
use a FAKE resolver that answers ``::1`` first (what Windows does), so they say
the same thing on every OS.
"""
from __future__ import annotations

import http.server
import json
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.common.launcher_db_fixture import create_empty_launcher_db
from vco_lib import loopback_address as la
from vco_lib import service_endpoints as se
from vco_lib import settings_local_env as sle


class _Hosts(http.server.BaseHTTPRequestHandler):
    seen: "list[str]" = []

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        type(self).seen.append(self.headers["Host"])
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        return None


@pytest.fixture
def v4_server():
    _Hosts.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hosts)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture
def v6_port():
    try:
        listener = socket.create_server(("::1", 0), family=socket.AF_INET6)
    except OSError:
        pytest.skip("this machine has no IPv6 loopback")
    yield listener.getsockname()[1]
    listener.close()


@pytest.fixture(autouse=True)
def v6_first(monkeypatch):
    """The system resolver of a Windows machine: ``::1``, then 127.0.0.1."""
    def resolve(host, port, family=0, type=0, proto=0, flags=0):  # noqa: A002
        number = int(port or 0)
        kind = type or socket.SOCK_STREAM
        return [
            (socket.AF_INET6, kind, 6, "", ("::1", number, 0, 0)),
            (socket.AF_INET, kind, 6, "", ("127.0.0.1", number)),
        ]

    monkeypatch.setattr(la, "_system_getaddrinfo", resolve)
    monkeypatch.setattr(la, "_ANSWERED", {})
    monkeypatch.setattr(la._getaddrinfo, "_vco_loopback_order", True, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", la._getaddrinfo)


def _order(host, port, **kw):
    return [info[4][0] for info in socket.getaddrinfo(host, port, **kw)]


def test_importing_any_vco_module_installs_the_order_on_windows_only():
    code = ("import socket, sys; sys.platform = sys.argv[1]; import vco_lib; "
            "print(getattr(socket.getaddrinfo, '_vco_loopback_order', False))")
    for platform, installed in (("win32", "True"), ("linux", "False"), ("darwin", "False")):
        out = subprocess.run([sys.executable, "-c", code, platform], env=child_env(),
                             capture_output=True, text=True, encoding="utf-8")
        assert out.stdout.strip() == installed, (platform, out.stderr)


def test_installing_twice_changes_nothing():
    before = socket.getaddrinfo
    la.install()
    assert socket.getaddrinfo is before, "installing twice changes nothing"


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST", "localhost.", b"localhost"])
def test_localhost_starts_at_the_address_that_answers(v4_server, host):
    assert _order(host, v4_server) == ["127.0.0.1", "::1"]


def test_a_service_that_listens_only_on_v6_is_tried_there_first(v6_port):
    assert _order("localhost", v6_port) == ["::1", "127.0.0.1"]
    assert la.connect_host("localhost", v6_port) == "[::1]"


def test_the_answer_is_remembered_for_the_process(v4_server, monkeypatch):
    calls = []
    real = la._probe
    monkeypatch.setattr(la, "_probe", lambda port: calls.append(port) or real(port))
    for _ in range(5):
        _order("localhost", v4_server)
    assert calls == [v4_server]


def test_a_port_nobody_answers_is_asked_again(monkeypatch):
    answers = [None, socket.AF_INET6]
    monkeypatch.setattr(la, "_probe", lambda _port: answers.pop(0))
    assert _order("localhost", 5) == ["127.0.0.1", "::1"]
    assert _order("localhost", 5) == ["::1", "127.0.0.1"]


def test_a_slow_refusal_does_not_hold_the_first_connection(monkeypatch):
    """Windows: neither socket reports anything for 2 s. The cap ends it."""
    pairs = []

    def silent(_family, _address, _port):
        # A connected pair whose send buffer is full never becomes writable.
        left, right = socket.socketpair()
        left.setblocking(False)
        try:
            while True:
                left.send(b"x" * 65536)
        except (BlockingIOError, OSError):
            pass
        pairs.append(right)
        return left

    monkeypatch.setattr(la, "_start", silent)
    monkeypatch.setattr(la, "_PROBE_CAP_S", 0.05)
    assert la._probe(1) is None
    for right in pairs:
        right.close()


def test_only_connections_to_localhost_are_reordered(monkeypatch):
    monkeypatch.setattr(la, "_probe", lambda _p: pytest.fail("nothing to choose here"))
    assert _order("example.org", 80) == ["::1", "127.0.0.1"]
    assert _order("localhost", 80, flags=socket.AI_PASSIVE) == ["::1", "127.0.0.1"], \
        "a server choosing where to listen keeps the system's order"
    assert _order("localhost", None) == ["127.0.0.1", "::1"]
    assert _order("localhost", 80, type=socket.SOCK_DGRAM) == ["127.0.0.1", "::1"]


@pytest.mark.parametrize("client", ["urllib", "requests", "httpx", "http.client"])
def test_every_python_client_goes_straight_to_the_answering_address(
        v4_server, client, monkeypatch):
    """The address changes, the URL and the ``Host`` header do not."""
    tried = []
    real = socket.socket.connect

    class Spy(socket.socket):
        def connect(self, address):
            tried.append(address[0])
            return real(self, address)

    url = f"http://localhost:{v4_server}/x"
    monkeypatch.setattr(socket, "socket", Spy)
    if client == "urllib":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(url, timeout=5).close()
    elif client == "requests":
        session = pytest.importorskip("requests").Session()
        session.trust_env = False
        session.get(url, timeout=5)
    elif client == "httpx":
        pytest.importorskip("httpx").get(url, timeout=5, trust_env=False)
    else:
        import http.client

        conn = http.client.HTTPConnection("localhost", v4_server, timeout=5)
        conn.request("GET", "/x")
        conn.getresponse().read()
    assert tried == ["127.0.0.1"]
    assert _Hosts.seen == [f"localhost:{v4_server}"]


def test_grpc_gets_an_address_because_it_resolves_names_itself(v4_server):
    assert la.connect_host("localhost", v4_server) == "127.0.0.1"
    assert la.connect_host("gpu.lan", 50051) == "gpu.lan"
    assert la.connect_host("[::1]", 50051) == "[::1]"


def test_the_shared_weaviate_client_gives_grpc_the_address(v4_server, monkeypatch):
    weaviate = pytest.importorskip("weaviate")
    from vco_lib.weaviate_helpers import connect_v4

    seen: dict = {}
    monkeypatch.setattr(weaviate, "connect_to_custom", lambda **kw: seen.update(kw))
    connect_v4(f"http://localhost:{v4_server}", grpc_port=50052)
    assert (seen["http_host"], seen["grpc_host"]) == ("localhost", "127.0.0.1")


# ─── the text comparisons ───────────────────────────────────────────────


@pytest.mark.parametrize("left, right, same", [
    ("http://localhost:8081", "http://127.0.0.1:8081", True),
    ("http://LOCALHOST:8081/v1", "http://127.0.0.1:8081/v1", True),
    ("http://localhost:8081", "http://127.0.0.1:8082", False),
    ("http://localhost:8081", "https://127.0.0.1:8081", False),
    ("http://localhost:8081", "http://[::1]:8081", False),
    ("http://u@localhost:8081", "http://127.0.0.1:8081", False),
    ("http://localhost:bad", "http://127.0.0.1:bad", False),
    ("50052", "50052", True),
    (None, "http://127.0.0.1:8081", False),
])
def test_same_service_address(left, right, same):
    assert la.same_service_address(left, right) is same


def _write_local(folder: Path, env: dict) -> None:
    path = folder / ".claude" / "settings.local.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": env}), encoding="utf-8")


def test_the_address_vco_wrote_before_is_not_taken_for_the_users(tmp_path):
    """An update turns ``localhost`` into 127.0.0.1. The old value is VCO's own
    even with no record of who wrote it; another port is still the user's."""
    projected = {"WEAVIATE_URL": "http://127.0.0.1:8081",
                 "LOCAL_MODELS_URL": "http://127.0.0.1:11435"}
    _write_local(tmp_path, {"WEAVIATE_URL": "http://localhost:8081",
                            "LOCAL_MODELS_URL": "http://localhost:9999"})
    assert sle.user_kept_keys(tmp_path, projected, projected) == {
        "LOCAL_MODELS_URL": "http://localhost:9999"}


def test_the_retired_variable_check_does_not_offer_the_address_in_force(monkeypatch, tmp_path):
    from vco_lib import doctor

    monkeypatch.setattr(se, "load_rows", lambda *_a: {})
    res = doctor.DoctorResolvers(environ=lambda: {"VCT_WEAVIATE_URL": "http://localhost:8081"})
    finding = doctor.probe_retired_endpoint_env(tmp_path, res, {})[0]
    assert "adopt --service" not in finding.command
    res = doctor.DoctorResolvers(environ=lambda: {"VCT_WEAVIATE_URL": "http://localhost:9"})
    finding = doctor.probe_retired_endpoint_env(tmp_path, res, {})[0]
    assert "adopt --service weaviate --url http://localhost:9" in finding.command


# ─── existing installs ──────────────────────────────────────────────────


def test_an_unchanged_row_is_written_out_once_more_after_the_update(tmp_path, monkeypatch):
    """The row does not change, the address it renders to does: the first
    update must rewrite every copy, the second must not."""
    db = create_empty_launcher_db(tmp_path / "launcher.db")
    row = se.EndpointRow(service="weaviate", mode="vco_managed", port=8081, grpc_port=50052,
                         source="install_probe", container_name="vco_weaviate")
    runs: list[str] = []

    def commit() -> None:
        se.commit_rows(
            [row], orchestrator_root=tmp_path, db_path=db, out=lambda _line: None,
            write_infra_env=lambda _dir, rows: runs.append(se.render_url("weaviate", rows["weaviate"])),
            reproject=lambda _db_path: None, register_mcps=lambda _root: True,
            rerender_root=lambda _root, _db_path: None)

    monkeypatch.setattr(se, "_RENDER_RULE", "before")
    commit()
    runs.clear()
    monkeypatch.undo()
    commit()
    assert runs == ["http://127.0.0.1:8081"]
    commit()
    assert runs == ["http://127.0.0.1:8081"], "one time only"
    assert se.load_rows(db)["weaviate"].host == "localhost", "the row itself is not rewritten"


def test_the_new_address_changes_nothing_compose_reads(tmp_path):
    """The compose file sees ports only, so no container is recreated."""
    from vco_lib import compose_env

    def values(host: str) -> tuple:
        rows = {
            "weaviate": se.EndpointRow("weaviate", "vco_managed", 8081, "install_probe",
                                       host=host, grpc_port=50052),
            "local_models": se.EndpointRow("local_models", "vco_managed", 11435, "install_probe",
                                           host=host),
            "code_embed": se.EndpointRow("code_embed", "vco_managed", 11440, "install_probe",
                                         host=host),
        }
        return compose_env.service_key_values(rows, runtime="podman")

    assert values("localhost") == values("127.0.0.1")
