# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""V52-AB (v0.2.52) — citation monitor wires ``RLClient.rl_update_v3``.

Pins the ``/rl_update`` wire shape of ``RLClient.rl_update_v3`` and what the
one sender (``rl_client.learner_feed.send_citation``, called by the answer
monitor and, since v0.2.113, by the turn-end drain) forwards to it.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import claude_mcp_servers.weaviate_mcp.server as srv  # noqa: E402
from claude_mcp_servers.rl_client.schemas import RLUpdateResponse  # noqa: E402


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _example_ctx() -> dict:
    """A minimal but well-formed ctx as ``_rl_cache_and_rerank`` would build.

    Mirrors the shape documented at ``server.py::_rl_node_content_cache``:
    each node carries ``title``, ``n_emb``, etc.; the dict-level keys
    include ``nodes``, ``query_emb``, ``active_model``, ``task_type``.
    """
    return {
        "nodes": [
            {
                "title": "Node A",
                "node_type": "concept",
                "n_emb": [0.1] * 16,
                "linked_embs": [],
                "linked_type_names": [],
                "cos_qn": 0.7,
                "cos_ql": 0.0,
                "cos_nl": 0.0,
            },
            {
                "title": "Node B",
                "node_type": "tool",
                "n_emb": [0.2] * 16,
                "linked_embs": [],
                "linked_type_names": [],
                "cos_qn": 0.5,
                "cos_ql": 0.0,
                "cos_nl": 0.0,
            },
        ],
        "query_emb": [0.3] * 16,
        "active_model": "qwen3-embedding:0.6b",
        "embedding_source": "qwen3",
        "embedding_dim": 16,
        "task_type": "mcp_interactive",
    }


def _example_citation_result() -> dict:
    """A citation_result dict as ``_rl_compute_and_write_citations`` returns.

    Per the function body (server.py:3776-3779), the return shape is
    ``{"cosine_sims": {...}, "literal_cited": {...}, "cited": {...}}``.
    Only the first two are forwarded to rl_update_v3.
    """
    return {
        "cosine_sims": {"Node A": 0.82, "Node B": 0.31},
        "literal_cited": {"Node A": True, "Node B": False},
        "cited": {"Node A": True, "Node B": False},
    }


