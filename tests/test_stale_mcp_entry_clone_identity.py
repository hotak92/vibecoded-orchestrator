# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A stale ``~/.claude.json`` MCP entry must belong to ANOTHER orchestrator clone.

``_scan_stale_mcp_entries`` (``vco_lib/install_mcp.py``) used to flag any
absolute path outside the current install root that merely contained
``claude_mcp_servers`` or ``.venv`` — so a module repository's own virtualenv,
registered as ``<repo>\\.venv\\Scripts\\python.exe <repo>\\...\\server.py``, was
reported as a leftover of a previous orchestrator install and offered to
``--rewrite-stale-mcps``. The scan now requires the directory above the marker
(``<root>/.venv/...``, ``<root>/claude_mcp_servers/...``) to pass the ONE
install-root identity rule (``vco_lib.orchestrator_identity``) when that root
exists. If the old root is absent, only a VCO-exclusive name (one no user
would legitimately run themselves — ``search`` and ``ollama`` are not) or a
positive ``claude_mcp_servers`` launch shape proves ownership.

Posix shapes run against the real temp disk. Windows shapes (``C:\\``, ``c:/``,
UNC) are pure path logic with the disk probe injected, so they hold on any
host. No test touches the live ``~/.claude.json``.

MUST MATCH ``launcher/src-tauri/vct-launcher-core/src/services/stale_mcp.rs``
and the removed-root cases in ``launcher/src-tauri/src/mcp_registration.rs``:
the Rust unit tests carry these case names and cover the same corpus.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import install  # type: ignore  # noqa: E402
from tests.common.child_env import child_env  # noqa: E402
from vco_lib import orchestrator_identity  # noqa: E402
from vco_lib.deferral_report import DeferralReport  # noqa: E402
from vco_lib import install_mcp as _install_mcp  # noqa: E402
from vco_lib.install_mcp import (  # noqa: E402
    _candidate_root_state,
    _detect_stale_mcp_entries,
    _scan_stale_mcp_entries,
)

REPO = Path(__file__).resolve().parents[1]
IDENTITY_ROWS = json.loads(
    (REPO / "tests" / "fixtures" / "install_root_cases.json").read_text(encoding="utf-8")
)["identity"]
ALIAS_ROWS = json.loads(
    (REPO / "tests" / "fixtures" / "install_root_cases.json").read_text(encoding="utf-8")
)["stale_alias"]

CLONE_MANIFEST = '{"id": "orchestrator", "version": "0.0.0"}'
MODULE_MANIFEST = '{"id": "some-module", "version": "0.0.0"}'
WIN = "C:\\Users\\user"


# ── helpers ───────────────────────────────────────────────────────────────


def _plant(path: Path, content: str = CLONE_MANIFEST) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _module_repo(base: Path) -> Path:
    """A module's own repository: its manifest names the module, not the orchestrator."""
    repo = base / "some-module"
    _plant(repo / "vct-module.json", MODULE_MANIFEST)
    return repo


def _entry(command: str, *args: str) -> dict:
    return {"type": "stdio", "command": command, "args": list(args)}


def _scan(servers: dict, base: Path, is_clone=None) -> list:
    """Scan a ``~/.claude.json`` stand-in under ``base`` (created when missing)
    against ``<base>/current-vco``, an orchestrator clone on disk."""
    base.mkdir(parents=True, exist_ok=True)
    install_root = base / "current-vco"
    _plant(install_root / "vct-module.json")
    target = base / ".claude.json"
    target.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    if is_clone is None:
        return _scan_stale_mcp_entries(install_root, target)
    # Injected identity cases simulate roots that EXIST; removed-root cases
    # above use the real disk probes so absence is positively established.
    return _scan_stale_mcp_entries(
        install_root, target, is_clone=is_clone, root_state=lambda _d: True
    )


def _flagged_paths(stale: list) -> list[str]:
    return [path for _, path, _ in stale]


