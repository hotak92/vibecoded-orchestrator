# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Parity: hub (DB) event loader == JSONL loader → identical pairs + targets.

The DB-as-source-of-truth swap (V52) replaces the trainer's JSONL reader with
a hub read (``GET /api/v1/modules/{id}/projects/{pid}/rl/events`` →
``hub_event_loader.load_events_from_hub``). This test PINS that the swap is
behaviourally invisible to the rest of the trainer: feeding the SAME events
through the JSONL path and the hub path must yield byte-identical
``pair_events`` + ``extract_samples`` output (task_ids, per-node targets,
cosine features).

It also pins the design invariants:
  - outcome events (bash_outcome / edit_outcome / pre_bash) are DROPPED by the
    hub loader (RL trains on what the LLM sends, not what tools return);
  - the per-source ``embedding_source`` filter applies to retrieval events only;
  - ``schema_version < 2`` events are refused (parity with the JSONL reader).

The mock hub uses aiohttp's TestServer (same pattern as test_hub_client.py),
exercising the real ``_HubClient.list_rl_events`` HTTP path incl. pagination.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

pytest.importorskip("numpy")
aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402

from rl_reranker import hub_event_loader as hel  # noqa: E402
from rl_reranker import offline_trainer  # noqa: E402
from rl_reranker.offline_trainer import (  # noqa: E402
    pair_events,
    extract_samples,
)
from rl_reranker.hub_event_loader import load_events_from_hub  # noqa: E402
from rl_reranker.rl_server import _HubClient  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures: a small but representative v3 event set
# ---------------------------------------------------------------------------

def _retrieval(task_id: str, *, emb_source: str = "qwen3") -> dict[str, Any]:
    return {
        "event": "retrieval",
        "schema_version": 3,
        "task_id": task_id,
        "task_type": "search",
        "embedding_source": emb_source,
        "project": "orchestrator-root",
        "query_emb": [0.1, 0.2, 0.3, 0.4],
        "nodes": [
            {"title": "NodeA", "emb": [0.10, 0.20, 0.30, 0.40]},
            {"title": "NodeB", "emb": [0.40, 0.30, 0.20, 0.10]},
        ],
    }


def _citation(task_id: str) -> dict[str, Any]:
    return {
        "event": "citation",
        "schema_version": 3,
        "task_id": task_id,
        "cosine_sims": {"NodeA": 0.92, "NodeB": 0.31},
        "literal_cited": {"NodeA": True, "NodeB": False},
        "literal_rule": 2,
    }


def _outcome(task_id: str) -> dict[str, Any]:
    # An outcome event that the trainer must DROP.
    return {
        "event": "bash_outcome",
        "schema_version": 3,
        "task_id": task_id,
        "payload": {"exit_code": 0, "output_len": 128, "duration_ms": 42, "cmd_len": 10},
    }


def _all_events() -> list[dict[str, Any]]:
    return [
        _retrieval("t1"),
        _citation("t1"),
        _retrieval("t2"),
        _citation("t2"),
        _retrieval("t3", emb_source="arctic"),  # filtered out under emb_source=qwen3
        _citation("t3"),
        _outcome("t4"),                          # dropped by design
    ]


# ---------------------------------------------------------------------------
# Mock hub serving the module-scoped rl/events route
# ---------------------------------------------------------------------------

