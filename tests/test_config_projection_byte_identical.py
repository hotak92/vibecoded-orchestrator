# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Byte-layout pins for ``apply_project_env`` (Python), inherited from the
former Rust env writer.

Phase 0.B required the Python contract to produce byte-identical surface
output to the Rust legacy writer before production callers could flip to
the Python CLI. They flipped (Phase 0.B Part 2), and the Rust writer —
which had no production caller left — was deleted in v0.2.97 together
with the Rust unit tests these assertions were copied from
(``..._creates_both_paths``, ``..._emits_begin_end_markers``,
``..._never_emits_github_token_value``, …).

Python is therefore now the byte-layout source of truth, and THIS file is
the only pin of that layout: the assertions below are what the Rust tests
asserted, kept so the on-disk shape users already have does not drift
("why did my settings.json reformat"). The one Rust helper still live on
this contract is ``merge_claude_env_managed_block`` (the launcher's
unregister strip splices the managed block out with it); its marker tests
remain in ``projects_v2.rs``.

Run: pytest tests/test_config_projection_byte_identical.py -v
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vco_lib.config_projection import (
    CLAUDE_ENV_MANAGED_BEGIN,
    CLAUDE_ENV_MANAGED_END,
    apply_project_env,
)


# ─── Fixture: "My Test" project — the Rust test's pinned input ──────────


def _my_test_bundle(project_root: Path) -> dict:
    """Mirror of ``ProjectEnvSettings::with_defaults("My Test")``.

    Pulled from the Rust source:
      * project_name = "My Test"
      * KG_COLLECTION = "MyTest_KnowledgeGraph" (sanitized "My Test"
        → "MyTest" + "_KnowledgeGraph")
      * DEVELOPMENT_COLLECTION = "MyTest_Development"
      * SHARED_KG_COLLECTION = "VibeCodedOrchestrator_KnowledgeGraph"
        (the post-v0.2.23 B1 capital-C "VibeCoded" default)
      * SHARED_KG_WRITE_DISABLED / SHARED_KG_OPT_OUT = "false"
      * CODE_GRAPH_PROJECT = "MyTest"
      * ACTIVE_EMBEDDING = "qwen3"
      * WEAVIATE_URL = "http://localhost:8081"
      * LOCAL_MODELS_URL = "http://localhost:11435"
      * CODE_EMBED_URL = "http://localhost:11440"
    """
    return {
        "canonical_env": {
            "KG_COLLECTION": "MyTest_KnowledgeGraph",
            "DEVELOPMENT_COLLECTION": "MyTest_Development",
            "SHARED_KG_COLLECTION": "VibeCodedOrchestrator_KnowledgeGraph",
            "SHARED_KG_WRITE_DISABLED": "false",
            "SHARED_KG_OPT_OUT": "false",
            "PROJECT_NAME": "My Test",
            "CODE_GRAPH_PROJECT": "MyTest",
            "ACTIVE_EMBEDDING": "qwen3",
            "WEAVIATE_URL": "http://localhost:8081",
            "WEAVIATE_PORT": "8081",
            "LOCAL_MODELS_URL": "http://localhost:11435",
            "LOCAL_MODELS_PORT": "11435",
            "CODE_EMBED_URL": "http://localhost:11440",
            "CODE_EMBED_PORT": "11440",
        },
        "project_id": "my-test-fixture",
        "project_root": project_root,
    }


# ─── claude/env parity assertions (mirrors Rust L4500-4514) ─────────────


def test_parity_claude_env_contains_canonical_exports(tmp_path: Path) -> None:
    """Mirrors Rust assertions L4504-4514:
    ``claude/env`` must contain the canonical exports with the exact
    shell-export syntax ``export KEY="value"``."""
    bundle = _my_test_bundle(tmp_path)
    apply_project_env(bundle, surfaces=["claude_env"])

    env_raw = (tmp_path / ".claude" / "env").read_text()

    # Direct lifts from Rust test L4504-4509.
    assert 'export KG_COLLECTION="MyTest_KnowledgeGraph"' in env_raw
    assert 'export PROJECT_NAME="My Test"' in env_raw
    assert 'export CODE_GRAPH_PROJECT="MyTest"' in env_raw, env_raw
    assert 'export DEVELOPMENT_COLLECTION="MyTest_Development"' in env_raw
    # B5 (2026-04-30 cleanup): CONVERSATION_COLLECTION must NOT appear.
    assert "CONVERSATION_COLLECTION" not in env_raw
    # B8 (carried from the retired Rust `rust_surfaces_do_not_write_grpc_port`):
    # GRPC_PORT is install.py's orchestrator-root key, never a per-project one.
    assert "GRPC_PORT" not in env_raw
    # Shared-KG fields propagate.
    assert (
        'export SHARED_KG_COLLECTION="VibeCodedOrchestrator_KnowledgeGraph"'
        in env_raw
    )
    assert 'export SHARED_KG_WRITE_DISABLED="false"' in env_raw
    assert 'export SHARED_KG_OPT_OUT="false"' in env_raw


