# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""``git-credential-vct`` also serves a token saved in the launcher (A-079).

It used to read the file store only, so ``git push`` found nothing on a
machine whose PAT lives where the launcher puts it. Driven here end to end:
the real helper, the shipped resolver beside it, a localhost hub.
"""

from __future__ import annotations

import http.server
import json
import re
import shutil
import subprocess
import threading
import urllib.parse
from pathlib import Path

import pytest

from tests.common.child_env import child_env

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER = REPO_ROOT / "tools" / "vct-secrets" / "git-credential-vct"
KEYCHAIN = "synthetic-keychain-token"
STORED = "synthetic-file-token"
STDIN = "protocol=https\nhost=github.com\n\n"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("curl") is None,
    reason="the helper is a bash script and its resolver needs curl",
)


@pytest.fixture
def hub():
    """``serves``: the project ids whose /env answers with the token."""
    state: dict = {"serves": {"root-id"}, "projects": {}, "code": "key_not_active", "status": 404}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_GET(self):  # noqa: N802
            url = urllib.parse.urlparse(self.path)
            parts = url.path.strip("/").split("/")
            if parts[-1] == "by-path":
                path = urllib.parse.parse_qs(url.query)["path"][0]
                pid = state["projects"].get(path)
                status, body = (200, {"id": pid}) if pid else (
                    404, {"error": {"code": "project_not_found", "message": ""}})
            elif parts[-1] == "env" and parts[-2] in state["serves"]:
                status, body = 200, {"github_pat": KEYCHAIN}
            else:
                status, body = state["status"], {"error": {"code": state["code"], "message": ""}}
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["port"] = server.server_address[1]
    yield state
    server.shutdown()
    server.server_close()
    thread.join(timeout=10)


def _run(tmp_path, port, *, helper=HELPER, stdin=STDIN, **extra):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    env = child_env(
        HOME=str(tmp_path), VCT_SECRETS_DIR=str(tmp_path / "store"),
        VCT_STATE_DIR=str(tmp_path / "state"), VCT_HUB_PORT=str(port),
        VCT_HUB_TOKEN="hub-tok", VCT_HUB_TOKEN_STRICT="1", **extra,
    )
    return subprocess.run(["bash", str(helper), "get"], input=stdin, env=env, cwd=repo,
                          capture_output=True, text=True, timeout=120)


def _store(tmp_path):
    path = tmp_path / "store" / "shared" / "github_pat"
    path.parent.mkdir(parents=True)
    path.write_text(STORED + "\n")
    path.chmod(0o600)


def test_a_token_saved_in_the_launcher_is_served(tmp_path, hub):
    hub["projects"][str(REPO_ROOT)] = "root-id"
    r = _run(tmp_path, hub["port"])
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"username=git\npassword={KEYCHAIN}\n\n", (r.stdout, r.stderr)
    assert "launcher's keychain" in r.stderr
    assert KEYCHAIN not in r.stderr


def test_the_repos_own_project_is_asked_first(tmp_path, hub):
    hub["projects"][str(tmp_path / "repo")] = "repo-id"
    hub["serves"] = {"repo-id"}
    assert f"password={KEYCHAIN}" in _run(tmp_path, hub["port"]).stdout


def test_the_file_store_still_wins_and_is_named(tmp_path, hub):
    hub["projects"][str(REPO_ROOT)] = "root-id"
    _store(tmp_path)
    r = _run(tmp_path, hub["port"], VCT_PROJECT_ROOT_PATTERN=str(tmp_path / "elsewhere"))
    assert f"password={STORED}" in r.stdout
    assert "file store" in r.stderr and STORED not in r.stderr


@pytest.mark.parametrize("status,code,says", [
    (404, "key_not_active", "or in the launcher's keychain"),
    (503, "keychain_locked", "keychain is locked"),
])
def test_a_miss_serves_nothing_and_says_why(tmp_path, hub, status, code, says):
    hub.update(serves=set(), status=status, code=code)
    hub["projects"][str(REPO_ROOT)] = "root-id"
    r = _run(tmp_path, hub["port"])
    assert (r.returncode, r.stdout) == (0, "")
    assert says in r.stderr, r.stderr


def test_a_copy_finds_the_checkout_by_env_and_never_in_the_repo(tmp_path, hub):
    """git runs the helper inside any clone: a resolver planted there must
    not be run."""
    hub["projects"][str(REPO_ROOT)] = "root-id"
    copy = tmp_path / "bin" / "git-credential-vct"
    copy.parent.mkdir()
    shutil.copy(HELPER, copy)
    planted = tmp_path / "repo" / "templates" / "scripts" / "vct_secrets_resolve.sh"
    planted.parent.mkdir(parents=True)
    planted.write_text("printf planted\n")
    r = _run(tmp_path, hub["port"], helper=copy, VCT_ORCHESTRATOR_ROOT="")
    assert r.stdout == "" and "inside the checkout" in r.stderr, (r.stdout, r.stderr)
    r = _run(tmp_path, hub["port"], helper=copy, VCT_ORCHESTRATOR_ROOT=str(REPO_ROOT))
    assert f"password={KEYCHAIN}" in r.stdout, r.stderr


def test_other_hosts_and_a_given_username(tmp_path, hub):
    hub["projects"][str(REPO_ROOT)] = "root-id"
    assert _run(tmp_path, hub["port"], stdin="host=example.com\n\n").stdout == ""
    r = _run(tmp_path, hub["port"], stdin="host=github.com\nusername=octo\n\n")
    assert r.stdout.startswith("username=octo\n")


def test_no_bash_4_syntax():
    """macOS ships bash 3.2. The resolver it calls is held to the same."""
    bash4 = re.compile(r"declare -[A-Za-z]*[An]|\$\{\w+(?:,,|\^\^)|\bmapfile\b|\breadarray\b")
    for script in (HELPER, REPO_ROOT / "templates" / "scripts" / "vct_secrets_resolve.sh"):
        code = "\n".join(line for line in script.read_text(encoding="utf-8").splitlines()
                         if not line.lstrip().startswith("#"))
        assert not bash4.search(code), script.name
