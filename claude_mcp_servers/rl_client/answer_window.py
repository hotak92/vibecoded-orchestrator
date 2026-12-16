# Copyright (C) 2026 VibeCoded Tools — AGPL-3.0-or-later
"""Answer-window extraction for RL citation detection — shared home (v0.2.70).

ONE home for the logic that turns a Claude Code session transcript into the
"answer window" the citation cosine is computed against. Used by BOTH:

  * the in-process MCP monitor (``weaviate_mcp.server._rl_answer_monitor``),
    which shrinks to a thin caller of these helpers, and
  * the turn-end Stop-hook drain (``scripts/rl_drain_citations.py``), which
    recovers hook-path citations the doomed asyncio monitor never could.

D5.1 signal contract (do NOT change): the "answer" = assistant TEXT + THINKING +
tool_use INPUT only. Tool RETURNS are EXCLUDED — RL trains on what the LLM
EMITS, not on shell output / file dumps / API JSON that would drown the signal.

Pure functions apart from the transcript loaders (file I/O plus one
process-global, lock-guarded parse cache, and the drain's persisted transcript
skeleton); no async, no server.py import. The
transcript-loading and KG-position helpers are also here so the drain doesn't have to reach into
server.py for them (the modularity rule: one concern, one home).
"""

from __future__ import annotations

import json as _json
import os as _os
import re as _re
import shlex as _shlex
import threading as _threading
from datetime import datetime as _datetime, timezone as _timezone
from pathlib import Path  # used in string annotations (load_messages arg)
from typing import Any as _Any

__all__ = [
    "DEFAULT_ANSWER_THRESHOLD_TOKENS",
    "TOOL_CONTENT_LIMIT",
    "KG_SEARCH_TOOLS",
    "load_messages",
    "load_messages_cached",
    "slim_message",
    "stat_signature",
    "find_kg_positions",
    "find_cli_kg_queries",
    "cli_kg_search_queries",
    "extract_answer_window",
    "answer_window_chars",
    "window_token_estimate",
    "TranscriptSkeleton",
    "load_transcript_skeleton",
    "match_position_for_query",
    "match_position_by_timestamp",
    "token_estimate",
]

# Default accumulation/truncation CAP, in tokens. The citation gate uses the
# same value (see weaviate_mcp.server._RL_MIN_ANSWER_TOKENS_FOR_CITATION). 1
# token ≈ 4 chars (qwen3 BPE empirical average).
DEFAULT_ANSWER_THRESHOLD_TOKENS: int = 25_000
# Per tool_use input cap, in chars — bounds any single tool call's contribution.
TOOL_CONTENT_LIMIT: int = 20_000

# KG search tool names as they appear in transcripts (with + without prefix).
# v0.2.73 RL-2: the CODE search tool is included so code retrievals get
# transcript positions (find_kg_positions) and become citable once code
# citation staging lands. Structural lookups (query_code_structure) are
# deliberately excluded — they carry no semantic candidates to cite.
KG_SEARCH_TOOLS: frozenset[str] = frozenset({
    "hybrid_search", "semantic_graph_search",
    "search_code_graph",
    "mcp__weaviate-kg__hybrid_search",
    "mcp__weaviate-kg__semantic_graph_search",
    "mcp__weaviate-kg__search_code_graph",
})


# Sentinel for "this line carries no message" (blank / unparseable). A JSON
# ``null`` line IS a message to the pre-W6-MEM loader (it appended ``None``), so
# ``None`` cannot double as the skip marker.
_NO_MESSAGE = object()


def _parse_line(raw: bytes) -> object:
    """Parse ONE transcript line; ``_NO_MESSAGE`` for blank/unparseable lines.

    The one line parser shared by the full loader and the incremental cache, so
    both agree on which lines become messages. ``json.loads`` takes the raw
    bytes (UTF-8/16/32 auto-detected); invalid JSON *and* undecodable bytes are
    skipped (both are ``ValueError`` subclasses) — a corrupt line never aborts
    the rest of the transcript.
    """
    line = raw.strip()
    if not line:
        return _NO_MESSAGE
    try:
        return _json.loads(line)
    except ValueError:
        return _NO_MESSAGE


def load_messages(transcript_path: "str | Path") -> list[dict]:
    """Load all JSONL messages from a transcript file, unmodified. Soft-fail to [].

    The full, faithful parse (every field of every line). The long-lived MCP
    monitor and the Stop-hook drain read through ``load_messages_cached``
    instead, which keeps only the fields the answer-window consumers read.
    """
    messages: list = []
    try:
        with open(transcript_path, "rb") as fh:
            for line in fh:
                msg = _parse_line(line)
                if msg is not _NO_MESSAGE:
                    messages.append(msg)
    except OSError:
        pass
    return messages


# ---- W6-MEM: slim messages — keep only what the consumers read --------------
#
# The consumers of a loaded transcript are exactly the functions of this module
# (``find_kg_positions``, ``extract_answer_window``, ``match_position_for_query``,
# ``match_position_by_timestamp``) plus ``rl_enrichment._rl_human_turn_after``.
# Between them they read: the message's ``type`` and ``timestamp``, and
# ``message.content`` — a string, or a block list whose blocks are read for
# ``type`` plus ``text`` / ``thinking`` / tool_use ``name`` + ``input``. Nothing
# else. Tool RESULTS (user-type ``tool_result`` blocks and the top-level
# ``toolUseResult`` echo), thinking signatures, usage, ids and every other
# envelope field are the bulk of a long transcript's bytes and are never read.
#
# Block LISTS keep their length (an unread block becomes a ``{"type": ...}``
# stub, never removed), so every (msg_idx, blk_idx) position is the same as in
# the full parse. Message objects that are not dicts are kept as they are, so a
# malformed transcript behaves exactly as it did under the full parse.
_KEPT_BLOCK_FIELDS: "dict[str, tuple[str, ...]]" = {
    "text": ("text",),
    "thinking": ("thinking",),
    "tool_use": ("name", "input"),
}
_CONTENT_MESSAGE_TYPES = frozenset({"assistant", "user"})


