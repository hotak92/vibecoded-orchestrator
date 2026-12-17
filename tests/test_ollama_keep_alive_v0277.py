# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.77 Part 9 task 6 — the Ollama keep_alive; what is left of it on llama.cpp.

History: every embed request carried a keep_alive so Ollama kept the model
resident (24h, then 10m); v0.2.106 moved unloading to the hub; v0.2.111 moved
the server to llama.cpp, where no route reads a keep-alive. These tests pin:

  - an EMBED request carries no keep_alive (``/v1/embeddings`` body);
  - the CHAT body carries none either since P4 moved it to llama.cpp — the
    legacy ``_with_keep_alive`` helper went with the Ollama-API GENERATE body;
  - ``VCO_OLLAMA_KEEP_ALIVE`` is RETIRED: it changes nothing, has no alias,
    and the Preferences "Keep loaded" list replaced it (owner 2026-12-11:
    "it is the keep-alive"; no compatibility machinery);
  - the server's own idle timer is OFF in the shipped router preset: the hub
    is the one owner of unloading.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from vco_lib import local_models_embed_body as body_mod
from vco_lib.embedding_providers import local_models as ollama_mod

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _wire_test_key(monkeypatch):
    from vco_lib.local_model_server import api_key, llamacpp

    monkeypatch.setattr(llamacpp, "auth_headers_for", lambda _url: api_key.auth_headers())



def test_the_legacy_keep_alive_helpers_are_gone_with_the_ollama_generate_body():
    """v0.2.111 (P4): the chat client moved to llama.cpp, whose every route
    ignores a keep-alive. The legacy Ollama-API GENERATE body's keep_alive
    helpers went with that body — no shipped request carries one, and the hub
    owns unloading. RED-PROOF: on the pre-P4 tree these helpers existed and the
    generate body carried ``keep_alive``."""
    from vco_lib import local_models_embed_body as body_mod
    from vco_lib.ollama_generate import generate_request_body

    assert not hasattr(ollama_mod, "_keep_alive")
    assert not hasattr(ollama_mod, "_with_keep_alive")
    assert not hasattr(body_mod, "_keep_alive")
    assert not hasattr(body_mod, "_with_keep_alive")
    assert "keep_alive" not in generate_request_body("qwen3.5:9b", prompt="hi")


class _FakeResp:
    status_code = 200

    def json(self):
        return {"data": [{"embedding": [0.1, 0.2, 0.3], "index": 0}]}

    @property
    def text(self):
        return ""


def test_embed_requests_carry_no_keep_alive_since_llamacpp():
    """v0.2.111 (llama.cpp P1): an EMBED request is a ``/v1/embeddings`` body
    (model + input). The model's residency is the hub's (its idle unload, the
    Keep loaded list; the server's own timer is off), so no keep_alive is
    sent. P4 moved the CHAT body to llama.cpp too — no request carries one."""
    captured = {}

    def _fake_bounded_post(session, url, json=None, timeout=None, headers=None,  # noqa: A002
                           allow_redirects=False, proxies=None):
        from vco_lib.local_model_server.api_key import auth_headers as _auth  # v0.2.111 NETX
        assert headers == _auth(), "the local model server request carries its key"
        assert allow_redirects is False and proxies == {"http": "", "https": ""}
        captured["json"] = json
        return _FakeResp()

    from vco_lib.embedding_providers import _http

    with mock.patch.object(_http, "bounded_post", _fake_bounded_post):
        adapter = ollama_mod.OllamaAdapter("http://x:11435", session=mock.MagicMock())
        adapter.embed("qwen3-embedding:0.6b", "hello", num_ctx=8192)

    assert "keep_alive" not in captured["json"], captured["json"]


