# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.100 WP-02 (AD-2): parity lock for the install-root IDENTITY rule.

The launcher's boot path resolves its orchestrator clone in Rust
(``launcher/src-tauri/vct-launcher-core/src/services/install_root.rs``:
``is_orchestrator_clone`` / ``resolve`` / ``exe_is_inside``) because no venv is
guaranteed at launcher boot, so ``python -m vco_lib`` (rule A) is not
available there. That makes the Rust rule a rule-C mirror, and this file is
its lock: both sides read ``tests/fixtures/install_root_cases.json``.

The rule — MUST match ``install_root.rs::is_orchestrator_clone``:
a directory is an orchestrator clone iff it carries the structural markers
(``vct-module.json``, OR ``install.py`` + ``CLAUDE.md``) AND its
``vct-module.json`` parses to an object whose ``id`` is exactly the string
``"orchestrator"``.

The Python side of the rule is ``vco_lib.orchestrator_identity``
(``is_orchestrator_clone``) — the shipped home this file now drives, so the
parity is real (rule C: two implementations, one table). The id match is
exact, unlike ``vco_lib.project_identity.normalise_for_match``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "install_root_cases.json"
RUST_SOURCE = (
    REPO / "launcher" / "src-tauri" / "vct-launcher-core" / "src" / "services" / "install_root.rs"
)

from vco_lib.orchestrator_identity import (  # noqa: E402 — the Python home (F-W1-05)
    ORCHESTRATOR_MODULE_ID,
    has_root_markers as _looks_like_orchestrator_root,
    is_orchestrator_clone,
    orchestrator_root_of,
    path_is_inside_install_root,
)

MAX_WALK_LEVELS = 12  # must match install_root.rs MAX_WALK_LEVELS


def _walk_from_exe(exe: Path) -> Path | None:
    # must match install_root.rs::walk_from_exe (nearest hit, bounded)
    current = exe.parent
    for _ in range(MAX_WALK_LEVELS):
        if is_orchestrator_clone(current):
            return current
        if current.parent == current:
            break
        current = current.parent
    return None


def _rel(base: Path, p: str) -> Path:
    return base.joinpath(*p.split("/"))


