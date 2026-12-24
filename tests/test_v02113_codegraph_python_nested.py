# ruff: noqa: F811 — the imported pytest fixtures are used as parameters
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: every named Python function has a row, wherever it is defined.

Only top-level functions and direct class members had one; a helper inside a
function, or a function under ``if`` / ``try`` / ``with``, was left out.
"""
from __future__ import annotations

import textwrap

from tests.test_v0292_reindex_analyzer_gate import (  # noqa: F401 — fixtures
    World,
    analyzer_mod,
    world,
)
from vco_lib.codegraph_calls import extract_call_names

SOURCE = '''
    try:
        import fast
    except ImportError:
        def load():
            return 1
    else:
        def load():
            return 2


    def outer():
        def helper():
            async def deepest():
                return 1
            return deepest
        return helper, (lambda: 3)


    class Box:
        if True:
            def conditional(self):
                return 1

        def method(self):
            def helper():
                return outer()
            return helper


    with open(__file__):
        def under_with(): return 1
'''


def test_nested_and_conditional_functions_have_rows(world: World, tmp_path) -> None:
    (tmp_path / "m.py").write_text(textwrap.dedent(SOURCE), encoding="utf-8")
    world.walk(tmp_path)
    rows = {r.properties["full_name"]: r.properties
            for r in world.collection("CodeFunction").rows.values()}
    assert sorted(rows) == [
        "m.Box.conditional", "m.Box.method", "m.Box.method.helper",
        "m.load", "m.load#2",
        "m.outer", "m.outer.helper", "m.outer.helper.deepest",
        "m.under_with",
    ]
    assert "return 1" in rows["m.load"]["function_body"]
    assert "return 2" in rows["m.load#2"]["function_body"]
    assert rows["m.outer.helper.deepest"]["is_async"] is True


def test_a_function_that_had_a_row_keeps_its_name(world: World, tmp_path) -> None:
    (tmp_path / "m.py").write_text(
        "if True:\n    def f():\n        return 'new'\n\n\ndef f():\n    return 'old'\n",
        encoding="utf-8")
    world.walk(tmp_path)
    bodies = {r.properties["full_name"]: r.properties["function_body"]
              for r in world.collection("CodeFunction").rows.values()}
    assert "old" in bodies["m.f"] and "new" in bodies["m.f#2"]


def test_calls_of_an_indented_body_are_read() -> None:
    """The stored body of a method or nested function keeps its indentation,
    which does not parse alone: none of them ever had a call edge."""
    body = '    def m(self):\n        """Doc\nat column 0."""\n        return helper(self.other())\n'
    assert extract_call_names("python", body) == ["helper", "other"]
    assert extract_call_names("python", "    def broken(:\n") is None
