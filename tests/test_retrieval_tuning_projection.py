# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.114: Preferences → Retrieval tuning reaches search.

The chain under test:

  retrieval-tuning.toml  →  vco_lib.config_projection (KG_TIER_* env)
    →  .claude/settings.json env  →  weaviate_mcp.kg_query_core
       .resolve_tier_thresholds (the set of the active embedding)

Before v0.2.114 the panel saved the file and nothing read it. These tests
pin the decision end to end — a saved value changes what search uses — and
the precedence the projection shares with the code-graph floors: the
projection owns the keys in ``.claude/settings.json`` (a hand value there is
replaced, or removed when nothing is saved), exactly like
``VCO_CODE_GRAPH_RETRIEVAL_FLOOR``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from tests.common.launcher_db_fixture import make_launcher_db
from vco_lib import retrieval_tuning as rt
from vco_lib.config_projection import (
    apply_project_env,
    list_canonical_keys,
    project_env_from_db,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
KG_QUERY_CORE = REPO_ROOT / "claude_mcp_servers" / "weaviate_mcp" / "kg_query_core.py"
RUST_LAUNCHER = REPO_ROOT / "launcher" / "src-tauri" / "src" / "commands" / "retrieval_tuning.rs"
RUST_HUB = REPO_ROOT / "launcher" / "src-tauri" / "vct-hub" / "src" / "retrieval_tuning_io.rs"
PANEL = REPO_ROOT / "launcher" / "src" / "lib" / "components" / "RetrievalTuningPanel.svelte"

ALL_ENV_KEYS = list(rt.ENV_KEYS.values())


@pytest.fixture
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "vct"
    d.mkdir()
    monkeypatch.setenv("VCT_STATE_DIR", str(d))
    return d


def _project(tmp_path: Path, app_state: dict[str, str] | None = None) -> tuple[Path, Path]:
    db = tmp_path / "launcher.db"
    folder = tmp_path / "my-shop"
    (folder / ".claude").mkdir(parents=True)
    make_launcher_db(
        db,
        projects=[{
            "project_id": "p1", "name": "my-shop",
            "folder_path": str(folder), "slug": "my-shop",
        }],
        app_state=app_state or {},
    )
    return db, folder


def _write_toml(state_dir: Path, body: str) -> None:
    (state_dir / rt.FILENAME).write_text(body, encoding="utf-8")


def _thresholds_in_child(env: dict[str, str], embedding: str) -> dict[str, float]:
    """``resolve_tier_thresholds(embedding)`` in a fresh interpreter whose
    environment carries ``env`` — kg_query_core reads the KG_TIER_* vars at
    import, as the MCP subprocess does when Claude Code starts it."""
    base = {k: v for k, v in child_env().items() if not k.startswith("KG_TIER_")}
    code = (
        "import json, sys\n"
        "from weaviate_mcp.kg_query_core import resolve_tier_thresholds\n"
        "print(json.dumps(resolve_tier_thresholds(sys.argv[1])))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, embedding],
        env={**base, **env, "WEAVIATE_URL": "http://127.0.0.1:9"},
        capture_output=True, text=True, check=False, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


# ─── the decision: a saved value changes what search uses ─────────────────


def test_saved_values_change_the_thresholds_search_resolves(
    tmp_path: Path, state_dir: Path,
) -> None:
    _write_toml(state_dir, (
        "kg_tier_min = 0.40\nkg_tier_single_chunk = 0.50\n"
        "kg_tier_three_chunks = 0.60\nkg_tier_full = 0.70\n"
        "kg_tier_min_arctic = 0.20\nkg_tier_single_chunk_arctic = 0.40\n"
        "kg_tier_three_chunks_arctic = 0.50\nkg_tier_full_arctic = 0.60\n"
    ))
    db, folder = _project(tmp_path)
    apply_project_env(project_env_from_db("p1", db_path=db), surfaces=["claude_settings_json"])
    env = json.loads((folder / ".claude" / "settings.json").read_text(encoding="utf-8"))["env"]

    assert {k: env[k] for k in ALL_ENV_KEYS} == {
        "KG_TIER_MIN": "0.4", "KG_TIER_SINGLE_CHUNK": "0.5",
        "KG_TIER_THREE_CHUNKS": "0.6", "KG_TIER_FULL": "0.7",
        "KG_TIER_MIN_ARCTIC": "0.2", "KG_TIER_SINGLE_CHUNK_ARCTIC": "0.4",
        "KG_TIER_THREE_CHUNKS_ARCTIC": "0.5", "KG_TIER_FULL_ARCTIC": "0.6",
    }
    projected = {k: env[k] for k in ALL_ENV_KEYS}
    assert _thresholds_in_child(projected, "qwen3") == {
        "min": 0.40, "single_chunk": 0.50, "three_chunks": 0.60, "full": 0.70,
    }
    assert _thresholds_in_child(projected, "arctic") == {
        "min": 0.20, "single_chunk": 0.40, "three_chunks": 0.50, "full": 0.60,
    }


def test_without_a_saved_file_search_keeps_the_calibrated_defaults(
    tmp_path: Path, state_dir: Path,
) -> None:
    db, _ = _project(tmp_path)
    env = project_env_from_db("p1", db_path=db)["canonical_env"]
    assert not [k for k in ALL_ENV_KEYS if k in env]
    assert _thresholds_in_child({}, "qwen3") == {
        "min": 0.42, "single_chunk": 0.55, "three_chunks": 0.65, "full": 0.75,
    }
    assert _thresholds_in_child({}, "arctic") == {
        "min": 0.30, "single_chunk": 0.45, "three_chunks": 0.56, "full": 0.68,
    }


def test_a_pre_v02114_file_projects_with_arctic_defaults_and_without_the_retired_key(
    tmp_path: Path, state_dir: Path,
) -> None:
    _write_toml(state_dir, (
        "code_graph_score_floor = 0.35\n"
        "kg_tier_min = 0.40\nkg_tier_single_chunk = 0.55\n"
        "kg_tier_three_chunks = 0.65\nkg_tier_full = 0.75\n"
    ))
    db, _ = _project(tmp_path)
    env = project_env_from_db("p1", db_path=db)["canonical_env"]
    assert env["KG_TIER_MIN"] == "0.4"
    assert env["KG_TIER_MIN_ARCTIC"] == "0.3"
    assert env["KG_TIER_FULL_ARCTIC"] == "0.68"
    assert "VCO_CODE_GRAPH_SCORE_FLOOR" not in env


@pytest.mark.parametrize("body", [
    "not toml [[[",
    "kg_tier_min = 0.9\n",                 # above single_chunk (0.55)
    "kg_tier_three_chunks_arctic = 0.7\n",  # above full_arctic (0.68)
    "kg_tier_full = 1.5\n",
    'kg_tier_min = "0.4"\n',
])
def test_an_unusable_file_projects_nothing(
    tmp_path: Path, state_dir: Path, body: str,
) -> None:
    _write_toml(state_dir, body)
    db, _ = _project(tmp_path)
    env = project_env_from_db("p1", db_path=db)["canonical_env"]
    assert not [k for k in ALL_ENV_KEYS if k in env]


# ─── precedence: the same as the code-graph floors ────────────────────────


def test_a_hand_value_in_settings_json_follows_the_floors_precedence(
    tmp_path: Path, state_dir: Path,
) -> None:
    db, folder = _project(tmp_path)  # no floor rows, no tuning file
    settings = folder / ".claude" / "settings.json"
    settings.write_text(json.dumps({"env": {
        "KG_TIER_MIN": "0.33",
        "VCO_CODE_GRAPH_RETRIEVAL_FLOOR": "0.33",
        "MY_OWN_KEY": "kept",
    }}), encoding="utf-8")

    # Nothing saved: the hand values of BOTH managed keys are removed, a
    # non-managed key is kept.
    apply_project_env(project_env_from_db("p1", db_path=db), surfaces=["claude_settings_json"])
    env = json.loads(settings.read_text(encoding="utf-8"))["env"]
    assert "KG_TIER_MIN" not in env
    assert "VCO_CODE_GRAPH_RETRIEVAL_FLOOR" not in env
    assert env["MY_OWN_KEY"] == "kept"

    # Something saved: the saved value replaces a hand value.
    env["KG_TIER_MIN"] = "0.33"
    settings.write_text(json.dumps({"env": env}), encoding="utf-8")
    _write_toml(state_dir, "kg_tier_min = 0.44\n")
    apply_project_env(project_env_from_db("p1", db_path=db), surfaces=["claude_settings_json"])
    env = json.loads(settings.read_text(encoding="utf-8"))["env"]
    assert env["KG_TIER_MIN"] == "0.44"


def test_the_tier_keys_are_managed_like_the_floors() -> None:
    keys = list_canonical_keys()
    assert "VCO_CODE_GRAPH_RETRIEVAL_FLOOR" in keys
    for k in ALL_ENV_KEYS:
        assert k in keys


# ─── mirrors: one schema in Python, Rust (twice), the panel, kg_query_core ─


def _kg_query_core_defaults() -> dict[str, float]:
    src = KG_QUERY_CORE.read_text(encoding="utf-8")
    found = dict(re.findall(r'_safe_float\("(KG_TIER_[A-Z_]+)",\s*"([0-9.]+)"\)', src))
    return {k: float(v) for k, v in found.items()}


def test_defaults_match_what_search_compiles_in() -> None:
    expected = {rt.ENV_KEYS[name]: value for name, value in rt.DEFAULTS.items()}
    assert _kg_query_core_defaults() == expected


@pytest.mark.parametrize("path", [RUST_LAUNCHER, RUST_HUB])
def test_rust_defaults_match(path: Path) -> None:
    src = path.read_text(encoding="utf-8")
    consts = {
        name.lower(): float(v)
        for name, v in re.findall(r"const DEFAULT_(KG_TIER_[A-Z_]+): f64 = ([0-9.]+);", src)
    }
    assert consts == rt.DEFAULTS
    if path == RUST_LAUNCHER:
        # The launcher (the writer) no longer has the retired field; the hub
        # keeps it, inert, for the external contract.
        assert "code_graph_score_floor: f64" not in src
    else:
        assert "const LEGACY_CODE_GRAPH_SCORE_FLOOR: f64 = 0.35;" in src
        assert rt.LEGACY_CODE_GRAPH_SCORE_FLOOR == 0.35


def test_panel_defaults_match() -> None:
    src = PANEL.read_text(encoding="utf-8")
    block = src[src.index("const DEFAULTS: RetrievalTuning = {"):]
    block = block[: block.index("};")]
    found = {k: float(v) for k, v in re.findall(r"(kg_tier_[a-z_]+): ([0-9.]+)", block)}
    assert found == rt.DEFAULTS


def test_the_arctic_rule_matches_search() -> None:
    # Rust decides which set the panel edits; kg_query_core decides which
    # set search uses. Both must call the same embeddings "arctic".
    rust = RUST_LAUNCHER.read_text(encoding="utf-8")
    token = re.search(r'pub const ARCTIC_PROFILE_TOKEN: &str = "([a-z]+)";', rust).group(1)
    core = KG_QUERY_CORE.read_text(encoding="utf-8")
    assert f'return "{token}" in (embedding or "").strip().lower()' in core


def test_python_validation_mirrors_the_rust_rule() -> None:
    assert rt.validate(rt.DEFAULTS) is None
    bad = dict(rt.DEFAULTS, kg_tier_min_arctic=0.5)
    msg = rt.validate(bad)
    assert msg and "kg_tier_min_arctic" in msg and "kg_tier_single_chunk_arctic" in msg
    # The two sets are independent: an arctic set above the default one is fine.
    ok = dict(rt.DEFAULTS, kg_tier_min_arctic=0.80, kg_tier_single_chunk_arctic=0.85,
              kg_tier_three_chunks_arctic=0.90, kg_tier_full_arctic=0.95)
    assert rt.validate(ok) is None
    assert rt.validate(dict(rt.DEFAULTS, kg_tier_full=float("nan"))) is not None
    assert rt.validate(dict(rt.DEFAULTS, kg_tier_min=True)) is not None
