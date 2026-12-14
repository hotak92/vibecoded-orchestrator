# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — consented telemetry is really uploaded, end to end.

The client (VCThelpers/telemetry) and the deployed /telemetry edge function
(launcher/supabase/functions/telemetry/index.ts) are two languages in two
places, so the contract between them is pinned here by READING the server
file, not by copying its constants:

  * every event type a client can queue is in the function's
    KNOWN_EVENT_TYPES, and has a consent category (collector.EVENT_CATEGORY);
  * the uploader's byte / count caps stay below the function's;
  * a queued event carries the envelope the function requires
    (machine_hash) — the RL writer's events included;
  * a real batch, posted through upload_pending to a local stand-in for the
    function, satisfies isValidEvent's rules (and the timestamptz column).

Plus the uploader decisions: rejected > 0 is a warning, byte-capped
batching, an oversized event is removed, 413, 404, withdrawn consent, the
one-shot main().

All tests isolate HOME so nothing touches ~/.vibecoded/.
"""
from __future__ import annotations

import datetime as _dt
import http.server
import importlib
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = REPO_ROOT / "claude_mcp_servers"
for _p in (str(REPO_ROOT), str(MCP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

INDEX_TS = REPO_ROOT / "launcher" / "supabase" / "functions" / "telemetry" / "index.ts"
COLLECTOR_PY = REPO_ROOT / "VCThelpers" / "telemetry" / "collector.py"

# The fields one wire event may carry (uploader._wire_event): the queue's
# created_at + the TelemetryEvent envelope + the payload. Nothing else.
_WIRE_KEYS = {
    "event_type", "created_at", "timestamp", "machine_hash",
    "orchestrator_version", "os_name", "os_version", "python_version", "payload",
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
    if not isinstance(e.get("machine_hash"), str):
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


def _write_consent(t, **flags) -> None:
    consent = t.consent._default_consent(accept_optin=False)
    consent.update(flags)
    t.consent.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    t.consent.CONFIG_FILE.write_text(json.dumps(consent), encoding="utf-8")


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


def _writer_citation(monkeypatch):
    """Queue one rl_citations event through the REAL RL writer path."""
    from claude_mcp_servers.rl_client import telemetry_writer

    monkeypatch.setenv("RL_LOCAL_LOGGING_DISABLED", "true")  # no hub write
    writer = telemetry_writer.RLTelemetryWriter(
        project="demo", embedding_source="qwen3", embedding_dim=3,
        embedding_model="qwen3-embedding", hub_post_fn=lambda envelope: True,
    )
    writer.log_citations(
        task_id="t-1", task_type="kg",
        citations={"Node A": True, "Node B": False},
        cosine_sims={"Node A": 0.91, "Node B": 0.12},
        session_id="s-1",
        answer_chunk_embs=[[0.1, 0.2, 0.3]], answer_chunk_hashes=["abc123"],
    )
    return telemetry_writer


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
    assert "KNOWN_EVENT_TYPES.has(e.event_type)" in body


def test_client_caps_stay_below_the_server_caps():
    from VCThelpers.telemetry import uploader

    assert uploader.MAX_BATCH_BYTES < _server_int("MAX_BODY_BYTES")
    assert uploader.BATCH_SIZE <= _server_int("MAX_EVENTS_PER_BATCH")


# ── envelope ─────────────────────────────────────────────────────────────


def test_writer_queued_event_carries_the_envelope(tele, monkeypatch):
    """RED before v0.2.111: the writer queued the bare payload, which the
    function drops (no machine_hash)."""
    _write_consent(tele, rl_data=True)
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


def test_writer_without_consent_queues_nothing(tele, monkeypatch):
    _write_consent(tele, rl_data=False)
    _writer_citation(monkeypatch)
    assert tele.q.count_total() == 0


# ── upload decisions ─────────────────────────────────────────────────────


def test_partial_rejection_is_a_warning_with_counts_and_is_not_retried(tele, caplog):
    tele.collector.enqueue_event("session_start", {"n": 1})
    tele.collector.enqueue_event("session_start", {"n": 2})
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
    tele.collector.enqueue_event("session_start", {"n": 1})
    stub, _ = _posts([_ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        result = tele.uploader.upload_pending()
    assert result.uploaded_count == 1
    assert result.rejected_count == 0
    assert result.warning is None


def _one_wire_len(t) -> int:
    row = t.q.pending_events(limit=1)[0]
    return len(json.dumps(t.uploader._wire_event(row), separators=(",", ":"), default=str).encode())


def test_batches_are_packed_under_the_byte_cap(tele):
    for i in range(3):
        tele.collector.enqueue_event("session_start", {"blob": "x" * 500, "i": i})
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
    tele.collector.enqueue_event("session_start", {"blob": "x" * 5000})
    tele.collector.enqueue_event("session_start", {"small": True})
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


def test_413_halves_the_batch_and_leaves_the_rest_queued(tele):
    tele.collector.enqueue_event("session_start", {"i": 0})
    tele.collector.enqueue_event("session_start", {"i": 1})
    stub, bodies = _posts([(413, b'{"ok":false,"error":"body_too_large"}', {}), _ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        result = tele.uploader.upload_pending()

    assert [len(b["events"]) for b in bodies] == [2, 1]
    assert result.uploaded_count == 1
    assert result.attempts == 2
    assert tele.q.count_pending() == 1


def test_413_on_a_single_event_removes_it_with_a_warning(tele, caplog):
    tele.collector.enqueue_event("session_start", {"i": 0})
    stub, _ = _posts([(413, b'{"ok":false,"error":"body_too_large"}', {})])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()

    assert result.dropped_count == 1
    assert result.error is None
    assert result.warning == "payload_too_large: removed 1 event"
    assert tele.q.count_total() == 0
    assert any("too large (413" in r.getMessage() for r in caplog.records)


def test_404_parks_the_wire_events_in_the_pending_file(tele):
    tele.collector.enqueue_event("session_start", {"i": 0})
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
    tele.q.enqueue("rl_retrieval", {"nodes": [], "project": "old"})
    _write_consent(tele, rl_data=True)
    with mock.patch.object(tele.uploader, "_post_json",
                           side_effect=AssertionError("must not POST an envelope-less row")), \
         caplog.at_level(logging.WARNING, logger=tele.uploader.__name__):
        result = tele.uploader.upload_pending()

    assert result.dropped_count == 1
    assert tele.q.count_total() == 0
    assert any("no telemetry envelope" in r.getMessage() for r in caplog.records)


def test_withdrawn_consent_removes_queued_events_unsent(tele):
    _write_consent(tele, rl_data=True)
    tele.collector.enqueue_event("rl_citations", {"citations": {"A": True}})
    _write_consent(tele, rl_data=False)  # the user turned the toggle off
    with mock.patch.object(tele.uploader, "_post_json",
                           side_effect=AssertionError("must not POST withdrawn data")):
        result = tele.uploader.upload_pending()

    assert result.dropped_count == 1
    assert tele.q.count_total() == 0


def test_created_at_is_iso_8601_for_the_timestamptz_column(tele):
    """client_created_at is timestamptz: a bare epoch number fails the whole
    PostgREST insert (500, retried forever). RED before v0.2.111."""
    tele.collector.enqueue_event("session_start", {"i": 0})
    wire = tele.uploader._wire_event(tele.q.pending_events(limit=1)[0])
    parsed = _dt.datetime.fromisoformat(wire["created_at"])
    assert parsed.tzinfo is not None


# ── the one-shot ─────────────────────────────────────────────────────────


def test_main_uploads_the_whole_queue_and_releases_its_lock(tele):
    for i in range(3):
        tele.collector.enqueue_event("session_start", {"i": i})
    stub, bodies = _posts([_ok(accepted=1)] * 3)
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub), \
         mock.patch.object(tele.uploader, "BATCH_SIZE", 1):  # one event per batch
        assert tele.uploader.main() == 0

    assert len(bodies) == 3
    assert tele.q.count_pending() == 0
    assert not (tele.home / ".vibecoded" / "telemetry_upload.lock").exists()


def test_main_skips_while_another_run_holds_the_lock(tele):
    tele.collector.enqueue_event("session_start", {"i": 0})
    lock = tele.home / ".vibecoded" / "telemetry_upload.lock"
    lock.write_text("12345", encoding="ascii")
    with mock.patch.object(tele.uploader, "upload_pending",
                           side_effect=AssertionError("a second run must not upload")):
        assert tele.uploader.main() == 0
    assert lock.exists()  # not ours to remove
    assert tele.q.count_pending() == 1


def test_main_breaks_a_stale_lock(tele):
    lock = tele.home / ".vibecoded" / "telemetry_upload.lock"
    lock.write_text("12345", encoding="ascii")
    old = time.time() - tele.uploader._LOCK_STALE_SECONDS - 5
    os.utime(lock, (old, old))
    tele.collector.enqueue_event("session_start", {"i": 0})
    stub, bodies = _posts([_ok(accepted=1)])
    with mock.patch.object(tele.uploader, "_post_json", side_effect=stub):
        assert tele.uploader.main() == 0
    assert len(bodies) == 1
    assert not lock.exists()


def test_main_stops_on_a_failed_batch_and_still_returns_0(tele):
    tele.collector.enqueue_event("session_start", {"i": 0})
    with mock.patch.object(tele.uploader, "_post_json", return_value=(None, None, None)), \
         mock.patch.object(tele.uploader.time, "sleep"):
        assert tele.uploader.main() == 0
    assert tele.q.count_pending() == 1  # kept for the next run


def test_main_does_nothing_when_the_switch_is_off(tele, monkeypatch):
    monkeypatch.setenv("VCT_TELEMETRY", "false")
    tele.collector.enqueue_event("session_start", {"x": 1})  # ungated helper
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

        _write_consent(tele, rl_data=True)
        _writer_citation(monkeypatch)
        tele.collector.enqueue_event("session_start", {"license_valid": True})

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
    assert [e["event_type"] for e in events] == ["rl_citations", "session_start"]
    for e in events:
        assert _is_valid_event(e, known), e
        assert set(e) == _WIRE_KEYS, set(e) ^ _WIRE_KEYS
        assert isinstance(e["payload"], dict)
        assert _dt.datetime.fromisoformat(e["created_at"]).tzinfo is not None
        assert _dt.datetime.fromisoformat(e["timestamp"]).tzinfo is not None
    assert events[0]["payload"]["citations"] == {"Node A": True, "Node B": False}
    assert "answer_text" not in events[0]["payload"]
