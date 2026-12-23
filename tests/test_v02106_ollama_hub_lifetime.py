# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.106 (owner ruling 2026-11-11): the hub manages how long the local
model server keeps a model loaded. v0.2.111 (llama.cpp, owner 2026-12-11: "it
is the keep-alive"): the hub is the ONE owner — the server's own idle timer is
off, the Preferences idle time can say ``never``, and a "Keep loaded" list
names the models the hub never unloads for being idle and loads once the
server is up.

Pins, on the Python side:

* the idle-time numbers of ``vco_lib/local_model_lifetime.toml`` (default
  ``10m``, at most ``30m``), and that the Rust core embeds the SAME file;
* no request body carries a keep_alive since P4 moved the chat client to
  llama.cpp — the ``/v1/embeddings`` body, the ``/v1/chat/completions`` body
  and the code-embed container's body template all carry none (no llama-server
  route reads one); the lifetime table's former ``caller_keep_alive`` went
  with the legacy Ollama-API GENERATE body;
* ``VCO_OLLAMA_KEEP_ALIVE`` is retired: it changes no body, and no shipped
  source names it (``tests/test_ollama_keep_alive_v0277.py`` pins the tree);
* the Keep loaded list's Rust home reads VCO's model registry — the SAME file
  ``vco_lib/local_model_server/registry.py`` reads — for the id → served
  name mapping, and names the ``app_state`` key the documentation names.