def _slim_block(block: _Any) -> _Any:
    if not isinstance(block, dict):
        return block
    out: dict = {}
    if "type" in block:
        out["type"] = block["type"]
    btype = block.get("type")
    for field in _KEPT_BLOCK_FIELDS.get(btype, ()) if isinstance(btype, str) else ():
        if field in block:
            out[field] = block[field]
    return out


def slim_message(msg: _Any) -> _Any:
    """Reduce a parsed transcript message to the fields the consumers read."""
    if not isinstance(msg, dict):
        return msg
    out: dict = {}
    for key in ("type", "timestamp"):
        if key in msg:
            out[key] = msg[key]
    if msg.get("type") in _CONTENT_MESSAGE_TYPES and "message" in msg:
        inner = msg["message"]
        if isinstance(inner, dict):
            slim_inner: dict = {}
            if "content" in inner:
                content = inner["content"]
                if isinstance(content, list):
                    content = [_slim_block(b) for b in content]
                slim_inner["content"] = content
            out["message"] = slim_inner
        else:
            out["message"] = inner
    return out


# ---- v0.2.73 Concern-B + W6-MEM: read-bounding, ONE shared home -------------
#
# The answer monitor (rl_enrichment._rl_answer_monitor) polls every
# _RL_MONITOR_POLL_INTERVAL seconds; the drain (rl_drain_citations) reads once
# per Stop. Per the modularity ruling the read-bounding lives in ONE place all
# callers share, not forked per caller.
#
# v0.2.73 added a process-global parse cache keyed on (mtime, size) that
# re-parsed the WHOLE file on any change and was bounded by entry COUNT only.
# On a 1.5 GB transcript that meant a multi-GB parsed list per entry, a full
# re-parse every time the busy transcript grew (the old list held until the new
# one was built), and — since the monitor called it inside the event loop —
# every MCP tool call stalled for the length of each parse (W6-MEM, 2026-10-13:
# one MCP process at 6.5 GB). The W6-MEM cache instead:
#
#   * parses INCREMENTALLY: Claude Code transcripts are append-only JSONL, so an
#     entry remembers the byte offset of the last complete line it consumed and
#     a grown file costs only its new bytes. It re-parses from byte 0 only when
#     the file was truncated or replaced: size below the consumed offset, a new
#     (st_dev, st_ino), or the byte before the offset no longer a newline;
#   * never consumes a partial final line (a writer mid-append): the fragment is
#     parsed tentatively and returned when it is complete JSON — exactly what a
#     full parse would return — but its bytes are re-read next time;
#   * stores SLIM messages (``slim_message``) and is bounded in estimated BYTES
#     (``memory_bounds.transcript_cache_max_bytes``) as well as in entries;
#   * is thread-safe with PER-PATH locking: the monitor runs the load in a
#     worker thread, so two threads can ask for the same transcript at once.
#     Each path has its own lock, held for that path's whole read-and-parse,
#     so two callers on the SAME transcript share one parse (the second waits,
#     then finds the entry current) instead of both parsing it. A short global
#     lock guards only the dict operations (lookup, re-insert, eviction, the
#     per-path lock table) and is never held while reading or parsing, so a
#     slow first parse of one transcript never delays a caller on another.
#
# The caller gets a fresh list (a shallow copy of the cached message list, plus
# the tentative tail when there is one), never the cached object itself — see
# ``load_messages_cached``. Pure-stdlib; identical on Windows (os.stat st_ino is
# a stable file id on NTFS).

# Entry-count cap, kept beside the byte cap: a long-lived MCP serving many small
# subagent transcripts is bounded by this, a few huge ones by the byte cap.
_MESSAGE_CACHE_MAX = 32


class _CacheEntry:
    """One transcript's incremental parse state."""

    __slots__ = ("file_id", "offset", "size", "mtime", "messages", "est_bytes",
                 "tail_msg")

    def __init__(self, file_id: "tuple[int, int]") -> None:
        self.file_id = file_id
        self.offset = 0          # bytes consumed (end of the last complete line)
        self.size = -1           # st_size at the last read
        self.mtime = -1.0        # st_mtime at the last read
        self.messages: list = []
        self.est_bytes = 0       # estimated retained bytes of ``messages``
        # The parsed partial final line (or _NO_MESSAGE); never counted as
        # consumed, so its bytes are re-read once the writer completes it.
        self.tail_msg: object = _NO_MESSAGE


# path(str) -> _CacheEntry; dict insertion order is the LRU order (a hit moves
# the key to the end).
_MESSAGE_CACHE: "dict[str, _CacheEntry]" = {}
# Guards ``_MESSAGE_CACHE`` and ``_PATH_LOCKS`` — dict operations only, never
# held across file I/O or parsing.
_CACHE_LOCK = _threading.Lock()
# path(str) -> [per-path lock, number of callers holding or waiting on it]. An
# entry exists only while some caller uses the path; the last one out removes
# it, so the table never outgrows the number of in-flight loads.
_PATH_LOCKS: "dict[str, list]" = {}


