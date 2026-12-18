# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — several keys per vendor: which NAMES the gateway uses.

The truth is one JSON document in the launcher DB
(``vco_lib.gateway_vendor_keys``); the gateway reads an export of it through
the same parser, stat-cached (``model_router.vendor_keys``), and the resolver
applies a changed choice on the NEXT request (the live switch). A vendor with
no entry is resolved exactly as before — pinned below against a resolver that
has no plan source at all.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from model_router import vendor_keys as gw_vk
from model_router.secrets import VendorKeyResolver
from model_router.vendor_keys import VendorKeysLoader
from model_router.vendors import Vendor
from tests.common.launcher_db_fixture import make_launcher_db
from vco_lib import gateway_vendor_keys as vk

#: Synthetic values with shapes no real key has, so a leak is unmistakable.
VALUES = {
    "acme_key": "wp9-synthetic-acme-primary-0000",
    "acme_key_2": "wp9-synthetic-acme-second-0000",
    "acme_legacy": "wp9-synthetic-acme-legacy-0000",
}

ACME = Vendor(
    vendor_id="acme",
    display_suffix=" · Acme",
    namespace="claude-acme/",
    upstream="https://api.acme.example",
    secret_keys=("acme_key", "acme_legacy"),
    bare_id_prefixes=("acme-",),
)

TABLE = {"acme": ("acme_key", "acme_legacy"), "zeta": ("zeta_api_key",)}


class _Getter:
    """Answers from ``store``; records every name asked."""

    def __init__(self, store: dict) -> None:
        self.store = store
        self.asked: list[str] = []

    def __call__(self, key, project=None):
        self.asked.append(key)
        if key in self.store:
            return self.store[key]
        raise LookupError(f"no {key}")


class _Plan:
    """A plan source the test edits in place."""

    def __init__(self, plan=None) -> None:
        self.plan = plan
        self.calls = 0

    def __call__(self, vendor_id):
        self.calls += 1
        return self.plan if vendor_id == "acme" else None


def _resolver(getter, plan=None) -> VendorKeyResolver:
    return VendorKeyResolver(project="/p", getter=getter, key_plan=plan)


# ── the module: parser, mutations, names only ────────────────────────────


def test_parse_skips_bad_entries_and_drops_bad_names():
    doc = vk.parse_document({"schema": 1, "vendors": {
        "acme": {"keys": ["acme_key_2", "has space", "acme_key_2", "acme_key"], "fallback": True},
        "BAD ID": {"keys": ["x"]},
        "zeta": {"keys": ["../etc"]},
        "omega": "not an object",
        "beta": {"keys": ["beta_key"], "fallback": "yes"},
    }})
    assert doc.vendors["acme"].keys == ("acme_key_2", "acme_key")
    assert doc.vendors["acme"].fallback is True
    assert "zeta" not in doc.vendors and "BAD ID" not in doc.vendors
    assert "omega" not in doc.vendors
    # Only a literal true allows fallback.
    assert doc.vendors["beta"].fallback is False
    with pytest.raises(vk.VendorKeysError):
        vk.parse_document({"schema": 99, "vendors": {}})
    with pytest.raises(vk.VendorKeysError):
        vk.parse_document([])


def test_set_vendor_refuses_what_nothing_would_read():
    doc = vk.Document()
    with pytest.raises(vk.VendorKeysError, match="unknown vendor"):
        vk.set_vendor(doc, "nope", ["a"], fallback=False, known_vendors=list(TABLE))
    with pytest.raises(vk.VendorKeysError, match="at least one"):
        vk.set_vendor(doc, "acme", [" ", ""], fallback=False, known_vendors=list(TABLE))
    with pytest.raises(vk.VendorKeysError, match="twice"):
        vk.set_vendor(doc, "acme", ["a", "a"], fallback=False, known_vendors=list(TABLE))
    for bad in ("with space", "a/b", ".hidden", "x" * 65):
        with pytest.raises(vk.VendorKeysError, match="not valid") as err:
            vk.set_vendor(doc, "acme", [bad], fallback=False)
        assert bad not in str(err.value)  # never echoed: it may be a value
    new = vk.set_vendor(doc, "acme", ["acme_key_2", "acme_key"], fallback=True)
    assert new.entry("acme") == vk.VendorEntry(("acme_key_2", "acme_key"), True)
    assert vk.clear_vendor(new, "acme").entry("acme") is None


