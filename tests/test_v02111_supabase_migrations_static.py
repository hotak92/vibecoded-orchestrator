# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — static checks on the Supabase migrations (no database here).

Why these exist (found 2026-12-14 while reconciling the production migration
history):

* `supabase db push` compares a migration with the remote history by the
  VERSION PREFIX of its file name, as a plain string. Two files sharing a
  prefix make it refuse to start — four April/May files did — and a mix of
  8-digit and 14-digit versions sorts out of chronological order.
* `COMMENT ON … IS` takes a string LITERAL. The 20260516 migration built the
  table comment with `'…' || '…'`, a PostgreSQL syntax error, so that
  migration could never be applied by `db push`; production's telemetry table
  was created by hand in an older shape and three columns were missing until
  v0.2.111. A text-only test cannot parse SQL, so the rule checked here is
  narrow and exact: inside a COMMENT statement nothing but string literals,
  comments and whitespace may follow IS.
"""

from __future__ import annotations

import re
from pathlib import Path

from vco_lib import schema_migration_runner as smr

_MIGRATIONS = Path(__file__).resolve().parents[1] / "launcher" / "supabase" / "migrations"
_FILES = sorted(_MIGRATIONS.glob("*.sql"))
# A string literal, with SQL '' escaping; comments and whitespace may sit between literals.
_LITERAL = r"'(?:[^']|'')*'"
_FILLER = r"(?:\s+|--[^\n]*\n|/\*.*?\*/)*"
_COMMENT_IS = re.compile(r"\bcomment\s+on\s+", re.IGNORECASE)
_STRING_TAIL = re.compile(
    r"^(?:" + _FILLER + _LITERAL + r")(?:" + _FILLER + _LITERAL + r")*" + _FILLER + r"$",
    re.DOTALL,
)


def _statements() -> dict[str, list[str]]:
    return {f.name: smr._split_sql_statements(f.read_text()) for f in _FILES}


def test_migrations_exist():
    assert _FILES, "launcher/supabase/migrations holds no .sql file"


def test_every_file_has_its_own_version():
    versions: dict[str, str] = {}
    for f in _FILES:
        m = re.match(r"^(\d+)_([A-Za-z0-9_]+)\.sql$", f.name)
        assert m, f"{f.name}: expected <version>_<name>.sql"
        version = m.group(1)
        assert version not in versions, (
            f"{f.name} shares version {version} with {versions[version]}: "
            "`supabase db push` refuses to start on two files with one version"
        )
        versions[version] = f.name


def test_versions_are_sorted_by_time_when_sorted_by_name():
    """A fresh database applies the files in version order; that order must be the chronological one."""
    names = [f.name.split("_")[0] for f in _FILES]
    assert names == sorted(names)


def test_every_version_is_the_14_digit_form():
    """`YYYYMMDDHHmmss`: the only form that sorts by time as a plain string (8-digit and 14-digit mixed do not)."""
    for f in _FILES:
        assert re.match(r"^\d{14}_", f.name), f"{f.name}: version is not 14 digits"


def test_the_marker_keeps_the_version_the_remote_history_holds():
    """The remote history row for gdpr_requests is 20260427000000 (moved there in v0.2.111); its file must match."""
    marker = _MIGRATIONS / "20260427000000_gdpr_requests.sql"
    assert marker.is_file()
    assert smr._split_sql_statements(marker.read_text()) == [], "the marker must hold no statement"


def test_comment_on_takes_string_literals_only():
    bad: list[str] = []
    for name, stmts in _statements().items():
        for stmt in stmts:
            head = stmt.lstrip()
            # skip leading comments to find the keyword
            code = re.sub(r"^(?:\s+|--[^\n]*\n|/\*.*?\*/)+", "", head)
            if not _COMMENT_IS.match(code):
                continue
            m = re.search(r"\bis\b", code, re.IGNORECASE)
            assert m, f"{name}: COMMENT without IS:\n{stmt[:200]}"
            tail = code[m.end():]
            if tail.strip().upper() == "NULL":
                continue
            if not _STRING_TAIL.match(tail):
                bad.append(f"{name}: {' '.join(stmt.split())[:160]}")
    assert not bad, (
        "COMMENT ON … IS takes a string literal only — `||` is a syntax error "
        "(use adjacent literals on separate lines):\n" + "\n".join(bad)
    )


def test_every_statement_is_terminated():
    """An unterminated tail would be silently completed by the client; migrations end with `;`."""
    for f in _FILES:
        text = f.read_text()
        if not smr._split_sql_statements(text):
            continue  # a comment-only marker file holds no statement
        code = re.sub(r"--[^\n]*", "", text).rstrip()
        assert code.endswith(";"), f"{f.name}: last statement is not terminated by `;`"
