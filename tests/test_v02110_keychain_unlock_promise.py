# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 keychain-lock incident: the locked-keychain hint must name a
remedy that ACTUALLY unlocks the store.

The defect: every locked-keychain diagnostic (hub 503 ``keychain_locked`` /
``keychain_error``, the shell/PowerShell resolvers' exit-6 messages,
``agent_secrets.KeychainLocked``) said "unlock the login keychain or open the
launcher to restore secret resolution" — but an open launcher does NOT unlock
anything. After the 2026-11-29 gnome-keyring crash-restart left the login
keyring LOCKED, every vendor key failed with that false promise until the
user unlocked the store by hand.

The fix: the launcher now carries a locked-keychain banner with an **Unlock
keychain** button on Linux (Rust ``keychain_unlock`` → Secret Service Unlock +
Prompt on one D-Bus connection). macOS has no read-only lock signal in this
codebase, so its honest remedy is Keychain Access rather than an unreachable
launcher button. Every hint names the remedy for its platform. These tests pin
BOTH halves:

* behavioural — the REAL ``_hub_get`` 503 dispatch and ``get()``'s all-miss
  path construct messages that name the Unlock keychain remedy and never the
  old false promise (driven over a stubbed HTTP response, the same pattern as
  ``test_agent_secrets_keychain_locked_v0282.py``);
* cross-language parity — the shell resolver, the PowerShell resolver, the
  hub's 503 envelope and the core ``KeychainError::Locked`` display all carry
  the same remedy text (the resolvers are mirrors by design; this is the
  parity pin that keeps them from drifting back to the false promise).

The GUI half (banner renders only for a definite lock, the button invokes the
command, success clears it) is pinned by the vitest suites
``launcher/src/lib/stores/keychain-lock.test.ts`` and
``launcher/src/lib/components/KeychainLockBanner.test.ts``; the Rust decision
logic by ``commands/keychain_unlock.rs``'s unit tests.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from vco_lib import agent_secrets  # noqa: E402
from vco_lib.agent_secrets import KeychainLocked, get  # noqa: E402

# The false promise (must be gone from every diagnostic) and the real remedies
# (one per platform). The Linux phrase is the banner button's actual label;
# macOS has no launcher unlock button, so Keychain Access is the honest remedy.
OLD_PROMISE = "open the launcher to restore secret resolution"
LINUX_REMEDY = (
    "on Linux, click Unlock keychain in the launcher or unlock it from your "
    "desktop's Passwords app"
)
MACOS_REMEDY = "on macOS, unlock it in Keychain Access"
REMEDY = f"{LINUX_REMEDY}; {MACOS_REMEDY}; then retry"


# ─── Fake HTTP response for the real _hub_get dispatch ──────────────────


class _FakeResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


def _stub_hub_http(monkeypatch, status_code: int, body: dict):
    monkeypatch.setattr(agent_secrets, "_resolve_project_id", lambda arg, **_kw: "pid-x")
    monkeypatch.setattr(
        agent_secrets,
        "_get_with_401_retry",
        lambda url_builder, params=None, project_id=None, **_kw: _FakeResponse(
            status_code, body
        ),
    )


def _empty_store(monkeypatch, tmp_path):
    root = tmp_path / "empty-store"
    (root / "shared").mkdir(parents=True)
    monkeypatch.setenv("VCT_SECRETS_DIR", str(root))
    return root


# ─── Behavioural: the constructed messages name the real remedy ─────────


def test_hub_get_locked_message_names_the_real_remedy(monkeypatch):
    _stub_hub_http(
        monkeypatch,
        503,
        {"error": {"code": "keychain_locked", "message": "OS keychain is locked"}},
    )
    with pytest.raises(KeychainLocked) as ei:
        agent_secrets._hub_get("github_pat", None)
    msg = str(ei.value)
    assert REMEDY in msg, f"locked message must name the Unlock keychain remedy: {msg}"
    assert OLD_PROMISE not in msg, f"the false promise must be gone: {msg}"


def test_hub_get_keychain_error_message_names_the_real_remedy(monkeypatch):
    _stub_hub_http(
        monkeypatch,
        503,
        {"error": {"code": "keychain_error", "message": "per-key read failed"}},
    )
    with pytest.raises(KeychainLocked) as ei:
        agent_secrets._hub_get("github_pat", None)
    msg = str(ei.value)
    assert REMEDY in msg, f"keychain_error message must name the remedy: {msg}"
    assert OLD_PROMISE not in msg, f"the false promise must be gone: {msg}"