def test_a_value_pasted_into_a_name_field_is_refused_and_not_echoed():
    # Built at runtime so this file carries no literal token shape.
    # Short enough for the name grammar, so the CREDENTIAL guard is what
    # refuses them (``credential_shapes.is_credential_shaped_name``).
    for pasted in ("sk-" + "Ab1" * 10, "AKIA" + "ABCD" * 4, "ghp_" + "a1B2" * 9):
        assert vk.NAME_PATTERN.match(pasted)
        assert vk.valid_name(pasted) is False
        with pytest.raises(vk.VendorKeysError) as err:
            vk.set_vendor(vk.Document(), "acme", [pasted], fallback=False)
        assert pasted not in str(err.value)
    assert vk.valid_name("glm_api_key_2") is True


def test_candidate_names_rule():
    assert vk.candidate_names(("a", "b"), None) == ("a", "b")
    assert vk.candidate_names(("a", "b"), vk.VendorEntry(("b_2", "a"), True)) == ("b_2", "a")
    # Fallback off: the primary only — the same rule the resolver applies.
    assert vk.candidate_names(("a", "b"), vk.VendorEntry(("b_2", "a"), False)) == ("b_2",)
    getter = _Getter({})
    r = _resolver(getter, _Plan((("b_2", "a"), False)))
    r.resolve(ACME)
    assert r.candidate_names(ACME) == vk.candidate_names((), vk.VendorEntry(("b_2", "a"), False))


def test_discover_candidates_and_next_free_name():
    names = vk.discover_candidates(("glm_api_key", "ZAI_KEY"), chosen=("my_work_glm",))
    assert names[:3] == ("glm_api_key", "ZAI_KEY", "my_work_glm")
    assert "glm_api_key_2" in names and "GLM_API_KEY_2" in names
    assert "zai_key_9" in names and "ZAI_KEY_9" in names
    assert "glm_api_key_1" not in names and "glm_api_key_10" not in names
    assert len(names) == len(set(names))
    assert vk.next_free_name(("glm_api_key",), ["glm_api_key", "GLM_API_KEY_2"]) == "glm_api_key_3"
    assert vk.next_free_name((), []) is None


# ── the CLI: round trip, discover, the exported file ─────────────────────


@pytest.fixture
def env(tmp_path, monkeypatch):
    export = tmp_path / "vct" / "model-gateway" / "vendor-keys.json"
    monkeypatch.setenv(vk.VENDOR_KEYS_PATH_ENV, str(export))
    db = tmp_path / "launcher.db"
    make_launcher_db(db)
    return db, export


#: The running gateway's view as the stub answers it (``show``); a test never
#: reaches a real gateway on this machine.
GATEWAY_DOWN = {"ok": False, "reason": "not_running"}


def run_cli(db: Path, *argv: str, probe=None, gateway=None) -> tuple[int, dict]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = vk.main(["--db", str(db), *argv], probe=probe, table=TABLE,
                       gateway=gateway or (lambda: dict(GATEWAY_DOWN)))
    return code, json.loads(out.getvalue())