def _probe(clone_roots: list[str]):
    """Disk-free stand-in for ``is_orchestrator_clone``: True for exactly these roots."""
    def norm(s: str) -> str:
        return s.replace("\\", "/").rstrip("/").lower()

    known = {norm(r) for r in clone_roots}
    return lambda d: norm(str(d)) in known


def _symlink(link: Path, target, **kwargs) -> None:
    """Create a symlink, or skip the test on a host that cannot create one.

    The symlink cases are containment cases, not POSIX-only cases: a Windows
    host that can create symlinks (Developer Mode, or an elevated user) runs
    them, and only the host whose ``symlink_to`` raises skips."""
    try:
        link.symlink_to(target, **kwargs)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"this host cannot create a symlink: {exc}")


def _never_probed(d: Path) -> bool:
    raise AssertionError(f"the disk probe must not be consulted for {d}")


# ── Posix shapes, real disk ───────────────────────────────────────────────


def test_module_repo_own_venv_is_not_stale(tmp_path):
    """The field report: a module's MCP runs from the module repo's own venv."""
    repo = _module_repo(tmp_path)
    python = repo / ".venv" / "bin" / "python"
    server = repo / "mcp" / "server.py"
    assert _scan({"some-module-mcp": _entry(str(python), str(server))}, tmp_path) == []


def test_plain_project_venv_is_not_stale(tmp_path):
    python = tmp_path / "plain-project" / ".venv" / "bin" / "python"
    assert _scan({"project-mcp": _entry(str(python), "serve.py")}, tmp_path) == []


def test_removed_clone_via_claude_mcp_servers_path_is_stale(tmp_path):
    path = tmp_path / "removed-vco" / "claude_mcp_servers" / "custom_mcp" / "server.py"
    stale = _scan({"custom-mcp": _entry(str(path))}, tmp_path)
    assert _flagged_paths(stale) == [str(path)]


def test_removed_clone_venv_with_server_first_arg_is_stale(tmp_path):
    old = tmp_path / "removed-vco"
    python = old / ".venv" / "bin" / "python"
    server = old / "claude_mcp_servers" / "custom_mcp" / "server.py"
    stale = _scan({"custom-mcp": _entry(str(python), str(server))}, tmp_path)
    assert _flagged_paths(stale) == [str(python)]


def test_removed_clone_venv_with_wrapper_module_arg_is_stale(tmp_path):
    python = tmp_path / "removed-vco" / ".venv" / "bin" / "python"
    entry = _entry(str(python), "-m", "claude_mcp_servers.wrappers.example_proxy")
    assert _flagged_paths(_scan({"custom-mcp": entry}, tmp_path)) == [str(python)]


def test_removed_clone_vco_exclusive_name_is_stale(tmp_path):
    python = tmp_path / "removed-vco" / ".venv" / "bin" / "python"
    stale = _scan({"weaviate-kg": _entry(str(python), "serve.py")}, tmp_path)
    assert _flagged_paths(stale) == [str(python)]


@pytest.mark.parametrize("name", ["search", "ollama"])
def test_removed_root_dual_use_name_alone_is_not_stale(tmp_path, name):
    python = tmp_path / "removed-project" / ".venv" / "bin" / "python"
    assert _scan({name: _entry(str(python), "serve.py")}, tmp_path) == []


def test_removed_root_dual_use_names_match_rust():
    """One list per language, next to the rule: the Python set and the Rust
    const carry the same ids."""
    rust = (
        REPO / "launcher/src-tauri/vct-launcher-core/src/services/stale_mcp.rs"
    ).read_text(encoding="utf-8")
    match = re.search(
        r"REMOVED_ROOT_DUAL_USE_MCP_NAMES:\s*\[&str;\s*\d+\]\s*=\s*\[(.*?)\];",
        rust,
        re.DOTALL,
    )
    assert match, "stale_mcp.rs lost REMOVED_ROOT_DUAL_USE_MCP_NAMES"
    rust_names = set(re.findall(r'"([^"]+)"', match.group(1)))
    assert rust_names == set(_install_mcp._REMOVED_ROOT_DUAL_USE_MCP_NAMES) == {
        "search",
        "ollama",
    }


