# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 — the code-graph lookups behind the injection hooks.

A-034 (cost): one router run looked up each symbol with its own client and
about six reads, paging through every row whose name shared a token. Now: one
client, one read for the definitions, one for the callers, three pages at most.

A-035 (exactness): a bare ``main`` / ``run`` was answered with same-named
functions of other files. A symbol is resolved by its qualified name or by the
file the surface is about; ``main`` and dunders are looked up only qualified;
a ``grep`` that filters a program's output names no symbol.
"""
from __future__ import annotations

import importlib
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
for _p in (REPO / "claude_mcp_servers" / "scripts", REPO / "templates" / "scripts",
           REPO / "claude_mcp_servers", REPO):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import hook_context_router as router  # noqa: E402  # pyright: ignore[reportMissingImports]

from vco_lib.inject_intent import (  # noqa: E402
    INTENT_MECHANICAL, INTENT_SEARCH, classify_bash, edit_enclosing_symbols,
    file_pub_symbols, is_lookup_symbol,
)

APP = "/proj/app"
MIRROR = "/proj/mirror"


def _tokens(value) -> set:
    return set(re.findall(r"[^\W_]+", str(value or "").lower()))


class _Filter:
    """The two operators the hook reads use, with Weaviate's tokenization."""

    def __init__(self, test, prop=""):
        self.test, self.prop = test, prop

    @classmethod
    def by_property(cls, prop):
        def has(value):
            def test(props):
                have = props.get(prop)
                values = have if isinstance(have, list) else [have]
                return any(_tokens(value) <= _tokens(v) for v in values)
            return test
        return SimpleNamespace(
            equal=lambda v: cls(has(v), prop),
            contains_any=lambda vs: cls(lambda p: any(has(v)(p) for v in vs), prop))

    def __and__(self, other):
        return _Filter(lambda p: self.test(p) and other.test(p), self.prop)


class _Graph:
    """A CodeFunction class that counts connections and reads."""

    def __init__(self, rows):
        self.rows, self.reads, self.clients = rows, [], 0
        self.name, self.query, self.collections = "Mine_CodeFunction", self, self
        self.fail = False

    def get(self, _name):
        return self

    def close(self):
        pass

    def fetch_objects(self, filters, limit, offset=0, **_kw):
        self.reads.append((filters.prop, limit, offset))
        if self.fail:
            raise RuntimeError("weaviate went away")
        hits = [r for r in self.rows if filters.test(r.properties)]
        return SimpleNamespace(objects=hits[offset:offset + limit])


def _fn(full_name, path, *, calls=(), source=APP, line=1):
    return SimpleNamespace(uuid=f"{source}:{full_name}", references=None, properties={
        "full_name": full_name, "name": full_name.rpartition(".")[2], "file_path": path,
        "start_line": line, "language": "python", "chunk_num": 0,
        "project_source": source, "call_names": list(calls)})


@pytest.fixture
def cli(monkeypatch):
    mod = importlib.import_module("query_code_graph")
    monkeypatch.setattr(mod, "Filter", _Filter)
    monkeypatch.setattr(mod, "_calling_project_root", lambda: APP)
    monkeypatch.setattr(mod, "_HOOK_BATCHES", {})
    monkeypatch.setenv("CODE_GRAPH_PROJECT", "Mine")
    return mod


def _connect(cli, monkeypatch, graph):
    def connect(self):
        graph.clients += 1
        self.client = graph
        return True
    monkeypatch.setattr(cli.CodeGraphQuery, "connect", connect)
    return graph


def _ask(cli, graph, symbols, **kw):
    q = cli.CodeGraphQuery(project="Mine")
    q.client = graph
    return q.hook_callers(symbols, **kw)


# ─── cost ─────────────────────────────────────────────────────────────────


def test_five_symbols_of_one_read_cost_one_client_and_two_reads(cli, monkeypatch, tmp_path):
    """The whole router path. Before: five clients (three handshake requests
    each) and three to six reads per symbol."""
    names = ["alpha", "beta", "gamma", "delta", "omega"]
    graph = _connect(cli, monkeypatch, _Graph(
        [_fn(f"mod.{n}", "src/mod.py", line=i) for i, n in enumerate(names)]
        + [_fn(f"use.call_{n}", "src/use.py", calls=[n]) for n in names]))
    monkeypatch.setattr(router._hds, "_load_cg_module", lambda _p: cli)
    monkeypatch.setattr(router, "_query_slot", lambda: __import__("contextlib").nullcontext(True))
    plan = router._Plan()
    plan.cg_profile = "read_code"
    plan.cg_symbols = [(n, f"{APP}/src/mod.py") for n in names]

    _kg, text = router._run_legs(plan, "s", "p", str(tmp_path), "", time.monotonic() + 30)

    assert graph.clients == 1
    assert [prop for prop, _l, _o in graph.reads] == ["name", "call_names"]
    lines = text.splitlines()
    assert [ln.split(" | ")[0] for ln in lines] == [f"CODE: mod.{n}" for n in names]
    for n, line in zip(names, lines):
        assert re.search(r"callers: (.*?) \|", line).group(1) == f"use.call_{n}@src/use.py:1"


