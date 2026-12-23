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


def _ci_jobs() -> dict:
    import yaml

    return yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]


def test_the_parallel_shards_are_the_pytest_gate() -> None:
    jobs = _ci_jobs()
    shards = jobs["python-shards"]
    assert "continue-on-error" not in shards, "a shard failure must fail CI"
    assert shards["strategy"]["matrix"]["shard"] == [0, 1, 2, 3]
    assert shards["strategy"]["fail-fast"] is False
    assert shards["env"]["VCO_TEST_SHARD"] == "${{ matrix.shard }}/4"
    run = [s["run"] for s in shards["steps"] if s.get("name") == "pytest"]
    assert run == ["pytest tests/ -q -n auto --dist loadfile --durations=50"]
    # One pytest job runs the suite: no serial copy beside the shards.
    pytest_jobs = [k for k, j in jobs.items()
                   if any("pytest tests/" in str(s.get("run", "")) for s in j.get("steps", []))]
    assert pytest_jobs == ["python-shards", "python-windows-shards"]


def test_the_windows_shards_are_a_gate_too() -> None:
    jobs = _ci_jobs()
    shards, gate = jobs["python-windows-shards"], jobs["python-windows"]
    assert shards["runs-on"] == "windows-latest"
    assert "continue-on-error" not in shards and shards["strategy"]["fail-fast"] is False
    assert shards["strategy"]["matrix"]["shard"] == list(range(8))
    assert shards["env"]["VCO_TEST_SHARD"] == "${{ matrix.shard }}/8"
    (run,) = [s["run"] for s in shards["steps"] if s.get("name") == "pytest"]
    assert "pytest tests/ " in run and "--reruns" not in run and " -k " not in run
    assert gate["needs"] == "python-windows-shards" and gate["if"] == "${{ !cancelled() }}"
    assert 'test "${{ needs.python-windows-shards.result }}" = "success"' in gate["steps"][0]["run"]


def test_the_required_pytest_check_fails_when_any_shard_fails() -> None:
    gate = _ci_jobs()["python"]
    assert gate["name"] == "Python (pytest)"  # the name the main-branch ruleset requires
    assert gate["needs"] == "python-shards"
    # Without it a failed shard SKIPS the gate, and a skipped required check counts as passing.
    assert gate["if"] == "${{ !cancelled() }}"
    script = gate["steps"][0]["run"]
    assert 'test "${{ needs.python-shards.result }}" = "success"' in script
