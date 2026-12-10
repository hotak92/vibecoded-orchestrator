# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — functional Ollama health and conservative self-healing.

All HTTP, container-runtime and clock inputs are fakes. No test contacts a real
Ollama, NVIDIA driver, container runtime or Weaviate.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import containers as _c  # noqa: E402
from vco_lib import embed_outage as eo  # noqa: E402
from vco_lib import ollama_pull as op  # noqa: E402
from vco_lib.deferral_report import DeferralReport  # noqa: E402
from vco_lib.embedding_providers import ollama as adapter_mod  # noqa: E402

BASE = "http://127.0.0.1:11435"
QWEN = "qwen3-embedding:0.6b"
CRASH = '{"error":"llama-server process has terminated: signal: segmentation fault (core dumped)"}'
DRIVER = '{"error":"Failed to initialize NVML: Driver/library version mismatch"}'


class FakeEmbedHttp:
    def __init__(self, status=200, text='{"embeddings": [[0.1, 0.2]]}', exc=None):
        self.status = status
        self.text = text
        self.exc = exc
        self.calls = []

    def post_json(self, url, payload, timeout):
        self.calls.append((url, dict(payload), timeout))
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(status_code=self.status, text=self.text)


class Runtime:
    def __init__(self, *, restart_rc=0, exists=True):
        self.calls = []
        self.restart_rc = restart_rc
        self.exists = exists

    def __call__(self, argv, **_kwargs):
        self.calls.append(list(argv))
        if argv[1] == "inspect":
            if not self.exists:
                return SimpleNamespace(returncode=125, stdout="", stderr="no such container")
            return SimpleNamespace(
                returncode=0,
                stdout="true\t2026-12-10T00:00:00Z\n",
                stderr="",
            )
        return SimpleNamespace(
            returncode=self.restart_rc,
            stdout="",
            stderr="restart failed" if self.restart_rc else "",
        )


def _row(mode="vco_managed", name="vco_ollama"):
    return SimpleNamespace(mode=mode, container_name=name, url=BASE)


def _owned(tmp_path, **kwargs):
    (tmp_path / "infrastructure").mkdir(exist_ok=True)
    (tmp_path / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
    rt = kwargs.pop("rt", Runtime())
    kwargs.setdefault("auto_restart", True)
    out = op.heal_owned_ollama(
        kwargs.pop("verdict", op.OLLAMA_LOAD_CRASHED),
        "the model runner crashed",
        tmp_path,
        "podman",
        kwargs.pop("row", _row()),
        run=rt,
        find=lambda _s, runtime: "vco_ollama",
        identity=lambda _n, _r: _c.ComposeIdentity(project="infrastructure"),
        vct_root=tmp_path / "vct",
        now=lambda: 1_000.0,
        **kwargs,
    )
    return out, rt


def _verbs(rt):
    return [call[1] for call in rt.calls]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, '{"embeddings": [[0.1]]}', "ready"),
        (200, '{"embeddings": [[0.0, 0.0]]}', "load_crashed"),
        (200, '{"embeddings": [[NaN]]}', "load_crashed"),
        (200, '{"embeddings": []}', "unknown"),
        (404, '{"error":"model \'qwen3\' not found"}', "model_missing"),
        (503, '{"error":"server busy"}', "busy"),
        (500, CRASH, "load_crashed"),
        (500, '{"error":"signal: killed"}', "load_crashed"),
        (500, DRIVER, "driver_mismatch"),
        (500, '{"error":"something else"}', "unknown"),
    ],
)
def test_response_classification_is_pure(status, body, expected):
    state, _why = op.classify_ollama_embed_response(status, body)
    assert state == expected


def test_probe_makes_one_tiny_embed_with_the_shared_body():
    http = FakeEmbedHttp()
    state, _why = op.ollama_embed_verdict(
        BASE, QWEN, http=http, timeout_s=123, driver_probe=lambda: False
    )
    assert state == op.OLLAMA_READY
    assert len(http.calls) == 1
    url, body, timeout = http.calls[0]
    assert url == BASE + "/api/embed"
    assert body["input"] == "health"
    assert body["model"] == QWEN
    assert body["options"]["num_ctx"] == 10_240
    assert timeout == 123