def test_removed_root_search_with_vco_launch_shape_is_stale(tmp_path):
    old = tmp_path / "removed-vco"
    python = old / ".venv" / "bin" / "python"
    server = old / "claude_mcp_servers" / "search_mcp" / "wrapper.sh"
    stale = _scan({"search": _entry(str(python), str(server))}, tmp_path)
    assert _flagged_paths(stale) == [str(python)]


class _WindowsFileNotFound(FileNotFoundError):
    """What Windows raises: a ``FileNotFoundError`` carrying a Win32 code."""

    def __init__(self, winerror: int) -> None:
        super().__init__(winerror, "root unavailable")
        self.winerror = winerror


@pytest.mark.parametrize("winerror", [53, 67, 1231, 1232])
def test_network_shaped_missing_root_is_unknown(winerror):
    """53 ERROR_BAD_NETPATH, 67 ERROR_BAD_NET_NAME, 1231 ERROR_NETWORK_UNREACHABLE,
    1232 ERROR_REQ_NOT_ACCEP: an unreachable network root is "unknown", so the
    entry is NOT stale (MUST MATCH ``network_shaped_not_found_leaves_the_root_unknown``)."""
    with mock.patch.object(Path, "stat", side_effect=_WindowsFileNotFound(winerror)):
        assert _candidate_root_state(Path(r"\\server\share\removed-vco")) is None


def test_positively_missing_root_is_absent():
    with mock.patch.object(Path, "stat", side_effect=_WindowsFileNotFound(2)):
        assert _candidate_root_state(Path("removed-vco")) is False


def test_removed_plain_project_venv_is_not_stale(tmp_path):
    python = tmp_path / "removed-project" / ".venv" / "bin" / "python"
    assert _scan({"project-mcp": _entry(str(python), "serve.py")}, tmp_path) == []


def test_removed_shape_gated_name_without_vco_shape_is_not_stale(tmp_path):
    python = tmp_path / "removed-project" / ".venv" / "bin" / "python"
    assert _scan({"playwright": _entry(str(python), "serve.py")}, tmp_path) == []


def test_present_clone_with_damaged_manifest_is_not_stale(tmp_path):
    old = tmp_path / "old-vco"
    _plant(old / "vct-module.json", "{not json")
    python = old / ".venv" / "bin" / "python"
    assert _scan({"weaviate-kg": _entry(str(python), "serve.py")}, tmp_path) == []


def test_unreadable_candidate_root_is_not_stale(tmp_path):
    blocked = tmp_path / "blocked"
    old = blocked / "old-vco"
    _plant(old / "vct-module.json")
    blocked.chmod(0o000)
    try:
        if os.access(old, os.F_OK):
            pytest.skip("running with privileges that ignore file modes")
        python = old / ".venv" / "bin" / "python"
        assert _scan({"weaviate-kg": _entry(str(python), "serve.py")}, tmp_path) == []
    finally:
        blocked.chmod(0o700)


def test_entry_through_symlinked_current_root_is_not_stale(tmp_path):
    root = tmp_path / "current-vco"
    _plant(root / "vct-module.json")
    python = root / ".venv" / "bin" / "python"
    _plant(python, "#!/bin/sh\n")
    alias = tmp_path / "current-alias"
    _symlink(alias, root, target_is_directory=True)
    entry = _entry(str(alias / ".venv" / "bin" / "python"), "serve.py")
    assert _scan({"weaviate-kg": entry}, tmp_path) == []


def test_current_install_venv_python_symlink_chain_is_not_stale(tmp_path):
    root = tmp_path / "current-vco"
    _plant(root / "vct-module.json")
    outside = _plant(tmp_path / "system-python", "#!/bin/sh\n")
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    _symlink(venv_bin / "python3", outside)
    python = venv_bin / "python"
    _symlink(python, "python3")
    entry = _entry(str(python), "-m", "claude_mcp_servers.weaviate_mcp.server")
    assert _scan({"weaviate-kg": entry}, tmp_path) == []


