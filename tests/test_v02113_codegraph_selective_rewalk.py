# ruff: noqa: F811 — the imported pytest fixtures are used as parameters
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: an existing code graph gains the rows it lacked on the ordinary
update, without re-embedding unchanged code and without a full forced walk.
"""
from __future__ import annotations

import types
from pathlib import Path

import pytest

from tests.test_v0292_reindex_analyzer_gate import (  # noqa: F401 — fixtures
    World,
    analyzer_mod,
    world,
)
from vco_lib import codegraph_extractor_generation as gen
from vco_lib import codegraph_guards as guards
from vco_lib.codegraph_lang import python as py_lang

TWINS = "class A:\n    class Config:\n        x = 1\n\n\nclass B:\n    class Config:\n        x = 2\n"
NESTED = "def outer():\n    def inner():\n        return 1\n    return inner\n"


def _walk(world: World, repo: Path, *, selective: bool) -> list:
    world.reset_counters()
    analyzer = world.analyzer(force_rewalk=selective)
    analyzer.rewalk_selective = selective
    written: list = []
    write = analyzer.write_file_extraction
    analyzer.write_file_extraction = lambda fx: (written.append(fx.module.path), write(fx))[1]
    analyzer.analyze_repository(repo, prune_stale=False, incremental=False)
    return written


def test_only_the_files_that_gain_something_are_written(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(5):
        (tmp_path / f"plain{i}.py").write_text(f"def f{i}():\n    return {i}\n", encoding="utf-8")
    (tmp_path / "twins.py").write_text(TWINS, encoding="utf-8")
    (tmp_path / "nested.py").write_text(NESTED, encoding="utf-8")
    with monkeypatch.context() as old:  # what the previous release extracted
        old.setattr(guards, "file_entity_identities", lambda es: [None] * len(es))
        old.setattr(py_lang, "_nested_functions", lambda *_a: [])
        _walk(world, tmp_path, selective=False)
    # Files the old release never got right: re-walked by the ordinary gate.
    (tmp_path / "caffè.py").write_text("def espresso():\n    return 1\n", encoding="utf-8")
    kept = {u: dict(r.properties) for u, r in world.collection("CodeFunction").rows.items()}

    assert sorted(_walk(world, tmp_path, selective=True)) == ["caffè.py", "nested.py", "twins.py"]
    classes = {r.properties["full_name"] for r in world.collection("CodeClass").rows.values()}
    assert {"twins.A.Config", "twins.B.Config"} <= classes
    functions = world.collection("CodeFunction").rows
    assert {"nested.outer.inner", "caffè.espresso"} <= {
        r.properties["full_name"] for r in functions.values()}
    # New rows only: inner + espresso + its module + the two renamed classes.
    assert world.embeds == 5
    assert {u: functions[u].properties for u in kept} == kept

    assert _walk(world, tmp_path, selective=True) == ["nested.py", "twins.py"]
    assert world.embeds == 0, "a walk repeated after an interruption embeds nothing"


@pytest.mark.parametrize("stamp,selective", [
    ("0.2.106", True), ("0.2.112", True),
    ("0.2.105", False),  # owes the re-chunk too: every row
    (None, False), ("garbage", False),
    (gen.CURRENT_EXTRACTOR_GENERATION, False),  # nothing owed: the user asked
])
def test_only_a_graph_that_owes_nothing_else_is_walked_selectively(
    tmp_path: Path, stamp, selective: bool,
) -> None:
    if stamp:
        assert gen.write_stamp(tmp_path, stamp)
    assert gen.selective_rewalk(tmp_path) is selective


@pytest.mark.parametrize("stamp,line", [
    ("0.2.106", "Selective re-walk"), (None, "Force re-walk")])
def test_the_updates_forced_walk_decides_it_from_the_stamp(
    analyzer_mod: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture, stamp, line: str,
) -> None:
    """The launcher and the background driver both pass ``--force-rewalk``;
    the analyzer reads the project's stamp itself, so neither has to know."""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    if stamp:
        gen.write_stamp(tmp_path, stamp)
    service = types.SimpleNamespace(
        code_vector_slot="codesage_embed", code_model_id="m", code_dim=8,
        text_vector_slot="qwen3_embed", text_model_id="t", text_dim=8,
        code_backend_ready=lambda: True, text_backend_ready=lambda: True, close=lambda: None)
    monkeypatch.setattr(analyzer_mod.EmbeddingService, "for_project",
                        classmethod(lambda cls, *a, **k: service))
    monkeypatch.setattr(analyzer_mod.CodeGraphAnalyzer, "connect", lambda self: False)
    monkeypatch.setattr("sys.argv", ["analyze_code_graph.py", str(tmp_path), "--project", "Acme",
                                     "--force-rewalk", "--allow-temp-root"])
    assert analyzer_mod.main() == 1  # stopped at the connection
    assert line in capsys.readouterr().out


def test_the_rung_is_owed_by_every_graph_of_an_earlier_release() -> None:
    verdict = gen.decide(prev_version="0.2.112", running_version="0.2.113",
                         stamp_generation="0.2.106", graph_exists=True)
    assert verdict.needs_reindex and verdict.bumps == ("0.2.113",)
    assert "same-named symbols" in str(gen.describe_rung(verdict.bumps))
