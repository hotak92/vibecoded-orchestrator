# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 — functional Ollama health and conservative self-healing.

All HTTP, container-runtime and clock inputs are fakes. No test contacts a real
Ollama, NVIDIA driver, container runtime or Weaviate.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import containers as _c  # noqa: E402
from vco_lib import embed_outage as eo  # noqa: E402
from vco_lib import local_models_ops as op  # noqa: E402
from vco_lib.deferral_report import DeferralReport  # noqa: E402
from vco_lib.embedding_providers import _http as _http_mod  # noqa: E402
from vco_lib.embedding_providers import local_models as adapter_mod  # noqa: E402


@pytest.fixture(autouse=True)
def _wire_test_key(monkeypatch):
    """Wire tests use arbitrary fake URLs; NETX owns the origin-policy tests."""
    from vco_lib.local_model_server import api_key, llamacpp

    monkeypatch.setattr(api_key, "auth_headers_for", lambda _url, row=None: api_key.auth_headers())
    monkeypatch.setattr(llamacpp, "auth_headers_for", lambda _url: api_key.auth_headers())


def _v1(vectors):
    """A local model server ``/v1/embeddings`` 200 body (v0.2.111: the
    adapter speaks llama-server; the zero / non-finite gate is unchanged)."""
    return {"data": [{"embedding": v, "index": i} for i, v in enumerate(vectors)]}


BASE = "http://127.0.0.1:11435"
QWEN = "qwen3-embedding:0.6b"
# v0.2.111 (P2, review M2): the local model server is llama-server; these are
# its error bodies (build b13119).
CRASH = ('{"error":{"code":500,"message":"model name=qwen3-embedding-0.6b: child process has terminated",'
         '"type":"server_error"}}')
# A child the router could not start (measured on b13119): a model problem.
LOAD_FAILED = ('{"error":{"code":500,"message":"model name=qwen3-embedding-0.6b failed to load",'
               '"type":"server_error"}}')
DRIVER = ('{"error":{"code":500,"message":"Failed to initialize NVML: Driver/library version '
          'mismatch","type":"server_error"}}')


def _err(status, message, kind="server_error"):
    return json.dumps({"error": {"code": status, "message": message, "type": kind}})


class FakeEmbedHttp:
    def __init__(self, status=200, text='{"data": [{"embedding": [0.1, 0.2], "index": 0}]}',
                 exc=None):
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


def _row(mode="vco_managed", name="vco_local_models"):
    return SimpleNamespace(mode=mode, container_name=name, url=BASE)


def _owned(tmp_path, **kwargs):
    (tmp_path / "infrastructure").mkdir(exist_ok=True)
    (tmp_path / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
    rt = kwargs.pop("rt", Runtime())
    kwargs.setdefault("auto_restart", True)
    out = op.heal_owned_local_models(
        kwargs.pop("verdict", op.OLLAMA_LOAD_CRASHED),
        "the model runner crashed",
        tmp_path,
        "podman",
        kwargs.pop("row", _row()),
        run=rt,
        find=lambda _s, runtime: "vco_local_models",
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
        (200, '{"data": [{"embedding": [0.1], "index": 0}]}', "ready"),
        (200, '{"data": [{"embedding": [0.0, 0.0], "index": 0}]}', "load_crashed"),
        (200, '{"data": [{"embedding": [NaN], "index": 0}]}', "load_crashed"),
        (200, '{"data": []}', "unknown"),
        (400, _err(400, "model 'qwen3' not found", "invalid_request_error"), "model_missing"),
        (503, _err(503, "Loading model", "unavailable_error"), "busy"),
        (500, CRASH, "load_crashed"),
        (500, _err(500, "child terminated unexpectedly"), "load_crashed"),
        (500, DRIVER, "driver_mismatch"),
        (500, _err(500, "something else"), "unknown"),
        # L6: a load failure whose text says "not found" is not a missing model; review
        # round 2 (L1-H1): it is a model the server cannot load — never a restart.
        (500, LOAD_FAILED, "model_unloadable"),
        (500, _err(500, "model name=x failed to load: libcuda.so.1 not found"), "model_unloadable"),
        (500, _err(500, "model weights not found in cache"), "unknown"),
        (404, _err(404, "File Not Found", "not_found_error"), "unknown"),
    ],
)
def test_response_classification_is_pure(status, body, expected):
    from vco_lib.local_model_server import health

    state, _why = health.classify_embed_answer(status, body, model=QWEN)
    assert state == expected


