# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: asking for ``Svc.valueOf`` answers with EVERY overload.

Overloads are stored as ``Svc.valueOf``, ``Svc.valueOf#2``, … An exact lookup
compared the stored name with the typed one, so it found only the first. Both
surfaces (the MCP tool and the CLI, with its hook format) are driven here over
one in-memory graph with Weaviate's word tokenization.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
for _p in (REPO / "templates" / "scripts", REPO / "claude_mcp_servers", REPO):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import weaviate_mcp.server as srv  # noqa: E402

from tests.test_v02113_hook_code_lookups import APP, _Filter as _Words  # noqa: E402
from vco_lib import codegraph_access as cga  # noqa: E402
from vco_lib import codegraph_config_query as ccq  # noqa: E402
from vco_lib.codegraph_lookup import code_identity_rows, overload_rows  # noqa: E402


class _Filter(_Words):
    """Plus the by-reference clause; a row names its source in ``_src``."""

    @classmethod
    def by_ref(cls, _name):
        return SimpleNamespace(by_id=lambda: SimpleNamespace(
            equal=lambda u: cls(lambda p: p.get("_src") == u),
            contains_any=lambda us: cls(lambda p: p.get("_src") in us)))

    def __and__(self, other):
        return _Filter(lambda p: self.test(p) and other.test(p), self.prop)


class _Coll:
    def __init__(self, name, rows):
        self.name, self.rows, self.query = name, rows, self

    def fetch_objects(self, filters=None, limit=100, offset=0, **_kw):
        hits = [r for r in self.rows if filters is None or filters.test(r.properties)]
        return SimpleNamespace(objects=hits[offset:offset + limit])

    def fetch_object_by_id(self, uuid, **_kw):
        return next((r for r in self.rows if r.uuid == str(uuid)), None)


class _Client:
    def __init__(self, **classes):
        self.classes, self.collections = classes, self

    def get(self, name):
        return _Coll(name, self.classes.get(name.split("_", 1)[1], []))


def _row(full_name, path="src/svc.ts", *, line=1, chunk=0, refs=None, **props):
    bare = full_name.partition("#")[0]
    return SimpleNamespace(
        uuid=f"{path}:{full_name}:{chunk}",
        references={k: SimpleNamespace(objects=v) for k, v in (refs or {}).items()} or None,
        properties={"full_name": full_name, "name": bare.rpartition(".")[2],
                    "file_path": path, "start_line": line, "language": "typescript",
                    "chunk_num": chunk, "project": "Mine", "project_source": APP,
                    "signature": f"sig {full_name}", "call_names": [], **props})


V1 = _row("svc.Svc.valueOf", line=1)
SAVE = _row("db.save", "src/db.ts")
V2 = _row("svc.Svc.valueOf#2", line=5, refs={"calls": [SAVE]})
V3 = _row("svc.Svc.valueOf#3", line=9)
USE = _row("app.use", "src/app.ts", call_names=["valueOf"], refs={"calls": [V2]})
FUNCTIONS = [
    # Weaviate returns them in no useful order; the chunks of the third
    # overload alone would fill the hook's five rows.
    V3, *[_row("svc.Svc.valueOf#3", line=9, chunk=n) for n in range(1, 7)], V2, V1,
    _row("svc.Svc.valueOfAll", line=20),
    _row("svc.Svc.valueOf.extra", line=30),
    _row("svc.Svc.valueOf#2", "other/svc.ts", line=2),
    _row("n.B.Opts.run", "src/n.rs", line=10), _row("n.A.Opts.run", "src/n.rs", line=5),
    SAVE, _row("app.first", "src/app.ts", call_names=["valueOf"]), USE,
]
BASE_A, BASE_B = _row("m.A"), _row("m.B")
CLASSES = [
    _row("m.Cfg#2", "src/m.rs", line=8, methods=["load"], composes=["Two"],
         refs={"extends": [BASE_B]}),
    _row("m.Cfg", "src/m.rs", line=2, methods=["open"], composes=["One"],
         refs={"extends": [BASE_A]}),
    # Two nested classes that were both stored as `n.Opts` until v0.2.113, the
    # one of another module, and longer names of the same words.
    _row("n.sub.Opts", "src/n/sub.rs", methods=["other"]),
    _row("n.B.Opts", "src/n.rs", line=9, methods=["load"], composes=["Two"],
         refs={"extends": [BASE_B]}),
    _row("n.A.Opts", "src/n.rs", line=3, methods=["open"], composes=["One"],
         refs={"extends": [BASE_A]}),
    _row("n.A.Opts.Item", "src/n.rs", line=4, methods=["item"]),
]
LINKS = [
    SimpleNamespace(uuid=f"ix{i}", references=None, properties={
        "interaction_type": kind, "endpoint": f"/{i}", "protocol": "http", "_src": src.uuid})
    for i, (src, kind) in enumerate(
        [(V1, "http_call"), (V2, "http_call"), (V3, "http_call"), (SAVE, "http_call"),
         (V2, ccq.INTERACTION_TYPE)])]


