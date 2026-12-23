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

import ast
import http.server
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.common.pwsh import PWSH_BASE_FLAGS
from vco_lib.service_probe_http import add_loopback_to_no_proxy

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
from vco_lib.service_probe_http import open_url
def get(url): return open_url(url, timeout=10).status
""",
    "urllib_request_object": """
import urllib.request
from vco_lib.service_probe_http import open_url
def get(url): return open_url(urllib.request.Request(url), timeout=10).status
""",
    "requests_one_call": """
import requests
from vco_lib.service_probe_http import proxies_for
def get(url): return requests.get(url, timeout=10, proxies=proxies_for(url)).status_code
""",
    "requests_one_session_for_both": """
from vco_lib.service_probe_http import service_session
session = service_session()
def get(url): return session.get(url, timeout=10).status_code
""",
    "httpx": """
import httpx
from vco_lib.service_probe_http import is_loopback_url
def get(url): return httpx.get(url, timeout=10, trust_env=not is_loopback_url(url)).status_code
""",
}


class _Recorder(http.server.BaseHTTPRequestHandler):
    server: "_Server"  # type: ignore[reportIncompatibleVariableOverride]

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.server.seen.append(self.path)
        body = b'{"version": "1.36.0", "href": ""}'  # enough for the weaviate client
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
    env = {k: v for k, v in child_env().items() if not k.lower().endswith("_proxy")}
    if proxy is not None:
        env.update(HTTP_PROXY=f"http://127.0.0.1:{proxy.port}", NO_PROXY="localhost")
        env["http_proxy"], env["no_proxy"] = env["HTTP_PROXY"], "localhost"
    return {**env, **extra}


def _python(code: str, env: "dict[str, str]") -> str:
    done = subprocess.run([sys.executable, "-c", code], env=child_env(env), cwd=str(ROOT),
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
import asyncio, aiohttp
async def main():
    async with aiohttp.ClientSession() as session:
        async with session.get("http://127.0.0.1:{service.port}/own") as resp:
            assert resp.status == 200
asyncio.run(main())
""", _env(proxy))
    assert (service.seen, proxy.seen) == (["/own"], [])


#: Connects with the weaviate client; the HTTP half asks ``service``, the gRPC
#: half a listener that only counts connections.
WEAVIATE = """
import socket, threading, weaviate
from vco_lib.weaviate_helpers import {imports}
listener = socket.create_server(("127.0.0.1", 0)); port = listener.getsockname()[1]
came = threading.Event()
def accept():
    listener.accept()[0].close(); came.set()
threading.Thread(target=accept, daemon=True).start()
def ask():
    try:
        client = {connect}
        client.collections.get("Synthetic").query.fetch_objects(limit=1)
    except Exception:
        pass  # the stub is no Weaviate; only who was asked counts
threading.Thread(target=ask, daemon=True).start()
print("grpc direct:", came.wait(8), flush=True)
import os; os._exit(0)  # the client would go on retrying the stub
"""
_ARGS = """http_host="127.0.0.1", http_port={port}, http_secure=False, grpc_host="127.0.0.1",
        grpc_port=port, grpc_secure=False, skip_init_checks=True"""


def test_the_weaviate_client_goes_direct_http_and_grpc(servers) -> None:
    pytest.importorskip("weaviate")
    service, proxy = servers
    out = _python(WEAVIATE.format(
        imports="connect_v4",
        connect=f"connect_v4('http://127.0.0.1:{service.port}', grpc_port=port, skip_init_checks=True)",
    ), _env(proxy))
    assert service.seen and proxy.seen == []
    assert "grpc direct: True" in out


def test_without_the_option_grpc_does_ask_the_proxy(servers) -> None:
    """Why ``direct_grpc_config`` exists: the client's HTTP half is direct on
    its own (``trust_env`` is off), its gRPC half is not."""
    pytest.importorskip("weaviate")
    service, proxy = servers
    out = _python(WEAVIATE.format(
        imports="direct_grpc_config",
        connect=f"weaviate.connect_to_custom({_ARGS.format(port=service.port)})",
    ), _env(proxy))
    assert service.seen and "grpc direct: False" in out
    assert proxy.seen and not any("/v1/" in path for path in proxy.seen)


