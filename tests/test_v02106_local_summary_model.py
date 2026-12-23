# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.106 (owner ruling 2026-11-12) — the opt-out for the local KG-summary
model (``vco_lib.local_summary_model``).

Pinned, each consumer both ways:

* the setting's precedence: ``VCT_LOCAL_SUMMARY_MODEL`` → launcher.db
  ``app_state[kg_summary_local_model_enabled]`` → ON; an unrecognised env
  value is ignored, never read as either answer;
* the pull plan (the ONE home every pull path reads — install's
  ``plan_for_install``, the launcher's ``ensure`` CLI, the deferral retry):
  OFF → no text-generation model, embeddings untouched;
* the summary ladder: OFF → the local Ollama tier is skipped WITHOUT asking
  Ollama, a pinned ``ollama`` backend skips instead of 404-ing;
* removal: refused unless confirmed, switched OFF, not in the plan, VCO
  owns the local model server (llama.cpp or an old Ollama alike), and that
  server is idle; only then exactly that model's /models file is unlinked,
  decided by the disk, not the server's list;
* ``vco doctor`` reports it; the low-disk remediation names the switch.

No live service: every Ollama/container/DB fact is injected or a temp file.
"""
from __future__ import annotations

import importlib
import importlib.util
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import install  # noqa: E402
from tests.common.launcher_db_fixture import make_launcher_db  # noqa: E402
from vco_lib import doctor  # noqa: E402
from vco_lib import embedding_pull_plan as epp  # noqa: E402
from vco_lib import local_summary_model as lsm  # noqa: E402
from vco_lib import service_probe_http  # noqa: E402

TIER = "qwen3.5:9b"
EMBED = "qwen3-embedding:0.6b"
GEMMA = "gemma4:e4b"


@pytest.fixture(autouse=True)
def _wire_test_key(monkeypatch):
    from vco_lib.local_model_server import api_key

    monkeypatch.setattr(api_key, "auth_headers_for", lambda _url: api_key.auth_headers())


@pytest.fixture(autouse=True)
def _no_machine_db(monkeypatch, tmp_path):
    """Nothing reads the real launcher.db; no switch from the outer shell."""
    monkeypatch.setenv("VCT_LAUNCHER_DB_PATH", str(tmp_path / "no-such-launcher.db"))
    monkeypatch.delenv(lsm.ENV_SWITCH, raising=False)


def _db(tmp_path: Path, value: str | None) -> Path:
    app_state = {"embedding.active_profile": "qwen3"}
    if value is not None:
        app_state[lsm.APP_STATE_KEY] = value
    return make_launcher_db(tmp_path, projects=[], app_state=app_state)


# ── the setting ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("env,pref,expected", [
    ({}, None, (True, "default")),
    ({}, "false", (False, "preferences")),
    ({}, "true", (True, "preferences")),
    ({"VCT_LOCAL_SUMMARY_MODEL": "off"}, "true", (False, "env")),
    ({"VCT_LOCAL_SUMMARY_MODEL": "ON"}, "false", (True, "env")),
    ({"VCT_LOCAL_SUMMARY_MODEL": "0"}, None, (False, "env")),
])
def test_precedence_env_then_preferences_then_on(env, pref, expected):
    s = lsm.resolve(env, preferences=lambda: pref)
    assert (s.enabled, s.source) == expected


def test_an_unrecognised_env_value_is_ignored_not_guessed(capsys):
    s = lsm.resolve({"VCT_LOCAL_SUMMARY_MODEL": "nope"}, preferences=lambda: "false")
    assert (s.enabled, s.source, s.invalid_env) == (False, "preferences", "nope")
    assert "ignored" in capsys.readouterr().err


def test_the_preference_is_read_from_the_given_launcher_db(tmp_path):
    assert lsm.resolve({}, db_path=_db(tmp_path, "false")).enabled is False
    assert lsm.resolve({}, db_path=tmp_path / "absent.db").enabled is True


# ── consumer 1: the pull plan ──────────────────────────────────────────────


def _plan(local: bool) -> epp.PullPlan:
    return epp.plan(kg_active="qwen3", dual_write_all=False, dual_arctic_secondary=False,
                    code_backend="openai", code_model="text-embedding-3-small",
                    capability_tier=[TIER], profile_override=None, local_summary_model=local)


def test_plan_off_drops_only_the_generation_model():
    on, off = _plan(True), _plan(False)
    assert on.inference == (TIER,)
    assert off.inference == ()
    assert off.embedding == on.embedding == (EMBED,)
    assert any("turned off" in r and TIER in r for r in off.rationale)


def _record(root: Path) -> None:
    epp.record_profile(root, install.EMBEDDING_CONFIGS["cpu"], [TIER])


def test_machine_plan_reads_the_preferences_toggle(tmp_path):
    _record(tmp_path)
    assert TIER in epp.plan_from_machine(tmp_path, _db(tmp_path, "true")).models
    (tmp_path / "launcher.db").unlink()
    off = epp.plan_from_machine(tmp_path, _db(tmp_path, "false"))
    assert off.inference == () and EMBED in off.embedding


def test_machine_plan_env_override_beats_the_toggle(tmp_path, monkeypatch):
    _record(tmp_path)
    db = _db(tmp_path, "false")
    monkeypatch.setenv(lsm.ENV_SWITCH, "on")
    assert epp.plan_from_machine(tmp_path, db).inference == (TIER,)
    monkeypatch.setenv(lsm.ENV_SWITCH, "off")
    assert epp.plan_from_machine(tmp_path, tmp_path / "absent.db").inference == ()


def test_install_path_honours_the_switch(tmp_path, monkeypatch):
    """install.py's step 7 (`plan_for_install`) and every update run."""
    cfg = install.EMBEDDING_CONFIGS["cpu"]
    pp = epp.plan_for_install(tmp_path, cfg, capability_tier=[TIER],
                              launcher_db=tmp_path / "absent.db")
    assert pp.inference == (TIER,)
    monkeypatch.setenv(lsm.ENV_SWITCH, "off")
    pp = epp.plan_for_install(tmp_path, cfg, capability_tier=[TIER],
                              launcher_db=tmp_path / "absent.db")
    assert pp.inference == () and EMBED in pp.embedding
    # The profile is still recorded, so turning it back ON pulls it again.
    rec = epp.read_record(tmp_path)
    assert rec is not None and rec["capability_tier"] == [TIER]


def test_launcher_ensure_cli_plan_honours_the_switch(tmp_path, monkeypatch):
    """`python -m vco_lib.embedding_pull_plan show|ensure` (the launcher's
    "Download now" and the dual-flag toggles) derive the same plan."""
    _record(tmp_path)
    monkeypatch.setenv(lsm.ENV_SWITCH, "off")
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = epp.main(["show", "--json", "--root", str(tmp_path),
                       "--launcher-db", str(tmp_path / "absent.db")])
    assert rc == 0
    assert json.loads(buf.getvalue())["plan"]["inference"] == []


def test_the_deferral_retry_pulls_from_the_same_plan(tmp_path, monkeypatch):
    """`retry_owed_model_work` (the heal path) ensures `plan_from_machine`."""
    from vco_lib import local_models_ops

    _record(tmp_path)
    monkeypatch.setenv(lsm.ENV_SWITCH, "off")
    asked: list = []
    monkeypatch.setattr(local_models_ops, "wait_ready", lambda *a, **k: None)
    monkeypatch.setattr(local_models_ops, "ensure", lambda base, models, **k: asked.append(
        tuple(models)) or local_models_ops.EnsureResult(present=list(models), pulled=[], failed={}))
    monkeypatch.setattr(local_models_ops, "verify_present", lambda base, models, **k: (list(models), []))
    outcome, _ = local_models_ops.retry_owed_model_work(
        tmp_path, seed=lambda: True, launcher_db=tmp_path / "absent.db")
    assert outcome == local_models_ops.DONE
    assert asked and TIER not in asked[0] and EMBED in asked[0]


# ── consumer 2: the summary ladder ─────────────────────────────────────────


def _load_sb():
    path = REPO_ROOT / "templates" / "scripts" / "summary_backends.py"
    spec = importlib.util.spec_from_file_location("_sb_local_switch", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Asked(Exception):
    pass


def _urlopen_spy(calls):
    def _open(url, *a, **k):
        calls.append(str(getattr(url, "full_url", url)))
        raise _Asked(url)
    return _open


def test_ladder_off_skips_ollama_without_asking_it(monkeypatch):
    sb = _load_sb()
    calls: list = []
    monkeypatch.setattr(sb.urllib.request, "urlopen", _urlopen_spy(calls))
    monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", TIER, raising=False)
    monkeypatch.setenv(lsm.ENV_SWITCH, "off")
    assert sb.ollama_available() is False
    assert calls == []


def test_ladder_on_still_asks_the_local_server(monkeypatch):
    sb = _load_sb()
    calls: list = []
    monkeypatch.setattr(service_probe_http, "open_no_redirect", _urlopen_spy(calls))
    monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", TIER, raising=False)
    monkeypatch.setenv(lsm.ENV_SWITCH, "on")
    with pytest.raises(_Asked):
        sb.ollama_available()
    # v0.2.111 (P4): the local tier reads the one listing both runtimes answer.
    assert calls and calls[0].endswith("/v1/models")


def _not_found(url, *a, **k):
    import urllib.error

    raise urllib.error.HTTPError(str(getattr(url, "full_url", url)), 404, "File Not Found",
                                 None, None)  # type: ignore[arg-type]


def test_the_local_tier_against_vcos_llama_server_says_why(monkeypatch):
    """v0.2.111 review round 2 (L1-M1): VCO's llama.cpp server answers no
    Ollama route; the tier must say so, never fall through silently."""
    sb = _load_sb()
    lines: list[str] = []
    sb.set_logger(lines.append)
    monkeypatch.setattr(service_probe_http, "open_no_redirect", _not_found)
    monkeypatch.setattr(sb, "OLLAMA_DEFAULT_MODEL", TIER, raising=False)
    monkeypatch.setenv(lsm.ENV_SWITCH, "on")
    assert sb.ollama_available() is False
    assert any("runs llama.cpp since v0.2.111" in line for line in lines), lines
    with pytest.raises(RuntimeError, match="runs llama.cpp since v0.2.111"):
        sb.call_ollama("prompt", TIER)


def test_ladder_reads_the_preferences_toggle(monkeypatch, tmp_path):
    sb = _load_sb()
    monkeypatch.setenv("VCT_LAUNCHER_DB_PATH", str(_db(tmp_path, "false")))
    assert "turned off" in (sb.local_summary_model_off() or "")
    monkeypatch.setenv(lsm.ENV_SWITCH, "on")
    assert sb.local_summary_model_off() is None


def test_a_pinned_ollama_backend_skips_when_the_switch_is_off(monkeypatch):
    sb = _load_sb()
    sb.reset_backend_cache()
    monkeypatch.setenv("KG_SUMMARY_BACKEND", "ollama")
    monkeypatch.setenv(lsm.ENV_SWITCH, "off")
    assert sb.select_backend() == "skip"
    sb.reset_backend_cache()
    monkeypatch.setenv(lsm.ENV_SWITCH, "on")
    assert sb.select_backend() == "ollama"
    sb.reset_backend_cache()


def test_document_summary_does_not_call_ollama_when_off(monkeypatch):
    """process_documents' document summary honours the same switch: since
    v0.2.111 round 2 it has no Ollama call of its own and asks the summary
    ladder, whose local tier is skipped while the switch is off."""
    import sys

    scripts = str(REPO_ROOT / "templates" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    pd = importlib.import_module("process_documents")
    sb = importlib.import_module("summary_backends")

    asked: list = []
    monkeypatch.setattr(sb, "call_llm", lambda prompt, **kw: asked.append(prompt) or "s")
    assert pd.generate_document_summary(None, "T", "A long document. " * 60) == "s" and asked
    src = (REPO_ROOT / "templates" / "scripts" / "process_documents.py").read_text()
    body = src[src.index("def generate_document_summary"):src.index("def find_relevant_nodes")]
    assert "requests" not in body and "call_ollama" not in body


# ── remove ─────────────────────────────────────────────────────────────────


def _tags(models: dict):
    """An Ollama-era container (or an adopted Ollama) answering ``/v1/models``."""
    def get_json(url, timeout):
        if url.endswith("/api/version"):
            return {"version": "0.40.5"}
        assert url.endswith("/v1/models"), url
        return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "library"}
                                           for m in models]}
    return get_json


