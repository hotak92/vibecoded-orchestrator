# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Folder exclusions apply to automatic KG injection, not explicit searches."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.common.rl_kg_search_harness import import_rl_kg_search, install_fakes, run_main


FILTERED_PROFILES = (
    "bash_read", "bash_edit", "read_code", "read_docs",
    "edit", "write", "agent_brief",
)
HANDOFF = ".claude/context/handoffs/old-plan.md"
USEFUL = "knowledge/concepts/useful.md"


@pytest.fixture(autouse=True)
def _service_free(monkeypatch):
    monkeypatch.delenv("VCO_INJECT_EXCLUDE", raising=False)
    monkeypatch.setenv("WEAVIATE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("RL_HUB_POST_DISABLED", "1")


def _search(monkeypatch, capsys, tmp_path: Path, profile: str | None = "edit",
            *, paths: dict[str, str] | None = None,
            distances: dict[str, float] | None = None,
            oversized: bool = False, capture_pipeline: bool = False, rows=None):
    from claude_mcp_servers.rl_client import query_chunking, search_pipeline
    from weaviate_mcp import server

    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    state: dict = {}
    install_fakes(
        server, search_pipeline, state=state, patch=monkeypatch.setattr,
        cfg={"collections": ["Example_KnowledgeGraph"], "no_pending_staging": True,
             "collection_behaviour": {"Example_KnowledgeGraph": rows} if rows else {}},
    )
    paths = paths or {}
    distances = distances or {}

    def format_obj(obj, collection, distance):
        title = obj.properties["title"]
        return {
            "title": title,
            "file_path": paths.get(title, obj.properties["file_path"]),
            "collection": collection,
            "distance": distances.get(title, distance),
            "node_type": "concept",
            "chunk_number": 1,
            "total_chunks": 3,
            "content": f"body of {title}",
        }

    monkeypatch.setattr(server, "_format_obj", format_obj)
    if profile is None:
        monkeypatch.setattr(server, "_get_result_verbosity_by_score", lambda _score: "titles")
    if oversized:
        monkeypatch.setattr(query_chunking, "is_oversized", lambda *_args: True)
        monkeypatch.setattr(query_chunking, "chunk_query", lambda *_args: ["part one", "part two"])
    if capture_pipeline:
        real_rerank = search_pipeline.rerank_and_emit

        async def capture(request):
            state["pipeline_titles"] = [row["title"] for row in request.candidates]
            state["pipeline_embs"] = {row["title"]: row.get("emb") for row in request.candidates}
            return await real_rerank(request)

        monkeypatch.setattr(search_pipeline, "rerank_and_emit", capture)
    monkeypatch.delitem(sys.modules, "rl_kg_search", raising=False)
    run_main(import_rl_kg_search(), limit=1, injection_profile=profile)
    return capsys.readouterr().out, state


def _paths() -> dict[str, str]:
    return {
        "Example_KnowledgeGraph-node-a": HANDOFF,
        "Example_KnowledgeGraph-node-b": USEFUL,
    }


@pytest.mark.parametrize("profile", FILTERED_PROFILES)
def test_automatic_profiles_skip_handoffs_and_fill_the_freed_place(
        monkeypatch, capsys, tmp_path, profile):
    out, state = _search(monkeypatch, capsys, tmp_path, profile, paths=_paths())
    assert "node-b" in out
    assert "node-a" not in out
    emitted_titles = [node["title"] for event in state["emitted"] for node in event["nodes"]]
    assert "Example_KnowledgeGraph-node-a" not in emitted_titles


@pytest.mark.parametrize("profile", ["prompt", None])
def test_prompt_and_explicit_search_keep_handoffs(monkeypatch, capsys, tmp_path, profile):
    out, _state = _search(monkeypatch, capsys, tmp_path, profile, paths=_paths())
    assert "node-a" in out
    assert "node-b" not in out


def test_none_disables_exclusion(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("VCO_INJECT_EXCLUDE", "none")
    out, _state = _search(monkeypatch, capsys, tmp_path, paths=_paths())
    assert "node-a" in out


def test_all_excluded_candidates_stay_silent(monkeypatch, capsys, tmp_path):
    paths = _paths()
    paths["Example_KnowledgeGraph-node-b"] = ".claude/context/handoffs/older.md"
    out, _state = _search(monkeypatch, capsys, tmp_path, paths=paths)
    assert out == ""


def test_custom_list_excludes_its_own_folder(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("VCO_INJECT_EXCLUDE", "docs/old")
    paths = _paths()
    paths["Example_KnowledgeGraph-node-a"] = "docs/old/obsolete.md"
    out, _state = _search(monkeypatch, capsys, tmp_path, paths=paths)
    assert "node-b" in out
    assert "node-a" not in out


def test_custom_list_replaces_the_default(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("VCO_INJECT_EXCLUDE", "docs/old")
    paths = _paths()
    paths["Example_KnowledgeGraph-node-b"] = "docs/old/obsolete.md"
    out, _state = _search(monkeypatch, capsys, tmp_path, paths=paths)
    assert "node-a" in out
    assert "node-b" not in out


def test_filter_precedes_chunk_combining_and_the_reranker(monkeypatch, capsys, tmp_path):
    out, state = _search(
        monkeypatch, capsys, tmp_path, paths=_paths(), oversized=True,
        capture_pipeline=True,
    )
    assert "node-b" in out and "node-a" not in out
    assert state["pipeline_titles"] == ["Example_KnowledgeGraph-node-b"]


def test_multi_chunk_render_receives_only_the_allowed_candidate(monkeypatch, capsys, tmp_path):
    out, _state = _search(
        monkeypatch, capsys, tmp_path, "agent_brief", paths=_paths(),
        distances={
            "Example_KnowledgeGraph-node-a": 0.01,
            "Example_KnowledgeGraph-node-b": 0.05,
        },
    )
    assert "node-b" in out and "3 CHUNKS" in out
    assert "node-a" not in out


def test_segment_separator_absolute_and_platform_case_matching():
    from vco_lib.inject_intent import inject_path_excluded

    assert inject_path_excluded("docs/old/x.md", ["docs/old"])
    assert not inject_path_excluded("docs/older/x.md", ["docs/old"])
    assert inject_path_excluded("docs\\old\\x.md", ["docs\\old"])
    assert inject_path_excluded("/work/project/docs/old/x.md", ["docs/old"])
    assert not inject_path_excluded("Docs/Old/x.md", ["docs/old"], windows=False)
    assert inject_path_excluded("C:\\Work\\Docs\\Old\\x.md", ["docs/old"], windows=True)


def test_unset_default_none_and_custom_environment_values():
    from vco_lib.inject_intent import inject_exclude_folders

    assert inject_exclude_folders({}) == (".claude/context/handoffs",)
    assert inject_exclude_folders({"VCO_INJECT_EXCLUDE": "none"}) == ()
    assert inject_exclude_folders({"VCO_INJECT_EXCLUDE": "docs/old, .claude/context/reviews"}) == (
        "docs/old", ".claude/context/reviews",
    )
    assert inject_exclude_folders({"VCO_INJECT_EXCLUDE": ""}) == ()


def test_cache_key_contains_the_effective_exclude_list(monkeypatch):
    scripts = Path(__file__).resolve().parent.parent / "claude_mcp_servers" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import hook_context_router as router

    plan = router._Plan()
    plan.kg_profile = "edit"
    plan.kg_query = "q"
    plan.kg_limit = 3
    monkeypatch.delenv("VCO_INJECT_EXCLUDE", raising=False)
    default = router._kg_cache_key(plan, "p")
    monkeypatch.setenv("VCO_INJECT_EXCLUDE", "none")
    disabled = router._kg_cache_key(plan, "p")
    monkeypatch.setenv("VCO_INJECT_EXCLUDE", "docs/old")
    custom = router._kg_cache_key(plan, "p")
    assert len({default, disabled, custom}) == 3

    plan.kg_profile = "prompt"
    monkeypatch.delenv("VCO_INJECT_EXCLUDE", raising=False)
    prompt_default = router._kg_cache_key(plan, "p")
    monkeypatch.setenv("VCO_INJECT_EXCLUDE", "none")
    assert router._kg_cache_key(plan, "p") == prompt_default


@pytest.mark.parametrize("path, left_out", [
    ("docs/a.md", True), ("./docs/a.md", True), ("packages/x/docs/a.md", False),
    ("/home/u/proj/docs/a.md", True), ("C:\\proj\\docs\\a.md", True),
])
def test_a_relative_path_matches_from_the_project_folder(path, left_out):
    from vco_lib.inject_intent import inject_path_excluded

    assert inject_path_excluded(path, ("docs",), windows=False) is left_out


def _rows_with_own_vectors(titles):
    from tests.common.rl_kg_search_harness import ACTIVE_SLOT, FakeObj

    objects = []
    for n, title in enumerate(titles):
        obj = FakeObj(title, "Example_KnowledgeGraph", 0.10 + n * 0.001)
        obj.vector[ACTIVE_SLOT] = [0.1 * (n + 1)] * 1024
        objects.append(obj)
    return lambda limit: objects[:limit]


@pytest.mark.parametrize("oversized", [False, True])
def test_a_kept_note_keeps_its_own_vector(monkeypatch, capsys, tmp_path, oversized):
    """The vector goes to the reranker and into the training records."""
    _out, state = _search(
        monkeypatch, capsys, tmp_path, oversized=oversized, capture_pipeline=True,
        rows=_rows_with_own_vectors(["handoff", "useful"]),
        paths={"handoff": HANDOFF, "useful": USEFUL},
    )
    assert state["pipeline_titles"] == ["useful"]
    assert state["pipeline_embs"]["useful"] == [0.2] * 1024


def test_a_long_excluded_note_does_not_use_up_the_page(monkeypatch, capsys, tmp_path):
    """Results are chunks: six of one handoff come before the useful note."""
    titles = [f"handoff-{n}" for n in range(6)] + ["useful"]
    paths = {title: HANDOFF for title in titles}
    paths["useful"] = USEFUL
    out, state = _search(monkeypatch, capsys, tmp_path, rows=_rows_with_own_vectors(titles),
                         paths=paths, capture_pipeline=True)
    assert "useful" in out and "handoff" not in out
    assert state["queried"] == ["Example_KnowledgeGraph"] * 2


def test_nothing_excluded_costs_no_second_query(monkeypatch, capsys, tmp_path):
    _out, state = _search(monkeypatch, capsys, tmp_path, paths={
        "Example_KnowledgeGraph-node-a": USEFUL, "Example_KnowledgeGraph-node-b": USEFUL})
    assert state["queried"] == ["Example_KnowledgeGraph"]


@pytest.mark.parametrize("path, reason", [(HANDOFF, "all_excluded"), (None, "no_results")])
def test_an_emptied_search_is_not_recorded_as_a_failed_one(
        monkeypatch, capsys, tmp_path, path, reason):
    from claude_mcp_servers.rl_client import search_pipeline

    monkeypatch.setattr(search_pipeline, "_retrieval_emit_has_consumer", lambda: True)
    rows = _rows_with_own_vectors(["handoff"] if path else [])
    _out, state = _search(monkeypatch, capsys, tmp_path, rows=rows,
                          paths={"handoff": path} if path else {})
    assert [event.get("failure_mode") for event in state["emitted"]] == [reason]


def test_a_folder_above_the_project_does_not_count():
    from vco_lib.inject_intent import inject_path_excluded

    root = "/home/u/docs/proj"
    assert not inject_path_excluded(f"{root}/knowledge/a.md", ("docs",), project_root=root)
    assert inject_path_excluded(f"{root}/docs/a.md", ("docs",), project_root=root)