def test_unreachable_and_cold_or_wedged_loads_are_distinguished():
    down = FakeEmbedHttp(exc=urllib.error.URLError("connection refused"))
    state, _ = op.ollama_embed_verdict(
        BASE, QWEN, http=down, driver_probe=lambda: False
    )
    assert state == op.OLLAMA_UNAVAILABLE

    cold = FakeEmbedHttp(exc=TimeoutError("slow cold load"))
    state, _ = op.ollama_embed_verdict(
        BASE,
        QWEN,
        http=cold,
        container=lambda: op.ContainerRun(exists=True, running=True, started_at=900.0),
        now=lambda: 1_000.0,
        driver_probe=lambda: False,
    )
    assert state == op.OLLAMA_BUSY

    wedged = FakeEmbedHttp(exc=TimeoutError("never answers"))
    state, _ = op.ollama_embed_verdict(
        BASE,
        QWEN,
        http=wedged,
        container=lambda: op.ContainerRun(exists=True, running=True, started_at=0.0),
        now=lambda: 100_000.0,
        driver_probe=lambda: False,
    )
    assert state == op.OLLAMA_WEDGED


def test_host_driver_mismatch_is_detected_without_a_container_restart_hint():
    http = FakeEmbedHttp(exc=urllib.error.URLError("driver call failed"))
    state, why = op.ollama_embed_verdict(BASE, QWEN, http=http, driver_probe=lambda: True)
    assert state == op.OLLAMA_DRIVER_MISMATCH
    assert "reboot" in why.lower()


def test_owned_load_crash_restarts_once_by_name_and_logs(tmp_path):
    (action, detail), rt = _owned(tmp_path)
    assert action == op.RESTARTED
    assert rt.calls[-1] == ["podman", "restart", "vco_ollama"]
    assert _verbs(rt).count("restart") == 1
    assert "never recreate" not in detail  # the action itself is the evidence
    lines = (tmp_path / "vct" / "logs" / "ollama-health.log").read_text().splitlines()
    record = json.loads(lines[-1])
    assert record["verdict"] == op.OLLAMA_LOAD_CRASHED
    assert record["action"] == op.RESTARTED


@pytest.mark.parametrize(
    "verdict",
    ["driver_mismatch", "model_missing", "busy", "ready"],
)
def test_non_restartable_verdicts_leave_the_container_alone(tmp_path, verdict):
    (action, _), rt = _owned(tmp_path, verdict=verdict)
    assert action != op.RESTARTED
    assert "restart" not in _verbs(rt)


def test_foreign_container_is_never_restarted(tmp_path):
    (action, _), rt = _owned(tmp_path, row=_row(mode="adopted_container", name="their_ollama"))
    assert action == op.NOT_OWNED
    assert "restart" not in _verbs(rt)


def test_auto_restart_off_and_pause_are_independent_leave_alone_gates(tmp_path):
    (action, _), rt = _owned(tmp_path, auto_restart=False)
    assert action == "auto_restart_disabled" and rt.calls == []
    (action, _), rt = _owned(tmp_path, paused=True)
    assert action == "paused" and rt.calls == []


def test_second_crash_inside_ten_minutes_is_rate_limited(tmp_path):
    _owned(tmp_path)
    (action, _), rt = _owned(tmp_path)
    assert action == "rate_limited"
    assert _verbs(rt).count("restart") == 0  # this call's fake is distinct


def test_an_overlapping_health_worker_never_races_a_second_restart(tmp_path):
    from vco_lib.atomic import exclusive_file_lock

    lock = tmp_path / "vct" / "state" / "ollama-health.lock"
    with exclusive_file_lock(lock):
        (action, _), rt = _owned(tmp_path)
    assert action == "busy"
    assert "restart" not in _verbs(rt)


def test_repeated_crashes_give_up_with_a_declared_deferral_and_ready_clears(tmp_path):
    clock = [1_000.0]
    root = tmp_path / "vct"

    def heal(verdict=op.OLLAMA_LOAD_CRASHED):
        return op.heal_owned_ollama(
            verdict,
            "crash",
            tmp_path,
            "podman",
            _row(),
            run=Runtime(),
            find=lambda _s, runtime: "vco_ollama",
            identity=lambda _n, _r: _c.ComposeIdentity(project="infrastructure"),
            vct_root=root,
            now=lambda: clock[0],
            max_attempts=2,
            auto_restart=True,
        )

    (tmp_path / "infrastructure").mkdir()
    (tmp_path / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
    assert heal()[0] == op.RESTARTED
    clock[0] += 601
    assert heal()[0] == op.RESTARTED
    clock[0] += 601
    assert heal()[0] == "gave_up"
    report = DeferralReport.read(tmp_path)
    assert report.has_condition(op.OLLAMA_RESTART_GAVE_UP_CID)
    clock[0] += 601
    assert heal(op.OLLAMA_READY)[0] == op.OLLAMA_READY
    assert not DeferralReport.read(tmp_path).has_condition(op.OLLAMA_RESTART_GAVE_UP_CID)


def test_failed_restart_is_reported_and_logged_without_a_retry_loop(tmp_path):
    (action, _), rt = _owned(tmp_path, rt=Runtime(restart_rc=1))
    assert action == op.RESTART_FAILED
    assert _verbs(rt).count("restart") == 1
    assert json.loads((tmp_path / "vct" / "logs" / "ollama-health.log").read_text())[
        "action"
    ] == op.RESTART_FAILED


def test_hub_auto_restart_toggle_is_read_from_launcher_db(tmp_path):
    db = tmp_path / "launcher.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "INSERT INTO app_state VALUES ('launcher.services_watcher_enabled', 'false')"
    )
    conn.commit()
    conn.close()
    assert op.auto_restart_enabled(db) is False


