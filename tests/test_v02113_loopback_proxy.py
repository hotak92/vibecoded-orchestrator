# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: a request to this machine never goes through a proxy.

A fake proxy records what reaches it. Each Python client runs in its own
process, twice: with proxy variables whose ``NO_PROXY`` lacks 127.0.0.1, and
with a faked Windows registry (a manual proxy, exception list ``<local>``, no
proxy variable). In both, VCO's own address must go direct AND a host out on
the internet must still go to the proxy.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS
from vco_lib.loopback_proxy import add_loopback_to_no_proxy

ROOT = Path(__file__).resolve().parent.parent
OUTSIDE = "internet.invalid"

#: What Windows' urllib does with a manual proxy and the exception ``<local>``
#: (``_proxy_bypass_winreg_override``: a name without a dot goes direct).
REGISTRY = """
import os, urllib.request as _u
def _env(): return _u.getproxies_environment()
def getproxies(): return _env() or {{"http": "http://127.0.0.1:{proxy}"}}
def proxy_bypass(host):
    return _u.proxy_bypass_environment(host) if _env() else "." not in host
_u.getproxies, _u.proxy_bypass = getproxies, proxy_bypass
"""

CLIENTS = {
    "urllib": """
import urllib.request
def get(url): return urllib.request.urlopen(url, timeout=10).status
""",
    "urllib_bound_before": """
from urllib.request import urlopen
import vco_lib
def get(url): return urlopen(url, timeout=10).status
""",
    "requests": """
import requests
def get(url): return requests.get(url, timeout=10).status_code
""",
    "httpx": """
import httpx
def get(url): return httpx.get(url, timeout=10).status_code
""",
    "httpx_imported_before": """
import httpx
import vco_lib
def get(url): return httpx.get(url, timeout=10).status_code
""",
}


class _Recorder(http.server.BaseHTTPRequestHandler):
    server: "_Server"  # type: ignore[reportIncompatibleVariableOverride]

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.server.seen.append(self.path)
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_CONNECT = do_GET  # noqa: N815

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return None


class _Server(http.server.ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Recorder)
        self.seen: "list[str]" = []
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()


@pytest.fixture
def servers():
    service, proxy = _Server(), _Server()
    yield service, proxy
    for server in (service, proxy):
        server.shutdown()
        server.server_close()


def _env(proxy: "_Server | None" = None, **extra: str) -> "dict[str, str]":
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    env["PYTHONPATH"] = str(ROOT)
    if proxy is not None:
        env.update(HTTP_PROXY=f"http://127.0.0.1:{proxy.port}", NO_PROXY="localhost")
        env["http_proxy"], env["no_proxy"] = env["HTTP_PROXY"], "localhost"
    return {**env, **extra}


def _python(code: str, env: "dict[str, str]") -> str:
    done = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(ROOT),
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("client", sorted(CLIENTS))
@pytest.mark.parametrize("source", ["variables", "windows_registry"])
def test_this_machine_goes_direct_and_the_internet_through_the_proxy(
        servers, client: str, source: str) -> None:
    service, proxy = servers
    code = "import sys\n"
    if source == "windows_registry":
        code += REGISTRY.format(proxy=proxy.port)
    if "before" not in client:
        code += "import vco_lib\n"
    code += CLIENTS[client]
    for host in ("127.0.0.1", "localhost"):
        code += f"assert get('http://{host}:{service.port}/own') == 200\n"
    code += f"assert get('http://{OUTSIDE}/out') == 200\n"
    if source == "windows_registry":
        # The trap: this variable would switch the registry proxy off.
        code += "import os\nassert not [k for k in os.environ if k.lower().endswith('_proxy')]\n"
    _python(code, _env(proxy if source == "variables" else None))
    assert service.seen == ["/own", "/own"]
    assert proxy.seen == [f"http://{OUTSIDE}/out"]