def _acquire_path_lock(key: str) -> "_threading.Lock":
    """Register as a user of ``key``'s lock and return it (not yet acquired)."""
    with _CACHE_LOCK:
        slot = _PATH_LOCKS.get(key)
        if slot is None:
            slot = _PATH_LOCKS[key] = [_threading.Lock(), 0]
        slot[1] += 1
        return slot[0]


def _release_path_lock(key: str) -> None:
    """Drop one use of ``key``'s lock; forget the lock when nobody uses it."""
    with _CACHE_LOCK:
        slot = _PATH_LOCKS.get(key)
        if slot is None:
            return
        slot[1] -= 1
        if slot[1] <= 0:
            del _PATH_LOCKS[key]


def stat_signature(transcript_path: "str | Path") -> "tuple[float, int] | None":
    """Return ``(st_mtime, st_size)`` for a transcript, or None if unstattable.

    The cheap change-detector of the monitor's idle-poll short-circuit: two
    polls with the same signature saw the same bytes, so there is nothing new
    to read, parse, or recount. Soft-fail to None (treated as "changed /
    unknown" by callers so they never skip on error)."""
    try:
        st = _os.stat(transcript_path)
    except OSError:
        return None
    return (st.st_mtime, st.st_size)


def _read_appended(entry: _CacheEntry, fh, start: int) -> None:
    """Consume complete lines from ``start``; remember a trailing fragment."""
    from claude_mcp_servers.rl_client.memory_bounds import approx_heap_bytes

    fh.seek(start)
    offset = start
    tail = b""
    for line in fh:
        if not line.endswith(b"\n"):
            tail = line
            break
        offset += len(line)
        msg = _parse_line(line)
        if msg is _NO_MESSAGE:
            continue
        slim = slim_message(msg)
        entry.messages.append(slim)
        entry.est_bytes += approx_heap_bytes(slim) + 8
    entry.offset = offset
    if tail:
        msg = _parse_line(tail)
        entry.tail_msg = _NO_MESSAGE if msg is _NO_MESSAGE else slim_message(msg)
    else:
        entry.tail_msg = _NO_MESSAGE


def _evict_locked(keep_key: str) -> None:
    """Drop least-recently-used entries over the count or byte cap.

    ``keep_key`` (the entry just served) is never evicted: dropping the
    transcript a monitor is polling would make the very next poll re-parse the
    whole file — the same memory transiently, plus the CPU, on every poll."""
    from claude_mcp_servers.rl_client.memory_bounds import transcript_cache_max_bytes

    cap = transcript_cache_max_bytes()
    total = sum(e.est_bytes for e in _MESSAGE_CACHE.values())
    for key in list(_MESSAGE_CACHE):
        if len(_MESSAGE_CACHE) <= _MESSAGE_CACHE_MAX and total <= cap:
            break
        if key == keep_key:
            continue
        total -= _MESSAGE_CACHE.pop(key).est_bytes


def load_messages_cached(transcript_path: "str | Path") -> list[dict]:
    """Slim transcript messages through the process-global incremental cache.

    ONE shared read-bounding home (Concern B, W6-MEM). Returns
    ``[slim_message(m) for m in load_messages(path)]`` — the same messages, in
    the same order, with the same block positions, carrying every field the
    answer-window consumers read — while parsing each appended byte once. All
    callers (MCP monitor, Stop-hook drain) route through this. Soft-fail: an
    unstattable path falls back to a plain uncached load; a read error drops
    the entry (the next call starts over) and returns what was parsed.

    Concurrency (W6-MEM R3): callers on the same path are serialised by that
    path's lock, held across the read-and-parse, so concurrent callers on one
    transcript cause ONE parse of its bytes, not one each. Callers on different
    paths never wait on each other: the global ``_CACHE_LOCK`` covers only the
    dict operations around the parse.

    The result is ALWAYS a new list the caller owns (a shallow copy of the
    cached messages, plus the tentative tail when present). The cached list
    keeps growing in place on later appends from other threads; handing that
    object out let a consumer's ``len()``/iteration race a concurrent append
    and made the result's type of ownership depend on whether a partial final
    line happened to be present. The copy is one pointer per message, made only
    when the monitor's idle-poll short-circuit saw the file change, and is
    small next to the parse of the new bytes. The message dicts themselves are
    shared and must be treated as read-only (every consumer only reads them).
    """
    key = str(transcript_path)
    path_lock = _acquire_path_lock(key)
    try:
        with path_lock:
            # Stat under the path lock: a caller that waited while another
            # parsed compares against the CURRENT file, and then usually finds
            # the entry already current — the shared parse.
            try:
                st = _os.stat(transcript_path)
            except OSError:
                return [slim_message(m) for m in load_messages(transcript_path)]
            file_id = (st.st_dev, st.st_ino)
            with _CACHE_LOCK:
                # Out of the dict while it is being extended, so eviction by a
                # caller on another path can never drop it mid-parse.
                entry = _MESSAGE_CACHE.pop(key, None)
            try:
                if entry is not None and entry.size == st.st_size \
                        and entry.mtime == st.st_mtime and entry.file_id == file_id:
                    pass  # unchanged since the last read — nothing to parse
                else:
                    with open(transcript_path, "rb") as fh:
                        reuse = (
                            entry is not None
                            and entry.file_id == file_id
                            and st.st_size >= entry.offset
                        )
                        if reuse and entry is not None and entry.offset > 0:
                            fh.seek(entry.offset - 1)
                            reuse = fh.read(1) == b"\n"
                        if not reuse or entry is None:
                            entry = _CacheEntry(file_id)
                        _read_appended(entry, fh, entry.offset)
                    entry.size = st.st_size
                    entry.mtime = st.st_mtime
            except OSError:
                return list(entry.messages) if entry is not None else []
            with _CACHE_LOCK:
                _MESSAGE_CACHE[key] = entry
                _evict_locked(key)
            if entry.tail_msg is _NO_MESSAGE:
                return list(entry.messages)
            return entry.messages + [entry.tail_msg]
    finally:
        _release_path_lock(key)


