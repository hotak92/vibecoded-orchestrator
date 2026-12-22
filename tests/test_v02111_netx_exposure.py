# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 NETX — network exposure (owner rulings 2026-12-16).

1. Every compose-published port binds ``127.0.0.1`` by default; ONE launcher
   preference (``app_state[network.bind_host]``) widens it to ``0.0.0.0``,
   written into ``infrastructure/.env`` as ``VCT_BIND_HOST`` by
   :mod:`vco_lib.compose_env`.
2. The local model server (container and native) requires an API key: one
   per machine (:mod:`vco_lib.local_model_server.api_key`), owner-only, read by
   the server from a FILE (``--api-key-file``), sent by every VCO client.

The fake llama-server (``tests/common/fake_llama_server.py``) answers 401
without the key exactly like b13043 (``tests/fixtures/local_models_api_key_probe``),
so every client test here drives the real client against that gate.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
import yaml

from tests.common.fake_llama_server import CHAT_MODELS, DEFAULT_MODELS, UNAUTHORIZED_BODY, fake_llama_server
from vco_lib.local_model_server import api_key

REPO_ROOT = Path(__file__).resolve().parents[1]
INFRA = REPO_ROOT / "infrastructure"
LEGACY = REPO_ROOT / "claude_mcp_servers" / "compose.yaml"
QWEN = "qwen3-embedding:0.6b"

_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::([-?])([^}]*))?\}")


def _interpolate(text: str, env: dict[str, str]) -> str:
    """Compose's ``${VAR}`` / ``${VAR:-default}`` / ``${VAR:?error}`` rules."""

    def sub(m: re.Match) -> str:
        name, op, arg = m.group(1), m.group(2), m.group(3)
        value = env.get(name, "")
        if value:
            return value
        if op == "?":
            raise ValueError(arg)
        return arg if op == "-" else ""

    return _VAR.sub(sub, text)


