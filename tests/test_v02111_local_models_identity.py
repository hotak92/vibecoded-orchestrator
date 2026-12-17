# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Migration 055: Ollama-era stored identity becomes runtime-neutral."""

from __future__ import annotations

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

#: The three keys 055 renames (old -> new).
RENAMED_KEYS = {
    "ollama.idle_unload": "local_models.idle_unload",
    "kg_summary_ollama_model": "kg_summary_local_model",
    "code_embed_ollama_model": "code_embed_local_model",
}
#: Kept on purpose (M1): the name of old data, read under this name by the
#: importers (service_endpoints.py / .rs, service_reconcile.py).
PORT_OVERRIDE_KEY = "ollama.port_override"
OLD_APP_STATE = {
    PORT_OVERRIDE_KEY: "11436",
    "ollama.idle_unload": "10m",
    "kg_summary_ollama_model": "summary-old",
    "code_embed_ollama_model": "embed-old",
}
NEW_APP_STATE = {
    PORT_OVERRIDE_KEY: "11436",
    "local_models.idle_unload": "10m",
    "kg_summary_local_model": "summary-old",
    "code_embed_local_model": "embed-old",
}


def _db_before_055_with_ollama_state(root: Path, *, up_to: int = 54) -> Path:
    db = create_empty_launcher_db(root / "launcher.db", up_to=up_to)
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
            "SELECT service, mode, backend, host, port, container_name FROM service_endpoints"
        ).fetchone()
        test.assertEqual(
            row,
            ("local_models", "vco_managed", "container", "localhost", 11435, "vco_ollama"),
            "055 changes identity and marks every pre-existing row container-backed; "
            "the install switch owns the container rename",
        )
        state = dict(conn.execute("SELECT key, value FROM app_state"))
        for key, value in NEW_APP_STATE.items():
            test.assertEqual(state.get(key), value)
        test.assertFalse(set(RENAMED_KEYS) & set(state))
        test.assertNotIn("local_models.port_override", state)
        test.assertEqual(
            conn.execute("SELECT COUNT(*) FROM _schema_migrations WHERE version=55").fetchone()[0],
            1,
        )
    finally:
        conn.close()


class LocalModelsMigrationTests(unittest.TestCase):
    def test_stale_dist_hub_is_bridged_before_the_python_writer(self) -> None:
        """CI order: the v0.2.110 dist hub leaves schema 053. Schema 054 is
        the crash-resume case; both must reach 055 before Python writes."""
        from vco_lib import service_endpoints as se
        from vco_lib import service_reconcile as sr

        for up_to in (53, 54):
            with self.subTest(up_to=up_to), tempfile.TemporaryDirectory() as tmp:
                db = _db_before_055_with_ollama_state(Path(tmp), up_to=up_to)
                with mock.patch("vco_lib.hub_ensure.find_hub_binary",
                                return_value=Path("/old-dist/vct-hub")):
                    ensured = sr.ensure_registry(
                        Path(tmp),
                        run=lambda *a, **k: subprocess.CompletedProcess(a[0], 0),
                        db_path=db,
                    )
                self.assertEqual(ensured, (True, ""))
                se.write_rows(
                    [se.EndpointRow("code_embed", "vco_managed", 11440, "install_probe")],
                    db_path=db,
                )
                self.assertEqual(se.load_rows(db)["code_embed"].backend, "container")
                _assert_migrated(self, db)
                conn = sqlite3.connect(db)
                try:
                    self.assertEqual(
                        conn.execute(
                            "SELECT version FROM _schema_migrations WHERE version >= 54 ORDER BY version"
                        ).fetchall(),
                        [(54,), (55,)],
                        "055 must never be recorded while 054 is orphaned",
                    )
                finally:
                    conn.close()

    def test_055_renames_managed_row_and_three_app_state_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_before_055_with_ollama_state(Path(tmp))
            self.assertEqual(apply_migrations(db), 1)
            _assert_migrated(self, db)

    def test_055_leaves_the_retired_port_override_key_for_its_importers(self) -> None:
        """M1: ``ollama.port_override`` names old data; the importers read and
        delete it under that name, so 055 must not move it."""
        from vco_lib import service_endpoints as se

        self.assertIn(PORT_OVERRIDE_KEY, se.RETIRED_APP_STATE_KEYS.values())
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_before_055_with_ollama_state(Path(tmp))
            apply_migrations(db)
            conn = sqlite3.connect(db)
            try:
                self.assertEqual(
                    conn.execute("SELECT value FROM app_state WHERE key=?",
                                 (PORT_OVERRIDE_KEY,)).fetchone(),
                    ("11436",),
                )
            finally:
                conn.close()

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
                            "SELECT service, mode, backend, host, port, container_name FROM service_endpoints"
                        ).fetchone(),
                        ("local_models", mode, "container", host, port, container),
                    )
                finally:
                    conn.close()

    def test_055_new_app_state_value_wins_and_old_row_is_deleted(self) -> None:
        """All four state keys with a value ALREADY under the new name: each
        renamed key keeps the new value and loses the old row; the kept
        ``ollama.port_override`` and a same-named new key are both untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_before_055_with_ollama_state(Path(tmp))
            conn = sqlite3.connect(db)
            for new in (*RENAMED_KEYS.values(), "local_models.port_override"):
                conn.execute(
                    "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, 2)",
                    (new, f"user-new:{new}"),
                )
            conn.commit()
            conn.close()
            apply_migrations(db)
            conn = sqlite3.connect(db)
            try:
                state = dict(conn.execute("SELECT key, value FROM app_state"))
            finally:
                conn.close()
            for old, new in RENAMED_KEYS.items():
                with self.subTest(key=old):
                    self.assertEqual(state.get(new), f"user-new:{new}")
                    self.assertNotIn(old, state)
            self.assertEqual(state.get(PORT_OVERRIDE_KEY), "11436")
            self.assertEqual(state.get("local_models.port_override"),
                             "user-new:local_models.port_override")

    def test_055_backend_check_allows_only_managed_native_local_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_before_055_with_ollama_state(Path(tmp))
            apply_migrations(db)
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "UPDATE service_endpoints SET backend='native' "
                    "WHERE service='local_models' AND mode='vco_managed'"
                )
                self.assertEqual(
                    conn.execute("SELECT backend FROM service_endpoints WHERE service='local_models'")
                    .fetchone(),
                    ("native",),
                )
                for service, mode, backend in (
                    ("weaviate", "vco_managed", "native"),
                    ("local_models", "adopted_external", "native"),
                    ("local_models", "vco_managed", "process"),
                ):
                    with self.subTest(service=service, mode=mode, backend=backend):
                        with self.assertRaises(sqlite3.IntegrityError):
                            if service == "local_models":
                                conn.execute(
                                    "UPDATE service_endpoints SET mode=?, backend=? "
                                    "WHERE service='local_models'",
                                    (mode, backend),
                                )
                            else:
                                conn.execute(
                                    "INSERT INTO service_endpoints "
                                    "(service, mode, backend, host, port, grpc_port, source, updated_at) "
                                    "VALUES (?, ?, ?, 'localhost', 12000, ?, 'install_probe', 1)",
                                    (service, mode, backend, 50052),
                                )
            finally:
                conn.close()

    def test_crash_after_055_commit_before_version_record_converges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _db_before_055_with_ollama_state(Path(tmp))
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