# ---- RL-DRAIN (v0.2.107, A-024): the persisted transcript skeleton ---------
#
# The Stop-hook drain is a one-shot process, so ``load_messages_cached``'s
# cache starts empty in it: every drain re-parsed the chat's WHOLE transcript
# at every turn end (measured: 482 MB RSS and 13 CPU-seconds on a 980 MB
# transcript). The drain reads a SKELETON instead — every message's position,
# and for an assistant message only what the drain's decisions read: its
# ``timestamp``, its line's byte offset, each block's ``type`` and the number
# of characters it adds to an answer window (``_answer_part``), the name of a
# tool_use, the input of a KG search, and the transcript's CLI ``kg-search``
# queries. No text is kept. The skeleton is persisted per transcript
# (``<state dir>/<transcript_key>.idx.json``) with the byte offset of the last
# complete line it consumed, so a drain parses only the bytes appended since
# then. A truncated or replaced transcript (size below that offset, a new
# ``(st_dev, st_ino)``, or the byte before the offset no longer a newline) is
# indexed again from byte 0. A partial final line is parsed tentatively, as
# ``load_messages_cached`` does, and never persisted.
#
# What the drain computes is unchanged: the matchers and ``find_kg_positions``
# read a skeleton exactly as they read the slim messages (same positions, same
# fields); ``answer_window_chars`` gives the window's length by summing the
# recorded block lengths, so a window below the gate is decided without
# reading it; and ``extract_answer_window`` on a skeleton reads the window's
# own lines — from its first message to the one where the cap is reached —
# and extracts from those exactly as from the full list.

_SKEL_LEN = "_n"
_SKEL_OFF = "_off"
_SKELETON_VERSION = 1
#: File-name suffix of a persisted skeleton in the drain's state dir.
SKELETON_INDEX_SUFFIX = ".idx.json"
# Every non-assistant message of a skeleton: one shared, read-only object (the
# consumers only ever test ``type == "assistant"`` on those).
_OTHER_MESSAGE: dict = {"type": ""}


class TranscriptChanged(Exception):
    """The transcript was replaced or truncated after its skeleton was read,
    so the skeleton's byte offsets no longer address its lines."""


def transcript_key(transcript_path: "str | Path") -> str:
    """Stable file-name key of one transcript (its normalised path, hashed)."""
    import hashlib  # noqa: PLC0415

    norm = _os.path.normpath(str(transcript_path))
    return hashlib.sha1(norm.encode("utf-8", "surrogatepass")).hexdigest()[:24]


class TranscriptSkeleton(list):
    """A transcript's messages as the drain reads them (see the section
    comment): a ``list`` of the same length, with the same positions, as
    ``load_messages_cached`` would return, carrying no text."""

    def __init__(self, items: list, *, path: str, file_id: "tuple[int, int]",
                 end: int, cli_queries: "frozenset[str]") -> None:
        super().__init__(items)
        self.path = path
        self.file_id = file_id
        self.end = end  # bytes covered (consumed offset + the tentative tail)
        self.cli_queries = cli_queries

    def window_source(self, start_msg_idx: int, start_blk_idx: int,
                      threshold_chars: int) -> "tuple[list, int, int]":
        """``(messages, start_msg_idx, start_blk_idx)`` to extract a window
        from: the slim messages of the window's own lines, from its first
        assistant message to the one where ``threshold_chars`` is reached
        (or the end). Raises :class:`TranscriptChanged` when the file no
        longer matches the skeleton."""
        k = start_msg_idx
        while k < len(self) and self[k].get("type", "") != "assistant":
            k += 1
        if k >= len(self):
            return [], 0, -1
        blk = start_blk_idx if k == start_msg_idx else -1
        last = len(self) - 1
        total = 0
        for msg_idx, block in _window_blocks(self, k, blk):
            total += block.get(_SKEL_LEN, 0)
            if total >= threshold_chars:
                last = msg_idx
                break
        return self._read_messages(self[k][_SKEL_OFF], last - k + 1), 0, blk

    def _read_messages(self, offset: int, want: int) -> list:
        out: list = []
        try:
            with open(self.path, "rb") as fh:
                st = _os.fstat(fh.fileno())
                if (st.st_dev, st.st_ino) != self.file_id or st.st_size < self.end:
                    raise TranscriptChanged(self.path)
                fh.seek(offset)
                for line in fh:
                    msg = _parse_line(line)
                    if msg is _NO_MESSAGE:
                        continue
                    out.append(slim_message(msg))
                    if len(out) >= want:
                        break
        except OSError as exc:
            raise TranscriptChanged(self.path) from exc
        if not out or not isinstance(out[0], dict) or out[0].get("type") != "assistant":
            raise TranscriptChanged(self.path)
        return out


