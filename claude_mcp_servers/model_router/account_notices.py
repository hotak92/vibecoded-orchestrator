# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Which conversation histories contain an account-fallback notice.

:mod:`model_router.accounts` decides WHEN a conversation is told that another
Claude account serves it. This module owns what follows from having told it.

The client never stores the notice, but a model that saw it wrote its thinking
after it, and Claude models with preserved thinking refuse (HTTP 400 "bound to
a different conversation"; hard on Opus 5.6 / Sonnet 5.6 / Fable 5.2) a
request whose earlier turns differ from what the model saw. That cuts both
ways, on every later turn: a history whose model SAW the notice must carry it
byte-identical at the same message, and a history whose model did not must
never get it.

What identifies such a history
------------------------------
The ANSWER the told turn received. The gateway relays that answer, so it reads
the answer's thinking signatures and tool-use ids on their way to the client
(:class:`AnswerReader`) and records them (:class:`NoticeLedger`) before the
client has the bytes. A later request contains the told turn exactly when the
same user message is at the same index AND the assistant message after it
carries one of those (:func:`find_notices`). Session ids play no part:

* a fork or resume under a new session id brings the answer along: carried;
* another conversation with the same messages (two subagents given one brief)
  has its own answer, with other signatures and ids: never carried;
* a rewind that edits or re-sends the told turn, or an earlier one, and a
  compaction, no longer contain the answer: not carried, told afresh while the
  fallback lasts;
* a told turn that was refused, or whose answer never came, has no answer and
  so no record. Overlapping requests each stand for themselves: the failure
  of one cannot remove what another one's answer established.

An answer with neither thinking nor tool use is recognised by its text, and
then only when everything before it is equal too. Known limit: two
conversations equal in every byte up to and including such a plain-text
answer, one told and one not, cannot be told apart.

A request at or above ``rewrite_buffer_bytes`` is never parsed, so it cannot
be given its notice back. The default limit is above Anthropic's own request
ceiling, so only a lowered limit makes that matter; the server marks such a
request ``account_notice_unchecked`` on its access line.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from vco_lib.atomic import atomic_write_json

from .tool_ids import SSE_BUFFER_LIMIT_BYTES
from .usage import event_payload, split_sse_events

logger = logging.getLogger(__name__)

#: How many told turns the ledger remembers, least recently used evicted
#: first. A conversation evicted from it loses its notice: bounded memory
#: beats a perfect memory of conversations nobody is still having.
NOTICE_MEMORY = 4096
#: Schema of the persisted ledger.
NOTICE_LEDGER_SCHEMA = 1

#: Token prefixes: a thinking signature or block id is unique to one answer,
#: a text is not.
_UNIQUE = "u:"
_TEXT = "t:"
_THINKING_TYPES = ("thinking", "redacted_thinking")


# ── digests ──────────────────────────────────────────────────────────────
def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def _canonical(value: Any) -> Any:
    """``value`` without any ``cache_control`` key, at any depth: the client
    moves its cache breakpoints from turn to turn, and the thinking prefix
    check does not compare them either."""
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    return value


def _canonical_message(message: Any) -> Any:
    """Also reads string content as the one text block it stands for: a
    client can only put ``cache_control`` on a block, so the same message
    changes between the two forms as the breakpoint moves."""
    out = _canonical(message)
    if isinstance(out, dict) and isinstance(out.get("content"), str):
        text = out["content"]
        out["content"] = [{"type": "text", "text": text}] if text else []
    return out


def _digest(value: Any) -> Optional[str]:
    try:
        return _hash(json.dumps(value, sort_keys=True, separators=(",", ":")))
    except (TypeError, ValueError):
        return None


def _messages(payload: Mapping[str, Any]) -> list:
    messages = payload.get("messages")
    return messages if isinstance(messages, list) else []


def message_digest(payload: Mapping[str, Any], index: int) -> Optional[str]:
    """The digest :class:`NoticeRecord` keeps for ``messages[index]``."""
    messages = _messages(payload)
    if not 0 <= index < len(messages):
        return None
    return _digest(_canonical_message(messages[index]))


def history_digest(payload: Mapping[str, Any], index: int) -> Optional[str]:
    """The digest of ``messages[0..index]`` without thinking blocks (a client
    may leave old ones out, and that changes nothing the notice depends on)."""
    history = []
    for message in _messages(payload)[: index + 1]:
        message = _canonical_message(message)
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            message["content"] = [
                b for b in message["content"]
                if not (isinstance(b, dict) and b.get("type") in _THINKING_TYPES)
            ]
        history.append(message)
    return _digest(history)


# ── the answer's identity ────────────────────────────────────────────────
def _block_tokens(block: Any) -> set[str]:
    if not isinstance(block, dict):
        return set()
    kind = block.get("type")
    if kind == "text":
        text = block.get("text")
        text = text.strip() if isinstance(text, str) else ""
        return {_TEXT + _hash(text)} if text else set()
    unique = {"thinking": "signature", "redacted_thinking": "data"}.get(str(kind), "id")
    value = block.get(unique)
    return {_UNIQUE + _hash(value)} if isinstance(value, str) and value else set()


def answer_tokens(content: Any) -> frozenset[str]:
    """What identifies an assistant message, from its ``content``."""
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return frozenset()
    return frozenset().union(*map(_block_tokens, content))


class AnswerReader:
    """Reads one relayed answer's tokens; ``learned`` is called with them as
    each content block completes, so an answer the client interrupts is known
    by the blocks it did receive. Fed a COPY of the client's bytes."""

    def __init__(self, learned: Callable[[frozenset[str]], None], *, stream: bool) -> None:
        self._learned = learned
        self._stream = stream
        self._buffer = b""
        self._over_limit = False
        self._open: dict[Any, tuple[dict, dict[str, list[str]]]] = {}

    def feed(self, chunk: bytes) -> None:
        if self._over_limit:
            return
        self._buffer += chunk
        if self._stream:
            events, self._buffer = split_sse_events(self._buffer, final=False)
            for event in events:
                self._event(event_payload(event))
        if len(self._buffer) > SSE_BUFFER_LIMIT_BYTES:
            self._over_limit = True
            self._buffer = b""
            logger.warning(
                "model-gateway: the answer to a turn that carried an account "
                "notice is too large to read; later turns of that conversation "
                "go without the notice")

    def close(self) -> None:
        """The answer is complete. A stream needs nothing more; a JSON body is
        read here, before the client gets the end of it."""
        if self._stream or not self._buffer:
            return
        raw, self._buffer = self._buffer, b""
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if isinstance(body, dict):
            self._report(answer_tokens(body.get("content")))

    def _report(self, tokens: frozenset[str]) -> None:
        if tokens:
            self._learned(tokens)

    def _event(self, event: Optional[dict]) -> None:
        if event is None:
            return
        kind, index = event.get("type"), event.get("index")
        if kind == "content_block_start" and isinstance(event.get("content_block"), dict):
            self._open[index] = (dict(event["content_block"]), {})
        elif kind == "content_block_delta" and index in self._open:
            delta = event.get("delta")
            if isinstance(delta, dict):
                for name in ("text", "signature"):
                    if isinstance(delta.get(name), str):
                        self._open[index][1].setdefault(name, []).append(delta[name])
        elif kind == "content_block_stop" and index in self._open:
            block, parts = self._open.pop(index)
            for name, more in parts.items():
                start = block.get(name)
                block[name] = (start if isinstance(start, str) else "") + "".join(more)
            self._report(answer_tokens([block]))


# ── the ledger ───────────────────────────────────────────────────────────
@dataclass(frozen=True)
class NoticeRecord:
    """One told turn: WHICH text was appended to WHICH user message, and the
    answer the model gave after reading it."""

    requested: str
    episode: int
    index: int
    #: :func:`message_digest` of the message, without the notice.
    digest: str
    #: :func:`history_digest` up to it; asked only of a plain-text answer.
    history: str
    text: str
    #: :func:`answer_tokens` of the answer; empty until one arrives.
    answer: frozenset[str] = frozenset()

    def to_json(self) -> dict:
        return {"requested": self.requested, "episode": self.episode,
                "index": self.index, "digest": self.digest, "history": self.history,
                "text": self.text, "answer": sorted(self.answer)}

    @classmethod
    def from_json(cls, raw: Any) -> "NoticeRecord":
        if not isinstance(raw, dict):
            raise ValueError("record is not an object")
        strings = [raw.get(k) for k in ("requested", "digest", "history", "text")]
        numbers = [raw.get(k) for k in ("episode", "index")]
        answer = raw.get("answer")
        if not (all(isinstance(s, str) and s for s in strings)
                and all(type(n) is int and n >= 0 for n in numbers)
                and isinstance(answer, list) and answer
                and all(isinstance(t, str) for t in answer)):
            raise ValueError("record has a missing or mistyped field")
        return cls(requested=raw["requested"], episode=raw["episode"],
                   index=raw["index"], digest=raw["digest"], history=raw["history"],
                   text=raw["text"], answer=frozenset(answer))


class ToldTurn:
    """A request on its way with a new notice. It becomes a ledger record
    only through its own answer."""

    def __init__(self, ledger: "NoticeLedger", record: NoticeRecord) -> None:
        self._ledger = ledger
        self.record = record

    def _learned(self, tokens: frozenset[str]) -> None:
        before = self.record
        self.record = replace(before, answer=before.answer | tokens)
        self._ledger.put(self.record, replacing=before)

    def answer_reader(self, *, stream: bool) -> AnswerReader:
        return AnswerReader(self._learned, stream=stream)


class NoticeLedger:
    """The answered told turns (:class:`NoticeRecord`), persisted (``path``;
    owner-only, atomic replace) on every change, so a gateway restart breaks
    no conversation. It never fails a request: without a readable file it
    starts empty, and the conversations told before then lose their notice,
    which is logged as an error naming the symptom."""

    def __init__(self, capacity: int = NOTICE_MEMORY, path: Optional[Path] = None) -> None:
        #: Used as an ordered set, least recently used first.
        self._records: "OrderedDict[NoticeRecord, None]" = OrderedDict()
        self._capacity = capacity
        self._path = path
        self._save_failed = False
        self._lock = threading.Lock()
        self._load()

    def __len__(self) -> int:
        return len(self._records)

    # ── persistence ──────────────────────────────────────────────────────
    def _load(self) -> None:
        if self._path is None:
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            self._log_lost(f"is unreadable ({exc})")
            return
        rows = doc.get("records") if isinstance(doc, dict) else None
        if not isinstance(rows, list) or doc.get("schema") != NOTICE_LEDGER_SCHEMA:
            self._log_lost("has an unknown shape")
            return
        bad = 0
        for row in rows:
            try:
                self._records[NoticeRecord.from_json(row)] = None
            except ValueError:
                bad += 1
        if bad:
            self._log_lost(f"has {bad} unreadable record(s) out of {len(rows)}")
        while len(self._records) > self._capacity:
            self._records.popitem(last=False)

    def _log_lost(self, what: str) -> None:
        logger.error(
            "model-gateway: the account-notice ledger %s %s. Conversations that "
            "were told about an account fallback before this start may now be "
            "refused with HTTP 400 \"bound to a different conversation\"; "
            "compacting such a conversation (/compact) or starting a new one "
            "fixes it. New conversations are not affected.", self._path, what)

    def _save_locked(self) -> None:
        if self._path is None:
            return
        doc = {"schema": NOTICE_LEDGER_SCHEMA,
               "records": [r.to_json() for r in self._records]}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self._path, doc, indent=None, mode=0o600)
            self._save_failed = False
        except OSError as exc:
            if not self._save_failed:
                logger.error(
                    "model-gateway: could not save the account-notice ledger %s "
                    "(%s); after a gateway restart, conversations told about an "
                    "account fallback may be refused with HTTP 400 \"bound to a "
                    "different conversation\"", self._path, exc)
            self._save_failed = True

    # ── API ──────────────────────────────────────────────────────────────
    def records(self) -> list[NoticeRecord]:
        with self._lock:
            return list(self._records)

    def put(self, record: NoticeRecord, *, replacing: Optional[NoticeRecord] = None) -> None:
        """Remember ``record``, in place of its shorter-answer self."""
        with self._lock:
            if record in self._records:
                self._records.move_to_end(record)
                return
            if replacing is not None:
                self._records.pop(replacing, None)
            self._records[record] = None
            while len(self._records) > self._capacity:
                self._records.popitem(last=False)
            self._save_locked()

    def touch(self, records: Iterable[NoticeRecord]) -> None:
        with self._lock:
            for record in records:
                if record in self._records:
                    self._records.move_to_end(record)


