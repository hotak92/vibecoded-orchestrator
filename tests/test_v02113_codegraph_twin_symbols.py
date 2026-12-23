# ruff: noqa: F811 — the imported pytest fixtures are used as parameters
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: two symbols with the same name in ONE file are two rows with two
names — for the store AND for every reader, which identifies a symbol by
``(file_path, full_name)``.
"""
from __future__ import annotations

import textwrap
import types
from pathlib import Path

import pytest

from tests._codegraph_truth_harness import treesitter_available
from tests.test_v0292_reindex_analyzer_gate import (  # noqa: F401 — fixtures
    World,
    analyzer_mod,
    world,
)
from vco_lib import codegraph_guards as guards
from vco_lib import codegraph_references as refs
from vco_lib.codegraph_entities import KIND_CLASS, CodeEntity


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")


def _names(world: World, suffix: str) -> list:
    return sorted(r.properties["full_name"] for r in world.collection(suffix).rows.values())


def _ids(world: World, suffix: str) -> dict:
    return {r.properties["full_name"]: u for u, r in world.collection(suffix).rows.items()}


def _needs(lang: str) -> None:
    if not treesitter_available(lang):
        pytest.fail(f"tree-sitter grammar for {lang} missing — CI env regression")


MODELS = """
    class User:
        class Config:
            frozen = True

            def validate(self):
                return 1


    class Order:
        class Config:
            frozen = False

            def validate(self):
                return 2

            def only_here(self):
                return self.validate()
