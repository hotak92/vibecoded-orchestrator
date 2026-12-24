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
import os
import uuid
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
    path_sits_inside_install_root,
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


def _symlink(link: Path, target, **kwargs) -> None:
    """Create a symlink, or skip the test on a host that cannot create one
    (same rule as the stale-MCP symlink cases: only the host whose
    ``symlink_to`` raises skips)."""
    try:
        link.symlink_to(target, **kwargs)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"this host cannot create a symlink: {exc}")


def _venv_python_symlink_chain(root: Path, system_python: Path) -> Path:
    """The standard ``python -m venv`` layout: ``<root>/.venv/bin/python`` is a
    symlink to ``python3`` beside it, which is itself a symlink to the system
    interpreter OUTSIDE the root."""
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    system_python.parent.mkdir(parents=True, exist_ok=True)
    system_python.write_text("#!/bin/sh\n", encoding="utf-8")
    _symlink(venv_bin / "python3", system_python)
    python = venv_bin / "python"
    _symlink(python, "python3")
    return python


def test_venv_chain_inside_root_is_inside(tmp_path):
    """MCP ownership keeps the venv leaf although resolving it lands outside.

    The file-identity half of this symlink (the launcher's self-update guard
    follows the whole path) is Rust-only: ``exe_is_inside`` in
    ``install_root.rs``, its test ``venv_chain_inside_root_is_inside``.
    """
    root = tmp_path / "vco"
    root.mkdir()
    python = _venv_python_symlink_chain(root, tmp_path / "usr" / "bin" / "python3.12")
    assert python.resolve() != python
    assert not python.resolve().is_relative_to(root)
    assert path_sits_inside_install_root(str(root), str(python))
    outside = tmp_path / "other" / ".venv" / "bin" / "python"
    assert not path_sits_inside_install_root(str(root), str(outside))


def test_dotdot_escape_is_outside_with_missing_or_present_tail(tmp_path):
    root = tmp_path / "vco"
    root.mkdir()
    candidate = root / ".." / "third-party" / ".venv" / "bin" / "python"
    assert not path_sits_inside_install_root(str(root), str(candidate))
    present = tmp_path / "third-party" / ".venv" / "bin" / "python"
    present.parent.mkdir(parents=True)
    present.write_text("#!/bin/sh\n", encoding="utf-8")
    assert not path_sits_inside_install_root(str(root), str(candidate))


def test_symlinked_parent_escape_is_outside_with_missing_or_present_tail(tmp_path):
    root = tmp_path / "vco"
    root.mkdir()
    other = tmp_path / "other-clone"
    other.mkdir()
    _symlink(root / "alias", other, target_is_directory=True)
    candidate = root / "alias" / ".venv" / "bin" / "python"
    # Windows-shaped paths are compared as text: the link is not seen there.
    assert path_sits_inside_install_root(str(root), str(candidate)) is (os.name == "nt")
    present = other / ".venv" / "bin" / "python"
    present.parent.mkdir(parents=True)
    present.write_text("#!/bin/sh\n", encoding="utf-8")
    assert path_sits_inside_install_root(str(root), str(candidate)) is (os.name == "nt")


def test_dotdot_after_symlink_uses_the_alias_target(tmp_path):
    root = tmp_path / "vco"
    root.mkdir()
    other = tmp_path / "elsewhere" / "clone"
    other.mkdir(parents=True)
    _symlink(root / "alias", other, target_is_directory=True)
    candidate = root / "alias" / ".." / "x" / "python"
    # Windows takes `alias\..` away before it looks at the disk: inside.
    assert path_sits_inside_install_root(str(root), str(candidate)) is (os.name == "nt")
    present = tmp_path / "elsewhere" / "x" / "python"
    present.parent.mkdir(parents=True)
    present.write_text("#!/bin/sh\n", encoding="utf-8")
    assert path_sits_inside_install_root(str(root), str(candidate)) is (os.name == "nt")


