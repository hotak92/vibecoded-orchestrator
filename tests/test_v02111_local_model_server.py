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
from types import SimpleNamespace

import pytest

from vco_lib.local_model_server import api_key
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


@pytest.fixture(autouse=True)
def _wire_test_key(monkeypatch):
    """Wire tests use arbitrary fake URLs; NETX owns the origin-policy tests."""
    from vco_lib.local_model_server import llamacpp

    monkeypatch.setattr(llamacpp, "auth_headers_for", lambda _url: api_key.auth_headers())


def _spec(model_id: str) -> registry.ModelSpec:
    spec = registry.lookup(model_id)
    assert spec is not None, model_id
    return spec


def _adapter(url: str, timeout: float = 10.0):
    from vco_lib.embedding_providers.local_models import OllamaAdapter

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


def test_embedding_sha256_pin_each_verified_file():
    """qwen and jina reuse their Ollama blobs by digest, first. qwen's download
    is the SAME bytes (one digest); jina's is another file of the same model
    with its own digest. arctic is the downloaded 16-bit file the pinned
    llama.cpp build loads (its Ollama blob it does not), pinned by the digest
    P3 verified against the vectors Ollama produced."""
    assert [c.sha256[:12] for c in _spec(QWEN).sources] == ["06507c7b4268"] * 2
    assert _spec(JINA).sources[0].sha256.startswith("33a8a1b6a1cb")
    assert _spec(JINA).sources[1].sha256 != _spec(JINA).sources[0].sha256
    assert [c.sha256[:12] for c in _spec(ARCTIC).sources] == ["19227acecdae"]


#: The marker the jina download source carries until its real sha256 is
#: pinned (model_registry.toml says so beside it). No file hashes to it.
PLACEHOLDER_SHA256 = "0" * 64


def test_no_source_pins_the_placeholder_digest():
    """GUARD — RED BY DESIGN while the jina second-state source's sha256 is the
    all-zero placeholder: a placeholder pin refuses every download (verification
    fails), so a fresh machine without Ollama could not install jina. Replace
    it in ``model_registry.toml`` with the file's real digest."""
    placeholders = [f"{spec.id}: {c.location}" for spec in registry.load_registry()
                    for c in spec.sources if c.sha256 == PLACEHOLDER_SHA256]
    assert placeholders == [], f"sources still pinning the placeholder sha256: {placeholders}"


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
    from vco_lib.embedding_providers.local_models import KNOWN_OLLAMA_DIMS
    from vco_lib.embedding_service import _resolve_code_slot, _resolve_text_slot

    for spec in registry.embedding_models():
        assert KNOWN_OLLAMA_DIMS[spec.id] == spec.dim
        resolver = _resolve_code_slot if spec.tier.startswith("code") else _resolve_text_slot
        assert resolver(spec.id) == (spec.slot, spec.dim), spec.id


def test_registry_refuses_a_malformed_table():
    source = {"location": "hf:x/y/a.gguf", "sha256": "0" * 64, "size_bytes": 1}
    good = {"schema": 1, "model": [{
        "id": "a", "role": "chat", "served_as": "a", "file": "a.gguf",
        "sources": [source], "context": 8192, "tier": "t",
    }]}
    assert registry.parse_registry(good)[0].id == "a"
    dup = {"schema": 1, "model": good["model"] * 2}
    with pytest.raises(RuntimeError, match="claimed by"):
        registry.parse_registry(dup)
    bad_sha = {"schema": 1, "model": [dict(good["model"][0], sources=[dict(source, sha256="xyz")])]}
    with pytest.raises(RuntimeError, match="sha256"):
        registry.parse_registry(bad_sha)
    bad_size = {"schema": 1, "model": [dict(good["model"][0], sources=[dict(source, size_bytes=0)])]}
    with pytest.raises(RuntimeError, match="size_bytes"):
        registry.parse_registry(bad_size)
    embed_no_dim = {"schema": 1, "model": [dict(
        good["model"][0], role="embed", pooling="last", ubatch=8192, batch=8192)]}
    with pytest.raises(RuntimeError, match="dim"):
        registry.parse_registry(embed_no_dim)
    small_ubatch = {"schema": 1, "model": [dict(
        good["model"][0], role="embed", pooling="last", ubatch=512, batch=512, dim=8, slot="s",
        embd_normalize=2)]}
    with pytest.raises(RuntimeError, match="ubatch"):
        registry.parse_registry(small_ubatch)


_EMBED_ROW = {
    "id": "e", "role": "embed", "served_as": "e", "file": "e.gguf",
    "sources": [{"location": "hf:x/y/e.gguf", "sha256": "0" * 64, "size_bytes": 1}],
    "context": 10240, "ubatch": 10240,
    "batch": 10240, "dim": 8, "slot": "s", "pooling": "last", "embd_normalize": 2,
    "tier": "t",
}


def test_an_embedder_batch_below_its_ubatch_is_refused():
    """L1 act: the P0 spike preset shape (b=2048 under a 10240 window) is refused."""
    with pytest.raises(RuntimeError, match="batch below ubatch"):
        registry.parse_registry({"schema": 1, "model": [dict(_EMBED_ROW, batch=2048)]})
    no_batch = {k: v for k, v in _EMBED_ROW.items() if k != "batch"}
    with pytest.raises(RuntimeError, match="has no batch"):
        registry.parse_registry({"schema": 1, "model": [no_batch]})


def test_an_embedder_with_batch_at_least_ubatch_at_least_context_is_accepted():
    """L1 leave-alone: equal and larger batches both pass."""
    for batch in (10240, 16384):
        spec = registry.parse_registry({"schema": 1, "model": [dict(_EMBED_ROW, batch=batch)]})[0]
        assert spec.batch == batch


