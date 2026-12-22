# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.40 W40-A — cross-prefix KG binding self-heal.

The helper under test is ``install.py::_self_heal_kg_bindings_on_update``.
v0.2.23 B1 introduced a case-insensitive self-heal for binding rows that
differ only in casing from a live Weaviate class. v0.2.40 extends it
with a SECOND pass: when a binding row's ``collection_name`` is GENUINELY
MISSING from Weaviate (and has no case-sibling), probe for
``*_KnowledgeGraph`` / ``*_Development`` classes with non-zero row count
and auto-adopt the populated class when exactly one candidate matches.

Test coverage:

  * T1 — fresh install (no Weaviate collections) → second-pass no-op.
  * T2 — canonical-prefix user (collection exists at advertised name) →
    no change (first pass handles exact-match; second pass short-circuits).
  * T3 — VCO_dev shape: shared binding advertises
    ``VibeCodedOrchestrator_KnowledgeGraph`` (missing in Weaviate) while
    ``VCODev_KnowledgeGraph`` is populated → second pass adopts to
    ``VCODev_KnowledgeGraph`` and tags ``manual_override=v0.2.40-prefix-adopt``.
  * T4 — two populated candidates → ``multi_candidate_prefix_adopt``
    deferral, no auto-pick, binding row unchanged.
  * T5 — idempotency: running the function twice after adoption is a
    no-op on the second call.
  * T6 — ``_Development`` sibling: a binding row with ``_Development``
    suffix follows the same second-pass logic.
  * T7 — Weaviate aggregate transient error for a candidate: the row
    is left un-aligned (never adopted with unknown count).
  * T8 — unknown suffix on advertised name (not ``_KnowledgeGraph`` /
    ``_Development``) → no adoption, no deferral.

The stub Weaviate adds POST ``/v1/graphql`` support to the schema-stub
pattern used by ``test_install_self_heal_kg_bindings.py``: it responds
to the GraphQL Aggregate query the helper issues with a fixed row count
per class. The schema-listing GET handler is preserved so the existing
case-rebind path still works through the same fixture.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.common.launcher_db_fixture import (  # noqa: E402
    connect,
    create_empty_launcher_db,
)
import install  # noqa: E402
from vco_lib.deferral_report import DeferralReport  # noqa: E402
from tests.common.scratch_dirs import (  # noqa: E402
    scratch_state_dir as _scratch_state_dir,
)


# ─── Stub Weaviate HTTP server (schema + aggregate) ──────────────────────


class _StubHandler(http.server.BaseHTTPRequestHandler):
    """Stub Weaviate handler.

    Supports:
      * ``GET /v1/schema`` → returns ``self.__class__.schema``.
      * ``POST /v1/graphql`` → parses the Aggregate query, returns a
        ``{"data":{"Aggregate":{<class>: [{"meta":{"count": N}}]}}}``
        body using ``self.__class__.counts`` (default 0 per class).
      * ``POST /v1/graphql`` with ``self.__class__.aggregate_fail_for``
        set to a class name → returns 500 to simulate transient failure
        for that one class.
    """

    schema: dict = {"classes": []}
    counts: dict = {}
    aggregate_fail_for: str = ""

    # Regex to extract the class name out of the Aggregate query body.
    # Match `{ Aggregate { Foo { meta { count } } } }` and capture `Foo`.
    _AGG_RE = re.compile(r"Aggregate\s*\{\s*([A-Za-z0-9_]+)\s*\{")

    def do_GET(self):  # noqa: N802
        if self.path == "/v1/schema":
            body = json.dumps(self.__class__.schema).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):  # noqa: N802
        if self.path != "/v1/graphql":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            payload = {}
        query = payload.get("query") or ""
        m = self._AGG_RE.search(query)
        class_name = m.group(1) if m else ""
        if (
            class_name
            and class_name == self.__class__.aggregate_fail_for
        ):
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": "simulated transient failure"}')
            return
        count = int(self.__class__.counts.get(class_name, 0))
        body = json.dumps(
            {"data": {"Aggregate": {class_name: [{"meta": {"count": count}}]}}}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args, **kwargs):
        # Silence per-request stderr noise.
        pass


