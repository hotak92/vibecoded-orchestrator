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
#: Final review S1: a slash-first key WITH a second `/` read as a path.
SLASH2_BASE64 = "/k9Xy2AbCd/EfGhIjKlMn/OpQrStUvWxYz01234"

LEFT_ALONE = [
    ("GOOGLE_APPLICATION_CREDENTIALS", "/abs/sa.json"),
    ("VCT_MODEL_GATEWAY_CREDENTIALS", "~/x.json"),
    ("ETC_CREDENTIALS", "/etc/app/config.yml"),
    ("DATA_CREDENTIALS", "/var/lib/app/data"),
    # S1: a one-segment path is a path (it was offered as a secret)
    ("ROOT_DATA_CREDENTIALS", "/data"),
    ("CERTS_CREDENTIALS", "/certs"),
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
    ("SLASH2_SECRET", SLASH2_BASE64),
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
    # S1: one-segment paths, and real paths the base64 veto must not catch
    ("/data", True), ("/certs", True), ("/", True),
    ("/Users/Name/Library/Keychains", True),     # no digit
    ("/opt/app2/keys", True),                    # no upper case, short
    ("/run/secrets/db_password", True),          # `_` is not base64
    ("/srv/ssl/certs/Server2024.pem", True),     # `.` is not base64
    ("/home/u/Models-2024/Key", True),           # `-` is not base64
    # S1: slash-first base64 keys with a second `/`
    (SLASH2_BASE64, False), ("/q8Lm3NvB/x2Wc7Rt/Y5uHk9Jp4Sd6Fg1Ze0Ai", False),
])
def test_the_value_predicate(value, expected):
    assert is_non_secret_value(value) is expected


def test_random_slash_first_base64_values_are_never_classed_as_paths():
    """Deterministic random keys from the FULL base64 alphabet (``+``, ``/``
    and trailing ``=`` padding included), forced to start with ``/``: the
    40-character AWS shape and the 44-character base64 of 32 bytes.

    The claim is exactly the veto's: a key carrying an upper-case letter, a
    lower-case letter and a digit is never a path. The rare draw lacking a
    class is counted, not tested (~0.1% per 40-char key, for want of a digit).
    """
    rng = random.Random(20261214)
    alphabet = string.ascii_letters + string.digits + "+/"
    checked: list[str] = []
    for i in range(400):
        body = "".join(rng.choice(alphabet) for _ in range(39 if i % 2 == 0 else 42))
        value = "/" + body + ("" if i % 2 == 0 else "=")
        if not (any(c.isupper() for c in value) and any(c.islower() for c in value)
                and any(c.isdigit() for c in value)):
            continue
        checked.append(value)
        assert not is_non_secret_value(value), value
    assert len(checked) >= 390
    # The draws include the shape the old generator could never produce: a
    # second `/` and neither `+` nor `=` — the one only the veto catches.
    assert any(v.count("/") >= 2 and "+" not in v and "=" not in v for v in checked)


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