class RlUpdateV3CallShapeTest(unittest.TestCase):
    """Pin the rl_update_v3 invocation shape.

    Calls ``RLClient.rl_update_v3`` directly (bypassing the file-IO
    monitor) to verify the contract that pre-existed V52-AB. If anyone
    renames ``cosine_sims`` to ``cos_sims`` in the wire format or
    drops the ``literal_cited`` map, this test fires.
    """

    def test_rl_update_v3_short_circuits_when_disabled(self):
        """Disabled mode → returns ok=False, skipped='disabled' without POST.

        Confirms the V52-AB pre-existing soft-fail contract: even if the
        monitor calls ``rl_update_v3`` against a disabled-mode client
        (i.e. V52-AA env gap not yet closed), nothing breaks.
        """
        from claude_mcp_servers.rl_client import RLClient

        client = RLClient(text_dim=16, active_embedding="qwen3")
        # No env, no base_url → disabled mode
        self.assertFalse(client.enabled)

        resp = _run(
            client.rl_update_v3(
                task_id="t1",
                nodes_packed=[{"title": "A"}],
                query_emb=[0.1] * 16,
                cosine_sims={"A": 0.5},
                literal_cited={"A": True},
            )
        )
        self.assertFalse(resp.ok)
        self.assertEqual(resp.skipped, "disabled")

    def test_rl_update_v3_posts_when_enabled(self):
        """Enabled client → POST /rl_update with the V3 payload shape.

        Verifies the wire-format contract: payload keys, embedding
        source tag, per-task block structure. The fixed _post_json
        replacement captures the call shape.
        """
        from claude_mcp_servers.rl_client import RLClient

        captured: dict = {}

        async def fake_post_json(path, payload, timeout):
            captured["path"] = path
            captured["payload"] = payload
            return {"ok": True}

        client = RLClient(
            text_dim=16,
            active_embedding="qwen3",
            base_url="http://127.0.0.1:11442",  # forces enabled
        )
        self.assertTrue(client.enabled)
        # Replace the network call with a capture.
        client._post_json = fake_post_json  # type: ignore[assignment]

        ctx = _example_ctx()
        citation = _example_citation_result()
        resp = _run(
            client.rl_update_v3(
                task_id="t-shape",
                nodes_packed=ctx["nodes"],
                query_emb=ctx["query_emb"],
                cosine_sims=citation["cosine_sims"],
                literal_cited=citation["literal_cited"],
                task_type="mcp_interactive",
            )
        )
        self.assertTrue(resp.ok)
        # Path contract — server.py routes /rl_update for the update
        # endpoint (NOT /rl_update_v3; the V3 distinction is in the
        # payload shape, not the URL).
        self.assertEqual(captured["path"], "/rl_update")
        payload = captured["payload"]
        # V3 envelope shape: task_ids list, tasks dict keyed by task_id.
        self.assertEqual(payload["task_ids"], ["t-shape"])
        self.assertIn("t-shape", payload["tasks"])
        # Embedding-source guard (v0.2.40 F1 cross-source contamination
        # prevention) must be present.
        self.assertEqual(payload["embedding_source"], "qwen3")
        self.assertEqual(payload["active_embedding"], "qwen3")
        # Per-task block carries the trainable triple.
        task_block = payload["tasks"]["t-shape"]
        self.assertEqual(task_block["nodes_packed"], ctx["nodes"])
        self.assertEqual(task_block["query_emb"], ctx["query_emb"])
        self.assertEqual(task_block["cosine_sims"], citation["cosine_sims"])
        self.assertEqual(task_block["literal_cited"], citation["literal_cited"])
        self.assertEqual(task_block["literal_rule"], 2)
        # task_type forwarded at the top level (server-side logging tag).
        self.assertEqual(payload.get("task_type"), "mcp_interactive")


class SendCitationPreconditionsTest(unittest.TestCase):
    """``learner_feed.send_citation`` (the one sender since v0.2.113) forwards
    exactly the ctx and the citation, and nothing without them. The wiring of
    the monitor and the drain to it is driven end to end in
    ``tests/test_v02113_rl_learner_feed.py``."""

    def _send(self, ctx, citation):
        from claude_mcp_servers.rl_client.learner_feed import send_citation

        client = SimpleNamespace(
            enabled=True, project_id="p1",
            negotiate=AsyncMock(return_value=SimpleNamespace(status="compatible")),
            rl_update_v3=AsyncMock(return_value=RLUpdateResponse(ok=True)),
        )
        with tempfile.TemporaryDirectory() as root:
            _run(send_citation("t-gate", ctx, citation, client=client, project_root=root))
        return client.rl_update_v3

    def test_forwards_the_ctx_and_the_citation(self):
        ctx, citation = _example_ctx(), _example_citation_result()
        ctx["active_model"] = srv.EMBEDDING_MODEL
        ctx["nodes"][0]["shown_rank"] = 0
        sent = self._send(ctx, citation)
        self.assertEqual(sent.await_count, 1)
        kwargs = sent.await_args.kwargs
        self.assertEqual(kwargs["task_id"], "t-gate")
        self.assertEqual(kwargs["nodes_packed"], ctx["nodes"])
        self.assertEqual(kwargs["query_emb"], ctx["query_emb"])
        self.assertEqual(kwargs["cosine_sims"], citation["cosine_sims"])
        self.assertEqual(kwargs["literal_cited"], citation["literal_cited"])

    def test_nothing_without_ctx_citation_or_nodes(self):
        ctx, citation = _example_ctx(), _example_citation_result()
        for c, r in ((None, citation), (ctx, None), ({**ctx, "nodes": []}, citation)):
            self.assertEqual(self._send(c, r).await_count, 0)


if __name__ == "__main__":
    unittest.main()