# ── the two payload edits ────────────────────────────────────────────────
def find_notices(payload: Mapping[str, Any],
                 records: Iterable[NoticeRecord]) -> list[NoticeRecord]:
    """The records whose told turn AND its answer are in this history, at most
    one per message, in message order (see the module docstring)."""
    messages = _messages(payload)
    tokens: dict[int, frozenset[str]] = {}
    digests: dict[int, Optional[str]] = {}
    histories: dict[int, Optional[str]] = {}
    found: dict[int, NoticeRecord] = {}
    # A fixed order, so that a tie is always settled the same way.
    for record in sorted(records, key=lambda r: (r.index, r.requested, r.episode, r.text)):
        at = record.index
        if at in found or at + 1 >= len(messages):
            continue
        if at not in tokens:
            told, answer = messages[at], messages[at + 1]
            tokens[at] = answer_tokens(answer.get("content")) if (
                isinstance(told, dict) and told.get("role") == "user"
                and isinstance(answer, dict) and answer.get("role") == "assistant"
            ) else frozenset()
        unique = {t for t in tokens[at] if t.startswith(_UNIQUE)}
        if not (unique or tokens[at]) & record.answer:
            continue
        if at not in digests:
            digests[at] = message_digest(payload, at)
        if digests[at] != record.digest:
            continue
        if not unique:
            if at not in histories:
                histories[at] = history_digest(payload, at)
            if histories[at] != record.history:
                continue
        found[at] = record
    return [found[at] for at in sorted(found)]