@pytest.fixture
def client(monkeypatch):
    client = _Client(CodeFunction=FUNCTIONS, CodeClass=CLASSES, CodeInteraction=LINKS)
    monkeypatch.setattr(srv, "Filter", _Filter)
    monkeypatch.setattr(srv, "get_weaviate_client", lambda: client)
    monkeypatch.setattr(srv, "CODE_GRAPH_PROJECT", "Mine")
    monkeypatch.setattr(srv, "_try_resolve_project_config", lambda: None)
    monkeypatch.setattr(srv, "_emit_code_structure_telemetry", lambda **_k: None)
    monkeypatch.setenv(cga.ACCESS_LIST_ENV, "")
    return client


@pytest.fixture
def cli(monkeypatch, client):
    mod = importlib.import_module("query_code_graph")
    monkeypatch.setattr(mod, "Filter", _Filter)
    monkeypatch.setattr(mod, "_calling_project_root", lambda: APP)
    q = mod.CodeGraphQuery(project="Mine")
    q.client = client
    return q


def _ask(query_type, target):
    return json.loads(getattr(srv.query_code_structure, "fn", srv.query_code_structure)(
        query_type, target))


def _defs(answer):
    return [(d["full_name"], d["file_path"]) for d in answer.get("definitions", [])]


VALUE_OF = [(f"svc.Svc.valueOf{n}", "src/svc.ts") for n in ("", "#2", "#3")]
CFG = [("m.Cfg", "src/m.rs"), ("m.Cfg#2", "src/m.rs")]


# ─── the shared rule ──────────────────────────────────────────────────────


def _identity(target):
    return code_identity_rows(_Coll("f", FUNCTIONS), "full_name", target, "Mine",
                              filter_cls=_Filter, tolerant_limit=8)


def test_a_plain_name_is_every_overload_and_a_numbered_one_is_itself():
    names = [r.properties["full_name"] for r in _identity("svc.Svc.valueOf")]
    assert names[0] == "svc.Svc.valueOf"
    assert set(names) == {n for n, _p in VALUE_OF}
    assert {r.properties["full_name"] for r in _identity("svc.Svc.valueOf#2")} == {
        "svc.Svc.valueOf#2"}


def test_overloads_are_one_row_each_of_one_file_in_source_order():
    assert overload_rows(_identity("svc.Svc.valueOf")) == [V1, V2, V3]
    assert overload_rows([]) == []
    # A tolerant answer holds other entities: they are not overloads.
    assert overload_rows([V1, SAVE]) == [V1]


# ─── MCP ──────────────────────────────────────────────────────────────────


def test_mcp_callers_name_every_overload(client):
    answer = _ask("callers", "svc.Svc.valueOf")
    assert {r["full_name"] for r in answer["results"]} == {"app.first", "app.use"}
    assert _defs(answer) == VALUE_OF
    assert answer["definitions"][1]["signature"] == "sig svc.Svc.valueOf#2"
    assert "which overload" in answer["overloads_note"]
    one = _ask("callers", "svc.Svc.valueOf#2")
    assert one["count"] == 2 and "definitions" not in one
    assert "definitions" not in _ask("callers", "db.save")


@pytest.mark.parametrize("query_type, key, first, second", [
    ("methods", "name", "open", "load"),
    ("extends", "full_name", "m.A", "m.B"),
    ("composes", "composed_class", "One", "Two"),
])
def test_mcp_class_twins_all_answer(client, query_type, key, first, second):
    answer = _ask(query_type, "m.Cfg")
    assert [(r[key], r["class"]) for r in answer["results"]] == [
        (first, "m.Cfg"), (second, "m.Cfg#2")]
    assert _defs(answer) == CFG
    only = _ask(query_type, "m.Cfg#2")
    assert [r[key] for r in only["results"]] == [second]
    assert "class" not in only["results"][0] and "definitions" not in only