_UNSET = object()


def _router(models: dict, *, management: dict[str, str] | None = None,
            processing: frozenset[str] = frozenset(), slots_body=_UNSET,
            management_reads: int | None = None):
    """VCO's llama-server: its public listing, its ``GET /models`` view and
    its ``GET /slots`` view (a slot processing for every id in ``processing``).

    ``slots_body``: every ``/slots`` answer instead (an exception is raised).
    ``management_reads``: ``GET /models`` answers that many times, then fails."""
    from urllib.parse import unquote

    from vco_lib.local_model_server.registry import load_registry, lookup, served_name

    held = {served_name(m) for m in models}
    states = management or {}
    busy = {spec.served_as for spec in map(lookup, processing) if spec is not None}

    reads = [0]

    def get_json(url, timeout):
        if url.endswith("/v1/models"):
            return {"object": "list", "data": [
                {"id": s.served_as, "owned_by": "llamacpp",
                 **({"context_length": s.context} if s.served_as in held else {})}
                for s in load_registry()]}
        if "/slots?model=" in url:
            if slots_body is not _UNSET:
                if isinstance(slots_body, BaseException):
                    raise slots_body
                return slots_body
            name = unquote(url.split("/slots?model=", 1)[1])
            return [{"id": 0, "id_task": 7 if name in busy else -1, "is_processing": name in busy}]
        assert url.endswith("/models"), url
        reads[0] += 1
        if management_reads is not None and reads[0] > management_reads:
            raise OSError("/models stopped answering")
        return {"object": "list", "data": [
            {"id": s.served_as, "owned_by": "llamacpp",
             "status": {"value": states.get(s.id, "unloaded")}}
            for s in load_registry()]}
    return get_json


