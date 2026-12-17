# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — consented telemetry is really uploaded, end to end, and only
what the consent copy names.

The client (VCThelpers/telemetry) and the deployed /telemetry edge function
(launcher/supabase/functions/telemetry/index.ts) are two languages in two
places, so the contract between them is pinned here by READING the server
file, not by copying its constants:

  * every event type a client can queue is in the function's
    KNOWN_EVENT_TYPES, and has a consent category (collector.EVENT_CATEGORY);
  * the uploader's byte / count caps stay below the function's;
  * a queued event carries the envelope the function requires
    (machine_hash, a keyed hash) — the RL writer's events included;
  * a real batch, posted through upload_pending to a local stand-in for the
    function, satisfies isValidEvent's rules (and the timestamptz column).

What leaves the machine (H1): the exact string fields of a KG retrieval and
a citation payload; a code search is never queued; extras are allow-listed;
answer text is never queued.

The uploader decisions: an event of no opt-in category, of a withdrawn
category or queued before its category's current grant is removed with a
warning; withdrawing a category discards its queued events at once; NaN,
a persistent or targeted 400, a refused-at-the-database 500 and 413 never
block the head; a 2xx that does not confirm the batch keeps it; rejected > 0
is a warning; the one-shot main() (run budget, lock ownership, the pending
marker, the status file).

