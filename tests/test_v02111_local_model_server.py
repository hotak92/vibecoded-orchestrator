# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P1 — the local model server layer and the embedding-path rewire.

The embedding path speaks upstream llama.cpp ``llama-server`` (``/v1/embeddings``)
through ``vco_lib.local_model_server``; model ids, slots and windows are
unchanged, so stored vectors keep their keys. Every wire test runs against
the ONE fake server (``tests/common/fake_llama_server.py``) over real HTTP.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
import requests

from tests.common.fake_llama_server import (
    DEFAULT_MODELS,
    FakeModel,
    fake_llama_server,
    refused_url,
)
from vco_lib.local_model_server import registry
from vco_lib.local_model_server.provider import (
    InvalidEmbeddingError,
    LocalModelHTTPError,
    LocalModelUnreachable,
)

QWEN = "qwen3-embedding:0.6b"
JINA = "unclemusclez/jina-embeddings-v2-base-code:latest"
ARCTIC = "snowflake-arctic-embed2:latest"


def _spec(model_id: str) -> registry.ModelSpec:
    spec = registry.lookup(model_id)
    assert spec is not None, model_id
    return spec


def _adapter(url: str, timeout: float = 10.0):
    from vco_lib.embedding_providers.ollama import OllamaAdapter

    return OllamaAdapter(url, requests.Session(), timeout=timeout)


def _service(url: str, text_model: str = QWEN):
    from vco_lib.embedding_service import EmbeddingService

    return EmbeddingService(
        project_root=None,
        ollama_url=url,
        code_embed_url=refused_url(),
        text_model_id=text_model,
        code_model_id=JINA,
        openai_api_key="",
        embed_request_timeout=10.0,
    )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_registry_ids_are_the_ollama_era_ids_byte_for_byte():
    ids = {spec.id for spec in registry.load_registry()}
    assert {QWEN, JINA, ARCTIC, "qwen3.5:9b", "qwen3.5:4b", "gemma4:e4b", "qwen3.5:0.8b"} <= ids


def test_registry_lookup_by_id_and_alias_and_unknown():
    assert _spec(QWEN).served_as == "qwen3-embedding-0.6b"
    assert _spec("qwen3-embedding").id == QWEN
    assert _spec("jina-embeddings-v2-base-code").id == JINA
    assert registry.lookup("mxbai-embed-large") is None
    # No substring guessing onto a registered row.
    assert registry.lookup("qwen3-embedding:8b") is None


def test_served_name_round_trip_and_passthrough():
    for spec in registry.load_registry():
        assert registry.served_name(spec.id) == spec.served_as
        assert registry.model_id_for_served_name(spec.served_as) == spec.id
    assert registry.served_name("nomic-embed-text") == "nomic-embed-text"
    assert registry.model_id_for_served_name("someone-else") == "someone-else"


def test_embedding_sha256_are_the_ollama_blob_digests():
    assert _spec(QWEN).sha256.startswith("06507c7b4268")
    assert _spec(JINA).sha256.startswith("33a8a1b6a1cb")
    assert _spec(ARCTIC).sha256.startswith("8c625c9569c3")


def test_embedding_windows_match_the_client_side_bound():
    """Server window (preset ``c``) == client bound (chunking table)."""
    from claude_mcp_servers.weaviate_mcp.chunking import MODEL_TOKEN_LIMITS

    for spec in registry.embedding_models():
        for name in (spec.id, *spec.aliases):
            if name in MODEL_TOKEN_LIMITS:
                assert MODEL_TOKEN_LIMITS[name] == spec.context, name
        assert MODEL_TOKEN_LIMITS[spec.id] == spec.context
        assert spec.ubatch is not None and spec.ubatch >= spec.context
    assert registry.context_window(QWEN) == 10240
    assert registry.context_window(JINA) == 2048


def test_chat_windows_match_the_generate_default():
    from vco_lib.ollama_generate import GENERATE_NUM_CTX_DEFAULT

    assert GENERATE_NUM_CTX_DEFAULT == 8192
    for spec in registry.chat_models():
        assert spec.context == GENERATE_NUM_CTX_DEFAULT, spec.id
        assert spec.reasoning == "off", spec.id


def test_embedding_dims_and_slots_match_the_slot_maps():
    from vco_lib.embedding_providers.ollama import KNOWN_OLLAMA_DIMS
    from vco_lib.embedding_service import _resolve_code_slot, _resolve_text_slot

    for spec in registry.embedding_models():
        assert KNOWN_OLLAMA_DIMS[spec.id] == spec.dim
        resolver = _resolve_code_slot if spec.tier.startswith("code") else _resolve_text_slot
        assert resolver(spec.id) == (spec.slot, spec.dim), spec.id