def _services(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["services"]


@contextmanager
def _recording_http_server(redirect_to: str = ""):
    """A loopback HTTP endpoint recording only whether Authorization arrived.

    The header VALUE is deliberately never retained, so a failing assertion
    cannot print a credential. A second instance is the redirect target.
    """
    records: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            records.append({"method": self.command, "path": self.path,
                            "authorized": self.headers.get("Authorization") is not None})
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if redirect_to:
                self.send_response(302)
                self.send_header("Location", redirect_to + self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/v1/chat/completions"):
                body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
            elif self.path.startswith("/v1/embeddings"):
                body = {"data": [{"embedding": [0.1], "index": 0}]}
            elif self.path.startswith("/health"):
                body = {"status": "ok"}
            else:
                body = {"data": []}
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = _answer
        do_POST = _answer

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", requests=records)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _authorization_arrivals(server) -> int:
    return sum(bool(row["authorized"]) for row in server.requests)


# ── Part A: loopback publish ────────────────────────────────────────────────

#: The four services' published ports and what they render to by default.
PUBLISHED = {
    "weaviate": ["127.0.0.1:8081:8080", "127.0.0.1:50052:50051"],
    "local_models": ["127.0.0.1:11435:11434"],
    "code_embed": ["127.0.0.1:11440:11440"],
}


@pytest.mark.parametrize(("bind", "expected_host"), [(None, "127.0.0.1"), ("0.0.0.0", "0.0.0.0")])
def test_every_published_port_binds_loopback_unless_the_opt_in_is_set(bind, expected_host):
    services = _services(INFRA / "docker-compose.yml")
    env = {"VCT_BIND_HOST": bind} if bind else {}
    for name, ports in PUBLISHED.items():
        rendered = [_interpolate(p, env) for p in services[name]["ports"]]
        assert rendered == [p.replace("127.0.0.1", expected_host, 1) for p in ports], name
    # The RL reranker was loopback already and stays a literal.
    assert services["rl_reranker"]["ports"] == ["127.0.0.1:${RL_RERANKER_PORT:-11450}:11450"]
    # No other service and no overlay publishes a port (a new one would need this rule).
    published = {n for n, s in services.items() if s.get("ports")}
    assert published == set(PUBLISHED) | {"rl_reranker"}
    for overlay in INFRA.glob("*compose*.yml"):
        if overlay.name == "docker-compose.yml":
            continue
        doc = yaml.safe_load(overlay.read_text(encoding="utf-8")) or {}
        assert not any((s or {}).get("ports") for s in (doc.get("services") or {}).values()), overlay


def test_the_legacy_compose_binds_loopback_too():
    services = _services(LEGACY)
    for name in ("weaviate", "local_models"):
        for port in services[name]["ports"]:
            assert port.startswith("${VCT_BIND_HOST:-127.0.0.1}:"), (name, port)
            assert _interpolate(port, {}).startswith("127.0.0.1:")


def test_the_bind_host_comes_from_the_one_launcher_preference(capsys):
    from vco_lib import compose_env
    from vco_lib.launcher_db_reader import APP_STATE_KEY_NETWORK_BIND_HOST

    assert APP_STATE_KEY_NETWORK_BIND_HOST == "network.bind_host"
    asked = []

    def reader(value):
        def read(key):
            asked.append(key)
            return value
        return read

    assert compose_env.network_bind_host(reader(None)) == "127.0.0.1"
    assert compose_env.network_bind_host(reader("0.0.0.0")) == "0.0.0.0"
    assert compose_env.network_bind_host(reader("127.0.0.1")) == "127.0.0.1"
    # anything else is never a wider bind than asked
    assert compose_env.network_bind_host(reader("192.168.1.5")) == "127.0.0.1"
    assert "network.bind_host" in capsys.readouterr().err
    assert set(asked) == {"network.bind_host"}


def test_compose_child_environment_overwrites_a_hostile_inherited_bind_host(monkeypatch):
    from vco_lib import compose_env

    monkeypatch.setenv("VCT_BIND_HOST", "0.0.0.0")
    monkeypatch.setattr(compose_env, "network_bind_host", lambda app_state=None: "127.0.0.1")
    child = compose_env.compose_process_env()
    assert child["VCT_BIND_HOST"] == "127.0.0.1"
    # An explicitly supplied map is copied, and the validated value still wins.
    original = {"VCT_BIND_HOST": "not-an-ip", "KEPT": "yes"}
    child = compose_env.compose_process_env(original)
    assert child["VCT_BIND_HOST"] == "127.0.0.1" and child["KEPT"] == "yes"
    assert original["VCT_BIND_HOST"] == "not-an-ip"


def test_compose_up_home_restamps_a_hostile_inherited_bind_host(monkeypatch):
    from vco_lib import compose_env, compose_recovery

    monkeypatch.setenv("VCT_BIND_HOST", "0.0.0.0")
    monkeypatch.setattr(compose_env, "network_bind_host", lambda app_state=None: "127.0.0.1")
    seen = {}

    def compose_run(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    result = compose_recovery.compose_up_with_recovery(
        ["podman", "compose", "up", "-d"], runtime="podman", compose_run=compose_run)
    assert result.ok
    assert seen["env"]["VCT_BIND_HOST"] == "127.0.0.1"


def test_bind_host_cli_is_the_cross_language_ssot(monkeypatch, capsys):
    from vco_lib import compose_env

    monkeypatch.setattr(compose_env, "network_bind_host", lambda app_state=None: "127.0.0.1")
    assert compose_env._main(["bind-host"]) == 0
    assert capsys.readouterr().out.strip() == "127.0.0.1"


def test_powershell_manual_command_preserves_every_argv_element(tmp_path):
    import shutil
    from tests.common.pwsh import PWSH_BASE_FLAGS
    from vco_lib import compose_env

    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("pwsh is not available")
    directory = tmp_path / "O'Brien Dev"
    directory.mkdir()
    script = directory / "argv callee.py"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['PN7_ARGV_OUTPUT']).write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    expected = ["plain", "two words", "a;b & $x", "C:\\Users\\O'Brien Dev\\docker-compose.yml"]
    output = tmp_path / "argv.json"
    command = compose_env.manual_compose_command(
        [sys.executable, str(script), *expected], platform="win32",
        app_state=lambda _key: "127.0.0.1",
    )
    env = dict(os.environ)
    env["PN7_ARGV_OUTPUT"] = str(output)
    result = subprocess.run([pwsh, *PWSH_BASE_FLAGS, "-NonInteractive", "-Command", command],
                            capture_output=True, text=True, timeout=30, env=env, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(output.read_text(encoding="utf-8")) == expected


def test_printed_manual_compose_commands_carry_the_validated_bind_host():
    import shutil
    from tests.common.pwsh import PWSH_BASE_FLAGS
    from vco_lib import compose_env

    def reader(_key):
        return "0.0.0.0"

    assert compose_env.manual_compose_command(
        ["podman", "compose", "up", "-d"], app_state=reader, platform="linux",
    ) == "VCT_BIND_HOST=0.0.0.0 podman compose up -d"
    powershell = compose_env.manual_compose_command(
        "Write-Output compose", app_state=reader, platform="win32",
    )
    assert powershell == "$env:VCT_BIND_HOST = '0.0.0.0'; Write-Output compose"
    assert compose_env.manual_compose_command(
        ["podman-compose", "up", "-d"], cwd="/work dir", app_state=reader, platform="win32",
    ) == ("Set-Location -LiteralPath '/work dir'; "
          "$env:VCT_BIND_HOST = '0.0.0.0'; & 'podman-compose' 'up' '-d'")
    pwsh = shutil.which("pwsh")
    if pwsh is not None:
        check = powershell + "; if ($env:VCT_BIND_HOST -ne '0.0.0.0') { exit 9 }"
        result = subprocess.run([pwsh, *PWSH_BASE_FLAGS, "-NonInteractive", "-Command", check],
                                capture_output=True, text=True, timeout=30, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "compose" in result.stdout


@pytest.mark.parametrize(('rc', 'output'), [(1, ''), (0, '192.168.1.5\n')])
def test_shell_wrapper_bind_host_failure_composes_nothing(rc, output):
    script = REPO_ROOT / 'scripts' / 'launch-claude-mcp-stack.sh'
    driver = r'''
set -u
source "$1"
expected_rc="$3"; expected_output="$4"; marker="$5"
stack_py() {
    [ "$1" = vco_lib.compose_env ] && [ "$2" = bind-host ] || return 9
    [ "$expected_rc" -eq 0 ] && printf '%s\n' "$expected_output"
    return "$expected_rc"
}
fake_compose() { printf '%s\n' called > "$marker"; }
compose_with_validated_bind_host fake_compose
'''
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / 'compose-called'
        result = subprocess.run(
            ['bash', '-c', driver, 'driver', str(script), 'vco_lib.compose_env',
             str(rc), output, str(marker)],
            capture_output=True, text=True, timeout=10, check=False)
        assert result.returncode == 5, result.stdout + result.stderr
        assert not marker.exists(), result.stdout + result.stderr


def test_ps1_wrapper_overwrites_the_hostile_bind_host_with_pwsh_when_available():
    '''Execute the exact shipped overwrite line under pwsh; parse-pin without it.'''
    import re
    import shutil

    script = REPO_ROOT / 'scripts' / 'launch-claude-mcp-stack.ps1'
    match = re.search(r"^\s*(\$psi\.EnvironmentVariables\['VCT_BIND_HOST'\] = \$bindHost)\s*$",
                      script.read_text(encoding='utf-8'), re.M)
    assert match, 'the exact compose-child overwrite line is missing'
    pwsh = shutil.which('pwsh')
    if pwsh is None:
        return
    from tests.common.pwsh import PWSH_BASE_FLAGS

    driver = (
        "$psi = New-Object System.Diagnostics.ProcessStartInfo; "
        "$psi.EnvironmentVariables['VCT_BIND_HOST'] = '0.0.0.0'; "
        "$bindHost = '127.0.0.1'; " + match.group(1) + '; '
        "if ($psi.EnvironmentVariables['VCT_BIND_HOST'] -ne '127.0.0.1') { exit 9 }"
    )
    result = subprocess.run([pwsh, *PWSH_BASE_FLAGS, '-NonInteractive', '-Command', driver],
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ps1_bind_host_validation_failure_returns_5_without_starting_compose(tmp_path):
    import shutil
    from tests.common.pwsh import PWSH_BASE_FLAGS

    pwsh = shutil.which('pwsh')
    if pwsh is None:
        pytest.skip('pwsh is not available')
    marker = tmp_path / 'compose-called'
    driver = r'''
. $env:PN7_TEST_SCRIPT
function Invoke-StackPy {
    param($Python, $Arguments)
    return [pscustomobject]@{ Rc = 1; Stdout = ''; Stderr = 'deliberate validation failure' }
}
$invocation = [pscustomobject]@{
    Command = $env:PN7_TEST_PYTHON
    Args = @('-c', "from pathlib import Path; import os; Path(os.environ['PN7_TEST_MARKER']).write_text('called')")
}
$script:VctStackWorkingDir = $env:PN7_TEST_TMP
$rc = Invoke-ComposeWithValidatedBindHost -Invocation $invocation -UpArgs @('up', '-d') -StackPy 'unused'
[Console]::Out.WriteLine("RC=$rc")
'''
    env = dict(os.environ)
    env.update({
        'PN7_TEST_SCRIPT': str(REPO_ROOT / 'scripts' / 'launch-claude-mcp-stack.ps1'),
        'PN7_TEST_PYTHON': sys.executable,
        'PN7_TEST_MARKER': str(marker),
        'PN7_TEST_TMP': str(tmp_path),
        'VCT_STACK_LOG_FILE': str(tmp_path / 'stack.log'),
        'TEMP': str(tmp_path),
    })
    result = subprocess.run([pwsh, *PWSH_BASE_FLAGS, '-NonInteractive', '-Command', driver],
                            capture_output=True, text=True, timeout=60, env=env, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'RC=5' in result.stdout, result.stdout + result.stderr
    assert not marker.exists(), 'compose started despite bind-host validation failing'


def test_ps1_validated_compose_child_receives_bind_host_and_returns_its_rc(tmp_path):
    import shutil
    from tests.common.pwsh import PWSH_BASE_FLAGS

    pwsh = shutil.which('pwsh')
    if pwsh is None:
        pytest.skip('pwsh is not available')
    marker = tmp_path / 'bind-host'
    driver = r'''
. $env:PN7_TEST_SCRIPT
function Invoke-StackPy {
    param($Python, $Arguments)
    return [pscustomobject]@{ Rc = 0; Stdout = "0.0.0.0`n"; Stderr = '' }
}
$invocation = [pscustomobject]@{
    Command = $env:PN7_TEST_PYTHON
    Args = @('-c', "from pathlib import Path; import os; Path(os.environ['PN7_TEST_MARKER']).write_text(os.environ['VCT_BIND_HOST']); raise SystemExit(7)")
}
$script:VctStackWorkingDir = $env:PN7_TEST_TMP
$rc = Invoke-ComposeWithValidatedBindHost -Invocation $invocation -UpArgs @('up', '-d') -StackPy 'unused'
[Console]::Out.WriteLine("RC=$rc")
'''
    env = dict(os.environ)
    env.update({
        'PN7_TEST_SCRIPT': str(REPO_ROOT / 'scripts' / 'launch-claude-mcp-stack.ps1'),
        'PN7_TEST_PYTHON': sys.executable,
        'PN7_TEST_MARKER': str(marker),
        'PN7_TEST_TMP': str(tmp_path),
        'VCT_STACK_LOG_FILE': str(tmp_path / 'stack.log'),
        'TEMP': str(tmp_path),
    })
    result = subprocess.run([pwsh, *PWSH_BASE_FLAGS, '-NonInteractive', '-Command', driver],
                            capture_output=True, text=True, timeout=60, env=env, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'RC=7' in result.stdout, result.stdout + result.stderr
    assert marker.read_text(encoding='utf-8') == '0.0.0.0'


def test_ps1_compose_drains_large_stdout_and_stderr_before_waiting(tmp_path):
    import shutil
    from tests.common.pwsh import PWSH_BASE_FLAGS

    pwsh = shutil.which('pwsh')
    if pwsh is None:
        pytest.skip('pwsh is not available')
    driver = r'''
. $env:PN7_TEST_SCRIPT
function Write-StackLog { param($Message) }
function Invoke-StackPy {
    param($Python, $Arguments)
    return [pscustomobject]@{ Rc = 0; Stdout = "127.0.0.1`n"; Stderr = '' }
}
$invocation = [pscustomobject]@{
    Command = $env:PN7_TEST_PYTHON
    Args = @('-c', "import sys; sys.stdout.write('x' * 1000000); sys.stdout.flush(); sys.stderr.write('y' * 1000000); sys.stderr.flush()")
}
$script:VctStackWorkingDir = $env:PN7_TEST_TMP
$rc = Invoke-ComposeWithValidatedBindHost -Invocation $invocation -UpArgs @('up', '-d') -StackPy 'unused'
[Console]::Out.WriteLine("RC=$rc")
'''
    env = dict(os.environ)
    env.update({
        'PN7_TEST_SCRIPT': str(REPO_ROOT / 'scripts' / 'launch-claude-mcp-stack.ps1'),
        'PN7_TEST_PYTHON': sys.executable,
        'PN7_TEST_TMP': str(tmp_path),
        'VCT_STACK_LOG_FILE': str(tmp_path / 'stack.log'),
        'TEMP': str(tmp_path),
    })
    result = subprocess.run([pwsh, *PWSH_BASE_FLAGS, '-NonInteractive', '-Command', driver],
                            capture_output=True, text=True, timeout=15, env=env, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'RC=0' in result.stdout, result.stdout + result.stderr


def test_compose_config_uses_the_validated_child_environment(tmp_path, monkeypatch):
    from vco_lib import compose_env, data_identity

    monkeypatch.setenv("VCT_BIND_HOST", "0.0.0.0")
    monkeypatch.setattr(compose_env, "network_bind_host", lambda app_state=None: "127.0.0.1")
    seen = {}

    def run(argv, **kwargs) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="services: {}\n", stderr="")

    data_identity.effective_compose_mount(
        tmp_path, "local_models", ["podman", "compose"], files=[], project="test", run=run)
    assert seen["env"]["VCT_BIND_HOST"] == "127.0.0.1"


@pytest.mark.parametrize("pref", [None, "0.0.0.0"])
def test_install_writes_the_bind_host_and_the_key_path_never_the_key(tmp_path, monkeypatch, pref):
    """``write_infrastructure_env`` (install, before every compose render):
    creates the key, states its PATH and the preference's bind host."""
    from vco_lib import compose_env

    monkeypatch.setattr(compose_env, "network_bind_host", lambda app_state=None: pref or "127.0.0.1")
    infra = tmp_path / "infrastructure"
    infra.mkdir()
    ok, msg = compose_env.write_infrastructure_env(infra, {"code_backend": "gpu"})
    assert ok, msg
    text = (infra / ".env").read_text(encoding="utf-8")
    lines = dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln and not ln.startswith("#"))
    assert lines["VCT_BIND_HOST"] == (pref or "127.0.0.1")
    assert lines[api_key.KEY_FILE_ENV_KEY] == str(api_key.key_path())
    assert api_key.read_key() not in text


def test_install_step_two_creates_the_key_and_states_it_before_any_compose_render(tmp_path, monkeypatch):
    """``api_key.install_step`` (install.py step 2, before the Ollama-era
    switch and every compose render): the key exists and ``infrastructure/.env``
    names its path and the bind host — other lines kept."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct"))
    infra = tmp_path / "infrastructure"
    infra.mkdir()
    (infra / ".env").write_text("USER_LINE=kept\nVCT_BIND_HOST=stale\n", encoding="utf-8")
    api_key.install_step(tmp_path)
    text = (infra / ".env").read_text(encoding="utf-8")
    assert "USER_LINE=kept" in text and "VCT_BIND_HOST=stale" not in text
    assert "VCT_BIND_HOST=127.0.0.1" in text
    assert f"{api_key.KEY_FILE_ENV_KEY}={api_key.key_path()}" in text
    assert api_key.read_key() not in text
    services = _services(INFRA / "docker-compose.yml")
    env = dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln and not ln.startswith("#"))
    for name in ("local_models", "code_embed"):
        for volume in services[name]["volumes"]:
            _interpolate(volume, env)  # every mount interpolates now


def test_a_key_that_cannot_be_created_stops_install(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct"))
    bad = api_key.key_path()
    bad.parent.mkdir(parents=True)
    bad.write_text("not-a-key\n", encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        api_key.install_step(tmp_path)
    assert caught.value.code == 1
    assert "python install.py --update" in capsys.readouterr().err


def test_a_key_file_that_does_not_exist_is_never_named_for_compose(tmp_path, monkeypatch):
    """Compose then stops on the stanza's ``:?`` with the fix (Docker would
    create a DIRECTORY at a missing bind source)."""
    from vco_lib import compose_env

    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "fresh"))
    env = compose_env.compose_substitution_env({"code_backend": "gpu"}, infra_dir=tmp_path)
    assert api_key.KEY_FILE_ENV_KEY not in env
    services = _services(INFRA / "docker-compose.yml")
    mount = next(v for v in services["local_models"]["volumes"] if api_key.CONTAINER_KEY_PATH in v)
    with pytest.raises(ValueError, match="python install.py --update"):
        _interpolate(mount, env)


# ── Part B: the key, the server, the container ──────────────────────────────


def test_the_key_is_created_once_owner_only_and_never_replaced(tmp_path):
    root = tmp_path / "vct"
    path = api_key.ensure_key(root)
    assert path == root / "keys" / "local-models.key"
    key = api_key.read_key(root)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", key)
    assert path.read_text(encoding="utf-8") == key + "\n"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    inode = path.stat().st_ino
    assert api_key.ensure_key(root) == path
    assert api_key.read_key(root) == key and path.stat().st_ino == inode, "never re-created"
    assert api_key.auth_headers(root) == {"Authorization": f"Bearer {key}"}


def test_a_new_key_is_restricted_before_its_temporary_name_is_published(tmp_path, monkeypatch):
    """Windows has no POSIX 0600: the inherited-ACL temp file must be private
    BEFORE link() gives it the final, discoverable name."""
    events: list[tuple[str, Path]] = []
    monkeypatch.setattr(api_key, "_restrict", lambda path: events.append(("restrict", Path(path))))
    real_link = os.link

    def recording_link(src, dst):
        events.append(("link", Path(src)))
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", recording_link)
    path = api_key.ensure_key(tmp_path / "vct")
    kinds = [kind for kind, _ in events]
    assert kinds == ["restrict", "link", "restrict"]
    assert events[0][1] != path and events[0][1].name.endswith(".tmp")
    assert events[1][1] == events[0][1]


def test_a_concurrent_first_key_wins_and_is_never_overwritten(tmp_path, monkeypatch):
    """Publication is a hard link, which fails on an existing name: a racing
    second install keeps the FIRST key (a rename would swap the inode under a
    running container's bind mount)."""
    root = tmp_path / "vct"
    real_link = os.link

    def racing_link(src, dst):
        Path(dst).write_text("W" * 43 + "\n", encoding="utf-8")  # the other process won
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", racing_link)
    api_key.ensure_key(root)
    assert api_key.read_key(root) == "W" * 43
    assert [p.name for p in (root / "keys").iterdir()] == ["local-models.key"], "temp file removed"


@pytest.mark.parametrize("content", ["", "short\n", "has space " + "x" * 40])
def test_a_broken_key_file_is_an_error_naming_the_fix_and_is_kept(tmp_path, content):
    root = tmp_path / "vct"
    path = api_key.key_path(root)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    for call in (api_key.ensure_key, api_key.read_key, api_key.auth_headers):
        with pytest.raises(api_key.LocalModelsKeyError, match="python install.py --update"):
            call(root)
    assert path.read_text(encoding="utf-8") == content, "never silently regenerated"


def test_a_missing_key_names_the_fix(tmp_path):
    with pytest.raises(api_key.LocalModelsKeyError, match=r"missing — run python install.py --update"):
        api_key.auth_headers(tmp_path / "none")


def test_the_cli_prints_the_path_never_the_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    assert api_key.main(["ensure", "--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {"ok": True, "path": str(api_key.key_path())}
    assert api_key.read_key() not in out
    assert api_key.main(["path"]) == 0
    assert capsys.readouterr().out.strip() == str(api_key.key_path())


def test_the_container_reads_the_key_file_never_the_value():
    services = _services(INFRA / "docker-compose.yml")
    lm = services["local_models"]
    cmd = lm["command"]
    assert cmd[cmd.index("--api-key-file") + 1] == api_key.CONTAINER_KEY_PATH
    key_mount = f"${{{api_key.KEY_FILE_ENV_KEY}:?"
    assert any(v.startswith(key_mount) and v.endswith(f":{api_key.CONTAINER_KEY_PATH}:ro")
               for v in lm["volumes"])
    assert not any("--api-key" == a for a in cmd), "never the key in argv"
    ce = services["code_embed"]
    assert ce["environment"][api_key.CONTAINER_KEY_FILE_ENV] == api_key.CONTAINER_KEY_PATH
    assert any(v.startswith(key_mount) and v.endswith(f":{api_key.CONTAINER_KEY_PATH}:ro")
               for v in ce["volumes"])
    legacy = _services(LEGACY)["local_models"]
    assert legacy["command"][legacy["command"].index("--api-key-file") + 1] == api_key.CONTAINER_KEY_PATH
    assert any(v.endswith(f":{api_key.CONTAINER_KEY_PATH}:ro") for v in legacy["volumes"])


def test_install_and_native_provisioning_create_the_key_first(tmp_path, monkeypatch):
    """The native descriptor is written only after ``ensure_key`` (it names
    the file), and install's step-2 helper creates it before any service."""
    from vco_lib.local_model_server import native

    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct"))
    assert not api_key.key_path().exists()
    result = SimpleNamespace(exe=tmp_path / "rt" / "llama-server.exe", backend="cpu", asset="a",
                             sha256="s", gpu="cpu")
    native._finish(result, native.Host(os="windows", arch="x64"), SimpleNamespace(release="b13043"),
                   None, tmp_path / "models", 11435)
    launch = json.loads((tmp_path / "models" / "launch.json").read_text(encoding="utf-8"))
    assert launch["argv"][launch["argv"].index("--api-key-file") + 1] == str(api_key.key_path())
    assert launch["argv"][launch["argv"].index("--host") + 1] == "0.0.0.0"
    assert api_key.read_key() not in json.dumps(launch)


def test_uninstall_removes_the_key(tmp_path):
    from vco_lib import uninstall_artifacts as ua

    root = tmp_path / "vct"
    path = api_key.ensure_key(root)
    plan = ua.build_plan(os_name="Linux", home=tmp_path / "home", vct_root=root, env={})
    assert any(r.path == path for r in plan.remove)
    assert path.parent in plan.prune_if_empty
    ua.execute(plan)
    assert not path.exists() and not path.parent.exists()


# ── Part B: every Python client sends the key ───────────────────────────────


def _backend(url):
    from vco_lib.local_model_server.llamacpp import LlamaServerBackend

    return LlamaServerBackend(url, requests.Session(), timeout=10.0)


def _call_backend_embed(url):
    return _backend(url).embed(QWEN, ["hello"])


def _call_backend_list(url):
    return _backend(url).list_models()


def _call_ops_get(url):
    from vco_lib.local_models_ops import UrllibHttp

    return UrllibHttp().get_json(f"{url}/v1/models", 5.0)


def _call_ops_post(url):
    from vco_lib.local_model_server.llamacpp import embeddings_request_body
    from vco_lib.local_models_ops import UrllibHttp

    reply = UrllibHttp().post_json(f"{url}/v1/embeddings", embeddings_request_body(QWEN, "x"), 5.0)
    assert reply.status_code == 200, reply.text
    return reply


def _call_chat(url):
    from vco_lib.local_model_server.chat import generate

    return generate(url, "say hi", model="qwen3.5:9b", timeout=10.0)


def _own_probe_row(url):
    """Make a test-owned listener the recorded VCO-managed endpoint while a
    probe client runs. ``create=True`` keeps this harness valid on the pre-fix
    source too, so the new security tests below are the red-proof."""
    from vco_lib.service_endpoints import EndpointRow

    parsed = urllib.parse.urlsplit(url)
    row = EndpointRow(service="local_models", mode="vco_managed", host=parsed.hostname or "",
                      port=parsed.port or 80, scheme=parsed.scheme, source="install_probe")
    return patch("vco_lib.service_probe_http._managed_local_models_row", return_value=row, create=True)


def _call_probe(url):
    from vco_lib.service_probe_http import open_probe

    with _own_probe_row(url), open_probe(f"{url}/v1/models", 5.0) as resp:
        return resp.status


def _call_detection(url):
    from vco_lib import service_detection

    with _own_probe_row(url):
        reply = service_detection.default_fetch(f"{url}/v1/models", 5.0)
    assert reply is not None and reply.status == 200, reply
    return reply


def _call_lifecycle(url):
    from vco_lib import service_lifecycle

    with _own_probe_row(url):
        body = service_lifecycle._default_fetch_json(f"{url}/v1/models", 5.0)
    assert body is not None
    return body


def _call_adoption(url):
    from vco_lib import service_adoption

    with _own_probe_row(url):
        status = service_adoption._default_fetch(f"{url}/v1/models", 5.0)
    assert status == 200
    return status


def _call_weaviate_mcp(url):
    server = importlib.import_module("weaviate_mcp.server")
    emb = importlib.import_module("weaviate_mcp.embeddings")
    old = server.OLLAMA_URL
    server.OLLAMA_URL = url
    try:
        return asyncio.run(emb.local_server_embed(QWEN, "hello", timeout_s=10.0))
    finally:
        server.OLLAMA_URL = old


def _call_code_embed_host(url):
    ces = importlib.import_module("claude_mcp_servers.code_embedding_service.server")
    old = ces.OLLAMA_URL, ces.MODEL_NAME
    ces.OLLAMA_URL, ces.MODEL_NAME = url, QWEN
    try:
        return ces._embed_ollama(["hello"])
    finally:
        ces.OLLAMA_URL, ces.MODEL_NAME = old


def _call_install_probe(url):
    install = importlib.import_module("install")
    with _own_probe_row(url):
        assert install._probe_http(f"{url}/v1/models", timeout=5.0) == f"{url}/v1/models"


def _summary_backends():
    sys.path.insert(0, str(REPO_ROOT / "templates" / "scripts"))
    try:
        return importlib.import_module("summary_backends")
    finally:
        sys.path.remove(str(REPO_ROOT / "templates" / "scripts"))


def _call_summary_probe(url):
    """Both of the summary ladder's own probes (presence and residency)."""
    sb = _summary_backends()
    old = sb.OLLAMA_URL
    sb.OLLAMA_URL = url
    try:
        with _own_probe_row(url):
            return sb.local_model_available(), sb._ollama_model_resident("qwen3.5:9b")
    finally:
        sb.OLLAMA_URL = old


CLIENTS = {
    "llamacpp.LlamaServerBackend.embed": _call_backend_embed,
    "llamacpp.LlamaServerBackend.list_models": _call_backend_list,
    "local_models_ops.UrllibHttp.get_json": _call_ops_get,
    "local_models_ops.UrllibHttp.post_json": _call_ops_post,
    "local_model_server.chat.generate": _call_chat,
    "service_probe_http.open_probe": _call_probe,
    "service_detection.default_fetch": _call_detection,
    "service_lifecycle._default_fetch_json": _call_lifecycle,
    "service_adoption._default_fetch": _call_adoption,
    "weaviate_mcp.embeddings.local_server_embed": _call_weaviate_mcp,
    "code_embedding_service._embed_ollama (host)": _call_code_embed_host,
    "install._probe_http": _call_install_probe,
    "summary_backends.local_model_available": _call_summary_probe,
}


def test_code_embed_health_never_receives_the_local_models_key():
    from vco_lib.local_models_ops import CODE_EMBED_READY, code_embed_verdict

    with _recording_http_server() as code_embed:
        state, _why = code_embed_verdict(code_embed.url, timeout_s=1.0, container=lambda: None)
        assert state == CODE_EMBED_READY
        assert code_embed.requests, "the health probe reached the fake code-embed service"
        assert _authorization_arrivals(code_embed) == 0


@pytest.mark.parametrize("client", ["ops-get", "ops-post", "chat", "summary-probes"])
def test_keyed_urllib_clients_never_forward_authorization_to_a_redirect_target(client):
    with _recording_http_server() as target, _recording_http_server(target.url) as redirector:
        try:
            if client == "ops-get":
                _call_ops_get(redirector.url)
            elif client == "ops-post":
                _call_ops_post(redirector.url)
            elif client == "chat":
                _call_chat(redirector.url)
            else:
                _call_summary_probe(redirector.url)
        except Exception:
            # A refused redirect is the intended outcome for most callers;
            # their own HTTP error mapping is covered by their unit suites.
            pass
        assert _authorization_arrivals(target) == 0


@pytest.mark.parametrize("client", ["llamacpp-embed", "llamacpp-list", "code-embed", "weaviate-mcp"])
def test_keyed_http_clients_never_follow_a_redirect(client):
    calls = {
        "llamacpp-embed": _call_backend_embed,
        "llamacpp-list": _call_backend_list,
        "code-embed": _call_code_embed_host,
        "weaviate-mcp": _call_weaviate_mcp,
    }
    with _recording_http_server() as target, _recording_http_server(target.url) as redirector:
        try:
            calls[client](redirector.url)
        except Exception:
            pass  # a refused 3xx is surfaced in each client's own error shape
        assert target.requests == [], f"{client} followed the redirect to its target"


@pytest.mark.parametrize("client", ["llamacpp-embed", "llamacpp-list", "code-embed"])
def test_keyed_requests_clients_ignore_http_proxy_for_loopback(client, monkeypatch):
    calls = {
        "llamacpp-embed": _call_backend_embed,
        "llamacpp-list": _call_backend_list,
        "code-embed": _call_code_embed_host,
    }
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    with _recording_http_server() as proxy, fake_llama_server(DEFAULT_MODELS) as local:
        for key in ("HTTP_PROXY", "http_proxy"):
            monkeypatch.setenv(key, proxy.url)
        try:
            with _own_probe_row(local.url):
                calls[client](local.url)
        except Exception:
            pass
        assert proxy.requests == [], f"{client} sent the keyed loopback request through HTTP_PROXY"
        assert local.requests, f"{client} did not reach the loopback server directly"


@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_every_python_client_sends_the_key(client):
    with fake_llama_server(DEFAULT_MODELS + CHAT_MODELS) as fake:
        with _own_probe_row(fake.url):
            CLIENTS[client](fake.url)
        assert fake.requests, "the client reached the server"
        assert fake.unauthorized == [], f"{client} sent a request without the key"


@pytest.mark.parametrize("client", sorted(set(CLIENTS) - {
    # these two report a missing key in their own words (asserted below)
    "summary_backends.local_model_available", "code_embedding_service._embed_ollama (host)",
}))
def test_a_missing_key_is_loud_and_nothing_is_sent_without_it(client, tmp_path, monkeypatch):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "no-key"))
    with fake_llama_server(api_key="k" * 43) as fake:  # vco-secret-scan: test-placeholder
        with _own_probe_row(fake.url), pytest.raises(api_key.LocalModelsKeyError, match="python install.py --update"):
            CLIENTS[client](fake.url)
        assert fake.requests == [] and fake.unauthorized == [], "never an unauthenticated retry"


def test_the_code_embed_host_leg_reports_a_missing_key_as_its_502(tmp_path, monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "no-key"))
    with fake_llama_server(api_key="k" * 43) as fake:  # vco-secret-scan: test-placeholder
        with _own_probe_row(fake.url), pytest.raises(HTTPException) as caught:
            _call_code_embed_host(fake.url)
        assert caught.value.status_code == 502 and "python install.py --update" in caught.value.detail
        assert fake.requests == [] and fake.unauthorized == []


def test_the_summary_ladder_reports_a_missing_key_and_moves_on(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "no-key"))
    with fake_llama_server(DEFAULT_MODELS + CHAT_MODELS, api_key="k" * 43) as fake:  # vco-secret-scan: test-placeholder
        assert _call_summary_probe(fake.url) == (False, False)
        assert fake.requests == [] and fake.unauthorized == []
    captured = capsys.readouterr()
    assert "python install.py --update" in captured.out + captured.err


def test_the_code_embed_container_reads_the_mounted_key_file(tmp_path, monkeypatch):
    """The image has no vco_lib: the key comes from the file compose mounts,
    named by ``LOCAL_MODELS_API_KEY_FILE``."""
    ces = importlib.import_module("claude_mcp_servers.code_embedding_service.server")
    assert ces.LOCAL_MODELS_KEY_FILE_ENV == api_key.CONTAINER_KEY_FILE_ENV
    key_file = tmp_path / "mounted.key"
    key_file.write_text("m" * 43 + "\n", encoding="utf-8")
    monkeypatch.setenv(api_key.CONTAINER_KEY_FILE_ENV, str(key_file))
    monkeypatch.setenv(ces.LOCAL_MODELS_KEY_ALLOWED_ENV, "1")
    monkeypatch.setattr(ces, "VCO_LIB_AVAILABLE", False)
    assert ces._local_models_auth_headers() == {"Authorization": "Bearer " + "m" * 43}
    monkeypatch.setenv(ces.LOCAL_MODELS_KEY_ALLOWED_ENV, "0")
    with pytest.raises(RuntimeError, match="refusing to read"):
        ces._local_models_auth_headers()
    monkeypatch.setenv(ces.LOCAL_MODELS_KEY_ALLOWED_ENV, "1")
    key_file.write_text("\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="python install.py --update"):
        ces._local_models_auth_headers()
    monkeypatch.delenv(api_key.CONTAINER_KEY_FILE_ENV)
    with pytest.raises(RuntimeError, match=api_key.CONTAINER_KEY_FILE_ENV):
        ces._local_models_auth_headers()


def test_code_embed_key_permission_is_projected_from_the_endpoint_row():
    from vco_lib import compose_env
    from vco_lib.service_endpoints import EndpointRow

    key = compose_env.CODE_EMBED_LOCAL_MODELS_KEY_ALLOWED_KEY
    for mode, host, expected in (("vco_managed", "localhost", "1"),
                                 ("vco_managed", "gpu.lan", "0"),
                                 ("adopted_external", "127.0.0.1", "0")):
        row = EndpointRow(service="local_models", mode=mode, host=host, port=11435,
                          source="install_probe")
        values, _ = compose_env.service_key_values({"local_models": row}, runtime="podman")
        assert values[key] == expected
    values, _ = compose_env.service_key_values({}, runtime="podman")
    assert key not in values  # no file is created; compose's default is deny


def test_a_probe_of_another_service_never_carries_the_key():
    from vco_lib.service_endpoints import EndpointRow
    from vco_lib.service_probe_http import probe_headers

    own = EndpointRow(service="local_models", mode="vco_managed", host="127.0.0.1",
                      port=11435, source="install_probe")
    with patch("vco_lib.service_probe_http._managed_local_models_row", return_value=own, create=True):
        for url in ("http://127.0.0.1:8081/v1/meta", "http://127.0.0.1:8081/v1/schema",
                    "http://127.0.0.1:11440/health", "http://127.0.0.1:11435/health"):
            assert probe_headers(url) == {}, url
        assert probe_headers("http://127.0.0.1:11435/v1/models") == api_key.auth_headers()
        assert probe_headers("http://127.0.0.1:11435/models") == api_key.auth_headers()


def test_probe_key_origin_rule_matches_the_shared_rust_parity_table():
    from vco_lib.service_endpoints import EndpointRow
    from vco_lib.service_probe_http import key_origin_required, probe_key_required

    cases = json.loads((REPO_ROOT / "tests" / "fixtures" / "local_models_probe_key_parity.json").read_text())
    for case in cases:
        row = EndpointRow(service="local_models", source="install_probe", **case["row"])
        assert probe_key_required(case["url"], row) is case["expected"], case["name"]
        assert key_origin_required(case["url"], row) is case["auth_expected"], case["name"]


def test_auth_headers_for_refuses_lan_foreign_and_shell_fallback_urls(monkeypatch):
    from vco_lib.service_endpoints import EndpointRow
    from vco_lib import service_probe_http as sph

    own = EndpointRow(service="local_models", mode="vco_managed", host="127.0.0.1",
                      port=11435, source="install_probe")
    monkeypatch.setattr(sph, "_managed_local_models_row", lambda: own)
    assert api_key.auth_headers_for("http://127.0.0.1:11435/v1/embeddings") == api_key.auth_headers()
    monkeypatch.setenv("LOCAL_MODELS_URL", "http://gpu.lan:11434")
    for url in ("http://gpu.lan:11434/v1/embeddings", "http://127.0.0.1:11436/models",
                "http://127.0.0.1:9/v1/models"):
        with pytest.raises(api_key.LocalModelsKeyError, match="refusing to send"):
            api_key.auth_headers_for(url)
    adopted = EndpointRow(service="local_models", mode="adopted_external", host="127.0.0.1",
                          port=11435, source="user_cli")
    monkeypatch.setattr(sph, "_managed_local_models_row", lambda: adopted)
    with pytest.raises(api_key.LocalModelsKeyError, match="refusing to send"):
        api_key.auth_headers_for("http://127.0.0.1:11435/models")


def test_probe_headers_never_key_a_lan_or_foreign_loopback_candidate(monkeypatch):
    from vco_lib.service_endpoints import EndpointRow
    from vco_lib import service_probe_http as sph

    own = EndpointRow(service="local_models", mode="vco_managed", host="127.0.0.1",
                      port=11435, source="install_probe")
    monkeypatch.setattr(sph, "_managed_local_models_row", lambda: own, raising=False)
    monkeypatch.setattr(api_key, "auth_headers", lambda: pytest.fail("auth_headers was read for a foreign candidate"))
    assert sph.probe_headers("http://192.168.1.20:11435/v1/models") == {}
    assert sph.probe_headers("http://127.0.0.1:11436/v1/models") == {}
    adopted = EndpointRow(service="local_models", mode="adopted_external", host="127.0.0.1",
                          port=11435, source="user_cli")
    monkeypatch.setattr(sph, "_managed_local_models_row", lambda: adopted)
    assert sph.probe_headers("http://127.0.0.1:11435/v1/models") == {}


def test_an_unkeyed_llama_shaped_401_is_detection_evidence():
    from vco_lib import service_detection as det
    from vco_lib.local_model_server.health import RUNTIME_LLAMACPP

    body = json.dumps(UNAUTHORIZED_BODY)
    probe = det.probe_endpoint("local_models", "http://127.0.0.1:11436",
                               fetch=lambda _url, _timeout: det.HttpResponse(401, body))
    assert probe.answered and probe.is_service and probe.auth_required
    assert probe.runtime == RUNTIME_LLAMACPP
    assert "keyed llama-server" in probe.detail


def test_the_fake_gate_matches_the_measured_server():
    """The fake's 401 body and public routes are the b13043 probe's."""
    fixture = (REPO_ROOT / "tests" / "fixtures" / "local_models_api_key_probe" / "probe-output.txt")
    text = fixture.read_text(encoding="utf-8")
    assert json.dumps(UNAUTHORIZED_BODY, separators=(",", ":")) in text
    assert re.search(r"^GET /health \(no key\)\s+200", text, re.M)
    for route in ("/v1/models", "/models", "/slots", "/props"):
        assert re.search(rf"^GET {re.escape(route)} \(no key\)\s+401", text, re.M), route
    with fake_llama_server() as fake:
        with urllib.request.urlopen(f"{fake.url}/health", timeout=5) as resp:
            assert resp.status == 200
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"{fake.url}/v1/models", timeout=5)
        assert caught.value.code == 401


# ── parity pins: one value, several languages ───────────────────────────────


def test_the_rust_probe_paths_and_key_shape_match_python():
    from vco_lib.local_model_server.llamacpp import KEY_GATED_PROBE_PATHS

    core = REPO_ROOT / "launcher" / "src-tauri" / "vct-launcher-core" / "src" / "services"
    probe = (core / "probe_http.rs").read_text(encoding="utf-8")
    m = re.search(r"KEY_GATED_PROBE_PATHS: \[&str; \d+\] = \[([^\]]*)\]", probe)
    assert m and re.findall(r'"([^"]+)"', m.group(1)) == list(KEY_GATED_PROBE_PATHS)
    key_rs = (core / "local_models_key.rs").read_text(encoding="utf-8")
    assert "(32..=256).contains(&key.len())" in key_rs
    assert api_key._KEY_SHAPE.pattern == r"[A-Za-z0-9_-]{32,256}"
    # the bridge reply carries the key PATH under `api_key`
    from vco_lib.local_model_server import launch

    assert launch.native_paths()["api_key"] == str(api_key.key_path())


# ── adoption / hand-to-vco: the reconciled config of a pre-NETX container ───


def _live(**kw):
    from vco_lib import service_adoption as sa

    return sa.LiveServiceState(**kw)


def test_adoption_lets_the_key_file_mount_be_added_and_nothing_else():
    """The data-identity gate refuses any mount the live container lacks; the
    read-only key FILE is the one exception (it carries no data)."""
    from vco_lib import service_adoption as sa

    cache = sa.MountSpec("volume", "vco_code_embed_cache", "/cache", "")
    live = _live(mounts=(cache,))
    key_source = str(api_key.key_path())
    key_ro = f"{key_source}:{api_key.CONTAINER_KEY_PATH}:ro"
    cfg = {"volumes": ["code_embed_cache:/cache", key_ro]}
    top = {"code_embed_cache": {"name": "vco_code_embed_cache"}}
    assert sa._mount_problems(cfg, top, live, "code_embed") == []
    canonical_equivalent = str(api_key.key_path().parent / ".." / "keys" / api_key.KEY_FILENAME)
    equivalent = {"volumes": ["code_embed_cache:/cache",
                              f"{canonical_equivalent}:{api_key.CONTAINER_KEY_PATH}:ro"]}
    assert sa._mount_problems(equivalent, top, live, "code_embed") == []
    wrong_source = {"volumes": ["code_embed_cache:/cache",
                                f"{key_source}.other:{api_key.CONTAINER_KEY_PATH}:ro"]}
    assert sa._mount_problems(wrong_source, top, live, "code_embed"), \
        "a read-only bind of any other source is not the key-mount exception"
    rw = {"volumes": ["code_embed_cache:/cache",
                      f"{key_source}:{api_key.CONTAINER_KEY_PATH}"]}
    assert sa._mount_problems(rw, top, live, "code_embed"), "a writable key mount is refused"
    other = {"volumes": ["code_embed_cache:/cache", "/srv/x:/data:ro"]}
    assert sa._mount_problems(other, top, live, "code_embed"), "any other added mount is refused"


def test_adoption_reads_the_host_port_of_a_loopback_publish():
    """``127.0.0.1:8081:8080``: the host port is 8081 — reading the ip as the
    port would plan an extra ``8081:8080`` publish on every interface."""
    from vco_lib import service_adoption as sa

    live = _live(host_ports={"8080": "8081"})
    cfg = {"ports": ["127.0.0.1:8081:8080"]}
    fragments, _refusals = sa.reconcile_service("weaviate", live, cfg, {})
    assert fragments["ports"] == []
    moved = _live(host_ports={"8080": "18081"})
    fragments, _refusals = sa.reconcile_service("weaviate", moved, cfg, {})
    assert fragments["ports"] == ["18081:8080"]


def test_the_adoption_reader_models_the_key_mount_interpolation():
    from vco_lib import service_adoption as sa

    assert sa._substitute_str("${K:?fix it}:/run/k:ro", {}) == ":/run/k:ro"
    assert sa._substitute_str("${K:?fix it}:/run/k:ro", {"K": "/h/k"}) == "/h/k:/run/k:ro"
    assert sa._substitute_str("${B:-127.0.0.1}:8081:8080", {}) == "127.0.0.1:8081:8080"


def test_shipped_model_listing_and_health_instructions_do_not_make_unauthenticated_calls():
    template = (REPO_ROOT / "templates" / "ORCHESTRATOR-CLAUDE.md.template").read_text(encoding="utf-8")
    troubleshooting = (REPO_ROOT / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    audit = (REPO_ROOT / "docs" / "post-install" / "POST-INSTALL-HEALTH-AUDIT.md").read_text(encoding="utf-8")
    for text in (template, troubleshooting, audit):
        for line in text.splitlines():
            if "curl" in line and (("11435" in line or "LOCAL_MODELS_URL" in line)
                                   and "/v1/models" in line):
                assert "-H @<(" in line or "-H @-" in line, \
                    "a shipped curl model listing must read the header from a file or stdin"
    assert "python -m vco_lib.local_models_ops ollama-health" in template
    assert "-H @<(" in troubleshooting, "the manual POSIX model listing keeps the key out of argv"