def test_parity_claude_env_has_managed_markers(tmp_path: Path) -> None:
    """Inherited from the retired Rust ``..._emits_begin_end_markers`` test:
    the BEGIN and END markers must appear, with BEGIN on the first
    managed line and END after the exports."""
    bundle = _my_test_bundle(tmp_path)
    apply_project_env(bundle, surfaces=["claude_env"])

    env_raw = (tmp_path / ".claude" / "env").read_text()
    assert CLAUDE_ENV_MANAGED_BEGIN in env_raw
    assert CLAUDE_ENV_MANAGED_END in env_raw

    begin_idx = env_raw.find(CLAUDE_ENV_MANAGED_BEGIN)
    end_idx = env_raw.find(CLAUDE_ENV_MANAGED_END)
    assert begin_idx < end_idx, "BEGIN must precede END"

    # Every canonical export lives BETWEEN the markers, not outside.
    block = env_raw[begin_idx:end_idx]
    assert 'export KG_COLLECTION="MyTest_KnowledgeGraph"' in block
    assert 'export PROJECT_NAME="My Test"' in block


# ─── claude/settings.json env block parity (mirrors Rust L4520-4546) ────


def test_parity_claude_settings_env_block_has_canonical_values(
    tmp_path: Path,
) -> None:
    """Mirrors Rust assertions L4520-4546:
    ``.claude/settings.json`` must exist; ``parsed["env"]["KEY"]`` must
    match each canonical value verbatim."""
    bundle = _my_test_bundle(tmp_path)
    apply_project_env(bundle, surfaces=["claude_settings_json"])

    settings = tmp_path / ".claude" / "settings.json"
    assert settings.exists()

    parsed = json.loads(settings.read_text())
    env = parsed["env"]

    # 2026-05-01: KG_COLLECTION carries the FULL Weaviate class name.
    assert env["KG_COLLECTION"] == "MyTest_KnowledgeGraph"
    # PROJECT_NAME is the raw user-supplied name (NOT sanitized).
    assert env["PROJECT_NAME"] == "My Test"
    # PR-8 cross-PR handoff: CODE_GRAPH_PROJECT is the sanitized form.
    assert env["CODE_GRAPH_PROJECT"] == "MyTest"
    # Uppercase D for Development (case-sensitive Weaviate class).
    assert env["DEVELOPMENT_COLLECTION"] == "MyTest_Development"
    # B5 cleanup.
    conversation_leaked = "CONVERSATION_COLLECTION" in env
    assert not conversation_leaked
    # Shared-KG fields.
    assert env["SHARED_KG_COLLECTION"] == "VibeCodedOrchestrator_KnowledgeGraph"
    assert env["SHARED_KG_WRITE_DISABLED"] == "false"
    assert env["SHARED_KG_OPT_OUT"] == "false"


def test_parity_claude_settings_no_vscode_sidewrite(tmp_path: Path) -> None:
    """Mirrors Rust assertion L4495-4498 (PR-27 default behaviour):

    Default ``apply_project_env`` (no explicit surfaces) must NOT
    create ``.vscode/settings.json`` as a side-effect. The third
    surface is opt-in only."""
    bundle = _my_test_bundle(tmp_path)
    apply_project_env(bundle)  # no surfaces arg = default

    assert not (tmp_path / ".vscode" / "settings.json").exists(), (
        "PR-27 parity: default apply_project_env must NOT create "
        ".vscode/settings.json (the historical claude-code.env surface "
        "was removed because it doesn't propagate to MCP subprocesses "
        "on Linux as of Claude Code 2.1.143)."
    )


