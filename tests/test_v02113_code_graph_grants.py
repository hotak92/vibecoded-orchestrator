# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 (MCPREAD-03): the code tools read self + granted peers only.

``project=""`` searched the unprefixed classes and a project NAME nobody
granted was read like one's own. Both the MCP tools and the CLI are driven here
through fakes that record every class they are asked for.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import vco_lib.codegraph_access as cga

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "claude_mcp_servers"))
import weaviate_mcp.server as srv  # noqa: E402


def _upper(name: str) -> str:
    return name[:1].upper() + name[1:].replace(" ", "")


# ─── the rule ─────────────────────────────────────────────────────────────


def _pick(project, own="Mine", peers=("Peer One", "Other")):
    readable = cga.readable_projects(own, peers, _upper)
    return [p.prefix for p in cga.select_projects(project, readable, _upper)]


def test_no_project_and_the_empty_string_mean_self_plus_granted_peers():
    assert _pick(None) == _pick("") == _pick("  ") == ["Mine", "PeerOne", "Other"]


def test_a_named_project_must_be_self_or_granted():
    assert _pick("mine") == ["Mine"]
    assert _pick("peerOne") == ["PeerOne"]
    with pytest.raises(cga.CodeGraphNotGranted, match="Cross-project access"):
        _pick("Stranger")


def test_an_unidentified_project_reads_nothing_but_its_grants():
    assert _pick("", own="", peers=("Other",)) == ["Other"]
    with pytest.raises(cga.CodeGraphNotGranted, match="cannot tell which project"):
        _pick("", own="", peers=())


def test_grants_come_from_the_hub_then_env_then_the_settings_file(tmp_path):
    config = SimpleNamespace(project_display_name="My App",
                             codegraph_access_list=("My App", "Beta"))
    env = {cga.ACCESS_LIST_ENV: "Gamma, ,Delta"}
    assert cga.granted_peer_names(config, env=env) == ["Beta"]
    assert cga.granted_peer_names(None, env=env) == ["Gamma", "Delta"]
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {cga.ACCESS_LIST_ENV: "FromFile"}}), encoding="utf-8")
    assert cga.granted_peer_names(None, env={}, settings_folder=tmp_path) == ["FromFile"]
    # An empty projected value is an answer: nothing granted.
    assert cga.granted_peer_names(
        None, env={cga.ACCESS_LIST_ENV: ""}, settings_folder=tmp_path) == []


# ─── MCP ──────────────────────────────────────────────────────────────────


class _Client:
    """Every class holds one row named after it; records what is read."""

    def __init__(self, access=None):
        self.asked: list = []
        self.access = access or {}
        self.collections = self

    def get(self, name):
        self.asked.append(name)
        props = {"full_name": f"{name}.run", "name": "run", "file_path": "a.py",
                 "project": name.rsplit("_", 1)[0], "chunk_num": 0, "language": "python"}
        if name in self.access:
            props["cross_project_access"] = self.access[name]
        row = SimpleNamespace(uuid=name, properties=props, references=None, vector={},
                              metadata=SimpleNamespace(distance=0.1, score=None))
        answer = lambda **_k: SimpleNamespace(objects=[row])  # noqa: E731
        return SimpleNamespace(name=name, query=SimpleNamespace(
            near_vector=answer, fetch_objects=answer))


@pytest.fixture
def mcp(monkeypatch):
    client = _Client()
    monkeypatch.setattr(srv, "get_weaviate_client", lambda: client)
    monkeypatch.setattr(srv, "CODE_GRAPH_PROJECT", "Mine")
    # The checkout itself is no project of the caller's.
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setattr("vco_lib.project_root.find_vco_project_root", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "_try_resolve_project_config", lambda: None)
    monkeypatch.setattr(srv, "_active_code_query_slot", lambda: "codesage_embed")
    monkeypatch.setattr(srv, "_get_embedding_service", lambda: None)
    monkeypatch.setattr(srv, "_emit_code_retrieval_telemetry", lambda **_k: None)
    monkeypatch.setattr(srv, "_emit_code_structure_telemetry", lambda **_k: None)
    monkeypatch.setenv(cga.ACCESS_LIST_ENV, "Peer")

    async def _embed(_q):
        return [0.0] * 4

    monkeypatch.setattr(srv, "get_code_query_embedding", _embed)
    return client


