# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P7 lane C — the switch of an Ollama-era install, and its guards.

* ``vco_lib.local_models_switch.switch_over`` (install.py step [5d/10]): every
  numbered branch, proven by the state after it — what the fake engine was
  told to stop / start / remove, whether compose ran, what the row says, which
  ledger row is emitted;
* the automatic paths that must leave an Ollama-era container alone: the
  restart / heal of ``vco_lib.local_models_ops`` (an ``ollama/ollama`` image) and
  the port move (``service_lifecycle.migrate_managed_service``); the session
  zombie path is pinned in ``tests/test_v02100_data_identity.py``;
* the Python pause-marker writer against the parity fixture the Rust writer
  also reads;
* the ``5d/10`` resume verifier, and install.py's wiring: the hub stopped
  before step [5b], the step called only with a writable registry.

Fakes only: a scripted engine, a fake ``/v1/models`` server, fake clients, a
temp launcher.db. No container engine, no network.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, cast
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import containers as _c  # noqa: E402
from vco_lib import data_identity as di  # noqa: E402
from vco_lib import install_resume as ir  # noqa: E402
from vco_lib import local_models_switch as lms  # noqa: E402
from vco_lib import local_models_ops as op  # noqa: E402
from vco_lib import service_endpoints as se  # noqa: E402
from vco_lib import service_lifecycle as sl  # noqa: E402
from vco_lib import watchdog_pause as wp  # noqa: E402
from vco_lib.local_model_server import registry  # noqa: E402

OWN = "infrastructure"
PORT = 11435
MOUNT = {"kind": "volume", "source": "vco_ollama_data", "destination": "/root/.ollama"}
EMBED = next(s for s in registry.embedding_models() if s.loads_on_pinned_build and s.dim)
CHAT = next(s for s in registry.chat_models() if s.loads_on_pinned_build)


def _cp(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, out, err)


class Engine:
    """A scripted container engine: containers by name, every argv recorded."""

    def __init__(self, *, project: Optional[str] = OWN, fail: tuple = ()):
        labels = {_c.COMPOSE_PROJECT_LABEL: project} if project else {}
        self.boxes = {"vco_ollama": {"running": True, "labels": labels, "image": "ollama/ollama:0.5.7"}}
        self.fail = set(fail)          # verbs ("stop", "start", "rm", "inspect") that fail
        self.extra_publishers: list[str] = []
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        verb, name = argv[1], argv[-1]
        if verb in self.fail:
            return _cp(argv, 125, "", f"Error: {verb} refused")
        if verb == "inspect":
            box = self.boxes.get(name)
            if box is None:
                return _cp(argv, 125, "", f"Error: no such container {name}")
            return _cp(argv, 0, json.dumps([{"Id": f"id-{name}", "Config": {
                "Labels": box["labels"], "Image": box["image"]}}]))
        if verb == "stop":
            self.boxes[name]["running"] = False
        elif verb == "start":
            self.boxes[name]["running"] = True
        elif verb == "rm":
            self.boxes.pop(name, None)
        elif verb == "ps":
            names = [n for n, b in self.boxes.items() if b["running"]] + self.extra_publishers
            return _cp(argv, 0, "".join(f"{n}\t0.0.0.0:{PORT}->11434/tcp\n" for n in names))
        return _cp(argv)

    def verbs(self, verb: str) -> list[list[str]]:
        return [a[2:] for a in self.calls if a[1] == verb]

    def serving(self) -> bool:
        return any(b["running"] for b in self.boxes.values())


class Server:
    """``/v1/models`` answers while any container runs; lists `readable`."""

    def __init__(self, engine: Engine, readable=(EMBED.id, CHAT.id)):
        self.engine, self.readable = engine, list(readable)

    def get_json(self, url, timeout):
        if not self.engine.serving():
            raise OSError("connection refused")
        return {"data": [{"id": registry.served_name(m), "owned_by": "llamacpp",
                          "context_length": 512} for m in self.readable]}