# ─── Bug-4 regression parity (mirrors PR-3 / PR-145 deep-merge) ─────────


def test_parity_settings_json_preserves_user_env_keys(tmp_path: Path) -> None:
    """Mirrors PR-3 Commit 6 (2026-05-06) Bug-4 fix:

    The Rust writer deep-merges the env sub-block, preserving user-
    added keys. Python must too. Pre-PR-3 the whole env object was
    REPLACED, dropping user keys. The Rust regression test for this
    lives in the deep-merge helper tests; we recreate the scenario
    here at the apply_project_env boundary to assert parity at the
    SAME public surface a Rust caller would observe."""
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir()
    settings_path.write_text(json.dumps({
        "env": {
            "KG_COLLECTION": "OldStaleValue",
            "OPENAI_API_BASE": "https://my-custom-host",
            "MY_DEBUG_TOGGLE": "1",
        },
        "permissions": {"allow": ["Read(/)"]},
    }, indent=2))

    bundle = _my_test_bundle(tmp_path)
    apply_project_env(bundle, surfaces=["claude_settings_json"])

    parsed = json.loads(settings_path.read_text())
    # Canonical key OVERWRITTEN with launcher's resolved value.
    assert parsed["env"]["KG_COLLECTION"] == "MyTest_KnowledgeGraph"
    # User keys PRESERVED.
    assert parsed["env"]["OPENAI_API_BASE"] == "https://my-custom-host"
    assert parsed["env"]["MY_DEBUG_TOGGLE"] == "1"
    # Sibling block PRESERVED.
    assert parsed["permissions"] == {"allow": ["Read(/)"]}


def test_parity_claude_env_preserves_lines_outside_markers(tmp_path: Path) -> None:
    """Mirrors PR-3 Commit 6 ``merge_claude_env_managed_block``
    behaviour: user lines outside BEGIN/END are byte-preserved."""
    env_path = tmp_path / ".claude" / "env"
    env_path.parent.mkdir()
    env_path.write_text(
        "# user header note\n"
        'export USER_OVERRIDE="custom-value"\n'
        f"{CLAUDE_ENV_MANAGED_BEGIN}\n"
        "# stale managed content\n"
        'export KG_COLLECTION="OldStale"\n'
        f"{CLAUDE_ENV_MANAGED_END}\n"
        "# user trailer note\n"
    )

    bundle = _my_test_bundle(tmp_path)
    apply_project_env(bundle, surfaces=["claude_env"])

    new_text = env_path.read_text()
    # User content above markers preserved.
    assert new_text.startswith("# user header note\n")
    assert 'export USER_OVERRIDE="custom-value"' in new_text
    # Managed segment refreshed.
    assert 'export KG_COLLECTION="MyTest_KnowledgeGraph"' in new_text
    assert "OldStale" not in new_text
    # User trailer preserved.
    assert "# user trailer note" in new_text


# ─── JSON formatting parity (Rust serde_json::to_string_pretty) ─────────


def test_parity_settings_json_format_2_space_indent_no_trailing_newline(
    tmp_path: Path,
) -> None:
    """Mirrors Rust's ``serde_json::to_string_pretty(&v)`` byte layout:

      * 2-space indentation.
      * No trailing newline (``fs::write(path, pretty)`` writes the
        string verbatim — serde_json's pretty does NOT add a trailing
        newline).
      * Object keys are emitted in insertion order (matches Python's
        dict insertion-order + json.dumps).
    """
    bundle = _my_test_bundle(tmp_path)
    apply_project_env(bundle, surfaces=["claude_settings_json"])

    settings = tmp_path / ".claude" / "settings.json"
    raw = settings.read_text()

    # 2-space indent: every non-empty indented line starts with "  " * N.
    # We check that nested keys are indented 2 spaces deeper than parent.
    lines = raw.splitlines()
    # Find a line that's nested inside "env": should start with "    "
    # (2 spaces for "env" being inside root, plus 2 more for the env's
    # children).
    for line in lines:
        if '"KG_COLLECTION"' in line:
            # Should be indented 4 spaces (env -> KG_COLLECTION).
            assert line.startswith("    "), (
                f"expected 4-space indent for env child, got: {line!r}"
            )
            assert not line.startswith("     "), (
                f"expected exactly 4-space indent, got >4: {line!r}"
            )
            break
    else:
        pytest.fail("KG_COLLECTION not found in serialised settings.json")

    # No trailing newline.
    assert not raw.endswith("\n"), (
        "settings.json must not end with a newline (matches Rust's "
        "serde_json::to_string_pretty + fs::write byte layout)."
    )