def test_probe_makes_one_tiny_embed_with_the_shared_body():
    http = FakeEmbedHttp()
    state, _why = op.ollama_embed_verdict(
        BASE, QWEN, http=http, timeout_s=123, driver_probe=lambda: False
    )
    assert state == op.OLLAMA_READY
    assert len(http.calls) == 1
    url, body, timeout = http.calls[0]
    assert url == BASE + "/v1/embeddings"
    # The embed path's own body: the registry's served name, no Ollama options.
    assert body == {"model": "qwen3-embedding-0.6b", "input": "health"}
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

    stalled = FakeEmbedHttp(exc=TimeoutError("never answers"))
    state, _ = op.ollama_embed_verdict(
        BASE,
        QWEN,
        http=stalled,
        container=lambda: op.ContainerRun(exists=True, running=True, started_at=0.0),
        now=lambda: 100_000.0,
        driver_probe=lambda: False,
        activity=lambda: {"qwen3-embedding-0.6b": ("loading", None)},
    )
    # M1: one timeout is a strike (STALLED), never WEDGED by itself.
    assert state == op.OLLAMA_STALLED


def test_a_timeout_while_ollama_finishes_other_work_is_busy_not_stalled():
    """M1 leave-alone: an old container serving a long queue times the probe out,
    but the server's task counter moves while the probe waits, so it is BUSY and
    never a strike."""
    readings = iter([
        {"jina": ("loaded", ((0, 40, True),))},
        {"jina": ("loaded", ((0, 97, True),))},
    ])
    state, why = op.ollama_embed_verdict(
        BASE,
        QWEN,
        http=FakeEmbedHttp(exc=TimeoutError("queue")),
        container=lambda: op.ContainerRun(exists=True, running=True, started_at=0.0),
        now=lambda: 100_000.0,
        driver_probe=lambda: False,
        activity=lambda: next(readings),
    )
    assert state == op.OLLAMA_BUSY
    assert "serving a queue" in why


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # The hub unloaded the idle model; the probe's own request starts the
        # router's autoload and the load is still running when it times out.
        ("unloaded", "loading"),
        # The hub's Keep loaded request started the load; it finished while
        # the probe waited.
        ("loading", "loaded"),
    ],
)
def test_a_timeout_during_a_normal_model_load_is_busy_never_a_strike(before, after):
    """v0.2.111 (the hub owns loading and unloading): on llama-server a request
    for a model that is not loaded WAITS for the load (measured on the pinned
    build). A probe that times out while the model goes from unloaded to
    loading, or from loading to loaded, saw the server make progress — BUSY,
    never a STALLED strike, so a normal load can never lead to a restart, even
    on an old container."""
    readings = iter([
        {"qwen3-embedding-0.6b": (before, None)},
        {"qwen3-embedding-0.6b": (after, ((0, -1, False),) if after == "loaded" else None)},
    ])
    state, _why = op.ollama_embed_verdict(
        BASE,
        QWEN,
        http=FakeEmbedHttp(exc=TimeoutError("cold load")),
        container=lambda: op.ContainerRun(exists=True, running=True, started_at=0.0),
        now=lambda: 100_000.0,
        driver_probe=lambda: False,
        activity=lambda: next(readings),
    )
    assert state == op.OLLAMA_BUSY


def test_host_driver_mismatch_is_detected_without_a_container_restart_hint():
    http = FakeEmbedHttp(exc=urllib.error.URLError("driver call failed"))
    state, why = op.ollama_embed_verdict(BASE, QWEN, http=http, driver_probe=lambda: True)
    assert state == op.OLLAMA_DRIVER_MISMATCH
    assert "reboot" in why.lower()


