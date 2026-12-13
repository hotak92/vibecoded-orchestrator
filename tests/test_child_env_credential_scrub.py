# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The test suite must never carry the developer's credentials.

Incident (v0.2.111): a failing test that spawned the ``vct`` secrets CLI
printed its child's environment in a pytest traceback, and the developer's
real ``ANTHROPIC_AUTH_TOKEN`` value reached an agent transcript. Two legs:

* the ONE home — ``tests/conftest.py`` deletes every credential-shaped NAME
  from the test process's OWN ``os.environ`` at session start, so every child
  (however spawned) and every in-process assertion inherits a clean env;
* defence in depth — ``tests/common/child_env.py`` scrubs the inherited case
  (``base`` omitted) again.

Both decide names through the ONE env-key-name predicate
``vco_lib.secrets_audit.is_secret_shaped_env_key``.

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
    # v0.2.111 round 3 (A3-L1): names the needle set used to miss.
    "PGPASSWORD",
    "MYSQL_PWD",
    "SENTRY_DSN",
    "SLACK_WEBHOOK_URL",
    "GIT_CREDENTIALS",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GPG_PASSPHRASE",
    "OPENAI_APIKEY",
)

ORDINARY_NAMES = ("PATH", "HOME", "LANG", "WEAVIATE_URL", "VCT_SECRETS_DIR",
                  "OLDPWD", "OLLAMA_URL", "DSNAME", "CODE_EMBED_SERVICE_URL")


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


# ─── the ONE home: the session-start scrub in tests/conftest.py ─────────────


def test_session_environ_carries_no_credential_shaped_name():
    """The conftest scrub ran at session start: THIS process's own environment
    carries no credential-shaped name. The failure message names KEYS only —
    never values, never the mapping."""
    leaked = sorted(k for k in os.environ if is_secret_shaped_env_key(k))
    assert not leaked, f"credential-shaped names in the session env: {leaked}"


#: Inner probe source. Boolean intermediates everywhere: a red inner run must
#: print names only, never an environment mapping (the incident's leak shape).
#: FAKE_SVC_TOKEN is credential-shaped per the SSOT predicate (TOKEN part);
#: VCO_SCRUB_PROBE_CONTROL is not, and proves the env plumbing itself works.
_INNER_SCRUB_PROBE = (
    "import os\n"
    "def test_credential_planted_at_session_start_is_absent():\n"
    "    leaked = 'FAKE_SVC_TOKEN' in os.environ\n"
    "    assert not leaked, 'FAKE_SVC_TOKEN survived the session-start scrub'\n"
    "def test_ordinary_planted_var_is_inherited():\n"
    "    present = 'VCO_SCRUB_PROBE_CONTROL' in os.environ\n"
    "    assert present, 'the control var must be inherited (env plumbing works)'\n"
)

_INNER_OPT_IN_PROBE = (
    "import os\n"
    "def test_opt_in_keeps_the_planted_credential():\n"
    "    present = 'FAKE_SVC_TOKEN' in os.environ\n"
    "    assert present, 'VCO_TEST_KEEP_CREDENTIALS=1 must keep the planted var'\n"
)


def _run_inner_pytest(tmp_path, name, source, **plants):
    """A real child pytest session whose parent env carries the planted vars.

    ``-p tests.conftest`` loads the suite's conftest (and its import-time
    scrub) exactly as a normal session does — the same construction
    ``tests/test_v02104_identity_env_leak_guard.py`` uses. ``child_env``
    scrubs any REAL ambient credential first; the plants are explicit
    overrides, so only the fake canaries ride along.
    """
    (tmp_path / name).write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--tb=line", "-p", "tests.conftest", str(tmp_path / name)],
        cwd=str(tmp_path), env=child_env(**plants),
        capture_output=True, text=True, timeout=300,
    )


def test_session_start_scrub_removes_a_credential_planted_in_the_parent_env(tmp_path):
    """Red before the conftest scrub: the planted credential reached the inner
    session's own os.environ. Green after: conftest deletes it at import, so
    the inner test never sees it — while the ordinary control var proves the
    env plumbing itself works."""
    proc = _run_inner_pytest(
        tmp_path, "test_scrub_probe.py", _INNER_SCRUB_PROBE,
        FAKE_SVC_TOKEN=FAKE, VCO_SCRUB_PROBE_CONTROL="ordinary-value",
    )
    assert proc.returncode == 0, (
        "a credential-shaped var planted in the parent env survived the "
        f"session-start scrub (inner rc={proc.returncode}):\n"
        f"{proc.stdout}{proc.stderr}"
    )


def test_opt_in_keeps_credentials_for_a_deliberate_live_run(tmp_path):
    """LEAVE-ALONE: VCO_TEST_KEEP_CREDENTIALS=1 skips the session-start scrub
    (the hatch for a deliberate live run); the planted fake stays visible."""
    proc = _run_inner_pytest(
        tmp_path, "test_opt_in_probe.py", _INNER_OPT_IN_PROBE,
        FAKE_SVC_TOKEN=FAKE, VCO_TEST_KEEP_CREDENTIALS="1",
    )
    assert proc.returncode == 0, (
        "VCO_TEST_KEEP_CREDENTIALS=1 did not keep the planted var "
        f"(inner rc={proc.returncode}):\n{proc.stdout}{proc.stderr}"
    )