def test_a_common_name_reads_a_bounded_number_of_pages(cli):
    graph = _Graph([_fn(f"m{i}.run_all", f"src/m{i}.py") for i in range(2000)]
                   + [_fn("last.run", "src/last.py")])
    # "run" matches every `run_all` row: the only real one is out of reach, so
    # nothing is claimed.
    assert _ask(cli, graph, ["run"]) == {"run": ""}
    assert len(graph.reads) == cli.HOOK_MAX_PAGES


def test_a_failed_read_is_tried_once_and_is_an_error_for_every_symbol(cli, monkeypatch, capsys):
    graph = _connect(cli, monkeypatch, _Graph([]))
    graph.fail = True
    argv = ["--hook-format", "--with-symbols", "one,two"]
    assert cli.main(["structure", "callers", "one", *argv]) == 1
    assert cli.main(["structure", "callers", "two", *argv]) == 1
    assert (graph.clients, len(graph.reads)) == (1, 1)
    assert capsys.readouterr().out == ""


def test_a_much_called_name_does_not_hide_anothers_callers(cli):
    graph = _Graph([_fn("a.busy", "src/a.py"), _fn("a.rare", "src/a.py")]
                   + [_fn(f"u{i}.f", f"src/u{i}.py", calls=["busy"]) for i in range(300)]
                   + [_fn("z.last", "src/z.py", calls=["rare"])])
    blocks = _ask(cli, graph, ["busy", "rare"], source_file=f"{APP}/src/a.py")
    assert "callers: z.last@src/z.py:1" in blocks["rare"]
    assert "(+" in blocks["busy"]


# ─── exactness ────────────────────────────────────────────────────────────


def test_a_symbol_is_resolved_in_the_file_it_was_read_from(cli):
    graph = _Graph([_fn("other.load", "src/other.py"), _fn("mod.load", "src/mod.py"),
                    _fn("mirror.load", "src/mod.py", source=MIRROR)])
    block = _ask(cli, graph, ["load"], source_file=f"{APP}/src/mod.py")["load"]
    assert [ln.split(" | ")[0] for ln in block.splitlines()] == ["CODE: mod.load"]


def test_an_ambiguous_bare_name_injects_nothing(cli):
    graph = _Graph([_fn("a.load", "src/a.py"), _fn("b.load", "src/b.py")])
    assert _ask(cli, graph, ["load", "a.load"], source_file=f"{APP}/src/new.py") == {
        "load": "", "a.load": _ask(cli, graph, ["a.load"])["a.load"]}


def test_a_qualified_suffix_names_one_function(cli):
    graph = _Graph([_fn("net.Client.send", "src/net.py"), _fn("ui.Form.send", "src/ui.py")])
    assert "CODE: net.Client.send |" in _ask(cli, graph, ["Client.send"])["Client.send"]


def test_a_longer_name_that_contains_the_symbol_is_not_a_caller(cli):
    graph = _Graph([_fn("a.run", "src/a.py"), _fn("b.x", "src/b.py", calls=["run_all"]),
                    _fn("c.y", "src/c.py", calls=["run"])])
    assert "callers: c.y@src/c.py:1 |" in _ask(cli, graph, ["run"])["run"]


def test_a_name_without_letters_is_not_searched(cli):
    graph = _Graph([_fn("a.ok", "src/a.py")])
    assert _ask(cli, graph, ["_"]) == {"_": ""}
    assert graph.reads == []


@pytest.mark.parametrize("name, ok", [
    ("main", False), ("__init__", False), ("_", False), ("", False),
    ("Client.__init__", True), ("cli::main", True), ("_private", True), ("domain", True)])
def test_main_and_dunders_are_looked_up_only_qualified(name, ok):
    assert is_lookup_symbol(name) is ok


def test_files_and_edits_do_not_offer_main_or_dunders(tmp_path):
    src = tmp_path / "m.py"
    src.write_text("def main():\n    pass\n\nclass Box:\n    def __init__(self):\n"
                   "        self.x = 1\n\ndef work():\n    return 2\n", encoding="utf-8")
    assert file_pub_symbols(str(src)) == ["Box", "work"]
    assert edit_enclosing_symbols(str(src), "self.x = 1") == ["Box"]


@pytest.mark.parametrize("command, symbols", [
    ("python -m pytest -q | grep validate_token", ()),
    ("git log --oneline | grep validate_token", ()),
    ("ls src | rg validate_token | head -3", ()),
    ("cat src/app.py | grep validate_token", ("validate_token",)),
    ("git show HEAD:src/app.py | grep validate_token", ("validate_token",)),
    ("find . -name '*.py' | xargs grep validate_token", ("validate_token",)),
    ("grep -rn validate_token src/", ("validate_token",)),
    ("make | tail -3; grep -rn validate_token src/", ("validate_token",)),
])
def test_a_grep_that_filters_output_names_no_symbol(command, symbols):
    intent = classify_bash(command)
    assert intent.symbols == symbols
    if symbols:
        assert intent.intent in (INTENT_SEARCH,)
    else:
        assert intent.intent in (INTENT_MECHANICAL, "READ")


def test_the_router_uses_its_own_checkouts_lookup_script(monkeypatch):
    """A project's copy is as old as its last bundle update."""
    monkeypatch.delenv("VCO_CG_SCRIPT", raising=False)
    assert router._resolve_cg_script() == REPO / "templates" / "scripts" / "query_code_graph.py"
