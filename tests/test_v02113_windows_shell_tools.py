# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The resolver scripts under Git Bash on Windows (v0.2.113).

Git Bash has no ``jq``; the only ``python3`` on PATH is usually the Microsoft
Store stub; and Python's lines end in CR LF. The scripts then reported a stored
key as missing, and the collection check answered ``write`` for a collection the
project may only read. Each test builds that machine from fakes, so it says the
same on every OS.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from vco_lib.windows_bash import find_bash

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "templates" / "scripts"
BASH = find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash on this machine")

STUB = "#!/bin/bash\necho 'Python was not found; run without arguments to install' >&2\nexit 49\n"


def _tool(folder: Path, name: str, text: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o755)


@pytest.fixture
def windows_path(tmp_path: Path) -> str:
    """PATH of a Windows machine: MINGW ``uname``, the Store stub first, no
    ``jq``, and the real Python behind the ``py`` launcher, writing CR LF."""
    real = tmp_path / "real" / "python-crlf"
    _tool(real.parent, real.name, (
        "#!/bin/bash\n"
        f'"{Path(sys.executable).as_posix()}" "$@" | sed \'s/$/\\r/\'\n'
        'exit "${PIPESTATUS[0]}"\n'))
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "uname", "#!/bin/bash\necho MINGW64_NT-10.0\n")
    _tool(bin_dir, "py", f"#!/bin/bash\nprintf '%s\\r\\n' '{real.as_posix()}'\n")
    _tool(tmp_path / "Microsoft" / "WindowsApps", "python3", STUB)
    tools = tmp_path / "tools"
    for name in ("bash", "cat", "curl", "cut", "date", "dirname", "basename", "find", "grep", "head",
                 "mkdir", "mktemp", "mv", "readlink", "rm", "sed", "sleep", "sort", "stat", "tail",
                 "touch", "tr", "wc", "env", "sha256sum", "md5sum", "cksum", "id", "ls", "chmod"):
        source = shutil.which(name)
        if source and sys.platform != "win32":
            tools.mkdir(exist_ok=True)
            (tools / name).symlink_to(source)
    parts = [bin_dir, tmp_path / "Microsoft" / "WindowsApps", tools]
    if sys.platform == "win32":
        return os.pathsep.join([*map(str, parts), os.environ["PATH"]])
    return os.pathsep.join(map(str, parts))


@pytest.fixture
def hub():
    """A hub on a port of the test's own: one project, one key, read access."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if "/access" in self.path:
                body: dict = {"level": "read"}
            elif "/env" in self.path:
                body = {"MY_KEY": "synthetic-value"}
            else:
                body = {"id": "p1", "project_id": "p1", "slug": "p1", "schema_version": 1,
                        "kg_collection": "Città_KnowledgeGraph"}
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args: object) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _run(script: str, args: "list[str]", path: str, port: int, tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "hub.token").write_text("t", encoding="utf-8")
    (state / "hub.token.p1").write_text("t", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VCT_", "VCO_"))}
    env.update({"PATH": path, "VCT_STATE_DIR": str(state), "VCT_HUB_PORT": str(port),
                "VCT_HUB_TOKEN": "t", "VCO_FIND_PYTHON_PATH_ONLY": "1", "HOME": str(tmp_path)})
    assert BASH is not None
    return subprocess.run([str(BASH), (SCRIPTS / script).as_posix(), *args], env=env,
                          capture_output=True, timeout=60)


def test_a_read_only_collection_is_not_reported_writable(windows_path, hub, tmp_path):
    done = _run("vct_access_check.sh", ["p1", "Some_KG"], windows_path, hub, tmp_path)
    assert done.stdout == b"read\n", done.stderr.decode("utf-8", "replace")


def test_a_stored_key_is_found_and_has_no_invisible_end(windows_path, hub, tmp_path):
    done = _run("vct_secrets_resolve.sh", ["p1", "MY_KEY"], windows_path, hub, tmp_path)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.rstrip(b"\n") == b"synthetic-value"


def test_a_config_field_keeps_its_accent(windows_path, hub, tmp_path):
    done = _run("vct_project_config.sh", ["p1", "--field", "kg_collection"], windows_path, hub,
                tmp_path)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.rstrip(b"\n").decode("utf-8") == "Città_KnowledgeGraph"


def test_the_tuning_reader_answers_without_a_hub(windows_path, tmp_path):
    done = _run("vct_retrieval_tuning_get.sh", ["p1", "--field", "kg_tier_min"], windows_path, 9, tmp_path)
    assert done.stdout.strip().startswith(b"0."), done.stderr.decode("utf-8", "replace")
    assert b"\r" not in done.stdout


def test_git_gets_the_token_where_files_have_no_modes(windows_path, tmp_path):
    """Git Bash shows 644 for every file, so the helper refused each token."""
    store = tmp_path / "store" / "shared"
    store.mkdir(parents=True)
    (store / "github_pat").write_text("synthetic-token", encoding="utf-8")
    (store / "github_pat").chmod(0o644)
    env = dict(os.environ, PATH=windows_path, VCT_SECRETS_DIR=(tmp_path / "store").as_posix(),
               HOME=str(tmp_path))
    assert BASH is not None
    done = subprocess.run(
        [str(BASH), (ROOT / "tools/vct-secrets/git-credential-vct").as_posix(), "get"], env=env,
        input=b"protocol=https\nhost=github.com\n\n", capture_output=True, timeout=60, cwd=tmp_path)
    assert b"password=synthetic-token\n" in done.stdout, done.stderr.decode("utf-8", "replace")


@pytest.mark.parametrize("system, seconds", [("msys", "6"), ("linux-gnu", "2")])
@pytest.mark.parametrize("script", ["resolver", "vct"])
def test_a_hub_that_is_down_is_not_called_busy_on_windows(tmp_path, script, system, seconds):
    """Windows tries a closed port again for about 2 s before it refuses. A
    2 s limit ended first, and "start the launcher" became "it is busy, try
    again"."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "hub.port").write_text("9", encoding="utf-8")
    (state / "hub.token").write_text("synthetic", encoding="utf-8")
    seen = tmp_path / "curl-args"
    _tool(tmp_path / "bin", "curl", f"#!/bin/bash\necho \"$*\" >> '{seen.as_posix()}'\nexit 7\n")
    args = {"resolver": [(SCRIPTS / "vct_secrets_resolve.sh").as_posix(), "p1", "NO_SUCH_KEY"],
            "vct": [(ROOT / "tools" / "vct-secrets" / "vct").as_posix(), "get", "--project", "p1",
                    "--key", "NO_SUCH_KEY", "--trusted"]}[script]
    env = child_env(OSTYPE=system, VCT_STATE_DIR=str(state), VCT_SECRETS_DIR=str(tmp_path / "store"),
                    PATH=os.pathsep.join([str(tmp_path / "bin"), os.environ["PATH"]]))
    env.pop("VCT_HUB_PORT", None)
    env.pop("VCT_HUB_TOKEN", None)
    done = subprocess.run([str(BASH), *args], env=env, capture_output=True, text=True, timeout=60,
                          check=False)
    assert done.returncode != 0
    assert f"--connect-timeout {seconds}" in seen.read_text(encoding="utf-8"), done.stderr
    assert "busy" not in done.stderr