# ─── Real-world fixture: realistic project-a-like settings.json ────────


def test_parity_realistic_settings_round_trip(tmp_path: Path) -> None:
    """Round-trip a realistic settings.json containing user-set keys
    (KG_BASE_DIR — observed in real-world validation) plus a hooks block.

    Asserts:
      * The realistic shape survives an apply.
      * A second apply with the same bundle is byte-identical
        (idempotency under realistic content).

    This is the integration-style proof: not just the synthetic 1-key
    test, but the actual shape we see in the wild."""
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir()
    # Realistic snapshot from a real install (modulo path values).
    # A-8 (v0.2.73): KG_BASE_DIR is now a MANAGED canonical key (not a user
    # key), so a stale on-disk value must be overwritten with the bundle's
    # managed value. MY_CUSTOM_USER_VAR is the genuinely non-canonical key
    # whose survival we assert.
    settings_path.write_text(json.dumps({
        "env": {
            "PROJECT_NAME": "VCODev",
            "CODE_GRAPH_PROJECT": "VCODev",
            "KG_COLLECTION": "VCODev_KnowledgeGraph",
            "SHARED_KG_COLLECTION": "VibeCodedTools_KnowledgeGraph",
            "DEVELOPMENT_COLLECTION": "VCODev_Development",
            "KG_BASE_DIR": "/home/user/code/STALE-should-be-overwritten",
            "MY_CUSTOM_USER_VAR": "keep-me",
        },
        "hooks": {
            "PreToolUse": [
                {"matcher": "Edit(*)", "hooks": [
                    {"type": "command", "command": ".claude/hooks/x.sh"}
                ]}
            ]
        },
        "permissions": {"allow": ["Read(/)", "Bash(*)"]},
    }, indent=2))

    bundle = _my_test_bundle(tmp_path)
    # Override defaults to match the existing keys so we can verify
    # canonical overwrite vs user-key preservation independently.
    bundle["canonical_env"]["KG_COLLECTION"] = "VCODev_KnowledgeGraph"
    # A-8: the managed KG_BASE_DIR value the apply must project.
    bundle["canonical_env"]["KG_BASE_DIR"] = "/home/user/code/project-a"

    apply_project_env(bundle, surfaces=["claude_settings_json"])
    first = settings_path.read_text()

    # Idempotency: second apply produces identical output.
    apply_project_env(bundle, surfaces=["claude_settings_json"])
    second = settings_path.read_text()
    assert first == second, "second apply must be byte-identical to first"

    parsed = json.loads(first)
    local = json.loads((tmp_path / ".claude" / "settings.local.json").read_text())
    # Genuinely user-added key survived.
    assert parsed["env"]["MY_CUSTOM_USER_VAR"] == "keep-me"
    # A-8: KG_BASE_DIR is managed — overwritten with the bundle value; v0.2.104
    # L5: as a machine-absolute path it now lives in settings.local.json and
    # the stale copy left the committable settings.json.
    kg_base_leaked = "KG_BASE_DIR" in parsed["env"]
    assert not kg_base_leaked
    assert local["env"]["KG_BASE_DIR"] == "/home/user/code/project-a"
    # Sibling top-level blocks survived.
    assert "hooks" in parsed
    assert parsed["permissions"] == {"allow": ["Read(/)", "Bash(*)"]}
    # Canonical key honoured (matches bundle value).
    assert parsed["env"]["KG_COLLECTION"] == "VCODev_KnowledgeGraph"
    # New canonical keys from the bundle were added — each to its own file.
    assert parsed["env"]["ACTIVE_EMBEDDING"] == "qwen3"
    assert local["env"]["WEAVIATE_URL"] == "http://localhost:8081"
    weaviate_url_leaked = "WEAVIATE_URL" in parsed["env"]
    assert not weaviate_url_leaked