def test_the_weaviate_client_is_left_alone_without_a_proxy_or_elsewhere(monkeypatch) -> None:
    from vco_lib.weaviate_helpers import direct_grpc_config

    for name in [n for n in os.environ if n.lower().endswith("_proxy")]:
        monkeypatch.delenv(name)
    assert direct_grpc_config("127.0.0.1") is None
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:1")
    assert direct_grpc_config("weaviate.example") is None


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
    again = dict(env)
    add_loopback_to_no_proxy(again)
    assert again == env


# ── the shell side ─────────────────────────────────────────────────────────
def _hub(tmp_path: Path, port: int) -> "dict[str, str]":
    state = tmp_path / "vct"
    state.mkdir()
    (state / "hub.token").write_text("synthetic", encoding="utf-8")
    (state / "hub.port").write_text(str(port), encoding="utf-8")
    return {"VCT_STATE_DIR": str(state), "VCT_HUB_PORT": str(port), "VCT_HUB_TOKEN": "synthetic"}


@pytest.mark.parametrize("flavour", ["sh", "ps1"])
@pytest.mark.parametrize("script", ["vct_access_check", "vct_project_config", "vct_secrets_resolve"])
def test_the_hub_scripts_go_direct(servers, tmp_path: Path, script: str, flavour: str) -> None:
    service, proxy = servers
    shell = shutil.which("bash" if flavour == "sh" else "pwsh")
    if shell is None:
        pytest.skip(f"no shell for .{flavour} here")
    path = str(ROOT / "templates" / "scripts" / f"{script}.{flavour}")
    argv = [shell, path] if flavour == "sh" else [shell, *PWSH_BASE_FLAGS, "-File", path]
    args = (["synthetic-project", "Synthetic_KnowledgeGraph"] if script == "vct_access_check"
            else ["synthetic-project", "SYNTHETIC_NAME"] if script == "vct_secrets_resolve"
            else ["resolve-project" if flavour == "sh" else "-ResolveProject", str(tmp_path)])
    subprocess.run([*argv, *args],
                   env=_env(proxy, **_hub(tmp_path, service.port)),
                   capture_output=True, text=True, timeout=120, cwd=str(tmp_path))
    assert service.seen and proxy.seen == []


def test_the_vct_cli_asks_the_hub_directly(servers, tmp_path: Path) -> None:
    service, proxy = servers
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash here")
    subprocess.run([bash, str(ROOT / "tools" / "vct-secrets" / "vct"), "get", "--project",
                    "synthetic-project", "--key", "SYNTHETIC_NAME", "--trusted"],
                   env=_env(proxy, VCT_SECRETS_DIR=str(tmp_path / "store"), **_hub(tmp_path, service.port)),
                   capture_output=True, text=True, timeout=120, cwd=str(tmp_path))
    assert service.seen and proxy.seen == []


#: Shell files whose curl only ever asks the internet.
CURL_TO_THE_INTERNET = {"scripts/post-install-launcher.sh"}


def test_every_curl_of_a_shell_script_says_how_it_treats_the_proxy() -> None:
    files = subprocess.run(["git", "ls-files", "*.sh", "tools/vct-secrets"], cwd=str(ROOT),
                           capture_output=True, text=True, check=True).stdout.split()
    call = re.compile(r"(?:^|[=(!|;]|\$\(|&&|\|\||\bif|\bcommand)\s*curl\s+[-\"$]")
    wrong = []
    for path in files:
        if "/tests/" in f"/{path}" or path in CURL_TO_THE_INTERNET or path.endswith((".md", ".ps1")):
            continue
        text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        if any(call.search(line) for line in text.splitlines()
               if not line.lstrip().startswith(("#", "echo"))) and "--noproxy" not in text:
            wrong.append(path)
    assert wrong == []