class Http500(RuntimeError):
    status_code = 500


def test_query_path_writes_only_a_heal_marker_and_never_restarts(monkeypatch, tmp_path):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(eo, "watchdog_state", lambda _c: "watchdog running")
    monkeypatch.setattr(
        op, "restart_owned_ollama", lambda *a, **k: pytest.fail("query path restarted")
    )
    svc = SimpleNamespace(text_model_id=QWEN, ollama_url=BASE)
    exc = Http500(CRASH)
    result = eo.query_unavailable("kg", svc, exc)
    marker = tmp_path / "state" / "ollama-heal.request"
    assert marker.is_file()
    assert "load_crashed" in marker.read_text()
    assert "restart vco_ollama" in str(result)


def test_hub_cli_probes_the_markers_failing_model_and_consumes_the_marker(
    monkeypatch, tmp_path
):
    code_model = "unclemusclez/jina-embeddings-v2-base-code:latest"
    vct = tmp_path / "vct"
    op.request_ollama_heal(Http500(CRASH), vct_root=vct, model=code_model)
    row = SimpleNamespace(scheme="http", host="127.0.0.1", port=11435)
    monkeypatch.setattr("vco_lib.service_endpoints.load_rows", lambda _db: {"ollama": row})
    monkeypatch.setattr(
        "vco_lib.containers.resolve", lambda **_k: SimpleNamespace(runtime="podman")
    )
    monkeypatch.setattr(
        "vco_lib.embedding_service.resolve_active_text_model_id",
        lambda: pytest.fail("the hub ignored the model named by the failure marker"),
    )
    seen = {}

    def probe(_base, model, **_kwargs):
        seen["model"] = model
        return op.OLLAMA_LOAD_CRASHED, "crash"

    def heal(verdict, _why, *_args, **_kwargs):
        seen["verdict"] = verdict
        return op.RESTARTED, "restarted by the guarded healer"

    monkeypatch.setattr(op, "ollama_embed_verdict", probe)
    monkeypatch.setattr(op, "heal_owned_ollama", heal)
    result = op.ollama_health_for_machine(
        install_root=tmp_path,
        launcher_db=tmp_path / "launcher.db",
        vct_root=vct,
        consume_marker=True,
    )
    assert seen == {"model": code_model, "verdict": op.OLLAMA_LOAD_CRASHED}
    assert result["action"] == op.RESTARTED
    assert not op.ollama_heal_marker_path(vct).exists()


def test_running_ollama_http_500_gets_restart_not_start_only_remedy(monkeypatch):
    monkeypatch.setattr(eo, "_hint", lambda args: f"podman {args}")
    monkeypatch.setattr(eo, "watchdog_state", lambda _c: "watchdog running")
    svc = SimpleNamespace(text_model_id=QWEN, ollama_url=BASE)
    msg = str(eo.query_unavailable("kg", svc, Http500(CRASH)))
    assert "podman restart vco_ollama" in msg
    assert "podman start vco_ollama" not in msg
    assert eo.NO_SWITCH_MARK in msg
    assert "automatically" in msg


@pytest.mark.parametrize(
    ("state", "required", "forbidden"),
    [
        ("driver_mismatch", "reboot the machine", "podman restart"),
        ("model_missing", "pull", "podman start"),
        ("busy", "Retry shortly", "podman restart"),
        ("unavailable", "podman start vco_ollama", "podman restart"),
    ],
)
def test_remedy_is_split_by_verdict(monkeypatch, state, required, forbidden):
    monkeypatch.setattr(eo, "_hint", lambda args: f"podman {args}")
    monkeypatch.setattr(eo, "watchdog_state", lambda _c: "watchdog running")
    msg = eo.text_backend_unavailable_message(QWEN, BASE, state=state)
    assert required in msg
    assert forbidden not in msg
    assert eo.NO_SWITCH_MARK in msg