def test_owned_load_crash_restarts_once_by_name_and_logs(tmp_path):
    (action, detail), rt = _owned(tmp_path)
    assert action == op.RESTARTED
    assert rt.calls[-1] == ["podman", "restart", "vco_local_models"]
    assert _verbs(rt).count("restart") == 1
    assert "never recreate" not in detail  # the action itself is the evidence
    lines = (tmp_path / "vct" / "logs" / "local-models-health.log").read_text().splitlines()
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

    lock = tmp_path / "vct" / "state" / "local-models-health.lock"
    with exclusive_file_lock(lock):
        (action, _), rt = _owned(tmp_path)
    assert action == "busy"
    assert "restart" not in _verbs(rt)


def test_repeated_crashes_give_up_with_a_declared_deferral_and_ready_clears(tmp_path):
    clock = [1_000.0]
    root = tmp_path / "vct"

    def heal(verdict=op.OLLAMA_LOAD_CRASHED):
        return op.heal_owned_local_models(
            verdict,
            "crash",
            tmp_path,
            "podman",
            _row(),
            run=Runtime(),
            find=lambda _s, runtime: "vco_local_models",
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
    assert json.loads((tmp_path / "vct" / "logs" / "local-models-health.log").read_text())[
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
        op, "restart_owned_local_models", lambda *a, **k: pytest.fail("query path restarted")
    )
    svc = SimpleNamespace(text_model_id=QWEN, ollama_url=BASE)
    exc = Http500(CRASH)
    result = eo.query_unavailable("kg", svc, exc)
    marker = tmp_path / "state" / "local-models-heal.request"
    assert marker.is_file()
    assert "load_crashed" in marker.read_text()
    assert "restart vco_local_models" in str(result)


def test_hub_cli_probes_the_markers_failing_model_and_consumes_the_marker(
    monkeypatch, tmp_path
):
    code_model = "unclemusclez/jina-embeddings-v2-base-code:latest"
    vct = tmp_path / "vct"
    op.request_ollama_heal(Http500(CRASH), vct_root=vct, model=code_model)
    row = SimpleNamespace(scheme="http", host="127.0.0.1", port=11435, mode="vco_managed")
    monkeypatch.setattr("vco_lib.service_endpoints.load_rows", lambda _db: {"local_models": row})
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
    monkeypatch.setattr(op, "heal_owned_local_models", heal)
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
    assert "podman restart vco_local_models" in msg
    assert "podman start vco_local_models" not in msg
    assert eo.NO_SWITCH_MARK in msg
    assert "automatically" in msg


@pytest.mark.parametrize(
    ("state", "required", "forbidden"),
    [
        ("driver_mismatch", "reboot the machine", "podman restart"),
        ("model_missing", "embedding_pull_plan ensure", "podman start"),
        ("busy", "retry shortly", "podman restart"),
        ("unavailable", "podman start vco_local_models", "podman restart"),
        ("model_unloadable", "if this model loaded before, restart the server once",
         "podman start"),
        ("foreign_server", "use-vco-copy --service local_models", "podman restart"),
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
    monkeypatch.setattr(_http_mod, "bounded_post", lambda *a, **k: response)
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
        _http_mod, "bounded_post", lambda *a, **k: AdapterResponse(payload)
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
    adapter = _adapter_with_payload(monkeypatch, _v1([[0.0, 0.0]]))
    svc = _service_with_adapter(adapter)
    with pytest.raises(adapter_mod.OllamaInvalidEmbeddingError, match="all-zero"):
        svc.embed_text("a node to store")
    assert "all-zero" in caplog.text


def test_zero_vector_is_rejected_on_the_batch_write_path(monkeypatch):
    adapter = _adapter_with_payload(
        monkeypatch, _v1([[0.2, 0.3], [0.0, 0.0]])
    )
    with pytest.raises(adapter_mod.OllamaInvalidEmbeddingError, match="all-zero"):
        adapter.embed_batch(QWEN, ["good node", "poisoned node"])


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_vector_is_rejected(monkeypatch, bad):
    adapter = _adapter_with_payload(monkeypatch, _v1([[0.2, bad]]))
    with pytest.raises(adapter_mod.OllamaInvalidEmbeddingError, match="non-finite"):
        adapter.embed(QWEN, "a node to store")


def test_normal_vector_still_passes(monkeypatch):
    adapter = _adapter_with_payload(monkeypatch, _v1([[0.2, -0.3]]))
    assert adapter.embed(QWEN, "a normal node") == [0.2, -0.3]


def test_zero_vector_query_is_loud_load_crash_and_writes_only_a_marker(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    from vco_lib.local_model_server.api_key import ensure_key

    ensure_key()  # v0.2.111 NETX: every install has the server's key; the fake demands it
    monkeypatch.setattr(eo, "_hint", lambda args: f"podman {args}")
    monkeypatch.setattr(eo, "watchdog_state", lambda _c: "watchdog running")
    adapter = _adapter_with_payload(monkeypatch, _v1([[0.0, 0.0]]))
    svc = _service_with_adapter(adapter)
    with pytest.raises(eo.EmbeddingBackendUnavailable) as caught:
        eo.embed_query_or_raise("kg", svc, "query that must never use a zero vector")
    assert "podman restart vco_local_models" in str(caught.value)
    assert (tmp_path / "state" / "local-models-heal.request").is_file()


def _hook_tail(path: Path, start: str, end: str) -> str:
    text = path.read_text()
    head = text.index(start)
    return text[head:text.index(end, head)]


def _stub_python(tmp_path: Path) -> tuple[Path, Path]:
    out = tmp_path / "spawned.txt"
    stub = tmp_path / "stub-python"
    stub.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{out}'\n")
    stub.chmod(0o755)
    return stub, out


def _stub_probe_module(tmp_path: Path) -> tuple[str, dict, Path]:
    """Cross-platform stand-in for the probe: the REAL interpreter runs a fake
    ``vco_lib.local_models_ops`` (first on PYTHONPATH) that records its argv, so the
    .ps1 hook's spawn is exercised on Windows too (H1 was a Windows-only bug)."""
    out = tmp_path / "spawned.txt"
    pkg = tmp_path / "stubroot" / "vco_lib"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "local_models_ops.py").write_text(
        "import sys\n"
        f"open({str(out)!r}, 'w').write('\\n'.join(['-m', 'vco_lib.local_models_ops', *sys.argv[1:]]) + '\\n')\n"
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "stubroot")}
    return sys.executable, env, out


def _wait_for(path: Path, timeout_s: float = 20.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.read_text().strip():
            return path.read_text()
        time.sleep(0.1)
    return ""


_PROBE_ARGV = "-m\nvco_lib.local_models_ops\nollama-health\n--json\n"


@pytest.mark.skipif(not shutil.which("pwsh"), reason="needs pwsh")
def test_ps1_session_start_tail_really_spawns_the_probe_on_the_resolved_path(tmp_path):
    """H1: run the hook's tail (the resolved-runtime path, where nothing above
    has loaded _lib/resolve-powershell.ps1) under pwsh with a stub $RunPy."""
    from tests.common.pwsh import PWSH_BASE_FLAGS

    hooks = REPO_ROOT / "templates" / "hooks"
    tail = _hook_tail(hooks / "ensure-containers.ps1",
                      "# v0.2.111: the model listing can stay green",
                      "if ($started -gt 0)")
    stub, env, out = _stub_probe_module(tmp_path)
    script = tmp_path / "tail.ps1"
    script.write_text(
        f"$ScriptDir = '{hooks}'\n$RunPy = '{stub}'\n$RepoRoot = '{tmp_path}'\n" + tail
    )
    env.update({"VCT_STATE_DIR": str(tmp_path / "vct"), "HOME": str(tmp_path),
                "USERPROFILE": str(tmp_path)})
    proc = subprocess.run(
        [shutil.which("pwsh") or "pwsh", *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
         str(script)],
        capture_output=True, text=True, timeout=120, env=env, cwd=str(tmp_path),
    )
    assert "not recognized" not in proc.stderr, proc.stderr
    assert proc.returncode == 0, proc.stderr
    assert _wait_for(out) == _PROBE_ARGV


def test_sh_session_start_tail_really_spawns_the_probe(tmp_path):
    tail = _hook_tail(REPO_ROOT / "templates" / "hooks" / "ensure-containers.sh",
                      "# v0.2.111: the model listing can stay green",
                      'if [ "$started" -gt 0 ]')
    stub, out = _stub_python(tmp_path)
    proc = subprocess.run(
        ["bash", "-c", f"RUN_PY='{stub}'\n" + tail],
        capture_output=True, text=True, timeout=60, cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    assert _wait_for(out) == _PROBE_ARGV


def test_rust_marker_path_matches_the_python_writer():
    rust = (REPO_ROOT / "launcher/src-tauri/vct-hub/src/local_models_lifetime.rs").read_text()
    assert 'OLLAMA_HEALTH_MARKER_REL: &str = "state/local-models-heal.request"' in rust
    assert op.OLLAMA_HEAL_MARKER_REL.as_posix() == "state/local-models-heal.request"


def test_state_file_names_are_runtime_neutral():
    """v0.2.111 P7 (§1.5): the transient health files no longer carry the
    pre-v0.2.111 runtime name."""
    names = [op.OLLAMA_HEAL_MARKER_REL, op.LOCAL_MODELS_HEALTH_STATE_REL,
             op.LOCAL_MODELS_HEALTH_LOCK_REL, op.LOCAL_MODELS_HEALTH_LOG_REL]
    assert [p.as_posix() for p in names] == [
        "state/local-models-heal.request", "state/local-models-health.json",
        "state/local-models-health.lock", "logs/local-models-health.log",
    ]
    assert not any("ollama" in p.as_posix() for p in names)


def test_pause_dir_matches_the_rust_home():
    """L5 (rule C lock): the Python pause path mirrors watchdog_pause::pause_dir."""
    rust = (REPO_ROOT / "launcher/src-tauri/vct-launcher-core/src/services/"
            "watchdog_pause.rs").read_text()
    body = rust[rust.index("pub fn pause_dir()"):]
    body = body[:body.index("}")]
    joined = [part.split('"')[1] for part in body.split(".join(")[1:]]
    assert joined == list(op.WATCHDOG_PAUSE_DIR_REL.parts) == ["state", "watchdog-paused"]


def test_ollama_paused_reads_the_marker_the_rust_writer_writes(tmp_path):
    """H1: the marker name comes from the fixture the Rust writer is held to
    (``lifecycle.rs::local_models_stop_writes_the_marker_every_reader_reads``
    and ``watchdog_pause.rs::every_service_key_maps_to_the_fixture_marker_file``)."""
    names = json.loads((REPO_ROOT / "tests/fixtures/pause_marker_names.json").read_text())
    marker_name = names["markers"]["local_models"]
    assert op.ollama_paused(tmp_path) is False
    marker = tmp_path / op.WATCHDOG_PAUSE_DIR_REL / marker_name
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    assert op.ollama_paused(tmp_path) is True
    marker.unlink()
    for other in set(names["markers"].values()) - {marker_name}:
        (marker.parent / other).write_text("")
    assert op.ollama_paused(tmp_path) is False, "only the local model server's marker"


def test_give_up_condition_is_registered_with_a_paired_clear_probe():
    import tomllib

    table = tomllib.loads((REPO_ROOT / "vco_lib/deferral_conditions.toml").read_text())
    condition = table["conditions"][op.OLLAMA_RESTART_GAVE_UP_CID]
    assert condition["class"] == "action_required"
    assert condition["clear_probe"] == "paired-resolution"
    assert condition["owner"] == "vco_lib.local_models_ops"


# ── M1: a timeout alone never restarts; unload before any restart ───────────


class _Heal:
    """One machine's heal state across several probes, with a movable clock."""

    def __init__(self, tmp_path, *, reprobe=None):
        (tmp_path / "infrastructure").mkdir(exist_ok=True)
        (tmp_path / "infrastructure" / "docker-compose.yml").write_text("services: {}\n")
        self.tmp = tmp_path
        self.clock = 100_000.0
        self.rt = Runtime()
        self.events = []
        self.reprobe_answer = reprobe or (op.OLLAMA_STALLED, "still stalled")

    def unload(self):
        self.events.append("unload")
        return [QWEN]

    def reprobe(self):
        self.events.append("reprobe")
        return self.reprobe_answer

    def __call__(self, verdict, *, wait=None):
        self.clock += op.OLLAMA_RESTART_MIN_INTERVAL_S + 1 if wait is None else wait
        return op.heal_owned_local_models(
            verdict, "probe said so", self.tmp, "podman", _row(),
            run=self.rt,
            find=lambda _s, runtime: "vco_local_models",
            identity=lambda _n, _r: _c.ComposeIdentity(project="infrastructure"),
            vct_root=self.tmp / "vct",
            now=lambda: self.clock,
            auto_restart=True,
            unload=self.unload,
            reprobe=self.reprobe,
        )


def test_busy_queue_on_an_old_container_never_restarts(tmp_path):
    """Leave-alone: old container + timeout while the server's tasks move → BUSY →
    no restart, however many session starts probe it."""
    heal = _Heal(tmp_path)
    for n in range(op.OLLAMA_WEDGED_MIN_STRIKES + 2):
        readings = iter([{"jina": ("loaded", ((0, n, True),))},
                         {"jina": ("loaded", ((0, n + 1, True),))}])
        verdict, _ = op.ollama_embed_verdict(
            BASE, QWEN,
            http=FakeEmbedHttp(exc=TimeoutError("long queue")),
            container=lambda: op.ContainerRun(exists=True, running=True, started_at=0.0),
            now=lambda: heal.clock,
            driver_probe=lambda: False,
            activity=lambda: next(readings),
        )
        action, _ = heal(verdict)
        assert action == "not_restartable"
    assert "restart" not in _verbs(heal.rt)
    assert heal.events == []


def test_one_stall_is_a_strike_and_never_a_restart(tmp_path):
    heal = _Heal(tmp_path)
    action, detail = heal(op.OLLAMA_STALLED)
    assert action == "stall_suspected"
    assert f"1/{op.OLLAMA_WEDGED_MIN_STRIKES}" in detail
    assert heal.rt.calls == [] and heal.events == []


def test_stalls_closer_than_the_rate_interval_do_not_add_strikes(tmp_path):
    heal = _Heal(tmp_path)
    heal(op.OLLAMA_STALLED)
    for _ in range(op.OLLAMA_WEDGED_MIN_STRIKES + 2):
        action, _ = heal(op.OLLAMA_STALLED, wait=60)
        assert action == "stall_suspected"
    assert heal.rt.calls == [] and heal.events == []


def test_any_answer_between_stalls_breaks_the_chain(tmp_path):
    heal = _Heal(tmp_path)
    for _ in range(op.OLLAMA_WEDGED_MIN_STRIKES - 1):
        heal(op.OLLAMA_STALLED)
    heal(op.OLLAMA_BUSY)
    action, detail = heal(op.OLLAMA_STALLED)
    assert action == "stall_suspected" and f"1/{op.OLLAMA_WEDGED_MIN_STRIKES}" in detail
    assert heal.rt.calls == []


def test_confirmed_wedge_unloads_first_and_skips_the_restart_when_that_clears_it(tmp_path):
    heal = _Heal(tmp_path, reprobe=(op.OLLAMA_READY, "finite non-zero"))
    for _ in range(op.OLLAMA_WEDGED_MIN_STRIKES - 1):
        assert heal(op.OLLAMA_STALLED)[0] == "stall_suspected"
    action, detail = heal(op.OLLAMA_STALLED)
    assert action == "unloaded"
    assert QWEN in detail
    assert heal.events == ["unload", "reprobe"]
    assert "restart" not in _verbs(heal.rt)
    record = json.loads(
        (tmp_path / "vct" / "logs" / "local-models-health.log").read_text().splitlines()[-1]
    )
    assert record["verdict"] == op.OLLAMA_WEDGED and record["action"] == "unloaded"
    # The chain is cleared: the next stall starts again from one.
    assert heal(op.OLLAMA_STALLED)[1].startswith("stall 1/")


def test_confirmed_wedge_restarts_once_only_when_the_unload_did_not_clear_it(tmp_path):
    heal = _Heal(tmp_path)
    for _ in range(op.OLLAMA_WEDGED_MIN_STRIKES - 1):
        heal(op.OLLAMA_STALLED)
    action, _ = heal(op.OLLAMA_STALLED)
    assert action == op.RESTARTED
    assert heal.events == ["unload", "reprobe"]
    assert _verbs(heal.rt).count("restart") == 1


def test_a_load_crash_is_also_unloaded_before_any_restart(tmp_path):
    heal = _Heal(tmp_path, reprobe=(op.OLLAMA_READY, "ok"))
    action, _ = heal(op.OLLAMA_LOAD_CRASHED)
    assert action == "unloaded"
    assert "restart" not in _verbs(heal.rt)
    heal.reprobe_answer = (op.OLLAMA_LOAD_CRASHED, "crashed again")
    action, _ = heal(op.OLLAMA_LOAD_CRASHED)
    assert action == op.RESTARTED
    assert heal.events == ["unload", "reprobe", "unload", "reprobe"]


class _UnloadHttp:
    def __init__(self, models):
        self.models = models
        self.posts = []

    def get_json(self, url, timeout):
        assert url == BASE + "/models"
        return {"data": [{"id": m, "status": {"value": v}} for m, v in self.models.items()]}

    def post_json(self, url, payload, timeout):
        self.posts.append((url, dict(payload)))
        return SimpleNamespace(status_code=200, text='{"success":true}')


def test_unload_asks_the_router_to_unload_every_model_holding_memory():
    http = _UnloadHttp({"jina": "loading", "qwen": "loaded", "arctic": "unloaded",
                        "q9": "sleeping"})
    assert op.unload_server_models(BASE, http=http) == ["jina", "qwen"]
    assert http.posts == [
        (BASE + "/models/unload", {"model": "jina"}),
        (BASE + "/models/unload", {"model": "qwen"}),
    ]


def test_real_http_layer_returns_a_full_size_success_body(tmp_path):
    """Regression (live check 2026-12-10): the production HTTP layer cut EVERY
    body to 4000 chars, so a healthy Ollama's 1024-dim embedding (~20 KB of
    JSON) was unparseable and the probe answered `unknown`. Exercised through
    a real loopback HTTP server, not the fake layer the other tests use."""
    import http.server
    import json as _json
    import threading

    from vco_lib import local_models_ops

    vector = [0.0123456789 + i * 1e-6 for i in range(1024)]
    body = _json.dumps({"model": "m", "embeddings": [vector]}).encode()
    assert len(body) > 4000

    class _H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # noqa: D401
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/api/embed"
        resp = local_models_ops.UrllibHttp().post_json(url, {"model": "m", "input": "x"}, timeout=10)
        assert resp.status_code == 200
        parsed = _json.loads(resp.text)
        assert len(parsed["embeddings"][0]) == 1024
    finally:
        srv.shutdown()
        srv.server_close()


def test_real_http_layer_still_bounds_an_error_body():
    """Leave-alone side: an error body stays bounded (it is only a message)."""
    import http.server
    import threading

    from vco_lib import local_models_ops

    big = ("x" * 50000).encode()

    class _H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(500)
            self.send_header("Content-Length", str(len(big)))
            self.end_headers()
            self.wfile.write(big)

        def log_message(self, *a):  # noqa: D401
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/api/embed"
        resp = local_models_ops.UrllibHttp().post_json(url, {"model": "m", "input": "x"}, timeout=10)
        assert resp.status_code == 500
        assert len(resp.text) == local_models_ops._ERROR_BODY_MAX
    finally:
        srv.shutdown()
        srv.server_close()