def _skeleton_record(msg: _Any, msg_idx: int, line_off: int) -> "list | None":
    """The persisted record of one ASSISTANT message, else ``None``:
    ``[msg_idx, line_off, timestamp, blocks]``; a block is ``None`` (not a
    dict) or ``[type, chars]`` (+ ``name`` for a tool_use, + ``input`` for a
    KG search)."""
    if not isinstance(msg, dict) or msg.get("type") != "assistant":
        return None
    inner = msg.get("message")
    content = inner.get("content", []) if isinstance(inner, dict) else []
    blocks: list = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                blocks.append(None)
                continue
            part = _answer_part(block)
            rec: list = [block.get("type"), len(part) if isinstance(part, str) else 0]
            if block.get("type") == "tool_use":
                name = block.get("name")
                rec.append(name)
                if name in KG_SEARCH_TOOLS and "input" in block:
                    rec.append(block["input"])
            blocks.append(rec)
    return [msg_idx, line_off, msg.get("timestamp"), blocks]


def _skeleton_message(rec: list) -> dict:
    blocks: list = []
    for b in rec[3]:
        if b is None:
            blocks.append(None)
            continue
        blk = {"type": b[0], _SKEL_LEN: b[1]}
        if len(b) > 2:
            blk["name"] = b[2]
        if len(b) > 3:
            blk["input"] = b[3]
        blocks.append(blk)
    return {"type": "assistant", "timestamp": rec[2], _SKEL_OFF: rec[1],
            "message": {"content": blocks}}


def _read_skeleton_index(idx_file: Path, path: str,
                         file_id: "tuple[int, int]") -> "dict | None":
    """The persisted state of ``path``, or ``None`` when there is none, it is
    unreadable, or it describes another file."""
    try:
        with open(idx_file, "r", encoding="utf-8") as fh:
            header = _json.loads(fh.readline())
            if (not isinstance(header, dict)
                    or header.get("v") != _SKELETON_VERSION
                    or header.get("path") != path
                    or [header.get("dev"), header.get("ino")] != list(file_id)):
                return None
            body = _json.loads(fh.readline())
    except (OSError, ValueError):
        return None
    if (not isinstance(body, dict) or not isinstance(body.get("offset"), int)
            or not isinstance(body.get("n"), int)
            or not isinstance(body.get("asst"), list)
            or not isinstance(body.get("cli"), list)):
        return None
    return body


def skeleton_index_transcript(idx_file: "str | Path") -> "str | None":
    """The transcript a persisted skeleton describes (its header line only),
    or ``None`` when the file is not a readable skeleton."""
    try:
        with open(idx_file, "r", encoding="utf-8") as fh:
            header = _json.loads(fh.readline())
    except (OSError, ValueError):
        return None
    path = header.get("path") if isinstance(header, dict) else None
    return path if isinstance(path, str) and path else None


def _write_skeleton_index(idx_file: Path, path: str, file_id: "tuple[int, int]",
                          state: dict) -> None:
    """Persist ``state`` (best effort: a failed write only means the next
    drain parses those bytes again)."""
    header = {"v": _SKELETON_VERSION, "path": path,
              "dev": file_id[0], "ino": file_id[1]}
    body = _json.dumps(header) + "\n" + _json.dumps(state, separators=(",", ":")) + "\n"
    try:
        from vco_lib.atomic import atomic_write_text  # noqa: PLC0415

        idx_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(idx_file, body, fsync=False)
    except OSError:
        pass


def load_transcript_skeleton(transcript_path: "str | Path",
                             state_dir: "str | Path | None" = None) -> list:
    """The transcript's :class:`TranscriptSkeleton`, parsing only the bytes
    appended since the offset persisted in ``state_dir`` (no ``state_dir``:
    parsed from byte 0, nothing persisted). ``[]`` when the transcript
    cannot be read — the same answer ``load_messages_cached`` gives."""
    path = str(transcript_path)
    try:
        st = _os.stat(path)
    except OSError:
        return []
    file_id = (st.st_dev, st.st_ino)
    idx_file = (Path(state_dir) / f"{transcript_key(path)}{SKELETON_INDEX_SUFFIX}"
                if state_dir else None)
    state = _read_skeleton_index(idx_file, path, file_id) if idx_file else None
    fresh = {"offset": 0, "n": 0, "asst": [], "cli": []}
    if state is None or state["offset"] > st.st_size:
        state = fresh
    tail_msg: object = _NO_MESSAGE
    tail_len = 0
    try:
        with open(path, "rb") as fh:
            if state["offset"] > 0:
                fh.seek(state["offset"] - 1)
                if fh.read(1) != b"\n":
                    state = fresh  # rewritten in place: index it again
            start_offset = state["offset"]
            fh.seek(start_offset)
            pos = start_offset
            cli = set(state["cli"])
            for line in fh:
                if not line.endswith(b"\n"):
                    tail_msg = _parse_line(line)
                    tail_len = len(line)
                    break
                line_off = pos
                pos += len(line)
                msg = _parse_line(line)
                if msg is _NO_MESSAGE:
                    continue
                rec = _skeleton_record(msg, state["n"], line_off)
                state["n"] += 1
                if rec is not None:
                    state["asst"].append(rec)
                    cli.update(_message_cli_queries(msg))
    except OSError:
        return []
    state["offset"] = pos
    state["cli"] = sorted(cli)
    if idx_file is not None and (pos != start_offset or start_offset == 0):
        _write_skeleton_index(idx_file, path, file_id, state)
    items: list = [_OTHER_MESSAGE] * state["n"]
    for rec in state["asst"]:
        items[rec[0]] = _skeleton_message(rec)
    if tail_msg is not _NO_MESSAGE:
        rec = _skeleton_record(tail_msg, state["n"], pos)
        items.append(_skeleton_message(rec) if rec is not None else _OTHER_MESSAGE)
        cli.update(_message_cli_queries(tail_msg))
    return TranscriptSkeleton(items, path=path, file_id=file_id,
                              end=pos + tail_len, cli_queries=frozenset(cli))


