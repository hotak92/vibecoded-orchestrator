# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A fake upstream llama.cpp ``llama-server`` (router mode) — the ONE test home
for its wire shape (v0.2.111 local-model-server migration).

A real HTTP server on 127.0.0.1 (a free port, a daemon thread) that speaks the
shape verified against build b13119 in the P0 spike:

* ``POST /v1/embeddings`` ``{"model", "input": str | [str]}`` →
  ``{"object": "list", "data": [{"object": "embedding", "embedding": [...],
  "index": n}], "model", "usage": {"prompt_tokens", "total_tokens"}}``.
  An input whose token count exceeds the model's window is refused with
  ``400 {"error": {"code": 400, "message": "the request exceeds the available
  context size, try increasing it", "type": "exceed_context_size_error"}}``.
* ``POST /v1/chat/completions`` ``{"model", "messages": [...], ...}`` →
  ``{"choices": [{"index": 0, "message": {"role": "assistant", "content": ...},
  "finish_reason": "stop"}], "model", "usage": {...}}`` (P4). Knobs:
  ``chat_reply`` (the content text), ``reasoning_only`` (content empty,
  ``reasoning_content`` non-empty — the thinking-mode leak the client must
  raise on), and a ``response_format {"type": "json_object"}`` request gets a
  JSON object as its content. A prompt over the model's window is refused with
  the same overflow body as embeddings.
* ``GET /health`` → ``200 {"status": "ok"}``.
* ``GET /models`` and ``GET /v1/models`` → ``{"data": [{"id", "object":
  "model", "owned_by": "llamacpp", "status": {"value": "loaded"|...},
  "context_length": n}]}`` — ``context_length`` only for a model whose file
  the router could read (``FakeModel.readable``), as b13119 reports it.
* ``GET /slots?model=<name>`` → ``[{"id": 0, "id_task": n, "is_processing":
  b}]`` for a LOADED model (``id_task`` counts the embed requests it served);
  any other status answers the way the router does — by trying to load it,
  which this fake refuses with 500 so a test sees the forbidden call.
* ``POST /models/unload`` ``{"model"}`` → ``{"success": true}`` and the model
  becomes ``unloaded``; a model that is not running → ``400 model is not
  running`` (both verified on b13119, 2026-12-11).
* A model the router cannot start — its file missing (``readable=False``) or
  refused by the build (``loads=False``) — answers ``POST /v1/embeddings``
  with ``500 {"error": {"message": "model name=NAME failed to load", "type":
  "server_error"}}`` and is listed ``status: {"value": "unloaded", "failed":
  true, "exit_code": 1}`` afterwards, exactly as b13119 does.
* Anything else (``/api/embed``, ``/api/embeddings``, ``/api/tags``) → 404, and
  RECORDED — so a test can assert no Ollama-wire call was made.

Knobs (set on the instance between requests): ``fail_next`` (a list of
``(status, body)`` answers served before the normal path), ``poison``
(``"zero"`` | ``"nan"`` — the next vectors come back unusable with HTTP 200),
``shuffle`` (return ``data`` in reverse order so order must come from
``index``). Tokens are counted as whitespace-separated words + 1 (a stand-in
for BOS); vectors are deterministic per (model, text) and L2-normalised.

Later phases (chat, unload, health) extend THIS fake rather than adding a
second one.

**Standalone (v0.2.111 PN-5)** — the hub's native-server supervisor tests run
it as the ``llama-server`` process itself: ``python fake_llama_server.py
--host H --port N [any other router flags, ignored]`` serves
:data:`DEFAULT_MODELS` in the foreground. Only there, ``GET /test/exit``
answers and then ends the process (exit code 3) — the crash a supervisor must
see — and ``FAKE_LLAMA_ENV_PROBE`` (an env var naming a file) makes it write
that file at start-up, so a test can prove the launch env reached it. Stdlib
only: it runs on any ``python3``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import socket
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator, Optional


@dataclass
class FakeModel:
    served_as: str
    dim: int
    window: int
    status: str = "loaded"
    readable: bool = True
    #: False: the file is there but this build cannot load it (arctic's
    #: Ollama blob on b13119).
    loads: bool = True
    tasks: int = 0
    failed: bool = False


#: Defaults mirror the registry's served names, dims and windows.
DEFAULT_MODELS: tuple[FakeModel, ...] = (
    FakeModel("qwen3-embedding-0.6b", 1024, 10240),
    FakeModel("jina-embeddings-v2-base-code", 768, 2048),
    FakeModel("snowflake-arctic-embed2", 1024, 4096),
)

#: The registry's chat rows (served names + served windows); dim is unused on
#: the chat path. Pass these (or a subset) to ``fake_llama_server`` for P4 tests.
CHAT_MODELS: tuple[FakeModel, ...] = (
    FakeModel("qwen3.5-9b", 0, 8192),
    FakeModel("qwen3.5-4b", 0, 8192),
    FakeModel("qwen3.5-0.8b", 0, 8192),
    FakeModel("gemma4-e4b", 0, 8192),
)

OVERFLOW_BODY = {
    "error": {
        "code": 400,
        "message": "the request exceeds the available context size, try increasing it",
        "type": "exceed_context_size_error",
    }
}


def count_tokens(text: str) -> int:
    return len(text.split()) + 1


def fake_vector(model: str, text: str, dim: int) -> list[float]:
    seed = hashlib.sha256(f"{model}\0{text}".encode()).digest()
    raw = [((seed[i % len(seed)] + i) % 251) / 251.0 + 0.01 for i in range(dim)]
    norm = math.sqrt(sum(v * v for v in raw))
    return [v / norm for v in raw]


@dataclass
class FakeLlamaServer:
    models: dict[str, FakeModel]
    url: str = ""
    requests: list[tuple[str, str, Any]] = field(default_factory=list)
    fail_next: list[tuple[int, Any]] = field(default_factory=list)
    poison: Optional[str] = None
    shuffle: bool = False
    #: Chat knobs (P4): the content text a normal reply carries, and the
    #: thinking-mode leak (content empty, reasoning_content non-empty).
    chat_reply: Optional[str] = None
    reasoning_only: bool = False
    #: Standalone mode only: ``GET /test/exit`` ends the PROCESS (a crash).
    exit_route: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ---- inspection --------------------------------------------------
    def paths(self, method: Optional[str] = None) -> list[str]:
        return [p for m, p, _ in self.requests if method is None or m == method]

    def bodies(self, path: str) -> list[Any]:
        return [b for _, p, b in self.requests if p == path]

    def ollama_wire_calls(self) -> list[str]:
        return [p for p in self.paths() if p.startswith("/api/")]

    # ---- answers -----------------------------------------------------
    def answer(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        with self._lock:
            self.requests.append((method, path, body))
            if self.fail_next:
                return self.fail_next.pop(0)
        route, _, query = path.partition("?")
        if method == "GET" and route == "/health":
            return 200, {"status": "ok"}
        if method == "GET" and route in ("/models", "/v1/models"):
            return 200, {"object": "list", "data": [self._listing(m) for m in self.models.values()]}
        if method == "GET" and route == "/slots":
            return self._slots(query)
        if method == "POST" and route == "/models/unload":
            model = self.models.get(str((body or {}).get("model")))
            if model is None:
                return 400, {"error": {"code": 400, "message": "model not found",
                                       "type": "invalid_request_error"}}
            if model.status not in ("loaded", "loading"):
                return 400, {"error": {"code": 400, "message": "model is not running",
                                       "type": "invalid_request_error"}}
            model.status = "unloaded"
            return 200, {"success": True}
        if method == "POST" and route == "/v1/embeddings":
            return self._embeddings(body)
        if method == "POST" and route == "/v1/chat/completions":
            return self._chat_completions(body)
        return 404, {"error": {"code": 404, "message": "File Not Found", "type": "not_found_error"}}

    @staticmethod
    def _listing(m: FakeModel) -> dict[str, Any]:
        status: dict[str, Any] = {"value": m.status}
        if m.failed:
            status.update(failed=True, exit_code=1)
        entry: dict[str, Any] = {"id": m.served_as, "object": "model", "owned_by": "llamacpp",
                                 "status": status}
        if m.readable:
            entry["context_length"] = m.window
        return entry

    def _slots(self, query: str) -> tuple[int, Any]:
        from urllib.parse import parse_qs

        name = (parse_qs(query).get("model") or [""])[0]
        model = self.models.get(name)
        if model is None:
            return 400, {"error": {"code": 400, "message": "model name is missing from the request",
                                   "type": "invalid_request_error"}}
        if model.status != "loaded":
            return 500, {"error": {"code": 500, "message": f"model name={name} failed to load",
                                   "type": "server_error"}}
        return 200, [{"id": 0, "id_task": model.tasks, "is_processing": False}]

    def _embeddings(self, body: Any) -> tuple[int, Any]:
        if not isinstance(body, dict):
            return 400, {"error": {"code": 400, "message": "invalid JSON", "type": "invalid_request_error"}}
        model = self.models.get(str(body.get("model")))
        if model is None:
            return 400, {"error": {"code": 400, "message": f"model '{body.get('model')}' not found",
                                   "type": "invalid_request_error"}}
        if not (model.readable and model.loads):
            model.status, model.failed = "unloaded", True
            return 500, {"error": {"code": 500, "message": f"model name={model.served_as} failed to load",
                                   "type": "server_error"}}
        model.status, model.failed = "loaded", False
        raw = body.get("input")
        inputs = [raw] if isinstance(raw, str) else raw
        if not isinstance(inputs, list) or not all(isinstance(t, str) for t in inputs):
            return 400, {"error": {"code": 400, "message": "\"input\" must be a string or a list of strings",
                                   "type": "invalid_request_error"}}
        model.tasks += 1
        tokens = [count_tokens(t) for t in inputs]
        if any(n > model.window for n in tokens):
            return 400, OVERFLOW_BODY
        data = []
        for index, text in enumerate(inputs):
            vector = fake_vector(model.served_as, text, model.dim)
            if self.poison == "zero":
                vector = [0.0] * model.dim
            elif self.poison == "nan":
                vector = [float("nan")] + vector[1:]
            data.append({"object": "embedding", "embedding": vector, "index": index})
        if self.shuffle:
            data.reverse()
        total = sum(tokens)
        return 200, {"object": "list", "data": data, "model": model.served_as,
                     "usage": {"prompt_tokens": total, "total_tokens": total}}

    def _chat_completions(self, body: Any) -> tuple[int, Any]:
        if not isinstance(body, dict):
            return 400, {"error": {"code": 400, "message": "invalid JSON", "type": "invalid_request_error"}}
        model = self.models.get(str(body.get("model")))
        if model is None:
            return 400, {"error": {"code": 400, "message": f"model '{body.get('model')}' not found",
                                   "type": "invalid_request_error"}}
        if not (model.readable and model.loads):
            model.status, model.failed = "unloaded", True
            return 500, {"error": {"code": 500, "message": f"model name={model.served_as} failed to load",
                                   "type": "server_error"}}
        model.status, model.failed = "loaded", False
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return 400, {"error": {"code": 400, "message": "\"messages\" must be a non-empty list",
                                   "type": "invalid_request_error"}}
        prompt_tokens = sum(count_tokens(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
        if prompt_tokens > model.window:
            return 400, OVERFLOW_BODY
        model.tasks += 1
        if self.reasoning_only:
            message: dict[str, Any] = {"role": "assistant", "content": "",
                                       "reasoning_content": "Thinking Process:\n1. Analyze the request…"}
        else:
            fmt = body.get("response_format")
            if isinstance(fmt, dict) and fmt.get("type") == "json_object":
                content = self.chat_reply if self.chat_reply is not None else json.dumps(
                    {"one_liner": "a deterministic fake summary", "summary": "ok"})
            else:
                content = self.chat_reply if self.chat_reply is not None else "a deterministic fake summary"
            message = {"role": "assistant", "content": content}
        return 200, {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                     "model": model.served_as,
                     "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": count_tokens(str(message.get("content", ""))),
                               "total_tokens": prompt_tokens}}


def _handler_for(fake: FakeLlamaServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — keep test output quiet
            return

        def _send(self, status: int, payload: Any) -> None:
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 — http.server API
            if fake.exit_route and self.path == "/test/exit":
                self._send(200, {"exiting": True})
                self.wfile.flush()
                os._exit(3)
            self._send(*fake.answer("GET", self.path, None))

        def do_POST(self) -> None:  # noqa: N802 — http.server API
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body: Any = json.loads(raw) if raw else None
            except ValueError:
                body = raw.decode(errors="replace")
            self._send(*fake.answer("POST", self.path, body))

    return Handler


@contextmanager
def fake_llama_server(models: tuple[FakeModel, ...] = DEFAULT_MODELS) -> Iterator[FakeLlamaServer]:
    """Run a :class:`FakeLlamaServer` for the duration of the ``with`` block."""
    fake = FakeLlamaServer(models={m.served_as: m for m in models})
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(fake))
    server.daemon_threads = True
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def refused_url() -> str:
    """A loopback URL nothing listens on (connection refused)."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


def main(argv: Optional[list[str]] = None) -> int:
    """Standalone mode (module docstring): serve until killed or told to exit."""
    import argparse

    parser = argparse.ArgumentParser(description="A fake llama-server router.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args, _router_flags = parser.parse_known_args(argv)
    probe = os.environ.get("FAKE_LLAMA_ENV_PROBE")
    if probe:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    fake = FakeLlamaServer(models={m.served_as: m for m in DEFAULT_MODELS}, exit_route=True)
    server = ThreadingHTTPServer((args.host, args.port), _handler_for(fake))
    server.daemon_threads = True
    fake.url = f"http://{args.host}:{args.port}"
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