def test_adapter_http_errors_carry_status_structurally(monkeypatch):
    response = SimpleNamespace(status_code=500, text=CRASH)
    monkeypatch.setattr(adapter_mod, "bounded_post", lambda *a, **k: response)
    adapter = adapter_mod.OllamaAdapter(BASE, session=adapter_mod.requests.Session())
    with pytest.raises(RuntimeError) as caught:
        adapter.embed(QWEN, "x")
    assert isinstance(caught.value, adapter_mod.OllamaHTTPError)
    assert caught.value.status_code == 500


class AdapterResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self.text = json.dumps(payload)
        self._payload = payload

    def json(self):
        return self._payload


def _adapter_with_payload(monkeypatch, payload):
    monkeypatch.setattr(
        adapter_mod, "bounded_post", lambda *a, **k: AdapterResponse(payload)
    )
    return adapter_mod.OllamaAdapter(BASE, session=adapter_mod.requests.Session())


def _service_with_adapter(adapter):
    from vco_lib.embedding_service import EmbeddingService

    svc = EmbeddingService.__new__(EmbeddingService)
    svc._embed_memo_text = {}
    svc.text_model_id = QWEN
    svc.ollama_url = BASE
    svc._embed_text_via_active = lambda text, query=False: adapter.embed(QWEN, text)
    return svc


def test_zero_vector_is_rejected_on_the_single_write_path(monkeypatch, caplog):
    adapter = _adapter_with_payload(monkeypatch, {"embeddings": [[0.0, 0.0]]})
    svc = _service_with_adapter(adapter)
    with pytest.raises(adapter_mod.OllamaInvalidEmbeddingError, match="all-zero"):
        svc.embed_text("a node to store")
    assert "all-zero" in caplog.text


def test_zero_vector_is_rejected_on_the_batch_write_path(monkeypatch):
    adapter = _adapter_with_payload(
        monkeypatch, {"embeddings": [[0.2, 0.3], [0.0, 0.0]]}
    )
    with pytest.raises(adapter_mod.OllamaInvalidEmbeddingError, match="all-zero"):
        adapter.embed_batch(QWEN, ["good node", "poisoned node"])


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_vector_is_rejected(monkeypatch, bad):
    adapter = _adapter_with_payload(monkeypatch, {"embeddings": [[0.2, bad]]})
    with pytest.raises(adapter_mod.OllamaInvalidEmbeddingError, match="non-finite"):
        adapter.embed(QWEN, "a node to store")


def test_normal_vector_still_passes(monkeypatch):
    adapter = _adapter_with_payload(monkeypatch, {"embeddings": [[0.2, -0.3]]})
    assert adapter.embed(QWEN, "a normal node") == [0.2, -0.3]


def test_zero_vector_query_is_loud_load_crash_and_writes_only_a_marker(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(eo, "_hint", lambda args: f"podman {args}")
    monkeypatch.setattr(eo, "watchdog_state", lambda _c: "watchdog running")
    adapter = _adapter_with_payload(monkeypatch, {"embeddings": [[0.0, 0.0]]})
    svc = _service_with_adapter(adapter)
    with pytest.raises(eo.EmbeddingBackendUnavailable) as caught:
        eo.embed_query_or_raise("kg", svc, "query that must never use a zero vector")
    assert "podman restart vco_ollama" in str(caught.value)
    assert (tmp_path / "state" / "ollama-heal.request").is_file()


def test_session_start_probe_is_detached_on_both_os_siblings():
    sh = (REPO_ROOT / "templates/hooks/ensure-containers.sh").read_text()
    ps1 = (REPO_ROOT / "templates/hooks/ensure-containers.ps1").read_text()
    assert "-m vco_lib.ollama_pull ollama-health --json" in sh
    assert "& )" in sh
    assert "'vco_lib.ollama_pull', 'ollama-health', '--json'" in ps1
    assert "Start-VcoDetachedProcess" in ps1


def test_rust_marker_path_matches_the_python_writer():
    rust = (REPO_ROOT / "launcher/src-tauri/vct-hub/src/ollama_lifetime.rs").read_text()
    assert 'OLLAMA_HEALTH_MARKER_REL: &str = "state/ollama-heal.request"' in rust
    assert op.OLLAMA_HEAL_MARKER_REL.as_posix() == "state/ollama-heal.request"


def test_give_up_condition_is_registered_with_a_paired_clear_probe():
    import tomllib

    table = tomllib.loads((REPO_ROOT / "vco_lib/deferral_conditions.toml").read_text())
    condition = table["conditions"][op.OLLAMA_RESTART_GAVE_UP_CID]
    assert condition["class"] == "action_required"
    assert condition["clear_probe"] == "paired-resolution"
    assert condition["owner"] == "vco_lib.ollama_pull"
