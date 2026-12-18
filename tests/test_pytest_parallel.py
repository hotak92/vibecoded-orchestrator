# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The opt-in CI pytest shards must partition the suite, never sample it."""
from __future__ import annotations

from pathlib import Path

import tests.conftest as test_config


REPO_ROOT = Path(__file__).resolve().parent.parent


class _Item:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.nodeid = path.relative_to(REPO_ROOT).as_posix()


class _Config:
    class _Hook:
        @staticmethod
        def pytest_deselected(items) -> None:
            pass

    hook = _Hook()


def _selected(items: list[_Item], monkeypatch, shard: str) -> list[str]:
    monkeypatch.setenv("VCO_TEST_SHARD", shard)
    selected = list(items)
    test_config.pytest_collection_modifyitems(_Config(), selected)
    return [item.nodeid for item in selected]


def test_shards_are_complete_and_disjoint(monkeypatch) -> None:
    paths = sorted(
        path for path in (REPO_ROOT / "tests").rglob("test_*.py")
        if "fixtures" not in path.parts
    )
    items = [_Item(path) for path in paths]
    expected = sorted(item.nodeid for item in items)

    shards = [_selected(items, monkeypatch, f"{index}/4") for index in range(4)]

    assert sorted(nodeid for shard in shards for nodeid in shard) == expected
    for index, shard in enumerate(shards):
        assert len(shard) == len(set(shard))
        for other in shards[index + 1:]:
            assert set(shard).isdisjoint(other)


def test_shard_selector_does_not_leak_into_nested_pytest(monkeypatch) -> None:
    from tests.common.child_env import child_env

    monkeypatch.setenv("VCO_TEST_SHARD", "0/4")
    assert "VCO_TEST_SHARD" not in child_env()
    assert child_env(VCO_TEST_SHARD="1/4")["VCO_TEST_SHARD"] == "1/4"