def _remove(tmp_path, *, confirmed=True, env=None, owns=True, plan=(EMBED,),
            held=None, listing=None):
    """The legacy/Ollama-store path (no real delete: the URL is unroutable)."""
    _record(tmp_path)
    return lsm.remove(
        tmp_path, confirmed=confirmed, launcher_db=tmp_path / "absent.db",
        env={"VCT_LOCAL_SUMMARY_MODEL": "off"} if env is None else env,
        base_url="http://127.0.0.1:9",
        get_json=(listing or _tags)({TIER: 6_000_000_000} if held is None else held),
        owner=lambda: (owns, "VCO's own container vco_local_models" if owns else "adopted"),
        plan_models=lambda: plan)


def test_old_owned_ollama_store_removal_is_refused_with_accurate_guidance(tmp_path):
    """Only /models files are file-backed removals; an old Ollama store is not."""
    res = _remove(tmp_path)
    assert not res["ok"] and res["reason"] == "not_supported" and res["store"] == "ollama"
    assert f"ollama rm {TIER}" in res["error"] and "/models" in res["error"]


@pytest.mark.parametrize("kwargs,reason", [
    ({"confirmed": False}, "not_confirmed"),
    ({"env": {"VCT_LOCAL_SUMMARY_MODEL": "on"}}, "still_enabled"),
    ({"owns": False}, "not_owned"),
    ({"plan": (EMBED, TIER)}, "in_plan"),
])
def test_remove_refuses_without_deleting(tmp_path, kwargs, reason):
    res = _remove(tmp_path, **kwargs)
    assert not res["ok"] and res["reason"] == res["code"] == reason and res["error"]