def _cygpath(folder: Path) -> None:
    """``cygpath`` for the drive ``c:``, as Git Bash has it."""
    if sys.platform != "win32":
        _tool(folder, "cygpath", (
            "#!/bin/bash\n"
            'case "$1" in\n'
            "  -w) p=\"${3#/c}\"; p=\"${p#C:}\"; printf 'C:%s\\n' \"${p//\\//\\\\}\" ;;\n"
            "  -u) p=\"${3#C:}\"; printf '/c%s\\n' \"${p//\\\\//}\" ;;\n"
            "esac\n"))


@pytest.mark.parametrize("given", ["C:\\dev\\some app", "/c/dev/some app"])
@pytest.mark.parametrize("script, args", [("vct_secrets_resolve.sh", ["MY_KEY"]),
                                          ("vct_project_config.sh", ["--field", "kg_collection"])])
def test_the_hub_is_asked_for_the_folder_by_its_windows_name(tmp_path, windows_path, hub_paths, script,
                                                             args, given):
    """The launcher stores ``C:\\dev\\some app``. Git Bash calls it
    ``/c/dev/some app``, and the scripts took the other form for a project id:
    either way the project was not found."""
    port, asked = hub_paths
    _cygpath(tmp_path / "bin")
    done = _run(script, [given, *args], windows_path, port, tmp_path)
    assert asked[:1] == ["C:\\dev\\some app"], done.stderr.decode("utf-8", "replace")
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")


@pytest.fixture
def hub_paths(hub, monkeypatch):
    """The hub, and each folder it was asked for."""
    asked: "list[str]" = []
    real = http.server.BaseHTTPRequestHandler.parse_request

    def parse_request(self):
        ok = real(self)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(getattr(self, "path", "")).query)
        asked.extend(query.get("path", []))
        return ok

    monkeypatch.setattr(http.server.BaseHTTPRequestHandler, "parse_request", parse_request)
    return hub, asked


def test_git_takes_the_project_token_below_a_windows_root_pattern(tmp_path, windows_path):
    """``VCT_PROJECT_ROOT_PATTERN=C:\\dev`` never matched ``$PWD``."""
    store = tmp_path / "store" / "projects" / "app"
    store.mkdir(parents=True)
    (store / "github_pat").write_text("synthetic-project-token", encoding="utf-8")
    (store / "github_pat").chmod(0o600)
    repo = tmp_path / "dev" / "app"
    repo.mkdir(parents=True)
    pattern = str(tmp_path / "dev")
    if sys.platform != "win32":
        _tool(tmp_path / "bin", "cygpath", f"#!/bin/bash\n[ \"$3\" = 'C:\\dev' ] && echo '{pattern}'\n")
        pattern = "C:\\dev"
    env = dict(os.environ, PATH=windows_path, VCT_SECRETS_DIR=(tmp_path / "store").as_posix(),
               HOME=str(tmp_path), VCT_PROJECT_ROOT_PATTERN=pattern)
    done = subprocess.run(
        [str(BASH), (ROOT / "tools/vct-secrets/git-credential-vct").as_posix(), "get"], env=env,
        input=b"protocol=https\nhost=github.com\n\n", capture_output=True, timeout=60, cwd=repo)
    assert b"password=synthetic-project-token\n" in done.stdout, done.stderr.decode("utf-8", "replace")