class World:
    def __init__(self, tmp_path: Path, *, project: Optional[str] = OWN, fail: tuple = ()):
        self.root = tmp_path / "root"
        (self.root / "infrastructure").mkdir(parents=True)
        (self.root / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
        self.vct = tmp_path / "vct"
        self.db = tmp_path / "launcher.db"
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT, updated_at INTEGER)")
        conn.commit()
        conn.close()
        self.engine = Engine(project=project, fail=fail)
        self.server = Server(self.engine)
        self.row = se.EndpointRow(service="local_models", mode="vco_managed", port=PORT,
                                  source="install_probe", container_name="vco_ollama")
        self.committed: list = []
        self.composed: list = []
        self.markers_at_compose: list = []
        self.guard_verdict = di.PRESERVES
        self.compose_ok, self.compose_creates = True, True
        self.provision_fails: set = set()
        self.vector = [0.5] * (EMBED.dim or 4)
        self.kg = (True, "1 hit(s)")
        self.summary: object = (True, "answered")
        self.lock_verdict = "acquired"

    def guard(self, row, rows):
        ok = self.guard_verdict == di.PRESERVES
        return SimpleNamespace(verdict=self.guard_verdict, reason="" if ok else "no /root/.ollama mount",
                               mount=MOUNT if ok else None,
                               row=replace(row, data_mount=MOUNT) if ok else None)

    def commit(self, rows):
        self.committed.append(list(rows))

    def compose(self, rows):
        self.composed.append(dict(rows))
        self.markers_at_compose = sorted(p.name for p in wp.pause_dir(self.vct).glob("*"))
        if self.compose_creates:
            self.engine.boxes["vco_local_models"] = {"running": True, "labels": {}, "image": "llama"}
        return self.compose_ok

    def provision(self, model):
        if model in self.provision_fails:
            raise op.PullFailed(f"{model}: no file")

    def clients(self):
        def summary() -> tuple[bool, str]:
            if isinstance(self.summary, Exception):
                raise self.summary
            return cast("tuple[bool, str]", self.summary)
        return lms.Clients(embed=lambda _m: self.vector, kg_query=lambda: self.kg,
                           summary=summary, http=self.server)

    def switch(self, plan=None):
        plan = plan or SimpleNamespace(embedding=(EMBED.id,), inference=(CHAT.id,))
        return lms.switch_over(
            self.root, runtime="podman", rows={"local_models": self.row},
            compose_argv=["podman", "compose"], plan=plan, clients=self.clients(),
            ready_timeout_s=0, run=self.engine, db_path=self.db, vct_root=self.vct,
            commit=self.commit, guard=self.guard, compose=self.compose,
            provisioner=self.provision, lock=lambda: contextlib.nullcontext(self.lock_verdict),
            out=lambda _l: None)

    def row_now(self):
        return self.committed[-1][0] if self.committed else self.row

    def app_state(self, key):
        conn = sqlite3.connect(self.db)
        try:
            got = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
        return got[0] if got else None


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(lms, "ROLLBACK_READY_S", 0)
    return World(tmp_path)


def _untouched(w: World) -> None:
    """Nothing stopped, started, removed or composed; no marker left."""
    assert w.engine.verbs("stop") == [] and w.engine.verbs("start") == []
    assert w.engine.verbs("rm") == [] and w.composed == []
    assert w.engine.boxes["vco_ollama"]["running"] is True
    assert not any(wp.pause_dir(w.vct).glob("*"))


# ─── success, idempotence, the pause markers ────────────────────────────


def test_a_verified_switch_stops_then_composes_then_removes_the_old_container(world):
    res = world.switch()
    assert res.outcome == lms.SWITCHED and res.entries == []
    assert world.engine.verbs("stop") == [["vco_ollama"]]
    assert world.engine.verbs("rm") == [["vco_ollama"]]          # container only, never --force/-v
    assert world.engine.verbs("start") == []
    order = [a[1] for a in world.engine.calls if a[1] in ("stop", "rm", "ps")]
    assert order == ["stop", "ps", "rm"]                           # verify (ps) before the rm
    assert len(world.composed) == 1
    assert world.row_now().container_name == "vco_local_models" and world.row_now().data_mount == MOUNT
    assert res.row == world.row_now()
    assert (world.app_state(lms.SWITCHED_FROM_KEY) or "").startswith("ollama@")
    assert world.markers_at_compose == ["ollama"]   # the service's one marker file (kept name)
    assert not any(wp.pause_dir(world.vct).glob("*"))               # and lifted after


def test_after_a_switch_the_step_is_not_needed(world):
    assert world.switch().outcome == lms.SWITCHED
    calls = len(world.engine.calls)
    assert world.switch().outcome == lms.NOT_NEEDED
    assert [a[1] for a in world.engine.calls[calls:]] == ["inspect"]


def test_a_user_pause_survives_the_switch(world):
    wp.create_pause_marker("local_models", world.vct)
    assert world.switch().outcome == lms.SWITCHED
    assert wp.is_service_paused("local_models", world.vct)
    assert wp.pause_marker_path("local_models", world.vct) == wp.pause_marker_path("ollama", world.vct)


# ─── refusals: nothing stopped, started, removed or composed ────────────


@pytest.mark.parametrize("project", ["vibecoded", None])
def test_a_vco_ollama_another_compose_project_made_is_refused(tmp_path, project):
    w = World(tmp_path, project=project)
    res = w.switch()
    assert res.outcome == lms.REFUSED
    assert [e.condition_id for e in res.entries] == [lms.CID_OWED]
    if project:
        assert "vibecoded" in res.entries[0].detected
    assert w.committed == []
    _untouched(w)


def test_leave_alone_our_own_project_is_not_refused(world):
    """The leave-alone half of the foreign-project refusal."""
    assert world.switch().outcome == lms.SWITCHED


def test_no_vco_ollama_is_not_needed_and_touches_nothing(world):
    world.engine.boxes.clear()
    res = world.switch()
    assert res.outcome == lms.NOT_NEEDED and res.entries == []
    assert [a[1] for a in world.engine.calls] == ["inspect"] and world.committed == []


# ─── stops before the stop: row as it was, old container running ───────


def _not_attempted(w: World, res) -> None:
    assert res.outcome == lms.NOT_ATTEMPTED
    assert [e.condition_id for e in res.entries] == [lms.CID_INCOMPLETE]
    assert w.row_now().container_name == "vco_ollama"
    _untouched(w)


def test_an_uninspectable_vco_ollama_stops_the_step(tmp_path):
    w = World(tmp_path, fail=("inspect",))
    _not_attempted(w, w.switch())


def test_the_session_lock_held_elsewhere_stops_the_step(world):
    world.lock_verdict = "timeout"
    res = world.switch()
    _not_attempted(world, res)
    assert world.committed == []