@pytest.mark.parametrize("verb", ["status", "remove"])
def test_status_and_remove_turn_a_missing_local_models_key_into_a_refusal(tmp_path, verb):
    from vco_lib.local_model_server.api_key import LocalModelsKeyError

    def missing_key(_url, _timeout):
        raise LocalModelsKeyError("key file is missing")

    kwargs = dict(
        root=tmp_path, launcher_db=tmp_path / "absent.db",
        env={"VCT_LOCAL_SUMMARY_MODEL": "off"}, base_url="http://127.0.0.1:11435",
        get_json=missing_key, owner=lambda: pytest.fail("a key refusal must not inspect ownership"),
    )
    if verb == "remove":
        result = lsm.remove(confirmed=True, plan_models=lambda: (), **kwargs)
    else:
        result = lsm.status(**kwargs)
    assert result["ok"] is False
    assert result["code"] == "local_models_key_unavailable"
    assert "key file is missing" in result["error"]


def test_remove_refuses_a_server_whose_empty_listing_cannot_tell_its_kind(tmp_path):
    """An empty listing says neither "llama.cpp" nor "old Ollama": nothing is
    reported absent and nothing is touched."""
    res = _remove(tmp_path, held={})
    assert not res["ok"] and res["reason"] == "not_supported" and "cannot tell" in res["error"]


class _DefaultDest:
    pass


_DEFAULT_DEST = _DefaultDest()


def _file_remove(tmp_path, *, confirmed=True, env=None, owns=True, plan=(EMBED,),
                 held=None, management=None, file_bytes: bytes | None = b"model-bytes",
                 dest: Path | None | _DefaultDest = _DEFAULT_DEST,
                 keep_loaded=(), reload_error=None, listing=None,
                 processing: frozenset[str] = frozenset(), slots_body=_UNSET,
                 management_reads: int | None = None):
    """A file-backed removal against a temp /models dir and fake HTTP/settings."""
    from vco_lib.local_model_server.registry import lookup

    _record(tmp_path)
    spec = lookup(TIER)
    assert spec is not None
    actual_dest = tmp_path / "models" if isinstance(dest, _DefaultDest) else dest
    target = (actual_dest or tmp_path / "models") / spec.file
    if actual_dest is not None:
        actual_dest.mkdir(parents=True, exist_ok=True)
        (actual_dest / "unrelated.gguf").write_bytes(b"leave this file alone")
        if file_bytes is not None:
            target.write_bytes(file_bytes)
    reloads: list[str] = []

    def reload_server():
        reloads.append("reload")
        if reload_error is not None:
            raise reload_error

    models = {TIER: None} if held is None else held
    get_json = listing(models) if listing is not None else _router(
        models, management=management, processing=processing, slots_body=slots_body,
        management_reads=management_reads)
    res = lsm.remove(
        tmp_path, confirmed=confirmed, launcher_db=tmp_path / "absent.db",
        env={"VCT_LOCAL_SUMMARY_MODEL": "off"} if env is None else env,
        base_url="http://127.0.0.1:9", get_json=get_json,
        owner=lambda: (owns, "VCO's own container vco_local_models" if owns else "adopted"),
        plan_models=lambda: plan, dest=actual_dest, keep_loaded=lambda: keep_loaded,
        reload_server=reload_server)
    return res, target, reloads


def test_remove_unlinks_only_the_rows_file_and_reloads(tmp_path):
    res, target, reloads = _file_remove(tmp_path)
    assert res["ok"] and res["removed"] and res["reason"] == "removed"
    assert res["store"] == "file" and res["freed_bytes"] == len(b"model-bytes")
    assert res["warning"] is None and reloads == ["reload"]
    assert not target.exists()
    assert (target.parent / "unrelated.gguf").read_bytes() == b"leave this file alone"


@pytest.mark.parametrize("kwargs,reason", [
    ({"confirmed": False}, "not_confirmed"),
    ({"env": {"VCT_LOCAL_SUMMARY_MODEL": "on"}}, "still_enabled"),
    ({"plan": (EMBED, TIER)}, "in_plan"),
])
def test_file_removal_refusals_leave_the_file_and_do_not_reload(tmp_path, kwargs, reason):
    res, target, reloads = _file_remove(tmp_path, **kwargs)
    assert not res["ok"] and res["reason"] == reason
    assert target.read_bytes() == b"model-bytes" and reloads == []


@pytest.mark.parametrize("state", ["loaded", "loading"])
def test_file_removal_refuses_a_loaded_or_loading_model(tmp_path, state):
    res, target, reloads = _file_remove(tmp_path, management={TIER: state})
    assert not res["ok"] and res["reason"] == "in_use" and "Unload" in res["error"]
    assert target.read_bytes() == b"model-bytes" and reloads == []


def test_file_removal_refuses_a_llamacpp_server_vco_does_not_own(tmp_path):
    """L1-M1: llama.cpp is server software, not proof the server is VCO's —
    an adopted or user-run llama-server's files are never unlinked."""
    res, target, reloads = _file_remove(tmp_path, owns=False)
    assert not res["ok"] and res["reason"] == "not_owned" and res["store"] == "file"
    assert "does not run this local model server" in res["error"]
    assert target.read_bytes() == b"model-bytes" and reloads == []


