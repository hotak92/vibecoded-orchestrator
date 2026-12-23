# SPDX-License-Identifier: AGPL-3.0-or-later
"""v0.2.111 PN-6 — the GUI side of two cross-language facts, pinned on both sides.

* ``network.bind_host``: the ONE preference that widens VCO's published ports
  (owner ruling 2026-12-16). Python owns the key
  (:data:`vco_lib.launcher_db_reader.APP_STATE_KEY_NETWORK_BIND_HOST`) and the two values
  (:data:`vco_lib.compose_env.BIND_HOST_VALUES`); the launcher writes the row through
  ``commands/network_bind_host.rs``. A key or a value that drifts is a toggle that writes a
  row nobody reads, or an address the installer refuses.
* The cached "GPU used" verdict: ``vco_lib/gpu_verify.py`` writes
  ``<install root>/.claude/state/local_models_gpu.json``; the Services page reads it through
  ``commands/local_models_gpu_verdict.rs`` and renders it through
  ``launcher/src/lib/api/local_models_gpu.ts``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMANDS = REPO_ROOT / "launcher" / "src-tauri" / "src" / "commands"
LIB_RS = REPO_ROOT / "launcher" / "src-tauri" / "src" / "lib.rs"
LOADERS_TS = REPO_ROOT / "launcher" / "src" / "lib" / "preferences" / "loaders.ts"
PREFS_PAGE = REPO_ROOT / "launcher" / "src" / "routes" / "preferences" / "+page.svelte"
NETWORK_TS = REPO_ROOT / "launcher" / "src" / "lib" / "network-bind-host.ts"
GPU_TS = REPO_ROOT / "launcher" / "src" / "lib" / "api" / "local_models_gpu.ts"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _rust_str_const(rust: str, name: str) -> str:
    """The VALUE of ``pub const <name>: &str = "..."`` — the declaration, never a
    mention in a comment, a log line or a doc string (a source scan is no pin)."""
    m = re.search(rf'pub const {name}: &str = "([^"]*)";', rust)
    assert m, f"Rust declares no string constant {name}"
    return m.group(1)


def _rust_str_array(rust: str, name: str) -> tuple[str, ...]:
    """The elements of ``pub const <name>: [&str; N] = [...]``, in order."""
    m = re.search(rf"(?:pub )?const {name}: \[&str; \d+\] = \[([^]]*)\];", rust)
    assert m, f"Rust declares no string array {name}"
    return tuple(re.findall(r'"([^"]*)"', m.group(1)))


# ── network.bind_host ───────────────────────────────────────────────────────


def test_rust_key_mirrors_the_python_key() -> None:
    from vco_lib import launcher_db_reader as ldr

    rust = _read(COMMANDS / "network_bind_host.rs")
    assert (
        _rust_str_const(rust, "APP_STATE_NETWORK_BIND_HOST")
        == ldr.APP_STATE_KEY_NETWORK_BIND_HOST
    )


def test_rust_values_mirror_the_python_values() -> None:
    from vco_lib import compose_env as ce

    rust = _read(COMMANDS / "network_bind_host.rs")
    assert _rust_str_const(rust, "BIND_HOST_LOOPBACK") == ce.BIND_HOST_LOOPBACK
    assert _rust_str_const(rust, "BIND_HOST_ALL") == ce.BIND_HOST_ALL


def test_the_switch_is_registered_read_by_the_registry_and_written_by_the_page() -> (
    None
):
    lib_rs = _read(LIB_RS)
    loaders = _read(LOADERS_TS)
    page = _read(PREFS_PAGE)
    for command in ("get_network_bind_host", "set_network_bind_host"):
        assert f"commands::network_bind_host::{command}" in lib_rs, (
            f"{command} not registered with Tauri"
        )
    assert re.search(r"\(\s*'get_network_bind_host'", loaders), (
        "the loader registry never reads the row"
    )
    assert re.search(r"\(\s*'set_network_bind_host'", page), (
        "the Preferences page never writes the row"
    )
    # The switch is in the page's handler map once, and its section is lazy-loaded with its key.
    assert len(re.findall(r"\bnetworkBindHost:\s*loadNetworkBindHost\b", page)) == 1
    assert re.search(
        r"use:lazySection=\{\{ loaders, keys: \[[^\]]*'networkBindHost'", page
    )


def test_the_page_warning_names_the_passwordless_knowledge_graph_and_the_update() -> (
    None
):
    text = _read(NETWORK_TS)
    assert re.search(r"knowledge graph .* has no password", text, re.IGNORECASE)
    assert "python install.py --update" in text


def test_python_reads_only_the_two_values_and_defaults_to_loopback(
    capsys: "pytest.CaptureFixture[str]",
) -> None:
    """The reader half the toggle feeds (``vco_lib.compose_env.network_bind_host``)."""
    from vco_lib import compose_env as ce

    assert ce.network_bind_host(lambda key: None) == ce.BIND_HOST_LOOPBACK
    assert (
        ce.network_bind_host({"network.bind_host": "0.0.0.0"}.__getitem__)
        == ce.BIND_HOST_ALL
    )
    assert (
        ce.network_bind_host({"network.bind_host": "::"}.__getitem__)
        == ce.BIND_HOST_LOOPBACK
    )
    assert "::" in capsys.readouterr().err


# ── the cached GPU verdict ──────────────────────────────────────────────────


def test_rust_reads_the_cache_path_python_writes() -> None:
    from vco_lib import gpu_verify as gv

    rust = _read(COMMANDS / "local_models_gpu_verdict.rs")
    assert _rust_str_array(rust, "GPU_STATE_REL") == gv.GPU_STATE_REL.parts
    assert "commands::local_models_gpu_verdict::get_local_models_gpu_verdict" in _read(
        LIB_RS
    )


def test_the_verdict_kinds_are_the_same_on_all_three_sides() -> None:
    """Python writes the kinds; Rust and TS must know each one (an unknown kind shows nothing,
    so a NEW kind that neither side lists would be silently invisible)."""
    from vco_lib import gpu_verify as gv

    kinds = {gv.GPU_OK, gv.GPU_MISSING, gv.GPU_UNKNOWN, gv.GPU_SKIP}
    rust = _read(COMMANDS / "local_models_gpu_verdict.rs")
    ts = _read(GPU_TS)
    assert set(_rust_str_array(rust, "KNOWN_KINDS")) == kinds
    union = re.search(r"export type GpuVerdictKind = ([^;]+);", ts)
    assert union, "GpuVerdictType union not found"
    assert set(re.findall(r"'([a-z-]+)'", union.group(1))) == kinds


def test_the_services_page_reads_the_verdict_through_the_launcher_never_the_filesystem() -> (
    None
):
    ts = _read(GPU_TS)
    page = _read(
        REPO_ROOT / "launcher" / "src" / "routes" / "services" / "+page.svelte"
    )
    assert re.search(r"\(\s*'get_local_models_gpu_verdict'", ts)
    assert "readFile" not in ts and "fs" not in ts.replace("fs::", "")
    assert re.search(r"\bgetLocalModelsGpuVerdict\(\)", page)
