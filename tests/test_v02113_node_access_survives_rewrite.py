# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113 (MCPREAD-04): a node's own access restriction survives a rewrite.

``cross_project_access`` is written by the launcher's KG screen and lives only
on the Weaviate rows. Both writers insert new rows and delete the old ones;
neither copied it, so a private node was readable by every project after its
next edit. In-memory fakes only.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import vco_lib.kg_node_access as kna
from tests.test_v0270_kg_sync_batch_title_collision import (
    _FakeServer,
    _load_sync_module,
    _write,
)
from tests.test_v0273_kg_write_path import (
    _FakeCollection as _McpFakeCollection,
    _FakeObj as _McpFakeObj,
    _patch_server_for_store,
    _store,
)

PROP = kna.ACCESS_PROPERTY
NODE = "knowledge/concepts/private-note.md"


def _rows(*values):
    return [SimpleNamespace(uuid=str(i), properties={} if v == "absent" else {PROP: v})
            for i, v in enumerate(values)]


@pytest.mark.parametrize("values, expected", [
    ((), None),
    (("absent", None), None),
    ((["p1"], ["p1"]), ["p1"]),
    (([],), []),
    ((["*"], ["*"]), ["*"]),
    ((["p1"], None, "absent"), ["p1"]),
    ((["p1", "p2"], ["p2", "p3"]), ["p2"]),
    ((["p1"], ["p2"]), []),
    ((["*"], ["p1"]), ["p1"]),
    (("p1",), []),
])
def test_the_restriction_of_a_node_is_the_strictest_of_its_rows(values, expected):
    assert kna.restriction_of(_rows(*values)) == expected


def test_a_restriction_that_cannot_be_read_stops_the_rewrite():
    def _down():
        raise RuntimeError("connection reset")

    def _undeclared():
        raise RuntimeError(f"no such prop with name '{PROP}' found in class")

    rows = _rows("absent")
    assert kna.carried_restriction(rows, declared={"title"}, refetch=_down) == {}
    assert kna.carried_restriction([], declared=None, refetch=_down) == {}
    assert kna.carried_restriction(rows, declared=None, refetch=_undeclared) == {}
    with pytest.raises(RuntimeError, match="connection reset"):
        kna.carried_restriction(rows, declared=None, refetch=_down)
    with pytest.raises(RuntimeError, match="connection reset"):
        kna.carried_restriction(None, declared={PROP}, refetch=_down)
    assert kna.carried_restriction(
        rows, declared=None, refetch=lambda: _rows([])) == {PROP: []}


# ─── kg-sync ──────────────────────────────────────────────────────────────


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    for key in ("KG_BASE_DIR", "KG_COLLECTION", "DEVELOPMENT_COLLECTION",
                "DUAL_EMBEDDING_ENABLED", "VCT_DISABLE_HUB_RESOLVER"):
        monkeypatch.setenv(key, "placeholder")
    mod = _load_sync_module(tmp_path)
    return mod, _FakeServer(), tmp_path


def _stored(server, coll_name):
    return list(server.client.collections.get(coll_name)._store.values())


@pytest.mark.parametrize("access", [["p1"], [], ["*"]])
def test_an_edited_node_keeps_its_restriction_on_every_row(sync_env, monkeypatch, access):
    mod, server, root = sync_env
    _write(root / NODE, "Private Note", "active", "Body v1.")
    assert mod.sync_node(server, root / NODE)
    for obj in _stored(server, mod.COLLECTION_NAME):
        obj.properties[PROP] = access

    # The new text is stored as two rows (a chunk split on refusal).
    real = mod._embed_node_rows
    monkeypatch.setattr(
        mod, "_embed_node_rows",
        lambda *a, **k: [r for r in real(*a, **k) for _ in range(2)])
    _write(root / NODE, "Private Note", "active", "Body v2, changed.")
    assert mod.sync_node(server, root / NODE).status == mod.OUTCOME_SYNCED

    rows = _stored(server, mod.COLLECTION_NAME)
    assert len(rows) == 2
    assert [r.properties.get(PROP) for r in rows] == [access, access]


def test_an_unrestricted_node_stays_without_the_property(sync_env):
    mod, server, root = sync_env
    for body in ("Body v1.", "Body v2."):
        _write(root / NODE, "Plain Note", "active", body)
        assert mod.sync_node(server, root / NODE).status == mod.OUTCOME_SYNCED
    (row,) = _stored(server, mod.COLLECTION_NAME)
    assert PROP not in row.properties


def test_a_failed_read_of_the_restriction_keeps_the_old_rows(sync_env, monkeypatch):
    mod, server, root = sync_env
    _write(root / NODE, "Private Note", "active", "Body v1.")
    assert mod.sync_node(server, root / NODE)
    before = _stored(server, mod.COLLECTION_NAME)

    def _down(*_a, **_k):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(mod._kg_node_access, "carried_restriction", _down)
    _write(root / NODE, "Private Note", "active", "Body v2.")
    assert mod.sync_node(server, root / NODE).status == mod.OUTCOME_FAILED
    assert _stored(server, mod.COLLECTION_NAME) == before


def test_the_property_is_asked_for_only_where_the_class_declares_it(sync_env):
    mod, _server, _root = sync_env
    assert mod._access_ask({"title", PROP}) == [PROP]
    assert mod._access_ask({"title"}) == []
    assert mod._access_ask(None) == []


def test_a_restriction_on_one_chunk_is_spread_over_the_node():
    updates = []
    coll = SimpleNamespace(data=SimpleNamespace(
        update=lambda uuid, properties: updates.append((uuid, properties))))
    rows = _rows(["p1"], None, ["p1"])
    assert kna.spread_restriction(coll, rows, {PROP: ["p1"]}) == 1
    assert updates == [("1", {PROP: ["p1"]})]
    assert kna.spread_restriction(coll, rows, {}) == 0


def test_an_edited_doc_keeps_its_restriction(sync_env, monkeypatch):
    mod, server, root = sync_env
    doc = root / "docs" / "guide.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Guide\n\nv1\n", encoding="utf-8")
    assert mod.sync_doc(server, doc).status == mod.OUTCOME_SYNCED
    for obj in _stored(server, mod.DEV_COLLECTION_NAME):
        obj.properties[PROP] = []
    doc.write_text("# Guide\n\nv2 changed\n", encoding="utf-8")
    assert mod.sync_doc(server, doc).status == mod.OUTCOME_SYNCED
    rows = _stored(server, mod.DEV_COLLECTION_NAME)
    assert rows and all(r.properties.get(PROP) == [] for r in rows)


# ─── store_knowledge_node ─────────────────────────────────────────────────


@pytest.mark.parametrize("access", [["p1"], [], None])
def test_store_knowledge_node_keeps_the_restriction(monkeypatch, tmp_path, access):
    coll = _McpFakeCollection()
    old = {"title": "Sample Title", "file_path": "knowledge/concepts/sample_a.md"}
    if access is not None:
        old[PROP] = access
    coll.objects.append(_McpFakeObj(dict(old)))
    srv = _patch_server_for_store(monkeypatch, tmp_path, coll)

    assert _store(srv)["success"] is True
    (row,) = coll.objects
    assert row.properties["content"] == "Sample body content."
    if access is None:
        assert PROP not in row.properties
    else:
        assert row.properties[PROP] == access