def _start_stub_weaviate(
    classes: list[str],
    counts: dict | None = None,
    aggregate_fail_for: str = "",
) -> tuple[http.server.HTTPServer, int]:
    """Start a stub Weaviate exposing the given class list + counts."""
    _StubHandler.schema = {
        "classes": [{"class": name} for name in classes]
    }
    _StubHandler.counts = dict(counts or {})
    _StubHandler.aggregate_fail_for = aggregate_fail_for
    server = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Sanity-poll: confirm the listener is up before the test sends.
    deadline = time.time() + 2.0
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    return server, port


# ─── launcher.db helpers ──────────────────────────────────────────────────


_INSERT_BINDING_SQL = (
    "INSERT INTO project_kg_bindings "
    "(project_id, role, collection_name, "
    "embedding_dim, kg_dir_path, weaviate_url, config_json, "
    "updated_at) VALUES (?, ?, ?, NULL, NULL, NULL, ?, ?)"
)


def _build_launcher_db(
    db_path: Path,
    rows: list[tuple[str, str, str, str]],
) -> None:
    """Create launcher.db (REAL schema) with project_kg_bindings seeded.

    Each row is ``(project_id, role, collection_name, config_json)``.
    Use ``"{}"`` when no prior config_json is set. ``role`` must satisfy the
    real table's CHECK — ``primary`` | ``shared`` | ``archive``.
    """
    create_empty_launcher_db(db_path)
    conn = connect(db_path)
    try:
        now = int(time.time() * 1000)
        for project_id, role, collection_name, config_json in rows:
            conn.execute(
                _INSERT_BINDING_SQL,
                (project_id, role, collection_name, config_json, now),
            )
        conn.commit()
    finally:
        conn.close()


def _read_bindings(
    db_path: Path,
) -> list[tuple[str, str, str, str]]:
    """Return ``(project_id, role, collection_name, config_json)`` rows."""
    conn = connect(db_path)
    try:
        cur = conn.execute(
            "SELECT project_id, role, collection_name, config_json "
            "FROM project_kg_bindings ORDER BY project_id, role"
        )
        return list(cur.fetchall())
    finally:
        conn.close()


# ─── Tests ───────────────────────────────────────────────────────────────


