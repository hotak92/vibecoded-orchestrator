# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.112 — Claude Opus 5.6 / Sonnet 5.6 through the model gateway.

These models check that every request's history is the one the model saw
when it wrote each thinking block (HTTP 400 "bound to a different
conversation"), and thinking cannot be switched off on them (omitting the
``thinking`` param means adaptive ON). Anthropic's guidance for gateways
(platform.claude.com ``build-with-claude/preserved-thinking/
change-tools-or-instructions``, "Libraries, proxies, and gateways", read
2026-12-22): pass ``anthropic-beta`` and ``thinking.block_binding`` through as
sent; never hide the 400; return empty thinking blocks and
``input_transformations`` to the caller untouched.

* the first-party tool-block repair is deterministic and idempotent on these
  ids (a repair that differs between two requests breaks the prefix check);
* the pass-through guarantees above, over HTTP against a stub upstream.

Stub upstreams only.
"""

from __future__ import annotations

import copy
import json
import unittest

from model_router import tool_ids as ti
from model_router.vendors import OAUTH_BETA
from tests.test_model_router_server import GatewayTestBase
from tests.test_v02101_gateway_parity_request import (
    ANTHROPIC_SIGNATURE,
    ZAI_SIGNATURE,
    _sse,
)

IDS_5_6 = ("claude-opus-5-6", "claude-sonnet-5-6")
BINDING_BETA = "thinking-binding-controls-2026-08-01"
TOOLS = [{"name": "Read", "description": "read", "input_schema": {"type": "object"}}]


def tool_loop(model: str, thinking: dict | None, signature: str) -> dict:
    """A tool loop whose last assistant turn starts with a thinking block
    signed by ``signature`` (a vendor one gets stripped by the repair)."""
    body: dict = {
        "model": model,
        "max_tokens": 64,
        "system": [{"type": "text", "text": "You are Claude Code."}],
        "tools": TOOLS,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "q"}]},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "t", "signature": signature},
                {"type": "tool_use", "id": "toolu_01", "name": "Read", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01", "content": "ok",
                 "cache_control": {"type": "ephemeral"}},
            ]},
        ],
    }
    if thinking is not None:
        body["thinking"] = thinking
    return body


THINKING_SHAPES = (
    None,                                       # omitted = adaptive ON on 5.6
    {"type": "adaptive"},
    {"type": "adaptive", "display": "summarized",
     "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
)


class RepairDeterminismTests(unittest.TestCase):
    """Item 3: on ids where thinking cannot be disabled the repair must at
    least be a pure function of its input — same input, same bytes — and
    stable when applied to its own output (the next request replays it)."""

    def test_same_input_same_bytes_and_idempotent(self) -> None:
        for model in IDS_5_6:
            for thinking in THINKING_SHAPES:
                for signature in (ZAI_SIGNATURE, ANTHROPIC_SIGNATURE):
                    with self.subTest(model=model, thinking=thinking, sig=signature[:6]):
                        payload = tool_loop(model, thinking, signature)
                        snapshot = copy.deepcopy(payload)
                        a, _ = ti.sanitise_for_anthropic(payload)
                        b, _ = ti.sanitise_for_anthropic(copy.deepcopy(payload))
                        self.assertEqual(payload, snapshot, "input untouched")
                        self.assertEqual(json.dumps(a), json.dumps(b))
                        again, stats = ti.sanitise_for_anthropic(copy.deepcopy(a))
                        self.assertEqual(json.dumps(again), json.dumps(a))
                        self.assertFalse(stats.changed)

    def test_the_thinking_param_is_never_rewritten_on_5_6(self) -> None:
        """``thinking_enabled`` fires on ``type: enabled`` only, which these
        models refuse; an adaptive / omitted ``thinking`` passes through as
        sent, ``block_binding`` included. Only the vendor block goes."""
        for model in IDS_5_6:
            for thinking in THINKING_SHAPES:
                with self.subTest(model=model, thinking=thinking):
                    out, stats = ti.sanitise_for_anthropic(
                        tool_loop(model, thinking, ZAI_SIGNATURE))
                    self.assertEqual(stats.thinking_blocks_stripped, 1)
                    self.assertFalse(stats.thinking_param_dropped)
                    self.assertEqual(out.get("thinking"), thinking)
                    self.assertEqual([b["type"] for b in out["messages"][1]["content"]],
                                     ["tool_use"])

    def test_other_models_keep_todays_drop(self) -> None:
        out, stats = ti.sanitise_for_anthropic(tool_loop(
            "claude-opus-5-5", {"type": "enabled", "budget_tokens": 4000}, ZAI_SIGNATURE))
        self.assertTrue(stats.thinking_param_dropped)
        self.assertNotIn("thinking", out)


class PassThroughTests(GatewayTestBase):
    """Item 4: what the docs require of a gateway, on the first-party route."""

    def _request(self, model: str) -> dict:
        return tool_loop(model, {
            "type": "adaptive",
            "block_binding": {"prefix_mismatch_behavior": "error"},
        }, ANTHROPIC_SIGNATURE)

    async def _post(self, body: dict, beta: str | None = None):
        headers = dict(self.auth())
        if beta is not None:
            headers["anthropic-beta"] = beta
        resp = await self.client.post("/v1/messages", json=body, headers=headers)
        raw = await resp.read()
        return resp.status, raw

    async def test_block_binding_and_the_clients_betas_reach_the_upstream(self) -> None:
        for model in IDS_5_6:
            with self.subTest(model=model):
                sent = self._request(model)
                client_beta = f"{BINDING_BETA},interleaved-thinking-2025-05-14"
                status, _ = await self._post(sent, beta=client_beta)
                self.assertEqual(status, 200)
                up = self.anthropic_up.message_requests[-1]
                got = json.loads(up["body"])
                self.assertEqual(got["thinking"], sent["thinking"])
                self.assertEqual(got["messages"], sent["messages"])
                self.assertEqual(got["system"], sent["system"])
                self.assertEqual(got["tools"], sent["tools"])
                betas = [b.strip() for b in up["headers"]["anthropic-beta"].split(",")]
                self.assertEqual(betas[:2], [BINDING_BETA, "interleaved-thinking-2025-05-14"],
                                 "the client's values, in the client's order")
                self.assertIn(OAUTH_BETA, betas, "the gateway's own beta is ADDED")

    async def test_empty_thinking_and_input_transformations_reach_the_client(self) -> None:
        answer = {
            "id": "msg_1", "type": "message", "role": "assistant",
            "model": "claude-opus-5-6",
            "content": [
                {"type": "thinking", "thinking": "", "signature": ANTHROPIC_SIGNATURE},
                {"type": "text", "text": "hi"},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 2},
            "input_transformations": [{
                "type": "thinking_dropped", "path": "messages.1.content.0",
                "reason": "organization_binding_mismatch",
            }],
        }
        self.anthropic_up.messages_body = answer
        status, raw = await self._post(self._request("claude-opus-5-6"), beta=BINDING_BETA)
        self.assertEqual(status, 200)
        got = json.loads(raw)
        self.assertEqual(got["content"], answer["content"])
        self.assertEqual(got["input_transformations"], answer["input_transformations"])

    async def test_streamed_empty_thinking_and_input_transformations_pass(self) -> None:
        start = {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant",
            "model": "claude-sonnet-5-6", "content": [],
            "usage": {"input_tokens": 3, "output_tokens": 1},
            "input_transformations": [{
                "type": "thinking_dropped", "path": "messages.1.content.0",
                "reason": "prefix_binding_mismatch",
            }],
        }}
        block = {"type": "content_block_start", "index": 0,
                 "content_block": {"type": "thinking", "thinking": "", "signature": ""}}
        sig = {"type": "content_block_delta", "index": 0,
               "delta": {"type": "signature_delta", "signature": ANTHROPIC_SIGNATURE}}
        self.anthropic_up.stream_chunks = [
            _sse("message_start", start),
            _sse("content_block_start", block),
            _sse("content_block_delta", sig),
            _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse("message_stop", {"type": "message_stop"}),
        ]
        body = self._request("claude-sonnet-5-6")
        body["stream"] = True
        status, raw = await self._post(body, beta=BINDING_BETA)
        self.assertEqual(status, 200)
        events = [json.loads(line[len(b"data: "):]) for line in raw.splitlines()
                  if line.startswith(b"data: ")]
        self.assertEqual(events[0]["message"]["input_transformations"],
                         start["message"]["input_transformations"])
        self.assertEqual(events[1], block)
        self.assertEqual(events[2], sig)

    async def test_the_binding_400_reaches_the_client_verbatim(self) -> None:
        error = {"type": "error", "error": {
            "type": "invalid_request_error",
            "message": ("messages.1.content.0: Invalid `signature` in `thinking` block. "
                        "The block is bound to a different conversation."),
        }}
        self.anthropic_up.messages_status = 400
        self.anthropic_up.messages_body = error
        status, raw = await self._post(self._request("claude-opus-5-6"))
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), error)