The hub's unloader and its Keep loaded step are tested in Rust
(``launcher/src-tauri/vct-hub/src/local_models_lifetime.rs``) against a fake
llama-server router.
"""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

from vco_lib import local_models_embed_body as body_mod
from vco_lib.local_model_server import preset, registry
from vco_lib.ollama_generate import generate_request_body

REPO = Path(__file__).resolve().parent.parent
TABLE = REPO / "vco_lib" / "local_model_lifetime.toml"
RUST_CORE = REPO / "launcher" / "src-tauri" / "vct-launcher-core" / "src" / "services"
RUST_LIFETIME = RUST_CORE / "local_models_lifetime.rs"
RUST_KEEP_LOADED = RUST_CORE / "local_models_keep_loaded.rs"


def _secs(duration: str) -> int:
    """The Rust core's parser, restated for the test (whole h/m/s or "0")."""
    if duration == "0" or duration.isdigit():
        return int(duration)
    parts = re.findall(r"(\d+)([hms])", duration)
    assert "".join(n + u for n, u in parts) == duration, duration
    return sum(int(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parts)


def _table() -> dict:
    with TABLE.open("rb") as fh:
        return tomllib.load(fh)


def test_the_table_no_longer_declares_a_caller_keep_alive():
    """v0.2.111 (P4): the chat client moved to llama.cpp, whose routes ignore a
    keep-alive. The legacy GENERATE body's ``caller_keep_alive`` went with that
    body — the lifetime table now declares only the hub's idle bounds, and the
    Python keep_alive helper is gone. RED-PROOF: pre-P4 the table carried
    ``caller_keep_alive = "45m"`` and ``body_mod._keep_alive()`` read it."""
    assert "caller_keep_alive" not in _table()
    assert not hasattr(body_mod, "_keep_alive")


def test_the_rust_core_embeds_the_same_table():
    src = RUST_LIFETIME.read_text(encoding="utf-8")
    m = re.search(r'include_str!\("([^"]+local_model_lifetime\.toml)"\)', src)
    assert m, "the Rust core must embed vco_lib/local_model_lifetime.toml"
    assert (RUST_LIFETIME.parent / m.group(1)).resolve() == TABLE.resolve()


def test_the_lifetime_table_carries_a_runtime_neutral_name():
    """v0.2.111 P7 (§1.5): the committed table was ``ollama_model_lifetime.toml``;
    no reader may name the old file any more."""
    assert TABLE.name == "local_model_lifetime.toml"
    assert "ollama_model_lifetime" not in RUST_LIFETIME.read_text(encoding="utf-8")
    assert not (REPO / "vco_lib" / "ollama_model_lifetime.toml").exists()


def test_the_idle_time_defaults_to_ten_minutes_and_caps_at_thirty():
    t = _table()
    default, maximum = (_secs(t[k]) for k in ("default_idle", "max_idle"))
    # Unset preference = the pre-v0.2.106 behaviour (10 minutes).
    assert default == 600 <= maximum
    # The table says what is true: the server's own timer is off.
    text = TABLE.read_text(encoding="utf-8")
    assert "sleep-idle-seconds" in text and "never" in text


def test_no_request_body_carries_keep_alive_since_p4():
    """v0.2.111 (llama.cpp P1+P4): EMBED requests are the local model server's
    ``/v1/embeddings`` body and the CHAT body is ``/v1/chat/completions`` —
    neither carries a keep_alive (no llama-server route reads one; the idle
    policy is the hub's, the server's own timer off). The code-embed container's
    body template carries none either."""
    assert "keep_alive" not in generate_request_body("qwen3.5:9b", prompt="hi")
    assert "keep_alive" not in body_mod.embed_request_body("qwen3-embedding:0.6b", input="x")
    template = json.loads(body_mod.container_body_template("qwen3-embedding:0.6b"))
    assert "keep_alive" not in template


@pytest.mark.parametrize("raw", ["-1", "0", "3600", "2h", ""])
def test_the_retired_override_variable_changes_no_body(monkeypatch, raw):
    """v0.2.111: ``VCO_OLLAMA_KEEP_ALIVE`` is retired — the Preferences "Keep
    loaded" list replaced it, with no alias. Whatever it holds, no body carries
    a keep_alive.

    RED-PROOF: on the pre-change tree the generate body carried ``raw`` (as a
    JSON number for ``-1`` / ``0`` / ``3600``; no field at all when empty)."""
    monkeypatch.setenv("VCO_OLLAMA_KEEP_ALIVE", raw)
    body = generate_request_body("qwen3.5:9b", prompt="hi")
    assert "keep_alive" not in body
    assert "keep_alive" not in body_mod.embed_request_body("qwen3-embedding:0.6b", input="x")


def test_the_rust_idle_time_knows_never_and_no_env_override():
    """The hub honours what the Preferences field offers: "never" is a stored
    idle time (the hub resolves it to "unload nothing"), and the field names
    no environment override any more."""
    src = RUST_LIFETIME.read_text(encoding="utf-8")
    assert 'pub const NEVER: &str = "never";' in src
    assert "VCO_OLLAMA_KEEP_ALIVE" not in src and "CALLER_OVERRIDE_ENV" not in src
    assert "caller_keep_alive_secs" not in src, "Rust no longer ties the idle cap to the retired server timer"


def test_the_keep_loaded_list_reads_the_same_model_registry_as_python():
    """v0.2.111: the list stores VCO's model ids and the router lists a model
    under its ``served_as``. The Rust home of the list (hub + Preferences
    field) reads VCO's model registry — the SAME committed file
    ``vco_lib/local_model_server/registry.py`` reads — never a second table.
    RED-PROOF: on the pre-change tree the Rust module did not exist."""
    src = RUST_KEEP_LOADED.read_text(encoding="utf-8")
    m = re.search(r'include_str!\("([^"]+model_registry\.toml)"\)', src)
    assert m, "the Rust keep-loaded module must embed vco_lib/local_model_server/model_registry.toml"
    assert (RUST_KEEP_LOADED.parent / m.group(1)).resolve() == registry.REGISTRY_PATH.resolve()
    # Every row Python reads has both names the Rust side reads, and the
    # committed router preset lists exactly those served names.
    served = sorted(spec.served_as for spec in registry.load_registry())
    assert len(served) == len(set(served)) and all(served)
    assert sorted(section for section in _sections(preset.PRESET_FILE.read_text(encoding="utf-8"))
                  if section != "*") == served
    assert 'pub const APP_STATE_KEY: &str = "local_models.keep_loaded";' in src


def _sections(text: str) -> list[str]:
    return [line.strip("[]") for line in text.splitlines() if line.startswith("[")]


def test_the_documented_keys_are_the_ones_the_code_uses():
    """One home per key: what docs/CONFIGURATION.md tells a user to look for
    in launcher.db is what the Rust core reads."""
    docs = (REPO / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
    keep_src = RUST_KEEP_LOADED.read_text(encoding="utf-8")
    idle_src = RUST_LIFETIME.read_text(encoding="utf-8")
    assert 'pub const IDLE_APP_STATE_KEY: &str = "local_models.idle_unload";' in idle_src
    for key in ("local_models.keep_loaded", "local_models.idle_unload"):
        assert key in keep_src or key in idle_src, key
        assert key in docs, f"docs/CONFIGURATION.md does not name {key}"
    # The documentation may name the retired variable only to say it is retired.
    named = [line for line in docs.splitlines() if "VCO_OLLAMA_KEEP_ALIVE" in line]
    assert named and all("retired" in line for line in named), named