def test_an_unproven_data_mount_stops_the_step(world):
    world.guard_verdict = di.REFUSE_UNKNOWN
    res = world.switch()
    _not_attempted(world, res)
    assert world.committed == [] and "not proven" in res.detail


def test_a_row_that_cannot_be_written_stops_the_step(world):
    def refuse(_rows):
        raise se.ServiceRegistryUnavailable("launcher.db is gone")
    world.commit = refuse
    _not_attempted(world, world.switch())


def test_a_missing_embedding_model_stops_before_anything_is_stopped(world):
    world.provision_fails = {EMBED.id}
    res = world.switch()
    _not_attempted(world, res)
    assert [r[0].container_name for r in world.committed] == ["vco_local_models", "vco_ollama"]
    assert EMBED.id in res.entries[0].detected


def test_a_failed_chat_model_is_not_load_bearing(world):
    world.provision_fails = {CHAT.id}
    world.summary = AssertionError("the local summary must not be checked without its model")
    world.server.readable = [EMBED.id]
    assert world.switch().outcome == lms.SWITCHED


# ─── past the stop: every failure rolls back ────────────────────────────


def _rolled_back(w: World, res, *, created: bool) -> None:
    assert res.outcome == lms.ROLLED_BACK
    assert [e.condition_id for e in res.entries] == [lms.CID_INCOMPLETE]
    assert "stay off until `python install.py --update`" in res.entries[0].why_deferred
    assert w.engine.verbs("start") == [["vco_ollama"]]              # by name
    assert w.engine.boxes["vco_ollama"]["running"] is True
    assert ["vco_ollama"] not in w.engine.verbs("rm")               # the old one is never removed
    assert (["--force", "vco_local_models"] in w.engine.verbs("rm")) is created
    assert "vco_local_models" not in w.engine.boxes
    assert w.row_now().container_name == "vco_ollama"
    assert w.app_state(lms.SWITCHED_FROM_KEY) is None
    assert not any(wp.pause_dir(w.vct).glob("*"))


def test_a_failed_stop_rolls_back_without_composing(tmp_path, monkeypatch):
    monkeypatch.setattr(lms, "ROLLBACK_READY_S", 0)
    w = World(tmp_path, fail=("stop",))
    res = w.switch()
    assert w.composed == []
    _rolled_back(w, res, created=False)


@pytest.mark.parametrize("creates", [True, False])
def test_a_failed_compose_rolls_back(world, creates):
    world.compose_ok, world.compose_creates = False, creates
    _rolled_back(world, world.switch(), created=creates)


def test_a_server_that_never_answers_rolls_back(world):
    world.server.get_json = mock.Mock(side_effect=[OSError("refused")] * 1 + [{"data": []}] * 5)
    res = world.switch()
    _rolled_back(world, res, created=True)
    assert "did not answer" in res.detail


@pytest.mark.parametrize("broken", ["listing", "zero_vector", "wrong_dim", "kg", "summary",
                                    "client_raises", "second_publisher"])
def test_a_failed_verification_rolls_back(world, broken):
    if broken == "listing":
        world.server.readable = [CHAT.id]
    elif broken == "zero_vector":
        world.vector = [0.0] * len(world.vector)
    elif broken == "wrong_dim":
        world.vector = world.vector + [0.5]
    elif broken == "kg":
        world.kg = (False, "0 hit(s)")
    elif broken == "summary":
        world.summary = (False, "a non-answer: ''")
    elif broken == "client_raises":
        world.summary = RuntimeError("HTTP 500")
    else:
        world.engine.extra_publishers = ["someone_else"]
    res = world.switch()
    _rolled_back(world, res, created=True)
    assert "did not verify" in res.detail


def test_a_start_that_fails_during_rollback_says_so(world):
    world.compose_ok = False
    world.engine.fail = {"start"}
    res = world.switch()
    assert res.outcome == lms.ROLLED_BACK
    assert "starting vco_ollama again FAILED" in res.entries[0].detected
    assert world.row_now().container_name == "vco_ollama"


def test_after_a_rollback_the_step_repeats(world):
    world.compose_ok = False
    assert world.switch().outcome == lms.ROLLED_BACK
    world.compose_ok = True
    assert world.switch().outcome == lms.SWITCHED


# ─── the automatic paths leave an Ollama-era container alone ────────────


class Owned:
    """An engine whose container is VCO's own; `image` is what it runs."""

    def __init__(self, image: str):
        self.image, self.calls = image, []

    def __call__(self, argv, **_kw):
        self.calls.append(list(argv))
        if argv[1] == "inspect" and "{{.Config.Image}}" in argv:
            return _cp(argv, 0, self.image + "\n")
        if argv[1] == "inspect":
            return _cp(argv, 0, "true\t2026-12-10T00:00:00Z\n")
        return _cp(argv)