def test_cli_set_show_clear_round_trip(env):
    db, export = env
    code, out = run_cli(db, "set", "--vendor", "acme", "--keys", "acme_key_2,acme_key", "--fallback")
    assert code == 0 and out["ok"] is True
    assert out["entry"] == {"keys": ["acme_key_2", "acme_key"], "fallback": True}
    assert json.loads(export.read_text())["vendors"]["acme"]["keys"] == ["acme_key_2", "acme_key"]
    if os.name != "nt":
        assert (export.stat().st_mode & 0o777) == 0o600
    assert vk.load(db).entry("acme") == vk.VendorEntry(("acme_key_2", "acme_key"), True)

    code, shown = run_cli(db, "show")
    rows = {r["vendor"]: r for r in shown["vendors"]}
    assert rows["acme"]["candidates"] == ["acme_key_2", "acme_key"]
    assert rows["zeta"]["entry"] is None and rows["zeta"]["candidates"] == ["zeta_api_key"]

    code, out = run_cli(db, "set", "--vendor", "acme", "--keys", "acme_key_2", "--no-fallback")
    assert code == 0 and out["entry"]["fallback"] is False

    code, out = run_cli(db, "clear", "--vendor", "acme")
    assert code == 0 and out["entry"] is None
    assert json.loads(export.read_text())["vendors"] == {}
    assert vk.load(db).entry("acme") is None


def test_cli_refusal_leaves_db_and_file_unchanged(env):
    db, export = env
    assert run_cli(db, "set", "--vendor", "acme", "--keys", "acme_key")[0] == 0
    before = export.read_text()
    code, out = run_cli(db, "set", "--vendor", "acme", "--keys", "bad name")
    assert code == 2 and out["ok"] is False
    code, out = run_cli(db, "set", "--vendor", "unknown", "--keys", "x")
    assert code == 2 and "unknown vendor" in out["error"]
    assert export.read_text() == before
    assert vk.load(db).entry("acme").keys == ("acme_key",)


def test_cli_set_without_a_launcher_db_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv(vk.VENDOR_KEYS_PATH_ENV, str(tmp_path / "vk.json"))
    code, out = run_cli(tmp_path / "missing.db", "set", "--vendor", "acme", "--keys", "acme_key")
    assert code == 2 and "does not exist" in out["error"]
    assert not (tmp_path / "vk.json").exists()


def test_cli_discover_lists_names_that_resolve_and_never_a_value(env):
    db, _ = env
    present = {"acme_key", "ACME_KEY_3", "acme_legacy_2"}
    seen: list[str] = []

    def probe(name):
        seen.append(name)
        return "present" if name in present else "absent"

    code, out = run_cli(db, "discover", "--vendor", "acme", probe=probe)
    assert code == 0
    names = [r["name"] for r in out["keys"]]
    # Declared names always listed (with their state); others only when found.
    assert names[:2] == ["acme_key", "acme_legacy"]
    assert set(out["present"]) == present
    assert out["next_free_name"] == "acme_key_2"
    assert "acme_key_4" in seen and "acme_key_4" not in names

    code, out = run_cli(db, "discover", "--vendor", "acme", probe=lambda n: "absent")
    assert code == 1 and out["present"] == []
    code, out = run_cli(db, "discover", "--vendor", "nope", probe=probe)
    assert code == 2


def test_cli_show_discover_and_the_gateway_view_for_the_gui(env):
    """What the Preferences card reads in one call: the entry, the names that
    resolve per vendor, and the running gateway's per-key state."""
    db, _ = env
    assert run_cli(db, "set", "--vendor", "acme", "--keys", "acme_key_2,acme_key",
                   "--fallback")[0] == 0
    view = {"ok": True, "vendors": {"acme": {"in_use": "acme_key", "in_use_is_fallback": True,
                                             "fallback": True, "keys": []}}}
    probe_calls: list[str] = []

    def probe(name):
        probe_calls.append(name)
        return "present" if name in {"acme_key", "acme_key_2"} else "absent"

    code, plain = run_cli(db, "show", probe=probe, gateway=lambda: view)
    assert code == 0 and probe_calls == []  # leave-alone: no probe without --discover
    assert plain["gateway"] == view
    assert "keys" not in plain["vendors"][0]
    code, shown = run_cli(db, "show", "--discover", probe=probe, gateway=lambda: view)
    rows = {r["vendor"]: r for r in shown["vendors"]}
    assert rows["acme"]["present"] == ["acme_key", "acme_key_2"]
    assert rows["acme"]["next_free_name"] == "acme_key_3"
    assert rows["zeta"]["present"] == [] and rows["zeta"]["next_free_name"] == "zeta_api_key_2"
    assert rows["acme"]["display"] == "acme"  # the test table carries no display names
    for value in VALUES.values():
        assert value not in json.dumps(shown)