def test_symlinked_current_root_with_missing_leaf_is_not_stale(tmp_path):
    root = tmp_path / "current-vco"
    _plant(root / "vct-module.json")
    (root / ".venv" / "bin").mkdir(parents=True)
    alias = tmp_path / "current-alias"
    _symlink(alias, root, target_is_directory=True)
    candidate = alias / ".venv" / "bin" / "python"
    assert not candidate.exists()
    entry = _entry(str(candidate), "serve.py")
    assert _scan({"weaviate-kg": entry}, tmp_path) == []


def test_windows_case_variant_of_current_root_is_not_stale(tmp_path):
    target = tmp_path / ".claude.json"
    command = r"c:\users\user\vco\.venv\Scripts\python.exe"
    target.write_text(
        json.dumps({"mcpServers": {"weaviate-kg": _entry(command, "serve.py")}}),
        encoding="utf-8",
    )
    stale = _scan_stale_mcp_entries(
        Path(r"C:\Users\user\vco"), target, is_clone=lambda _d: True
    )
    assert stale == []


@pytest.mark.parametrize("shape", ["venv", "claude_mcp_servers"])
def test_another_orchestrator_clone_is_stale(tmp_path, shape):
    old = tmp_path / "old-vco"
    _plant(old / "vct-module.json")
    if shape == "venv":
        path = old / ".venv" / "bin" / "python"
    else:
        path = old / "claude_mcp_servers" / "weaviate_mcp" / "server.py"
    stale = _scan({"weaviate-kg": _entry(str(path), "serve.py")}, tmp_path)
    assert [(name, p) for name, p, _ in stale] == [("weaviate-kg", str(path))]


def test_entry_inside_current_root_is_not_stale(tmp_path):
    root = tmp_path / "current-vco"
    python = root / ".venv" / "bin" / "python"
    server = root / "claude_mcp_servers" / "weaviate_mcp" / "server.py"
    assert _scan({"weaviate-kg": _entry(str(python), str(server))}, tmp_path) == []


def test_sibling_prefix_root_is_stale_only_when_it_is_a_clone(tmp_path):
    """M-3: ``<root>-tools`` is outside the current root (component boundary);
    it is stale exactly when it is itself an orchestrator clone."""
    sibling = tmp_path / "current-vco-tools"
    sibling.mkdir()
    python = sibling / ".venv" / "bin" / "python"
    servers = {"weaviate-kg": _entry(str(python), "serve.py")}
    assert _scan(servers, tmp_path) == []
    _plant(sibling / "vct-module.json")
    assert _flagged_paths(_scan(servers, tmp_path)) == [str(python)]


@pytest.mark.parametrize("row", IDENTITY_ROWS, ids=[r["name"] for r in IDENTITY_ROWS])
def test_stale_answers_exactly_what_the_identity_rule_answers(tmp_path, row):
    """One rule, no second one: the directory above the marker is flagged iff
    ``is_orchestrator_clone`` says so — including the damaged / id-less manifest
    rows, which the identity rule answers "not a clone"."""
    base = tmp_path / "case"
    for rel, content in row["files"].items():
        if content == "@orchestrator":
            content = CLONE_MANIFEST
        _plant(base.joinpath(*rel.split("/")), content)
    root = base.joinpath(*row["dir"].split("/"))
    python = root / ".venv" / "bin" / "python"
    assert orchestrator_identity.is_orchestrator_clone(root) is row["expect"]
    stale = _scan({"mcp": _entry(str(python), "serve.py")}, tmp_path)
    assert bool(stale) is row["expect"]


