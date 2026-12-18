# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 — telemetry retention (30-day) migration regression tests.

Pins `launcher/supabase/migrations/20261206000000_telemetry_retention_30d.sql`,
which (owner decision 2026-12-04, "ok 30 days") schedules a daily pg_cron job
that deletes `public.telemetry_events` rows older than 30 days.

This mirrors the existing static-SQL pattern in
``tests/test_v52_g_o6_docs_schema.py``: these tests read the migration text and
assert its idempotence / drift-tolerance / non-destructiveness contract. They do
NOT run SQL against a database (no live Supabase here).

What is pinned:

  * the migration exists and is idempotent (pg_cron install + unschedule guard
    before schedule, so re-running never duplicates the job or errors on a
    missing job);
  * it reconciles the live `ingested_at` → `server_received_at` drift without
    overwriting an authoritative value and without dropping any column/row;
  * the recurring DELETE is bounded to `interval '30 days'` (retention, not an
    unbounded wipe);
  * the 20260516 migration's Retention note now points at this file (30 days,
    superseding the old 180-day intent).
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO = Path(__file__).resolve().parent.parent
_MIGRATIONS = _REPO / "launcher" / "supabase" / "migrations"
_RETENTION = _MIGRATIONS / "20261206000000_telemetry_retention_30d.sql"
_SCHEMA = _MIGRATIONS / "20260516020000_telemetry_events.sql"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Presence
# ---------------------------------------------------------------------------


def test_retention_migration_exists() -> None:
    assert _RETENTION.is_file(), f"missing {_RETENTION}"


# ---------------------------------------------------------------------------
# pg_cron install + idempotent schedule
# ---------------------------------------------------------------------------


def test_installs_pg_cron_idempotently() -> None:
    sql = _read(_RETENTION)
    assert re.search(
        r"create\s+extension\s+if\s+not\s+exists\s+pg_cron",
        sql,
        flags=re.IGNORECASE,
    ), "must install pg_cron via `CREATE EXTENSION IF NOT EXISTS pg_cron`"


def test_unschedules_before_scheduling_by_name() -> None:
    """The job must be removed (by name) before being (re)created, and a
    missing job must be a no-op — otherwise a re-run duplicates or errors."""
    sql = _read(_RETENTION)
    # Looks up the job id by name so a missing job does not raise.
    assert re.search(
        r"from\s+cron\.job\s+where\s+jobname\s*=\s*'telemetry-retention-30d'",
        sql,
        flags=re.IGNORECASE | re.DOTALL,
    ), "must look up the job by name in cron.job (missing job = no error)"
    assert re.search(
        r"cron\.unschedule\s*\(",
        sql,
        flags=re.IGNORECASE,
    ), "must unschedule the prior job before re-scheduling"


def test_schedules_daily_30_day_delete() -> None:
    sql = _read(_RETENTION)
    # cron.schedule('<name>', '<daily 03:00>', <delete command with 30d bound>)
    assert re.search(
        r"cron\.schedule\s*\(\s*'telemetry-retention-30d'\s*,\s*'0\s+3\s+\*\s+\*\s+\*'",
        sql,
        flags=re.IGNORECASE | re.DOTALL,
    ), "must schedule job 'telemetry-retention-30d' with cron '0 3 * * *'"


def test_delete_is_bounded_to_30_days() -> None:
    """The recurring DELETE must be a retention bound, not an unbounded wipe."""
    sql = _read(_RETENTION)
    # The one DELETE targets server_received_at older than 30 days.
    assert re.search(
        r"delete\s+from\s+public\.telemetry_events\b[\s\S]*?"
        r"server_received_at\s*<\s*now\(\)\s*-\s*interval\s*'30\s+days'",
        sql,
        flags=re.IGNORECASE,
    ), "DELETE must be bounded by `server_received_at < now() - interval '30 days'`"
    # And there must be no bare/unbounded delete of the whole table: a DELETE
    # whose statement ends (semicolon or end-of-file) right after the table name
    # with no WHERE clause. (No MULTILINE: `$` there matches before the newline
    # that precedes the real WHERE line and would false-positive.)
    assert not re.search(
        r"delete\s+from\s+public\.telemetry_events\s*(?:;|\Z)",
        sql,
        flags=re.IGNORECASE,
    ), "an unbounded `DELETE FROM public.telemetry_events` must not exist"


# ---------------------------------------------------------------------------
# Drift reconciliation: ingested_at -> server_received_at
# ---------------------------------------------------------------------------


def test_reconciles_ingested_at_drift() -> None:
    sql = _read(_RETENTION)
    # Referenced so the legacy column is handled.
    assert "ingested_at" in sql, "must reference the legacy ingested_at column"
    # Conditional add of the canonical column (only when missing).
    assert re.search(
        r"if\s+not\s+has_server_received_at\s+then[\s\S]*?"
        r"add\s+column\s+server_received_at\s+timestamptz\s+not\s+null\s+default\s+now\(\)",
        sql,
        flags=re.IGNORECASE,
    ), "must ADD COLUMN server_received_at only when it is missing"
    # Backfill from the legacy column.
    assert re.search(
        r"set\s+server_received_at\s*=\s*ingested_at",
        sql,
        flags=re.IGNORECASE,
    ), "must backfill server_received_at from ingested_at"


def test_does_not_drop_or_truncate() -> None:
    """Retention is a DELETE; the migration must never drop/truncate schema or
    data (it runs against a live project)."""
    sql = _read(_RETENTION)
    for pat in (
        r"\bdrop\s+table\b",
        r"\bdrop\s+column\b",
        r"\btruncate\b",
    ):
        assert not re.search(pat, sql, flags=re.IGNORECASE), (
            f"migration must not contain `{pat}` (destructive)"
        )


# ---------------------------------------------------------------------------
# 20260516 Retention note now points at the 30-day migration
# ---------------------------------------------------------------------------


def test_schema_migration_retention_note_points_to_new_file() -> None:
    schema_sql = _read(_SCHEMA)
    assert "20261206000000_telemetry_retention_30d.sql" in schema_sql, (
        "20260516's Retention note must point at the 30-day migration"
    )
    assert re.search(
        r"30\s+days", schema_sql, flags=re.IGNORECASE
    ), "20260516's Retention note must state 30 days (superseding 180)"