def test_gateway_view_reads_health_and_degrades(monkeypatch):
    import vco_lib.gateway_client as client

    block = {"file": {"source": "file"}, "vendors": {"acme": {"in_use": "acme_key"}}}
    monkeypatch.setattr(client, "get_json",
                        lambda route, timeout_s: {"ok": True, "payload": {"vendor_key_choice": block}})
    assert vk._gateway_view() == {"ok": True, "vendors": block["vendors"], "file": block["file"]}
    monkeypatch.setattr(client, "get_json", lambda route, timeout_s: {"ok": True, "payload": {}})
    assert vk._gateway_view()["reason"] == "outdated_gateway"
    monkeypatch.setattr(client, "get_json",
                        lambda route, timeout_s: {"ok": False, "reason": "not_running"})
    assert vk._gateway_view() == {"ok": False, "reason": "not_running", "message": None}


def test_the_exported_file_holds_names_only(env):
    """Contract: every string in the gateway file is a key NAME (or the
    file's own vocabulary) and none is shaped like a credential."""
    db, export = env
    assert run_cli(db, "set", "--vendor", "acme", "--keys",
                   "acme_key_2,acme_key", "--fallback")[0] == 0
    assert run_cli(db, "set", "--vendor", "zeta", "--keys", "ZETA_API_KEY_2")[0] == 0
    doc = json.loads(export.read_text())
    assert set(doc) == {"schema", "vendors"}

    def strings(node):
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from strings(v)
        elif isinstance(node, list):
            for v in node:
                yield from strings(v)

    from vco_lib.credential_shapes import is_credential_shaped_name

    vocabulary = {"schema", "vendors", "keys", "fallback", "acme", "zeta"}
    for s in strings(doc):
        assert s in vocabulary or vk.NAME_PATTERN.match(s), s
        assert not is_credential_shaped_name(s)
    for value in VALUES.values():
        assert value not in export.read_text()


# ── the gateway's reader: stat-cached, one parser ────────────────────────