def _tool(fn):
    return getattr(fn, "fn", fn)


def _search(**kw):
    return json.loads(asyncio.run(_tool(srv.search_code_graph)("run it", **kw)))


def _structure(*args, **kw):
    return json.loads(_tool(srv.query_code_structure)(*args, **kw))


def _prefixes(client):
    return {n.rsplit("_", 1)[0] if "_" in n else "" for n in client.asked}


@pytest.mark.parametrize("project, want", [
    (None, {"Mine", "Peer"}),
    ("", {"Mine", "Peer"}),
    ("mine", {"Mine", "Peer"}),
    ("Peer", {"Peer"}),
])
def test_search_reads_only_granted_projects(mcp, project, want):
    answer = _search(project=project, expand_hops=1)
    assert answer["success"] is True
    assert _prefixes(mcp) == want


@pytest.mark.parametrize("call", [
    lambda: _search(project="Stranger"),
    lambda: _structure("methods", "a.run", project="Stranger"),
])
def test_a_refused_project_is_named_and_nothing_is_read(mcp, call):
    answer = call()
    assert answer["success"] is False
    assert answer["error_class"] == "CodeGraphNotGranted"
    assert "Stranger" in answer["error"] and "Cross-project access" in answer["error"]
    assert answer["readable_projects"] == ["Mine", "Peer"]
    assert mcp.asked == []


@pytest.mark.parametrize("project, visible", [("Peer", False), ("", False), ("Mine", False)])
def test_a_peer_row_restricted_to_others_stays_hidden(mcp, project, visible):
    mcp.access = {"Peer_CodeFunction": ["someone-else"]}
    names = [r.get("full_name") for r in _search(project=project)["results"]]
    assert ("Peer_CodeFunction.run" in names) is visible


@pytest.mark.parametrize("project, want", [
    (None, {"Mine"}), ("Mine", {"Mine"}), ("peer", {"Peer"}), ("", {"Mine", "Peer"}),
])
def test_structure_reads_only_granted_projects(mcp, project, want):
    answer = _structure("callers", "a.run", project=project)
    assert answer["success"] is True
    assert _prefixes(mcp) == want
    if project == "":
        assert {r["project"] for r in answer["results"]} == {"Mine", "Peer"}
        assert answer["projects"] == ["Mine", "Peer"]
        assert answer["count"] == 2


def test_an_unidentified_session_never_reads_the_unprefixed_classes(mcp, monkeypatch):
    monkeypatch.setattr(srv, "CODE_GRAPH_PROJECT", "")
    monkeypatch.delenv(cga.ACCESS_LIST_ENV)
    for answer in (_search(), _search(project=""), _structure("callers", "a.run")):
        assert answer["error_class"] == "CodeGraphNotGranted"
    assert mcp.asked == []


@pytest.mark.parametrize("call", [
    lambda **kw: _search(**kw), lambda **kw: _structure("methods", "a.run", **kw)])
@pytest.mark.parametrize("peers", ["Peer", "Peer,Other"])
def test_an_unidentified_session_with_grants_says_its_own_code_is_missing(
        mcp, monkeypatch, call, peers):
    monkeypatch.setenv(cga.ACCESS_LIST_ENV, peers)
    assert "own_project_missing" not in call()
    monkeypatch.setattr(srv, "CODE_GRAPH_PROJECT", "")
    mcp.asked.clear()
    for answer in (call(), call(project="")):
        assert "NOT searched" in answer["own_project_missing"]
        assert peers.replace(",", ", ") in answer["own_project_missing"]
    assert _prefixes(mcp) == set(peers.split(","))
    # A granted project asked for by name is the whole answer.
    assert "own_project_missing" not in call(project="Peer")