# ─── v0.2.73 WRITE INVARIANT parity (Rust ↔ Python agree on strip) ──────
#
# E-SECRETS-ARCHITECTURE §B: the two writers previously DISAGREED on the
# single most security-sensitive question — the Rust GUI writer EMITTED
# user-secret values + the keychain-resolved GITHUB_TOKEN into the two
# project-tree surfaces while the Python writer stripped them. Post-fix
# both strip. These tests carry the invariant the Rust units
# (``..._never_emits_github_token_value``,
# ``writer_strips_all_user_keys_when_known_keys_emptied``,
# ``..._excludes_user_set_secrets``) pinned before the Rust writer was
# retired in v0.2.97 — the invariant, not just the canonical layout.



def test_parity_github_token_scrubbed_from_settings_json(tmp_path: Path, monkeypatch) -> None:
    """Inherited from the retired Rust ``..._never_emits_github_token_value``.

    ``GITHUB_TOKEN`` is a canonical key that no bundle carries a value
    for post-v0.2.73. A stale value written by a pre-fix launcher is
    REMOVED on the next apply — v0.2.97 review R2 F18: only on positive
    evidence that VCO wrote it (it equals the launcher's stored
    ``github_pat``); a GITHUB_TOKEN the user typed is never removed by name
    (``test_a_user_typed_github_token_is_never_removed_by_name``). The
    resolver is faked here — never a live hub.
    """
    import vco_lib.config_projection as cp

    stale = "ghp_stale_previously_projected_value_999"
    monkeypatch.setattr(
        cp, "_stored_secret_value",
        lambda key, _root: ("ok", stale) if key == "GITHUB_TOKEN" else ("absent", None),
    )
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"env": {"GITHUB_TOKEN": stale}})
    )

    bundle = _my_test_bundle(tmp_path)
    github_token_in_bundle = "GITHUB_TOKEN" in bundle["canonical_env"]
    assert not github_token_in_bundle
    apply_project_env(bundle, surfaces=["claude_settings_json"])

    text = (claude_dir / "settings.json").read_text()
    parsed = json.loads(text)
    github_token_leaked = "GITHUB_TOKEN" in parsed["env"]
    assert not github_token_leaked, (
        "stale GITHUB_TOKEN must be scrubbed (write invariant parity "
        "with the Rust writer)"
    )
    assert stale not in text


def test_a_user_typed_github_token_is_never_removed_by_name(tmp_path: Path, monkeypatch) -> None:
    """v0.2.97 review R2 F18 leave-alone twin: the launcher's stored
    ``github_pat`` differs from the in-file GITHUB_TOKEN, so VCO did not write
    it — it survives the apply."""
    import vco_lib.config_projection as cp

    monkeypatch.setattr(
        cp, "_stored_secret_value",
        lambda key, _root: ("ok", "ghp_the_launcher_pat") if key == "GITHUB_TOKEN"
        else ("absent", None),
    )
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "settings.json").write_text(json.dumps({"env": {"GITHUB_TOKEN": "ghp_mine"}}))
    apply_project_env(_my_test_bundle(tmp_path), surfaces=["claude_settings_json"])
    env = json.loads((claude_dir / "settings.json").read_text())["env"]
    assert env["GITHUB_TOKEN"] == "ghp_mine"


def test_parity_user_secret_values_leave_the_tree_on_evidence(tmp_path: Path, monkeypatch) -> None:
    """The v0.2.73 strip invariant, on the v0.2.97 evidence rule (the retired
    strip-by-name verb is superseded): stale user-secret
    values a pre-fix launcher wrote — equal to the launcher's stored values —
    leave BOTH JSON surfaces, and the value strings appear nowhere under the
    project tree afterwards. Fake resolver; never a live hub."""
    import vco_lib.config_projection as cp

    stored = {"STALE_A": "stale-value-a-1234", "STALE_B": "stale-value-b-5678"}
    monkeypatch.setattr(
        cp, "_stored_secret_value",
        lambda key, _root: ("ok", stored[key]) if key in stored else ("absent", None),
    )
    for rel, block in ((".claude/settings.json", "env"), (".vscode/settings.json", "claude-code.env")):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({block: dict(stored)}))

    bundle = dict(_my_test_bundle(tmp_path), user_secret_known_keys=sorted(stored))
    apply_project_env(bundle, surfaces=["claude_settings_json"])  # .vscode scrubbed too

    for p in tmp_path.rglob("*"):
        if p.is_file():
            text = p.read_text(encoding="utf-8")
            assert all(v not in text for v in stored.values()), p

