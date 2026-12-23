# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The code graph's ONE source-file reader (v0.2.113).

Every extractor used to read ``utf-8`` with ``errors="ignore"``: a UTF-16 file
(what Windows PowerShell 5.1 writes with ``>`` / ``Out-File``) came out
NUL-interleaved, so its module row was written and its functions were not, and
a Latin-1 file lost its accented letters. Nothing said so.

:func:`read_source` decodes what it can recognise and reports what it cannot:

* valid UTF-8 — returned exactly as before (same text, so the same file hash);
* a UTF-16 / UTF-32 byte-order mark, or the NUL pattern of BOM-less UTF-16;
* UTF-8 with a few broken bytes — read as before, with a ``problem``;
* another 8-bit encoding — the ``coding:`` line, then the Windows ANSI code
  page, then Windows-1252; Latin-1 with a ``problem`` when none fits;
* binary data — ``text is None``, with a ``problem``.

A ``problem`` is counted and named in the run's summary
(:func:`note_problem` / :func:`summary_line`).
"""
from __future__ import annotations

import codecs
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

#: How many files the summary names before "and N more".
NAMED_IN_SUMMARY = 20

# UTF-32 first: its little-endian mark starts with UTF-16's.
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
)
_C1_CONTROL = re.compile("[\x80-\x9f]")
_CODING_RE = re.compile(rb"^[ \t\f]*(?:#|//|--).*?coding[:=][ \t]*([-\w.]+)", re.ASCII)


@dataclass(frozen=True)
class SourceText:
    """A file's text (``None``: not text) and what was wrong with it, if any."""

    text: Optional[str]
    problem: str = ""


def _utf16_without_bom(data: bytes) -> Optional[str]:
    """The byte order when ``data`` looks like BOM-less UTF-16: ASCII-heavy
    text has a NUL in (almost) every second byte, always on the same side."""
    if len(data) < 4 or len(data) % 2:
        return None
    pairs = len(data) // 2
    even, odd = data[::2].count(0), data[1::2].count(0)
    if odd > pairs * 0.4 and even <= pairs * 0.02:
        return "utf-16-le"
    if even > pairs * 0.4 and odd <= pairs * 0.02:
        return "utf-16-be"
    return None


def _try(data: bytes, encoding: str) -> Optional[str]:
    try:
        return data.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        return None


def _declared_encoding(data: bytes) -> Optional[str]:
    for line in data.split(b"\n", 2)[:2]:
        match = _CODING_RE.match(line)
        if match:
            return match.group(1).decode("ascii")
    return None


def _decode(data: bytes) -> SourceText:
    for mark, encoding in _BOMS:
        if data.startswith(mark):
            text = _try(data, encoding)
            if text is not None:
                return SourceText(text)
            return SourceText(None, f"broken {encoding.upper()} text")
    wide = _utf16_without_bom(data)
    if wide:
        text = _try(data, wide)
        if text is not None:
            return SourceText(text)
    text = _try(data, "utf-8")
    if text is not None:
        return SourceText(text)
    if b"\0" in data:
        return SourceText(None, "binary data")
    lossy = data.decode("utf-8", errors="replace")
    broken = lossy.count("\ufffd")
    if sum(1 for ch in lossy if ch > "\x7f") - broken > broken:
        return SourceText(data.decode("utf-8", errors="ignore"),
                          f"UTF-8 with {broken} unreadable byte(s) left out")
    encodings = [_declared_encoding(data), "mbcs" if sys.platform == "win32" else None, "cp1252"]
    for encoding in encodings:
        text = _try(data, encoding) if encoding else None
        # "mbcs" never refuses: a byte its code page does not have comes back as
        # a control character.
        if text is not None and not (encoding == "mbcs" and _C1_CONTROL.search(text)):
            return SourceText(text)
    return SourceText(data.decode("latin-1"), "unknown encoding, accented letters may be wrong")


def decode_source(data: bytes) -> SourceText:
    """:class:`SourceText` of a file's bytes; line ends become ``\\n``."""
    got = _decode(data)
    if got.text is None:
        return got
    return SourceText(got.text.replace("\r\n", "\n").replace("\r", "\n"), got.problem)


def read_source(path: Path) -> SourceText:
    """:func:`decode_source` of the file at ``path``. ``OSError`` propagates."""
    return decode_source(Path(path).read_bytes())


def note_problem(ctx: Any, rel_path: str, got: SourceText) -> None:
    """Remember ``rel_path`` for the run's summary when it had a problem."""
    if got.problem:
        ctx.__dict__.setdefault("_source_problems", {})[rel_path] = got.problem


def summary_line(problems: Dict[str, str]) -> str:
    """The summary's sentence for the files that could not be read cleanly."""
    if not problems:
        return ""
    names = sorted(problems)
    shown = "; ".join(f"{n} ({problems[n]})" for n in names[:NAMED_IN_SUMMARY])
    more = len(names) - NAMED_IN_SUMMARY
    return f"Files not read cleanly: {len(names)} - {shown}" + (f"; and {more} more" if more > 0 else "")