def test_get_all_miss_locked_message_names_the_real_remedy(tmp_path, monkeypatch):
    """File store AND .env miss → the surfaced KeychainLocked names the real
    remedy, not the false 'open the launcher' promise."""
    _empty_store(monkeypatch, tmp_path)

    def fake_hub_get(key, project):
        raise KeychainLocked(f"hub could not read the OS keychain for {key!r}")

    monkeypatch.setattr(agent_secrets, "_hub_get", fake_hub_get)
    with pytest.raises(KeychainLocked) as ei:
        get("github_pat", project="anything")
    msg = str(ei.value)
    assert REMEDY in msg, f"all-miss message must name the Unlock keychain remedy: {msg}"
    assert OLD_PROMISE not in msg, f"the false promise must be gone: {msg}"
    # The honest state + file-store miss are still named (unchanged contract).
    assert "locked" in msg.lower()
    assert "file store" in msg


# ─── Cross-language parity: every resolver arm carries the same remedy ──


def _read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def test_sh_resolver_arms_name_the_real_remedy():
    body = _read("templates/scripts/vct_secrets_resolve.sh")
    assert OLD_PROMISE not in body, "the .sh resolver must not carry the false promise"
    # Both exit-6 arms (keychain_locked AND keychain_error) carry the remedy.
    assert body.count(REMEDY) >= 2, "both .sh exit-6 arms must name the Unlock keychain remedy"


def test_ps1_resolver_arms_name_the_real_remedy():
    body = _read("templates/scripts/vct_secrets_resolve.ps1")
    assert OLD_PROMISE not in body, "the .ps1 resolver must not carry the false promise"
    assert body.count(REMEDY) >= 2, "both .ps1 exit-6 arms must name the Unlock keychain remedy"


def test_hub_and_core_locked_messages_name_the_real_remedy():
    hub = _read("launcher/src-tauri/vct-hub/src/modules_api.rs")
    assert OLD_PROMISE not in hub, "the hub 503 envelope must not carry the false promise"
    assert (
        "secrets::KEYCHAIN_LOCKED_REMEDY" in hub
    ), "the hub must reuse the core's one Rust remedy constant"

    core = _read("launcher/src-tauri/vct-launcher-core/src/secrets.rs")
    assert OLD_PROMISE not in core, "KeychainError::Locked must not carry the false promise"
    assert "KEYCHAIN_LOCKED_REMEDY" in core
    assert "on Linux, click Unlock keychain in the launcher" in core
    assert "on macOS, unlock it in Keychain Access" in core


def test_every_user_facing_hint_distinguishes_linux_from_macos():
    """K-3: macOS has no lock probe and no reachable launcher unlock button.
    Every surface that proposes a remedy must therefore name Keychain Access
    for macOS and reserve the launcher button for Linux."""
    surfaces = [
        "templates/scripts/vct_secrets_resolve.sh",
        "templates/scripts/vct_secrets_resolve.ps1",
        "vco_lib/agent_secrets.py",
        "launcher/src-tauri/vct-hub/src/modules_api.rs",
        "launcher/src-tauri/vct-launcher-core/src/secrets.rs",
        "docs/VCT_SECRETS_PRIMITIVE.md",
        "launcher/src/lib/secret-presence-copy.ts",
        "launcher/src/lib/components/SecretsPanel.svelte",
    ]
    for rel in surfaces:
        body = _read(rel)
        if rel == "launcher/src-tauri/vct-hub/src/modules_api.rs":
            # The hub deliberately imports the one Rust constant instead of
            # carrying a second literal copy.
            assert "secrets::KEYCHAIN_LOCKED_REMEDY" in body
            continue
        assert "Unlock keychain" in body, f"{rel}: missing the Linux launcher remedy"
        assert "Keychain Access" in body, f"{rel}: missing the macOS remedy"
        assert "on Linux" in body, f"{rel}: the launcher remedy must be Linux-only"
        assert "on macOS" in body, f"{rel}: Keychain Access must be labelled for macOS"


def test_sh_and_ps1_remedy_texts_match():
    """The .sh/.ps1 siblings are mirrors — the remedy sentence must be
    byte-identical in both (the existing parity discipline)."""
    sh = _read("templates/scripts/vct_secrets_resolve.sh")
    ps1 = _read("templates/scripts/vct_secrets_resolve.ps1")
    # The locked-arm sentence, from the first platform-specific remedy to the
    # end of the message. This is also the exact shared Rust constant's text.
    tail = f"{REMEDY}."
    assert tail in sh, f".sh locked arm must carry the exact remedy sentence: {tail}"
    assert tail in ps1, f".ps1 locked arm must carry the exact remedy sentence: {tail}"
