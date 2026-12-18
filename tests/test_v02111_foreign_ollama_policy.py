# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P7 lane B — a foreign Ollama is described, never used or touched.

Every machine interaction is fake: the shared FakeMachine records runtime argv,
HTTP and port probes are injected, and launcher.db files live under tmp_path.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.common.launcher_db_fixture import make_launcher_db  # noqa: E402
from tests.test_v0297_service_reconcile import FakeMachine, Recorder, run_case  # noqa: E402
from vco_lib import service_detection as det  # noqa: E402
from vco_lib import service_endpoints as se  # noqa: E402
from vco_lib import service_reconcile as sr  # noqa: E402


def _ollama_listing(*models: str) -> det.HttpResponse:
    return det.HttpResponse(200, json.dumps({
        "object": "list",
        "data": [{"id": model, "owned_by": "library"} for model in models],
    }))


def test_ollama_image_is_not_a_local_models_identity():
    foreign = det.ContainerInfo(name="their_ollama", image="docker.io/ollama/ollama:latest", state="running")
    assert det.service_of_container(foreign) is None
    # The historical VCO name remains evidence for the update's switch-over.
    old_own = det.ContainerInfo(name="vco_ollama", image="docker.io/ollama/ollama:latest", state="exited")
    assert det.service_of_container(old_own) == "local_models"


def test_a_probed_ollama_is_described_but_is_not_an_endpoint_vco_can_use():
    probe = det.probe_endpoint(
        "local_models", "http://localhost:11435",
        fetch=lambda url, _timeout: _ollama_listing("qwen3-embedding:0.6b") if url.endswith("/v1/models") else None,
    )
    assert probe.answered and probe.is_service
    assert "ollama" in probe.detail.lower()
    compatible, reason = det.compatibility("local_models", probe, None)
    assert not compatible
    assert "left alone" in reason
    assert det.PROBE_PORTS["local_models"] == (11435,)


def test_vcos_llama_server_remains_detectable():
    body = json.dumps({"data": [{"id": "qwen3-embedding-0.6b", "owned_by": "llamacpp"}]})
    probe = det.probe_endpoint(
        "local_models", "http://localhost:11435",
        fetch=lambda url, _timeout: det.HttpResponse(200, body) if url.endswith("/v1/models") else None,
    )
    assert probe.vco_markers == ("qwen3-embedding:0.6b",)
    assert det.compatibility("local_models", probe, None) == (True, "")


def test_a_foreign_ollama_on_11435_is_left_alone_and_vco_uses_the_next_free_port(tmp_path):
    case = {
        "id": "foreign-on-canonical", "phase": "install", "has_gpu": False,
        "http": {"localhost:11435": {"service": "local_models", "models": ["qwen3-embedding:0.6b"]}},
        "busy_ports": [11435], "expect": {},
    }
    result, db, machine, _recorder, _root = run_case(tmp_path, case)
    row = se.load_rows(db)["local_models"]
    assert (row.mode, row.host, row.port) == ("vco_managed", "localhost", 11436)
    assert result.outcomes["local_models"].adopted_without_prompt is None
    assert "service_adopted_without_prompt" not in [entry.condition_id for entry in result.entries]
    assert any("http://localhost:11435" in line and "left alone" in line and "11436" in line
               for line in result.lines)
    assert all(argv[1] in ("ps", "inspect") for argv in machine.argv_log)


def _seed_adopted(tmp_path: Path, row: se.EndpointRow) -> Path:
    db = make_launcher_db(tmp_path / "launcher.db")
    se.write_rows([row], db_path=db)
    return db


def test_update_converts_an_adopted_container_once_and_preserves_its_store(tmp_path):
    mount = {"kind": "bind", "source": "/srv/models", "destination": "/root/.ollama"}
    db = _seed_adopted(tmp_path, se.EndpointRow(
        "local_models", "adopted_container", 11435, "user_cli",
        container_name="their_ollama", data_mount=mount,
    ))
    machine = FakeMachine(
        [{"name": "their_ollama", "image": "ollama/ollama:latest", "state": "running",
          "project": "theirs", "ports": {"11434": 11435}}],
        {"localhost:11435": {"service": "local_models", "models": ["qwen3-embedding:0.6b"]}},
        busy_ports=[11435],
    )
    recorder = Recorder()
    case = {"id": "convert-container", "phase": "update", "has_gpu": False, "expect": {}}
    first, *_ = run_case(tmp_path, case, db=db, machine=machine, recorder=recorder)
    row = se.load_rows(db)["local_models"]
    assert (row.mode, row.host, row.port, row.container_name) == (
        "vco_managed", "localhost", 11436, "vco_local_models",
    )
    assert row.data_mount == mount
    assert "local_models" in first.written
    assert recorder.reprojected == 1 and recorder.registered == 1
    assert machine.started == []
    assert all(argv[1] in ("ps", "inspect") for argv in machine.argv_log)

    second, *_ = run_case(tmp_path, case, db=db, machine=machine, recorder=recorder)
    assert second.written == []
    assert recorder.reprojected == 1 and recorder.registered == 1
    assert se.load_rows(db)["local_models"].to_json() == row.to_json()


