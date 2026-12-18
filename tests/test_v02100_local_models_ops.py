# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.100 AD-6 / L1-F14 — verified model presence and a wait that can fail.

v0.2.111: the local model server is llama.cpp's router; presence is read from
``/v1/models`` and a missing model goes to the provisioning step (the server
cannot download). Everything runs against :class:`FakeOllama` (the injectable
HTTP layer) — no test here can reach a real server.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Mapping

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import install  # noqa: E402
from vco_lib import local_models_ops as op  # noqa: E402
from vco_lib.embedding_pull_plan import PullPlan  # noqa: E402

BASE = "http://127.0.0.1:19999"
QWEN = "qwen3-embedding:0.6b"
ARCTIC = "snowflake-arctic-embed2:latest"
# v0.2.111 review round 2: arctic is marked not loading on the pinned build,
# so presence tests use jina as their second embedder.
JINA = "unclemusclez/jina-embeddings-v2-base-code:latest"
GEMMA = "gemma4:e4b"


class FakeOllama:
    """A scripted local model server (v0.2.111: llama-server's router):
    ``present`` models are listed by ``/v1/models`` with the ``context_length``
    the router reports for a file it could read; every other registry model is
    listed WITHOUT one (a preset model whose file is missing). ``outcomes``
    scripts the provisioning step per model: an Exception / an error string
    fails it, anything else (default) makes the model present unless
    ``list_after_provision`` is False."""

    def __init__(self, present=(), outcomes: Mapping[str, Any] | None = None,
                 ready: bool = True, list_after_provision: bool = True) -> None:
        self.present = set(present)
        self.outcomes = dict(outcomes or {})
        self.ready = ready
        self.list_after_provision = list_after_provision
        self.pulled: list[str] = []
        self.gets: list[str] = []

    def get_json(self, url: str, timeout: float) -> Any:
        from vco_lib.local_model_server.registry import load_registry, served_name

        self.gets.append(url)
        if not self.ready:
            raise OSError("connection refused")
        assert url == f"{BASE}/v1/models", url
        data = [{"id": spec.served_as, "owned_by": "llamacpp", "status": {"value": "unloaded"}}
                for spec in load_registry()]
        for entry in data:
            if any(served_name(m) == entry["id"] for m in self.present):
                entry["context_length"] = 8192
        listed = {e["id"] for e in data}
        data += [{"id": m, "owned_by": "llamacpp", "context_length": 8192}
                 for m in sorted(self.present) if served_name(m) not in listed]
        return {"object": "list", "data": data}

    def provision(self, model: str) -> None:
        self.pulled.append(model)
        outcome = self.outcomes.get(model)
        if isinstance(outcome, Exception):
            raise op.PullFailed(str(outcome))
        if isinstance(outcome, str):
            raise op.PullFailed(outcome)
        if self.list_after_provision:
            self.present.add(model if ":" in model else f"{model}:latest")


def test_present_models_are_skipped_not_reprovisioned():
    fake = FakeOllama(present={QWEN, GEMMA})
    lines: list[str] = []
    res = op.ensure(BASE, [QWEN, GEMMA], load_bearing=[QWEN], http=fake, out=lines.append,
                    provision=fake.provision)
    assert fake.pulled == []
    assert res.present == [QWEN, GEMMA] and res.pulled == []
    assert f"  {QWEN} ... present" in lines


def test_missing_model_is_provisioned_and_verified_after():
    fake = FakeOllama(present={QWEN})
    res = op.ensure(BASE, [QWEN, JINA], load_bearing=[QWEN, JINA], http=fake,
                    out=lambda _s: None, provision=fake.provision)
    assert fake.pulled == [JINA] and res.pulled == [JINA]
    assert fake.gets.count(f"{BASE}/v1/models") == 2  # before AND after


def test_a_missing_model_with_no_provisioning_step_names_where_the_server_looks():
    """The server cannot download: without a provisioning step a missing model
    FAILS (never "present"), naming the file the router reads."""
    fake = FakeOllama(present={QWEN})
    res = op.ensure(BASE, [QWEN, GEMMA], load_bearing=[QWEN], http=fake, out=lambda _s: None)
    assert res.present == [QWEN] and fake.pulled == []
    assert "/models/gemma-4-E4B_q4_0-it.gguf" in res.failed[GEMMA]