def test_a_name_the_gateway_found_to_be_loopback_goes_direct(servers) -> None:
    from claude_mcp_servers.model_router import __main__ as gateway

    service, proxy = servers
    env = _env(proxy)
    with pytest.MonkeyPatch.context() as patch:
        for name in ("HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
            patch.setenv(name, env[name])
        # `localhost.` is loopback, but not one of the spellings of a loopback URL.
        gateway._gateway_answers("localhost.", service.port, 5.0)
    assert proxy.seen == []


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
    assert service.seen == []


# ── no new direct call ──────────────────────────────────────────────────────
#: Every call that opens HTTP without the helpers of ``service_probe_http``, as
#: ``file::function -> (call, why that is right)``. A new one fails the test below:
#: use ``open_url`` / ``service_session`` / ``proxies_for``, or, when the target can
#: never be a service on this machine, add it here with the reason.
INTERNET = "always a host on the internet: the user's proxy is wanted"
DIRECT_CALLS = {
    "VCThelpers/license/validator.py::_remote_validate": ("urlopen", INTERNET),
    "VCThelpers/telemetry/uploader.py::_post_json": ("urlopen", INTERNET),
    "templates/scripts/summary_backends.py::_call_vendor": ("urlopen", INTERNET),
    "templates/scripts/summary_backends.py::call_api": ("urlopen", INTERNET),
    "templates/scripts/summary_backends.py::call_openai": ("urlopen", INTERNET),
    "vco_lib/local_model_server/native.py::default_fetch": ("build_opener", INTERNET),
    "vco_lib/local_model_server/provision.py::_download": ("urlopen", INTERNET),
    "vco_lib/service_probe_http.py::<module>": ("build_opener", "the home itself"),
    "vco_lib/service_probe_http.py::open_url": ("urlopen", "the home itself"),
}
#: The keyword that makes a call right where it stands.
DECIDED_BY = {"requests": "proxies", "httpx": "trust_env", "weaviate": "additional_config"}
#: The vco_lib-less fallback of a script whose normal path is ``connect_v4``.
WEAVIATE_FALLBACKS = {"templates/scripts/search_knowledge.py::get_weaviate_client"}

_VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream"}


def _opens_http(name: str) -> "tuple[str, str] | None":
    """``(library, function)`` when the dotted *name* opens HTTP by itself."""
    head, _, last = name.rpartition(".")
    if head == "urllib.request" and last in ("urlopen", "build_opener", "urlretrieve"):
        return "urllib", last
    if head in ("requests", "requests.sessions") and last in _VERBS | {"Session", "session"}:
        return "requests", last
    if head == "httpx" and last in _VERBS | {"Client", "AsyncClient"}:
        return "httpx", last
    if head == "weaviate" and last.startswith("connect_to"):
        return "weaviate", last
    return None


def _http_calls(path: str, source: str) -> "list[tuple[str, str, str, int, set[str]]]":
    tree = ast.parse(source)
    names: "dict[str, str]" = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                names[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                names[a.asname or a.name] = f"{node.module}.{a.name}"
    found = []

    def visit(node: ast.AST, where: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call):
                parts, func = [], child.func
                while isinstance(func, ast.Attribute):
                    parts.append(func.attr)
                    func = func.value
                if isinstance(func, ast.Name) and func.id in names:
                    hit = _opens_http(".".join([names[func.id], *reversed(parts)]))
                    if hit:
                        found.append((f"{path}::{where}", *hit, child.lineno,
                                      {k.arg or "" for k in child.keywords}))
            visit(child, where)

    visit(tree, "<module>")
    return found


def test_every_http_call_goes_through_the_home_or_says_why_not() -> None:
    files = subprocess.run(["git", "ls-files", "*.py"], cwd=str(ROOT), capture_output=True,
                           text=True, check=True).stdout.split()
    direct: "dict[str, str]" = {}
    wrong = []
    for path in files:
        if path.startswith(("tests/", "docs/")) or "/tests/" in path:
            continue
        for key, library, call, line, keywords in _http_calls(
                path, (ROOT / path).read_text(encoding="utf-8-sig")):
            if library == "urllib":
                direct[key] = call
            elif DECIDED_BY[library] not in keywords and key not in WEAVIATE_FALLBACKS:
                wrong.append(f"{path}:{line}: {library}.{call} without {DECIDED_BY[library]}=")
    assert wrong == []
    assert direct == {key: call for key, (call, _why) in DIRECT_CALLS.items()}


def test_the_scan_sees_through_an_alias() -> None:
    source = ("import urllib.request as ur\nfrom requests import get as g\n"
              "def f():\n    ur.urlopen('x')\n    g('x')\n")
    assert [(k, lib) for k, lib, *_ in _http_calls("m.py", source)] == [
        ("m.py::f", "urllib"), ("m.py::f", "requests")]
