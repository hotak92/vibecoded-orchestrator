# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P4 — the chat clients on llama.cpp, reasoning OFF.

The ONE chat home (``vco_lib.local_model_server.chat``) posts
``/v1/chat/completions`` with the registry row's served name, sampling and
reasoning-off flag; the served window is the preset's ``c`` (never a
per-request field). Pinned here, against the ONE fake llama-server:

* the request body carries the row's sampling and
  ``chat_template_kwargs {"enable_thinking": false}`` for every chat row whose
  ``reasoning = "off"`` — AND the rendered preset section carries
  ``reasoning = off`` (the owner ruling's BOTH halves, one test);
* a normal reply returns its content; a reasoning-only reply (empty content,
  non-empty reasoning_content) RAISES naming the model — never a blank summary;
* a JSON-asking caller's ``response_format {"type": "json_object"}`` reaches the
  wire and the reply parses as JSON;
* a 404 is reported as ``local_client_unsupported``, not a bare failure;
* ``summary_backends.call_ollama`` goes through the chat home (no Ollama wire,
  no keep_alive); ``local_model_available`` reads ``/v1/models`` presence, the
  VRAM floor and ``/models`` residency; ``ollama_available`` is its kept alias;
* ``ollama_generate.generate_request_body`` delegates to the chat home (the
  pre-P4 signature still works); load-time options are dropped, ``num_predict``
  becomes ``max_tokens``; no body carries keep_alive any more.

No live service: the fake llama-server answers over real HTTP on loopback.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "templates" / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.common.fake_llama_server import (  # noqa: E402
    CHAT_MODELS,
    FakeModel,
    fake_llama_server,
)
from vco_lib.local_model_server import chat, preset, registry  # noqa: E402
from vco_lib.local_model_server.provider import (  # noqa: E402
    LocalModelHTTPError,
    ReasoningOnlyResponseError,
)

CHAT_IDS = [s.id for s in registry.chat_models()]


@pytest.fixture(autouse=True)
def _wire_test_key(monkeypatch):
    """Wire tests use arbitrary fake URLs; NETX owns the origin-policy tests."""
    from vco_lib.local_model_server import api_key

    monkeypatch.setattr(api_key, "auth_headers_for", lambda _url: api_key.auth_headers())


def _chat_models() -> tuple[FakeModel, ...]:
    """Fresh copies per test: the module-level CHAT_MODELS instances are shared,
    and a test that mutates one (window / readable / status) must not leak into
    the next."""
    return tuple(FakeModel(m.served_as, m.dim, m.window) for m in CHAT_MODELS)


def _load_sb() -> types.ModuleType:
    path = REPO_ROOT / "templates" / "scripts" / "summary_backends.py"
    spec = importlib.util.spec_from_file_location("_sb_p4_chat", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── the body: registry sampling + reasoning OFF (both halves) ───────────────


@pytest.mark.parametrize("model", CHAT_IDS)
def test_body_carries_the_row_sampling_and_reasoning_off(model):
    spec = registry.lookup(model)
    assert spec is not None
    body = chat.chat_request_body(model, prompt="p", system="s",
                                  options={"num_predict": 1024})
    assert body["model"] == spec.served_as
    for key, value in spec.sampling.items():
        assert body[key] == value, (model, key)
    assert body["max_tokens"] == 1024
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    # The served window is the preset's c — never a per-request field.
    assert "num_ctx" not in body and "options" not in body
    assert "keep_alive" not in body


@pytest.mark.parametrize("model", CHAT_IDS)
def test_reasoning_off_in_both_the_preset_and_the_request(model):
    """Owner ruling 2026-12-10: reasoning OFF in BOTH places — the models.ini
    preset section AND the request's chat_template_kwargs."""
    spec = registry.lookup(model)
    assert spec is not None
    assert spec.reasoning == "off"
    section = preset.render_preset([spec])
    assert f"[{spec.served_as}]" in section and "reasoning = off" in section
    body = chat.chat_request_body(model, prompt="p")
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_the_committed_preset_renders_reasoning_off_for_every_chat_row():
    text = preset.PRESET_FILE.read_text(encoding="utf-8")
    for spec in registry.chat_models():
        start = text.index(f"[{spec.served_as}]")
        nxt = text.find("\n[", start + 1)
        section = text[start:nxt if nxt != -1 else len(text)]
        assert "reasoning = off" in section, spec.id


def test_load_time_options_dropped_and_num_predict_mapped():
    body = chat.chat_request_body(
        "qwen3.5:9b", prompt="p",
        options={"num_ctx": 32768, "num_gpu": 1, "num_predict": 512, "temperature": 0.3},
    )
    assert "num_ctx" not in body and "num_gpu" not in body
    assert body["max_tokens"] == 512
    assert body["temperature"] == 0.3  # caller sampling overrides the row


def test_explicit_think_overrides_the_row():
    assert chat.chat_request_body("qwen3.5:9b", prompt="p", think=True)[
        "chat_template_kwargs"] == {"enable_thinking": True}
    assert chat.chat_request_body("qwen3.5:9b", prompt="p", think=False)[
        "chat_template_kwargs"] == {"enable_thinking": False}


def test_unregistered_model_passes_through_without_a_reasoning_flag():
    body = chat.chat_request_body("some-user-model:latest", prompt="p",
                                  options={"temperature": 0.4})
    assert body["model"] == "some-user-model:latest"
    assert "chat_template_kwargs" not in body
    assert body["temperature"] == 0.4


# ── generate against the fake server ────────────────────────────────────────


def test_generate_returns_the_content_and_posts_the_chat_route():
    with fake_llama_server(_chat_models()) as fake:
        fake.chat_reply = "the summary text"
        out = chat.generate(fake.url, "prompt", model="qwen3.5:9b", system="s")
        assert out == "the summary text"
        assert fake.paths("POST") == ["/v1/chat/completions"]
        assert fake.ollama_wire_calls() == []
        body = fake.bodies("/v1/chat/completions")[0]
        assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_a_reasoning_only_reply_raises_naming_the_model():
    with fake_llama_server(_chat_models()) as fake:
        fake.reasoning_only = True
        with pytest.raises(ReasoningOnlyResponseError, match="qwen3.5:9b"):
            chat.generate(fake.url, "prompt", model="qwen3.5:9b")


def test_a_json_caller_sends_response_format_and_gets_json():
    with fake_llama_server(_chat_models()) as fake:
        out = chat.generate(fake.url, "prompt", model="qwen3.5:9b",
                            response_format={"type": "json_object"})
        body = fake.bodies("/v1/chat/completions")[0]
        assert body["response_format"] == {"type": "json_object"}
        assert isinstance(json.loads(out), dict)


def test_a_404_is_a_structured_http_error():
    with fake_llama_server(_chat_models()) as fake:
        fake.fail_next = [(404, {"error": {"code": 404, "message": "File Not Found",
                                           "type": "not_found_error"}})]
        with pytest.raises(LocalModelHTTPError) as ei:
            chat.generate(fake.url, "prompt", model="qwen3.5:9b")
        assert ei.value.status_code == 404


def test_an_over_window_prompt_is_refused_structurally():
    with fake_llama_server(_chat_models()) as fake:
        fake.models["qwen3.5-9b"].window = 4
        with pytest.raises(LocalModelHTTPError) as ei:
            chat.generate(fake.url, "word " * 50, model="qwen3.5:9b")
        assert ei.value.context_overflow


# ── the summary ladder's local tier through the chat home ───────────────────


def test_call_ollama_posts_the_chat_route_not_the_ollama_wire(monkeypatch):
    sb = _load_sb()
    with fake_llama_server(_chat_models()) as fake:
        fake.chat_reply = "ok summary"
        monkeypatch.setattr(sb, "OLLAMA_URL", fake.url)
        monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", "qwen3.5:9b", raising=False)
        assert sb.call_ollama("prompt") == "ok summary"
        assert fake.paths("POST") == ["/v1/chat/completions"]
        assert fake.ollama_wire_calls() == []
        body = fake.bodies("/v1/chat/completions")[0]
        assert "keep_alive" not in body
        assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_call_ollama_404_reports_local_client_unsupported(monkeypatch):
    sb = _load_sb()
    with fake_llama_server(_chat_models()) as fake:
        fake.fail_next = [(404, {"error": {"code": 404, "message": "File Not Found",
                                           "type": "not_found_error"}})]
        monkeypatch.setattr(sb, "OLLAMA_URL", fake.url)
        monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", "qwen3.5:9b", raising=False)
        with pytest.raises(RuntimeError, match="runs llama.cpp since v0.2.111"):
            sb.call_ollama("prompt")


def test_call_ollama_reasoning_only_is_loud(monkeypatch):
    sb = _load_sb()
    with fake_llama_server(_chat_models()) as fake:
        fake.reasoning_only = True
        monkeypatch.setattr(sb, "OLLAMA_URL", fake.url)
        monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", "qwen3.5:9b", raising=False)
        with pytest.raises(ReasoningOnlyResponseError, match="qwen3.5:9b"):
            sb.call_ollama("prompt")


def test_call_llm_threads_response_format_to_the_local_tier(monkeypatch):
    sb = _load_sb()
    sb.reset_backend_cache()
    with fake_llama_server(_chat_models()) as fake:
        monkeypatch.setattr(sb, "OLLAMA_URL", fake.url)
        monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", "qwen3.5:9b", raising=False)
        monkeypatch.setenv("KG_SUMMARY_BACKEND", "ollama")
        out = sb.call_llm("prompt", response_format={"type": "json_object"})
        assert isinstance(json.loads(out), dict)
        assert fake.bodies("/v1/chat/completions")[0]["response_format"] == {"type": "json_object"}
    sb.reset_backend_cache()


@contextmanager
def _raw_200(body: bytes, *, declared: "int | None" = None):
    """A loopback server answering every POST with 200 and ``body``;
    ``declared`` overrides Content-Length (a body cut short)."""

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — http.server's hook name
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(declared if declared is not None else len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("body, declared, why", [
    (b"<html>gateway says hi</html>", None, "not JSON"),
    (b"\xff\xfe not utf-8", None, "not JSON"),
    (b'{"choices": [', 500, "incomplete"),
])
def test_a_bad_200_body_is_a_structured_malformed_response(body, declared, why):
    """Final review C3: a non-JSON or short 200 used to leak a bare
    ``ValueError`` / ``IncompleteRead``; the docstring promises structure."""
    from vco_lib.local_model_server.provider import LocalModelError, MalformedResponseError

    with _raw_200(body, declared=declared) as url:
        with pytest.raises(MalformedResponseError) as caught:
            chat.generate(url, "prompt", model="qwen3.5:9b", timeout=10)
    assert isinstance(caught.value, LocalModelError)
    assert why in str(caught.value) and "qwen3.5:9b" in str(caught.value)


def _load_code_summary_generator(monkeypatch, tmp_path) -> types.ModuleType:
    state = tmp_path / "vct-state"
    state.mkdir()
    monkeypatch.setenv("VCT_STATE_DIR", str(state))
    from vco_lib.local_model_server.api_key import ensure_key

    ensure_key()  # v0.2.111 NETX: every install has the server's key; the fake demands it
    monkeypatch.setenv("KG_PROJECT_ROOT", str(tmp_path))
    path = REPO_ROOT / "templates" / "scripts" / "generate-code-summary.py"
    spec = importlib.util.spec_from_file_location("_p4_gen_code_summary", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_p4_gen_code_summary", mod)
    spec.loader.exec_module(mod)
    return mod


def test_the_code_summary_batch_reaches_the_local_tier_in_json_mode(monkeypatch, tmp_path):
    """Final review C2: the ONE production caller that asks for JSON is the
    code-summary batch envelope. It used to forbid the local tier outright —
    the only tier that honours ``response_format`` — so the plumbing was dead.
    A batch the local window holds now reaches it in JSON mode; one it cannot
    hold is still excluded (M-1) and never reaches the server."""
    gen = _load_code_summary_generator(monkeypatch, tmp_path)
    sb = gen._sb
    sb.reset_backend_cache()
    sb.reset_breaker(persisted=True)
    monkeypatch.delenv("CODE_SUMMARY_BACKEND", raising=False)
    monkeypatch.setenv("KG_SUMMARY_BACKEND", sb.LOCAL_TIER)
    blocks = [("e1", "Name: a.f\nCode:\ndef f():\n    return 1"),
              ("e2", "Name: a.g\nCode:\ndef g():\n    return 2")]
    small = sb.build_batch_prompt(gen.BATCH_INSTRUCTIONS, blocks)
    assert sb.fits_local_window(small)
    with fake_llama_server(_chat_models()) as fake:
        monkeypatch.setattr(sb, "OLLAMA_URL", fake.url)
        monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", "qwen3.5:9b", raising=False)
        out = gen.call_batch(small)
        assert isinstance(json.loads(out), dict)
        (body,) = fake.bodies("/v1/chat/completions")
        assert body["response_format"] == {"type": "json_object"}

        big = sb.build_batch_prompt(gen.BATCH_INSTRUCTIONS, [("e1", "x" * gen.BATCH_CHAR_BUDGET)])
        assert not sb.fits_local_window(big)
        with pytest.raises(RuntimeError, match="excluded"):
            gen.call_batch(big)
        assert len(fake.bodies("/v1/chat/completions")) == 1, "an oversize envelope reached the server"
    sb.reset_backend_cache()


# ── availability: /v1/models presence, the VRAM floor, /models residency ────


def _available(sb, monkeypatch, fake, *, model="qwen3.5:9b", walk=False,
               vram: "int | None" = 20000, resident=False):
    from vco_lib.local_model_server.registry import served_name
    monkeypatch.setattr(sb, "OLLAMA_URL", fake.url)
    monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", model, raising=False)
    monkeypatch.setattr(sb, "_codegraph_walk_active", lambda: walk)
    monkeypatch.setattr(sb, "_free_vram_mb", lambda: vram)
    monkeypatch.delenv("KG_SUMMARY_MIN_FREE_VRAM_MB", raising=False)
    monkeypatch.delenv("VCT_LOCAL_SUMMARY_MODEL", raising=False)
    # Presence (a readable file) is independent of residency; the VRAM floor
    # applies only when the model is NOT already loaded.
    fake.models[served_name(model)].status = "loaded" if resident else "unloaded"


def test_local_model_available_reads_the_v1_models_listing(monkeypatch):
    sb = _load_sb()
    with fake_llama_server(_chat_models()) as fake:
        _available(sb, monkeypatch, fake)
        assert sb.local_model_available() is True
        assert "/v1/models" in fake.paths("GET")
        assert not any(p.startswith("/api/") for p in fake.paths())


def test_ollama_available_is_the_kept_alias():
    sb = _load_sb()
    assert sb.ollama_available is sb.local_model_available


def test_a_missing_model_says_does_not_hold(monkeypatch):
    sb = _load_sb()
    lines: list[str] = []
    sb.set_logger(lines.append)
    with fake_llama_server(_chat_models()) as fake:
        # The router lists the model without a readable file → not present.
        fake.models["qwen3.5-9b"].readable = False
        _available(sb, monkeypatch, fake, vram=100)
        assert sb.local_model_available() is False
        assert any("does not hold" in ln for ln in lines), lines
        assert not any("deferred" in ln for ln in lines), lines


def test_low_vram_defers_and_the_floor_is_an_env_knob(monkeypatch):
    sb = _load_sb()
    with fake_llama_server(_chat_models()) as fake:
        _available(sb, monkeypatch, fake, vram=100)
        assert sb.local_model_available() is False
        monkeypatch.setenv("KG_SUMMARY_MIN_FREE_VRAM_MB", "50")
        assert sb.local_model_available() is True


def test_a_resident_model_skips_the_vram_floor(monkeypatch):
    sb = _load_sb()
    with fake_llama_server(_chat_models()) as fake:
        _available(sb, monkeypatch, fake, vram=100, resident=True)
        # /models shows the served name loaded → resident → no new allocation.
        assert sb._ollama_model_resident("qwen3.5:9b") is True
        assert sb.local_model_available() is True


def test_an_active_walk_defers(monkeypatch):
    sb = _load_sb()
    lines: list[str] = []
    sb.set_logger(lines.append)
    with fake_llama_server(_chat_models()) as fake:
        _available(sb, monkeypatch, fake, walk=True, vram=None)
        assert sb.local_model_available() is False
        assert any("deferred" in ln and "walk" in ln for ln in lines), lines


def test_a_404_listing_reports_local_client_unsupported(monkeypatch):
    sb = _load_sb()
    lines: list[str] = []
    sb.set_logger(lines.append)
    with fake_llama_server(_chat_models()) as fake:
        fake.fail_next = [(404, {"error": {"code": 404, "message": "File Not Found",
                                           "type": "not_found_error"}})]
        _available(sb, monkeypatch, fake)
        assert sb.local_model_available() is False
        assert any("runs llama.cpp since v0.2.111" in ln for ln in lines), lines


# ── the kept generate-body name delegates to the chat home ──────────────────


def test_generate_request_body_delegates_to_the_chat_home():
    from vco_lib import ollama_generate as og

    body = og.generate_request_body("qwen3.5:9b", prompt="p", system="s",
                                    options={"num_predict": 1024}, think=False, stream=False)
    assert body == chat.chat_request_body("qwen3.5:9b", prompt="p", system="s",
                                          options={"num_predict": 1024}, think=False, stream=False)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert "keep_alive" not in body and "options" not in body


def test_the_window_override_is_retired(monkeypatch, capsys):
    from vco_lib import ollama_generate as og

    monkeypatch.setattr(og, "_warned", set())
    monkeypatch.setenv(og.GENERATE_NUM_CTX_ENV, "16384")
    assert og.generate_num_ctx() == og.GENERATE_NUM_CTX_DEFAULT == 8192
    assert "retired" in capsys.readouterr().err
    # The retired knob changes no body.
    assert "num_ctx" not in og.generate_request_body("qwen3.5:9b", prompt="p")


def test_no_request_body_carries_keep_alive_any_more():
    from vco_lib import local_models_embed_body as body_mod
    from vco_lib import ollama_generate as og

    assert "keep_alive" not in og.generate_request_body("qwen3.5:9b", prompt="p")
    assert "keep_alive" not in body_mod.embed_request_body("qwen3-embedding:0.6b", input="x")
    assert "keep_alive" not in json.loads(body_mod.container_body_template("qwen3-embedding:0.6b"))
    # The dead legacy helpers went with the Ollama generate body.
    assert not hasattr(body_mod, "_with_keep_alive")
    assert not hasattr(body_mod, "_keep_alive")