def find_kg_positions(messages: list[dict]) -> list[tuple[int, int]]:
    """Return (msg_idx, blk_idx) for every KG-search tool_use block."""
    positions: list[tuple[int, int]] = []
    for msg_idx, msg in enumerate(messages):
        if msg.get("type") != "assistant":
            continue
        content = msg.get("message", {}).get("content", [])
        for blk_idx, block in enumerate(content):
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") in KG_SEARCH_TOOLS
            ):
                positions.append((msg_idx, blk_idx))
    return positions


# v0.2.105: the shell tools a chat runs the ``kg-search`` CLI through, and the
# names that CLI is invoked by (the bash / PowerShell wrappers and the script
# itself). A CLI retrieval is staged without a session id (the Bash
# subprocess is not told which chat or subagent runs it), so its chat is the
# one whose transcript holds that command with that exact query.
CLI_SHELL_TOOLS: frozenset[str] = frozenset({"Bash", "PowerShell"})
CLI_KG_SEARCH_COMMANDS: frozenset[str] = frozenset({
    "kg-search", "kg-search.ps1", "search_knowledge.py",
})
# The CLI's options that take a value (``search_knowledge.py`` argparse);
# every other ``-`` token is a flag. MUST MATCH templates/scripts/
# search_knowledge.py's parser — locked by
# ``tests/test_v02105_rl_drain_header_reads.py::
# TestCliOptionTableIsLockedToTheParser``, which derives this set from that
# script's ``add_argument`` rows.
_CLI_VALUE_OPTIONS: frozenset[str] = frozenset({
    "--limit", "--type", "--tags", "--detail", "--days",
    "--project", "-p", "--collection", "-c",
})
#: What ends one simple command in the shell that ran it. A NEWLINE is one of
#: them (v0.2.105 fix round): the Bash tool's own multi-line shape
#: (``cd <project>`` newline ``.claude/scripts/kg-search search "…"``) puts the
#: call on line 2, and PowerShell separates statements at a newline too. The
#: lexer lists it in ``punctuation_chars`` and takes it OUT of ``whitespace``
#: for exactly this to work (see :func:`cli_kg_search_queries`); inside quotes
#: it stays part of the word. ``\r`` is deliberately NOT an operator: shlex
#: tests ``whitespace`` first, so a member there is dead — and as whitespace
#: it eats the CR of a CRLF just before the LF separator, which is the shape
#: transcripts actually carry. A bare CR (old-Mac line ending) separates
#: nothing; shlex treats it as a space, and no modern shell reads it as a
#: statement separator either.
_SHELL_OPERATOR_CHARS = frozenset("();<>|&\n")
_CLI_PUNCTUATION_CHARS = "();<>|&\n"
_CLI_WHITESPACE = " \t\r"
# Words that run the script named next (``python3 search_knowledge.py``,
# ``bash kg-search``, PowerShell's ``& script.ps1`` / ``. script.ps1``).
_CLI_LAUNCHERS: frozenset[str] = frozenset({
    "bash", "sh", "pwsh", "pwsh.exe", "powershell", "powershell.exe", ".", "uv", "run",
})
_ENV_ASSIGNMENT = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def cli_kg_search_queries(command: str, *, powershell: bool = False) -> list[str]:
    """The queries of every ``kg-search search <query>`` call in one shell
    command line, as the CLI's parser would read them (positional
    ``search``, then the query; options and their values skipped; a shell
    operator — ``;`` ``&&`` ``|`` or a NEWLINE — ends a call). Unparseable
    quoting yields no query.
    ``powershell``: a PowerShell command line, whose backslash is a literal
    path separator (its escape character is the backtick), not an escape."""
    if not isinstance(command, str) or not command:
        return []
    if powershell:
        command = command.replace("\\", "/")
    else:
        # A backslash-newline is a LINE CONTINUATION in sh, not a separator:
        # drop it before the newline is read as one (``kg-search search \\
        # "q"`` wrapped over two lines is one call). PowerShell's continuation
        # character is the backtick, and its backslash was handled above.
        command = command.replace("\\\r\n", "").replace("\\\n", "")
    try:
        # A newline must end a command, and shlex tests ``whitespace`` before
        # ``punctuation_chars``: listing it in punctuation ONLY works with it
        # removed from whitespace. Quoted text is never split either way.
        lex = _shlex.shlex(command, posix=True,
                           punctuation_chars=_CLI_PUNCTUATION_CHARS)
        lex.whitespace_split = True
        lex.whitespace = _CLI_WHITESPACE
        tokens = list(lex)
    except ValueError:
        return []
    out: list[str] = []
    i = 0
    at_command = True  # the next word is a simple command's command word
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if tok and set(tok) <= _SHELL_OPERATOR_CHARS:
            at_command = True
            continue
        if not at_command:
            continue
        base = tok.replace("\\", "/").rsplit("/", 1)[-1]
        if _ENV_ASSIGNMENT.match(tok) or base.startswith("python") or base in _CLI_LAUNCHERS:
            continue  # ``VAR=x``, an interpreter: the command word follows
        at_command = False
        if base not in CLI_KG_SEARCH_COMMANDS:
            continue
        positionals: list[str] = []
        while i < len(tokens):
            tok = tokens[i]
            if tok and set(tok) <= _SHELL_OPERATOR_CHARS:
                break
            i += 1
            if tok.startswith("-") and len(tok) > 1:
                if tok in _CLI_VALUE_OPTIONS:
                    i += 1  # its value
                continue
            positionals.append(tok)
        if len(positionals) >= 2 and positionals[0] == "search":
            out.append(positionals[1])
    return out