def notice_eligible(payload: Mapping[str, Any]) -> bool:
    """A conversation turn the model will act on: it carries tools and ends
    with a user message. Title / quota side calls carry no tools."""
    tools = payload.get("tools")
    messages = _messages(payload)
    if not isinstance(tools, list) or not tools or not messages:
        return False
    last = messages[-1]
    return isinstance(last, dict) and last.get("role") == "user"


def append_notice(payload: Mapping[str, Any], notice: str,
                  index: Optional[int] = None) -> dict:
    """A copy of ``payload`` with ``notice`` appended as the LAST content of
    message ``index`` (default: the last message). Everything before it is
    left exactly as it was (the prompt-cache prefix). The input is not
    modified. Deterministic: the same message and text always give the same
    blocks, which is what lets a later request rebuild the turn the model
    saw."""
    out = dict(payload)
    messages = list(payload["messages"])
    at = len(messages) - 1 if index is None else index
    if not 0 <= at < len(messages):
        raise ValueError("no message at that index")
    target = dict(messages[at])
    content = target.get("content")
    if isinstance(content, str):
        target["content"] = [
            {"type": "text", "text": content},
            {"type": "text", "text": notice},
        ] if content else [{"type": "text", "text": notice}]
    elif isinstance(content, list):
        target["content"] = list(content) + [{"type": "text", "text": notice}]
    else:
        raise ValueError("the message has no content to append to")
    messages[at] = target
    out["messages"] = messages
    return out


