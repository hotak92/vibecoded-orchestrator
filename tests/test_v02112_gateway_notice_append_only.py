# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.112 — the account-fallback notice is append-only history.

Claude models with preserved thinking (hard on Opus 5.6 / Sonnet 5.6 /
Fable 5.2) refuse a request whose earlier turns differ from what the model
saw when it wrote a thinking block (HTTP 400 "bound to a different
conversation"). The gateway appends a fallback notice the client never
stores, so before this change the NEXT request of that conversation lacked
it. Now the ledger records the exact text and the message it was appended
to, re-appends the identical block there on every later request (also after
the fallback ended and across a gateway restart), and never adds it to a
history that never carried it.

Stub upstreams only; the ledger file lives under the test's own state dir.
"""

from __future__ import annotations

import copy
import json
import os
import stat
import sys

from model_router.accounts import (
    NoticeLedger,
    NoticeRecord,
    append_notice,
    conversation_key,
    message_digest,
    reapply_notices,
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
        await self.send(conversation("first", "second", "third"), account="work",
                        session="sess-other")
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
        self.assertEqual(json.loads(self.ledger_file.read_text())["conversations"], [])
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
        self.gateway.accounts.notices = NoticeLedger(path=self.ledger_file)
        status = await self.send(conversation("first", "second"), account="work")
        self.assertEqual(status, 200)
        self.assertEqual(list(notices_at(self.last_body())), [2], "told as today")
        doc = json.loads(self.ledger_file.read_text())
        self.assertEqual(len(doc["conversations"]), 1, "rewritten whole")

    async def test_count_tokens_is_left_alone(self) -> None:
        await self.send(conversation("first", "second"), account="work")
        before = len(self.anthropic_up.message_requests)
        await self.send(conversation("first", "second", "third"), account="work",
                        path="/v1/messages/count_tokens")
        self.assertEqual(len(self.anthropic_up.message_requests), before + 1)
        self.assertTrue(self.last_upstream()["path"].endswith("/count_tokens"))
        self.assertEqual(notices_at(self.last_body()), {})


class LedgerUnitTests(AccountsTestBase):
    """The pure pieces, without HTTP."""

    def _record(self, body: dict, index: int, text: str = "N", episode: int = 1) -> NoticeRecord:
        digest = message_digest(body, index)
        assert digest is not None
        return NoticeRecord("work", episode, index, digest, text)

    async def test_reapply_is_deterministic_and_does_not_mutate(self) -> None:
        body = conversation("first", "second", string_last=True)
        rec = self._record(body, 2, "notice")
        snapshot = copy.deepcopy(body)
        once, n1 = reapply_notices(body, [rec])
        twice, n2 = reapply_notices(body, [rec])
        self.assertEqual((n1, n2), (1, 1))
        self.assertEqual(json.dumps(once), json.dumps(twice))
        self.assertEqual(body, snapshot, "input untouched")
        self.assertEqual(json.dumps(once), json.dumps(append_notice(body, "notice")))

    async def test_two_episodes_rebuild_in_order(self) -> None:
        body = conversation("first")
        r1 = self._record(body, 0, "one", episode=1)
        after_one = append_notice(body, "one", 0)
        r2 = NoticeRecord("work", 2, 0, message_digest(after_one, 0) or "", "two")
        rebuilt, n = reapply_notices(body, [r1, r2])
        self.assertEqual(n, 2)
        self.assertEqual(json.dumps(rebuilt),
                         json.dumps(append_notice(after_one, "two", 0)))

    async def test_claim_once_release_and_capacity(self) -> None:
        path = self.root / "ledger.json"
        ledger = NoticeLedger(capacity=2, path=path)
        rec = NoticeRecord("work", 1, 0, "d", "t")
        self.assertTrue(ledger.claim("c1", rec))
        self.assertFalse(ledger.claim("c1", rec))
        ledger.release("c1", rec)
        self.assertEqual(ledger.records("c1"), [])
        for conv in ("c1", "c2", "c3"):
            ledger.claim(conv, rec)
        reloaded = NoticeLedger(capacity=2, path=path)
        self.assertEqual(reloaded.records("c1"), [], "oldest evicted")
        self.assertEqual(reloaded.records("c3"), [rec])

    async def test_conversation_key_ignores_cache_control(self) -> None:
        a = conversation("first")
        b = copy.deepcopy(a)
        b["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
        self.assertEqual(conversation_key("s", a), conversation_key("s", b))
        c = conversation("other")
        self.assertNotEqual(conversation_key("s", a), conversation_key("s", c))