All tests isolate HOME so nothing touches ~/.vibecoded/.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import http.server
import importlib
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = REPO_ROOT / "claude_mcp_servers"
for _p in (str(REPO_ROOT), str(MCP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.common.child_env import child_env  # noqa: E402

INDEX_TS = REPO_ROOT / "launcher" / "supabase" / "functions" / "telemetry" / "index.ts"
COLLECTOR_PY = REPO_ROOT / "VCThelpers" / "telemetry" / "collector.py"

# The fields one wire event may carry (uploader._wire_event): the queue's
# created_at + the TelemetryEvent envelope + the payload. Nothing else.
_WIRE_KEYS = {
    "event_type", "created_at", "timestamp", "machine_hash",
    "orchestrator_version", "os_name", "os_version", "python_version", "payload",
}
# The string fields of the envelope (every event type).
_ENVELOPE_STRINGS = {
    "event_type", "created_at", "timestamp", "machine_hash",
    "orchestrator_version", "os_name", "os_version", "python_version",
}


# ── the server file, read ────────────────────────────────────────────────


def _index_ts() -> str:
    return INDEX_TS.read_text(encoding="utf-8")


def _server_known_types() -> set:
    m = re.search(r"const KNOWN_EVENT_TYPES = new Set\(\[(.*?)\]\)", _index_ts(), re.S)
    assert m, "KNOWN_EVENT_TYPES not found in index.ts"
    return set(re.findall(r'"([^"]+)"', m.group(1)))


def _server_int(name: str) -> int:
    m = re.search(rf"const {name} = ([0-9 *_]+);", _index_ts())
    assert m, f"{name} not found in index.ts"
    value = 1
    for factor in m.group(1).split("*"):
        value *= int(factor.strip().replace("_", ""))
    return value


def _is_valid_event(e, known: set) -> bool:
    """index.ts isValidEvent, ported (pinned by test_is_valid_event_port_is_current)."""
    if not isinstance(e, dict):
        return False
    if not isinstance(e.get("event_type"), str) or len(e["event_type"]) == 0:
        return False
    if e["event_type"] not in known:
        return False
    if not isinstance(e.get("machine_hash"), str) or not re.fullmatch(r"[0-9a-f]{64}", e["machine_hash"]):
        return False
    return True


# ── isolated telemetry modules ───────────────────────────────────────────


def _reload():
    import VCThelpers.telemetry.collector as collector_mod
    import VCThelpers.telemetry.consent as consent_mod
    import VCThelpers.telemetry.queue as queue_mod
    import VCThelpers.telemetry.uploader as uploader_mod

    for mod in (consent_mod, queue_mod, collector_mod, uploader_mod):
        importlib.reload(mod)
    return consent_mod, queue_mod, collector_mod, uploader_mod


@pytest.fixture
def tele(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("VCT_TELEMETRY", "true")
    monkeypatch.delenv("VIBECODED_TELEMETRY", raising=False)
    monkeypatch.setenv("VIBECODED_TELEMETRY_URL", "https://stub.example/telemetry")
    consent_mod, queue_mod, collector_mod, uploader_mod = _reload()
    return SimpleNamespace(
        home=tmp_path,
        consent=consent_mod,
        collector=collector_mod,
        uploader=uploader_mod,
        q=queue_mod.get_queue(),
    )


def _grant(t, **flags) -> None:
    """The consent writer the launcher's toggles use (consent.set_categories)."""
    t.consent.set_categories(flags)


def _queue(t, n: int = 1, **payload) -> None:
    """Queue ``n`` rl_citations events (category rl_data) the way the RL
    writer does (collector.enqueue_event), each with its index ``i``."""
    for i in range(n):
        assert t.collector.enqueue_event("rl_citations", {"i": i, **payload})


def _posts(responses):
    """A _post_json stub answering from `responses`, recording every body."""
    bodies: list = []
    it = iter(responses)

    def stub(url, body, timeout):
        bodies.append(json.loads(body))
        try:
            return next(it)
        except StopIteration:
            return None, None, None

    return stub, bodies


def _ok(accepted: int, rejected: int = 0):
    return 200, json.dumps({"ok": True, "accepted": accepted, "rejected": rejected}).encode(), {}


def _accept_all(url, body, timeout):
    return _ok(accepted=len(json.loads(body)["events"]))


def _writer(monkeypatch, hub_posts: "list | None" = None):
    """The REAL RL writer; its hub (launcher.db) channel recorded in
    ``hub_posts`` when given, else off."""
    from claude_mcp_servers.rl_client import telemetry_writer

    if hub_posts is None:
        monkeypatch.setenv("RL_LOCAL_LOGGING_DISABLED", "true")  # no hub write
    else:
        monkeypatch.delenv("RL_LOCAL_LOGGING_DISABLED", raising=False)
        monkeypatch.delenv("RL_LOCAL_LOGGING_DISABLED_GLOBAL", raising=False)
    monkeypatch.setattr(telemetry_writer.RLTelemetryWriter, "_maybe_prune_rl_events", lambda self: None)
    return telemetry_writer.RLTelemetryWriter(
        project="demo", embedding_source="qwen3", embedding_dim=3,
        embedding_model="qwen3-embedding",
        hub_post_fn=(hub_posts.append if hub_posts is not None else (lambda envelope: True)),
    )


def _writer_citation(monkeypatch, *, task_type: str = "mcp_interactive", answer_text=None):
    """Queue one rl_citations event through the REAL RL writer path."""
    writer = _writer(monkeypatch)
    writer.log_citations(
        task_id="t-1", task_type=task_type,
        citations={"Node A": True, "Node B": False},
        cosine_sims={"Node A": 0.91, "Node B": 0.12},
        literal_cited={"Node A": True},
        answer_text=answer_text,
        session_id="s-1", fire_reason="tokens", window_tokens=30000,
        answer_chunk_embs=[[0.1, 0.2, 0.3]], answer_chunk_hashes=["abc123"],
    )


#: A knowledge-graph search's node, as search_pipeline._build_log_nodes hands it.
_KG_NODE = {
    "title": "Hub single writer principle", "score": 0.81, "tier": "top_k",
    "emb": [0.1, 0.2, 0.3], "n_emb": [0.1, 0.2, 0.3],
    "linked_embs": [[0.3, 0.2, 0.1]], "linked_type_names": ["Concept"],
    "node_type": "Concept", "links": ["Launcher hub"],
    "cos_qn": 0.5, "cos_ql": 0.4, "cos_nl": 0.3,
    "shown_rank": 0, "chunks_matched": 2, "best_chunk_number": 1,
}
_KG_QUERY = "how does the acme billing hub write its ledger"


def _kg_retrieval(writer, **extra_kwargs) -> None:
    writer.log_retrieval(
        task_id="t-kg", task_type="mcp_interactive", query=_KG_QUERY,
        nodes=[dict(_KG_NODE)], session_id="s-1", query_emb=[0.3, 0.1, 0.2],
        rl_used=True, **extra_kwargs,
    )


def _string_paths(obj, path: str = "") -> set:
    """Every path at which ``obj`` holds a string (a dict KEY that is data —
    a title — shows as ``<path>{key}``)."""
    out: set = set()
    if isinstance(obj, str):
        out.add(path)
    elif isinstance(obj, dict):
        data_keyed = path.split(".")[-1] in ("citations", "cosine_sims", "literal_cited", "cross_encoder_cited")
        for k, v in obj.items():
            if data_keyed:
                out.add(f"{path}{{key}}")
                out |= _string_paths(v, f"{path}{{key}}")
            else:
                out |= _string_paths(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for v in obj:
            out |= _string_paths(v, f"{path}[]")
    return out


def _raw_rows(t) -> list:
    """Every queued row's stored JSON text, as on disk."""
    con = sqlite3.connect(t.home / ".vibecoded" / "telemetry.db")
    try:
        return [r[0] for r in con.execute("SELECT payload_json FROM events")]
    finally:
        con.close()


# ── contract with index.ts ───────────────────────────────────────────────


def test_allow_list_covers_every_event_type_a_client_can_queue():
    """The function drops an unknown event_type silently. Every type the RL
    writer and the collector can enqueue must be allow-listed (rl_citations
    was not, and the collector said hardware_profile for hardware)."""
    from claude_mcp_servers.rl_client import telemetry_writer

    known = _server_known_types()
    writer_types = {telemetry_writer._EVENT_TYPE_RETRIEVAL, telemetry_writer._EVENT_TYPE_CITATIONS}
    collector_types = set(re.findall(r'enqueue_event\(\s*"([a-z_]+)"', COLLECTOR_PY.read_text(encoding="utf-8")))
    assert len(collector_types) >= 5, collector_types  # the scan found the collect_* helpers
    assert writer_types <= known, f"not allow-listed in index.ts: {writer_types - known}"
    assert collector_types <= known, f"not allow-listed in index.ts: {collector_types - known}"


def test_every_allow_listed_type_has_exactly_one_consent_category():
    """collector.EVENT_CATEGORY (the uploader's consent re-check) and the
    function's allow-list name the same types: a type missing from the map
    would never be sent, a map entry the server drops is dead."""
    from claude_mcp_servers.rl_client import telemetry_writer
    from VCThelpers.telemetry.collector import EVENT_CATEGORY

    assert set(EVENT_CATEGORY) == _server_known_types()
    assert EVENT_CATEGORY[telemetry_writer._EVENT_TYPE_RETRIEVAL] == "rl_data"
    assert EVENT_CATEGORY[telemetry_writer._EVENT_TYPE_CITATIONS] == "rl_data"


def test_is_valid_event_port_is_current():
    """_is_valid_event above ports isValidEvent's four rejections. If the
    function grows a rule, this fails so the port (and the e2e test using it)
    is updated with it."""
    m = re.search(r"function isValidEvent\(e: IncomingEvent\): boolean \{(.*?)\n\}", _index_ts(), re.S)
    assert m, "isValidEvent not found"
    body = m.group(1)
    assert body.count("return false") == 4, body
    assert 'typeof e.machine_hash !== "string"' in body
    assert "/^[0-9a-f]{64}$/.test(e.machine_hash)" in body
    assert "KNOWN_EVENT_TYPES.has(e.event_type)" in body


def test_client_caps_stay_below_the_server_caps():
    from VCThelpers.telemetry import uploader

    assert uploader.MAX_BATCH_BYTES < _server_int("MAX_BODY_BYTES")
    assert uploader.BATCH_SIZE <= _server_int("MAX_EVENTS_PER_BATCH")


def test_the_uploader_knows_the_functions_batch_too_large_code():
    from VCThelpers.telemetry import uploader

    assert f'error: "{uploader._BATCH_TOO_LARGE}"' in _index_ts()


# ── envelope + machine hash ──────────────────────────────────────────────


def test_writer_queued_event_carries_the_envelope(tele, monkeypatch):
    """RED before v0.2.111: the writer queued the bare payload, which the
    function drops (no machine_hash)."""
    _grant(tele, rl_data=True)
    _writer_citation(monkeypatch)

    rows = tele.q.pending_events(limit=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["event_type"] == "rl_citations"
    stored = row["payload"]
    assert re.fullmatch(r"[0-9a-f]{64}", stored["machine_hash"])
    assert stored["os_name"] and stored["python_version"] and stored["orchestrator_version"]
    # The consented payload is nested untouched under "payload".
    assert stored["payload"]["citations"] == {"Node A": True, "Node B": False}
    assert stored["payload"]["project"] == "demo"

    wire = tele.uploader._wire_event(row)
    assert set(wire) == _WIRE_KEYS
    assert wire["payload"] == stored["payload"]
    assert _is_valid_event(wire, _server_known_types())


def test_the_machine_hash_is_keyed_by_a_per_install_salt(tele):
    """M3: HMAC-SHA256(salt, hardware address), the salt 32 random bytes kept
    in config.json — stable per install, not the enumerable bare SHA-256 of
    the address it was until v0.2.111, and the salt is never queued."""
    node = uuid.getnode().to_bytes(8, "big")
    first = tele.collector._machine_hash()
    stored = json.loads(tele.consent.CONFIG_FILE.read_text(encoding="utf-8"))
    salt = bytes.fromhex(stored[tele.consent.SALT_KEY])
    assert len(salt) == 32
    assert first == hmac.new(salt, node, hashlib.sha256).hexdigest()
    assert first != hashlib.sha256(node).hexdigest()
    importlib.reload(tele.collector)  # a new process of the same install
    assert tele.collector._machine_hash() == first
    _grant(tele, rl_data=True)
    _queue(tele)
    assert all(stored[tele.consent.SALT_KEY] not in raw for raw in _raw_rows(tele))


def test_the_consent_cli_reply_never_carries_the_salt(tele):
    tele.consent.install_salt()
    out = subprocess.run(
        [sys.executable, "-m", "VCThelpers.telemetry", "consent", "set", "--rl-data", "on"],
        cwd=REPO_ROOT, env=child_env(HOME=str(tele.home), USERPROFILE=str(tele.home)),
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    reply = json.loads(out.stdout)
    assert reply["ok"] is True and reply["consent"]["rl_data"] is True
    assert tele.consent.SALT_KEY not in reply["consent"]


# ── H1: what an upload carries ────────────────────────────────────────────


def test_a_kg_retrieval_payload_has_exactly_the_consented_fields(tele, monkeypatch):
    """The real KG-retrieval payload: its fields, its node record, the extras
    allow-list, and EVERY string it carries — none of them the query."""
    _grant(tele, rl_data=True)
    _kg_retrieval(_writer(monkeypatch), extras={
        "target": "acme.billing.charge_card", "scope": "src/acme", "query": _KG_QUERY,
        "query_type": "callers", "result_count": 3, "anchor": True,
        "retrieval_floor": 0.2, "truncated": "yes", "retrieval_kind": "free text",
    })
    rows = tele.q.pending_events(limit=10)
    assert [r["event_type"] for r in rows] == ["rl_retrieval"]
    wire = tele.uploader._wire_event(rows[0])
    payload = wire["payload"]
    assert set(payload) == {
        "schema_version", "project", "task_id", "session_id", "task_type",
        "embedding_source", "embedding_dim", "embedding_model", "nodes",
        "query_length", "query_emb", "rl_used", "extras",
    }
    assert payload["query_length"] == len(_KG_QUERY)
    # Only allow-listed keys with the allowed value types survive.
    assert payload["extras"] == {"result_count": 3, "anchor": True, "retrieval_floor": 0.2}
    (node,) = payload["nodes"]
    assert set(node) == {
        "title", "score", "tier", "emb", "linked_embs", "linked_type_names",
        "node_type", "cos_qn", "cos_ql", "cos_nl", "shown_rank", "chunks_matched",
    }
    assert _string_paths(wire) == _ENVELOPE_STRINGS | {
        "payload.project", "payload.task_id", "payload.session_id", "payload.task_type",
        "payload.embedding_source", "payload.embedding_model",
        "payload.nodes[].title", "payload.nodes[].tier",
        "payload.nodes[].linked_type_names[]", "payload.nodes[].node_type",
    }
    raw = json.dumps(wire)
    for word in ("acme", "ledger", "charge_card", "src/acme", "Launcher hub"):
        assert word not in raw, word


def test_a_citation_payload_carries_no_answer_text_and_only_named_strings(tele, monkeypatch):
    _grant(tele, rl_data=True)
    _writer_citation(monkeypatch, answer_text="THE SECRET ANSWER TEXT")
    (row,) = tele.q.pending_events(limit=10)
    wire = tele.uploader._wire_event(row)
    assert "answer_text" not in wire["payload"]
    assert "SECRET ANSWER" not in json.dumps(wire)
    assert _string_paths(wire) == _ENVELOPE_STRINGS | {
        "payload.project", "payload.task_id", "payload.task_type", "payload.session_id",
        "payload.embedding_source", "payload.embedding_model", "payload.label_regime",
        "payload.fire_reason", "payload.answer_chunk_hashes[]",
        "payload.citations{key}", "payload.cosine_sims{key}", "payload.literal_cited{key}",
    }


def test_code_searches_are_never_queued_and_their_strings_never_reach_the_queue(tele, monkeypatch):
    """H1 (coordinator's decision): a code-structure lookup, a code search
    (MCP, hook and CLI task types) and a code citation are never queued for
    upload, with consent on — their titles are the user's qualified names and
    file paths. The local hub channel still gets them. A KG retrieval beside
    them is queued."""
    _grant(tele, rl_data=True)
    hub: list = []
    writer = _writer(monkeypatch, hub_posts=hub)
    target = "acme.billing.charge_card"
    # rl_enrichment._emit_code_structure_telemetry's event, as it builds it.
    writer.log_retrieval(
        task_id="t-cs", task_type="code_structure", query=f"callers:{target}",
        nodes=[{"title": f"{target}_caller", "score": 0.0, "tier": "structural",
                "shown_rank": 0, "file_path": "src/acme/billing.py"}],
        session_id="s-1", query_emb=None, rl_used=False,
        extras={"retrieval_kind": "code_structure", "query_type": "callers",
                "target": target, "result_count": 1},
    )
    # rl_enrichment._emit_code_retrieval_telemetry's event (MCP, hook, CLI).
    for task_type in ("code_search", "code_hook", "code_cli"):
        writer.log_retrieval(
            task_id=f"t-{task_type}", task_type=task_type, query=f"where is {target}",
            nodes=[{"title": target, "score": 0.7, "tier": "top_k", "shown_rank": 0,
                    "collection": "CodeFunction", "file_path": "src/acme/billing.py",
                    "n_emb": [0.1, 0.2, 0.3]}],
            session_id="s-1", query_emb=[0.1, 0.2, 0.3], rl_used=False,
            extras={"retrieval_kind": "code", "anchor": False, "scope": "src/acme"},
        )
    # A node from a code collection under any other task type: still code.
    writer.log_retrieval(
        task_id="t-mixed", task_type="mcp_interactive", query="q",
        nodes=[{"title": target, "score": 0.5, "collection": "CodeClass"}],
        session_id="s-1", query_emb=[0.1, 0.2, 0.3],
    )
    # citation_compute's code-slot citation (the staged ctx's task type).
    writer.log_citations(task_id="t-code_search", task_type="code_search", session_id="s-1",
                         citations={target: True}, cosine_sims={target: 0.9})
    assert tele.q.count_total() == 0
    assert len(hub) == 6  # the local launcher.db channel is unchanged

    _kg_retrieval(writer)
    rows = tele.q.pending_events(limit=10)
    assert [(r["event_type"], r["payload"]["payload"]["task_type"]) for r in rows] == [
        ("rl_retrieval", "mcp_interactive"),
    ]
    for raw in _raw_rows(tele):
        assert target not in raw and "acme" not in raw and "billing" not in raw


def test_the_extras_allow_list_has_one_home_and_only_safe_types():
    from claude_mcp_servers.rl_client import telemetry_writer as tw

    assert set(tw.UPLOAD_EXTRAS) == {
        "retrieval_kind", "anchor", "retrieval_floor", "post_rerank_floor",
        "result_count", "truncated", "unsupported_for_language",
    }
    assert tw.upload_extras({"result_count": True, "anchor": 1, "truncated": False,
                             "retrieval_kind": "code", "post_rerank_floor": 0.25}) == {
        "truncated": False, "retrieval_kind": "code", "post_rerank_floor": 0.25,
    }
    assert tw.upload_extras(None) == {}
    # The writer is its only user; no second copy of the list.
    src = (MCP_DIR / "rl_client" / "telemetry_writer.py").read_text(encoding="utf-8")
    assert src.count('"unsupported_for_language"') == 1


# ── consent: withdraw, grant time, launcher toggle ───────────────────────


def test_withdrawing_a_category_discards_its_queued_events_at_once(tele, caplog):
    _grant(tele, rl_data=True)
    _queue(tele, 3)
    tele.collector.enqueue_event("hardware", {"hardware": {}})  # another category
    with caplog.at_level(logging.WARNING, logger=tele.collector.__name__):
        consent, discarded = tele.consent.set_categories({"rl_data": False})
    assert consent["rl_data"] is False
    assert discarded == {"rl_data": 3}
    assert [r["event_type"] for r in tele.q.pending_events(limit=10)] == ["hardware"]
    assert any("discarded 3 queued event" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)


def test_the_launcher_toggle_discards_queued_rows(tele):
    """What telemetry_set_consent runs (services::vco_lib_bridge::telemetry_consent):
    the toggle OFF removes the category's queued rows before it answers."""
    _grant(tele, rl_data=True, hardware=True)
    _queue(tele, 2)
    tele.collector.enqueue_event("hardware", {"hardware": {}})
    out = subprocess.run(
        [sys.executable, "-m", "VCThelpers.telemetry", "consent", "set", "--rl-data", "off"],
        cwd=REPO_ROOT, env=child_env(HOME=str(tele.home), USERPROFILE=str(tele.home)),
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    reply = json.loads(out.stdout)
    assert reply["ok"] is True
    assert reply["discarded"] == {"rl_data": 2}
    assert (reply["consent"]["rl_data"], reply["consent"]["hardware"]) == (False, True)
    assert [r["event_type"] for r in tele.q.pending_events(limit=10)] == ["hardware"]


def test_a_grant_records_its_time_and_an_unchanged_grant_keeps_it(tele):
    before = time.time()
    _grant(tele, rl_data=True)
    first = tele.consent.category_grant_times()["rl_data"]
    assert before <= first <= time.time()
    _grant(tele, rl_data=True)  # already on: the same grant
    assert tele.consent.category_grant_times()["rl_data"] == first
    _grant(tele, rl_data=False)
    assert tele.consent.category_grant_times() == {}
    stored = json.loads(tele.consent.CONFIG_FILE.read_text(encoding="utf-8"))
    assert "rl_data" not in stored[tele.consent.GRANTED_AT_KEY]


def test_an_event_queued_before_the_current_grant_is_never_sent(tele, caplog):
    """Withdraw + re-grant between two Stops: an event the writer queued in
    between (it read consent just before the withdrawal) predates the current
    grant and is removed unsent."""
    _grant(tele, rl_data=True)
    _grant(tele, rl_data=False)
    _queue(tele)  # the in-flight write that landed after the discard
    time.sleep(0.01)
    _grant(tele, rl_data=True)
    _queue(tele, 1, after=True)
    stub, bodies = _posts([_ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()
    assert result.dropped_count == 1
    assert [e["payload"] for e in bodies[0]["events"]] == [{"i": 0, "after": True}]
    assert any("queued before consent 'rl_data' was last granted" in r.getMessage()
               for r in caplog.records)


def test_a_grant_from_before_v0_2_111_counts_from_the_start(tele):
    """An install whose rl_data was granted when no grant time was kept: the
    grant counts from the start, so an event queued after the update is sent on
    the very first upload (stamping the grant "now" at the first read discarded
    everything queued up to it — found by the live end-to-end check), and the
    consent file is not rewritten by a read."""
    tele.consent.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tele.consent.CONFIG_FILE.write_text(json.dumps({"consent_version": "1.0", "rl_data": True}),
                                        encoding="utf-8")
    before = tele.consent.CONFIG_FILE.read_text(encoding="utf-8")
    assert tele.consent.category_grant_times()["rl_data"] == 0.0
    assert tele.consent.CONFIG_FILE.read_text(encoding="utf-8") == before

    _queue(tele, 2)  # queued after the update, under that grant
    with mock.patch.object(tele.uploader, "_post_json", side_effect=_accept_all):
        assert tele.uploader.upload_pending().uploaded_count == 2


def test_withdrawn_consent_removes_queued_events_unsent_with_a_warning(tele, caplog):
    """L3: the uploader's own re-check (consent withdrawn by a hand edit of
    config.json, which discards nothing) logs at WARNING."""
    _grant(tele, rl_data=True)
    _queue(tele)
    stored = json.loads(tele.consent.CONFIG_FILE.read_text(encoding="utf-8"))
    stored["rl_data"] = False
    tele.consent.CONFIG_FILE.write_text(json.dumps(stored), encoding="utf-8")
    with mock.patch.object(tele.uploader, "_post_json",
                           side_effect=AssertionError("must not POST withdrawn data")), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()
    assert result.dropped_count == 1
    assert tele.q.count_total() == 0
    assert any("consent 'rl_data' was withdrawn" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)


def test_an_event_of_no_opt_in_category_is_never_uploadable(tele, caplog):
    """L1: session_start has no consent category, so VCT_TELEMETRY alone
    never sends it — both switches hold by construction."""
    _grant(tele, rl_data=True)
    tele.collector.enqueue_event("session_start", {"license_valid": True})
    tele.q.enqueue("made_up_type", {"x": 1})
    with mock.patch.object(tele.uploader, "_post_json",
                           side_effect=AssertionError("must not POST a category-less event")), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()
    assert result.dropped_count == 2
    assert tele.q.count_total() == 0
    assert sum("no opt-in consent category" in r.getMessage() for r in caplog.records) == 2


# ── upload decisions ─────────────────────────────────────────────────────


def test_partial_rejection_is_a_warning_with_counts_and_is_not_retried(tele, caplog):
    _grant(tele, rl_data=True)
    _queue(tele, 2)
    stub, bodies = _posts([_ok(accepted=1, rejected=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()

    assert len(bodies) == 1
    assert result.error is None
    assert result.rejected_count == 1
    assert result.warning == "server_rejected: 1 of 2 events"
    assert any("rejected 1 of 2" in r.getMessage() for r in caplog.records)
    # Marked uploaded anyway: a retry cannot make a rejected event valid.
    assert tele.q.count_pending() == 0


def test_clean_2xx_has_no_warning(tele):
    _grant(tele, rl_data=True)
    _queue(tele)
    stub, _ = _posts([_ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        result = tele.uploader.upload_pending()
    assert result.uploaded_count == 1
    assert result.rejected_count == 0
    assert result.warning is None


@pytest.mark.parametrize("body", [
    b"<html><body>Sign in to the hotel Wi-Fi</body></html>",  # a captive portal
    b'{"ok":true}',                                           # no counts
    b'{"ok":true,"accepted":1,"rejected":0}',                 # counts that do not cover 2
    b'{"ok":false,"accepted":2,"rejected":0}',
    b"",
])
def test_a_2xx_that_does_not_confirm_the_batch_keeps_it_queued(tele, caplog, body):
    """M4: a non-JSON or count-mismatched 2xx is no proof of storage: WARNING,
    rows stay pending, the run stops as on an outage."""
    _grant(tele, rl_data=True)
    _queue(tele, 2)
    with mock.patch.object(tele.uploader, "_post_json", return_value=(200, body, {})), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()
    assert (result.uploaded_count, result.error, result.retryable) == (0, "unverified_response", True)
    assert tele.q.count_pending() == 2
    assert any("does not confirm the 2 events" in r.getMessage() for r in caplog.records)


def _one_wire_len(t) -> int:
    row = t.q.pending_events(limit=1)[0]
    return len(json.dumps(t.uploader._wire_event(row), separators=(",", ":"), default=str).encode())


def test_batches_are_packed_under_the_byte_cap(tele):
    _grant(tele, rl_data=True)
    _queue(tele, 3, blob="x" * 500)
    one = _one_wire_len(tele)
    frame = len(tele.uploader._BODY_HEAD) + len(tele.uploader._BODY_TAIL)
    # Room for two events and their comma, never three. The slack absorbs a
    # timestamp whose isoformat() drops a zero microsecond part.
    cap = frame + 2 * one + 1 + 32

    raw_bodies: list = []

    def stub(url, body, timeout):
        raw_bodies.append(body)
        return _ok(accepted=len(json.loads(body)["events"]))

    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        result = tele.uploader.upload_pending(max_batch_bytes=cap)

    assert len(raw_bodies) == 1
    assert len(raw_bodies[0]) <= cap
    assert [e["payload"]["i"] for e in json.loads(raw_bodies[0])["events"]] == [0, 1]
    assert result.uploaded_count == 2
    assert tele.q.count_pending() == 1  # the third waits for the next batch


def test_event_larger_than_any_batch_is_removed_with_a_warning(tele, caplog):
    _grant(tele, rl_data=True)
    _queue(tele, 1, blob="x" * 5000)
    tele.collector.enqueue_event("rl_citations", {"small": True})
    stub, bodies = _posts([_ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending(max_batch_bytes=2000)

    assert result.dropped_count == 1
    assert result.uploaded_count == 1
    assert [e["payload"] for e in bodies[0]["events"]] == [{"small": True}]
    assert any("could never be sent" in r.getMessage() for r in caplog.records)
    assert tele.q.count_total() == 1  # removed, not marked uploaded
    assert tele.q.count_pending() == 0


def test_a_nan_event_is_removed_with_a_warning_and_never_posted(tele, monkeypatch, caplog):
    """M2: the queue stores NaN (a zero-vector cosine); the strict body
    serialization refuses it, so it is removed — never a 400 for its batch."""
    _grant(tele, rl_data=True)
    writer = _writer(monkeypatch)
    writer.log_citations(task_id="t-nan", task_type="mcp_interactive", session_id="s-1",
                         citations={"A": True}, cosine_sims={"A": float("nan")})
    _queue(tele)
    stub, bodies = _posts([_ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()
    assert result.dropped_count == 1 and result.uploaded_count == 1
    assert len(bodies) == 1 and len(bodies[0]["events"]) == 1
    assert bodies[0]["events"][0]["payload"] == {"i": 0}
    assert any("not serializable" in r.getMessage() for r in caplog.records)
    assert not any(isinstance(v, float) and math.isnan(v)
                   for e in bodies[0]["events"] for v in e["payload"].values())


def test_413_halves_the_batch_and_leaves_the_rest_queued(tele):
    _grant(tele, rl_data=True)
    _queue(tele, 2)
    stub, bodies = _posts([(413, b'{"ok":false,"error":"body_too_large"}', {}), _ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        result = tele.uploader.upload_pending()

    assert [len(b["events"]) for b in bodies] == [2, 1]
    assert result.uploaded_count == 1
    assert result.attempts == 2
    assert tele.q.count_pending() == 1


def test_413_on_a_single_event_removes_it_with_a_warning(tele, caplog):
    _grant(tele, rl_data=True)
    _queue(tele)
    stub, _ = _posts([(413, b'{"ok":false,"error":"body_too_large"}', {})])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()

    assert result.dropped_count == 1
    assert result.error is None
    assert result.warning == "payload_too_large: removed 1 event"
    assert tele.q.count_total() == 0
    assert any("too large (413" in r.getMessage() for r in caplog.records)


def _refuse_poison(poison: int, status: int = 400, body: bytes = b'{"ok":false,"error":"invalid_json_body"}'):
    """A function that refuses any batch holding the event whose ``i`` is
    ``poison`` and accepts every other batch."""
    bodies: list = []

    def stub(url, raw, timeout):
        events = json.loads(raw)["events"]
        bodies.append([e["payload"]["i"] for e in events])
        if any(e["payload"]["i"] == poison for e in events):
            return status, body, {}
        return _ok(accepted=len(events))

    return stub, bodies


def test_a_400_is_bisected_until_the_refused_event_is_removed(tele, caplog):
    """M2: the poison event is found by halving, removed with a warning, and
    every other event is uploaded — nothing blocks the head forever."""
    _grant(tele, rl_data=True)
    _queue(tele, 4)
    stub, bodies = _refuse_poison(poison=2)
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        assert tele.uploader.main() == 0  # stops after the removal
        assert tele.uploader.main() == 0  # the next reply sends the rest
    assert bodies == [[0, 1, 2, 3], [0, 1], [2, 3], [2], [3]]
    assert tele.q.count_pending() == 0
    assert tele.q.count_total() == 3  # 0, 1, 3 uploaded; 2 removed
    assert any("refused (400 invalid_json_body) event" in r.getMessage() for r in caplog.records)


def test_a_persistent_400_removes_at_most_one_event_per_run(tele):
    """A server-side fault that refuses everything costs one event per run,
    not the whole queue."""
    _grant(tele, rl_data=True)
    _queue(tele, 4)
    stub, bodies = _posts([(400, b'{"ok":false,"error":"events_required"}', {})] * 10)
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        assert tele.uploader.main() == 0
    assert [len(b["events"]) for b in bodies] == [4, 2, 1]
    assert tele.q.count_pending() == 3


def test_a_batch_too_large_400_halves_and_removes_nothing(tele):
    _grant(tele, rl_data=True)
    _queue(tele, 2)
    stub, bodies = _posts([(400, b'{"ok":false,"error":"batch_too_large"}', {}), _ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        result = tele.uploader.upload_pending()
    assert [len(b["events"]) for b in bodies] == [2, 1]
    assert (result.uploaded_count, result.dropped_count) == (1, 0)
    assert tele.q.count_pending() == 1


def test_a_row_the_database_refuses_is_found_and_removed(tele):
    """A 500 whose database refused the rows (PostgREST 4xx) is the data, not
    an outage: bisected like a 400 instead of retried forever."""
    _grant(tele, rl_data=True)
    _queue(tele, 2)
    stub, bodies = _refuse_poison(
        poison=0, status=500, body=b'{"ok":false,"error":"db_insert_failed","detail":"pg_400"}')
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         mock.patch.object(tele.uploader.time, "sleep"):
        tele.uploader.main()
        tele.uploader.main()
    assert bodies == [[0, 1], [0], [1]]
    assert tele.q.count_pending() == 0 and tele.q.count_total() == 1


def test_a_500_outage_is_retried_and_kept(tele):
    _grant(tele, rl_data=True)
    _queue(tele)
    outage = (500, b'{"ok":false,"error":"db_insert_failed","detail":"upstream_unreachable"}', {})
    stub, bodies = _posts([outage] * 4)
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         mock.patch.object(tele.uploader.time, "sleep"):
        result = tele.uploader.upload_pending()
    assert len(bodies) == 4 and result.retryable is True
    assert tele.q.count_pending() == 1


def test_404_parks_the_wire_events_in_the_pending_file(tele):
    _grant(tele, rl_data=True)
    _queue(tele)
    stub, _ = _posts([(404, b"", {})])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        result = tele.uploader.upload_pending()

    assert result.error == "endpoint_not_found"
    assert result.uploaded_count == 1
    assert tele.q.count_pending() == 0
    lines = (tele.home / ".vibecoded" / "telemetry_pending.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    ev = json.loads(lines[0])
    assert set(ev) == _WIRE_KEYS
    assert ev["payload"] == {"i": 0}


def test_row_without_envelope_is_removed_not_sent(tele, caplog):
    """A row the RL writer queued before v0.2.111 (bare payload)."""
    _grant(tele, rl_data=True)
    tele.q.enqueue("rl_retrieval", {"nodes": [], "project": "old"})
    with mock.patch.object(tele.uploader, "_post_json",
                           side_effect=AssertionError("must not POST an envelope-less row")), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()

    assert result.dropped_count == 1
    assert tele.q.count_total() == 0
    assert any("no telemetry envelope" in r.getMessage() for r in caplog.records)


def test_created_at_is_iso_8601_for_the_timestamptz_column(tele):
    """client_created_at is timestamptz: a bare epoch number fails the whole
    PostgREST insert (500, retried forever). RED before v0.2.111."""
    _queue(tele)
    wire = tele.uploader._wire_event(tele.q.pending_events(limit=1)[0])
    parsed = _dt.datetime.fromisoformat(wire["created_at"])
    assert parsed.tzinfo is not None


# ── the one-shot ─────────────────────────────────────────────────────────


def _lock(t) -> Path:
    return t.home / ".vibecoded" / "telemetry_upload.lock"


def _marker(t) -> Path:
    return t.home / ".vibecoded" / "telemetry.pending"


def test_main_uploads_the_whole_queue_and_releases_its_lock(tele):
    _grant(tele, rl_data=True)
    _queue(tele, 3)
    stub, bodies = _posts([_ok(accepted=1)] * 3)
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         mock.patch.object(tele.uploader, "BATCH_SIZE", 1):  # one event per batch
        assert tele.uploader.main() == 0

    assert len(bodies) == 3
    assert tele.q.count_pending() == 0
    assert not _lock(tele).exists()


def test_main_stops_at_its_run_budget(tele, caplog):
    """No new batch starts once max_seconds have passed: with a zero budget
    one batch goes and the rest waits for the next run."""
    _grant(tele, rl_data=True)
    _queue(tele, 3)
    stub, bodies = _posts([_ok(accepted=1)] * 3)
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         mock.patch.object(tele.uploader, "BATCH_SIZE", 1), \
         caplog.at_level(logging.INFO, logger=tele.uploader.__name__):
        assert tele.uploader.main(max_seconds=0) == 0
    assert len(bodies) == 1
    assert tele.q.count_pending() == 2
    assert any("run budget reached" in r.getMessage() for r in caplog.records)
    assert _marker(tele).exists()  # still something to send


def test_the_pending_marker_follows_the_queue(tele):
    """L6: an enqueue touches the marker the Stop hook tests; the uploader
    removes it once nothing is pending, and keeps it while something is."""
    _grant(tele, rl_data=True)
    assert not _marker(tele).exists()
    _queue(tele, 2)
    assert _marker(tele).exists()
    with mock.patch.object(tele.uploader, "_post_json", return_value=(None, None, None)), \
         mock.patch.object(tele.uploader.time, "sleep"):
        tele.uploader.main()
    assert _marker(tele).exists()  # the upload failed: still pending
    with mock.patch.object(tele.uploader, "_post_json", side_effect=_accept_all):
        tele.uploader.main()
    assert tele.q.count_pending() == 0
    assert not _marker(tele).exists()
    # A stale marker with an empty queue costs one run, once.
    _marker(tele).touch()
    with mock.patch.object(tele.uploader, "_post_json", side_effect=AssertionError("nothing to send")):
        tele.uploader.main()
    assert not _marker(tele).exists()


def test_clearing_the_marker_never_hides_a_pending_event(tele):
    _grant(tele, rl_data=True)
    _queue(tele)
    assert tele.q.clear_pending_marker_if_empty() is False
    assert _marker(tele).exists()


def test_main_clears_the_hooks_environment_off_status(tele):
    status = tele.home / ".vibecoded" / "telemetry_upload.status"
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text("environment_off VCT_TELEMETRY\n", encoding="ascii")
    with mock.patch.object(tele.uploader, "_post_json", side_effect=_accept_all):
        tele.uploader.main()
    assert not status.exists()


def test_main_skips_while_another_run_holds_the_lock(tele):
    _grant(tele, rl_data=True)
    _queue(tele)
    _lock(tele).write_text("12345:abc", encoding="ascii")
    with mock.patch.object(tele.uploader, "upload_pending",
                           side_effect=AssertionError("a second run must not upload")):
        assert tele.uploader.main() == 0
    assert _lock(tele).read_text(encoding="ascii") == "12345:abc"  # not ours to remove
    assert tele.q.count_pending() == 1


def test_main_breaks_a_stale_lock(tele):
    _lock(tele).parent.mkdir(parents=True, exist_ok=True)
    _lock(tele).write_text("12345:abc", encoding="ascii")
    old = time.time() - tele.uploader._LOCK_STALE_SECONDS - 5
    os.utime(_lock(tele), (old, old))
    _grant(tele, rl_data=True)
    _queue(tele)
    stub, bodies = _posts([_ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        assert tele.uploader.main() == 0
    assert len(bodies) == 1
    assert not _lock(tele).exists()


def test_main_never_unlinks_a_lock_it_does_not_own(tele):
    """L4: if another run took the lock meanwhile (a stale-lock break during
    a long suspend), this run's exit leaves that run's lock alone."""
    _grant(tele, rl_data=True)
    _queue(tele)

    def stub(url, body, timeout):
        _lock(tele).write_text("99999:other-run", encoding="ascii")
        return _accept_all(url, body, timeout)

    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        assert tele.uploader.main() == 0
    assert _lock(tele).read_text(encoding="ascii") == "99999:other-run"


def test_a_stale_lock_that_changed_under_the_breaker_is_left_alone(tele):
    """L4: the break re-checks the lock right before unlinking it."""
    lock = _lock(tele)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("1:stale", encoding="ascii")
    old = time.time() - tele.uploader._LOCK_STALE_SECONDS - 5
    os.utime(lock, (old, old))
    real_read = tele.uploader._read_text
    calls = []

    def read_then_replace(path):
        text = real_read(path)
        if not calls:  # another run breaks it and takes it between our reads
            calls.append(1)
            path.write_text("2:fresh-owner", encoding="ascii")
        return text

    with mock.patch.object(tele.uploader, "_read_text", side_effect=read_then_replace):
        assert tele.uploader._break_stale_lock(lock) is False
    assert lock.read_text(encoding="ascii") == "2:fresh-owner"


def test_a_lock_that_cannot_be_created_is_reported_as_such(tele, caplog):
    _grant(tele, rl_data=True)
    _queue(tele)
    real_open = os.open

    def refuse(path, flags, *args, **kwargs):
        if str(path).endswith("telemetry_upload.lock"):
            raise PermissionError(13, "Permission denied")
        return real_open(path, flags, *args, **kwargs)

    with mock.patch.object(tele.uploader.os, "open", side_effect=refuse), \
         caplog.at_level(logging.INFO, logger=tele.uploader.__name__):
        assert tele.uploader.main() == 0
    messages = [r.getMessage() for r in caplog.records]
    assert any("run lock could not be created" in m and "Permission denied" in m for m in messages)
    assert not any("another upload is running" in m for m in messages)
    assert tele.q.count_pending() == 1


def test_main_stops_on_a_failed_batch_and_still_returns_0(tele):
    _grant(tele, rl_data=True)
    _queue(tele)
    with mock.patch.object(tele.uploader, "_post_json", return_value=(None, None, None)), \
         mock.patch.object(tele.uploader.time, "sleep"):
        assert tele.uploader.main() == 0
    assert tele.q.count_pending() == 1  # kept for the next run


@pytest.mark.parametrize("env", [
    {"VCT_TELEMETRY": "false"},
    {"VCT_TELEMETRY": "true", "VIBECODED_TELEMETRY": "off"},  # an explicit off anywhere wins
])
def test_main_does_nothing_when_the_switch_is_off(tele, monkeypatch, env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    _grant(tele, rl_data=True)
    _queue(tele)
    with mock.patch.object(tele.uploader, "_post_json",
                           side_effect=AssertionError("switch off: no POST")):
        assert tele.uploader.main() == 0
    assert tele.q.count_pending() == 1


# ── end to end against a stand-in for the function ───────────────────────


def _fake_function(known: set, max_body: int):
    received: list = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — http.server API
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            # headers.get is case-insensitive (urllib sends "Content-type").
            received.append({"path": self.path, "content_type": self.headers.get("Content-Type"),
                             "body": body})
            if length > max_body:
                status, out = 413, {"ok": False, "error": "body_too_large"}
            else:
                events = json.loads(body)["events"]
                valid = [e for e in events if _is_valid_event(e, known)]
                status, out = 200, {"ok": True, "accepted": len(valid),
                                    "rejected": len(events) - len(valid)}
            data = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — keep pytest output clean
            pass

    return Handler, received


def test_a_real_batch_posted_to_a_stand_in_function_is_valid(tele, monkeypatch):
    known = _server_known_types()
    handler, received = _fake_function(known, _server_int("MAX_BODY_BYTES"))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        url = f"http://127.0.0.1:{server.server_address[1]}/functions/v1/telemetry"
        monkeypatch.setenv("VIBECODED_TELEMETRY_URL", url)

        _grant(tele, rl_data=True)
        _writer_citation(monkeypatch, answer_text="never queued")
        _kg_retrieval(_writer(monkeypatch))

        result = tele.uploader.upload_pending()
    finally:
        server.shutdown()
        server.server_close()

    assert result.error is None, result
    assert result.uploaded_count == 2
    assert result.rejected_count == 0
    assert tele.q.count_pending() == 0

    assert len(received) == 1
    req = received[0]
    assert req["path"] == "/functions/v1/telemetry"
    assert req["content_type"] == "application/json"
    assert len(req["body"]) <= tele.uploader.MAX_BATCH_BYTES
    events = json.loads(req["body"])["events"]
    assert [e["event_type"] for e in events] == ["rl_citations", "rl_retrieval"]
    for e in events:
        assert _is_valid_event(e, known), e
        assert set(e) == _WIRE_KEYS, set(e) ^ _WIRE_KEYS
        assert isinstance(e["payload"], dict)
        assert _dt.datetime.fromisoformat(e["created_at"]).tzinfo is not None
        assert _dt.datetime.fromisoformat(e["timestamp"]).tzinfo is not None
    assert events[0]["payload"]["citations"] == {"Node A": True, "Node B": False}
    assert "answer_text" not in events[0]["payload"]
    assert b"never queued" not in req["body"] and _KG_QUERY.encode() not in req["body"]