def test_file_removal_refuses_an_unconfirmed_ownership(tmp_path):
    """An ownership the check could not answer (``None``) is not a yes."""
    _record(tmp_path)
    dest = tmp_path / "models"
    dest.mkdir()
    from vco_lib.local_model_server.registry import lookup

    spec = lookup(TIER)
    assert spec is not None
    (dest / spec.file).write_bytes(b"model-bytes")
    res = lsm.remove(tmp_path, confirmed=True, launcher_db=tmp_path / "absent.db",
                     env={lsm.ENV_SWITCH: "off"}, base_url="http://127.0.0.1:9",
                     get_json=_router({TIER: None}), owner=lambda: (None, "not checked"),
                     plan_models=lambda: (EMBED,), dest=dest, keep_loaded=lambda: (),
                     reload_server=lambda: pytest.fail("must not reload"))
    assert not res["ok"] and res["reason"] == "not_owned"
    assert (dest / spec.file).read_bytes() == b"model-bytes"


@pytest.mark.parametrize("kwargs,what", [
    ({"management": {EMBED: "loading"}}, "is loading"),
    ({"management": {EMBED: "loaded"}, "processing": frozenset({EMBED})}, "answering a request"),
])
def test_file_removal_refuses_while_another_model_is_loading_or_busy(tmp_path, kwargs, what):
    """L1-L1: the reload restarts the whole server, so a load or a request in
    flight on ANY model refuses the removal."""
    res, target, reloads = _file_remove(tmp_path, **kwargs)
    assert not res["ok"] and res["reason"] == "server_busy" and what in res["error"]
    assert target.read_bytes() == b"model-bytes" and reloads == []


@pytest.mark.parametrize("kwargs,what", [
    ({"slots_body": OSError("slots view unavailable")}, "slots could not be read"),
    ({"slots_body": {"error": "not a slot list"}}, "slots could not be read"),
    ({"slots_body": []}, "slots could not be read"),
    ({"management_reads": 1}, "activity view could not be read"),
    # Kimi R2 residual: PARTIALLY malformed answers are no evidence either.
    ({"slots_body": [{"id": 0, "id_task": -1, "is_processing": False}, "junk"]},
     "slots could not be read"),
    ({"slots_body": [{}]}, "slots could not be read"),
    ({"slots_body": [{"id": 0, "id_task": -1}]}, "slots could not be read"),
    ({"slots_body": [{"id": 0, "id_task": -1, "is_processing": "false"}]},
     "slots could not be read"),
    # Kimi R3: a row with only the flag is not a slot row.
    ({"slots_body": [{"is_processing": False}]}, "slots could not be read"),
    ({"slots_body": [{"id": "0", "id_task": -1, "is_processing": False}]}, "slots could not be read"),
])
def test_file_removal_fails_closed_when_idleness_cannot_be_confirmed(tmp_path, kwargs, what):
    """R1-M1: a loaded model whose ``/slots`` read throws, answers a non-list
    body or lists no slot — or an activity ``/models`` read that fails — is
    no evidence of idleness: the file stays and the server is not reloaded."""
    res, target, reloads = _file_remove(tmp_path, management={EMBED: "loaded"}, **kwargs)
    assert not res["ok"] and res["reason"] == res["code"] == "server_busy_unknown"
    assert what in res["error"] and "file stays" in res["error"]
    assert target.read_bytes() == b"model-bytes" and reloads == [] and not res["removed"]


def test_file_removal_goes_ahead_beside_an_idle_loaded_model(tmp_path):
    res, target, reloads = _file_remove(tmp_path, management={EMBED: "loaded"})
    assert res["ok"] and res["removed"] and not target.exists() and reloads == ["reload"]


def test_file_removal_decides_presence_from_the_disk_not_the_listing(tmp_path):
    """L1-L2: a router list that does not show the model (stale after a
    refused restart) does not make a file on disk "absent"."""
    res, target, reloads = _file_remove(tmp_path, held={})
    assert res["ok"] and res["removed"] and res["reason"] == "removed"
    assert not target.exists() and reloads == ["reload"]


def test_file_removal_refuses_a_keep_loaded_model(tmp_path):
    res, target, reloads = _file_remove(tmp_path, keep_loaded=(TIER,))
    assert not res["ok"] and res["reason"] == "keep_loaded" and "Keep loaded" in res["error"]
    assert target.read_bytes() == b"model-bytes" and reloads == []


def test_file_removal_refuses_an_unreadable_management_listing(tmp_path):
    from vco_lib.local_model_server.registry import lookup

    spec = lookup(TIER)
    assert spec is not None

    def no_management(url, timeout):
        if url.endswith("/v1/models"):
            return _router({TIER: None})(url, timeout)
        raise OSError("management view unavailable")

    _record(tmp_path)
    dest = tmp_path / "models"
    dest.mkdir()
    target = dest / spec.file
    target.write_bytes(b"model-bytes")
    res = lsm.remove(tmp_path, confirmed=True, launcher_db=tmp_path / "absent.db",
                     env={lsm.ENV_SWITCH: "off"}, base_url="http://127.0.0.1:9",
                     get_json=no_management, owner=lambda: (True, "owned"),
                     plan_models=lambda: (EMBED,), dest=dest, keep_loaded=lambda: (),
                     reload_server=lambda: pytest.fail("an unreadable /models view must not reload"))
    assert not res["ok"] and res["reason"] == "models_unreachable"
    assert target.read_bytes() == b"model-bytes"