def test_a_failed_provisioning_is_a_failure():
    fake = FakeOllama(outcomes={ARCTIC: "file does not exist"})
    with pytest.raises(op.OllamaPullError) as ei:
        op.ensure(BASE, [ARCTIC], load_bearing=[ARCTIC], http=fake, out=lambda _s: None,
                  provision=fake.provision)
    assert "file does not exist" in ei.value.failed[ARCTIC]


def test_success_but_not_listed_afterwards_is_a_failure():
    fake = FakeOllama(list_after_provision=False)
    with pytest.raises(op.OllamaPullError) as ei:
        op.ensure(BASE, [QWEN], load_bearing=[QWEN], http=fake, out=lambda _s: None,
                  provision=fake.provision)
    assert "does not list it as readable" in ei.value.failed[QWEN]


def test_inference_failure_is_returned_not_raised_and_all_models_attempted():
    fake = FakeOllama(outcomes={GEMMA: OSError("reset")})
    res = op.ensure(BASE, [GEMMA, QWEN], load_bearing=[QWEN], http=fake, out=lambda _s: None,
                    provision=fake.provision)
    assert fake.pulled == [GEMMA, QWEN]
    assert set(res.failed) == {GEMMA} and res.pulled == [QWEN]


def test_embedding_failure_raised_after_attempting_the_rest():
    fake = FakeOllama(outcomes={QWEN: OSError("reset")})
    with pytest.raises(op.OllamaPullError) as ei:
        op.ensure(BASE, [QWEN, GEMMA], load_bearing=[QWEN], http=fake, out=lambda _s: None,
                  provision=fake.provision)
    assert fake.pulled == [QWEN, GEMMA]
    assert set(ei.value.failed) == {QWEN}
    assert ei.value.deferral_entry().condition_id == "ollama_model_pull_failed"


def test_untagged_name_matches_latest():
    fake = FakeOllama(present={"nomic-embed-text:latest"})
    assert op.verify_present(BASE, ["nomic-embed-text"], http=fake) == (["nomic-embed-text"], [])


def test_not_ready_is_typed_and_bounded(monkeypatch):
    fake = FakeOllama(ready=False)
    ticks = iter(range(1000))
    monkeypatch.setattr(op.time, "monotonic", lambda: float(next(ticks)))
    monkeypatch.setattr(op.time, "sleep", lambda _s: None)
    with pytest.raises(op.OllamaNotReadyError) as ei:
        op.wait_ready(BASE, timeout_s=5, http=fake)
    assert ei.value.deferral_entry().condition_id == "ollama_not_ready_at_update"
    assert len(fake.gets) <= 7


# ── install.py steps 6/7: typed failures land in the RUN report ─────────────
# (the run's exit-path flush — install_deferral_flow.flush_on_exit — writes it;
# the Ollama-down CONTINUE flow is tests/test_v02100_ollama_down_continue.py)


def _install_env(monkeypatch, tmp_path, fake: FakeOllama, plan: PullPlan):
    monkeypatch.setattr(op, "UrllibHttp", lambda **_kwargs: fake)
    monkeypatch.setattr(op.time, "sleep", lambda _s: None)
    monkeypatch.setattr(install, "HEALTH_TIMEOUT", 0)
    monkeypatch.setattr(install, "_service_endpoint_urls",
                        lambda: {"ollama_url": BASE, "code_embed_url": None})
    monkeypatch.setattr(install, "_log_install_event", lambda *a, **k: None)
    monkeypatch.setattr(install, "_inference_models_for_capability", lambda _s: [])
    monkeypatch.setattr(install._embedding_pull_plan, "plan_for_install", lambda *a, **k: plan)
    monkeypatch.setitem(install._SERVICE_ENDPOINTS, "rows", {})


def _ledger_ids(folder: Path) -> list[str]:
    from vco_lib.deferral_report import DeferralReport

    return [e.condition_id for e in DeferralReport.read(folder).entries]


def test_install_step_embedding_pull_failure_exits_1_with_deferral(monkeypatch, tmp_path, capsys):
    from vco_lib.deferral_report import DeferralReport

    _install_env(monkeypatch, tmp_path, FakeOllama(),
                 PullPlan(embedding=(QWEN,), inference=()))
    report = DeferralReport()
    rc = install._ollama_models_step({}, object(), report)
    assert rc == 1
    assert report.has_condition("ollama_model_pull_failed")
    err = capsys.readouterr().err
    assert "Traceback" not in err and "ollama_model_pull_failed" in err