def test_aiohttp_goes_direct(servers) -> None:
    service, proxy = servers
    _python(f"""
import vco_lib, asyncio, aiohttp
async def main():
    async with aiohttp.ClientSession() as session:
        async with session.get("http://127.0.0.1:{service.port}/own") as resp:
            assert resp.status == 200
asyncio.run(main())
""", _env(proxy))
    assert (service.seen, proxy.seen) == (["/own"], [])


def test_grpc_goes_direct(servers) -> None:
    """The proxy must see no CONNECT; the listener must see a connection."""
    _service, proxy = servers
    pytest.importorskip("grpc")
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(60)
        port = listener.getsockname()[1]
        accepted: "list[bool]" = []

        def accept() -> None:
            try:
                listener.accept()[0].close()
                accepted.append(True)
            except OSError:
                pass

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        _python(f"""
import vco_lib, grpc
channel = grpc.insecure_channel("127.0.0.1:{port}")
try:
    grpc.channel_ready_future(channel).result(timeout=3)
except grpc.FutureTimeoutError:
    pass
""", _env(proxy))
        thread.join(5)
    assert accepted and proxy.seen == []


def test_the_weaviate_client_goes_direct(servers) -> None:
    pytest.importorskip("weaviate")
    service, proxy = servers
    _python(f"""
import vco_lib, weaviate
try:
    weaviate.connect_to_custom(http_host="127.0.0.1", http_port={service.port}, http_secure=False,
        grpc_host="127.0.0.1", grpc_port=9, grpc_secure=False)
except Exception:
    pass  # the stub is no Weaviate; only who was asked counts
""", _env(proxy))
    assert service.seen and proxy.seen == []


def test_importing_vco_lib_imports_no_http_client() -> None:
    out = _python("import vco_lib, sys\n"
                  "print([m for m in ('urllib.request', 'requests', 'httpx') if m in sys.modules])",
                  _env())
    assert out.strip() == "[]"


@pytest.mark.parametrize(("before", "no_proxy", "upper"), [
    ({}, None, None),
    ({"NO_PROXY": "corp.example"}, None, "corp.example"),  # no proxy in force: untouched
    ({"HTTP_PROXY": ""}, None, None),
    ({"HTTPS_PROXY": "http://p:1"}, "localhost,127.0.0.1,::1", "localhost,127.0.0.1,::1"),
    ({"https_proxy": "http://p:1", "NO_PROXY": "corp.example, localhost"},
     "corp.example,localhost,127.0.0.1,::1", "corp.example,localhost,127.0.0.1,::1"),
    ({"http_proxy": "http://p:1", "no_proxy": "a.example", "NO_PROXY": "b.example"},
     "a.example,localhost,127.0.0.1,::1", "b.example,localhost,127.0.0.1,::1"),
    ({"http_proxy": "http://p:1", "no_proxy": "*", "NO_PROXY": "*"}, "*", "*"),
])
def test_only_a_proxy_in_force_adds_to_no_proxy(before, no_proxy, upper) -> None:
    env = dict(before)
    add_loopback_to_no_proxy(env)
    assert (env.get("no_proxy"), env.get("NO_PROXY")) == (no_proxy, upper)
    assert not add_loopback_to_no_proxy(env)  # nothing left to add


# ── the shell side ─────────────────────────────────────────────────────────
def _hub(tmp_path: Path, port: int) -> "dict[str, str]":
    state = tmp_path / "vct"
    state.mkdir()
    (state / "hub.token").write_text("synthetic", encoding="utf-8")
    (state / "hub.port").write_text(str(port), encoding="utf-8")
    return {"VCT_STATE_DIR": str(state), "VCT_HUB_PORT": str(port), "VCT_HUB_TOKEN": "synthetic"}