@pytest.mark.parametrize("row", ALIAS_ROWS, ids=[r["name"] for r in ALIAS_ROWS])
def test_stale_alias_rows_agree_with_the_same_directory_rule(tmp_path, row, monkeypatch):
    """MUST MATCH ``stale_mcp.rs::stale_alias_rows_agree_with_the_same_directory_rule``.

    An EXISTING candidate root is the current install when it is the same
    directory as the install root — a ``subst`` drive, a junction, an 8.3
    spelling of it — so the identity rule never sees it. The disk answers are
    injected because a POSIX host cannot create these paths (the identity probe
    says "clone" for every root, so only the same-directory rule can keep the
    first three entries). A root that cannot be reached is unknown whatever
    else is true of it.
    """
    consulted = []
    monkeypatch.setattr(
        _install_mcp,
        "_same_install_directory",
        lambda root, install_root: consulted.append((root, install_root))
        or row["same_directory"],
    )
    install_root = Path(row["install_root"])
    target = tmp_path / ".claude.json"
    target.write_text(
        json.dumps({"mcpServers": {"custom-mcp": _entry(row["command"], row["first_arg"])}}),
        encoding="utf-8",
    )
    state = True if row["root_state"] == "exists" else None
    stale = _scan_stale_mcp_entries(
        install_root,
        target,
        is_clone=lambda _d: True,
        root_state=lambda _d: state,
    )
    assert bool(stale) is row["expect_stale"], row["name"]
    # The probe is asked only of an existing root, and only it can keep the
    # entry here: a kept entry went through it, a flagged one went past it.
    assert bool(consulted) is (state is True), row["name"]
    if consulted:
        # It compares a candidate root (the directory above the entry's
        # install marker) with the install root, nothing else.
        assert {install_root for _, install_root in consulted} == {install_root}
        candidate_roots = {
            orchestrator_identity.orchestrator_root_candidate(value)
            for value in (row["command"], row["first_arg"])
        }
        assert {str(root) for root, _ in consulted} <= candidate_roots, row["name"]


def test_same_install_directory_is_the_same_directory_not_the_same_spelling(tmp_path):
    """The production probe: two spellings of ONE directory are the same; a
    sibling is not; a path that does not exist answers False, never raises."""
    real = tmp_path / "real-vco"
    real.mkdir()
    alias = tmp_path / "alias-vco"
    _symlink(alias, real, target_is_directory=True)
    sibling = tmp_path / "real-vco-tools"
    sibling.mkdir()
    assert _install_mcp._same_install_directory(real, real)
    assert _install_mcp._same_install_directory(real, alias)
    assert _install_mcp._same_install_directory(alias, real)
    assert _install_mcp._same_install_directory(tmp_path / "alias-vco" / ".", real)
    assert not _install_mcp._same_install_directory(real, sibling)
    assert not _install_mcp._same_install_directory(alias, sibling)
    assert not _install_mcp._same_install_directory(real, tmp_path / "missing")
    assert not _install_mcp._same_install_directory(tmp_path / "missing", real)


def test_unreadable_manifest_follows_the_identity_rule(tmp_path):
    """An unreadable manifest is no identity: ``manifest_id`` answers ``None``,
    so the path is not flagged — the answer ``is_orchestrator_clone`` gives."""
    old = tmp_path / "old-vco"
    manifest = _plant(old / "vct-module.json")
    manifest.chmod(0o000)
    if os.access(manifest, os.R_OK):  # a privileged user reads anything
        pytest.skip("running with privileges that ignore file modes")
    python = old / ".venv" / "bin" / "python"
    assert orchestrator_identity.is_orchestrator_clone(old) is False
    assert _scan({"weaviate-kg": _entry(str(python), "serve.py")}, tmp_path) == []


# ── Windows shapes, pure path logic (probe injected) ──────────────────────