def test_registry_refuses_a_malformed_table():
    good = {"schema": 1, "model": [{
        "id": "a", "role": "chat", "served_as": "a", "file": "a.gguf", "sha256": "0" * 64,
        "size_bytes": 1, "source": "hf:x/a.gguf", "context": 8192, "tier": "t",
    }]}
    assert registry.parse_registry(good)[0].id == "a"
    dup = {"schema": 1, "model": good["model"] * 2}
    with pytest.raises(RuntimeError, match="claimed by"):
        registry.parse_registry(dup)
    bad_sha = {"schema": 1, "model": [dict(good["model"][0], sha256="xyz")]}
    with pytest.raises(RuntimeError, match="sha256"):
        registry.parse_registry(bad_sha)
    embed_no_dim = {"schema": 1, "model": [dict(good["model"][0], role="embed", pooling="last", ubatch=8192)]}
    with pytest.raises(RuntimeError, match="dim"):
        registry.parse_registry(embed_no_dim)
    small_ubatch = {"schema": 1, "model": [dict(
        good["model"][0], role="embed", pooling="last", ubatch=512, dim=8, slot="s", embd_normalize=2)]}
    with pytest.raises(RuntimeError, match="ubatch"):
        registry.parse_registry(small_ubatch)


def test_the_registry_ships_in_the_wheel():
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert '"vco_lib/**/*.toml"' in pyproject
    assert registry.REGISTRY_PATH.is_file()


# ---------------------------------------------------------------------------
# Embed path against the fake llama-server
# ---------------------------------------------------------------------------


def test_embed_and_batch_return_the_same_dims_over_v1_embeddings():
    with fake_llama_server() as fake:
        adapter = _adapter(fake.url)
        qwen = adapter.embed(QWEN, "hello world")
        jina = adapter.embed(JINA, "def f(): pass")
        batch = adapter.embed_batch(QWEN, ["a", "b c", "d e f"])
        assert len(qwen) == 1024 and len(jina) == 768
        assert [len(v) for v in batch] == [1024, 1024, 1024]
        assert batch[0] != batch[1]
        assert fake.paths("POST") == ["/v1/embeddings"] * 3
        assert [b["model"] for b in fake.bodies("/v1/embeddings")] == [
            "qwen3-embedding-0.6b", "jina-embeddings-v2-base-code", "qwen3-embedding-0.6b",
        ]
        assert fake.ollama_wire_calls() == []


def test_batch_order_comes_from_index_not_position():
    with fake_llama_server() as fake:
        adapter = _adapter(fake.url)
        ordered = adapter.embed_batch(QWEN, ["one", "two", "three"])
        fake.shuffle = True
        shuffled = adapter.embed_batch(QWEN, ["one", "two", "three"])
        assert shuffled == ordered
        singles = [adapter.embed(QWEN, t) for t in ("one", "two", "three")]
        assert singles == ordered


def test_batch_empty_makes_no_request():
    with fake_llama_server() as fake:
        assert _adapter(fake.url).embed_batch(QWEN, []) == []
        assert fake.requests == []


def test_model_identity_and_slots_are_unchanged_through_the_service():
    with fake_llama_server() as fake:
        svc = _service(fake.url)
        try:
            assert svc.text_model_id == QWEN
            assert svc.text_vector_slot == "qwen3_embed"
            vec = svc.embed_text("a stored chunk")
            assert len(vec) == 1024
            query = svc.embed_text_query("how does it work")
            assert len(query) == 1024
        finally:
            svc.close()
        assert fake.ollama_wire_calls() == []
        assert set(fake.paths("POST")) == {"/v1/embeddings"}


def test_over_window_is_refused_structurally_and_the_query_shrinks():
    from vco_lib.embedding_service import _is_context_overflow_error

    small = (FakeModel("qwen3-embedding-0.6b", 1024, 300),)
    with fake_llama_server(small) as fake:
        with pytest.raises(LocalModelHTTPError) as caught:
            _adapter(fake.url).embed(QWEN, "word " * 400)
        assert caught.value.status_code == 400
        assert caught.value.context_overflow is True
        assert _is_context_overflow_error(caught.value)
        # The query ladder shrinks on the structured refusal until accepted.
        svc = _service(fake.url)
        try:
            vec = svc.embed_text_query("word " * 400)
        finally:
            svc.close()
        assert len(vec) == 1024