def test_the_grants_of_a_guessed_project_are_not_the_callers(mcp, monkeypatch):
    config = SimpleNamespace(project_display_name="Root", codegraph_access_list=("Secret",))
    monkeypatch.setattr(srv, "_try_resolve_project_config", lambda: config)
    monkeypatch.setattr(srv, "_hub_context_is_authoritative", lambda: False)
    assert _search(project="Secret")["success"] is False
    monkeypatch.setattr(srv, "_hub_context_is_authoritative", lambda: True)
    assert _search(project="Secret")["success"] is True


def _answer(success=True, results=(), **extra):
    return {"success": success, "query_type": "callers", "target": "t",
            "count": len(results), "results": list(results), **extra}


def _merge(**answers):
    return cga.merge_structure_answers([
        (cga.ReadableProject(n, n, n == "Mine"), a) for n, a in answers.items()])


def test_answers_of_several_projects_are_merged():
    merged = _merge(
        Mine=_answer(False, error="not found"),
        Peer=_answer(results=[{"full_name": "x"}], truncated=False, limit=50),
        Third=_answer(results=[{"full_name": "y"}], truncated=True, limit=50))
    assert [(r["full_name"], r["project"]) for r in merged["results"]] == [
        ("x", "Peer"), ("y", "Third")]
    assert merged["truncated"] is True and merged["count"] == 2
    assert merged["no_answer"] == {"Mine": "not found"}


def test_a_target_found_nowhere_answers_with_the_own_projects_failure():
    assert _merge(Mine=_answer(False, error="mine"),
                  Peer=_answer(False, error="peer"))["error"] == "mine"


def test_a_path_is_never_stitched_from_two_projects():
    none = _answer(path_found=False)
    path = _answer(results=[{"full_name": "a"}, {"full_name": "b"}])
    for a in (none, path):
        a["query_type"] = "path"
    merged = _merge(Mine=none, Peer=path, Third=path)
    assert [r["project"] for r in merged["results"]] == ["Peer", "Peer"]
    assert "path_found" not in merged
    assert _merge(Mine=none, Peer=none)["path_found"] is False


# ─── CLI ──────────────────────────────────────────────────────────────────


@pytest.fixture
def cli(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(REPO / "templates" / "scripts"))
    mod = importlib.import_module("query_code_graph")
    client = _Client()
    monkeypatch.setattr(mod.CodeGraphQuery, "connect",
                        lambda self: setattr(self, "client", client) or True)
    monkeypatch.setattr(client, "close", lambda: None, raising=False)
    monkeypatch.setattr(mod, "generate_code_embedding", lambda _t: [0.0] * 4)
    monkeypatch.setattr(mod, "_active_code_vector_slot", lambda: "codesage_embed")
    monkeypatch.setattr(mod, "_get_or_create_embedding_service", lambda: None)
    monkeypatch.setattr(mod, "_calling_project_root", lambda: tmp_path)
    monkeypatch.setenv("CODE_GRAPH_PROJECT", "Mine")
    monkeypatch.setenv(cga.ACCESS_LIST_ENV, "Peer")
    return mod, client


@pytest.mark.parametrize("flag, want", [
    ([], {"Mine", "Peer"}),
    (["--project", ""], {"Mine", "Peer"}),
    (["--project", "Mine"], {"Mine", "Peer"}),
    (["--project", "Peer"], {"Peer"}),
])
def test_cli_search_reads_only_granted_projects(cli, flag, want):
    mod, client = cli
    assert mod.main(["search", "run it", *flag]) == 0
    assert _prefixes(client) == want


@pytest.mark.parametrize("argv", [
    ["search", "x"], ["similar", "x"], ["structure", "callers", "x"]])
def test_cli_refuses_a_project_that_granted_nothing(cli, argv, capsys):
    mod, client = cli
    assert mod.main([*argv, "--project", "Stranger"]) == 1
    assert client.asked == []
    assert "Cross-project access" in capsys.readouterr().err