def carry_notices(ledger: NoticeLedger, payload: Mapping[str, Any],
                  tell: Optional[Callable[[], tuple[str, int, str]]] = None,
                  ) -> tuple[Mapping[str, Any], int, Optional[ToldTurn]]:
    """``(payload, how many notices were put back, the newly told turn)``.

    Puts back every notice this history contains. ``tell`` is given while the
    request is served by a fallback and returns ``(requested account, episode,
    notice text)``; the last turn is then told, unless the history already
    contains the notice of that episode. The input is not modified."""
    found = find_notices(payload, ledger.records())
    ledger.touch(found)
    out = payload
    for record in found:
        out = append_notice(out, record.text, record.index)
    if tell is None or not notice_eligible(payload):
        return out, len(found), None
    requested, episode, text = tell()
    if any((r.requested, r.episode) == (requested, episode) for r in found):
        return out, len(found), None
    index = len(payload["messages"]) - 1
    digest, history = message_digest(payload, index), history_digest(payload, index)
    if digest is None or history is None:
        return out, len(found), None
    record = NoticeRecord(requested, episode, index, digest, history, text)
    return append_notice(out, text, index), len(found), ToldTurn(ledger, record)


__all__ = [
    "AnswerReader",
    "NoticeLedger",
    "NoticeRecord",
    "ToldTurn",
    "answer_tokens",
    "append_notice",
    "carry_notices",
    "find_notices",
    "history_digest",
    "message_digest",
    "notice_eligible",
]
