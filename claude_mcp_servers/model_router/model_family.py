# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Model-id structure: which ids are the same MODEL at different versions.

Two owner requirements (2026-09-10/16) rest on that question and neither can
be answered from an id string treated as opaque:

* **the picker shows only the LATEST version of each family** — Fable 5.2, not
  Fable 5.1 or Fable 5 as well — so something has to know that
  ``claude-fable-5-2``, ``claude-fable-5-1`` and ``claude-fable-5`` are one
  family a version apart each;
* **a NEW model inherits at least the window of the previous model in its
  family** until someone verifies its real one, so a model that ships tomorrow
  is not advertised at the client's conservative default merely because nobody
  has edited a table yet.

**Why this is parsed rather than tabulated.** The obvious alternative is a
hand-maintained map of families to ids. It goes stale on the day a model
ships, which is precisely the day both requirements above matter — the whole
point is that a model nobody has heard of yet lands in the picker correctly.
A structural rule cannot go stale that way: it is wrong only for an id shaped
unlike every id either upstream has ever returned, and that case resolves to
``unknown``, which is the honest answer rather than a wrong one.

**One shape still parses unlike its meaning, and a catalog rule — not this
parser — keeps it out of the picker.** A FOUR-digit tail is read as a
version, not a date (only an eight-digit segment is a date — see the date
rule below), so a vendor's dated build ``<family>-0731`` parses as version
``(731,)`` and would outrank the newer ``<family>.1`` at ``(1,)`` under the
latest-only filter. Since v0.2.106 that cannot reach a picker: every vendor
row's LIVE list drops a dated build (:func:`is_dated_build`) before ranking
unless the row explicitly offers that id (owner ruling 2026-09-22). The
current offered build is ``deepseek-v4.1-flash-1214``; legacy 1017 stays
offered and routable but curated-hidden. Their tails parse as versions, so
``(4, 1, 1214)`` outranks ``(4, 1, 1017)`` under latest-only. This supersedes
the per-family ``catalog_exclude_prefixes`` entry that used to shield
``deepseek-v4-flash-0731`` alone. The parse itself is unchanged on purpose:
reading ``MMDD`` as a date would also change which windows dated ids inherit
on the request path (:func:`is_older_sibling`), a different decision.

Non-chat ids are the other shape a catalog must not rank: an id whose
segments name an output/input MODALITY (:data:`NON_CHAT_MODALITY_TOKENS` —
image, video, audio, speech recognition, speech synthesis) is not a chat
model, and :func:`is_non_chat_modality` says so by rule rather than by a
per-vendor list of literal prefixes.

The rule, in full
-----------------
Strip Claude Code's ``[1m]`` suffix and the vendor namespace, then split what
is left on ``-``, ``.`` and ``/``, then classify each segment BY SHAPE:

* an all-digit segment of exactly **8** digits is the release ``date``;
* any other all-digit segment joins ``version``, in order;
* a segment of letters then digits (``qwen4``, ``v4``, ``k3``) is split: the
  letters join ``family``, the number joins ``version`` (2026-12-22, so a
  vendor's next generation — ``qwen4-max`` after ``qwen3.8-max`` — is the
  same model a version later, not a second family);
* every remaining segment joins ``family``, hyphen-separated, in order.

Eight digits specifically because that is ``YYYYMMDD``, the shape of the dated
first-party ids (``claude-3-7-sonnet-20250219``), and no version segment any
upstream publishes is eight digits long. Reading a date as a version component
would make a dated id the newest thing in its family by twenty million
points — which is the exact mistake that would hide every undated sibling.

Classifying by shape rather than by position is what makes
``claude-3-7-sonnet-20250219`` and ``claude-sonnet-4-6`` both resolve to
family ``claude-sonnet``: the version moved from the middle of the name to the
end between those two generations, and a positional rule would have made them
two unrelated families.

**Family names are scoped by their CATALOG family, not by this module.** Two
vendors may both publish a ``glm``; nothing here can tell them apart, because
the id alone does not say. Callers group by ``(family_id, parts.family)`` —
:mod:`model_router.catalog` does — so one vendor's versions can never be
compared against another's.

