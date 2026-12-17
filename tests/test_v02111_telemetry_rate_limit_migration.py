# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Static SQL pins for the atomic per-machine telemetry rate limit.

The edge function's behaviour is exercised by index_test.ts. These tests cover
what that harness cannot: the atomic PostgreSQL upsert, privileges and pruning.
"""
from __future__ import annotations

import re
from pathlib import Path

from vco_lib import schema_migration_runner as smr

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "launcher" / "supabase" / "migrations"
    / "20261217000000_telemetry_rate_limit.sql"
)


def _sql() -> str:
    return _MIGRATION.read_text(encoding="utf-8")


def test_atomic_fixed_window_counter_and_documented_limit() -> None:
    sql = _sql()
    limit = re.search(r"c_batch_limit\s+constant\s+integer\s*:=\s*(\d+)", sql, re.I)
    assert limit and int(limit.group(1)) == 120
    assert re.search(r"date_trunc\(\s*'hour'\s*,", sql, re.I)
    assert re.search(
        r"on\s+conflict\s*\(\s*machine_hash\s*,\s*window_start\s*\)"
        r"[\s\S]*?do\s+update[\s\S]*?request_count\s*=\s*buckets\.request_count\s*\+\s*1"
        r"[\s\S]*?returning\s+request_count",
        sql,
        re.I,
    ), "one INSERT ... ON CONFLICT ... RETURNING must atomically claim each slot"


def test_counter_is_service_role_only_and_function_has_a_safe_search_path() -> None:
    sql = _sql()
    assert re.search(r"alter\s+table\s+public\.telemetry_rate_limit_buckets\s+enable\s+row\s+level\s+security", sql, re.I)
    assert re.search(r"revoke\s+all\s+on\s+table\s+public\.telemetry_rate_limit_buckets[\s\S]*?service_role", sql, re.I)
    assert re.search(r"security\s+definer", sql, re.I)
    assert re.search(r"set\s+search_path\s*=\s*''", sql, re.I)
    assert re.search(r"revoke\s+all\s+on\s+function\s+public\.telemetry_consume_rate_limit\s*\(\s*text\[\]\s*\)", sql, re.I)
    assert re.search(r"grant\s+execute\s+on\s+function\s+public\.telemetry_consume_rate_limit\s*\(\s*text\[\]\s*\)[\s\S]*?service_role", sql, re.I)
    assert not re.search(r"grant\s+[^;]*\b(?:anon|authenticated)\b", sql, re.I)


def test_old_counter_rows_are_pruned_and_statements_are_terminated() -> None:
    sql = _sql()
    assert re.search(
        r"delete\s+from\s+public\.telemetry_rate_limit_buckets\s*"
        r"where\s+window_start\s*<\s*v_window_start\s*-\s*interval\s*'2\s+hours'",
        sql,
        re.I,
    )
    assert smr._split_sql_statements(sql), "expected executable SQL statements"
    assert re.sub(r"--[^\n]*", "", sql).rstrip().endswith(";")