def test_install_step_success_and_nonfatal_reports(monkeypatch, tmp_path):
    from vco_lib.deferral_report import DeferralReport

    fake = FakeOllama(present={QWEN})
    _install_env(monkeypatch, tmp_path, fake,
                 PullPlan(embedding=(QWEN,), inference=(GEMMA,), code_backend_unavailable=True))
    report = DeferralReport()
    assert install._ollama_models_step({}, object(), report) is None
    assert fake.pulled == []  # the server cannot download; the chat model is reported missing
    assert report.has_condition("ollama_model_pull_failed")
    assert report.has_condition("code_embed_backend_unavailable")
    assert _ledger_ids(tmp_path) == []  # non-fatal: the run's own final write carries them


# ── the launcher toggle's ensure ────────────────────────────────────────────


def test_ensure_for_machine_uses_the_row_url_and_records_failure(monkeypatch, tmp_path):
    from vco_lib import service_endpoints

    monkeypatch.setattr(service_endpoints, "machine_service_urls",
                        lambda _db=None: {"ollama_url": BASE})
    fake = FakeOllama(present={QWEN})
    out = op.ensure_for_machine(PullPlan(embedding=(QWEN, JINA), inference=()), tmp_path,
                                quiet=True, http=fake)
    assert not out["ok"] and out["deferral"] == "ollama_model_pull_failed"
    assert out["ollama_url"] == BASE
    assert _ledger_ids(tmp_path) == ["ollama_model_pull_failed"]

    fake2 = FakeOllama(present={QWEN, JINA})
    out2 = op.ensure_for_machine(PullPlan(embedding=(QWEN, JINA), inference=()), tmp_path,
                                 quiet=True, http=fake2)
    assert out2["ok"] and out2["present"] == [QWEN, JINA] and fake2.pulled == []
    assert _ledger_ids(tmp_path) == []  # resolved on success


# ── W3R-04: a code_embed still LOADING its model is warming, not down ───────


class _CodeEmbed:
    """/health that times out (the port accepted; the first request is loading
    the model) for ``slow`` probes, then answers — or refuses when ``down``."""

    def __init__(self, slow: int = 0, down: bool = False) -> None:
        self.slow, self.down, self.calls = slow, down, 0

    def get_json(self, url: str, timeout: float):
        self.calls += 1
        if self.down:
            raise OSError("connection refused")
        if self.calls <= self.slow:
            raise TimeoutError("timed out")
        return {"status": "ok", "model_loaded": True}


def _ticks(monkeypatch):
    t = iter(range(0, 100_000, 7))
    monkeypatch.setattr(op.time, "monotonic", lambda: float(next(t)))
    monkeypatch.setattr(op.time, "sleep", lambda _s: None)


def test_code_embed_loading_its_model_is_warming_not_unavailable(monkeypatch):
    """ACT (fresh GPU install): every probe inside the bound times out while
    CodeSage downloads/loads → WARMING, so no row."""
    _ticks(monkeypatch)
    state = op.code_embed_state("http://c:11440", timeout_s=60, http=_CodeEmbed(slow=10_000),
                                container=lambda: None)
    assert state == op.CODE_EMBED_WARMING
    assert op.code_embed_state("http://c:11440", timeout_s=60, http=_CodeEmbed(slow=2)) == \
        op.CODE_EMBED_READY


NOW = 1_800_000_000.0


def _run(running=True, age_s=60.0, exists=True):
    return lambda: op.ContainerRun(exists=exists, running=running,
                                   started_at=(NOW - age_s) if running else None)


def test_a_running_container_that_refuses_is_warming_and_a_stopped_one_is_down(monkeypatch):
    _ticks(monkeypatch)
    down = _CodeEmbed(down=True)
    assert op.code_embed_state("http://c", timeout_s=30, http=down, container=_run(),
                               now=lambda: NOW) == op.CODE_EMBED_WARMING
    # LEAVE-ALONE: genuinely stopped / absent → the row is still owed
    assert op.code_embed_state("http://c", timeout_s=30, http=down,
                               container=_run(running=False)) == op.CODE_EMBED_DOWN
    assert op.code_embed_state("http://c", timeout_s=30, http=down,
                               container=_run(running=False, exists=False)) == op.CODE_EMBED_DOWN