Vendor-neutral by construction: the namespace is removed through
:func:`model_router.routing.split_namespace` against the registry, and the
``[1m]`` suffix through :func:`model_router.routing.strip_1m`, so neither
spelling exists twice in the package.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Optional

from .routing import split_namespace, strip_1m
from .vendors import VENDORS, Vendor

#: The separators an upstream uses inside a model id. Data, not a literal in a
#: regex, so the set is readable and the pattern below cannot drift from it.
SEGMENT_SEPARATORS = ("-", ".", "/")

_SEGMENT_RE = re.compile(f"[{re.escape(''.join(SEGMENT_SEPARATORS))}]")

#: Length of an all-digit segment that is a ``YYYYMMDD`` release date rather
#: than a version component.
DATE_SEGMENT_DIGITS = 8

#: A segment of ASCII letters followed by ASCII digits (``qwen4``, ``v4``,
#: ``k3``): the generation number glued onto the name. Letters AFTER the
#: digits (``4o``, ``256k``, ``5v``) do not match — that is a name, not a
#: version. The digit run is never a date here (no shipped id glues one).
_GLUED_VERSION_RE = re.compile(r"^(?P<name>[A-Za-z]+)(?P<number>[0-9]{1,7})$")


@dataclass(frozen=True)
class ModelIdParts:
    """One model id, taken apart.

    Attributes:
        family: the id with its version and date removed, hyphen-joined —
            ``claude-fable``, ``glm``, ``glm-flash``. Compare it only WITHIN
            one catalog family (see the module docstring).
        version: the numeric version segments, in the order they appeared.
            Tuples compare the way versions should: ``(5,) < (5, 3)``.
            Empty when the id carries no number at all.
        date: the ``YYYYMMDD`` segment, or ``None``. A string, not a date
            object: it is only ever compared to another one of the same shape,
            where lexicographic order IS chronological order, and parsing it
            would invent a failure mode for an id that is merely unusual.
        one_m: the id carried Claude Code's ``[1m]`` suffix.
        bare_id: the id with the suffix and the vendor namespace removed —
            the spelling an upstream and the context table both key on.
    """

    family: str
    version: tuple[int, ...]
    date: Optional[str]
    one_m: bool
    bare_id: str


def is_older_sibling(candidate: ModelIdParts, target: ModelIdParts) -> bool:
    """Is ``candidate`` a STRICTLY OLDER version of ``target``'s own model?

    The inheritance rule, in one place, because two callers make the same
    decision from different inputs: :func:`model_router.catalog._family_floor`
    (over one upstream's live rows) and
    :meth:`model_router.context_table.ContextTable.assume_window` (over the
    context table's rows). Two copies of "same family, older version" would
    drift, and the drift would be invisible — both sides would still answer,
    just differently, about which window a brand-new model inherits.

    Two conditions, each load-bearing:

    * **same family**, by the parsed stem — so ``claude-haiku-5`` can never
      inherit from ``claude-sonnet-5``, and ``glm-5.3-flash`` (family
      ``glm-flash``) never from ``glm-5.3`` (family ``glm``). An EMPTY family
      matches nothing, itself included: an id with no alphabetic segment tells
      us nothing about kinship, and pooling all of them would be a guess
      dressed as a rule.
    * **strictly older**, by the numeric version tuple — inheritance runs
      newer-from-older and never the reverse. A 200K model that ships after a
      1M one must not drag the 1M row down, and a 1M model must not lend its
      window BACKWARDS to an older model that never had it.

    Version ties are not "older", so two spellings of one release (dated and
    undated) never inherit from each other.
    """
    if not target.family or candidate.family != target.family:
        return False
    return candidate.version < target.version