class CrossPrefixSelfHealTests(unittest.TestCase):
    """v0.2.40 W40-A — second-pass cross-prefix adoption."""

    def setUp(self):
        self._tmp = _scratch_state_dir("cross_prefix")
        self._db_path = self._tmp / "launcher.db"
        self._env_patch = mock.patch.dict(
            os.environ, {"VCT_STATE_DIR": str(self._tmp)}, clear=False
        )
        self._env_patch.start()
        self._server = None
        self._port = None

    def tearDown(self):
        self._env_patch.stop()
        if self._server is not None:
            self._server.shutdown()
            self._server = None
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)
        # WEAVIATE_URL / WEAVIATE_PORT set by the test are restored by
        # `self._env_patch.stop()` above (mock.patch.dict restores the exact prior
        # env). The old `os.environ.pop` here REMOVED the suite pin and let every
        # later test resolve a live backend (v0.2.102 W6-B2 last round).

    def _set_weaviate_url(self, port: int) -> None:
        os.environ["WEAVIATE_URL"] = f"http://127.0.0.1:{port}"

    # ── T1 ───────────────────────────────────────────────────────────
    def test_t1_fresh_install_no_weaviate_classes_second_pass_noop(self):
        """No classes in Weaviate at all → second pass finds zero
        candidates per binding → no adoption, no deferral."""
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "primary", "MyOrch_KnowledgeGraph", "{}"),
                ("p1", "shared", "VibeCodedOrchestrator_KnowledgeGraph", "{}"),
            ],
        )
        # Empty schema → no candidates.
        self._server, self._port = _start_stub_weaviate(classes=[])
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        # Bindings unchanged.
        bindings = _read_bindings(self._db_path)
        coll_names = {(pid, role): coll for (pid, role, coll, _cfg) in bindings}
        self.assertEqual(
            coll_names[("p1", "primary")], "MyOrch_KnowledgeGraph"
        )
        self.assertEqual(
            coll_names[("p1", "shared")],
            "VibeCodedOrchestrator_KnowledgeGraph",
        )
        ids = [e.condition_id for e in report.entries]
        self.assertNotIn("kg_binding_self_healed", ids)
        self.assertNotIn("multi_candidate_prefix_adopt", ids)

    # ── T2 ───────────────────────────────────────────────────────────
    def test_t2_canonical_prefix_user_no_op(self):
        """Binding row's advertised collection exists exactly in
        Weaviate → exact-match path skips, second pass never fires."""
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "shared", "VibeCodedTools_KnowledgeGraph", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VibeCodedTools_KnowledgeGraph"],
            counts={"VibeCodedTools_KnowledgeGraph": 500},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        bindings = _read_bindings(self._db_path)
        self.assertEqual(
            [(pid, role, coll) for (pid, role, coll, _cfg) in bindings],
            [("p1", "shared", "VibeCodedTools_KnowledgeGraph")],
        )
        ids = [e.condition_id for e in report.entries]
        self.assertNotIn("kg_binding_self_healed", ids)
        self.assertNotIn("multi_candidate_prefix_adopt", ids)

    # ── T3 (key) ─────────────────────────────────────────────────────
    def test_t3_vco_dev_state_adopts_populated_prefix(self):
        """VCO_dev's broken state:
            primary binding = VCODev_KnowledgeGraph (manual_override:v0.2.29-cleanup)
            shared  binding = VibeCodedOrchestrator_KnowledgeGraph
                              (manual_override:v0.2.28-recovery, MISSING in Weaviate)
            Weaviate holds  : VCODev_KnowledgeGraph (1033 objects)
        Expected: shared binding rebound to VCODev_KnowledgeGraph,
        config_json tagged with v0.2.40-prefix-adopt.
        """
        _build_launcher_db(
            self._db_path,
            rows=[
                (
                    "orchestrator-root", "primary",
                    "VCODev_KnowledgeGraph",
                    json.dumps({"manual_override": "v0.2.29-cleanup"}),
                ),
                (
                    "orchestrator-root", "shared",
                    "VibeCodedOrchestrator_KnowledgeGraph",
                    json.dumps({"manual_override": "v0.2.28-recovery"}),
                ),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_KnowledgeGraph"],
            counts={"VCODev_KnowledgeGraph": 1033},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        # Shared binding now points at VCODev_KnowledgeGraph (the
        # populated class); primary binding unchanged.
        bindings = _read_bindings(self._db_path)
        by_role = {
            (pid, role): (coll, cfg)
            for (pid, role, coll, cfg) in bindings
        }
        primary_coll, primary_cfg = by_role[("orchestrator-root", "primary")]
        shared_coll, shared_cfg = by_role[("orchestrator-root", "shared")]

        self.assertEqual(primary_coll, "VCODev_KnowledgeGraph",
                         "primary row must not be touched")
        primary_cfg_parsed = json.loads(primary_cfg)
        self.assertEqual(
            primary_cfg_parsed.get("manual_override"),
            "v0.2.29-cleanup",
            "primary's manual_override sentinel must be preserved",
        )

        self.assertEqual(
            shared_coll, "VCODev_KnowledgeGraph",
            "shared row should be adopted to the populated class",
        )
        shared_cfg_parsed = json.loads(shared_cfg)
        self.assertEqual(
            shared_cfg_parsed.get("manual_override"),
            "v0.2.40-prefix-adopt",
            "shared row's manual_override should be updated to v0.2.40 tag",
        )

        # Deferral entry mentions the adoption.
        entries = report.entries
        ids = [e.condition_id for e in entries]
        self.assertIn("kg_binding_self_healed", ids)
        healed = next(e for e in entries
                      if e.condition_id == "kg_binding_self_healed")
        self.assertIn("VCODev_KnowledgeGraph", healed.detected)
        self.assertIn("VibeCodedOrchestrator_KnowledgeGraph", healed.detected)
        self.assertIn("1033", healed.detected)  # row count surfaced
        self.assertNotIn("multi_candidate_prefix_adopt", ids)

    # ── T4 (key) ─────────────────────────────────────────────────────
    def test_t4_multi_candidate_emits_deferral_no_auto_pick(self):
        """Two populated candidates with the same suffix → deferral
        entry, binding row unchanged."""
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "shared",
                 "VibeCodedOrchestrator_KnowledgeGraph", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=[
                "VCODev_KnowledgeGraph",
                "OtherProj_KnowledgeGraph",
            ],
            counts={
                "VCODev_KnowledgeGraph": 1033,
                "OtherProj_KnowledgeGraph": 442,
            },
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        # Binding row unchanged.
        bindings = _read_bindings(self._db_path)
        self.assertEqual(
            [(pid, role, coll) for (pid, role, coll, _cfg) in bindings],
            [("p1", "shared", "VibeCodedOrchestrator_KnowledgeGraph")],
        )

        # Deferral entry emitted for ambiguity.
        entries = report.entries
        ids = [e.condition_id for e in entries]
        self.assertIn("multi_candidate_prefix_adopt", ids)
        multi = next(e for e in entries
                     if e.condition_id == "multi_candidate_prefix_adopt")
        # Both candidates and their row counts must be listed.
        self.assertIn("VCODev_KnowledgeGraph", multi.detected)
        self.assertIn("OtherProj_KnowledgeGraph", multi.detected)
        self.assertIn("1033", multi.detected)
        self.assertIn("442", multi.detected)
        # Sorted by row count descending — VCODev listed first.
        self.assertLess(
            multi.detected.index("VCODev_KnowledgeGraph"),
            multi.detected.index("OtherProj_KnowledgeGraph"),
        )
        # command_to_apply contains SQL for both alternatives, marked
        # with the v0.2.40 sentinel.
        self.assertIn("UPDATE project_kg_bindings", multi.command_to_apply)
        self.assertIn("v0.2.40-prefix-adopt", multi.command_to_apply)
        # Severity is warning (not info) — user must intervene.
        self.assertEqual(multi.severity, "warning")
        # The kg_binding_self_healed entry must NOT be emitted in
        # multi-only mode (there were no actual heals to report).
        self.assertNotIn("kg_binding_self_healed", ids)

    def test_t4b_every_printed_pick_records_the_prefix_adopt_sentinel(
            self):
        """A printed command is shipped code: run exactly as printed, each
        alternative has to record the pick on the row. This stanza had the
        same ``coalesce(config_json, '{}')`` base as the ambiguity ask's: on
        a row whose ``config_json`` is the JSON text ``null`` it changed the
        collection and wrote no sentinel, so the automated heal was not
        stopped and the entry returned on every update.

        MUTATION: put ``coalesce(config_json, '{{}}')`` back in this stanza —
        red on every row except the SQL-NULL one.
        """
        _build_launcher_db(
            self._db_path,
            rows=[("p1", "shared", "VibeCodedOrchestrator_KnowledgeGraph", "{}")],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_KnowledgeGraph", "OtherProj_KnowledgeGraph"],
            counts={"VCODev_KnowledgeGraph": 1033, "OtherProj_KnowledgeGraph": 442},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        multi = next(e for e in report.entries
                     if e.condition_id == "multi_candidate_prefix_adopt")
        statements = re.findall(
            r"UPDATE project_kg_bindings .*?;", multi.command_to_apply)
        self.assertEqual(len(statements), 2, multi.command_to_apply)
        shapes = {
            "sql null": None,
            "json null": "null",
            "empty text": "",
            "a list": "[]",
            "an object carrying another key": '{"evidence_repoint": {"from": "X"}}',
        }
        for label, value in shapes.items():
            for statement in statements:
                with self.subTest(shape=label, pick=statement[:70]):
                    db = sqlite3.connect(":memory:")
                    self.addCleanup(db.close)
                    db.execute(
                        "CREATE TABLE project_kg_bindings (project_id TEXT, "
                        "role TEXT, collection_name TEXT, config_json TEXT, "
                        "updated_at INTEGER)")
                    db.execute(
                        "INSERT INTO project_kg_bindings VALUES "
                        "('p1', 'shared', 'Old_KnowledgeGraph', ?, 0)", (value,))
                    db.executescript(statement)
                    name, config_json, _ = db.execute(
                        "SELECT collection_name, config_json, updated_at "
                        "FROM project_kg_bindings").fetchone()
                    config = json.loads(config_json)
                    self.assertEqual(
                        config.get("manual_override"), "v0.2.40-prefix-adopt")
                    expected_other = ({"from": "X"}
                                      if label == "an object carrying another key"
                                      else None)
                    self.assertEqual(config.get("evidence_repoint"), expected_other)
                    picked = re.search(r"collection_name = '([^']+)'", statement)
                    assert picked is not None, statement
                    self.assertEqual(name, picked.group(1))

    # ── T5 (key) ─────────────────────────────────────────────────────
    def test_t5_idempotency_second_run_is_noop(self):
        """After adoption, a second run finds the new collection
        already exists (exact match) and short-circuits — no further
        adoption, no new deferral."""
        _build_launcher_db(
            self._db_path,
            rows=[
                ("orchestrator-root", "shared",
                 "VibeCodedOrchestrator_KnowledgeGraph",
                 json.dumps({"manual_override": "v0.2.28-recovery"})),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_KnowledgeGraph"],
            counts={"VCODev_KnowledgeGraph": 1033},
        )
        self._set_weaviate_url(self._port)

        # First run: adopts.
        report1 = DeferralReport()
        install._self_heal_kg_bindings_on_update(report1)
        bindings_after = _read_bindings(self._db_path)
        self.assertEqual(
            bindings_after[0][2], "VCODev_KnowledgeGraph",
            "first run must adopt the populated class",
        )
        ids1 = [e.condition_id for e in report1.entries]
        self.assertIn("kg_binding_self_healed", ids1)

        # Second run: collection_name now equals a live class — no-op.
        report2 = DeferralReport()
        install._self_heal_kg_bindings_on_update(report2)
        bindings_after_2 = _read_bindings(self._db_path)
        self.assertEqual(
            bindings_after_2[0][2], "VCODev_KnowledgeGraph",
            "second run must not change the collection_name",
        )
        # Config still tagged with v0.2.40 sentinel from the first run.
        cfg = json.loads(bindings_after_2[0][3])
        self.assertEqual(
            cfg.get("manual_override"), "v0.2.40-prefix-adopt",
        )
        ids2 = [e.condition_id for e in report2.entries]
        self.assertNotIn(
            "kg_binding_self_healed", ids2,
            "second run must NOT emit a heal-completed entry",
        )
        self.assertNotIn("multi_candidate_prefix_adopt", ids2)

    # ── T6 ───────────────────────────────────────────────────────────
    def test_t6_development_suffix_adoption(self):
        """The same logic applies to ``_Development`` collections.

        The role is ``archive``: that is what production binds a
        ``_Development`` collection under (see the ``_ROLE_LEVEL`` mapping in
        ``vco_lib.kg_binding_heal``, "role=archive → read (Development)"),
        and it is one of the three values the real table's CHECK admits. The
        pre-migration fixture used ``"dev"``, a role production cannot write.
        Nothing about the property under test changes: the adopt pass selects
        bindings ROLE-UNFILTERED and keys on the collection-name suffix.
        """
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "archive",
                 "VibeCodedOrchestrator_Development", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_Development"],
            counts={"VCODev_Development": 419},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        bindings = _read_bindings(self._db_path)
        self.assertEqual(bindings[0][2], "VCODev_Development")
        cfg = json.loads(bindings[0][3])
        self.assertEqual(
            cfg.get("manual_override"), "v0.2.40-prefix-adopt"
        )
        entries = report.entries
        healed = next(e for e in entries
                      if e.condition_id == "kg_binding_self_healed")
        self.assertIn("VCODev_Development", healed.detected)
        self.assertIn("419", healed.detected)

    # ── T7 ───────────────────────────────────────────────────────────
    def test_t7_transient_aggregate_failure_skips_candidate(self):
        """If the Aggregate query for a candidate returns 500, the
        candidate is treated as unknown count and skipped — never
        adopted blindly. With ONE candidate that fails, no adoption
        happens; the row stays put.
        """
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "shared",
                 "VibeCodedOrchestrator_KnowledgeGraph", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_KnowledgeGraph"],
            counts={"VCODev_KnowledgeGraph": 1033},
            aggregate_fail_for="VCODev_KnowledgeGraph",
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        # Binding row unchanged — never adopt blindly on unknown count.
        bindings = _read_bindings(self._db_path)
        self.assertEqual(
            bindings[0][2], "VibeCodedOrchestrator_KnowledgeGraph",
            "must not adopt when Weaviate Aggregate fails",
        )
        ids = [e.condition_id for e in report.entries]
        self.assertNotIn("kg_binding_self_healed", ids)
        self.assertNotIn("multi_candidate_prefix_adopt", ids)

    # ── T8 ───────────────────────────────────────────────────────────
    def test_t8_unknown_suffix_no_adoption(self):
        """Binding rows whose advertised name doesn't end in
        ``_KnowledgeGraph`` / ``_Development`` are left alone — the
        helper doesn't second-guess arbitrary user-set conventions.
        """
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "shared", "MysteryClassNoSuffix", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_KnowledgeGraph"],
            counts={"VCODev_KnowledgeGraph": 1033},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        bindings = _read_bindings(self._db_path)
        self.assertEqual(bindings[0][2], "MysteryClassNoSuffix")
        ids = [e.condition_id for e in report.entries]
        self.assertNotIn("kg_binding_self_healed", ids)
        self.assertNotIn("multi_candidate_prefix_adopt", ids)

    # ── T9 ───────────────────────────────────────────────────────────
    def test_t9_zero_populated_candidates_is_noop(self):
        """If candidate classes exist with the matching suffix but
        all have row_count == 0, no adoption happens (an empty class
        carries no signal that it's the right destination)."""
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "shared",
                 "VibeCodedOrchestrator_KnowledgeGraph", "{}"),
            ],
        )
        # VCODev_KnowledgeGraph exists but is EMPTY.
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_KnowledgeGraph"],
            counts={"VCODev_KnowledgeGraph": 0},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        bindings = _read_bindings(self._db_path)
        self.assertEqual(
            bindings[0][2], "VibeCodedOrchestrator_KnowledgeGraph"
        )
        ids = [e.condition_id for e in report.entries]
        self.assertNotIn("kg_binding_self_healed", ids)
        self.assertNotIn("multi_candidate_prefix_adopt", ids)

    # ── T9b (v0.2.95 F3, adjacent site) ──────────────────────────────
    def test_t9b_a_fixture_shaped_candidate_is_never_adopted(self):
        """A populated sibling whose project stem is one of VCO's test-fixture
        names is NOT an adoption target.

        `fixture_class_guard` refuses every write to such a class, so adopting
        it would point the binding at a collection each later write bounces off
        — the same defect `kg_binding_doctor._unbindable_fixture_class` closes
        on the evidence surface. Without the guard this class is the lone
        populated candidate and the pass adopts it.
        """
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "shared",
                 "VibeCodedOrchestrator_KnowledgeGraph", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["Alpha_KnowledgeGraph"],
            counts={"Alpha_KnowledgeGraph": 70},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        bindings = _read_bindings(self._db_path)
        self.assertEqual(
            bindings[0][2], "VibeCodedOrchestrator_KnowledgeGraph",
            "must not adopt a class VCO's own write guard refuses",
        )
        ids = [e.condition_id for e in report.entries]
        self.assertNotIn("kg_binding_self_healed", ids)

    def test_t9c_an_ordinary_candidate_is_still_adopted(self):
        """The leave-alone leg's twin: the guard must not have turned the
        whole pass off."""
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p1", "shared",
                 "VibeCodedOrchestrator_KnowledgeGraph", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["VCODev_KnowledgeGraph"],
            counts={"VCODev_KnowledgeGraph": 70},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        self.assertEqual(
            _read_bindings(self._db_path)[0][2], "VCODev_KnowledgeGraph",
        )

    # ── T10 (v0.2.92 D18) ────────────────────────────────────────────
    def test_t10_primary_role_ghost_binding_is_adopted(self):
        """D18 (KNOWN_ISSUES v0.2.92): a project renamed OUTSIDE VCO's
        rename tool can leave the PRIMARY binding pointing at the
        pre-rename ("ghost") class while a populated class lives under
        the new prefix. The adopt pass selects ``project_kg_bindings``
        with NO role filter, so a primary-row ghost is healed exactly
        like the shared rows every other test in this class exercises.

        This test pins PRIMARY coverage on purpose: every other adopt
        test uses the ``shared`` role, so a future role filter would
        keep the whole file green while silently reintroducing D18.
        Run through ``install._self_heal_kg_bindings_on_update`` (the
        production entry point) so the fix is proven WIRED, not merely
        present in the helper.
        """
        _build_launcher_db(
            self._db_path,
            rows=[
                ("p-d18", "primary", "GhostName_KnowledgeGraph", "{}"),
            ],
        )
        self._server, self._port = _start_stub_weaviate(
            classes=["RealName_KnowledgeGraph"],
            counts={"RealName_KnowledgeGraph": 421},
        )
        self._set_weaviate_url(self._port)

        report = DeferralReport()
        install._self_heal_kg_bindings_on_update(report)

        # Primary binding rebound to the populated class, tagged.
        bindings = _read_bindings(self._db_path)
        self.assertEqual(
            [(pid, role, coll) for (pid, role, coll, _cfg) in bindings],
            [("p-d18", "primary", "RealName_KnowledgeGraph")],
        )
        cfg = json.loads(bindings[0][3])
        self.assertEqual(
            cfg.get("manual_override"), "v0.2.40-prefix-adopt"
        )

        # Informational deferral names the adoption.
        entries = report.entries
        ids = [e.condition_id for e in entries]
        self.assertIn("kg_binding_self_healed", ids)
        healed = next(
            e for e in entries
            if e.condition_id == "kg_binding_self_healed"
        )
        self.assertIn("RealName_KnowledgeGraph", healed.detected)
        self.assertIn("GhostName_KnowledgeGraph", healed.detected)
        self.assertIn("role=primary", healed.detected)
        self.assertIn("421", healed.detected)  # row count surfaced
        self.assertNotIn("multi_candidate_prefix_adopt", ids)


# ─── Direct helper tests for _prefix_adopt_kg_bindings_pass ─────────────


class PrefixAdoptHelperTests(unittest.TestCase):
    """Direct tests on the extracted ``_prefix_adopt_kg_bindings_pass``
    helper, with a synthetic Weaviate URL routed at the stub. These
    pin the contract independently of the surrounding self-heal
    orchestration so a refactor of the outer function can't silently
    revert the contract.
    """

    def setUp(self):
        self._server, self._port = _start_stub_weaviate(
            classes=["Foo_KnowledgeGraph", "Bar_KnowledgeGraph"],
            counts={"Foo_KnowledgeGraph": 10, "Bar_KnowledgeGraph": 20},
        )
        self._weaviate_url = f"http://127.0.0.1:{self._port}"
        # A file-backed DB, not ``:memory:``: the real schema is produced by
        # APPLYING the shipped migration files, which needs a path. The helper
        # under test takes a cursor, so this is otherwise equivalent.
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._conn = connect(
            create_empty_launcher_db(Path(self._tmp.name) / "launcher.db")
        )
        self._cur = self._conn.cursor()

    def tearDown(self):
        self._conn.close()
        if self._server is not None:
            self._server.shutdown()
            self._server = None

    def _insert(self, project_id, role, collection_name, config_json="{}"):
        self._cur.execute(
            _INSERT_BINDING_SQL,
            (project_id, role, collection_name, config_json,
             int(time.time() * 1000)),
        )

    def test_helper_returns_adopts_and_multi_candidates_keys(self):
        """Contract: the helper always returns a dict with both
        ``adopts`` and ``multi_candidates`` keys (lists, possibly empty).
        """
        existing = {"Foo_KnowledgeGraph", "Bar_KnowledgeGraph"}
        result = install._prefix_adopt_kg_bindings_pass(
            self._cur,
            existing_classes=existing,
            existing_by_lower={n.lower(): n for n in existing},
            weaviate_url=self._weaviate_url,
        )
        self.assertIn("adopts", result)
        self.assertIn("multi_candidates", result)
        self.assertIsInstance(result["adopts"], list)
        self.assertIsInstance(result["multi_candidates"], list)

    def test_helper_preserves_other_config_json_keys(self):
        """When adopting, the helper must NOT clobber unrelated keys
        in ``config_json`` — only set/overwrite ``manual_override``."""
        self._insert(
            "p1", "shared", "Missing_KnowledgeGraph",
            config_json=json.dumps({
                "owner": "user-7",
                "audit_trail": ["created v0.2.10"],
            }),
        )
        # Stub has only Foo_KnowledgeGraph at row count 10 here — but
        # we need EXACTLY one candidate. Use a different stub config:
        self._server.shutdown()
        self._server, self._port = _start_stub_weaviate(
            classes=["Solo_KnowledgeGraph"],
            counts={"Solo_KnowledgeGraph": 7},
        )
        self._weaviate_url = f"http://127.0.0.1:{self._port}"

        existing = {"Solo_KnowledgeGraph"}
        install._prefix_adopt_kg_bindings_pass(
            self._cur,
            existing_classes=existing,
            existing_by_lower={n.lower(): n for n in existing},
            weaviate_url=self._weaviate_url,
        )

        self._cur.execute(
            "SELECT collection_name, config_json "
            "FROM project_kg_bindings WHERE project_id = ? AND role = ?",
            ("p1", "shared"),
        )
        coll, cfg_str = self._cur.fetchone()
        self.assertEqual(coll, "Solo_KnowledgeGraph")
        cfg = json.loads(cfg_str)
        # Pre-existing keys preserved.
        self.assertEqual(cfg.get("owner"), "user-7")
        self.assertEqual(cfg.get("audit_trail"), ["created v0.2.10"])
        # v0.2.40 sentinel applied.
        self.assertEqual(
            cfg.get("manual_override"), "v0.2.40-prefix-adopt"
        )


if __name__ == "__main__":
    unittest.main()
