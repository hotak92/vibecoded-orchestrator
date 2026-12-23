# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A presence check never fetches the secret's value (v0.2.113, A-060).

"Is this key set?" used to be answered by resolving the key and looking at
the value. The hub now has a name-level route (``/env/presence``), and
``agent_secrets.check_present`` / ``is_present`` run the ordinary chain over
it. The hub here is a real localhost HTTP server that RECORDS every path, so a
check that asks for a value fails the test even though its answer is right.

A hub older than the route (still running while an update replaces the files)
is played by the same server with the route switched off.
"""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
import urllib.parse
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from vco_lib import agent_secrets, project_config

REPO_ROOT = Path(__file__).resolve().parent.parent
VCT = REPO_ROOT / "tools" / "vct-secrets" / "vct"
PID = "p-presence"
VALUE = "synthetic-value-never-real"


class _Hub:
    """``stored``: key -> value, or an ``(status, code)`` refusal."""

    def __init__(self, stored, *, old: bool = False):
        self.paths: list[str] = []
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002, D102 — quiet
                pass

            def _send(self, status, body):
                raw = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                url = urllib.parse.urlparse(self.path)
                hub.paths.append(url.path)
                key = urllib.parse.parse_qs(url.query).get("key", [""])[0]
                presence = url.path.endswith("/env/presence")
                if presence and old:
                    return self._send(404, None)
                answer = stored.get(key, (404, "key_not_active"))
                if isinstance(answer, tuple):
                    return self._send(answer[0], {"error": {"code": answer[1], "message": ""}})
                if presence:
                    return self._send(200, {"key": key, "present": bool(answer.strip())})
                return self._send(200, {key: answer})

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)

    @property
    def value_reads(self):
        return [p for p in self.paths if p.endswith("/env")]


@pytest.fixture
def hub(monkeypatch, tmp_path):
    store = tmp_path / "store"
    (store / "shared").mkdir(parents=True)
    monkeypatch.setenv("VCT_SECRETS_DIR", str(store))
    monkeypatch.setenv("VCT_HUB_TOKEN", "test-token")
    monkeypatch.setenv("VCT_HUB_TOKEN_STRICT", "1")
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agent_secrets, "_sleep", lambda _s: None)
    started: list[_Hub] = []

    def start(stored, *, old=False):
        h = _Hub(stored, old=old)
        started.append(h)
        monkeypatch.setenv("VCT_HUB_PORT", str(h.port))
        project_config._test_clear_cache()
        return h

    start.store = store  # type: ignore[attr-defined]
    yield start
    for h in started:
        h.close()
    project_config._test_clear_cache()


def test_a_stored_key_is_present_and_its_value_is_never_requested(hub):
    h = hub({"acme_key": VALUE})
    assert agent_secrets.is_present("acme_key", project=PID) is True
    assert h.value_reads == [], h.paths


def test_an_older_hub_is_asked_the_ordinary_way(hub):
    h = hub({"acme_key": VALUE}, old=True)
    assert agent_secrets.is_present("acme_key", project=PID) is True
    assert agent_secrets.is_present("other", project=PID) is False
    assert h.value_reads, "the fallback asks /env"


@pytest.mark.parametrize("answer", [(404, "key_not_active"), (404, "key_paused"), "   "])
def test_not_served_or_blank_is_a_definite_no(hub, answer):
    h = hub({"acme_key": answer})
    assert agent_secrets.is_present("acme_key", project=PID) is False
    assert h.value_reads == [], h.paths


@pytest.mark.parametrize("code,error", [
    ("keychain_unavailable", agent_secrets.SecretStoreUnavailable),
    ("keychain_locked", agent_secrets.KeychainLocked),
])
def test_could_not_look_raises_and_never_reads_as_absent(hub, code, error):
    hub({"acme_key": (503, code)})
    with pytest.raises(error):
        agent_secrets.is_present("acme_key", project=PID)


def test_no_hub_running_is_not_an_absence_but_a_file_store_hit_is_present(hub, monkeypatch):
    dead = hub({})
    dead.close()
    with pytest.raises(agent_secrets.SecretNotFound) as miss:
        agent_secrets.is_present("acme_key", project=PID)
    assert getattr(miss.value, "hub_unreachable", False) is True
    (hub.store / "shared" / "acme_key").write_text("v\n")
    assert agent_secrets.is_present("acme_key", project=PID) is True
    (hub.store / "shared" / "blank_key").write_text("\n")
    assert agent_secrets.is_present("blank_key", project=PID) is False


def test_check_present_keeps_the_refusal_distinct(hub):
    """The OpenAI env-var finding claims an empty slot only on a proven
    absence, so a refusal must stay an exception there."""
    hub({"acme_key": (404, "key_paused")})
    with pytest.raises(agent_secrets.SecretPaused):
        agent_secrets.check_present("acme_key", project=PID)


@pytest.mark.parametrize("project", ["demo", "other", None])
def test_presence_and_get_agree_on_every_tier(hub, project, tmp_path):
    """Same chain: whatever ``get`` answers, ``is_present`` agrees."""
    hub({"in_hub": VALUE})
    (hub.store / "projects" / "demo").mkdir(parents=True)
    (hub.store / "projects" / "demo" / "own").write_text("x")
    (hub.store / "projects" / "other").mkdir(parents=True)
    (hub.store / "projects" / "other" / ".no-shared-fallback").write_text("")
    (hub.store / "shared" / "both").write_text("y")
    (tmp_path / ".env").write_text("DOTENV_KEY=z\nEMPTY=\n")
    where = project or str(tmp_path)
    for key in ("in_hub", "own", "both", "DOTENV_KEY", "EMPTY", "nowhere"):
        try:
            want = bool(agent_secrets.get(key, project=where).strip())
        except agent_secrets.ResolverError:
            want = False
        try:
            got = agent_secrets.is_present(key, project=where)
        except agent_secrets.ResolverError:
            got = False
        assert got is want, key


def test_the_vendor_key_probes_ask_by_name(hub, monkeypatch):
    """The model table, the providers card and the key picker."""
    from vco_lib import gateway_vendor_keys, model_selection
    from vco_lib.gateway_package import ensure_importable

    ensure_importable()
    from model_router import secrets as gateway_secrets  # pyright: ignore[reportMissingImports]
    from model_router.vendors import VENDORS  # pyright: ignore[reportMissingImports]

    monkeypatch.setenv(gateway_secrets.SCOPE_ENV, PID)
    monkeypatch.setattr(gateway_secrets, "_default_install_root", lambda: PID)
    vendor_id, vendor = next(iter(VENDORS.items()))
    name = vendor.secret_keys[0]
    h = hub({name: VALUE})

    probe = model_selection.vendor_key_state_probe()
    assert probe(vendor_id) is model_selection.KeyState.PRESENT
    absent = next(v for v in VENDORS if name not in VENDORS[v].secret_keys)
    assert probe(absent) is model_selection.KeyState.ABSENT
    by_name = gateway_vendor_keys._default_probe()
    assert (by_name(name), by_name("nowhere_2")) == ("present", "absent")
    assert h.value_reads == [], h.paths


def test_the_env_var_finding_asks_by_name(hub, monkeypatch, tmp_path):
    from vco_lib import openai_key

    (tmp_path / ".vct-project").write_text("")
    monkeypatch.setattr(agent_secrets, "_resolve_project_id", lambda *a, **k: PID)
    monkeypatch.setenv(openai_key.OPENAI_ENV_VAR, VALUE)
    h = hub({openai_key.OPENAI_SECRET_NAME: VALUE})
    assert openai_key.env_var_no_longer_read() == ""
    assert h.value_reads == [], h.paths


@pytest.mark.parametrize("old", [False, True], ids=["current-hub", "older-hub"])
def test_the_vct_miss_probe_asks_by_name(hub, tmp_path, old):
    h = hub({"GUIKEY": VALUE}, old=old)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "hub.token").write_text("test-token")
    env = child_env(
        VCT_SECRETS_DIR=str(hub.store), VCT_STATE_DIR=str(tmp_path / "state"),
        VCT_HUB_PORT=str(h.port),
    )
    cp = subprocess.run(
        ["bash", str(VCT), "get", "--project", "demo", "--key", "GUIKEY", "--trusted"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert cp.returncode == 2 and "launcher keychain HAS" in cp.stderr, cp.stderr
    assert VALUE not in cp.stdout + cp.stderr
    assert bool(h.value_reads) is old, h.paths