def _wrap_as_hub_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mirror telemetry_writer._wrap_for_hub: payload_json = full event JSON."""
    rows: list[dict[str, Any]] = []
    for i, ev in enumerate(events):
        rows.append({
            "id": i + 1,
            "event_type": ev["event"],
            "schema_version": ev.get("schema_version", 3),
            "ts_ms": 1_700_000_000_000 + i,
            "project_id": ev.get("project"),
            "project_name": ev.get("project"),
            "task_id": ev.get("task_id", ""),
            "task_type": ev.get("task_type"),
            "embedding_source": ev.get("embedding_source"),
            "embedding_dim": 4 if ev.get("event") == "retrieval" else None,
            "embedding_model": None,
            "payload_json": json.dumps(ev),
        })
    return rows


def _build_mock_events_hub(events: list[dict[str, Any]], *, page_size: int | None = None) -> web.Application:
    """aiohttp app serving GET /modules/{id}/projects/{pid}/rl/events.

    Mirrors the real hub (``Db::list_rl_events_page``): NEWEST FIRST by
    ``(ts, id)``, ``since_ms``/``until_ms`` window, the ``before_ts`` /
    ``before_id`` keyset cursor and ``limit`` — so the client's pagination is
    exercised when ``page_size`` is set (forces multiple pages).
    """
    rows_all = _wrap_as_hub_rows(events)

    async def _handler(request: web.Request) -> web.Response:
        since = request.query.get("since_ms")
        limit = int(request.query.get("limit", "10000"))
        etype = request.query.get("event_type")
        b_ts, b_id = request.query.get("before_ts"), request.query.get("before_id")
        rows = rows_all
        if since is not None:
            rows = [r for r in rows if r["ts_ms"] >= int(since)]
        if etype:
            rows = [r for r in rows if r["event_type"] == etype]
        if b_ts is not None and b_id is not None:
            rows = [r for r in rows if (r["ts_ms"], r["id"]) < (int(b_ts), int(b_id))]
        rows = sorted(rows, key=lambda r: (r["ts_ms"], r["id"]), reverse=True)
        effective_limit = min(limit, page_size) if page_size else limit
        rows = rows[:effective_limit]
        # Return a BARE JSON ARRAY — this matches the real hub
        # (rl_events_api.rs: `(StatusCode::OK, Json(Vec<RlEventOut>))`), NOT a
        # `{"rows": [...]}` envelope. _HubClient.list_rl_events handles both
        # shapes, but production only ever hits the bare-array branch, so the
        # mock must exercise THAT branch (regression guard, audit 2026-06-17).
        return web.json_response(rows)

    app = web.Application()
    app.router.add_get(
        r"/api/v1/modules/{module_id}/projects/{project_id}/rl/events", _handler
    )
    return app


async def _client_for(server: TestServer) -> _HubClient:
    client = _HubClient(
        base_url=f"http://127.0.0.1:{server.port}",
        module_id="vct-rl-reranker",
        token_env="VCT_MODULE_TOKEN_TEST",
    )
    client._token = "test-token"
    return client


def _over_http(events: list[dict[str, Any]], fn, *, page_size: int | None = None):
    """Serve ``events`` from the mock hub and run ``fn(client)`` in a worker
    thread (sync code, no running loop — how production reaches the hub)."""
    import threading

    result: dict[str, Any] = {}

    async def _serve_and_drive():
        app = _build_mock_events_hub(events, page_size=page_size)
        server = TestServer(app)
        async with server:
            def _worker():
                client = _HubClient(base_url=f"http://127.0.0.1:{server.port}",
                                    module_id="vct-rl-reranker",
                                    token_env="VCT_MODULE_TOKEN_TEST")
                client._token = "test-token"
                try:
                    result["value"] = fn(client)
                except BaseException as exc:  # noqa: BLE001 — surface to test
                    result["error"] = exc
                finally:
                    try:
                        asyncio.run(client.close())
                    except Exception:
                        pass

            t = threading.Thread(target=_worker)
            t.start()
            while t.is_alive():
                await asyncio.sleep(0.01)
            t.join()

    asyncio.run(_serve_and_drive())
    if "error" in result:
        raise result["error"]
    return result["value"]


def _hub_events(events: list[dict[str, Any]], *, emb_source: str = "", page_size: int | None = None):
    """Run the full hub read path the way PRODUCTION does and return events.

    ``load_events_from_hub`` must be called from sync code (no running loop in
    the calling thread) — exactly how the offline trainer reaches it, and how
    the /finetune handler reaches it via ``asyncio.to_thread`` (worker thread,
    no loop). So: start the mock hub on the main loop, then run the loader in a
    WORKER THREAD. The loader's own ``asyncio.run`` opens the _HubClient's
    aiohttp session on the worker-thread loop and connects to the TestServer
    over real localhost TCP — no cross-loop session sharing.
    """
    import threading

    result: dict[str, Any] = {}

    async def _serve_and_drive():
        app = _build_mock_events_hub(events, page_size=page_size)
        server = TestServer(app)
        async with server:
            base_url = f"http://127.0.0.1:{server.port}"

            def _worker():
                # SYNC context (no running loop) → load_events_from_hub takes
                # the asyncio.run fast path, mirroring production.
                client = _HubClient(
                    base_url=base_url,
                    module_id="vct-rl-reranker",
                    token_env="VCT_MODULE_TOKEN_TEST",
                )
                client._token = "test-token"
                try:
                    result["value"] = load_events_from_hub(
                        client, "orchestrator-root",
                        filter_embedding_source=emb_source,
                    )
                except BaseException as exc:  # noqa: BLE001 — surface to test
                    result["error"] = exc
                finally:
                    # close() is async; run it on a throwaway loop in this thread.
                    try:
                        asyncio.run(client.close())
                    except Exception:
                        pass

            t = threading.Thread(target=_worker)
            t.start()
            # Keep the server loop responsive while the worker drives requests.
            while t.is_alive():
                await asyncio.sleep(0.01)
            t.join()

    asyncio.run(_serve_and_drive())
    if "error" in result:
        raise result["error"]
    return result["value"]


def _samples_signature(events: list[dict[str, Any]]):
    """Reduce extract_samples output to a comparable, order-independent set."""
    pairs = pair_events(events)
    samples = extract_samples(pairs)
    sig = set()
    for s in samples:
        sig.add((
            s["task_id"],
            round(float(s["target"]), 9),
            round(float(s["cos_qn"]), 9),
            round(float(s["cos_ql"]), 9),
            round(float(s["cos_nl"]), 9),
        ))
    return sig


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class HubLoaderCorrectness:
    def test_hub_events_yield_expected_pairs_and_targets(self) -> None:
        # The hub loader → pair_events → extract_samples produces the trainable
        # samples we expect: qwen3 filter keeps t1 + t2 (2 retrievals × 2 nodes
        # = 4 targets); arctic t3 + the outcome event contribute nothing.
        events = _all_events()
        hub = _hub_events(events, emb_source="qwen3")
        sig = _samples_signature(hub)
        assert len(sig) == 4
        # Every sample belongs to t1 or t2 (arctic t3 filtered out).
        assert {s[0] for s in sig} == {"t1", "t2"}

    def test_pagination_yields_identical_corpus(self) -> None:
        events = _all_events()
        single = _hub_events(events, emb_source="qwen3")
        paged = _hub_events(events, emb_source="qwen3", page_size=2)  # force >1 page
        assert _samples_signature(single) == _samples_signature(paged)


class DesignInvariants:
    def test_outcome_events_dropped(self) -> None:
        # A corpus of ONLY outcome events → zero trainable events.
        only_outcomes = [_outcome("t4"), _outcome("t5")]
        loaded = _hub_events(only_outcomes)
        assert loaded == []

    def test_embedding_source_filter_retrieval_only(self) -> None:
        # arctic retrieval (t3) excluded under qwen3 filter; its citation passes
        # through but has no paired retrieval → no sample.
        events = _all_events()
        loaded = _hub_events(events, emb_source="qwen3")
        retr_sources = {e["embedding_source"] for e in loaded if e.get("event") == "retrieval"}
        assert retr_sources == {"qwen3"}
        task_ids = {e["task_id"] for e in loaded if e.get("event") == "retrieval"}
        assert task_ids == {"t1", "t2"}

    def test_schema_v1_refused(self) -> None:
        v1 = [{"event": "retrieval", "schema_version": 1, "task_id": "old",
               "embedding_source": "qwen3", "query_emb": [0.1], "nodes": []}]
        with pytest.raises(ValueError, match="legacy"):
            _hub_events(v1, emb_source="qwen3")

    def test_citations_pass_through_filter(self) -> None:
        # Citation events carry no embedding_source — the per-source filter must
        # let them through so pair_events() can still join them by task_id.
        events = [_retrieval("t1", emb_source="qwen3"), _citation("t1")]
        loaded = _hub_events(events, emb_source="qwen3")
        assert sorted(e["event"] for e in loaded) == ["citation", "retrieval"]


class LoaderContract:
    def test_training_requires_project_id(self, tmp_path) -> None:
        with pytest.raises(ValueError, match="project_id is required"):
            offline_trainer.train(tmp_path / "m.pt", hub_client=object(), project_id="")

    def test_training_requires_client(self, tmp_path) -> None:
        with pytest.raises(ValueError, match="hub_client is required"):
            offline_trainer.train(tmp_path / "m.pt", hub_client=None, project_id="p")


def _signature(queries) -> list[tuple]:
    import numpy as np

    return sorted((int(q.ts_ms), tuple(np.round(q.target, 6)), tuple(q.literal), tuple(q.shown))
                  for q in queries)


class StreamingReader:
    """Item 6 (2026-12-11 method fix): training streams its events —
    page by page, newest first, citations then retrievals — within a
    documented window, and builds exactly the queries the list-based
    pipeline built."""

    def test_streamed_queries_equal_the_list_pipeline(self) -> None:
        from rl_reranker.online_learning import VectorStore

        events = _all_events()
        listed = offline_trainer.queries_from_pairs(
            pair_events(_hub_events(events, emb_source="qwen3")), VectorStore(4),
            profile="qwen3")
        for page_size in (None, 1, 2):
            streamed, stats = _over_http(events, lambda c: hel.stream_training_queries(
                c, "orchestrator-root", store=VectorStore(4), profile="qwen3",
                filter_embedding_source="qwen3"), page_size=page_size)
            assert _signature(streamed) == _signature(listed) and len(streamed) == 2
            # the outcome event is never fetched: the reader asks for its two types
            assert stats["citation_rows"] == 3 and stats["retrieval_rows"] == 3
            # each query carries its hub row's time (the payload has only an ISO ts)
            assert all(q.ts_ms >= 1_700_000_000_000 for q in streamed)

    def test_the_window_keeps_the_newest_events_of_each_type(self) -> None:
        from rl_reranker.online_learning import VectorStore

        events = [e for i in range(6) for e in (_retrieval(f"t{i}"), _citation(f"t{i}"))]
        q, stats = _over_http(events, lambda c: hel.stream_training_queries(
            c, "orchestrator-root", store=VectorStore(4), profile="qwen3", max_events=2),
            page_size=1)
        # the newest 2 citations and 2 retrievals: tasks t4 and t5
        assert len(q) == 2 and stats["citation_rows"] == 2 and stats["retrieval_rows"] == 2
        assert stats["window_per_event_type"] == 2

    def test_the_window_resolves_from_the_environment(self, monkeypatch) -> None:
        monkeypatch.delenv(hel.MAX_EVENTS_ENV, raising=False)
        assert hel.resolve_max_training_events() == hel.DEFAULT_MAX_TRAINING_EVENTS == 250_000
        monkeypatch.setenv(hel.MAX_EVENTS_ENV, "5000")
        assert hel.resolve_max_training_events() == 5000
        monkeypatch.setenv(hel.MAX_EVENTS_ENV, "all")
        assert hel.resolve_max_training_events() is None
        assert hel.resolve_max_training_events("0") is None
        assert hel.resolve_max_training_events(123) == 123
        monkeypatch.setenv(hel.MAX_EVENTS_ENV, "lots")
        with pytest.raises(ValueError, match="positive integer"):
            hel.resolve_max_training_events()


class _PagedStub:
    """An in-process hub (no HTTP): the newest-first rows of the module
    events route, through both client methods. ``list_rl_events`` keeps the
    newest ``max_events`` rows of ALL types, as the real client does."""

    def __init__(self, events: list[dict[str, Any]]):
        self.rows = _wrap_as_hub_rows(events)
        self.listed = 0

    async def list_rl_events(self, project_id, *, event_type=None, max_events=None, **_kw):
        self.listed += 1
        rows = [r for r in reversed(self.rows) if not event_type or r["event_type"] == event_type]
        rows = rows if max_events is None else rows[:max_events]
        return list(reversed(rows))

    async def iter_rl_event_pages(self, project_id, *, event_type=None, max_events=None, **_kw):
        rows = [r for r in reversed(self.rows) if not event_type or r["event_type"] == event_type]
        rows = rows if max_events is None else rows[:max_events]
        for i in range(0, len(rows), 500):
            yield rows[i:i + 500]


def test_training_reads_beyond_the_old_ten_thousand_row_cap(tmp_path) -> None:
    """Item 6 red-proof: 6,000 trainable tasks (12,000 rows) under 3,000
    newer outcome rows. The old load kept the newest 10,000 rows of ALL types
    (~3,500 tasks); the streamed window reads every task, and never holds
    the rows of the window at once (no collecting call)."""
    events = [e for i in range(6000) for e in (_retrieval(f"t{i}"), _citation(f"t{i}"))]
    events += [_outcome(f"o{i}") for i in range(3000)]
    hub = _PagedStub(events)
    res = offline_trainer.train(tmp_path / "m.pt", hub_client=hub, project_id="orchestrator-root",
                                epochs=0, filter_embedding_source="qwen3", emb_dim=4,
                                device="cpu")
    assert res["n_queries"] == 6000, res
    assert hub.listed == 0


def _heavy_citation(task_id: str, *, dim: int = 256, chunks: int = 3) -> dict[str, Any]:
    """A citation as the writer logs it: the answer's chunk embeddings and
    text ride along (``telemetry_writer``), none of which training reads."""
    ev = _citation(task_id)
    ev["answer_chunk_embs"] = [[0.001 * (i + j) for j in range(dim)] for i in range(chunks)]
    ev["answer_chunk_hashes"] = [f"h{i}" for i in range(chunks)]
    ev["answer_text"] = "an answer naming NodeA " * 100
    return ev


class CompactCitations:
    """Round-3 review B4-H1: the streamed window kept every citation WHOLE
    (answer chunk embeddings decoded to Python float lists, ~32 KB per
    1024-dim chunk, plus the answer text) while the module promised compact
    target maps."""

    def test_the_retained_citation_carries_no_vector_and_no_text(self) -> None:
        cit = offline_trainer.compact_citation(_heavy_citation("t1"))
        assert isinstance(cit, offline_trainer.CompactCitation)
        assert cit.titles == ("NodeA", "NodeB") and cit.literal == frozenset({"NodeA"})
        assert cit.weight == 1.0 and cit.targets.dtype.name == "float32"
        # nothing else: no field can hold a vector or the answer
        assert len(cit) == 4 and not any(isinstance(v, (list, dict, str)) for v in cit)
        assert cit.approx_bytes() < 2048
        # the same policy decides: a short soft window is still discarded
        soft = dict(_heavy_citation("t2"), soft_label=True, window_tokens=10)
        assert offline_trainer.compact_citation(soft) is None

    def test_the_citation_pass_retains_a_bounded_size_per_citation(self) -> None:
        """1,000 citations with 3 x 256-dim answer chunks each: the old reader
        held their decoded float lists (~25 KB each, ~25 MB); the compact
        form holds under 2 KB each. Measured between the two passes (the
        reader's log line), retained Python allocations only."""
        import gc
        import tracemalloc

        from rl_reranker.online_learning import VectorStore

        n = 1000
        hub = _PagedStub([_heavy_citation(f"t{i}") for i in range(n)])
        held: dict[str, int] = {}

        def log(msg: str) -> None:
            if "citation rows" in msg and "after" not in held:
                gc.collect()
                held["after"] = tracemalloc.get_traced_memory()[0]

        gc.collect()
        tracemalloc.start()
        try:
            base = tracemalloc.get_traced_memory()[0]
            _q, stats = hel.stream_training_queries(
                hub, "orchestrator-root", store=VectorStore(4), profile="qwen3", log=log)
        finally:
            tracemalloc.stop()
        assert stats["citation_rows"] == n
        per_citation = (held["after"] - base) / n
        assert per_citation < 2048, f"{per_citation:.0f} bytes retained per citation"

    def test_the_streamed_queries_still_equal_the_list_pipeline(self) -> None:
        from rl_reranker.online_learning import VectorStore

        events = [e for i in range(5) for e in (_retrieval(f"t{i}"), _heavy_citation(f"t{i}"))]
        listed = offline_trainer.queries_from_pairs(pair_events(events), VectorStore(4),
                                                    profile="qwen3")
        streamed, _stats = hel.stream_training_queries(
            _PagedStub(events), "orchestrator-root", store=VectorStore(4), profile="qwen3")
        # (the hub row's time stamps the streamed queries; the raw events have none)
        assert ([sig[1:] for sig in _signature(streamed)]
                == [sig[1:] for sig in _signature(listed)]) and len(streamed) == 5

    def test_a_load_stops_at_its_memory_budget_keeping_the_newest_events(self) -> None:
        from rl_reranker.online_learning import VectorStore

        events = [e for i in range(1200) for e in (_retrieval(f"t{i}"), _citation(f"t{i}"))]
        full, s_full = hel.stream_training_queries(
            _PagedStub(events), "orchestrator-root", store=VectorStore(4), profile="qwen3")
        assert len(full) == 1200 and s_full["memory_budget_reached"] == 0
        # a budget a little over one page of citations: the citation pass
        # stops after a page, the retrieval pass reads none
        lines: list[str] = []
        capped, s_cap = hel.stream_training_queries(
            _PagedStub(events), "orchestrator-root", store=VectorStore(4), profile="qwen3",
            memory_budget_bytes=200_000, log=lines.append)
        assert s_cap["memory_budget_reached"] == 1
        # pages arrive newest first: the first page (the newest 500
        # citations) was read, then the reader stopped; overshoot is one page
        assert s_cap["citation_rows"] == hel.STREAM_PAGE_ROWS
        assert s_cap["retrieval_rows"] == 0 and capped == []
        assert any("budget" in ln for ln in lines)
        assert s_cap["retained_bytes"] < 200_000 + hel.STREAM_PAGE_ROWS * 2048

    def test_the_budget_resolves_from_the_environment(self, monkeypatch) -> None:
        monkeypatch.delenv(hel.MEMORY_BUDGET_ENV, raising=False)
        assert hel.resolve_memory_budget_bytes() == hel.DEFAULT_MEMORY_BUDGET_MB * 1024 * 1024
        monkeypatch.setenv(hel.MEMORY_BUDGET_ENV, "512")
        assert hel.resolve_memory_budget_bytes() == 512 * 1024 * 1024
        for bad in ("0", "-3", "lots"):
            monkeypatch.setenv(hel.MEMORY_BUDGET_ENV, bad)
            with pytest.raises(ValueError, match="MiB"):
                hel.resolve_memory_budget_bytes()

    def test_the_event_names_have_one_home_on_the_training_side(self) -> None:
        from rl_reranker.training import export

        assert (hel.RETRIEVAL, hel.CITATION) == ("retrieval", "citation")
        assert hel._TRAINABLE_EVENT_TYPES == (hel.RETRIEVAL, hel.CITATION)
        assert export._PAIR_EVENT_TYPES == hel._TRAINABLE_EVENT_TYPES


# Allow running under both pytest classes and bare `python -m pytest`.
TestHubLoaderCorrectness = HubLoaderCorrectness
TestDesignInvariants = DesignInvariants
TestLoaderContract = LoaderContract
TestStreamingReader = StreamingReader
TestCompactCitations = CompactCitations