@pytest.mark.parametrize("query_type, key, first, second", [
    ("methods", "name", "open", "load"),
    ("extends", "full_name", "m.A", "m.B"),
    ("composes", "composed_class", "One", "Two"),
])
def test_the_name_two_nested_twins_shared_answers_with_both(client, query_type, key, first, second):
    answer = _ask(query_type, "n.Opts")
    assert [(r[key], r["class"]) for r in answer["results"]] == [
        (first, "n.A.Opts"), (second, "n.B.Opts")]
    assert _defs(answer) == [("n.A.Opts", "src/n.rs"), ("n.B.Opts", "src/n.rs")]
    # Its own name still answers alone, whoever else it is a former name of.
    assert "definitions" not in _ask(query_type, "n.A.Opts")


def test_the_shared_name_of_the_twins_methods_answers_with_both(client):
    assert _defs(_ask("callers", "n.Opts.run")) == [
        ("n.A.Opts.run", "src/n.rs"), ("n.B.Opts.run", "src/n.rs")]


def test_mcp_interactions_and_config_of_cover_every_overload(client):
    answer = _ask("interactions", "svc.Svc.valueOf")
    assert {r["endpoint"] for r in answer["results"]} >= {"/0", "/1", "/2"}
    assert "/3" not in {r["endpoint"] for r in answer["results"]}
    assert _defs(answer) == VALUE_OF
    assert _ask("config_of", "svc.Svc.valueOf")["count"] == 1


def test_mcp_path_starts_from_and_ends_at_any_overload(client):
    start = _ask("path", "svc.Svc.valueOf->db.save")
    assert [r["full_name"] for r in start["results"]] == ["svc.Svc.valueOf#2", "db.save"]
    end = _ask("path", "app.use->svc.Svc.valueOf")
    assert [r["full_name"] for r in end["results"]] == ["app.use", "svc.Svc.valueOf#2"]


# ─── CLI + hooks ──────────────────────────────────────────────────────────


def test_cli_callers_show_the_overloads_and_the_edge_to_any_of_them(cli, capsys):
    cli.query_structure("callers", "svc.Svc.valueOf")
    out = capsys.readouterr().out
    assert "src/svc.ts:1" in out and "src/svc.ts:5" in out and "src/svc.ts:9" in out
    assert "app.use  [call edge]" in out and "app.first\n" in out
    # The edge names one overload; asked for another, it still says who calls.
    cli.query_structure("callers", "svc.Svc.valueOf#3")
    out = capsys.readouterr().out
    assert "app.use  [call edge]" in out and "overloads" not in out
    cli.query_structure("callers", "svc.Svc.valueOf#9")
    assert "not found" in capsys.readouterr().out


@pytest.mark.parametrize("query_type, first, second", [
    ("methods", "open", "load"), ("extends", "m.A", "m.B")])
def test_cli_class_twins_all_answer(cli, capsys, query_type, first, second):
    cli.query_structure(query_type, "m.Cfg")
    out = capsys.readouterr().out
    assert out.index("'m.Cfg'") < out.index(f"- {first}") < out.index("'m.Cfg#2'") \
        < out.index(f"- {second}")
    cli.query_structure(query_type, "m.Cfg", hook_format=True)
    rows = capsys.readouterr().out.splitlines()
    assert [r.split(" | ")[0] for r in rows] == ["CODE: m.Cfg", "CODE: m.Cfg#2"]


def test_cli_shows_both_twins_of_a_former_shared_name(cli, capsys):
    cli.query_structure("methods", "n.Opts")
    out = capsys.readouterr().out
    assert out.index("'n.A.Opts'") < out.index("- open") < out.index("'n.B.Opts'") \
        < out.index("- load")
    cli.query_structure("callers", "n.Opts.run")
    out = capsys.readouterr().out
    assert "n.A.Opts.run  (src/n.rs:5)" in out and "n.B.Opts.run  (src/n.rs:10)" in out


def test_cli_interactions_cover_every_overload(cli, capsys):
    cli.query_structure("interactions", "svc.Svc.valueOf")
    out = capsys.readouterr().out
    assert "/0" in out and "/1" in out and "/2" in out and "/3" not in out