def test_file_removal_refuses_a_named_volume_models_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("VCT_LOCAL_MODELS_SOURCE", raising=False)
    (tmp_path / "infrastructure").mkdir()
    res, target, reloads = _file_remove(tmp_path, dest=None)
    assert not res["ok"] and res["reason"] == "store_unreachable"
    assert "install.py --update" in res["error"]
    assert not target.exists() and reloads == []


def test_file_removal_refuses_a_foreign_server_without_unlinking(tmp_path):
    res, target, reloads = _file_remove(tmp_path, owns=False, listing=_tags)
    # The owned-container check is the existing foreign/adopted-server guard.
    assert not res["ok"] and res["reason"] == "not_owned"
    assert target.read_bytes() == b"model-bytes" and reloads == []


def test_file_removal_refuses_a_file_another_registry_row_names(tmp_path, monkeypatch):
    from dataclasses import replace
    from vco_lib.local_model_server import registry

    rows = registry.load_registry()
    summary = registry.lookup(TIER)
    other = registry.lookup(GEMMA)
    assert summary is not None and other is not None
    duplicate = replace(other, file=summary.file)
    monkeypatch.setattr(registry, "load_registry", lambda: (*rows, duplicate))
    res, target, reloads = _file_remove(tmp_path)
    assert not res["ok"] and res["reason"] == "shared_file"
    assert target.read_bytes() == b"model-bytes" and reloads == []


def test_file_removal_of_an_absent_file_is_a_no_op_without_reload(tmp_path):
    res, target, reloads = _file_remove(tmp_path, file_bytes=None)
    assert res["ok"] and not res["removed"] and res["reason"] == "absent"
    assert not target.exists() and reloads == []


def test_post_unlink_reload_failure_is_truthful_and_never_rolled_back(tmp_path):
    res, target, reloads = _file_remove(tmp_path, reload_error=OSError("restart refused"))
    assert res["ok"] and res["removed"] and res["reason"] == "removed"
    assert res["warning"] and "removed" in res["warning"] and "restart refused" in res["warning"]
    assert not target.exists() and reloads == ["reload"]


def test_file_removal_refuses_an_unregistered_model_before_any_http(tmp_path, monkeypatch):
    monkeypatch.setattr(lsm, "target_model", lambda _root: ("someone-elses-model:1b", "test"))
    res = lsm.remove(tmp_path, confirmed=True, env={lsm.ENV_SWITCH: "off"},
                     plan_models=lambda: (),
                     get_json=lambda *_a: pytest.fail("an unregistered model must not reach HTTP"))
    assert not res["ok"] and res["reason"] == "unregistered"


def test_file_removal_refuses_an_unreachable_server_without_unlinking(tmp_path):
    def down(url, timeout):
        raise OSError("refused")

    res, target, reloads = _file_remove(tmp_path, listing=lambda _models: down)
    assert not res["ok"] and res["reason"] == "ollama_unreachable"
    assert target.read_bytes() == b"model-bytes" and reloads == []


def test_default_file_reload_uses_the_owned_server_reload_helper(monkeypatch, tmp_path):
    from vco_lib import local_models_ops as op

    seen: list[object] = []
    monkeypatch.setattr(op, "_machine_runtime", lambda _root: "podman")
    monkeypatch.setattr(op, "_machine_ollama_row", lambda _db: {"name": "local_models"})
    monkeypatch.setattr(op, "wait_ready", lambda *a, **k: seen.append("waited"))
    monkeypatch.setattr(op, "restart_owned_local_models",
                        lambda *a: seen.append(a) or (op.RESTARTED, "restarted"))
    lsm._reload_file_server(tmp_path, None, "http://127.0.0.1:9", None)
    assert seen == [(tmp_path, "podman", {"name": "local_models"}), "waited"]

    monkeypatch.setattr(op, "restart_owned_local_models", lambda *a: (op.NOT_OWNED, "adopted, left alone"))
    with pytest.raises(RuntimeError, match="left alone"):
        lsm._reload_file_server(tmp_path, None, "http://127.0.0.1:9", None)