def test_every_shipped_embedder_has_batch_ge_ubatch_ge_context():
    for spec in registry.embedding_models():
        assert spec.batch is not None and spec.ubatch is not None, spec.id
        assert spec.batch >= spec.ubatch >= spec.context, spec.id


def unfinalised_rows(specs) -> list[str]:
    """Rows still carrying a ``finalise`` marker (a phase must verify them)."""
    return [f"{spec.id}: {spec.finalise}" for spec in specs if spec.finalise]


def test_unfinalised_rows_lists_only_marked_rows():
    marked = registry.parse_registry({"schema": 1, "model": [
        dict(_EMBED_ROW, finalise="P3: verify"),
        # its own source: a row's sources are never another row's
        dict(_EMBED_ROW, id="f", served_as="f",
             sources=[{"location": "hf:x/y/f.gguf", "sha256": "1" * 64, "size_bytes": 1}]),
    ]})
    assert unfinalised_rows(marked) == ["e: P3: verify"]
    assert unfinalised_rows(marked[1:]) == []


def test_pre_tag_no_registry_row_still_awaits_finalise():
    """L2 — the live reader of the ``finalise`` marker. RED BY DESIGN until P3
    verifies (and clears) every marked row: a marked row is a known unresolved
    issue, and no release may be tagged while this test fails."""
    pending = unfinalised_rows(registry.load_registry())
    assert not pending, (
        "model_registry.toml rows still marked `finalise` (P3 must verify and clear "
        "them before the tag):\n  " + "\n  ".join(pending)
    )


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
    from vco_lib.embedding_providers.local_models import OllamaInvalidEmbeddingError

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
    from vco_lib.embedding_providers.local_models import OllamaHTTPError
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
    from vco_lib.local_models_embed_body import container_body_template, embed_request_body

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


# ── M5: the code_embed container's vectors pass the same gate ───────────────


class _CodeEmbedResponse:
    status_code = 200
    headers: dict = {}
    text = ""

    def __init__(self, vectors):
        self._payload = {"embeddings": vectors, "model": "codesage-large-v2", "dim": 2}

    def json(self):
        return self._payload


def _code_adapter(monkeypatch, vectors):
    from vco_lib.embedding_providers import codeembed

    seen = []

    def _post(_session, url, json=None, timeout=None):  # noqa: A002
        seen.append(json)
        return _CodeEmbedResponse(vectors)

    monkeypatch.setattr(codeembed, "bounded_post", _post)
    return codeembed.CodeEmbedAdapter("http://code-embed.invalid", requests.Session()), seen


@pytest.mark.parametrize("poison", [[0.0, 0.0], [float("nan"), 0.1], [float("inf"), 0.1]])
def test_a_poisoned_code_embed_vector_is_rejected_on_write(monkeypatch, poison):
    adapter, seen = _code_adapter(monkeypatch, [[0.2, 0.3], poison])
    with pytest.raises(InvalidEmbeddingError, match="codesage-large-v2"):
        adapter.embed_batch(["good chunk", "poisoned chunk"])
    assert seen[0]["is_query"] is False


def test_a_zero_code_embed_vector_is_rejected_on_query(monkeypatch):
    adapter, seen = _code_adapter(monkeypatch, [[0.0, 0.0]])
    with pytest.raises(InvalidEmbeddingError, match="all-zero"):
        adapter.embed("find the auth middleware", is_query=True, task="code_nl")
    assert seen[0]["is_query"] is True


def test_a_healthy_code_embed_vector_passes_unchanged(monkeypatch):
    adapter, _ = _code_adapter(monkeypatch, [[0.25, -0.5]])
    assert adapter.embed("def f(): pass") == [0.25, -0.5]


# ── M6: the container's batched call is bounded per input, and structured ──


def _code_embed_server():
    import importlib

    return importlib.import_module("claude_mcp_servers.code_embedding_service.server")


def test_container_batch_timeout_scales_with_the_batch(monkeypatch):
    ces = _code_embed_server()
    seen = []

    def _post(url, json, timeout, headers=None, allow_redirects=True, proxies=None):  # noqa: A002
        seen.append(timeout)
        # v0.2.111 NETX: the host-process leg sends the machine key without
        # following redirects or consulting an environment proxy.
        assert headers == api_key.auth_headers()
        assert allow_redirects is False and proxies == {"http": "", "https": ""}
        data = [{"index": i, "embedding": [0.1, 0.2]} for i in range(len(json["input"]))]
        return SimpleNamespace(status_code=200, json=lambda: {"data": data})

    monkeypatch.setattr("requests.post", _post)
    ces._embed_ollama(["one"])
    ces._embed_ollama([f"t{i}" for i in range(256)])
    assert seen[0] == ces.LOCAL_SERVER_SECS_PER_INPUT
    assert seen[1] == 256 * ces.LOCAL_SERVER_SECS_PER_INPUT


@pytest.mark.parametrize("error", ["timeout", "refused"])
def test_container_upstream_timeout_is_the_structured_502(monkeypatch, error):
    from fastapi import HTTPException

    ces = _code_embed_server()

    def _post(url, json=None, timeout=None, headers=None, allow_redirects=False, proxies=None):  # noqa: A002
        if error == "timeout":
            raise requests.Timeout("read timed out")
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr("requests.post", _post)
    with pytest.raises(HTTPException) as caught:
        ces._embed_ollama(["a", "b"])
    assert caught.value.status_code == 502
    assert "Local model server" in str(caught.value.detail)