def test_root_and_candidate_aliases_agree(tmp_path):
    root = tmp_path / "vco"
    (root / ".venv" / "bin").mkdir(parents=True)
    alias = tmp_path / "vco-alias"
    _symlink(alias, root, target_is_directory=True)
    real = root / ".venv" / "bin" / "python"
    through_alias = alias / ".venv" / "bin" / "python"
    for root_value, candidate in (
        (root, real), (alias, real), (root, through_alias), (alias, through_alias)
    ):
        # Windows-shaped paths are compared as text (see the function).
        same = os.name != "nt" or root_value in candidate.parents
        assert path_sits_inside_install_root(str(root_value), str(candidate)) is same


def test_candidate_equal_to_root_is_inside(tmp_path):
    root = tmp_path / "vco"
    root.mkdir()
    alias = tmp_path / "vco-alias"
    _symlink(alias, root, target_is_directory=True)
    for root_value, candidate in ((root, root), (root, alias), (alias, root), (alias, alias)):
        # Windows-shaped paths are compared as text only: another name of the
        # folder is not taken for it, so nothing of the user's is touched.
        same = os.name != "nt" or root_value == candidate
        assert path_sits_inside_install_root(str(root_value), str(candidate)) is same


def test_relative_candidate_is_outside():
    assert not path_sits_inside_install_root(
        "relative-root", "relative-root/.venv/bin/python"
    )


@pytest.mark.skipif(os.name == "nt", reason="on Windows a backslash IS the separator")
def test_posix_backslash_is_a_filename_byte_not_a_separator(tmp_path):
    """Separators fold only for Windows-shaped values. On POSIX ``\\`` is an
    ordinary filename byte, so a sibling whose NAME carries one is another
    directory, never the install root. MUST MATCH
    ``install_root.rs::posix_backslash_sibling_is_outside``."""
    root = tmp_path / "current-vco"
    root.mkdir()
    sits = path_sits_inside_install_root

    # A sibling named ``current-vco\\tools``: outside whether its tail exists.
    sibling = tmp_path / "current-vco\\tools"
    sibling_python = str(sibling / ".venv" / "bin" / "python")
    assert not sits(str(root), sibling_python), "missing tail"
    _plant(tmp_path, {"current-vco\\tools/.venv/bin/python": "#!/bin/sh\n"})
    assert not sits(str(root), sibling_python), "present tail"
    assert not sits(str(root) + "/", sibling_python), "trailing separator on the root"

    # A backslash INSIDE the root is still inside.
    inside = root / "a\\b" / ".venv" / "bin" / "python"
    assert sits(str(root), str(inside))

    # A root whose own name ends in a backslash is that directory only.
    backslash_root = tmp_path / "other-vco\\"
    backslash_root.mkdir()
    assert sits(str(backslash_root), str(backslash_root / ".venv" / "bin" / "python"))
    assert not sits(str(backslash_root), str(tmp_path / "other-vco" / ".venv" / "x"))
    assert not sits(str(tmp_path / "other-vco"), str(backslash_root / ".venv" / "x"))

    # String rows shared with ``install_root.rs::posix_backslash_is_a_filename_byte_on_every_host``
    # (lexical on both sides, no disk). The Rust side answers them by splitting at ``/`` ONLY, on
    # every host — its host ``Path`` parsing used to split at ``\`` on Windows. This mirror needs
    # the POSIX ``os.path`` and is skipped on Windows with the rest of the test.
    assert not sits("/d/old", "/d/old\\tools/other.py")
    assert sits("/d/old", "/d/old/a\\b/.venv/bin/python")
    assert sits("/d/old\\", "/d/old\\/.venv/bin/python")
    assert not sits("/d/old\\", "/d/old/.venv/bin/python")
    assert not sits("/d/old", "/d/old\\.venv/bin/python")
    assert not sits("/d/old\\", "/d/old\\.venv/bin/python")
    assert sits("/d/old", "/d/old/p\\q/.venv/bin/python")
    assert not sits("/d/old", "/d/old\\tools/../x/python")
    assert sits("/d/old", "/d/old/a\\b/../c/python")
    assert not sits("/d/old/", "/d/old\\tools/other.py")
    assert sits("/d/old/", "/d/old/a\\b/.venv/bin/python")
    assert not sits("/d/old", "/d/old\\tools/")
    assert sits("/d/old", "/d/old/a\\b/")

    # Windows-shaped values keep folding, case-folding and the verbatim strip.
    assert sits(r"C:\old", r"C:\old\.venv\Scripts\python.exe")
    assert sits(r"c:\OLD", r"C:/old/.venv/Scripts/python.exe")
    assert sits("\\\\?\\C:\\old", r"C:\old\.venv\Scripts\python.exe")
    assert sits(r"\\server\share\old", r"\\?\UNC\server\share\OLD\.venv\Scripts\python.exe")
    assert not sits(r"C:\old", r"C:\old-tools\.venv\Scripts\python.exe")
    assert not sits(r"C:\old", r"C:\old\..\third-party\.venv\Scripts\python.exe")


