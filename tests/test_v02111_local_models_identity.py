# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Migration 055: Ollama-era stored identity becomes runtime-neutral."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from tests.common.launcher_db_fixture import apply_migrations, create_empty_launcher_db


REPO = Path(__file__).resolve().parent.parent
MIGRATION_055 = (
    REPO
    / "launcher"
    / "src-tauri"
    / "vct-launcher-core"
    / "src"
    / "db"
    / "migrations"
    / "055_local_models_service_rename.sql"
)

OLD_APP_STATE = {
    "ollama.port_override": "11436",
    "ollama.idle_unload": "10m",
    "kg_summary_ollama_model": "summary-old",
    "code_embed_ollama_model": "embed-old",
}
NEW_APP_STATE = {
    "local_models.port_override": "11436",
    "local_models.idle_unload": "10m",
    "kg_summary_local_model": "summary-old",
    "code_embed_local_model": "embed-old",
}


def _db_at_54_with_ollama_state(root: Path) -> Path:
    db = create_empty_launcher_db(root / "launcher.db", up_to=54)
    conn = sqlite3.connect(db)
    try:
        rows = [
            ("ollama", "vco_managed", "localhost", 11435, "vco_ollama"),
            ("ollama", "adopted_container", "localhost", 11436, "foreign_ollama"),
            ("ollama", "adopted_external", "gpu.lan", 11434, None),
        ]
        # The old PK permits only one Ollama row. Exercise each mode on its own
        # DB elsewhere; this DB holds the managed row and the four state keys.
        conn.execute(
            "INSERT INTO service_endpoints "
            "(service, mode, host, port, container_name, source, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'install_probe', 1)",
            rows[0],
        )
        for key, value in OLD_APP_STATE.items():
            conn.execute(
                "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, 1)",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()
    return db


def _assert_migrated(test: unittest.TestCase, db: Path) -> None:
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT service, mode, host, port, container_name FROM service_endpoints"
        ).fetchone()
        test.assertEqual(
            row,
            ("local_models", "vco_managed", "localhost", 11435, "vco_ollama"),
            "055 changes identity only; the install switch owns the container rename",
        )
        state = dict(conn.execute("SELECT key, value FROM app_state"))
        for key, value in NEW_APP_STATE.items():
            test.assertEqual(state.get(key), value)
        test.assertFalse(set(OLD_APP_STATE) & set(state))
        test.assertEqual(
            conn.execute("SELECT COUNT(*) FROM _schema_migrations WHERE version=55").fetchone()[0],
            1,
        )
    finally:
        conn.close()


class LocalModelsMigrationTests(unittest.TestCase):
    def test_055_renames_managed_row_and_four_app_state_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_at_54_with_ollama_state(Path(tmp))
            self.assertEqual(apply_migrations(db), 1)
            _assert_migrated(self, db)

    def test_055_preserves_each_adopted_mode(self) -> None:
        for mode, host, port, container in (
            ("adopted_container", "localhost", 11436, "foreign_ollama"),
            ("adopted_external", "gpu.lan", 11434, None),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                db = create_empty_launcher_db(Path(tmp) / "launcher.db", up_to=54)
                conn = sqlite3.connect(db)
                try:
                    conn.execute(
                        "INSERT INTO service_endpoints "
                        "(service, mode, host, port, container_name, source, updated_at) "
                        "VALUES ('ollama', ?, ?, ?, ?, 'install_probe', 1)",
                        (mode, host, port, container),
                    )
                    conn.commit()
                finally:
                    conn.close()
                apply_migrations(db)
                conn = sqlite3.connect(db)
                try:
                    self.assertEqual(
                        conn.execute(
                            "SELECT service, mode, host, port, container_name FROM service_endpoints"
                        ).fetchone(),
                        ("local_models", mode, host, port, container),
                    )
                finally:
                    conn.close()

    def test_055_new_app_state_value_wins_and_old_row_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_at_54_with_ollama_state(Path(tmp))
            conn = sqlite3.connect(db)
            conn.execute(
                "INSERT INTO app_state (key, value, updated_at) VALUES "
                "('local_models.idle_unload', 'user-new', 2)"
            )
            conn.commit()
            conn.close()
            apply_migrations(db)
            conn = sqlite3.connect(db)
            try:
                self.assertEqual(
                    conn.execute(
                        "SELECT value FROM app_state WHERE key='local_models.idle_unload'"
                    ).fetchone()[0],
                    "user-new",
                )
                self.assertIsNone(
                    conn.execute(
                        "SELECT value FROM app_state WHERE key='ollama.idle_unload'"
                    ).fetchone()
                )
            finally:
                conn.close()

    def test_crash_after_055_commit_before_version_record_converges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_at_54_with_ollama_state(Path(tmp))
            conn = sqlite3.connect(db, isolation_level=None)
            try:
                # Simulate the self-transactional SQL committing, then the
                # runner dying before its separate _schema_migrations insert.
                conn.executescript(MIGRATION_055.read_text(encoding="utf-8"))
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM _schema_migrations WHERE version=55"
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            finally:
                conn.close()
            self.assertEqual(apply_migrations(db), 1)
            _assert_migrated(self, db)
            self.assertEqual(apply_migrations(db), 0)


if __name__ == "__main__":
    unittest.main()