"""


def test_nested_types_get_their_qualified_name(world, tmp_path):
    _write(tmp_path, "models.py", MODELS)
    world.walk(tmp_path)
    assert _names(world, "CodeClass") == [
        "models.Order", "models.Order.Config", "models.User", "models.User.Config"]
    assert _names(world, "CodeFunction") == [
        # `only_here` has no twin: it keeps today's name and id.
        "models.Config.only_here",
        "models.Order.Config.validate", "models.User.Config.validate"]


def test_a_symbol_without_a_twin_keeps_its_id(world, analyzer_mod, tmp_path):
    _write(tmp_path, "models.py", MODELS)
    world.walk(tmp_path)
    source = tmp_path.as_posix()
    for suffix, name in (("CodeClass", "models.User"),
                         ("CodeFunction", "models.Config.only_here")):
        assert _ids(world, suffix)[name] == analyzer_mod._deterministic_uuid(
            world.project, "models.py", name, project_source=source)


def test_ids_survive_edits_elsewhere_and_a_second_walk_embeds_nothing(world, tmp_path):
    _write(tmp_path, "models.py", MODELS)
    world.walk(tmp_path)
    before = {s: _ids(world, s) for s in ("CodeClass", "CodeFunction")}
    assert world.walk(tmp_path, force_rewalk=True) == 0

    # New lines above, and a third `Config` BEFORE the two others.
    added = """
        import os


        class Early:
            class Config:
                pass
    """
    _write(tmp_path, "models.py", textwrap.dedent(added) + "\n\n" + textwrap.dedent(MODELS))
    world.walk(tmp_path)
    for suffix, ids in before.items():
        after = _ids(world, suffix)
        assert {n: after.get(n) for n in ids} == ids


@pytest.mark.parametrize("lang,rel,source,classes,functions", [
    ("java", "Svc.java", """
        class Svc {
          static class A {
            static class Builder {
              int build() { return 1; }
            }
          }
          static class B {
            static class Builder {
              int build() { return 2; }
            }
          }
          static Svc valueOf(int x) { return null; }
          static Svc valueOf(long x) { return null; }
        }
     """, ["Svc", "Svc.A", "Svc.A.Builder", "Svc.B", "Svc.B.Builder"],
     ["Svc.A.Builder.build", "Svc.B.Builder.build", "Svc.valueOf", "Svc.valueOf#2"]),
    ("csharp", "svc.cs", """
        namespace N {
          class A {
            class Config {
              void Run() { }
            }
          }
          class B {
            class Config {
              void Run() { }
            }
          }
        }
     """, ["N.A", "N.A.Config", "N.B", "N.B.Config"],
     ["N.A.Config.Run", "N.B.Config.Run"]),
    ("rust", "secrets.rs", """
        struct A;
        struct B;
        impl Drop for A {
            fn drop(&mut self) { one(); }
        }
        impl Drop for B {
            fn drop(&mut self) { two(); }
        }
        #[cfg(unix)]
        fn home() -> i32 { 1 }
        #[cfg(windows)]
        fn home() -> i32 { 2 }
     """, ["secrets.A", "secrets.B"],
     ["secrets.A.drop", "secrets.B.drop", "secrets.home", "secrets.home#2"]),
])
def test_other_languages(world, tmp_path, lang, rel, source, classes, functions):
    _needs(lang)
    _write(tmp_path, rel, source)
    world.walk(tmp_path)
    if lang == "java":  # a Java class outside a package carries no file prefix
        classes = [c.removeprefix("Svc.") if c in ("Svc.A", "Svc.B") else c for c in classes]
    assert _names(world, "CodeClass") == sorted(classes)
    assert _names(world, "CodeFunction") == sorted(functions)


def test_a_twin_never_takes_the_name_of_a_symbol_that_has_none():
    def ent(kind, name, full, start, end):
        return CodeEntity(kind=kind, name=name, full_name=full, start_line=start, end_line=end)

    entities = [
        ent(KIND_CLASS, "A", "m.A", 1, 9),
        ent(KIND_CLASS, "C", "m.C", 2, 3),
        ent(KIND_CLASS, "C", "m.C", 20, 21),
        ent(KIND_CLASS, "C", "m.A.C", 30, 31),
    ]
    assert guards.file_entity_identities(entities) == [None, "m.A.C#2", None, None]


def test_every_reader_strips_the_twin_number():
    from weaviate_mcp import code_ranking, server

    assert guards.symbol_leaf("svc.Svc.valueOf#2") == "valueOf"
    assert server._caller_match_terms("svc.Svc.valueOf#2") == ["svc.Svc.valueOf#2", "valueOf"]
    assert code_ranking._leaf("svc.Svc.valueOf#2") == "valueOf"
    assert refs.build_short_name_index(["svc.f", "svc.f#2"]) == {"f": ["svc.f", "svc.f#2"]}


def test_a_call_resolves_to_the_nearest_enclosing_scope():
    cache = {"other.helper": "far", "m.helper": "near",
             "m.A.Config.run": "a", "m.B.Config.run": "b"}
    index = refs.build_short_name_index(cache)

    def resolve(call, caller):
        return refs.resolve_call_target(call, caller, cache, index, {})

    assert resolve("run", "m.B.Config.go") == "b"
    assert resolve("helper", "m.outer.inner") == "near"


def test_a_chunked_function_is_reassembled_from_its_own_rows_only(analyzer_mod):
    """The `full_name` read is word-tokenized: it also returns `m.f#2`."""
    def row(name, num, body):
        return types.SimpleNamespace(uuid=f"{name}-{num}", properties={
            "full_name": name, "file_path": "m.py", "project": "P",
            "chunk_num": num, "function_body": body})

    rows = [row("m.f", 0, "a"), row("m.f#2", 0, "TWIN"), row("m.f", 1, "b"), row("m.f#2", 1, "TWIN")]
    query = types.SimpleNamespace(fetch_objects=lambda **_k: types.SimpleNamespace(objects=rows))
    stub = types.SimpleNamespace(
        project_name="P", functions_collection=types.SimpleNamespace(query=query))
    body = analyzer_mod.CodeGraphAnalyzer._assemble_full_body_from_chunks(
        stub, "m.f", {"file_path": "m.py"}, 2, fallback="a")
    assert "TWIN" not in body and "a" in body and "b" in body