WIN_CASES = [
    pytest.param(WIN + r"\some-module\.venv\Scripts\python.exe",
                 WIN + r"\some-module\mcp\server.py", [],
                 id="module repo venv and its server (field report)"),
    pytest.param("c:/Users/user/some-module/.venv/Scripts/python.exe", "serve.py", [],
                 id="lowercase drive, forward slashes"),
    pytest.param(r"\\server\share\some-module\.venv\Scripts\python.exe", "serve.py", [],
                 id="UNC module repo"),
    pytest.param(WIN + r"\plain-project\.venv\Scripts\python.exe", "serve.py", [],
                 id="plain project venv"),
    pytest.param(WIN + r"\old-vco\.venv\Scripts\python.exe", "serve.py",
                 [WIN + r"\old-vco\.venv\Scripts\python.exe"],
                 id="another clone's venv"),
    pytest.param(WIN + r"\old-vco\claude_mcp_servers\weaviate_mcp\server.py", "serve.py",
                 [WIN + r"\old-vco\claude_mcp_servers\weaviate_mcp\server.py"],
                 id="another clone's claude_mcp_servers"),
    pytest.param(r"\\server\share\old-vco\.venv\Scripts\python.exe", "serve.py",
                 [r"\\server\share\old-vco\.venv\Scripts\python.exe"],
                 id="UNC another clone's venv"),
]


@pytest.mark.parametrize("command, first_arg, expected", WIN_CASES)
def test_windows_shapes(tmp_path, command, first_arg, expected):
    probe = _probe([WIN + r"\old-vco", r"\\server\share\old-vco"])
    assert _flagged_paths(_scan({"mcp": _entry(command, first_arg)}, tmp_path, probe)) == expected


NO_PROBE_CASES = [
    pytest.param("/usr/local/bin/some-mcp", "serve.py", id="no marker"),
    pytest.param("npx", "-y", id="bare command"),
    pytest.param(".venv/bin/python", "serve.py", id="not absolute"),
    pytest.param("/.venv/bin/python", "serve.py", id="marker is the first component"),
    pytest.param("/opt/tools/my.venv/bin/python", "serve.py", id=".venv is not a whole component"),
    pytest.param("/opt/tools/claude_mcp_servers_backup/x.py", "serve.py",
                 id="claude_mcp_servers is not a whole component"),
]


@pytest.mark.parametrize("command, first_arg", NO_PROBE_CASES)
def test_no_marker_component_never_reaches_the_disk(tmp_path, command, first_arg):
    assert _scan({"mcp": _entry(command, first_arg)}, tmp_path, _never_probed) == []


def test_temp_config_symlink_chain_scan_auto_scrub_and_uninstall(tmp_path):
    root = tmp_path / "current-vco"
    _plant(root / "vct-module.json")
    system_python = _plant(tmp_path / "system-python", "#!/bin/sh\n")
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    _symlink(venv_bin / "python3", system_python)
    _symlink(venv_bin / "python", "python3")
    current_python = str(venv_bin / "python")

    old = tmp_path / "removed-vco"
    old_python = old / ".venv" / "bin" / "python"
    old_server = old / "claude_mcp_servers" / "custom_mcp" / "server.py"
    third_party_python = _plant(
        tmp_path / "third-party" / ".venv" / "bin" / "python", "#!/bin/sh\n"
    )
    target = tmp_path / ".claude.json"
    target.write_text(json.dumps({"mcpServers": {
        "weaviate-kg": _entry(current_python, "serve.py"),
        "mermaid": _entry(current_python, "-m", "claude_mcp_servers.wrappers.mermaid_proxy"),
        "custom-mcp": _entry(str(old_python), str(old_server)),
        "custom-third-party": _entry(str(third_party_python), "serve.py"),
    }}), encoding="utf-8")

    stale = _scan_stale_mcp_entries(root, target)
    assert [name for name, _path, _entry in stale] == ["custom-mcp"]
    assert _install_mcp.auto_scrub_mcp_entries(root, target) == ["mermaid"]
    assert _install_mcp.uninstall_scrub_mcp_names(root, target) == ["weaviate-kg"]
    data = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]
    assert data["weaviate-kg"]["command"] == current_python
    assert data["custom-mcp"]["command"] == str(old_python)
    assert data["custom-third-party"]["command"] == str(third_party_python)


