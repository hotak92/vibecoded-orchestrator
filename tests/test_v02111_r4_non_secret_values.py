# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 round 4 (R4-L1): a path, number or flag VALUE under a
secret-shaped key is not a secret.

Round 3 widened the needle set (``CREDENTIAL(S)``, ``WEBHOOK``, ...), so
``GOOGLE_APPLICATION_CREDENTIALS=/abs/sa.json`` became "secret-shaped". The
``.env`` keychain-migration offer would then replace the FILE PATH with the
keychain sentinel and break the app that reads it; the settings-env check
would report it as a user-owned secret in the tree. The value rule lives in
``vco_lib/mcp_scan_rules.toml`` ([env].non_secret_value_patterns), read by
the ONE Python predicate and by the launcher's Rust audit (the shared
``tests/fixtures/env_secrets_parity.json`` case ``non_secret_values_left_alone``
runs both).
"""
from __future__ import annotations

import json
import random
import string
import tomllib
from pathlib import Path

import pytest

from vco_lib import config_projection as cp
from vco_lib import mcp_scan_rules
from vco_lib.secrets_audit import audit_env_secrets, is_non_secret_value

_REPO = Path(__file__).resolve().parent.parent

SLASH_BASE64 = "/k9Xy2AbCdEfGhIjKlMnOpQrStUvWxYz0"

LEFT_ALONE = [
    ("GOOGLE_APPLICATION_CREDENTIALS", "/abs/sa.json"),
    ("VCT_MODEL_GATEWAY_CREDENTIALS", "~/x.json"),
    ("ETC_CREDENTIALS", "/etc/app/config.yml"),
    ("DATA_CREDENTIALS", "/var/lib/app/data"),
    ("AWS_SHARED_CREDENTIALS_FILE", "C:\\Users\\u\\.aws\\credentials"),
    ("UNC_CREDENTIALS", "\\\\server\\share\\c.json"),
    ("WEBHOOK_MAX_AGE_HOURS", "24"),
    ("VCT_GIT_CREDENTIAL_QUIET", "true"),
]
OFFERED = [
    ("GIT_CREDENTIALS", "https://u:t@host"),
    ("SENTRY_DSN", "https://k@o.ingest/1"),
    # a base64 secret that starts with `/` still carries `+`/`=`
    ("AWS_SECRET_ACCESS_KEY", "/abc+def/ghi="),
    # R4 C-1: no +, =, second slash or extension either
    ("BASE64_SECRET", SLASH_BASE64),
]


@pytest.mark.parametrize("key, value", LEFT_ALONE)
def test_a_path_number_or_flag_value_is_not_offered(tmp_path, key, value):
    env = tmp_path / ".env"
    env.write_text(f"{key}={value}\n", encoding="utf-8")
    assert audit_env_secrets(env) == []


@pytest.mark.parametrize("key, value", OFFERED)
def test_a_real_secret_value_is_still_offered(tmp_path, key, value):
    env = tmp_path / ".env"
    env.write_text(f"{key}={value}\n", encoding="utf-8")
    got = [(s.key, s.value) for s in audit_env_secrets(env)]
    assert got == [(key, value)]


@pytest.mark.parametrize("value, expected", [
    ("/abs/sa.json", True), ("~", True), ("~/x.json", True), ("D:/c.json", True),
    ("/etc/app/config.yml", True), ("/var/lib/app/data", True),
    ("C:\\Users\\u\\.aws\\credentials", True),
    ("\\\\server\\share\\c.json", True), ("24", True), ("-1", True), ("0.5", True),
    ("TRUE", True), ("off", True), (" 1 ", True),
    ("https://u:t@host", False), ("12345678", False), ("+12345", False),
    ("ghp_realvalue", False), ("24h", False), (SLASH_BASE64, False),
    ("trueish", False), ("/abc+def/ghi=", False), ("", False),
])
def test_the_value_predicate(value, expected):
    assert is_non_secret_value(value) is expected


def test_random_slash_first_base64ish_values_are_never_classed_as_paths():
    """A few hundred deterministic random values in the vulnerable shape:
    slash-first, 32 characters, with no padding, plus sign, later slash or dot.
    """
    rng = random.Random(20261214)
    alphabet = string.ascii_letters + string.digits
    for _ in range(400):
        value = "/" + "".join(rng.choice(alphabet) for _ in range(31))
        assert not is_non_secret_value(value), value


@pytest.fixture()
def never_stored(monkeypatch):
    monkeypatch.setattr(cp, "_stored_secret_value", lambda _k, _r: ("absent", None))


def test_settings_env_findings_skip_paths_numbers_and_flags(tmp_path, never_stored):
    (tmp_path / ".claude").mkdir()
    env = dict(LEFT_ALONE + OFFERED)
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"env": env}))

    verdicts = cp.classify_json_env_secrets(tmp_path, known_keys=[])

    assert verdicts == {
        ".claude/settings.json": {k: cp.EVIDENCE_NEVER_STORED for k, _ in OFFERED},
    }


def test_python_accessor_reads_the_table_entry():
    raw = tomllib.loads((_REPO / "vco_lib" / "mcp_scan_rules.toml").read_text(encoding="utf-8"))
    assert mcp_scan_rules.non_secret_value_patterns() == tuple(
        raw["env"]["non_secret_value_patterns"],
    )