def _write(path: Path, doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = doc if isinstance(doc, str) else json.dumps(doc)
    path.write_text(text, encoding="utf-8")
    # A distinct mtime per write, whatever the filesystem's granularity.
    stamp = 1_700_000_000 + len(text) + int.from_bytes(os.urandom(2), "big")
    os.utime(path, (stamp, stamp))


def test_loader_reparses_only_when_the_stamp_changes(tmp_path, monkeypatch):
    path = tmp_path / "vendor-keys.json"
    loader = VendorKeysLoader(path)
    assert loader.plan("acme") is None and loader.source == "absent"

    parses = []
    real = gw_vk.parse_document
    monkeypatch.setattr(gw_vk, "parse_document", lambda d: parses.append(1) or real(d))
    _write(path, {"schema": 1, "vendors": {"acme": {"keys": ["acme_key_2"], "fallback": False}}})
    assert loader.plan("acme") == (("acme_key_2",), False)
    assert loader.plan("acme") == (("acme_key_2",), False)
    assert loader.plan("zeta") is None
    assert len(parses) == 1  # the leave-alone case: same stamp, no re-parse

    _write(path, {"schema": 1, "vendors": {"acme": {"keys": ["acme_key"], "fallback": True}}})
    assert loader.plan("acme") == (("acme_key",), True)
    assert len(parses) == 2


def test_a_same_size_swap_within_one_mtime_tick_is_still_seen(tmp_path):
    """The launcher writes by atomic rename: a swap of two names leaves the
    size unchanged and may land in the same coarse mtime tick — the new
    inode makes it a new stamp all the same."""
    path = tmp_path / "vendor-keys.json"
    loader = VendorKeysLoader(path)
    vk.export(vk.parse_document({"vendors": {"acme": {"keys": ["acme_a", "acme_b"]}}}), path)
    pinned = path.stat().st_mtime_ns
    assert loader.plan("acme") == (("acme_a", "acme_b"), False)
    vk.export(vk.parse_document({"vendors": {"acme": {"keys": ["acme_b", "acme_a"]}}}), path)
    os.utime(path, ns=(pinned, pinned))
    assert loader.plan("acme") == (("acme_b", "acme_a"), False)


def test_a_malformed_or_missing_file_means_no_entries(tmp_path, caplog):
    path = tmp_path / "vendor-keys.json"
    loader = VendorKeysLoader(path)
    _write(path, {"schema": 1, "vendors": {"acme": {"keys": ["acme_key_2"]}}})
    assert loader.plan("acme") is not None
    _write(path, "{not json")
    with caplog.at_level("WARNING"):
        assert loader.plan("acme") is None
    assert loader.source == "unreadable" and loader.error
    assert "vendor-keys file" in caplog.text
    path.unlink()
    assert loader.plan("acme") is None and loader.source == "absent"


# ── the resolver: candidates, the live switch ────────────────────────────


def test_no_entry_is_identical_to_a_resolver_without_a_plan_source():
    """The leave-alone pin: same names asked, in the same order, same answer."""
    for store in ({"acme_key": VALUES["acme_key"]},
                  {"acme_legacy": VALUES["acme_legacy"]},
                  {}):
        plain, planned = _Getter(store), _Getter(store)
        a = _resolver(plain).resolve(ACME)
        b = _resolver(planned, _Plan(None)).resolve(ACME)
        assert plain.asked == planned.asked
        assert (a.key, a.state, a.resolved_from) == (b.key, b.state, b.resolved_from)
        assert (a.problem is None) == (b.problem is None)
    r = _resolver(_Getter({}), _Plan(None))
    r.resolve(ACME)
    assert r.candidate_names(ACME) == ACME.secret_keys


def test_an_entry_sets_the_order_and_fallback_off_means_the_primary_only():
    getter = _Getter({"acme_key": VALUES["acme_key"]})
    res = _resolver(getter, _Plan((("acme_key_2", "acme_key"), True))).resolve(ACME)
    assert getter.asked == ["acme_key_2", "acme_key"]
    assert res.resolved_from == "acme_key"

    getter = _Getter({"acme_key": VALUES["acme_key"]})
    r = _resolver(getter, _Plan((("acme_key_2", "acme_key"), False)))
    res = r.resolve(ACME)
    assert getter.asked == ["acme_key_2"]
    assert res.key is None
    assert r.candidate_names(ACME) == ("acme_key_2",)


def test_an_entry_naming_no_resolving_key_reports_every_name_tried():
    r = _resolver(_Getter({"acme_key": VALUES["acme_key"]}),
                  _Plan((("acme_gone", "acme_gone_2"), True)))
    res = r.resolve(ACME)
    assert res.key is None
    assert "'acme_gone', 'acme_gone_2'" in res.problem
    assert "--key acme_gone`" in res.problem
    for value in VALUES.values():
        assert value not in res.problem


def test_live_switch_drops_the_cached_key_and_the_next_request_uses_the_new_name():
    getter = _Getter(dict(VALUES))
    plan = _Plan(None)
    r = _resolver(getter, plan)

    async def go():
        first = await r.aresolve(ACME)
        assert first.resolved_from == "acme_key"
        asked = len(getter.asked)
        # Leave-alone: the choice did not change -> the cache answers.
        again = await r.aresolve(ACME)
        assert again.state == "cached" and len(getter.asked) == asked
        # Swap.
        plan.plan = (("acme_key_2",), False)
        swapped = await r.aresolve(ACME)
        assert swapped.resolved_from == "acme_key_2"
        assert swapped.key == VALUES["acme_key_2"]
        # Revert.
        plan.plan = None
        reverted = await r.aresolve(ACME)
        assert reverted.resolved_from == "acme_key"
        assert reverted.state == "resolved"

    asyncio.run(go())


def test_a_removed_name_is_never_served_stale_after_a_switch():
    store = dict(VALUES)
    r = _resolver(_Getter(store), plan := _Plan(None))
    assert r.resolve(ACME).resolved_from == "acme_key"
    plan.plan = (("acme_missing",), False)
    res = r.resolve(ACME)
    assert res.key is None and res.state == "missing"
    assert r.serving_stale_ids() == ()


def test_a_name_kept_by_the_switch_keeps_its_last_good_through_an_outage():
    """The leave-alone half: the old key is still allowed (now a fallback),
    so a hub outage during the switch serves it rather than failing."""

    class HubNotRunning(Exception):
        pass

    store = dict(VALUES)
    getter = _Getter(store)
    r = _resolver(getter, plan := _Plan(None))
    assert r.resolve(ACME).resolved_from == "acme_key"

    def down(key, project=None):
        raise HubNotRunning("hub down")

    r._getter = down
    plan.plan = (("acme_key_2", "acme_key"), True)
    res = r.resolve(ACME)
    assert res.state == "stale" and res.resolved_from == "acme_key"
    r._getter = getter
    plan.plan = (("acme_key_2", "acme_key"), False)  # a change: cache dropped
    res = r.resolve(ACME)
    assert res.resolved_from == "acme_key_2" and res.state == "resolved"


def test_a_resolution_racing_a_switch_is_not_cached():
    plan = _Plan(None)
    holder: dict = {}

    def getter(key, project=None):
        if key == "acme_key":
            # The file changes while this resolution is in flight.
            plan.plan = (("acme_key_2",), False)
            holder["r"]._sync_plan(ACME)
        return VALUES[key]

    r = _resolver(getter, plan)
    holder["r"] = r
    res = r.resolve(ACME)
    assert res.resolved_from == "acme_key"  # its own caller gets its answer
    assert r.cached_vendor_ids() == ()      # but it is not cached
    assert r.resolve(ACME).resolved_from == "acme_key_2"


def test_the_plan_source_is_read_once_per_lookup():
    plan = _Plan(None)
    r = _resolver(_Getter(dict(VALUES)), plan)

    async def go():
        await r.aresolve(ACME)  # miss: resolved on a thread
        await r.aresolve(ACME)  # hit

    asyncio.run(go())
    assert plan.calls == 2


def test_the_gateway_wires_the_exported_file_into_its_resolver(tmp_path):
    from model_router.config import GatewayConfig
    from model_router.server import Gateway
    from model_router.vendors import VENDORS

    vendor = next(iter(VENDORS.values()))
    path = tmp_path / "vendor-keys.json"
    cfg = GatewayConfig(
        token="t",
        credentials_file=tmp_path / ".credentials.json",
        context_table_file=tmp_path / "ctx.json",
        accounts_file=tmp_path / "accounts.json",
        vendor_keys_file=path,
    )
    gw = Gateway(cfg)
    second = f"{vendor.secret_keys[0]}_2"
    # Every name resolves, so no miss path (which would probe the scope).
    gw.keys._getter = _Getter({vendor.secret_keys[0]: VALUES["acme_key"],
                               second: VALUES["acme_key_2"]})
    assert gw.keys.resolve(vendor).resolved_from == vendor.secret_keys[0]
    assert gw.keys.candidate_names(vendor) == vendor.secret_keys
    _write(path, {"schema": 1, "vendors": {vendor.vendor_id: {
        "keys": [second], "fallback": False}}})
    assert gw.keys.resolve(vendor).resolved_from == second
    assert gw.keys.candidate_names(vendor) == (second,)
