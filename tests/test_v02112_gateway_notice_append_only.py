# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.112 — the account-fallback notice is append-only history.

Claude models with preserved thinking (hard on Opus 5.6 / Sonnet 5.6 /
Fable 5.2) refuse a request whose earlier turns differ from what the model
saw when it wrote a thinking block (HTTP 400 "bound to a different
conversation"). The gateway appends a fallback notice the client never
stores, so before this change the NEXT request of that conversation lacked
it. Now the ledger records the exact text, the message it was appended to and
the answer the model gave, re-appends the identical block there on every later
request whose history contains that answer (also after the fallback ended, in
a fork, and across a gateway restart), and never adds it to a history that
never carried it.

Stub upstreams only; the ledger file lives under the test's own state dir.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp import web

from model_router.account_notices import (
    NoticeLedger,
    NoticeRecord,
    answer_tokens,
    append_notice,
    carry_notices,
    find_notices,
    history_digest,
    message_digest,
)
from tests.test_v02105_gateway_accounts import (
    WORK_TOKEN,
    AccountsTestBase,
    conversation,
    write_login,
)

NOTICE_MARK = "VCO model gateway notice"


def notices_at(body: dict) -> dict[int, list[str]]:
    """``{message index: [notice texts]}`` over the whole history."""
    found: dict[int, list[str]] = {}
    for i, msg in enumerate(body["messages"]):
        content = msg.get("content")
        blocks = content if isinstance(content, list) else [{"text": content}]
        texts = [b.get("text", "") for b in blocks
                 if isinstance(b, dict) and NOTICE_MARK in str(b.get("text", ""))]
        if texts:
            found[i] = texts
    return found


class AppendOnlyNoticeTests(AccountsTestBase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.write_registry()
        (self.work_dir / ".credentials.json").unlink()

    @property
    def ledger_file(self):
        return self.gateway.config.notice_ledger_file

    async def test_later_turns_carry_the_identical_notice_at_the_same_index(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        told = self.last_body()
        self.assertEqual(list(notices_at(told)), [2])
        await self.send(conversation("first", "second", "third"), account="work")
        later = self.last_body()
        self.assertEqual(list(notices_at(later)), [2], "kept, and only there")
        # The prefix the model saw is reproduced byte for byte.
        self.assertEqual(json.dumps(later["messages"][:3]), json.dumps(told["messages"]))
        await self.send(conversation("first", "second", "third", "fourth"), account="work")
        self.assertEqual(json.dumps(self.last_body()["messages"][:3]),
                         json.dumps(told["messages"]))

    async def test_kept_after_the_fallback_ended(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        told = self.last_body()
        write_login(self.work_dir, WORK_TOKEN)   # the account recovered
        await self.send(conversation("first", "second", "third"), account="work")
        later = self.last_body()
        self.assertEqual(self.last_bearer(), f"Bearer {WORK_TOKEN}")
        self.assertEqual(json.dumps(later["messages"][:3]), json.dumps(told["messages"]))

    async def test_moved_cache_breakpoints_do_not_lose_the_conversation(self) -> None:
        """Claude Code moves ``cache_control`` from turn to turn; neither the
        conversation key nor the message match may depend on it."""
        first = conversation("first")
        first["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
        await self.send(first, account="work")
        self.assertEqual(list(notices_at(self.last_body())), [0])
        later = conversation("first", "second")   # breakpoint moved off message 0
        later["messages"][1]["content"][0]["cache_control"] = {"type": "ephemeral"}
        await self.send(later, account="work")
        self.assertEqual(list(notices_at(self.last_body())), [0])

    async def test_survives_a_gateway_restart(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        told = self.last_body()
        self.assertTrue(self.ledger_file.exists())
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(os.stat(self.ledger_file).st_mode), 0o600)
        # A new process: the in-memory ledger is gone, the file is not.
        self.gateway.accounts.notices = NoticeLedger(path=self.ledger_file)
        write_login(self.work_dir, WORK_TOKEN)
        await self.send(conversation("first", "second", "third"), account="work")
        self.assertEqual(json.dumps(self.last_body()["messages"][:3]),
                         json.dumps(told["messages"]))

    async def test_a_restart_during_the_fallback_does_not_tell_again(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        self.gateway.accounts.notices = NoticeLedger(path=self.ledger_file)
        await self.send(conversation("first", "second", "third"), account="work")
        self.assertEqual(list(notices_at(self.last_body())), [2])

    async def test_another_conversation_does_not_get_it(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        write_login(self.work_dir, WORK_TOKEN)
        await self.send(conversation("other", "second", "third"), account="work")
        self.assertEqual(notices_at(self.last_body()), {})

    async def test_a_shorter_or_forked_history_does_not_get_it(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        write_login(self.work_dir, WORK_TOKEN)
        # Compacted / rewound below the index: nothing to append to.
        await self.send(conversation("first"), account="work")
        self.assertEqual(notices_at(self.last_body()), {})
        # Forked: same first message, a different turn at that index.
        await self.send(conversation("first", "something else", "third"), account="work")
        self.assertEqual(notices_at(self.last_body()), {})

    async def test_a_refused_turn_leaves_no_record(self) -> None:
        self.anthropic_up.messages_status = 400
        self.anthropic_up.messages_body = {"type": "error", "error": {
            "type": "invalid_request_error", "message": "nope"}}
        await self.send(conversation("first", "second"), account="work")
        self.assertFalse(self.ledger_file.exists())
        self.assertEqual(self.gateway.accounts.notices.records(), [])
        self.anthropic_up.messages_status = 200
        self.anthropic_up.messages_body = {"id": "m", "type": "message", "model": "stub",
                                           "content": [], "usage": {"input_tokens": 1,
                                                                    "output_tokens": 1}}
        write_login(self.work_dir, WORK_TOKEN)
        await self.send(conversation("first", "second", "third"), account="work")
        self.assertEqual(notices_at(self.last_body()), {}, "never seen by the model")

    async def test_a_corrupt_ledger_file_never_fails_a_request(self) -> None:
        self.ledger_file.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_file.write_text("{not json", encoding="utf-8")
        with self.assertLogs("model_router", level="ERROR") as logs:
            self.gateway.accounts.notices = NoticeLedger(path=self.ledger_file)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("bound to a different conversation", logs.output[0])
        self.assertIn("/compact", logs.output[0])
        status = await self.send(conversation("first", "second"), account="work")
        self.assertEqual(status, 200)
        self.assertEqual(list(notices_at(self.last_body())), [2], "told as today")
        doc = json.loads(self.ledger_file.read_text())
        self.assertEqual(len(doc["records"]), 1, "rewritten whole")

    async def test_count_tokens_is_left_alone(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        before = len(self.anthropic_up.message_requests)
        await self.send(conversation("first", "second", "third"), account="work",
                        path="/v1/messages/count_tokens")
        self.assertEqual(len(self.anthropic_up.message_requests), before + 1)
        self.assertTrue(self.last_upstream()["path"].endswith("/count_tokens"))
        self.assertEqual(notices_at(self.last_body()), {})


def thinking_answer(tag: str) -> list[dict]:
    """An answer as a preserved-thinking model gives it: unique signature and
    tool id, and a text two answers can share."""
    return [
        {"type": "thinking", "thinking": "", "signature": f"sig-{tag}"},
        {"type": "text", "text": "Reading."},
        {"type": "tool_use", "id": f"toolu_{tag}", "name": "Read", "input": {}},
    ]


def result_turn(tag: str) -> dict:
    return {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": f"toolu_{tag}", "content": "data"}]}


def sse(content: list[dict]) -> list[bytes]:
    """``content`` as Anthropic streams it, one event per write; the thinking
    signature arrives in two deltas."""
    events: list[dict] = [{"type": "message_start", "message": {
        "id": "m", "type": "message", "model": "stub", "content": [],
        "usage": {"input_tokens": 1, "output_tokens": 1}}}]
    for i, block in enumerate(content):
        deltas: list[dict] = []
        start = dict(block)
        if block["type"] == "thinking":
            start["signature"] = ""
            sig = block["signature"]
            deltas = [{"type": "signature_delta", "signature": s} for s in (sig[:3], sig[3:])]
        elif block["type"] == "text":
            start["text"] = ""
            deltas = [{"type": "text_delta", "text": block["text"]}]
        events.append({"type": "content_block_start", "index": i, "content_block": start})
        events += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        events.append({"type": "content_block_stop", "index": i})
    events.append({"type": "message_stop"})
    return [f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events]


class ToldTurnIdentityTests(AccountsTestBase):
    """Which histories contain the told turn: decided by its answer."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.write_registry()
        (self.work_dir / ".credentials.json").unlink()

    async def ask(self, body: dict, answer: list[dict], *, session: str = "sess-1") -> dict:
        """Send ``body``, answered by ``answer``; returns what went upstream."""
        self.anthropic_up.stream_chunks = sse(answer)
        resp = await self.client.post(
            "/v1/messages", json={**body, "stream": True},
            headers=self.headers("work", session))
        await resp.read()
        self.assertEqual(resp.status, 200)
        return self.last_body()

    def grown(self, body: dict, answer: list[dict], turn: dict) -> dict:
        out = copy.deepcopy(body)
        out["messages"] += [{"role": "assistant", "content": answer}, turn]
        return out

    def recover(self) -> None:
        write_login(self.work_dir, WORK_TOKEN)

    async def test_a_fork_under_a_new_session_id_keeps_the_notice(self) -> None:
        brief = conversation("brief")
        told = await self.ask(brief, thinking_answer("a"))
        self.assertEqual(list(notices_at(told)), [0])
        self.recover()
        # Forked before this conversation sent anything further.
        fork = self.grown(brief, thinking_answer("a"), result_turn("a"))
        got = await self.ask(fork, thinking_answer("a2"), session="forked")
        self.assertEqual(json.dumps(got["messages"][:1]), json.dumps(told["messages"]))
        self.assertEqual(list(notices_at(got)), [0])

    async def test_a_twin_with_the_same_brief_does_not_get_it(self) -> None:
        brief = conversation("brief")
        await self.ask(brief, thinking_answer("a"))
        self.recover()
        # Same session, same first message; started after the fallback ended.
        self.assertEqual(notices_at(await self.ask(brief, thinking_answer("b"))), {})
        twin = self.grown(brief, thinking_answer("b"), result_turn("b"))
        self.assertEqual(notices_at(await self.ask(twin, thinking_answer("b2"))), {})
        # And the told one still does.
        own = self.grown(brief, thinking_answer("a"), result_turn("a"))
        self.assertEqual(list(notices_at(await self.ask(own, thinking_answer("a2")))), [0])

    async def test_an_older_twin_is_told_at_its_own_last_turn_only(self) -> None:
        brief = conversation("brief")
        older = self.grown(brief, thinking_answer("old"), result_turn("old"))
        await self.ask(brief, thinking_answer("a"))
        self.assertEqual(list(notices_at(await self.ask(older, thinking_answer("old2")))), [2])

    async def test_two_twins_told_in_the_same_episode_both_keep_it(self) -> None:
        brief = conversation("brief")
        for tag in ("a", "b"):
            self.assertEqual(list(notices_at(await self.ask(brief, thinking_answer(tag)))), [0])
        self.recover()
        for tag in ("a", "b"):
            later = self.grown(brief, thinking_answer(tag), result_turn(tag))
            self.assertEqual(
                list(notices_at(await self.ask(later, thinking_answer(tag + "2")))), [0])

    async def test_a_rewind_to_the_told_turn_starts_without_it(self) -> None:
        body = conversation("first", "second")
        await self.ask(body, thinking_answer("a"))
        self.recover()
        self.assertEqual(notices_at(await self.ask(body, thinking_answer("b"))), {}, "re-sent")
        again = self.grown(body, thinking_answer("b"), result_turn("b"))
        self.assertEqual(notices_at(await self.ask(again, thinking_answer("b2"))), {})
        edited = conversation("first", "second, edited")
        self.assertEqual(notices_at(await self.ask(edited, thinking_answer("c"))), {})

    async def test_kept_when_the_client_leaves_out_old_thinking(self) -> None:
        brief = conversation("brief")
        await self.ask(brief, thinking_answer("a"))
        self.recover()
        later = self.grown(brief, thinking_answer("a")[1:], result_turn("a"))
        self.assertEqual(list(notices_at(await self.ask(later, thinking_answer("a2")))), [0])

    async def test_kept_when_a_moved_breakpoint_changes_the_message_form(self) -> None:
        """``cache_control`` needs a block, so string content becomes a list
        for one turn and is a string again on the next."""
        brief = conversation("brief")
        told = await self.ask(brief, thinking_answer("a"))
        self.recover()
        later = self.grown(brief, thinking_answer("a"), result_turn("a"))
        later["messages"][0]["content"] = "brief"
        got = await self.ask(later, thinking_answer("a2"))
        self.assertEqual(json.dumps(got["messages"][:1]), json.dumps(told["messages"]))

    async def test_an_interrupted_answer_counts_by_the_blocks_received(self) -> None:
        brief = conversation("brief")
        self.anthropic_up.stream_chunks = sse(thinking_answer("a"))[:5]  # thinking only
        resp = await self.client.post("/v1/messages", json={**brief, "stream": True},
                                      headers=self.headers("work"))
        await resp.read()
        self.recover()
        self.gateway.accounts.notices = NoticeLedger(
            path=self.gateway.config.notice_ledger_file)   # and restarted
        later = self.grown(brief, thinking_answer("a")[:1],
                           {"role": "user", "content": "go on"})
        self.assertEqual(list(notices_at(await self.ask(later, thinking_answer("a2")))), [0])

    async def test_an_over_buffer_request_says_the_notice_was_not_checked(self) -> None:
        brief = conversation("brief")
        big = {"max_tokens": 16, **brief, "pad": "x" * 4096}
        self.gateway.config = type(self.gateway.config)(
            **{**vars(self.gateway.config), "rewrite_buffer_bytes": 2048})
        for has_records in (False, True):
            with self.assertLogs("model_router", level="INFO") as logs:
                await self.ask(big, thinking_answer("z"))
            self.assertEqual(
                any("note=account_notice_unchecked" in line for line in logs.output),
                has_records)
            await self.ask(brief, thinking_answer("a"))


class OverlappingRequestTests(AccountsTestBase):
    """Two requests of one conversation really upstream at the same time."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.write_registry()
        (self.work_dir / ".credentials.json").unlink()
        #: One future per upstream request, resolved with (status, content).
        self.pending: list[asyncio.Future] = []
        self.arrived = asyncio.Condition()

    async def _held(self, request: web.Request) -> web.Response:
        fut = asyncio.get_running_loop().create_future()
        async with self.arrived:
            await self.anthropic_up._record(request)  # noqa: SLF001
            self.pending.append(fut)
            self.arrived.notify_all()
        status, content = await fut
        return web.json_response(
            {"id": "m", "type": "message", "model": "stub", "content": content,
             "usage": {"input_tokens": 1, "output_tokens": 1}}, status=status)

    async def _both_in_flight(self, body: dict) -> list[asyncio.Task]:
        self.anthropic_up._messages = self._held  # type: ignore[method-assign]
        await self.anthropic_up.stop()
        url = await self.anthropic_up.start()
        self.gateway.anthropic = type(self.gateway.anthropic)(
            **{**vars(self.gateway.anthropic), "upstream": url})
        tasks = []
        for n in (1, 2):
            tasks.append(asyncio.create_task(self.client.post(
                "/v1/messages", json=body, headers=self.headers("work"))))
            async with self.arrived:
                await asyncio.wait_for(
                    self.arrived.wait_for(lambda n=n: len(self.pending) == n), 10)
        self.assertEqual([list(notices_at(json.loads(r["body"])))
                          for r in self.anthropic_up.message_requests[-2:]], [[2], [2]])
        return tasks

    async def _next_turn(self, body: dict, answer: list[dict]) -> dict:
        write_login(self.work_dir, WORK_TOKEN)
        later = copy.deepcopy(body)
        later["messages"] += [{"role": "assistant", "content": answer}, result_turn("ok")]
        count = len(self.pending)
        task = asyncio.create_task(self.client.post(
            "/v1/messages", json=later, headers=self.headers("work")))
        async with self.arrived:
            await asyncio.wait_for(
                self.arrived.wait_for(lambda: len(self.pending) > count), 10)
        self.pending[-1].set_result((200, []))
        await task
        return self.last_body()

    async def _failure_of(self, failing: int, *, failure_first: bool) -> None:
        body = conversation("first", "second")
        tasks = await self._both_in_flight(body)
        order = [failing, 1 - failing] if failure_first else [1 - failing, failing]
        for i in order:
            self.pending[i].set_result(
                (529, []) if i == failing else (200, thinking_answer("ok")))
            resp = await tasks[i]
            await resp.read()
            self.assertEqual(resp.status, 529 if i == failing else 200)
        got = await self._next_turn(body, thinking_answer("ok"))
        self.assertEqual(list(notices_at(got)), [2])

    async def test_first_fails_after_the_second_was_answered(self) -> None:
        await self._failure_of(0, failure_first=False)

    async def test_first_fails_before_the_second_is_answered(self) -> None:
        await self._failure_of(0, failure_first=True)

    async def test_second_fails_after_the_first_was_answered(self) -> None:
        await self._failure_of(1, failure_first=False)

    async def test_both_failed_leaves_nothing(self) -> None:
        body = conversation("first", "second")
        tasks = await self._both_in_flight(body)
        for i, task in enumerate(tasks):
            self.pending[i].set_result((529, []))
            await task
        self.assertEqual(self.gateway.accounts.notices.records(), [])


class LedgerUnitTests(unittest.TestCase):
    """The pure pieces, without HTTP."""

    def _record(self, body: dict, index: int, text: str = "N", episode: int = 1,
                answer: frozenset[str] | None = None) -> NoticeRecord:
        """The told turn at ``index`` of ``body``, answered as ``body`` says."""
        if answer is None:
            answer = answer_tokens(body["messages"][index + 1]["content"])
        return NoticeRecord("work", episode, index, message_digest(body, index) or "",
                            history_digest(body, index) or "", text, answer)

    def _ledger(self, *records: NoticeRecord) -> NoticeLedger:
        ledger = NoticeLedger()
        for record in records:
            ledger.put(record)
        return ledger

    def test_carrying_is_deterministic_and_does_not_mutate(self) -> None:
        body = conversation("first", "second")
        ledger = self._ledger(self._record(body, 0))
        snapshot = copy.deepcopy(body)
        once, n1, _ = carry_notices(ledger, body)
        twice, n2, _ = carry_notices(ledger, body)
        self.assertEqual((n1, n2), (1, 1))
        self.assertEqual(json.dumps(once), json.dumps(twice))
        self.assertEqual(body, snapshot, "input untouched")
        self.assertEqual(json.dumps(once), json.dumps(append_notice(body, "N", 0)))

    def test_two_episodes_each_at_their_own_turn(self) -> None:
        body = conversation("first", "second", "third")
        ledger = self._ledger(self._record(body, 2, "two", episode=2),
                              self._record(body, 0, "one"))
        rebuilt, n, _ = carry_notices(ledger, body)
        self.assertEqual(n, 2)
        self.assertEqual(json.dumps(rebuilt), json.dumps(
            append_notice(append_notice(body, "one", 0), "two", 2)))

    def test_a_plain_text_answer_needs_the_whole_history_to_match(self) -> None:
        told = conversation("a task", "continue", "x")
        other = conversation("another task", "continue", "x")
        record = self._record(told, 2)
        self.assertEqual(find_notices(told, [record]), [record])
        self.assertEqual(find_notices(other, [record]), [], "same turn, same answer text")

    def test_a_shared_text_does_not_match_another_answers_signature(self) -> None:
        def body(tag: str) -> dict:
            out = conversation("brief")
            out["messages"] += [{"role": "assistant", "content": thinking_answer(tag)},
                                result_turn(tag)]
            return out
        record = self._record(body("a"), 0)
        self.assertEqual(find_notices(body("a"), [record]), [record])
        self.assertEqual(find_notices(body("b"), [record]), [])

    def test_capacity_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            ledger = NoticeLedger(capacity=2, path=path)
            body = conversation("first", "second")
            recs = [self._record(body, 0, text) for text in ("c1", "c2", "c3")]
            ledger.put(recs[0])
            ledger.put(recs[1])
            ledger.touch([recs[0]])
            ledger.put(recs[2])
            self.assertEqual(ledger.records(), [recs[0], recs[2]], "least recently used evicted")
            self.assertEqual(NoticeLedger(capacity=2, path=path).records(), [recs[0], recs[2]])

    def test_bad_records_are_reported_and_the_good_ones_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            record = self._record(conversation("first", "second"), 0)
            NoticeLedger(path=path).put(record)
            doc = json.loads(path.read_text())
            doc["records"].append({"index": 1})
            path.write_text(json.dumps(doc))
            with self.assertLogs("model_router", level="ERROR") as logs:
                reloaded = NoticeLedger(path=path)
            self.assertIn("1 unreadable record(s) out of 2", logs.output[0])
            self.assertEqual(reloaded.records(), [record])

    def test_a_failing_save_is_logged_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("")
            ledger = NoticeLedger(path=blocker / "ledger.json")
            body = conversation("first", "second")
            with self.assertLogs("model_router", level="ERROR") as logs:
                ledger.put(self._record(body, 0, "a"))
                ledger.put(self._record(body, 0, "b"))
            self.assertEqual(len(logs.records), 1)
            self.assertEqual(len(ledger), 2, "still answers from memory")