@pytest.mark.skipif(os.name == "nt", reason="POSIX dangling-symlink probe")
def test_dangling_parent_symlink_is_outside(tmp_path):
    """A symlink whose target is missing is followed through its link text:
    it is never lexical "inside" evidence for the directory it names."""
    root = tmp_path / "vco"
    root.mkdir()
    sits = path_sits_inside_install_root
    _symlink(root / "dangling", tmp_path / "gone-nowhere")
    _symlink(root / "drel", Path("..") / "gone-relative")
    for candidate in (
        root / "dangling" / ".venv" / "bin" / "python",
        root / "dangling" / ".." / "x" / "python",
        root / "drel" / ".venv" / "bin" / "python",
    ):
        assert not sits(str(root), str(candidate)), candidate
    # The link text decides: a dangling link that names a missing directory
    # of the SAME root still points inside it.
    _symlink(root / "within", root / "not-created-yet")
    assert sits(str(root), str(root / "within" / ".venv" / "bin" / "python"))
    # Parity row: a candidate written with a trailing `/` names its last
    # component as a directory (an empty leaf in the split), so a DANGLING
    # symlink there is resolved through its link text — outside. Without the
    # slash the leaf is kept as spelled and reads inside; a dangling link that
    # names a missing directory of the same root reads inside either way.
    assert not sits(str(root), f"{root}/dangling/")
    assert sits(str(root), str(root / "dangling"))
    assert sits(str(root), f"{root}/within/")
    # Parity row: a symlink loop inside the root stays the lexical path (the
    # non-strict realpath gives up on it), so it reads inside, as in Rust.
    _symlink(root / "loop", "loop")
    assert sits(str(root), str(root / "loop" / ".venv" / "bin" / "python"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal-directory probe")
def test_windows_shapes_ignore_the_host_cwd(tmp_path):
    literal = Path.cwd() / f"C:\\vco-ownership-{uuid.uuid4().hex}"
    root = str(literal.name)
    candidate = root + r"\.venv\bin\python"
    before = path_sits_inside_install_root(root, candidate)
    literal.mkdir()
    try:
        after = path_sits_inside_install_root(root, candidate)
    finally:
        literal.rmdir()
    assert before is True
    assert after == before
    assert not path_sits_inside_install_root(
        r"C:\old", r"C:\old\..\third-party\.venv\bin\python"
    )


def test_rust_constants_match():
    src = RUST_SOURCE.read_text(encoding="utf-8")
    assert f'pub const ORCHESTRATOR_MODULE_ID: &str = "{ORCHESTRATOR_MODULE_ID}";' in src
    assert f"pub const MAX_WALK_LEVELS: usize = {MAX_WALK_LEVELS};" in src