def test_cli_knows_its_project_in_a_plain_terminal(cli, monkeypatch, tmp_path):
    mod, client = cli
    for key in ("CODE_GRAPH_PROJECT", "PROJECT_NAME", cga.ACCESS_LIST_ENV):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps(
        {"env": {"CODE_GRAPH_PROJECT": "Filed", cga.ACCESS_LIST_ENV: "Pal"}}), encoding="utf-8")
    assert mod.main(["search", "run it"]) == 0
    assert _prefixes(client) == {"Filed", "Pal"}


def _own_code_setups():
    """How a project is known when the hub is down and the session carries no
    projected env: ``{id: (files under the folder, the class prefix)}``."""
    settings = json.dumps({"env": {"CODE_GRAPH_PROJECT": "Filed"}})
    return {
        "folder name only": ({}, "Lonely_folder"),
        "settings.json": ({".claude/settings.json": settings}, "Filed"),
        "settings.local.json": ({".claude/settings.local.json": settings}, "Filed"),
        ".claude/env": ({".claude/env": "export CODE_GRAPH_PROJECT='Shelled'\n"}, "Shelled"),
        ".claude/env name": ({".claude/env": "export PROJECT_NAME='My App'\n"}, "MyApp"),
        "settings.json beats .claude/env": ({
            ".claude/settings.json": settings,
            ".claude/env": "export CODE_GRAPH_PROJECT=Stale\n"}, "Filed"),
    }


@pytest.fixture(params=sorted(_own_code_setups()))
def bare_session(request, monkeypatch, tmp_path):
    files, prefix = _own_code_setups()[request.param]
    folder = tmp_path / "lonely_folder"
    folder.mkdir()
    for rel, body in files.items():
        (folder / rel).parent.mkdir(exist_ok=True)
        (folder / rel).write_text(body, encoding="utf-8")
    for key in ("CODE_GRAPH_PROJECT", "PROJECT_NAME", cga.ACCESS_LIST_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(folder))
    return folder, prefix


@pytest.mark.parametrize("argv", [
    ["structure", "callers", "run", "--hook-format", "--with-symbols", "run"],
    ["structure", "callers", "run"], ["search", "run it"]])
def test_a_project_reaches_its_own_code_without_hub_or_env(cli, bare_session, monkeypatch, argv):
    """What the injection hooks run (the first argv) and a plain terminal."""
    mod, client = cli
    folder, prefix = bare_session
    for key in ("CODE_GRAPH_PROJECT", cga.ACCESS_LIST_ENV):  # the `cli` fixture sets them
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(mod, "_calling_project_root", lambda: folder)
    monkeypatch.setattr(mod, "_HOOK_BATCHES", {})
    assert mod.main(argv) == 0
    assert _prefixes(client) == {prefix}


def test_the_mcp_reaches_its_own_code_without_hub_or_env(mcp, bare_session, monkeypatch):
    _folder, prefix = bare_session
    monkeypatch.setattr(srv, "CODE_GRAPH_PROJECT", "")
    monkeypatch.delenv(cga.ACCESS_LIST_ENV, raising=False)
    assert _search()["success"] is True
    assert _structure("callers", "a.run")["success"] is True
    assert _prefixes(mcp) == {prefix}


def test_cli_says_when_its_own_project_is_unknown(cli, monkeypatch, capsys):
    mod, client = cli
    for key in ("CODE_GRAPH_PROJECT", "PROJECT_NAME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("vco_lib.codegraph_project_prefix.resolve_codegraph_prefix",
                        lambda *_a, **_k: "")
    assert mod.main(["search", "run it"]) == 0
    assert _prefixes(client) == {"Peer"}
    assert "NOT searched" in capsys.readouterr().err
    assert mod.main(["search", "run it", "--project", "Peer"]) == 0
    assert "NOT searched" not in capsys.readouterr().err