def parse_model_id(
    model_id: str,
    vendors: Mapping[str, Vendor] = VENDORS,
) -> ModelIdParts:
    """Take ``model_id`` apart. Never raises; an unparseable id is ``unknown``.

    A blank id, an id of pure punctuation, an id with no digits — each yields
    parts that simply say so (empty family, empty version). Callers treat that
    as "nothing can be concluded", which is correct, and is why this has no
    error path: there is no id whose SHAPE should be able to fail a catalog
    fetch.
    """
    raw = (model_id or "").strip()
    bare_with_namespace = strip_1m(raw)
    one_m = bare_with_namespace != raw
    _vendor, bare_id = split_namespace(bare_with_namespace, vendors)

    family_parts: list[str] = []
    version: list[int] = []
    date: Optional[str] = None
    for segment in _SEGMENT_RE.split(bare_id):
        if not segment:
            continue
        # ``isascii`` guards ``str.isdigit``, which is True for digits in other
        # scripts too. Those join the family name instead, which is the
        # conservative outcome: a family that never matches beats a version
        # number read out of a character no upstream meant as one.
        if segment.isascii() and segment.isdigit():
            if len(segment) == DATE_SEGMENT_DIGITS:
                date = segment
            else:
                version.append(int(segment))
            continue
        glued = _GLUED_VERSION_RE.match(segment)
        if glued is not None:
            # ``qwen4`` / ``qwen3`` / ``v4``: the generation number written
            # onto the name. Split off, so ``qwen4-max`` and ``qwen3.8-max``
            # are one family (``qwen-max``) at (4,) and (3, 8).
            family_parts.append(glued["name"])
            version.append(int(glued["number"]))
            continue
        family_parts.append(segment)

    return ModelIdParts(
        family="-".join(family_parts),
        version=tuple(version),
        date=date,
        one_m=one_m,
        bare_id=bare_id,
    )


#: Segment tokens naming a NON-CHAT modality. An id carrying one as a whole
#: segment (``qwen-image-3.0-pro``, ``wan3.0-video``,
#: ``qwen-audio-3.0-asr-flash``, ``qwen-audio-3.0-tts-plus``) is an image,
#: video, voice or transcription model: a chat picker row for it answers an
#: error. Whole segments only, so a chat model whose name merely CONTAINS one
#: of these letters is never caught. Vision-capable CHAT models are named by
#: their family (``deepseek-v4.1-flash`` sees images), not by these tokens.
NON_CHAT_MODALITY_TOKENS = frozenset({"image", "video", "audio", "asr", "tts"})

#: A dated build: the id ENDS in ``-MMDD`` or ``-YYYYMMDD`` (a vendor's
#: snapshot spelling — ``deepseek-v4-pro-0813``, ``claude-3-7-sonnet-20250219``).
#: The digits are validated as a calendar month/day by :func:`is_dated_build`,
#: so a four-digit tail that cannot be a date (``-1399``) stays a version.
_DATED_TAIL_RE = re.compile(r"-(?P<year>\d{4})?(?P<month>\d{2})(?P<day>\d{2})$")


def is_dated_build(model_id: str) -> bool:
    """Does ``model_id`` end in a valid ``-MMDD`` / ``-YYYYMMDD`` date tail?

    The ``[1m]`` suffix and any vendor namespace are ignored. Month 01-12 and
    day 01-31 are required; the year, when present, is not range-checked
    (any four digits). Used by the catalog's dated-build rule — a vendor row
    publishes a dated build only when it explicitly offers that id.
    """
    bare = parse_model_id(model_id).bare_id
    match = _DATED_TAIL_RE.search(bare)
    if match is None:
        return False
    month, day = int(match["month"]), int(match["day"])
    return 1 <= month <= 12 and 1 <= day <= 31


def is_non_chat_modality(model_id: str) -> bool:
    """Is ``model_id`` an image / video / audio / ASR / TTS model?

    True when any of its segments (split on :data:`SEGMENT_SEPARATORS`,
    compared case-insensitively) is in :data:`NON_CHAT_MODALITY_TOKENS`.
    """
    bare = parse_model_id(model_id).bare_id
    return any(
        segment.lower() in NON_CHAT_MODALITY_TOKENS
        for segment in _SEGMENT_RE.split(bare)
    )


__all__ = [
    "DATE_SEGMENT_DIGITS",
    "NON_CHAT_MODALITY_TOKENS",
    "SEGMENT_SEPARATORS",
    "ModelIdParts",
    "is_dated_build",
    "is_non_chat_modality",
    "is_older_sibling",
    "parse_model_id",
]
