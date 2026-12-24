# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 (A-046): ``read_app_state_key`` returns what is COMMITTED.

launcher.db is a WAL database that the launcher and the hub keep open; a
committed value lives in ``launcher.db-wal`` until a checkpoint. The reader
opened the file with ``immutable=1``, which makes SQLite skip the WAL.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from vco_lib.launcher_db_writer import read_app_state_key, write_app_state_key


@pytest.fixture()
def wal_db(tmp_path: Path):
    """A WAL launcher.db with one checkpointed value and a live writer that
    never checkpoints (the launcher's own open connection)."""
    path = tmp_path / "launcher.db"
    writer = sqlite3.connect(str(path), isolation_level=None, timeout=1.0)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute(
        "CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT, updated_at INTEGER)")
    writer.execute("INSERT INTO app_state VALUES ('k', 'old', 1)")
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    yield path, writer
    writer.close()


def test_a_value_still_in_the_wal_is_read(wal_db) -> None:
    path, writer = wal_db
    writer.execute("UPDATE app_state SET value = 'new' WHERE key = 'k'")
    writer.execute("INSERT INTO app_state VALUES ('fresh', 'yes', 2)")
    assert read_app_state_key(path, "k") == "new"
    assert read_app_state_key(path, "fresh") == "yes"


def test_an_uncommitted_write_is_not_read_and_nobody_waits(wal_db) -> None:
    path, writer = wal_db
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE app_state SET value = 'pending' WHERE key = 'k'")
    assert read_app_state_key(path, "k") == "old"
    writer.execute("COMMIT")
    assert read_app_state_key(path, "k") == "pending"


def test_a_value_written_by_our_own_writer_reads_back(wal_db) -> None:
    path, _writer = wal_db
    write_app_state_key(path, "k", "ours")
    assert read_app_state_key(path, "k") == "ours"


def test_a_missing_db_key_or_table_is_unknown(tmp_path: Path, wal_db) -> None:
    path, _writer = wal_db
    assert read_app_state_key(tmp_path / "absent.db", "k") is None
    assert not (tmp_path / "absent.db").exists()
    assert read_app_state_key(path, "nope") is None
    other = tmp_path / "other.db"
    sqlite3.connect(str(other)).close()
    assert read_app_state_key(other, "k") is None


def test_an_unreadable_wal_is_unknown_and_never_raises(tmp_path: Path) -> None:
    """A WAL SQLite cannot open (here a folder in its place, which fails on
    every OS and for root too)."""
    path = tmp_path / "launcher.db"
    writer = sqlite3.connect(str(path), isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE app_state (key TEXT, value TEXT, updated_at INTEGER)")
    writer.execute("INSERT INTO app_state VALUES ('k', 'v', 1)")
    writer.close()
    assert read_app_state_key(path, "k") == "v"
    for suffix in ("-wal", "-shm"):
        side = Path(f"{path}{suffix}")
        side.unlink(missing_ok=True)
        side.mkdir()
    assert read_app_state_key(path, "k") is None


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="file modes do not stop this account")
@pytest.mark.parametrize("suffix", ["", "-wal"])
def test_a_file_without_read_permission_is_unknown_and_never_raises(
        wal_db, suffix: str) -> None:
    path, writer = wal_db
    writer.execute("UPDATE app_state SET value = 'new' WHERE key = 'k'")
    blocked = Path(f"{path}{suffix}")
    mode = blocked.stat().st_mode
    blocked.chmod(0)
    try:
        assert read_app_state_key(path, "k") is None
    finally:
        blocked.chmod(mode)
    assert read_app_state_key(path, "k") == "new"
