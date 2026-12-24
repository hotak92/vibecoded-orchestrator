# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A stored summary is strictly shorter than the text it summarizes (owner
2026-12-23), and what a sidecar entry says when there is no such summary.

One home for both writers (``generate-kg-summary.py``,
``generate-code-summary.py``) and every reader (retrieval, the pending scan).

An entry field that holds no text because none is wanted is named in the
entry's ``omitted`` map with the reason. Such a field is complete: it is not
"missing", and it is not asked for again until the source changes. A reader
that finds every field omitted shows the source's own text.
"""

from __future__ import annotations

from typing import Any, Iterable

OMITTED_FIELD = "omitted"
#: The source is too short to be worth a summary; no model was called.
OMIT_SOURCE_SHORT = "source_too_short"
#: The model answered twice with a text as long as the source.
OMIT_NOT_SHORTER = "answer_not_shorter"

#: The two texts of a KG sidecar entry.
NOTE_LEVELS = ("description", "summary")

#: A note (or a note's chunk) below this many characters gets no summary.
#: Measured on 459 notes of one project (2026-12-23): 236 of the 252 notes
#: below it had a description as long as the note, against 3 of the 207 above.
MIN_NOTE_CHARS = 600


def is_shorter(text: Any, source: str) -> bool:
    """True when *text* has fewer characters than *source*."""
    return isinstance(text, str) and len(text.strip()) < len(source.strip())


def is_omitted(entry: Any, level: str) -> bool:
    """True when *entry* records that *level* deliberately holds no text."""
    omitted = entry.get(OMITTED_FIELD) if isinstance(entry, dict) else None
    return isinstance(omitted, dict) and level in omitted


def shows_own_text(entry: Any, levels: Iterable[str] = NOTE_LEVELS) -> bool:
    """True when *entry* records that the source's own text stands in for
    every one of *levels*."""
    return all(is_omitted(entry, level) and not entry.get(level)
               for level in levels)


def length_limit(source: str, *, at_most: int, share: int) -> int:
    """The character limit a prompt states: ``1/share`` of the source, and
    never more than *at_most*."""
    return max(1, min(at_most, len(source.strip()) // share))