@pytest.mark.parametrize("symbol", ["valueOf", "Svc.valueOf", "svc.Svc.valueOf"])
def test_the_hook_shows_every_overload_with_its_callers(cli, symbol):
    block = cli.hook_callers([symbol], source_file=f"{APP}/src/svc.ts")[symbol]
    rows = block.splitlines()
    assert [r.split(" | ")[0] for r in rows] == [f"CODE: {n}" for n, _p in VALUE_OF]
    for row, line in zip(rows, (1, 5, 9)):
        assert f"def src/svc.ts:{line} " in row
        assert row.index("app.use@") < row.index("app.first@")  # the edge first


# ─── several granted projects, own one unknown ────────────────────────────


def test_the_answer_says_which_project_the_follow_up_reads_use():
    peers = cga.readable_projects("", ["A", "B"], str)
    said = cga.own_project_missing("", peers, first_only="Callers are read from")
    assert "A, B" in said and "Callers are read from the first one only ('A')" in said
    assert "Callers" not in cga.own_project_missing("", peers[:1], first_only="Callers")
    assert cga.own_project_missing("A", peers[:1], first_only="Callers") == ""


@pytest.mark.parametrize("command", ["search", "structure"])
def test_the_cli_says_it_too(cli, monkeypatch, capsys, command):
    mod = importlib.import_module("query_code_graph")
    for key in ("CODE_GRAPH_PROJECT", "PROJECT_NAME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(cga.ACCESS_LIST_ENV, "A,B")
    monkeypatch.setattr("vco_lib.codegraph_project_prefix.resolve_codegraph_prefix",
                        lambda *_a, **_k: "")
    assert mod._readable_scope(None, command) == ("A", ["B"])
    err = capsys.readouterr().err
    assert "NOT searched" in err
    # A search reads every granted project, neighbours included.
    assert ("This command reads the first one only ('A')" in err) == (command == "structure")


# ─── neighbours of a result come from its own project ─────────────────────


class _Declared(_Coll):
    """A class that says which properties it has, as Weaviate does."""

    def __init__(self, name, rows, props):
        super().__init__(name, rows)
        self.config = SimpleNamespace(get=lambda **_k: SimpleNamespace(
            properties=[SimpleNamespace(name=p) for p in props]))

    def near_vector(self, limit=10, filters=None, **_kw):
        hits = [r for r in self.rows if r.properties.get("_hit")]
        return SimpleNamespace(objects=[SimpleNamespace(
            uuid=r.uuid, properties=r.properties, references=None, vector={},
            metadata=SimpleNamespace(distance=0.1, score=None)) for r in hits[:limit]])


class _TwoProjects:
    """Mine and Peer hold a file of the same path, and same-named functions."""

    def __init__(self, access=True):
        self.collections, self.classes = self, {}
        for who, hit in (("Mine", False), ("Peer", True)):
            def fn(name, *, who=who, **kw):
                row = _row(name, "src/main.py", **kw)
                row.uuid = f"{who}:{row.uuid}"
                row.properties.update(project=who, function_body=f"body {who} {name}")
                return row

            helper = fn(f"main.{who.lower()}_helper", line=2)
            secret = fn("main.secret", line=3, cross_project_access=[])
            rows = [fn("main.run", line=1, refs={"calls": [helper, secret]}, _hit=hit,
                       total_chunks=3),
                    *[fn("main.run", chunk=n, total_chunks=3) for n in (1, 2)],
                    helper, secret]
            for r in rows[1:3]:
                r.properties["function_body"] = f"tail {who}"
            self.classes[f"{who}_CodeFunction"] = rows
            self.classes[f"{who}_CodeInteraction"] = [SimpleNamespace(
                uuid=f"{who}-ix", references=None, properties={
                    "interaction_type": "http_call", "endpoint": f"/{who}",
                    "_src": rows[0].uuid, "project": who})]
        self.props = ["full_name"] + (["cross_project_access"] if access else [])

    def get(self, name):
        return _Declared(name, self.classes.get(name, []), self.props)

    def close(self):
        pass


@pytest.fixture
def two(monkeypatch, client):
    async def _embed(_q):
        return [0.0] * 4

    graph = _TwoProjects()
    monkeypatch.setattr(srv, "get_weaviate_client", lambda: graph)
    monkeypatch.setattr(srv, "get_code_query_embedding", _embed)
    monkeypatch.setattr(srv, "_active_code_query_slot", lambda: "codesage_embed")
    monkeypatch.setattr(srv, "_get_embedding_service", lambda: None)
    monkeypatch.setattr(srv, "_emit_code_retrieval_telemetry", lambda **_k: None)
    monkeypatch.setenv(cga.ACCESS_LIST_ENV, "Peer")
    return graph


def _search(**kw):
    import asyncio

    search = getattr(srv.search_code_graph, "fn", srv.search_code_graph)
    return json.loads(asyncio.run(search("run it", scope="code", **kw)))["results"]


def test_mcp_neighbours_of_a_peers_result_are_the_peers(two):
    text = json.dumps(_search(expand_hops=1))
    assert "body Peer main.run" in text and "tail Peer" in text
    assert "main.peer_helper" in text and "/Peer" in text
    assert "mine_helper" not in text and "tail Mine" not in text and "/Mine" not in text
    # What the peer keeps to itself is no neighbour either.
    assert "main.secret" not in text


def test_mcp_siblings_of_a_peers_result_are_the_peers(two, monkeypatch):
    rank = srv._format_code_result_by_rank
    monkeypatch.setattr(srv, "_format_code_result_by_rank",
                        lambda *a, **k: rank(*a, **{**k, "detail": "auto"}))
    names = [s["full_name"] for s in _search(detail="titles")[0]["siblings"]]
    assert "main.peer_helper" in names
    assert "main.mine_helper" not in names and "main.secret" not in names


def test_a_class_that_cannot_say_its_properties_gives_no_neighbours(two, monkeypatch):
    def broken(**_k):
        raise RuntimeError("schema unreadable")

    get = two.get

    def get_broken(name):
        coll = get(name)
        coll.config = SimpleNamespace(get=broken)
        return coll

    monkeypatch.setattr(two, "get", get_broken)
    text = json.dumps(_search(expand_hops=1))
    assert "body Peer main.run" in text and "helper" not in text


def test_neighbours_need_no_access_property(two):
    two.props = ["full_name"]
    assert "main.peer_helper" in json.dumps(_search(expand_hops=1))


@pytest.mark.parametrize("detail", ["auto", "titles"])
def test_cli_neighbours_of_a_peers_result_are_the_peers(two, cli, monkeypatch, capsys, detail):
    mod = importlib.import_module("query_code_graph")
    for name, value in (("generate_code_embedding", lambda _t: [0.0] * 4),
                        ("_active_code_vector_slot", lambda: "codesage_embed"),
                        ("_get_or_create_embedding_service", lambda: None)):
        monkeypatch.setattr(mod, name, value)
    if detail == "titles":
        rank = mod._format_code_result_by_rank
        monkeypatch.setattr(mod, "_format_code_result_by_rank",
                            lambda *a, **k: rank(*a, **{**k, "detail": "auto"}))
    cli.client, cli.peers = two, ["Peer"]
    seen = []
    monkeypatch.setattr(cli, "_print_code_result", lambda r, **_k: seen.append(r))
    cli.search_by_concept("run it", "CodeFunction", 5, detail)
    text = json.dumps(seen)
    assert ("tail Peer" if detail == "auto" else "main.peer_helper") in text
    assert "Mine" not in text and "mine_helper" not in text and "main.secret" not in text


# ─── the hook's cap is said ───────────────────────────────────────────────


def test_the_hook_says_how_many_overloads_it_leaves_out(cli, client):
    client.classes["CodeFunction"] = [
        _row("svc.Svc.of" + (f"#{n}" if n > 1 else ""), line=n) for n in range(1, 9)]
    rows = cli.hook_callers(["Svc.of"], source_file=f"{APP}/src/svc.ts")["Svc.of"].splitlines()
    assert len(rows) == 5
    assert "| +3 more of this name | src=" in rows[-1]
    assert not any("more of this name" in r for r in rows[:-1])


def test_a_capped_class_block_says_it_too(cli, client, capsys):
    client.classes["CodeClass"] = [
        _row("m.P" + (f"#{n}" if n > 1 else ""), "m.cs", methods=["a"]) for n in range(1, 8)]
    cli.query_structure("methods", "m.P", hook_format=True)
    rows = capsys.readouterr().out.splitlines()
    assert len(rows) == 5 and "+2 more of this name" in rows[-1]