def find_cli_kg_queries(messages: list[dict]) -> frozenset[str]:
    """The first 120 characters (the staged snippet length) of every query
    the transcript's assistant ran through the ``kg-search`` CLI in a
    Bash / PowerShell tool call."""
    if isinstance(messages, TranscriptSkeleton):
        return messages.cli_queries  # computed per message when it was indexed
    found: set[str] = set()
    for msg in messages:
        found.update(_message_cli_queries(msg))
    return frozenset(found)


def _message_cli_queries(msg: _Any) -> "list[str]":
    """The CLI ``kg-search`` query snippets of ONE transcript message — the
    per-message rule :func:`find_cli_kg_queries` and the persisted skeleton
    (:func:`load_transcript_skeleton`) share."""
    found: list[str] = []
    if not isinstance(msg, dict) or msg.get("type") != "assistant":
        return found
    content = msg.get("message", {}).get("content", [])
    if not isinstance(content, list):
        return found
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and block.get("name") in CLI_SHELL_TOOLS
        ):
            inp = block.get("input")
            cmd = inp.get("command", "") if isinstance(inp, dict) else ""
            for q in cli_kg_search_queries(
                    cmd, powershell=block.get("name") == "PowerShell"):
                if q:
                    found.append(q[:120])
    return found


def _chars_per_token_text() -> int:
    """The chars-per-token ratio, read from its ONE home (register #50).

    Imported lazily, at the use site, so this module's own import stays as
    pure as its docstring claims — the same shape
    ``vco_lib.embedding_service._chars_per_token_text`` and
    ``vco_lib.query_enrichment._approx_chars_per_token`` already use for this
    exact constant. No local fallback literal: a second copy is the thing
    being removed, and every context that can import ``answer_window`` can
    import its sibling ``weaviate_mcp.chunking`` (the drain reaches both
    through ``claude_mcp_servers``).
    """
    from claude_mcp_servers.weaviate_mcp.chunking import CHARS_PER_TOKEN_TEXT
    return CHARS_PER_TOKEN_TEXT


def token_estimate(text: str) -> int:
    """Char→token estimate. Cheap: arithmetic, no tokenizer, no embedding call.

    Same unit as the chunker's ``TokenCounter`` (D16, v0.2.92: both are
    ``len(text) // CHARS_PER_TOKEN_TEXT``), so a drain-side estimate and an
    index-side count are always on the same scale. The RATIO comes from
    ``chunking``, which is a plain module-constant read.
    """
    return len(text) // _chars_per_token_text()


def extract_answer_window(
    messages: list[dict],
    start_msg_idx: int,
    start_blk_idx: int,
    *,
    threshold_tokens: int = DEFAULT_ANSWER_THRESHOLD_TOKENS,
    tool_content_limit: int = TOOL_CONTENT_LIMIT,
) -> tuple[str, bool]:
    """Extract Claude's answer after the KG search at (start_msg_idx, start_blk_idx).

    Accumulates, from the search position to end-of-transcript:
      * all ``text`` blocks,
      * all ``thinking`` blocks (useful RL scratch signal),
      * for EVERY ``tool_use`` block: ``"<name>: <json(input)>"`` (tool
        OUTPUTS / ``toolUseResult`` are excluded — they live on user-type
        messages which are skipped).

    Human turns are NOT a stop condition — subsequent assistant blocks count as
    the SAME accumulation (the V52-N behaviour the F-QUEUE accumulate-don't-drop
    ruling depends on: the durable pending file keeps growing across turns).

    Stop conditions (whichever first):
      * token-equivalent accumulation ≥ ``threshold_tokens`` → (truncated, True)
      * end of transcript → (window, False)  ← caller leaves the pending file
        for the next Stop so a longer accumulation can still cite.

    Returns (text, complete).
    """
    threshold_chars = threshold_tokens * _chars_per_token_text()
    if isinstance(messages, TranscriptSkeleton):
        # RL-DRAIN: a skeleton holds no text — read the window's own lines
        # (and no further than the line where the cap is reached).
        messages, start_msg_idx, start_blk_idx = messages.window_source(
            start_msg_idx, start_blk_idx, threshold_chars)
    parts: list[str] = []
    total_chars = 0
    for _msg_idx, block in _window_blocks(messages, start_msg_idx, start_blk_idx):
        part = _answer_part(block, tool_content_limit)
        if part:
            parts.append(part)
            total_chars += len(part)
        if total_chars >= threshold_chars:
            return "".join(parts)[:threshold_chars], True

    return "".join(parts), False


def window_token_estimate(skeleton: "TranscriptSkeleton", start_msg_idx: int,
                          start_blk_idx: int) -> int:
    """``token_estimate(extract_answer_window(skeleton, ...)[0])`` without
    reading the window: :func:`answer_window_chars` in the same unit."""
    return answer_window_chars(skeleton, start_msg_idx, start_blk_idx) // _chars_per_token_text()


def _window_blocks(messages: list, start_msg_idx: int, start_blk_idx: int):
    """Every answer-window block after the search at
    ``(start_msg_idx, start_blk_idx)``, as ``(msg_idx, block)``: the dict
    blocks of assistant messages,
    skipping the start message's blocks up to and including the search
    itself. The one walk :func:`extract_answer_window` and
    :func:`answer_window_chars` share."""
    for msg_idx in range(start_msg_idx, len(messages)):
        msg = messages[msg_idx]
        if msg.get("type", "") != "assistant":
            continue
        content = msg.get("message", {}).get("content", [])
        for blk_idx, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            # Skip blocks up to and including the search tool_use itself.
            if msg_idx == start_msg_idx and blk_idx <= start_blk_idx:
                continue
            yield msg_idx, block