def test_restart_bound_is_the_one_restart_owned_local_models_uses(tmp_path):
    """The removal budget reads the restart bound from where the restart
    takes it — a changed bound changes both."""
    from types import SimpleNamespace

    from vco_lib import containers as _c
    from vco_lib import local_models_ops as op

    seen: dict[str, object] = {}

    def run(argv, **kwargs):
        if argv[1] == "restart":
            seen["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    (tmp_path / "infrastructure").mkdir()
    (tmp_path / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
    own = _c.own_compose_project(tmp_path)
    row = SimpleNamespace(mode="vco_managed", container_name="vco_local_models", url="")
    outcome, _detail = op.restart_owned_local_models(
        tmp_path, "podman", row, run=run, find=lambda *_a, **_k: "vco_local_models",
        identity=lambda *_a, **_k: _c.ComposeIdentity(project=own))
    assert outcome == op.RESTARTED and seen["timeout"] == op.RESTART_TIMEOUT_S


def test_launcher_removal_timeout_exceeds_the_python_worst_case():
    """L1-M2: the launcher does not kill the child when its ceiling fires, so
    a ceiling below the removal's worst case shows a finished removal as an
    error. Parity: the Rust constant must exceed the Python budget, which is
    built from the restart and wait bounds the reload really uses."""
    import re

    from vco_lib import local_models_ops as op

    rs = (REPO_ROOT / "launcher/src-tauri/src/commands/local_summary_model.rs").read_text(encoding="utf-8")
    m = re.search(r"pub const REMOVE_TIMEOUT_SECS: u64 = (\d+);", rs)
    assert m, "REMOVE_TIMEOUT_SECS not found in local_summary_model.rs"
    worst = lsm.remove_worst_case_s()
    assert worst >= op.RESTART_TIMEOUT_S + op.RELOAD_WAIT_S + lsm.REMOVE_STEPS_BOUND_S
    assert int(m.group(1)) > worst + 60, (int(m.group(1)), worst)


def _parity_cases():
    doc = json.loads((REPO_ROOT / "tests/fixtures/keep_loaded_parity.json").read_text(encoding="utf-8"))
    return [pytest.param(c, id=c["name"]) for c in doc["cases"]]


@pytest.mark.parametrize("case", _parity_cases())
def test_keep_loaded_parser_matches_the_shared_parity_fixture(case):
    """L1-L6: the same fixture runs against the Rust ``resolve``
    (local_models_keep_loaded.rs ``resolve_matches_the_shared_parity_fixture``)."""
    ids, invalid = lsm.parse_keep_loaded(case["stored"])
    assert (list(ids), invalid) == (case["ids"], case["invalid"])


def test_keep_loaded_reader_uses_the_launcher_app_state(tmp_path):
    db = make_launcher_db(tmp_path, projects=[], app_state={
        "embedding.active_profile": "qwen3",
        lsm.APP_STATE_KEY: "false",
        "local_models.keep_loaded": json.dumps([TIER]),
    })
    assert lsm._keep_loaded(db) == (TIER,)


# ── status, vco doctor, low disk ───────────────────────────────────────────


def _status(tmp_path, env, held, listing=None, owns=True, on_disk: int | None = None):
    """``on_disk``: the size of the model file to place in /models (sparse),
    ``None`` = no file."""
    from vco_lib.local_model_server.registry import lookup

    _record(tmp_path)
    dest = tmp_path / "models"
    dest.mkdir(exist_ok=True)
    spec = lookup(TIER)
    assert spec is not None
    target = dest / spec.file
    if on_disk is not None:
        with open(target, "wb") as fh:
            fh.truncate(on_disk)
    elif target.exists():
        target.unlink()
    return lsm.status(tmp_path, launcher_db=tmp_path / "absent.db", env=env,
                      base_url="http://127.0.0.1:9", get_json=(listing or _router)(held),
                      owner=lambda: (owns, "VCO's own container" if owns else "adopted"),
                      dest=dest)


def test_status_reports_setting_model_and_presence(tmp_path):
    st = _status(tmp_path, {"VCT_LOCAL_SUMMARY_MODEL": "off"}, {TIER: None}, on_disk=5680522464)
    assert st["ok"] and st["enabled"] is False and st["source"] == "env"
    # Presence and size from the file in /models.
    assert st["model"] == TIER and st["present"] is True and st["size_bytes"] == 5680522464
    assert st["in_store"] is True
    assert st["vco_owns_ollama"] is True and st["foreign_server"] is None and st["store"] == "file"
    line = lsm.describe(st)
    assert "OFF" in line and "5.3 GB" in line and "remove it" in line
    assert _status(tmp_path, {}, {})["present"] is False


@pytest.mark.parametrize("held,on_disk,present", [
    ({}, 1234, True),          # the router's list is stale: the file is there
    ({TIER: None}, None, False),  # the router still lists it: the file is gone
])
def test_status_presence_of_a_file_model_comes_from_the_disk(tmp_path, held, on_disk, present):
    """L1-L2: "Downloaded" is the file in /models, not the server's list."""
    st = _status(tmp_path, {lsm.ENV_SWITCH: "off"}, held, on_disk=on_disk)
    assert st["store"] == "file" and st["present"] is present and st["in_store"] is present
    if present:
        assert st["size_bytes"] == on_disk


def test_status_of_a_named_volume_models_dir_says_removal_is_unavailable(tmp_path, monkeypatch):
    """R1-L1: when ``/models`` is a container volume the host cannot read,
    status names why VCO cannot remove the model (the launcher's canRemove
    keys on it), while presence still comes from the server's list."""
    monkeypatch.delenv("VCT_LOCAL_MODELS_SOURCE", raising=False)
    _record(tmp_path)
    (tmp_path / "infrastructure").mkdir()
    st = lsm.status(tmp_path, launcher_db=tmp_path / "absent.db", env={lsm.ENV_SWITCH: "off"},
                    base_url="http://127.0.0.1:9", get_json=_router({TIER: None}),
                    owner=lambda: (True, "VCO's own container"))
    assert st["store"] == "file" and st["present"] is True and st["in_store"] is True
    assert st["store_unreachable"] and "install.py --update" in st["store_unreachable"]
    line = lsm.describe(st)
    assert "VCO cannot remove it from here" in line and "remove it from launcher" not in line
    # A host directory leaves nothing unreachable.
    assert _status(tmp_path, {lsm.ENV_SWITCH: "off"}, {TIER: None}, on_disk=10)["store_unreachable"] is None


def test_status_of_a_server_vco_does_not_run_offers_no_removal(tmp_path):
    st = _status(tmp_path, {lsm.ENV_SWITCH: "off"}, {TIER: None}, owns=False, on_disk=10)
    assert st["store"] == "file" and st["present"] is True and st["vco_owns_ollama"] is False
    line = lsm.describe(st)
    assert "does not run" in line and "remove it from launcher" not in line


def test_status_names_an_adopted_ollama_and_the_doctor_flags_it(tmp_path):
    """v0.2.111 review round 2 (L1-M2): an adopted Ollama holding the tag is
    NOT "downloaded" for VCO — its names are not the ones VCO sends. It still
    HOLDS the tag (``in_store``), which the Preferences row's guidance uses."""
    st = _status(tmp_path, {lsm.ENV_SWITCH: "off"}, {TIER: None}, listing=_tags, owns=False)
    assert st["present"] is False and st["store"] == "foreign" and "Ollama 0.40.5" in st["foreign_server"]
    assert st["in_store"] is True and f"ollama rm {TIER}" in lsm.describe(st)
    assert _status(tmp_path, {}, {}, listing=_tags, owns=False)["in_store"] is False
    res = doctor.DoctorResolvers(local_summary_status=lambda: st)
    probe, _scopes = doctor.PROBES["local_summary_model"]
    [f] = probe(tmp_path, res, {})
    assert f.status == doctor.STATUS_PROBLEM and "Ollama 0.40.5" in f.summary


def test_status_distinguishes_a_vco_owned_old_ollama_store(tmp_path):
    st = _status(tmp_path, {}, {TIER: None}, listing=_tags, owns=True)
    assert st["store"] == "ollama" and st["vco_owns_ollama"] is True and st["in_store"] is True


def test_status_with_ollama_down_is_unknown_not_absent(tmp_path):
    _record(tmp_path)

    def down(url, timeout):
        raise OSError("refused")

    st = lsm.status(tmp_path, launcher_db=tmp_path / "absent.db", env={}, base_url="http://x",
                    get_json=down, owner=lambda: (None, "n/a"))
    assert st["present"] is None and "presence unknown" in lsm.describe(st)


def test_vco_doctor_reports_the_setting(tmp_path):
    st = _status(tmp_path, {}, {})
    res = doctor.DoctorResolvers(local_summary_status=lambda: st)
    probe, scopes = doctor.PROBES["local_summary_model"]
    assert doctor.SCOPE_FULL in scopes
    [f] = probe(tmp_path, res, {})
    assert f.status == doctor.STATUS_OK and "local summary model ON" in f.summary
    [f] = probe(tmp_path, doctor.DoctorResolvers(local_summary_status=lambda: None), {})
    assert f.status == doctor.STATUS_UNKNOWN


def test_low_disk_remediation_names_the_switch():
    text = doctor._disk_remediation([{"path": "/data"}], 2.0)
    assert "VCT_LOCAL_SUMMARY_MODEL=off" in text and "Local summary model" in text


def test_summary_model_json_carries_ok_for_the_launcher_seam():
    """`get_summary_model_info` goes through `run_vco_lib_json`, which reads
    an answer without `"ok": true` as a refusal."""
    from vco_lib import summary_model

    buf = io.StringIO()
    with redirect_stdout(buf):
        summary_model.main(["--json"])
    assert json.loads(buf.getvalue())["ok"] is True


@pytest.mark.parametrize("entry,what", [
    ({"id": "m", "owned_by": "llamacpp"}, "status could not be read"),
    ({"id": "m", "status": {"value": "warming"}}, "status could not be read"),
    ({"id": "m", "status": {}}, "status could not be read"),
    ({"status": {"value": "loaded"}}, "malformed"),
    ("junk", "malformed"),
    # Kimi R4: an empty id names no model.
    ({"id": "", "status": {"value": "loaded"}}, "malformed"),
    ({"id": "   ", "status": {"value": "loaded"}}, "malformed"),
])
def test_busy_models_treats_a_malformed_models_entry_as_unknown(entry, what):
    """Kimi R2 residual: a ``/models`` entry whose status cannot be read (or
    that is not an entry at all) is not an idle model — even when its slots
    would say busy, the removal must not be able to skip it."""
    def get_json(url, timeout):
        if "/slots?model=" in url:
            return [{"id": 0, "id_task": 7, "is_processing": True}]
        return {"object": "list", "data": [entry]}

    busy, unknown = lsm._busy_models("http://127.0.0.1:9", get_json, {"data": []})
    assert busy == [] and len(unknown) == 1 and what in unknown[0], (busy, unknown)


def test_busy_models_reads_a_well_formed_idle_server_as_idle():
    def get_json(url, timeout):
        if "/slots?model=" in url:
            return [{"id": 0, "id_task": -1, "is_processing": False}]
        return {"object": "list", "data": [
            {"id": "a", "status": {"value": "loaded"}},
            {"id": "b", "status": {"value": "unloaded", "failed": True}},
            {"id": "c", "status": "unloaded"}]}

    assert lsm._busy_models("http://127.0.0.1:9", get_json, {"data": []}) == ([], [])


def test_busy_models_counts_a_model_loading_in_its_own_read():
    """Kimi R3: the strict ``/models`` read is the one the decision uses — a
    model that is ``loading`` there is busy even if an earlier read missed it."""
    def get_json(url, timeout):
        if "/slots?model=" in url:
            return [{"id": 0, "id_task": -1, "is_processing": False}]
        return {"object": "list", "data": [{"id": "m", "status": {"value": "loading"}}]}

    busy, unknown = lsm._busy_models("http://127.0.0.1:9", get_json, {"data": []})
    assert unknown == [] and busy == ["m is loading"], (busy, unknown)