def _plant(base: Path, files: dict) -> None:
    for rel, content in files.items():
        target = _rel(base, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if content == "@orchestrator":
            content = '{"id": "orchestrator", "version": "0.0.0"}'
        target.write_text(content, encoding="utf-8")


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


IDENTITY = _load()["identity"]
RESOLVE = _load()["resolve"]


def test_fixture_corpus_covers_the_required_shapes():
    names = " | ".join(r["name"] for r in RESOLVE)
    for shape in (
        "inside the clone",
        "outside the clone",
        "unrelated git tree",
        "missing markers",
        ".app",
        "bounded",
    ):
        assert shape in names, f"resolve corpus lost the {shape!r} row"
    contain = " | ".join(r["name"] for r in _load()["containment"])
    assert "verbatim" in contain and "UNC" in contain


@pytest.mark.parametrize("row", IDENTITY, ids=[r["name"] for r in IDENTITY])
def test_identity_rule_agrees_with_the_shared_table(row, tmp_path):
    _plant(tmp_path, row["files"])
    assert is_orchestrator_clone(_rel(tmp_path, row["dir"])) is row["expect"]


def _resolve(db_cached: Path | None, exe: Path) -> tuple[Path, str] | None:
    # must match install_root.rs::resolve — the cache is held to the SAME
    # identity rule as the walk (W1R-06), never to the structural markers alone.
    if db_cached is not None and is_orchestrator_clone(db_cached):
        return db_cached, "db_cache"
    walked = _walk_from_exe(exe)
    return (walked, "exe_walk") if walked is not None else None


@pytest.mark.parametrize("row", RESOLVE, ids=[r["name"] for r in RESOLVE])
def test_resolve_agrees_with_the_shared_table(row, tmp_path):
    _plant(tmp_path, row["files"])
    exe = _rel(tmp_path, row["exe"])
    cached = _rel(tmp_path, row["db_cached"]) if row["db_cached"] is not None else None
    got = _resolve(cached, exe)
    want = row["expect"]
    if want["kind"] == "not_found":
        assert got is None
    else:
        assert got == (_rel(tmp_path, want["root"]), want["source"])


def test_structural_only_cache_is_not_identity(tmp_path):
    """W1R-06: the rows that plant a structural-only (or foreign-id) cache must
    be exactly the rows where the old structural rule would have accepted a
    non-clone — so the corpus really exercises the gap."""
    hits = 0
    for i, row in enumerate(RESOLVE):
        if row["db_cached"] is None:
            continue
        base = tmp_path / str(i)
        _plant(base, row["files"])
        cached = _rel(base, row["db_cached"])
        if _looks_like_orchestrator_root(cached) and not is_orchestrator_clone(cached):
            hits += 1
            assert row["expect"].get("source") != "db_cache", row["name"]
    assert hits >= 3, "resolve corpus lost its structural-only / foreign-id cache rows"


def test_id_match_is_exact_not_normalised():
    """``normalise_for_match`` (the class-name matcher) would equate
    ``Orchestrator`` with ``orchestrator``; the identity rule must not."""
    from vco_lib.project_identity import normalise_for_match

    row = next(r for r in IDENTITY if "exact" in r["name"])
    assert row["expect"] is False
    mid = json.loads(row["files"]["clone/vct-module.json"])["id"]
    assert normalise_for_match(mid) == normalise_for_match(ORCHESTRATOR_MODULE_ID)


def test_shipped_manifest_carries_the_orchestrator_id():
    """The real clone must satisfy the rule — otherwise every shipped launcher
    would refuse its own clone on the exe walk."""
    assert is_orchestrator_clone(REPO)


ROOT_OF_CASES = [
    ("/opt/vco/.venv/bin/python", "/opt/vco"),
    ("/opt/vco/claude_mcp_servers/weaviate_mcp/server.py", "/opt/vco"),
    # the marker nearest the root wins (legacy <root>/claude_mcp_servers/.venv)
    ("/opt/vco/claude_mcp_servers/.venv/bin/python", "/opt/vco"),
    (r"C:\Users\user\vco\.venv\Scripts\python.exe", r"C:\Users\user\vco"),
    ("c:/Users/user/vco/claude_mcp_servers/server.py", "c:/Users/user/vco"),
    # A clone at the drive root must keep the separator: C: is drive-relative.
    (r"C:\.venv\Scripts\python.exe", "C:\\"),
    ("C:/claude_mcp_servers/server.py", "C:/"),
    (r"\\server\share\vco\.venv\Scripts\python.exe", r"\\server\share\vco"),
    # no whole-component marker
    ("/usr/bin/foo", None),
    ("/opt/my.venv/bin/python", None),
    ("/opt/claude_mcp_servers_backup/x.py", None),
    # the marker is the first component: there is no directory above it
    ("/.venv/bin/python", None),
]


@pytest.mark.parametrize("path, root", ROOT_OF_CASES)
def test_orchestrator_root_of_splits_on_the_first_marker_component(path, root):
    """Pure half: the directory above the first whole-component install
    marker, under either separator — or None when there is none."""
    assert orchestrator_root_of(path, is_clone=lambda d: True) == root


def test_orchestrator_root_of_holds_the_root_to_the_identity_rule(tmp_path):
    """Identity half: the candidate root counts only when
    ``is_orchestrator_clone`` says so (the default probe, read per call)."""
    clone = _rel(tmp_path, "clone")
    _plant(tmp_path, {"clone/vct-module.json": "@orchestrator"})
    module = _rel(tmp_path, "mod")
    _plant(tmp_path, {"mod/vct-module.json": '{"id": "some-module"}'})
    assert orchestrator_root_of(str(clone / ".venv" / "bin" / "python")) == str(clone)
    assert orchestrator_root_of(str(module / ".venv" / "bin" / "python")) is None
    assert orchestrator_root_of(str(tmp_path / "plain" / ".venv" / "bin" / "python")) is None
    # An injected probe replaces the disk read; nothing above the marker, no probe.
    seen: list[Path] = []

    def record(d: Path) -> bool:
        seen.append(d)
        return True

    assert orchestrator_root_of("/elsewhere/.venv/bin/python", is_clone=record) == "/elsewhere"
    assert [str(p) for p in seen] == ["/elsewhere"]
    assert orchestrator_root_of("/usr/bin/foo", is_clone=record) is None
    assert len(seen) == 1


def test_path_containment_agrees_with_the_shared_table():
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))["containment"]
    for row in rows:
        assert path_is_inside_install_root(row["exe"], row["root"]) is row["inside"], row["name"]


def test_rust_constants_match():
    src = RUST_SOURCE.read_text(encoding="utf-8")
    assert f'pub const ORCHESTRATOR_MODULE_ID: &str = "{ORCHESTRATOR_MODULE_ID}";' in src
    assert f"pub const MAX_WALK_LEVELS: usize = {MAX_WALK_LEVELS};" in src