def _restart(tmp_path, image):
    (tmp_path / "infrastructure").mkdir(exist_ok=True)
    (tmp_path / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
    rt = Owned(image)
    row = SimpleNamespace(mode="vco_managed", container_name="vco_ollama", url="")
    out = op.restart_owned_local_models(tmp_path, "podman", row, run=rt, find=lambda *_a, **_k: "vco_ollama",
                                  identity=lambda _n, _r: _c.ComposeIdentity(project=OWN))
    return out, rt


@pytest.mark.parametrize("image", ["ollama/ollama:0.5.7", "docker.io/ollama/ollama:latest"])
def test_restart_never_restarts_the_ollama_image(tmp_path, image):
    (outcome, detail), rt = _restart(tmp_path, image)
    assert outcome == op.OLLAMA_ERA and "install.py --update" in detail
    assert not any(c[1] == "restart" for c in rt.calls)


def test_leave_alone_restart_still_restarts_the_local_model_server(tmp_path):
    (outcome, _d), rt = _restart(tmp_path, "ghcr.io/ggml-org/llama.cpp:server")
    assert outcome == op.RESTARTED and rt.calls[-1] == ["podman", "restart", "vco_ollama"]


def _heal(tmp_path, image):
    rt = Owned(image)
    unloads: list = []
    out = op.heal_owned_local_models(
        op.OLLAMA_LOAD_CRASHED, "the model runner crashed", tmp_path, "podman",
        SimpleNamespace(mode="vco_managed", container_name="vco_ollama", url=""),
        run=rt, find=lambda *_a, **_k: "vco_ollama",
        identity=lambda _n, _r: _c.ComposeIdentity(project="root"),
        vct_root=tmp_path / "vct", now=lambda: 1_000.0, auto_restart=True, paused=False,
        unload=lambda: unloads.append(1) or [], reprobe=lambda: (op.OLLAMA_LOAD_CRASHED, "still"))
    return out, rt, unloads


def test_heal_never_touches_the_ollama_image(tmp_path):
    (tmp_path / "infrastructure").mkdir()
    (tmp_path / "infrastructure" / "docker-compose.yml").write_text("name: root\nservices: {}\n")
    (action, detail), rt, unloads = _heal(tmp_path, "ollama/ollama:0.5.7")
    assert action == op.OLLAMA_ERA and unloads == []
    assert not any(c[1] == "restart" for c in rt.calls)


def test_leave_alone_heal_still_restarts_the_local_model_server(tmp_path):
    (tmp_path / "infrastructure").mkdir()
    (tmp_path / "infrastructure" / "docker-compose.yml").write_text("name: root\nservices: {}\n")
    (action, _d), rt, unloads = _heal(tmp_path, "ghcr.io/ggml-org/llama.cpp:server")
    assert action == op.RESTARTED and unloads == [1]


class NoStateRead(Engine):
    """Finds a container, but any templated inspect (its state) fails — the
    migration refuses at its first read instead of probing further."""

    def __call__(self, argv, **kw):
        if argv[1] == "inspect" and "--format" in argv:
            self.calls.append([str(a) for a in argv])
            return _cp(argv, 125, "", "Error: inspect failed")
        return super().__call__(argv, **kw)


def _port_move(tmp_path, existing: str):
    rt = NoStateRead()
    rt.boxes = {existing: {"running": True, "labels": {}, "image": "x"}}
    row = se.EndpointRow(service="local_models", mode="vco_managed", port=11500,
                         source="user", container_name=None)
    with mock.patch.object(se, "load_rows", return_value={}):
        res = sl.migrate_managed_service(tmp_path, row, runtime="podman", run=rt, log=lambda _l: None)
    return res, rt


def test_a_port_move_refuses_while_the_ollama_era_container_holds_the_data(tmp_path):
    res, rt = _port_move(tmp_path, "vco_ollama")
    assert res.status == "refused" and "Ollama-era container 'vco_ollama'" in res.reason
    assert {a[1] for a in rt.calls} == {"inspect"}                 # looked, touched nothing


def test_leave_alone_a_port_move_of_the_canonical_container_is_not_that_refusal(tmp_path):
    res, _rt = _port_move(tmp_path, "vco_local_models")
    assert "Ollama-era" not in res.reason and "could not positively read" in res.reason


# ─── the pause-marker writer, the resume verifier ───────────────────────


def test_the_python_pause_writer_matches_the_parity_fixture(tmp_path):
    doc = json.loads((REPO_ROOT / "tests" / "fixtures" / "watchdog_pause_parity.json").read_text())
    assert list(wp.PAUSE_DIR_REL.parts) == doc["dir"] == list(op.WATCHDOG_PAUSE_DIR_REL.parts)
    for service in doc["services"]:
        path = wp.pause_marker_path(service, tmp_path)
        assert path == tmp_path.joinpath(*doc["dir"], wp.pause_marker_name(service))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("stale")
        wp.create_pause_marker(service, tmp_path)
        assert path.read_text() == doc["content"] and wp.is_service_paused(service, tmp_path)
        # the Python reader sees the writer for the local model server, under its kept name
        assert op.ollama_paused(tmp_path) is (service in ("ollama", "local_models"))
        wp.remove_pause_marker(service, tmp_path)
        wp.remove_pause_marker(service, tmp_path)                  # idempotent
        assert not path.exists()


@pytest.mark.parametrize("verdict,ok", [("not_found", True), ("exists", False), ("error", False)])
def test_the_5d_resume_verifier_needs_vco_ollama_gone(verdict, ok):
    assert ir.local_models_switch_verifier(lambda: verdict)({})[0] is ok


# ─── install.py: hub stopped before [5b]; the step only with a registry ──


def _shim(monkeypatch, *, update=True, no_hub=False, pinned=False, embed_config=None):
    embed_config = {} if embed_config is None else embed_config
    import install

    order: list = []
    result = SimpleNamespace(lines=[], entries=[], abort=None, rows={}, pinned=pinned,
                             weaviate_pending=False, migrate_code_embed=False,
                             disposition=lambda _s: "start")
    monkeypatch.setattr(install, "_stop_running_vct_hub_for_update", lambda _b: order.append("hub_stop"))
    monkeypatch.setattr("vco_lib.service_reconcile.reconcile",
                        lambda **_kw: order.append("reconcile") or result)
    monkeypatch.setattr(install, "_write_infrastructure_env", lambda _cfg: order.append("infra_env"))
    monkeypatch.setattr("vco_lib.compose_env.code_embed_body_template_drifted", lambda *_a: False)
    monkeypatch.setattr(lms, "install_step", lambda *_a, **_k: order.append("5d"))
    monkeypatch.setattr(install, "_SERVICE_ENDPOINTS",
                        {"rows": {}, "pinned": False, "weaviate_pending": False})
    for key in se.transport_env({}):
        monkeypatch.delenv(key, raising=False)
    args = argparse.Namespace(update=update, yes=True, quiet=True, on_conflict=None, service=[],
                              no_hub=no_hub, skip_mcp_registration=False)
    assert install._reconcile_service_endpoints(
        args, mock.Mock(container_cmd="podman", has_gpu=False), mock.Mock(), embed_config=embed_config) is not None
    return order


def test_an_update_stops_the_hub_writes_the_infra_env_then_runs_the_switch(monkeypatch):
    assert _shim(monkeypatch) == ["hub_stop", "reconcile", "infra_env", "5d"]


@pytest.mark.parametrize("kw", [{"update": False}, {"no_hub": True}])
def test_leave_alone_no_early_hub_stop_when_step_8_would_not_restart_it(monkeypatch, kw):
    assert "hub_stop" not in _shim(monkeypatch, **kw)


def test_prepare_models_mount_reports_the_drift_measured_before_its_own_write(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr("vco_lib.compose_env.code_embed_body_template_drifted",
                        lambda _d, _c: not seen)  # drifted until the write converges it
    assert lms.prepare_models_mount(tmp_path, {"k": 1}, seen.append) is True
    assert seen == [{"k": 1}]


def test_prepare_models_mount_writes_nothing_without_an_embed_config(tmp_path):
    seen: list = []
    assert lms.prepare_models_mount(tmp_path, None, seen.append) is None
    assert seen == []


def test_step_5_body_drift_plan_uses_the_pre_5d_answer(tmp_path, monkeypatch):
    """The early .env write converges CODE_EMBED_OLLAMA_BODY; step 5 must still
    recreate code_embed from the drift measured before it."""
    from vco_lib import code_embed_image as cei

    monkeypatch.setattr("vco_lib.compose_env.code_embed_body_template_drifted",
                        lambda *_a: False)  # the file already converged
    writes: list = []
    rebuild: Any = SimpleNamespace(owned=True)

    def plan(drifted: "bool | None" = None) -> tuple:
        return cei.plan_body_template_recreate(
            rebuild, force_separate=False, url="http://localhost:11440", infra_dir=tmp_path,
            embed_config={}, services=[], write_env=writes.append, drifted=drifted)

    assert plan() == ()
    assert plan(True) == (cei.COMPOSE_SERVICE,)
    assert plan(False) == ()
    assert writes == [{}]


def test_pinned_rows_skip_the_switch(monkeypatch):
    assert _shim(monkeypatch, pinned=True) == ["hub_stop", "reconcile"]


@pytest.mark.real_model_provisioning
def test_an_ollama_era_update_writes_the_models_mount_before_step_5d(world, monkeypatch):
    """The REAL update order: [5b] must write infrastructure/.env before the
    real machine provisioner resolves /models. Only the engine, the actual
    file placement and the production clients are faked."""
    import install
    from vco_lib import embedding_pull_plan as epp
    from vco_lib import launcher_db_writer as ldw
    from vco_lib import service_reconcile as sr
    from vco_lib import tool_search_dirs as tsd
    from vco_lib.local_model_server import provision_wire as pw

    infra = world.root / "infrastructure"
    (infra / ".env").write_text("VCT_OLLAMA_DATA_SOURCE=vco_ollama_data\n", encoding="utf-8")
    models = world.vct / "local-models"
    monkeypatch.setenv("VCT_STATE_DIR", str(world.vct))
    monkeypatch.setattr(install, "PROJECT_ROOT", world.root)
    monkeypatch.setattr(install, "_SERVICE_ENDPOINTS",
                        {"rows": {}, "pinned": False, "weaviate_pending": False})
    monkeypatch.setattr(install, "_stop_running_vct_hub_for_update", lambda _b: None)
    monkeypatch.setattr(install, "_get_compose_command", lambda _rt: ["podman", "compose"])
    monkeypatch.setattr(install, "_subprocess_env_with_embedding", lambda: {})
    monkeypatch.setattr(install, "_root_kg_decision", lambda: SimpleNamespace(name="kg"))
    monkeypatch.setattr(install, "_resume_verified", lambda *_a: False)
    monkeypatch.setattr(pw, "default_local_models_dir", lambda: models)
    reconciled = SimpleNamespace(
        lines=[], entries=[], abort=None, rows={"local_models": world.row}, pinned=False,
        weaviate_pending=False, migrate_code_embed=False, disposition=lambda _s: "start")
    monkeypatch.setattr(sr, "reconcile", lambda **_kw: reconciled)
    monkeypatch.setattr(tsd, "run", world.engine)
    monkeypatch.setattr(lms, "_session_lock", lambda: contextlib.nullcontext("acquired"))
    monkeypatch.setattr(lms._Switch, "_guard", lambda _self, row, rows: world.guard(row, rows))
    monkeypatch.setattr(lms._Switch, "_compose", lambda _self, rows: world.compose(rows))
    monkeypatch.setattr(sl, "commit_without_mcp_registration", lambda *_a, **_k: world.commit)
    monkeypatch.setattr(ldw, "write_app_state_key", lambda *_a, **_k: None)
    monkeypatch.setattr(epp, "plan_from_machine",
                        lambda _root: SimpleNamespace(embedding=(EMBED.id,), inference=()))
    monkeypatch.setattr(lms, "production_clients", lambda *_a, **_k: world.clients())
    placed: list[Path] = []

    def place_without_download(self, model):
        # ModelProvisioner._dest is the production local_models_dir lookup.
        dest = self._dest()
        placed.append(dest)
        return pw.Result(model, pw.STATUS_PRESENT, str(dest / "model.gguf"), ""), ""

    monkeypatch.setattr(pw.ModelProvisioner, "_place", place_without_download)
    events: list = []
    monkeypatch.setattr(install, "_log_install_event", lambda *a, **_k: events.append(a))
    args = argparse.Namespace(update=True, yes=True, quiet=True, on_conflict=None, service=[],
                              no_hub=False, skip_mcp_registration=False)
    with mock.patch.dict(os.environ):
        decisions = install._reconcile_service_endpoints(
            args, mock.Mock(container_cmd="podman", has_gpu=False), mock.Mock(), embed_config={})
    assert decisions is not None
    switch = next(event for event in events if event[0] == lms.STEP)
    assert switch[1] == "ok", switch
    assert placed == [models]
    assert models.is_dir()
    assert f"{pw.LOCAL_MODELS_SOURCE_KEY}={models}" in (infra / ".env").read_text(encoding="utf-8")
    assert "vco_ollama" not in world.engine.boxes
    assert world.engine.boxes["vco_local_models"]["running"] is True


def test_the_update_5d_warning_names_the_cause_not_the_update_already_running(world, monkeypatch):
    from vco_lib import embedding_pull_plan as epp

    reason = ("VCT_LOCAL_MODELS_SOURCE is not set in infrastructure/.env, so the local model "
              "container reads /models from the volume vco_local_models_data, which VCO does not "
              "write from the host. Run `python install.py --update`: it points /models at "
              "/models-dir and places the model files there")
    monkeypatch.setattr(epp, "plan_from_machine",
                        lambda _root: SimpleNamespace(embedding=(), inference=()))
    monkeypatch.setattr(lms, "production_clients", lambda *_a, **_k: world.clients())
    monkeypatch.setattr(lms, "switch_over",
                        lambda *_a, **kw: lms._not_attempted(kw["out"], reason))
    printed, events = [], []
    res = lms.install_step(
        world.root, runtime="podman", compose_argv=["podman", "compose"],
        rows={"local_models": world.row}, report=None,
        log_event=lambda *a, **_k: events.append(a), resumed=lambda _v: False,
        python=sys.executable, env={}, kg_collection=lambda: "kg", ready_timeout_s=0,
        run=world.engine, out=printed.append)
    assert res.outcome == lms.NOT_ATTEMPTED
    assert events[-1][:2] == (lms.STEP, "warn")
    assert events[-1][2].startswith("step 5d did not complete: ")
    text = "\n".join([*printed, events[-1][2]])
    assert "VCT_LOCAL_MODELS_SOURCE is not set" in text
    assert "python install.py --update" not in text


def test_step_5_update_refusal_names_the_incomplete_switch_not_a_rerun(world, monkeypatch, capsys):
    """The same guard keeps its old wording for hooks/watchdogs; only the
    update already running gets the step-5d explanation."""
    import install

    monkeypatch.setattr(install, "PROJECT_ROOT", world.root)
    rows = {
        "weaviate": se.EndpointRow("weaviate", "vco_managed", 8081, "install_probe"),
        "local_models": world.row,
        "code_embed": se.EndpointRow("code_embed", "vco_managed", 11440, "install_probe"),
    }
    monkeypatch.setattr(install, "_SERVICE_ENDPOINTS",
                        {"rows": rows, "pinned": True, "weaviate_pending": False})
    monkeypatch.setattr(install, "_detect_existing_volume_paths", lambda: {})
    monkeypatch.setattr(install, "_detect_existing_services", lambda *_a: {
        "weaviate_url": None, "ollama_url": None, "code_embed_url": None})
    from vco_lib import code_embed_image as cei
    monkeypatch.setattr(cei, "plan_rebuild", lambda **_k: SimpleNamespace(
        lines=[], build=False, recreate=[]))
    monkeypatch.setattr(cei, "plan_body_template_recreate", lambda *_a, **_k: None)
    monkeypatch.setattr(cei, "fold_config_recreate", lambda *_a, **_k: None)
    alias = di.GuardResult(
        service="local_models", verdict=di.PRESERVES, reason="",
        live=di.LiveMount(di.LIVE_PRESENT, "vco_ollama", MOUNT))
    monkeypatch.setattr(di, "guard_recreate", lambda *_a, **_k: alias)
    # Every seam that reaches a REAL container engine fails the test loudly (a
    # harness that missed one once stopped and started a live vco_ollama).
    reached: list = []

    def _forbidden(name):
        def _seam(*_a, **_k):
            reached.append(name)
            raise AssertionError(f"real container engine reached through {name}")
        return _seam

    from vco_lib import containers as _ctr
    from vco_lib import install_services_up as _isu
    monkeypatch.setattr(_isu, "compose_up_step", _forbidden("install_services_up.compose_up_step"))
    monkeypatch.setattr(_ctr, "find_existing_container", _forbidden("containers.find_existing_container"))
    monkeypatch.setattr(install, "_weaviate_reclaim_env_drifted", _forbidden("_weaviate_reclaim_env_drifted"))
    monkeypatch.setattr(install, "_get_compose_command", lambda _rt: ["podman", "compose"])
    decisions = {
        "weaviate": {"action": install.ACTION_ADOPT, "probe": install.PROBE_FOREIGN},
        "local_models": {"action": install.ACTION_START, "probe": install.PROBE_NOT_RUNNING},
        "code_embed": {"action": install.ACTION_ADOPT, "probe": install.PROBE_FOREIGN},
    }
    install._start_services(
        mock.Mock(container_cmd="podman", has_gpu=False, gpu_vendor=None),
        argparse.Namespace(update=True), {}, decisions=decisions)
    printed = capsys.readouterr().out
    assert "[refuse-recreate] local_models" in printed
    assert "(step 5d) did not replace it" in printed
    assert "python install.py --update" not in printed
    assert "python install.py --update" in lms.held_reason("vco_ollama")
    assert reached == []


# ─── the production clients run in the venv, never in install.py's interpreter ─


def test_the_kg_client_counts_the_real_search_printers_output():
    """The verifier and CLI cannot drift apart: the run seam executes the REAL
    search_knowledge printer in the detail mode the client argv requests, with
    only Weaviate and the embedder faked."""
    import importlib
    import io
    from tests.common.env import isolated_process_state
    from tests.test_search_knowledge_access_list import _FakeClient, _FakeObj

    scripts = REPO_ROOT / "templates" / "scripts"
    helpers = REPO_ROOT / "claude_mcp_servers" / "scripts"
    collection = "Alpha_KnowledgeGraph"
    with isolated_process_state(
            modules=("search_knowledge", "kg_access", "weaviate_mcp"),
            prepend_sys_path=(helpers, scripts)):
        os.environ["KG_COLLECTION"] = collection
        os.environ["DUAL_EMBEDDING_ENABLED"] = "false"
        os.environ.pop("SHARED_KG_COLLECTION", None)
        os.environ.pop("VCT_KG_ACCESS_LIST", None)
        sys.modules.pop("search_knowledge", None)
        sys.modules.pop("kg_access", None)
        sk = importlib.import_module("search_knowledge")

        client = _FakeClient({collection: [_FakeObj("a real hit")]})
        runs = []

        def run(argv, **_kw):
            detail = argv[argv.index("--detail") + 1]
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(sk, "get_weaviate_client", return_value=client), \
                 mock.patch.object(sk._CollectionQueries, "vector",
                                   lambda _self, _name: ([0.0] * 1024, "")), \
                 contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                sk.search_knowledge(lms.KG_QUERY, limit=1, detail=detail,
                                    collections=[collection])
            runs.append(_cp(argv, 0, stdout.getvalue(), stderr.getvalue()))
            return runs[-1]

        clients = lms.production_clients(
            REPO_ROOT, "http://localhost:11435", python="/venv/bin/python", env={},
            kg_collection=lambda: collection, local_summary=False, run=run)
        ok, detail = clients.kg_query()
    assert ok, f"{detail}\nSTDOUT:\n{runs[-1].stdout}\nSTDERR:\n{runs[-1].stderr}"
    assert "1 hit(s)" in detail
    assert "a real hit" not in detail  # the count, not node content, is the verifier's answer


def test_the_embed_client_is_a_child_of_the_given_interpreter(tmp_path, monkeypatch):
    """install.py is never re-exec'd into the venv, so the embed (which needs
    ``requests``) must not run in its process: it is a child of *python*, and
    its printed vector is what verify() checks."""
    import builtins

    real_import = builtins.__import__

    def no_requests(name, *a, **k):
        if name == "requests" or name.startswith("requests."):
            raise AssertionError("requests imported in install.py's own process")
        return real_import(name, *a, **k)

    calls: list[list[str]] = []

    def run(argv, **kw):
        calls.append(list(argv))
        return _cp(argv, out="noise\n[0.5, -0.25, 1]\n")

    clients = lms.production_clients(tmp_path, "http://localhost:11435", python="/venv/bin/python",
                                     env={"A": "1"}, kg_collection=lambda: "KG",
                                     local_summary=False, run=run)
    monkeypatch.setattr(builtins, "__import__", no_requests)
    vector = clients.embed(EMBED.id)
    monkeypatch.undo()
    assert vector == [0.5, -0.25, 1.0]
    argv = calls[-1]
    assert argv[:2] == ["/venv/bin/python", "-c"]
    assert argv[3:6] == [str(tmp_path), "http://localhost:11435", EMBED.id]


def test_a_failed_embed_child_is_a_failed_check_that_names_why(tmp_path):
    clients = lms.production_clients(
        tmp_path, "http://localhost:11435", python="/venv/bin/python", env={},
        kg_collection=lambda: "KG", local_summary=False,
        run=lambda argv, **kw: _cp(argv, rc=1, err="Traceback\nModuleNotFoundError: requests\n"))
    with pytest.raises(RuntimeError, match="exited 1: ModuleNotFoundError: requests"):
        clients.embed(EMBED.id)


def test_the_step_hands_the_clients_the_root_venv_interpreter(tmp_path, monkeypatch):
    """``python=sys.executable`` from install.py is only the fallback: when the
    root has its venv, the clients run under it."""
    from vco_lib import embedding_pull_plan as epp
    from vco_lib import python_exe

    seen: list[str] = []
    monkeypatch.setattr(epp, "plan_from_machine", lambda _root: SimpleNamespace(inference=()))
    monkeypatch.setattr(lms, "production_clients", lambda *a, **kw: seen.append(kw["python"]))
    monkeypatch.setattr(lms, "switch_over", lambda *a, **kw: lms.SwitchResult(lms.NOT_NEEDED, "fake"))

    def step():
        lms.install_step(tmp_path, runtime="podman", compose_argv=["podman", "compose"], rows={},
                         report=None, log_event=lambda *a, **k: None, resumed=lambda _v: False,
                         python="/system/python3", env={}, kg_collection=lambda: "KG",
                         ready_timeout_s=1, run=lambda argv, **kw: _cp(argv))

    step()
    assert seen == ["/system/python3"]  # no venv yet: the fallback
    venv_py = python_exe.venv_interpreters(tmp_path / python_exe.VENV_LAYOUTS[0])[0]
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("")
    step()
    assert seen[-1] == str(venv_py)


# ─── PN-1 M1: a native local_models row has no container lifecycle ──────


def _native_row() -> se.EndpointRow:
    """A native row still carrying the stale historical container name."""
    return se.EndpointRow(service="local_models", mode="vco_managed", backend="native",
                          port=PORT, source="install_probe", container_name="vco_ollama")


def test_a_native_row_switch_is_not_needed_before_any_container_call(world):
    world.row = _native_row()
    locks: list = []
    res = lms.switch_over(
        world.root, runtime="podman", rows={"local_models": world.row},
        compose_argv=["podman", "compose"],
        plan=SimpleNamespace(embedding=(EMBED.id,), inference=(CHAT.id,)),
        clients=world.clients(), ready_timeout_s=0, run=world.engine, db_path=world.db,
        vct_root=world.vct, commit=world.commit, guard=world.guard, compose=world.compose,
        provisioner=world.provision,
        lock=lambda: locks.append(1) or contextlib.nullcontext("acquired"),
        out=lambda _l: None)
    assert res.outcome == lms.NOT_NEEDED and res.entries == [] and res.row is None
    assert "native" in res.detail and "container" in res.detail
    assert world.engine.calls == [] and locks == [] and world.committed == []
    assert world.app_state(lms.SWITCHED_FROM_KEY) is None
    _untouched(world)


def test_a_native_row_install_step_touches_no_container_and_defers_nothing(world):
    rows = {"local_models": _native_row()}
    events: list = []
    report = SimpleNamespace(add_entry=lambda e: pytest.fail(f"deferred {e}"))

    def resumed(_verifier):
        raise AssertionError("the resume verifier would inspect vco_ollama")

    res = lms.install_step(
        world.root, runtime="podman", compose_argv=["podman", "compose"], rows=rows,
        report=report, log_event=lambda *a, **k: events.append(a), resumed=resumed,
        python=sys.executable, env={}, kg_collection=lambda: "kg", ready_timeout_s=0,
        run=world.engine, out=lambda _l: None)
    assert res.outcome == lms.NOT_NEEDED and res.entries == []
    assert world.engine.calls == [] and rows == {"local_models": _native_row()}
    assert [a[:2] for a in events] == [(lms.STEP, "ok")]
    _untouched(world)


def test_a_native_row_has_no_service_container(tmp_path):
    rt = Owned("ghcr.io/ggml-org/llama.cpp:server")
    found: list = []
    outcome, name, detail = op.service_container(
        tmp_path, "podman", "local_models", _native_row(), run=rt,
        find=lambda *a, **k: found.append(a) or "vco_local_models",
        identity=lambda *_a: pytest.fail("compose identity read for a native row"))
    assert (outcome, name) == (op.NO_CONTAINER, "") and "native" in detail
    assert rt.calls == [] and found == []


def test_a_native_row_service_container_run_inspects_nothing(tmp_path):
    rt = Owned("ghcr.io/ggml-org/llama.cpp:server")
    found: list = []
    state = op.service_container_run(tmp_path, "podman", "local_models", _native_row(), run=rt,
                                     find=lambda *a, **k: found.append(a) or "vco_local_models")
    assert state is not None and state.exists is False
    assert rt.calls == [] and found == []


def test_a_native_row_is_never_restarted(tmp_path):
    rt = Owned("ghcr.io/ggml-org/llama.cpp:server")
    outcome, _detail = op.restart_owned_local_models(
        tmp_path, "podman", _native_row(), run=rt, find=lambda *_a, **_k: "vco_ollama",
        identity=lambda _n, _r: _c.ComposeIdentity(project=OWN))
    assert outcome == op.NO_CONTAINER and rt.calls == []


def test_managed_container_never_returns_a_native_rows_stale_name():
    """Merge of PN-1 with the integration helper: gpu_verify and compose_env
    resolve the local-models container through ``managed_container``; a native
    row's leftover ``vco_ollama`` must never be what they inspect or reach."""
    assert se.managed_container("local_models", _native_row()) == "vco_local_models"
    container_row = se.EndpointRow(service="local_models", mode="vco_managed", port=PORT,
                                   source="install_probe", container_name="vco_ollama")
    assert se.managed_container("local_models", container_row) == "vco_ollama"