def test_update_converts_an_adopted_external_with_the_default_store(tmp_path, monkeypatch):
    store = tmp_path / "ollama-models"
    monkeypatch.setenv("OLLAMA_MODELS", str(store))
    db = _seed_adopted(tmp_path, se.EndpointRow(
        "local_models", "adopted_external", 11435, "user_cli", host="localhost",
    ))
    machine = FakeMachine(
        http={"localhost:11435": {"service": "local_models", "models": ["llama3:8b"]}},
        busy_ports=[11435],
    )
    case = {"id": "convert-external", "phase": "update", "has_gpu": False, "expect": {}}
    result, *_ = run_case(tmp_path, case, db=db, machine=machine)
    row = se.load_rows(db)["local_models"]
    assert (row.mode, row.port) == ("vco_managed", 11436)
    assert row.data_mount == {"kind": "bind", "source": str(store), "destination": "/root/.ollama"}
    assert result.outcomes["local_models"].adopted_without_prompt is None


def test_session_leaves_a_legacy_adopted_container_row_and_container_alone(tmp_path):
    db = _seed_adopted(tmp_path, se.EndpointRow(
        "local_models", "adopted_container", 11435, "user_cli", container_name="their_ollama",
    ))
    machine = FakeMachine([
        {"name": "their_ollama", "image": "ollama/ollama:latest", "state": "exited",
         "project": "theirs", "ports": {"11434": 11435}},
    ])
    case = {"id": "session-leave-alone", "phase": "session", "has_gpu": False, "expect": {}}
    result, *_ = run_case(tmp_path, case, db=db, machine=machine)
    row = se.load_rows(db)["local_models"]
    assert (row.mode, row.container_name, row.port) == ("adopted_container", "their_ollama", 11435)
    assert machine.started == []
    assert all(argv[1] in ("ps", "inspect") for argv in machine.argv_log)


def test_local_models_adopt_and_hand_over_verbs_refuse_before_probing_or_touching(tmp_path):
    parser = se._build_arg_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["adopt", "--service", "local_models", "--url", "http://localhost:11435"])
    with pytest.raises(SystemExit):
        parser.parse_args(["hand-to-vco", "--service", "local_models"])
    for flag in ("local_models=adopt:url:http://localhost:11435", "local_models=adopt:container:their_ollama"):
        with pytest.raises(ValueError):
            sr.parse_service_flag(flag)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a refused local_models adoption probed or touched something")

    lines: list[str] = []
    assert sr.adopt_endpoint(
        "local_models", url="http://localhost:11435", orchestrator_root=tmp_path,
        run=forbidden, fetch=forbidden, out=lines.append,
    ) == 2
    assert "cannot be adopted" in lines[-1]

    db = _seed_adopted(tmp_path, se.EndpointRow(
        "local_models", "adopted_container", 11435, "user_cli", container_name="vco_local_models",
    ))
    assert sr.hand_to_vco(
        "local_models", orchestrator_root=tmp_path, db_path=db, run=forbidden, out=lines.append,
    ) == 1
    assert "cannot be handed" in lines[-1]


def test_verify_never_stamps_a_foreign_ollama_as_vcos_managed_server(tmp_path):
    db = make_launcher_db(tmp_path / "launcher.db")
    se.write_rows([se.EndpointRow("local_models", "vco_managed", 11435, "install_probe")], db_path=db)
    entries = sr.verify(
        None, db_path=db, wait_s=0,
        fetch=lambda url, _timeout: _ollama_listing("llama3:8b") if url.endswith("/v1/models") else None,
    )
    assert se.load_rows(db)["local_models"].verified_at is None
    assert [entry.condition_id for entry in entries] == ["service_endpoint_unreachable"]