@pytest.mark.skipif(os.name == "nt", reason="on Windows a backslash IS the separator")
def test_posix_sibling_with_a_backslash_in_its_name_is_never_scrubbed(tmp_path):
    """The destructive consequence of the ownership rule, not only the
    predicate. ``current-vco\\tools`` is a sibling directory of the install
    root (``\\`` is a filename byte on POSIX): the ordinary update's auto-scrub
    and the uninstall scrub must both leave its entries alone."""
    root = tmp_path / "current-vco"
    _plant(root / "vct-module.json")
    sibling = tmp_path / "current-vco\\tools"
    sibling_python = _plant(sibling / ".venv" / "bin" / "python", "#!/bin/sh\n")
    servers = {
        "mermaid": _entry(str(sibling_python), "-m", "claude_mcp_servers.wrappers.mermaid_proxy"),
        "excalidraw": _entry(str(sibling_python), "-m", "claude_mcp_servers.wrappers.excalidraw_proxy"),
        "playwright": _entry(str(sibling_python), "serve.py"),
    }
    target = tmp_path / ".claude.json"
    target.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    assert _install_mcp.auto_scrub_mcp_entries(root, target) == []
    assert _install_mcp.uninstall_scrub_mcp_names(root, target) == []
    assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"] == servers
    assert not orchestrator_identity.path_sits_inside_install_root(str(root), str(sibling_python))


def test_venv_directory_symlinked_out_of_the_clone_never_costs_an_entry(tmp_path):
    """WIRING PIN (green before and after F1d — it fixes nothing, it records
    the limit). A clone whose ``.venv`` directory is a symlink to a venv
    outside it makes that install's OWN entries read outside the root. Every
    deleting caller acts on INSIDE only, so for the CURRENT install nothing
    is removed; the stale scan reports nothing either, because the directory
    above the entry's marker is the install root itself (the same-directory
    rule: it is nobody's leftover). For a REMOVED install the same paths read
    inside it and are scrubbed as that install's leftovers, symlink or not."""
    root = tmp_path / "current-vco"
    _plant(root / "vct-module.json")
    shared = tmp_path / "shared-venv"
    _plant(shared / "bin" / "python", "#!/bin/sh\n")
    _symlink(root / ".venv", shared, target_is_directory=True)
    removed = tmp_path / "removed-vco"
    target = tmp_path / ".claude.json"
    names = ["mermaid", "excalidraw", "playwright"]
    for install_root in (root, removed):
        python = install_root / ".venv" / "bin" / "python"
        servers = {
            "mermaid": _entry(str(python), "-m", "claude_mcp_servers.wrappers.mermaid_proxy"),
            "excalidraw": _entry(str(python), "-m", "claude_mcp_servers.wrappers.excalidraw_proxy"),
            "playwright": _entry(str(python), "serve.py"),
        }

        def write() -> None:
            target.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

        def on_disk() -> list[str]:
            return list(json.loads(target.read_text(encoding="utf-8"))["mcpServers"])

        # Windows compares the text of a path only: the link is not seen there.
        if install_root == root and os.name != "nt":
            assert not _install_mcp._mcp_entry_path_inside_install_root(
                servers["mermaid"], install_root
            )
            write()
            assert _install_mcp.auto_scrub_mcp_entries(root, target) == []
            assert on_disk() == names
            assert _install_mcp.uninstall_scrub_mcp_names(root, target) == []
            # The file is untouched, and the scan names nobody's leftover: the
            # directory above each entry's marker is the install root itself.
            assert _scan_stale_mcp_entries(root, target) == []
            assert on_disk() == names
        else:
            assert _install_mcp._mcp_entry_path_inside_install_root(
                servers["mermaid"], install_root
            )
            write()
            assert _install_mcp.uninstall_scrub_mcp_names(install_root, target) == names
            assert _install_mcp.auto_scrub_mcp_entries(install_root, target) == names[:2]
            assert on_disk() == ["playwright"]


# ── callers: detection text and the rewrite path ──────────────────────────


