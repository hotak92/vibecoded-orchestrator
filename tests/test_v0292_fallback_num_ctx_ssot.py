# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.92 (m-R5-4 / m-R5-5) — the inline fallback embed legs keep the window.

History: two shipped scripts carried inline (legacy) Ollama embed legs that
ran when ``EmbeddingService`` was unavailable, hardcoding their ``num_ctx``
and sending no ``truncate`` — a silent-tail-loss hazard on the very script
that re-embeds a whole corpus when the user switches models. v0.2.92 routed
them through the SSOT window resolver.

v0.2.111 (llama.cpp P1): the window is no longer a request option — the local
model server serves each model with the registry's window and REFUSES an
over-long input. The migrate script's fallback legs therefore go through the
canonical adapter (``OllamaAdapter`` → ``/v1/embeddings``) and keep no wire
copy of their own. These tests drive the real legs against the fake
llama-server (``tests/common/fake_llama_server.py``): the request reaches
``/v1/embeddings`` with the registry's served name, never an Ollama endpoint,
and an over-window input is refused rather than embedded short.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "claude_mcp_servers") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "claude_mcp_servers"))

from tests.common.fake_llama_server import FakeModel, fake_llama_server  # noqa: E402


def _load_module(name: str, path: Path):
    """Import a script as a module without running its __main__ guard.

    Same pattern as tests/test_consumer_migrate_v0_2_18.py's helper —
    duplicated (not imported cross-file) per that file's rationale.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class MigrateScriptFallbackLegTests(unittest.TestCase):
    """m-R5-4 — migrate_to_new_embeddings.py fallback legs."""

    def setUp(self):
        self.mod = _load_module(
            f"_test_migrate_numctx_{id(self)}",
            REPO_ROOT / "claude_mcp_servers" / "scripts"
            / "migrate_to_new_embeddings.py",
        )
        # Arbitrary fake URLs exercise the wire, not NETX's origin policy.
        from vco_lib.local_model_server import api_key, llamacpp

        patcher = mock.patch.object(
            llamacpp, "auth_headers_for", lambda _url: api_key.auth_headers(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _embed_through_fallback(self, model: str, text: str, fake) -> "list[float] | None":
        env = {"EMBEDDING_MODEL": model}
        with mock.patch.object(self.mod, "HAS_EMBEDDING_SERVICE", False), \
                mock.patch.object(self.mod, "OLLAMA_URL", fake.url), \
                mock.patch.dict(os.environ, env, clear=False):
            return self.mod.get_text_embedding(text)

    def test_text_fallback_posts_v1_embeddings_with_the_served_name(self):
        with fake_llama_server() as fake:
            vec = self._embed_through_fallback("qwen3-embedding:0.6b", "some text", fake)
            self.assertEqual(len(vec or []), 1024)
            self.assertEqual(fake.paths("POST"), ["/v1/embeddings"])
            self.assertEqual(fake.bodies("/v1/embeddings")[0]["model"], "qwen3-embedding-0.6b")
            self.assertEqual(fake.ollama_wire_calls(), [])

    def test_text_fallback_tracks_the_model(self):
        """A different model (arctic) reaches the server under ITS served name
        — the model is resolved per call, never a hardcoded one."""
        with fake_llama_server() as fake:
            vec = self._embed_through_fallback("snowflake-arctic-embed2:latest", "x", fake)
            self.assertEqual(len(vec or []), 1024)
            self.assertEqual(fake.bodies("/v1/embeddings")[0]["model"], "snowflake-arctic-embed2")

    def test_an_over_window_input_is_refused_not_embedded_short(self):
        small = (FakeModel("qwen3-embedding-0.6b", 1024, 8),)
        with fake_llama_server(small) as fake:
            vec = self._embed_through_fallback("qwen3-embedding:0.6b", "w " * 50, fake)
        self.assertIsNone(vec)

    def test_no_wire_copy_is_left_in_the_script(self):
        self.assertFalse(hasattr(self.mod, "_fallback_embed_request_body"))
        self.assertFalse(hasattr(self.mod, "_fallback_num_ctx"))

    def test_main_probe_leg_goes_through_the_adapter(self):
        """The pre-migration reachability probe in ``main()`` (the second
        fallback leg) uses the same adapter — exercised THROUGH ``main()`` so
        the wiring is proven, not just present."""
        env = {"EMBEDDING_MODEL": "snowflake-arctic-embed2:latest"}

        class _FakeCollections:
            def list_all(self):
                return []

        class _FakeClient:
            collections = _FakeCollections()

            def close(self):
                pass

        class _Health:
            status_code = 200

            def json(self):
                return {"status": "ok"}

        with fake_llama_server() as fake:
            with mock.patch.object(self.mod, "HAS_EMBEDDING_SERVICE", False), \
                    mock.patch.object(self.mod, "OLLAMA_URL", fake.url), \
                    mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(self.mod, "get_client", return_value=_FakeClient()), \
                    mock.patch.object(self.mod.requests, "get", return_value=_Health()), \
                    mock.patch.object(sys, "argv", ["migrate_to_new_embeddings.py", "--all"]):
                self.mod.main()
            self.assertEqual(fake.paths("POST"), ["/v1/embeddings"])
            self.assertEqual(fake.bodies("/v1/embeddings")[0]["model"], "snowflake-arctic-embed2")


class SearchKnowledgeNoLegacyLegTests(unittest.TestCase):
    """v0.2.102 W6-B2 (owner ruling 2026-10-10): the search_knowledge.py
    legacy direct-Ollama query leg (m-R5-5's subject) is REMOVED — it embedded
    with ``EMBEDDING_MODEL`` against the legacy ``ollama_embed`` slot, another
    model's space. No service → the loud error, no HTTP call."""

    def setUp(self):
        self.mod = _load_module(
            f"_test_searchkg_numctx_{id(self)}",
            REPO_ROOT / "templates" / "scripts" / "search_knowledge.py",
        )

    def test_no_service_is_loud_and_posts_nothing(self):
        import requests

        with mock.patch.object(
            self.mod, "_get_or_create_embedding_service", return_value=None,
        ), mock.patch.object(requests, "post") as post:
            with self.assertRaises(Exception) as ctx:
                self.mod.get_embedding("some query")
            with self.assertRaises(Exception):
                self.mod._get_target_vector_slot()
        self.assertIn("never queried with a different embedding model", str(ctx.exception))
        post.assert_not_called()
        self.assertFalse(hasattr(self.mod, "_fallback_embed_request_body"))


if __name__ == "__main__":
    unittest.main()