@pytest.mark.parametrize("flavour", ["sh", "ps1"])
@pytest.mark.parametrize("script", ["vct_access_check", "vct_project_config"])
def test_the_hub_scripts_go_direct(servers, tmp_path: Path, script: str, flavour: str) -> None:
    service, proxy = servers
    shell = shutil.which("bash" if flavour == "sh" else "pwsh")
    if shell is None:
        pytest.skip(f"no shell for .{flavour} here")
    path = str(ROOT / "templates" / "scripts" / f"{script}.{flavour}")
    argv = [shell, path] if flavour == "sh" else [shell, *PWSH_BASE_FLAGS, "-File", path]
    args = (["synthetic-project", "Synthetic_KnowledgeGraph"] if script == "vct_access_check"
            else ["resolve-project" if flavour == "sh" else "-ResolveProject", str(tmp_path)])
    subprocess.run([*argv, *args],
                   env=_env(proxy, **_hub(tmp_path, service.port)),
                   capture_output=True, text=True, timeout=120, cwd=str(tmp_path))
    assert service.seen and proxy.seen == []


@pytest.mark.parametrize("flavour", ["sh", "ps1"])
@pytest.mark.parametrize("own", [True, False], ids=["this_machine", "elsewhere"])
def test_the_migration_scripts_keep_the_proxy_for_a_remote_weaviate(
        servers, tmp_path: Path, flavour: str, own: bool) -> None:
    service, proxy = servers
    shell = shutil.which("bash" if flavour == "sh" else "pwsh")
    if shell is None or (flavour == "sh" and not (shutil.which("jq") and shutil.which("curl"))):
        pytest.skip(f"no shell or tool for .{flavour} here")
    path = str(ROOT / "scripts" / f"migrate-development-temporal-props.{flavour}")
    argv = [shell, path] if flavour == "sh" else [shell, *PWSH_BASE_FLAGS, "-File", path]
    host = f"127.0.0.1:{service.port}" if own else OUTSIDE
    subprocess.run(argv, env=_env(proxy, WEAVIATE_URL=f"http://{host}"), capture_output=True,
                   text=True, timeout=120, cwd=str(tmp_path))
    asked, silent = (service, proxy) if own else (proxy, service)
    assert asked.seen and silent.seen == []


def test_the_embedded_health_probe_goes_direct() -> None:
    """The two hooks carry one stdlib copy of the rule; both must be the same."""
    texts = [(ROOT / "templates" / "hooks" / f"session-start-retrieval-health.{e}")
             .read_text(encoding="utf-8-sig") for e in ("sh", "ps1")]
    blocks = [t[t.index("        # This machine is never asked"):t.index("payload = json.loads")]
              for t in texts]
    assert blocks[0] == blocks[1] and "ProxyHandler({})" in blocks[0]


@pytest.mark.parametrize("flavour", ["sh", "ps1"])
def test_the_port_watchdog_goes_direct(servers, flavour: str) -> None:
    """The probe function alone: the whole hook would ask the container engine."""
    service, proxy = servers
    text = (ROOT / "templates" / "hooks" / f"verify-container-ports.{flavour}").read_text(
        encoding="utf-8-sig")
    shell = shutil.which("bash" if flavour == "sh" else "pwsh")
    if shell is None:
        pytest.skip(f"no shell for .{flavour} here")
    if flavour == "sh":
        body = text[text.index("probe_port() {"):text.index("container_running() {")]
        argv = [shell, "-c", f"{body}\nprobe_port http {service.port} /own"]
    else:
        body = text[text.index("$DirectSession = "):text.index("# v0.2.111 NETX: the local model")]
        argv = [shell, *PWSH_BASE_FLAGS, "-Command",
                f"{body}\nif (Test-PortHttp -Port {service.port} -Endpoint '/own') {{ exit 0 }} exit 1"]
    done = subprocess.run(argv, env=_env(proxy), capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert (service.seen, proxy.seen) == (["/own"], [])


def test_the_recorder_records(servers) -> None:
    """The probe of the probe: without the rule the proxy IS asked."""
    service, proxy = servers
    _python(f"""
import urllib.request
urllib.request.urlopen("http://127.0.0.1:{service.port}/own", timeout=10)
""", _env(proxy))
    assert proxy.seen == [f"http://127.0.0.1:{service.port}/own"]
    assert json.dumps(service.seen) == "[]"