def test_client_side_bound_keeps_a_stored_chunk_inside_the_window():
    """The service bounds a stored text by the model's window BEFORE sending,
    and splits on a refusal — the fake never sees an accepted over-window body."""
    small = (FakeModel("qwen3-embedding-0.6b", 1024, 60),)
    with fake_llama_server(small) as fake:
        svc = _service(fake.url)
        try:
            vecs = svc.embed_text_batch(["tok " * 500, "short text"])
        finally:
            svc.close()
        assert len(vecs) == 2 and len(vecs[1]) == 1024
        for body in fake.bodies("/v1/embeddings"):
            items = [body["input"]] if isinstance(body["input"], str) else body["input"]
            assert all(isinstance(t, str) for t in items)


@pytest.mark.parametrize("poison", ["zero", "nan"])
def test_poisoned_vectors_are_rejected_on_query_and_on_write(poison):
    from vco_lib.embedding_providers.ollama import OllamaInvalidEmbeddingError

    with fake_llama_server() as fake:
        fake.poison = poison
        adapter = _adapter(fake.url)
        with pytest.raises(InvalidEmbeddingError) as query_err:
            adapter.embed(QWEN, "query text")
        with pytest.raises(InvalidEmbeddingError) as write_err:
            adapter.embed_batch(QWEN, ["chunk one", "chunk two"])
        reason = "all-zero" if poison == "zero" else "non-finite"
        assert reason in str(query_err.value) and reason in str(write_err.value)
        # The pre-existing class name catches it (health classifier contract).
        assert isinstance(query_err.value, OllamaInvalidEmbeddingError)


def test_status_is_carried_structurally_busy_crash_refused():
    from vco_lib.embedding_providers.ollama import OllamaHTTPError
    from vco_lib.retry_after import is_503_error, is_connection_error

    with fake_llama_server() as fake:
        adapter = _adapter(fake.url)
        fake.fail_next = [
            (503, {"error": {"code": 503, "message": "Loading model", "type": "unavailable_error"}}),
            (500, {"error": {"code": 500, "message": "failed to load model", "type": "server_error"}}),
        ]
        with pytest.raises(LocalModelHTTPError) as busy:
            adapter.embed(QWEN, "x")
        with pytest.raises(LocalModelHTTPError) as crash:
            adapter.embed_batch(QWEN, ["x", "y"])
    assert busy.value.status_code == 503 and is_503_error(busy.value)
    assert busy.value.context_overflow is False
    assert crash.value.status_code == 500 and not is_503_error(crash.value)
    assert isinstance(busy.value, OllamaHTTPError)

    with pytest.raises(LocalModelUnreachable) as refused:
        _adapter(refused_url(), timeout=3.0).embed(QWEN, "x")
    assert refused.value.status_code is None
    assert refused.value.timed_out is False
    assert is_connection_error(refused.value)
    assert not isinstance(refused.value, LocalModelHTTPError)


def test_health_and_model_listing_use_the_router_endpoints():
    with fake_llama_server() as fake:
        adapter = _adapter(fake.url)
        assert adapter.is_reachable() is True
        names = [m["name"] for m in adapter.list_embedding_models()]
        assert set(names) == {QWEN, JINA, ARCTIC}
        assert fake.ollama_wire_calls() == []
    assert _adapter(refused_url()).is_reachable() is False


def test_truncation_accounting_reads_the_server_token_count():
    from vco_lib.embedding_providers.ollama_truncation import TruncationAwareOllamaAdapter

    with fake_llama_server() as fake:
        adapter = TruncationAwareOllamaAdapter(fake.url, requests.Session(), timeout=10.0)
        vec, truncated = adapter.embed_with_truncation(QWEN, "three small words")
        assert len(vec) == 1024 and truncated is False
        # A count that FILLS the window is ambiguous, never "truncated".
        vec, truncated = adapter.embed_with_truncation(QWEN, "a b c", num_ctx=4)
        assert truncated is None


def test_no_embed_caller_builds_an_ollama_wire_body():
    from vco_lib.ollama_embed_body import container_body_template, embed_request_body

    assert embed_request_body(QWEN, input="x") == {"model": "qwen3-embedding-0.6b", "input": "x"}
    assert embed_request_body(QWEN, prompt="x") == {"model": "qwen3-embedding-0.6b", "input": "x"}
    assert embed_request_body(JINA, input=["a", "b"]) == {
        "model": "jina-embeddings-v2-base-code", "input": ["a", "b"],
    }
    assert container_body_template(JINA) == (
        '{"model":"jina-embeddings-v2-base-code","vco_model":"' + JINA + '"}'
    )


def test_vectors_are_unit_length_like_embd_normalize_2():
    with fake_llama_server(DEFAULT_MODELS) as fake:
        vec = _adapter(fake.url).embed(QWEN, "norm")
    assert math.isclose(math.hypot(*vec), 1.0, rel_tol=1e-6)