def test_warming_is_bounded_by_the_containers_start_time(monkeypatch):
    """W4R-06: a container running longer than a model load takes whose
    /health never answered is wedged — DOWN with the reason — whether the
    port refuses or accepts-and-hangs."""
    _ticks(monkeypatch)
    old = op.CODE_EMBED_WARMING_MAX_S + 60
    for http in (_CodeEmbed(down=True), _CodeEmbed(slow=10_000)):
        state, why = op.code_embed_verdict("http://c", timeout_s=30, http=http,
                                           container=_run(age_s=old), now=lambda: NOW)
        assert state == op.CODE_EMBED_DOWN, why
        assert "wedged" in why and "never answered" in why
    # LEAVE-ALONE: a young container (inside the bound) is still loading.
    state, _why = op.code_embed_verdict("http://c", timeout_s=30, http=_CodeEmbed(slow=10_000),
                                        container=_run(age_s=120), now=lambda: NOW)
    assert state == op.CODE_EMBED_WARMING


@pytest.mark.parametrize("raw,expected", [
    ("2026-09-30T10:00:00.123456789Z", 1790762400.0),
    ("2026-09-30 12:00:00.123456789 +0200 CEST", 1790762400.0),
    ("2026-09-30 10:00:00 +0000 UTC", 1790762400.0),
    ("0001-01-01T00:00:00Z", None),
    ("", None),
    ("yesterday", None),
])
def test_started_at_parses_both_runtimes(raw, expected):
    assert op.parse_started_at(raw) == expected


def test_plan_records_the_row_only_for_a_down_code_embed(monkeypatch, tmp_path):
    from vco_lib import embedding_pull_plan as epp

    for state, unavailable in ((op.CODE_EMBED_WARMING, False), (op.CODE_EMBED_DOWN, True)):
        monkeypatch.setattr(op, "code_embed_verdict", lambda *a, _s=state, **k: (_s, "why"))
        monkeypatch.setattr(op, "service_container",
                            lambda *a, **k: (op.OWNED, "vco_code_embed", "VCO's"))
        pp = epp.plan_for_install(tmp_path, install.EMBEDDING_CONFIGS["gpu"],
                                  capability_tier=["qwen3.5:0.8b"], code_embed_url="http://c",
                                  launcher_db=tmp_path / "absent.db", runtime="podman")
        assert pp.code_backend_unavailable is unavailable, state


def test_the_outage_row_class_follows_who_runs_the_container(monkeypatch, tmp_path):
    """W4R-06: VCO's own code_embed → the auto_retryable row; an adopted or
    foreign one → the action_required row."""
    from vco_lib import deferral_registry
    from vco_lib import embedding_pull_plan as epp

    monkeypatch.setattr(op, "code_embed_verdict", lambda *a, **k: (op.CODE_EMBED_DOWN, "down"))
    for owned, cid, klass in ((op.OWNED, "code_embed_backend_unavailable", "auto_retryable"),
                              (op.NOT_OWNED, "code_embed_adopted_backend_unavailable",
                               "action_required")):
        monkeypatch.setattr(op, "service_container", lambda *a, _o=owned, **k: (_o, "x", "d"))
        pp = epp.plan_for_install(tmp_path, install.EMBEDDING_CONFIGS["gpu"],
                                  capability_tier=[], code_embed_url="http://c",
                                  launcher_db=tmp_path / "absent.db", runtime="podman")
        entry = epp.code_embed_unavailable_entry(pp.code_backend_detail,
                                                 vco_managed=pp.code_backend_vco_managed)
        assert entry.condition_id == cid
        assert deferral_registry.condition(cid).condition_class == klass


def test_container_run_reads_the_real_state_read_only():
    calls = []

    def run(argv, **_k):
        calls.append(argv)
        return type("R", (), {"returncode": 0, "stdout": "true\t2026-09-30T10:00:00Z\n",
                              "stderr": ""})()

    got = op.inspect_container_run("podman", "vco_code_embed", run=run)
    assert got == op.ContainerRun(exists=True, running=True, started_at=1790762400.0)
    assert calls == [["podman", "inspect", "--type", "container", "--format",
                      "{{.State.Running}}\t{{.State.StartedAt}}", "vco_code_embed"]]
    assert op.inspect_container_run("", "x", run=run) is None

    def missing(argv, **_k):
        return type("R", (), {"returncode": 125, "stdout": "",
                              "stderr": "Error: no such container x"})()

    assert op.inspect_container_run("podman", "x", run=missing) == op.ContainerRun(exists=False)

    def broken(argv, **_k):
        return type("R", (), {"returncode": 125, "stdout": "", "stderr": "daemon down"})()

    assert op.inspect_container_run("podman", "x", run=broken) is None


