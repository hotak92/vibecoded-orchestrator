# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Summaries use the KG commit reviewer's model ladder (owner 2026-12-23).

* the cloud tiers ARE ``[fallback] gateway_rungs`` of
  ``vco_lib/kg_reviewer_config.toml`` — order and models, no second table;
* the models of that ladder think: the token budget and the timeout leave room
  for the text, and a reply without a complete text (nothing but thinking, or
  cut at ``max_tokens``) is never a summary — the next tier answers;
* VCO names itself to the vendors (Kimi refuses the default library name);
* a provider the user switched off in the launcher is not called.

No network: ``urlopen`` is replaced; ``tests/fixtures/summary_ladder/
vendor-replies-2026-12-23.json`` holds recorded live answers.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

from vco_lib import kg_reviewer_model

ROOT = Path(__file__).resolve().parent.parent
SB_PATH = ROOT / "templates" / "scripts" / "summary_backends.py"
FIXTURE = ROOT / "tests" / "fixtures" / "summary_ladder" / "vendor-replies-2026-12-23.json"
RUNGS = kg_reviewer_model.gateway_rung_models()


def _load(name: str = "_v02113_sb", stem: str = "summary_backends") -> types.ModuleType:
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, SB_PATH.with_name(f"{stem}.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def sb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Fresh module, isolated state dir, every vendor keyed, no other tier."""
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "state"))
    for key in ("KG_SUMMARY_BACKEND", "CODE_SUMMARY_BACKEND", "KG_SUMMARY_TIMEOUT",
                "VCO_SUMMARY_BREAKER", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    mod = _load()
    lines: "list[str]" = []
    mod.set_logger(lines.append)
    setattr(mod, "log_lines", lines)
    for probe in ("cli_available", "ollama_available", "openai_available",
                  "api_available"):
        monkeypatch.setattr(mod, probe, lambda: False)
    from model_router.vendors import VENDORS

    resolver = SimpleNamespace(resolve=lambda _v: SimpleNamespace(key="k-TEST"))
    monkeypatch.setattr(mod, "_load_gateway_registry",
                        lambda: (VENDORS, "2023-06-01", resolver))
    monkeypatch.setattr(mod, "_vendor_switched_off", lambda _v: False)
    return mod


class _Reply(io.BytesIO):
    status = 200


def _answers(monkeypatch, sb, by_model: dict) -> "list[dict]":
    """Answer each model's request from *by_model* (a reply dict, or an
    exception to raise); returns the requests sent, in order."""
    sent: "list[dict]" = []

    def _urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        sent.append({"url": req.full_url, "body": body, "timeout": timeout,
                     "headers": {k.lower(): v for k, v in req.header_items()}})
        answer = by_model[body["model"]]
        if isinstance(answer, Exception):
            raise answer
        return _Reply(json.dumps(answer).encode("utf-8"))

    monkeypatch.setattr(sb.urllib.request, "urlopen", _urlopen)
    return sent


def _text(text: str, stop: str = "end_turn") -> dict:
    return {"content": [{"type": "thinking", "thinking": "hm"},
                        {"type": "text", "text": text}], "stop_reason": stop}


NO_TEXT = {"content": [{"type": "thinking", "thinking": "hm " * 90}],
           "stop_reason": "max_tokens"}
KIMI, GLM, DEEPSEEK = (model for _vendor, model in RUNGS)


# ── one table ──────────────────────────────────────────────────────────────


def test_the_cloud_tiers_are_the_reviewers_rungs(sb):
    assert tuple(sb.cloud_vendor_rungs().items()) == RUNGS, (
        "a vendor listed twice would lose its second model here")
    assert [v for v, _m in RUNGS] == ["kimi", "zai", "qwen"]


def test_changing_the_reviewers_table_changes_the_summaries(sb, monkeypatch):
    monkeypatch.setattr(kg_reviewer_model, "gateway_rung_models",
                        lambda: (("qwen", "m-one"), ("kimi", "m-two")))
    sb.reset_backend_cache()
    assert sb.select_backend() == "qwen"
    assert sb.tier_model("kimi") == "m-two"
    assert not sb.is_valid_backend("zai")


def test_every_rung_is_an_id_its_vendor_row_declares():
    from model_router.vendors import VENDORS

    for vendor_id, model in RUNGS:
        row = VENDORS[vendor_id]
        assert model in {*(row.static_ids or ()), *(row.verified_ids or ())} or (
            model in (ROOT / "claude_mcp_servers" / "model_router"
                      / "static_catalog.json").read_text(encoding="utf-8")), model


# ── the request ────────────────────────────────────────────────────────────


def test_the_budget_and_the_timeout_leave_room_for_a_thinking_model(sb, monkeypatch):
    sent = _answers(monkeypatch, sb, {KIMI: _text("Summarises the note.")})
    assert sb.call_llm("p") == "Summarises the note."
    assert sent[0]["body"]["max_tokens"] >= 8192
    # Kimi K3.1 Pro writes ~31 tokens/s: the whole budget must fit.
    assert sent[0]["timeout"] >= sent[0]["body"]["max_tokens"] / 31
    seed = json.loads((ROOT / "claude_mcp_servers" / "model_router"
                       / "chat_model_context.seed.json").read_text(encoding="utf-8"))
    for _vendor, model in RUNGS:
        limit = seed["models"][model].get("max_output") or 0
        assert not limit or sb.VENDOR_MAX_TOKENS <= limit, model


def test_an_explicit_timeout_wins(monkeypatch):
    monkeypatch.setenv("KG_SUMMARY_TIMEOUT", "45")
    assert _load("_v02113_sb_timeout").VENDOR_TIMEOUT_S == 45


def test_vco_names_itself_never_a_library_or_another_client(sb, monkeypatch):
    sent = _answers(monkeypatch, sb, {KIMI: _text("Summarises the note.")})
    sb.call_llm("p")
    agent = sent[0]["headers"]["user-agent"].lower()
    assert "vibecoded-orchestrator" in agent
    assert "urllib" not in agent and "claude" not in agent


def test_an_effort_a_route_rejects_is_translated(sb, monkeypatch):
    """The gateway's own table: QwenCloud answers 400 to glm-5.3 at medium."""
    monkeypatch.setattr(kg_reviewer_model, "gateway_rung_models",
                        lambda: (("qwen", "glm-5.3"),))
    sb.reset_backend_cache()
    sent = _answers(monkeypatch, sb, {"glm-5.3": _text("Summarises the note.")})
    sb.call_llm("p")
    assert sent[0]["body"]["output_config"] == {"effort": "high"}


def test_a_provider_switched_off_is_not_called(sb, monkeypatch):
    monkeypatch.setattr(sb, "_vendor_switched_off", lambda v: v == "kimi")
    sent = _answers(monkeypatch, sb, {GLM: _text("Summarises the note.")})
    assert sb.call_llm("p") == "Summarises the note."
    assert [s["body"]["model"] for s in sent] == [GLM]


def test_the_switch_is_the_gateways_own(monkeypatch):
    from model_router import provider_switch

    monkeypatch.setattr(provider_switch, "disabled_vendors",
                        lambda: frozenset({"zai"}))
    mod = _load("_v02113_sb_switch")
    assert mod._vendor_switched_off("zai") and not mod._vendor_switched_off("kimi")


# ── a reply that is not a summary ──────────────────────────────────────────


@pytest.mark.parametrize("bad", [
    NO_TEXT,
    {"content": [], "stop_reason": "end_turn"},
    _text("The note describes how the", stop="max_tokens"),
], ids=["only-thinking", "empty", "cut"])
def test_an_incomplete_reply_moves_the_item_down(sb, monkeypatch, bad):
    sent = _answers(monkeypatch, sb, {KIMI: bad, GLM: _text("Summarises the note.")})
    assert sb.call_llm("p") == "Summarises the note."
    assert [s["body"]["model"] for s in sent] == [KIMI, GLM]
    # The sidecar names the tier that answered; the vendor is not demoted and
    # the next item starts at it again.
    assert sb.served_backend() == "zai"
    assert sb.breaker_state("kimi") is None
    assert sb.select_backend() == "kimi"


def test_a_run_of_incomplete_replies_demotes_the_vendor(sb, monkeypatch):
    sent = _answers(monkeypatch, sb, {KIMI: NO_TEXT, GLM: _text("Summarises the note.")})
    for _ in range(4):
        sb.call_llm("p")
    assert [s["body"]["model"] for s in sent].count(KIMI) == 3
    assert sb.breaker_state("kimi")["reason"] == "other"


def test_when_every_vendor_is_incomplete_nothing_is_stored(sb, monkeypatch):
    """And the walk goes on: "no backend available" would end the launcher's
    whole run (kg_summary.rs NO_BACKEND_MARKER)."""
    _answers(monkeypatch, sb, {KIMI: NO_TEXT, GLM: NO_TEXT, DEEPSEEK: NO_TEXT})
    with pytest.raises(sb.IncompleteReply):
        sb.call_llm("p")
    assert not any("no backend available" in line for line in sb.log_lines)
    assert sb.select_backend() == "kimi"


def test_a_pinned_vendor_is_never_substituted(sb, monkeypatch):
    monkeypatch.setenv("KG_SUMMARY_BACKEND", "kimi")
    sent = _answers(monkeypatch, sb, {KIMI: NO_TEXT})
    with pytest.raises(sb.IncompleteReply):
        sb.call_llm("p")
    assert len(sent) == 1


def test_a_vendor_quota_refusal_falls_through_for_the_window(sb, monkeypatch):
    """Kimi says it with HTTP 403 (``model_router/quota.py``)."""
    refusal = urllib.error.HTTPError(
        "https://k.example/v1/messages", 403, "Forbidden", Message(),
        io.BytesIO(b'{"error":{"type":"permission_error","message":'
                   b'"You\'ve reached your 5-hour usage limit"}}'))
    sent = _answers(monkeypatch, sb, {KIMI: refusal, GLM: _text("Summarises the note.")})
    assert sb.call_llm("p") == "Summarises the note."
    assert sb.breaker_state("kimi")["reason"] == "quota"
    sb.call_llm("p")
    assert [s["body"]["model"] for s in sent] == [KIMI, GLM, GLM]


def test_a_plan_without_the_model_falls_through(sb, monkeypatch):
    """Recorded live 2026-12-23: QwenCloud's answer when the plan does not
    include the model (HTTP 403)."""
    refusal = urllib.error.HTTPError(
        "https://q.example/v1/messages", 403, "Forbidden", Message(),
        io.BytesIO(b'{"code":"AccessDenied.Unpurchased","message":"Access to '
                   b'model denied. Please make sure you are eligible for using '
                   b'the model.","request_id":"r"}'))
    monkeypatch.setattr(sb, "_vendor_available", lambda v: v == "qwen")
    monkeypatch.setattr(sb, "ollama_available", lambda: True)
    monkeypatch.setattr(sb, "call_ollama", lambda p, **_k: "Summarises the note.")
    _answers(monkeypatch, sb, {DEEPSEEK: refusal})
    assert sb.call_llm("p") == "Summarises the note."
    assert sb.breaker_state("qwen")["reason"] == "auth"


@pytest.mark.parametrize("vendor, model", [r for r in RUNGS if r[0] != "qwen"])
def test_recorded_live_replies_read_as_summaries(sb, monkeypatch, vendor, model):
    recorded = json.loads(FIXTURE.read_text(encoding="utf-8"))[vendor]
    monkeypatch.setenv("KG_SUMMARY_BACKEND", vendor)
    _answers(monkeypatch, sb, {model: recorded})
    assert "circuit breaker" in sb.call_llm("p").lower()


def test_the_recorded_deepseek_shape_is_read(sb, monkeypatch):
    recorded = json.loads((ROOT / "tests" / "fixtures" / "model_router"
                           / "medium-qwen-deepseek-1214-2026-12-19.body"
                           ).read_text(encoding="utf-8"))
    _answers(monkeypatch, sb, {DEEPSEEK: recorded})
    assert sb._call_vendor("qwen", "p") == "OK"


@pytest.mark.parametrize("bad", [NO_TEXT, _text("The note describes how the", stop="max_tokens")],
                         ids=["no-text", "cut"])
def test_a_run_whose_last_tier_gives_no_text_is_not_a_failed_run(
        sb, monkeypatch, tmp_path, capsys, bad):
    """The vendor is demoted at the third note; the notes after it end the same
    way, without another call. An ``error:`` would record a failed refresh at
    every sync (exit 1)."""
    gen = _load("_v02113_gen_last_tier", "generate-kg-summary")
    monkeypatch.setattr(gen, "_sb", sb)
    monkeypatch.setattr(sb, "_vendor_available", lambda v: v == "kimi")
    sent = _answers(monkeypatch, sb, {KIMI: bad})
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    for i in range(6):
        (knowledge / f"n{i}.md").write_text(
            f"---\ntitle: N{i}\n---\n\n" + "The scheduler retries a job. " * 40,
            encoding="utf-8")

    def run(*argv) -> int:
        monkeypatch.setattr(sys, "argv", ["generate-kg-summary.py", *argv,
                                          "--knowledge-dir", str(knowledge)])
        with pytest.raises(SystemExit) as done:
            gen.main()
        return int(done.value.code or 0)

    assert run("--all") == 0
    out = capsys.readouterr().out
    assert out.count("NON-ANSWER") == 6 and "ERROR" not in out, out
    assert len(sent) == 3
    assert not (knowledge / ".node_formats.json").exists()
    sb.reset_breaker(persisted=True)
    sb.reset_backend_cache()
    assert run(str(knowledge / "n0.md")) == 1, "one named note: the caller is told"


def test_a_quota_refusal_of_the_last_tier_is_still_a_failure(sb, monkeypatch):
    monkeypatch.setattr(sb, "_vendor_available", lambda v: v == "kimi")
    sb.trip_backend("kimi", "quota")
    with pytest.raises(RuntimeError, match="no backend available") as err:
        sb.call_llm("p")
    assert not isinstance(err.value, sb.IncompleteReply)