def _answer_part(block: dict, tool_content_limit: int = TOOL_CONTENT_LIMIT) -> _Any:
    """What ONE block adds to the answer window (D5.1: text, thinking, and a
    tool_use's name + serialized input, capped); ``""`` for anything else."""
    btype = block.get("type", "")
    if btype == "text":
        return block.get("text", "")
    if btype == "thinking":
        return block.get("thinking", "")
    if btype == "tool_use":
        tool_name = block.get("name", "")
        tool_input = block.get("input", {})
        try:
            input_serialized = _json.dumps(tool_input, default=str)
        except Exception:
            input_serialized = str(tool_input)
        return f"{tool_name}: {input_serialized}"[:tool_content_limit]
    return ""


def answer_window_chars(
    skeleton: "TranscriptSkeleton",
    start_msg_idx: int,
    start_blk_idx: int,
    *,
    threshold_tokens: int = DEFAULT_ANSWER_THRESHOLD_TOKENS,
) -> int:
    """``len(extract_answer_window(...)[0])`` for a skeleton, by subtraction:
    the per-block lengths recorded when the transcript was indexed, summed
    over the same walk, capped where the extraction would cut. Reads no
    transcript bytes (RL-DRAIN, A-024)."""
    threshold_chars = threshold_tokens * _chars_per_token_text()
    total = 0
    for _msg_idx, block in _window_blocks(skeleton, start_msg_idx, start_blk_idx):
        total += block.get(_SKEL_LEN, 0)
        if total >= threshold_chars:
            return threshold_chars
    return total


def match_position_for_query(
    messages: list[dict],
    kg_positions: list[tuple[int, int]],
    query_snippet: str,
    pos_idx: "int | None" = None,
) -> "tuple[int, int] | None":
    """Map a staged (query, seq) to its KG-call position in the transcript.

    Ported verbatim from the in-MCP monitor's matcher so the drain and the
    monitor agree byte-for-byte on which answer window belongs to which
    retrieval. Primary key = query fingerprint; ``pos_idx`` (0-based seq) is the
    tiebreak when the same query appears multiple times (parallel chats /
    repeated searches). Falls back to the last query match, then to the seq
    index when no query snippet is available.
    """
    if query_snippet:
        query_matches: list[tuple[int, int, int]] = []
        for i, (mi, bi) in enumerate(kg_positions):
            try:
                blk = messages[mi].get("message", {}).get("content", [])[bi]
                blk_query = (
                    blk.get("input", {}).get("query", "")
                    if isinstance(blk, dict) else ""
                )
            except (IndexError, AttributeError, TypeError):
                continue
            if query_snippet in blk_query or blk_query in query_snippet:
                query_matches.append((i, mi, bi))
        if query_matches:
            if pos_idx is not None:
                exact = [(i, mi, bi) for (i, mi, bi) in query_matches if i == pos_idx]
                if exact:
                    return (exact[0][1], exact[0][2])
            return (query_matches[-1][1], query_matches[-1][2])
        return None
    if pos_idx is not None and pos_idx < len(kg_positions):
        return kg_positions[pos_idx]
    return None


def _message_ts_ms(msg: dict) -> "int | None":
    """Epoch-ms of a transcript message's top-level ISO-8601 ``timestamp``.

    Claude Code stamps every transcript line with e.g. ``2026-07-11T06:10:02.138Z``.
    Returns the value in epoch milliseconds, or None when the field is absent /
    unparseable (soft-fail — the caller treats None as "no timestamp signal")."""
    ts = msg.get("timestamp")
    if not isinstance(ts, str) or not ts:
        return None
    try:
        # ``fromisoformat`` handles the trailing ``Z`` only from Py3.11; normalise
        # it to ``+00:00`` so older interpreters parse the same string.
        norm = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        dt = _datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def match_position_by_timestamp(
    messages: list[dict],
    ts_ms: "int | float | None",
) -> "tuple[int, int] | None":
    """Anchor an answer window by TIME rather than by transcript query-match.

    The hook-cohort fallback (v0.2.77 9-bis): a hook-staged retrieval carries a
    hook-derived query that never appears as a KG ``tool_use`` in the transcript,
    so ``match_position_for_query`` can never locate it and its citation label
    is lost. When that match fails, anchor instead on the FIRST assistant message
    whose transcript ``timestamp`` is at/after the retrieval's ``ts_ms`` — that is
    the start of the answer the retrieval fed into. Returns ``(msg_idx, -1)`` so
    ``extract_answer_window`` accumulates from block 0 of that message onward (its
    skip predicate is ``blk_idx <= start_blk_idx``; ``-1`` skips nothing). The
    existing 25k gate + terminal floor in the drain then apply UNCHANGED — this
    only changes WHERE the window starts, never whether/when it is emitted.

    Returns None when ``ts_ms`` is missing or no assistant message is stamped
    at/after it (e.g. the answer isn't flushed yet — the drain leaves the file to
    retry, exactly as an unmatched query does today).
    """
    if not isinstance(ts_ms, (int, float)) or ts_ms <= 0:
        return None
    for msg_idx, msg in enumerate(messages):
        if msg.get("type") != "assistant":
            continue
        msg_ts = _message_ts_ms(msg)
        if msg_ts is not None and msg_ts >= ts_ms:
            return (msg_idx, -1)
    return None