@pytest.mark.parametrize("value", ["2h", "-1", "0", ""])
def test_the_retired_override_variable_changes_nothing(monkeypatch, value):
    """v0.2.111: ``VCO_OLLAMA_KEEP_ALIVE`` used to override the keep_alive VCO's
    callers sent (``-1`` = keep a model loaded for good). It is retired with
    no alias: whatever it holds, every body is the shipped one and install
    writes no keep-alive knob. To keep a model loaded for good: Preferences →
    Ollama model unloading → Keep loaded.

    RED-PROOF: on the pre-change tree the generate body carried ``value`` (as
    a number for ``-1`` / ``0``), and install persisted it to
    ``infrastructure/.env``."""
    from vco_lib import compose_env
    from vco_lib.ollama_generate import generate_request_body

    monkeypatch.setenv("VCO_OLLAMA_KEEP_ALIVE", value)
    assert "keep_alive" not in generate_request_body("qwen3.5:9b", prompt="hi")
    assert "keep_alive" not in body_mod.embed_request_body("qwen3-embedding:0.6b", input="x")
    template = json.loads(body_mod.container_body_template("qwen3-embedding:0.6b"))
    assert "keep_alive" not in template
    assert not hasattr(body_mod, "CONTAINER_KEEP_ALIVE_ENV_KEY")
    assert not hasattr(compose_env, "container_keep_alive_environ")
    env = compose_env.compose_substitution_env(
        {"code_backend": "ollama", "code_model": "unclemusclez/jina-embeddings-v2-base-code:latest"},
        infra_dir=None)
    assert not [key for key in env if "KEEP_ALIVE" in key], sorted(env)
    assert "keep_alive" not in json.loads(env[body_mod.CONTAINER_BODY_ENV_KEY])


def test_no_vco_source_reads_the_retired_variable():
    """The retirement is whole: no shipped source names it (CHANGELOG keeps
    the history). RED-PROOF: on the pre-change tree the Rust core, the
    Preferences field, the embed body builder and compose_env did."""
    from pathlib import Path

    repo = Path(__file__).resolve().parent.parent
    offenders = []
    for base in ("vco_lib", "templates", "infrastructure", "docs",
                 "launcher/src", "launcher/src-tauri/src", "launcher/src-tauri/vct-hub/src",
                 "launcher/src-tauri/vct-launcher-core/src", "claude_mcp_servers"):
        for path in (repo / base).rglob("*"):
            if not path.is_file() or path.suffix not in {
                ".py", ".rs", ".ts", ".svelte", ".md", ".toml", ".yml", ".yaml", ".ini",
                ".sh", ".ps1", ".template"} or "node_modules" in path.parts:
                continue
            if ".test." in path.name:
                continue  # the vitest pin of this very retirement names the variable
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                # A note that says the variable is retired is the retirement's
                # own record; anything else still names it as a live knob.
                if "VCO_OLLAMA_KEEP_ALIVE" in line and "retired" not in line.lower():
                    offenders.append(f"{path.relative_to(repo)}:{number}")
    assert offenders == [], f"the retired variable is still named as live: {offenders}"


def test_the_servers_own_idle_timer_is_off():
    """No shipped server-side idle release evicts a model on its own: the hub
    is the one owner of unloading. v0.2.111: the router preset's
    ``sleep-idle-seconds`` is ``-1`` (the server's "disabled") in the committed
    file both compose files mount; the Ollama-era ``OLLAMA_KEEP_ALIVE`` env is
    gone. RED-PROOF: on the pre-change tree the preset read ``2700``."""
    from vco_lib.local_model_server import preset

    for name in ("claude_mcp_servers/compose.yaml", "infrastructure/docker-compose.yml"):
        compose = (REPO_ROOT / name).read_text("utf-8")
        assert "OLLAMA_KEEP_ALIVE" not in compose, f"{name}: an Ollama-era server env survived"
        assert "local-models.ini:/etc/vco/local-models.ini:ro" in compose, name
    text = preset.PRESET_FILE.read_text("utf-8")
    assert preset.SLEEP_IDLE_DISABLED == -1
    assert "[*]\nsleep-idle-seconds = -1\n" in text, text.splitlines()[:12]