def test_service_container_run_uses_the_rows_name():
    seen = []

    def run(argv, **_k):
        seen.append(argv[-1])
        return type("R", (), {"returncode": 0, "stdout": "false\t\n", "stderr": ""})()

    row = type("Row", (), {"mode": "vco_managed", "container_name": "my_embed"})()
    op.service_container_run(Path("/x"), "podman", "code_embed", row, run=run,
                             find=lambda s, runtime: "vco_code_embed")
    assert seen == ["my_embed"]


# ── W3R-09 / W3R-10: who failed, a command every shell runs, Ollama's reason ─


def test_a_code_embedder_pull_failure_is_recorded_not_fatal(monkeypatch):
    jina = "jina/jina-embeddings-v2-base-code"
    plan = PullPlan(embedding=(QWEN, jina), inference=(), code_embedding=(jina,))
    fake = FakeOllama(present={QWEN})
    from vco_lib.deferral_report import DeferralReport

    report = DeferralReport()
    res = op.ensure_plan_step(plan, {"ollama_url": BASE}, report,
                              log_event=lambda *a, **k: None, http=fake)
    assert set(res.failed) == {jina}
    entry = next(e for e in report.entries if e.condition_id == "ollama_model_pull_failed")
    assert "code graph's embedder" in entry.detected and "Knowledge Graph" not in entry.detected


def test_a_kg_embedder_pull_failure_still_aborts_and_says_so():
    jina = "jina/jina-embeddings-v2-base-code"
    plan = PullPlan(embedding=(QWEN, jina), inference=(), code_embedding=(jina,))
    fake = FakeOllama()
    with pytest.raises(op.OllamaPullError) as ei:
        op.ensure_plan_step(plan, {"ollama_url": BASE}, None,
                            log_event=lambda *a, **k: None, http=fake)
    assert set(ei.value.failed) == {QWEN}
    assert "knowledge graph's embedder" in str(ei.value)


def test_the_pull_failed_command_runs_in_every_shell(tmp_path, capsys):
    entry = op.pull_failed_entry({QWEN: "x"}, BASE)
    cmd = entry.command_to_apply
    assert op.PULL_RETRY_COMMAND in cmd
    assert "'" not in op.PULL_RETRY_COMMAND and '"' not in op.PULL_RETRY_COMMAND
    assert "curl" not in cmd
    # The printed command is a real verb of a real CLI (driven here on a root
    # with no recorded profile: it answers, without reaching any Ollama).
    from vco_lib import embedding_pull_plan as epp

    module, verb = op.PULL_RETRY_COMMAND.split()[2:4]
    assert module == "vco_lib.embedding_pull_plan"
    rc = epp.main([verb, "--json", "--root", str(tmp_path),
                   "--launcher-db", str(tmp_path / "absent.db")])
    assert rc == 1 and json.loads(capsys.readouterr().out)["ok"] is False


def test_the_code_embed_retry_clears_only_when_it_answers(monkeypatch, tmp_path):
    from vco_lib import service_endpoints
    from vco_lib.deferral_emit import emit
    from vco_lib.embedding_pull_plan import code_embed_unavailable_entry

    monkeypatch.setattr(service_endpoints, "machine_service_urls",
                        lambda _db=None: {"code_embed_url": "http://c:11440"})
    _ticks(monkeypatch)
    emit(tmp_path, code_embed_unavailable_entry("down"))
    status, _why = op.clear_code_embed_outage(tmp_path, timeout_s=5, http=_CodeEmbed(down=True))
    assert status == op.BLOCKED and _ledger_ids(tmp_path) == ["code_embed_backend_unavailable"]
    status, _why = op.clear_code_embed_outage(tmp_path, timeout_s=5, http=_CodeEmbed())
    assert status == op.DONE and _ledger_ids(tmp_path) == []


def test_old_module_name_still_forwards_the_cli():
    """``vco_lib.ollama_pull`` is a permanent shim: a project's installed hooks
    and an older hub binary still run ``python -m vco_lib.ollama_pull <verb>``
    until their own update. It must forward to the same CLI."""
    import subprocess
    import sys

    from tests.common.child_env import child_env

    def run(module):
        return subprocess.run(
            [sys.executable, "-m", module, "--help"], env=child_env(),
            capture_output=True, text=True, timeout=60, check=False,
        )

    old, new = run("vco_lib.ollama_pull"), run("vco_lib.local_models_ops")
    assert new.returncode == 0, new.stderr
    assert old.returncode == 0, old.stderr
    assert "ollama-health" in old.stdout
    assert old.stdout.replace("ollama_pull", "local_models_ops") == new.stdout
