# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""``child_env()`` must never hand a test child the developer's credentials.

Incident (v0.2.111): a failing test that spawned the ``vct`` secrets CLI
printed its child's environment in a pytest traceback, and the developer's
real ``ANTHROPIC_AUTH_TOKEN`` value reached an agent transcript. The fix is
in ``tests/common/child_env.py``: when the env is inherited (``base`` omitted),
every credential-shaped NAME is dropped, decided by the ONE env-key-name
predicate ``vco_lib.secrets_audit.is_secret_shaped_env_key``.

Every credential value planted here is an obviously fake canary
(``fake-not-a-secret``): these tests must themselves never carry a real
secret, and a red run prints only the canary.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from tests.common.child_env import child_env
from vco_lib.secrets_audit import is_secret_shaped_env_key

FAKE = "fake-not-a-secret"

#: Names the incident and the brief name, plus one per needle family. The
#: expected drop decision is computed from the SSOT predicate, never from a
#: second pattern list written here.
CREDENTIAL_NAMES = (
    "ANTHROPIC_AUTH_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "OPENAI_API_KEY",
    "MY_API_KEY",
    "DB_PASSWORD",
    "CLIENT_SECRET",
    "VCT_HUB_TOKEN",
    "SOME_PRIVATE_KEY",
)

ORDINARY_NAMES = ("PATH", "HOME", "LANG", "WEAVIATE_URL", "VCT_SECRETS_DIR")


@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
def test_inherited_credential_is_dropped(monkeypatch, name):
    assert is_secret_shaped_env_key(name), (
        f"{name} must be credential-shaped per the SSOT predicate"
    )
    monkeypatch.setenv(name, FAKE)
    env = child_env()
    # Boolean intermediate: a direct `name not in env` assertion would make
    # pytest's rewriting print the WHOLE env dict on failure — the incident's
    # own leak shape. The failure message must never carry env contents.
    leaked = name in env
    assert not leaked, f"child_env() leaked inherited {name} to the child"


@pytest.mark.parametrize("name", ORDINARY_NAMES)
def test_ordinary_var_is_kept(monkeypatch, name):
    monkeypatch.setenv(name, "ordinary-value")
    env = child_env()
    assert env.get(name) == "ordinary-value"


def test_explicit_override_is_the_callers_choice(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", FAKE)
    env = child_env(ANTHROPIC_AUTH_TOKEN=FAKE)
    assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE, (
        "an explicit override is applied last and must survive the scrub"
    )


def test_explicit_base_is_the_callers_choice():
    base = {"ANTHROPIC_AUTH_TOKEN": FAKE, "PATH": os.environ.get("PATH", "")}
    env = child_env(base)
    assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE, (
        "a caller-built base owns its contents; only the inherited case scrubs"
    )


def test_scrub_decision_matches_the_ssot_predicate(monkeypatch):
    """Whatever the predicate decides, child_env() enforces — no drift."""
    for name in CREDENTIAL_NAMES + ORDINARY_NAMES:
        monkeypatch.setenv(name, FAKE)
    env = child_env()
    for name in CREDENTIAL_NAMES + ORDINARY_NAMES:
        present = name in env
        assert present != is_secret_shaped_env_key(name), name


def test_failing_child_cannot_see_the_planted_credential(monkeypatch):
    """Regression: a spawned FAILING child that reports its environment (the
    incident's leak shape) cannot see the planted credential, because the
    child never received it.

    The child prints only KEY NAMES and the planted name's lookup result —
    never the whole env: on a red run a full dump would print the developer's
    OTHER real credentials into pytest's captured output, which is the very
    incident this file exists to prevent.
    """
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", FAKE)
    code = (
        "import os, sys\n"
        "print('KEYS:' + ','.join(sorted(os.environ)))\n"
        "print('LOOKUP:' + os.environ.get('ANTHROPIC_AUTH_TOKEN', '<absent>'))\n"
        "sys.exit(1)\n"
    )
    cp = subprocess.run(
        [sys.executable, "-c", code],
        env=child_env(), capture_output=True, text=True, timeout=60,
    )
    assert cp.returncode == 1, "the child must actually fail (incident shape)"
    combined = cp.stdout + cp.stderr
    assert "LOOKUP:<absent>" in combined, (
        "the failing child could read the inherited credential"
    )
    assert FAKE not in combined, (
        "the failing child's output carried the inherited credential value"
    )
    keys_line = next(ln for ln in combined.splitlines() if ln.startswith("KEYS:"))
    assert "ANTHROPIC_AUTH_TOKEN" not in keys_line, (
        "the failing child's env carried the inherited credential name"
    )
    # The dump really happened: an ordinary var is visible in it.
    assert "PATH" in keys_line
