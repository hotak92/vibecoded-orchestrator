# ruff: noqa: F811 — the imported pytest fixtures are used as parameters
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: source files are decoded, not read as UTF-8 whatever they are.

A UTF-16 script (Windows PowerShell 5.1's default for ``>``) got a module row
and no functions; a Latin-1 file lost its accented letters. Nothing said so.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.test_v0292_reindex_analyzer_gate import (  # noqa: F401 — fixtures
    World,
    analyzer_mod,
    world,
)
from vco_lib.codegraph_source_text import decode_source, read_source

PS = "function Get-Città {\r\n  Write-Output 'è'\r\n}\r\n\r\nfunction Set-Other {\r\n  Get-Città\r\n}\r\n"
UNIX = PS.replace("\r\n", "\n")


@pytest.mark.parametrize("data", [
    PS.encode("utf-16"),  # with the mark
    PS.encode("utf-16-le"),
    PS.encode("utf-16-be"),
    b"\xfe\xff" + PS.encode("utf-16-be"),
    PS.encode("utf-32"),
    PS.encode("utf-8"),
    PS.encode("cp1252"),
], ids=["utf16-bom", "utf16le", "utf16be", "utf16be-bom", "utf32", "utf8", "cp1252"])
def test_the_same_text_whatever_the_encoding(data: bytes) -> None:
    got = decode_source(data)
    assert (got.text, got.problem) == (UNIX, "")


def test_a_declared_encoding_wins() -> None:
    text = "# -*- coding: cp1251 -*-\nname = 'Привет'\n"
    assert decode_source(text.encode("cp1251")).text == text


@pytest.mark.parametrize("data", [
    b"", b"plain = 1\r\n", "a = 'è'\n".encode(), b"\xef\xbb\xbfx = 1\n", b"s = '\0'\nmore = 2\n",
    "ok = 'èèè'\n".encode() + b"\xff\n",
], ids=["empty", "crlf", "utf8", "utf8-bom", "one-nul", "one-broken-byte"])
def test_a_utf8_file_reads_as_before_so_its_hash_does_not_move(data: bytes, tmp_path: Path) -> None:
    path = tmp_path / "f.py"
    path.write_bytes(data)
    assert read_source(path).text == path.read_text(encoding="utf-8", errors="ignore")


def test_what_cannot_be_read_says_so() -> None:
    assert decode_source(b"\x7fELF\x02\x00\x00\xff\xfe\x01").text is None
    for data in (b"\x7fELF\x02\x00\x00\xff\xfe\x01", b"\x81\x8d\x9d hello", b"\xff\xfe\x00"):
        assert decode_source(data).problem


def test_a_walk_indexes_utf16_functions_and_names_the_unreadable_file(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture,
) -> None:
    (tmp_path / "tool.ps1").write_bytes(PS.encode("utf-16"))
    (tmp_path / "marked.py").write_bytes(b"\xef\xbb\xbfdef marked():\n    return 1\n")
    (tmp_path / "blob.py").write_bytes(b"\x7fELF\x02\x00\x00\xff\xfe\x01")
    (tmp_path / "plain.py").write_text("def plain():\n    return 1\n", encoding="utf-8")
    world.walk(tmp_path)
    names = {r.properties["full_name"] for r in world.collection("CodeFunction").rows.values()}
    assert {"tool.Set-Other", "marked.marked", "plain.plain"} <= names
    out = capsys.readouterr().out
    assert "Files not read cleanly: 1 - blob.py (binary data)" in out
    modules = {r.properties["path"]: r.properties for r in world.collection("CodeModule").rows.values()}
    assert "blob.py" not in modules
    assert modules["plain.py"]["file_hash"] == hashlib.sha256(
        (tmp_path / "plain.py").read_bytes()).hexdigest()