def test_detection_ignores_a_module_repo_entry(tmp_path):
    repo = _module_repo(tmp_path)
    python = repo / ".venv" / "bin" / "python"
    target = tmp_path / ".claude.json"
    target.write_text(
        json.dumps({"mcpServers": {"some-module-mcp": _entry(str(python), "serve.py")}}),
        encoding="utf-8",
    )
    report = DeferralReport()
    _detect_stale_mcp_entries(tmp_path / "current-vco", target, report)
    assert report.entries == []


def test_detection_text_names_another_orchestrator_clone(tmp_path):
    old = tmp_path / "old-vco"
    _plant(old / "vct-module.json")
    python = old / ".venv" / "bin" / "python"
    target = tmp_path / ".claude.json"
    target.write_text(
        json.dumps({"mcpServers": {"weaviate-kg": _entry(str(python), "serve.py")}}),
        encoding="utf-8",
    )
    report = DeferralReport()
    _detect_stale_mcp_entries(tmp_path / "current-vco", target, report)
    (entry,) = report.entries
    assert entry.condition_id == "stale_mcp_entry"
    assert "another orchestrator clone" in entry.detected


def test_detection_reports_a_removed_clone_entry(tmp_path):
    server = tmp_path / "removed-vco" / "claude_mcp_servers" / "custom_mcp" / "server.py"
    target = tmp_path / ".claude.json"
    target.write_text(
        json.dumps({"mcpServers": {"custom-mcp": _entry(str(server))}}),
        encoding="utf-8",
    )
    report = DeferralReport()
    _detect_stale_mcp_entries(tmp_path / "current-vco", target, report)
    (entry,) = report.entries
    assert entry.condition_id == "stale_mcp_entry"
    assert str(server) in entry.detected


def test_rewrite_path_never_sees_a_non_clone_entry(tmp_path):
    """``install._rewrite_stale_mcp_entries`` consumes the scan and nothing
    else: with only a module-repo entry registered there is nothing to prompt
    for, no deferral, and the file is byte-for-byte untouched."""
    repo = _module_repo(tmp_path)
    python = repo / ".venv" / "bin" / "python"
    server = repo / "mcp" / "server.py"
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    target = fake_home / ".claude.json"
    target.write_text(
        json.dumps({"mcpServers": {"some-module-mcp": _entry(str(python), str(server))}},
                   indent=2),
        encoding="utf-8",
    )
    before = target.read_text(encoding="utf-8")
    prompts: list[str] = []

    def record(prompt):
        prompts.append(prompt)
        return "y"

    report = DeferralReport()
    with mock.patch.dict(os.environ, {"VCT_USER_HOME_OVERRIDE": str(fake_home)}):
        install._rewrite_stale_mcp_entries(
            tmp_path / "current-vco", report,
            input_fn=record, output_fn=lambda *a, **kw: None,
        )
    assert report.entries == []
    assert prompts == []
    assert target.read_text(encoding="utf-8") == before
    assert [p.name for p in fake_home.iterdir()] == [".claude.json"]


def test_a_lock_left_by_a_dead_process_does_not_block_the_registration(tmp_path, monkeypatch):
    """A writer that crashed while holding the lock must not fail every later
    one; a live or unreadable holder keeps it."""
    ticks = iter(range(0, 100_000))
    monkeypatch.setattr(_install_mcp.time, "time", lambda: float(next(ticks)))
    monkeypatch.setattr(_install_mcp.time, "sleep", lambda _s: None)
    target = tmp_path / ".claude.json"
    target.write_text("{}", encoding="utf-8")
    lock = tmp_path / ".claude.json.lock"
    child = subprocess.Popen([sys.executable, "-c", ""], env=child_env())
    child.wait()
    lock.write_text(str(child.pid), encoding="ascii")
    result, errors = _install_mcp._locked_json_edit(target, lambda data: data.update(a=1) or "ok")
    assert (result, errors) == ("ok", [])
    assert not lock.exists()
    for holder in (str(os.getpid()), "junk"):
        lock.write_text(holder, encoding="ascii")
        _result, errors = _install_mcp._locked_json_edit(target, lambda data: "never")
        assert errors and "could not acquire lock" in errors[0]
        assert lock.read_text(encoding="ascii") == holder
