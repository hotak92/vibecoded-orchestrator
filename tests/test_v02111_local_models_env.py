# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P7 lanes D + E: the local model server's transport env and small
stored state under runtime-neutral names.

* ONE Python reader, ``vco_lib.local_model_server.endpoint.base_url``:
  ``LOCAL_MODELS_URL`` →
  ``http://127.0.0.1:11435``; the code_embed container's twin (no ``vco_lib``
  in that image) answers the same case table.
* The writers project the new names only (``transport_env``, the project
  projection, ``~/.claude.json``'s weaviate-kg entry).
* A project file that still carries ``OLLAMA_URL`` keeps it (the projection
  never touches a non-canonical key); the next projection writes
  ``LOCAL_MODELS_URL`` beside it; no reader honours the old one (v0.2.112).
* ``infrastructure/.env``: the managed block is written under the new names,
  an old-named block line is carried under its new name, and ONE pass renames
  an outside-the-block user line unless the new name is already assigned.
* The install record (D8): written as ``local_models_profile.json``; read from
  it, else (while it does not exist) from ``ollama_pull_profile.json``.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from vco_lib import compose_env  # noqa: E402
from vco_lib import embedding_pull_plan as epp  # noqa: E402
from vco_lib import service_endpoints as se  # noqa: E402
from vco_lib.local_model_server import endpoint  # noqa: E402
from vco_lib.loopback_address import same_service_address  # noqa: E402

#: (environ, expected) — the ONE resolution order, shared by both readers.
URL_CASES = [
    ({}, "http://127.0.0.1:11435"),
    ({"LOCAL_MODELS_URL": "http://new:1"}, "http://new:1"),
    ({"OLLAMA_URL": "http://old:2"}, "http://127.0.0.1:11435"),
    ({"LOCAL_MODELS_URL": "http://new:1", "OLLAMA_URL": "http://old:2"}, "http://new:1"),
    ({"LOCAL_MODELS_URL": "   ", "OLLAMA_URL": "http://old:2"}, "http://127.0.0.1:11435"),
    ({"LOCAL_MODELS_URL": "", "OLLAMA_URL": "  "}, "http://127.0.0.1:11435"),
    ({"LOCAL_MODELS_URL": " http://new:1 "}, "http://new:1"),
]


def _container_twin():
    """``local_models_url`` from code_embedding_service/server.py, executed
    alone (importing the server needs the image's torch stack)."""
    src = (REPO / "claude_mcp_servers" / "code_embedding_service" / "server.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.parse(src).body
              if isinstance(n, ast.FunctionDef) and n.name == "local_models_url")
    ns: dict = {"os": __import__("os")}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "server.py", "exec"), ns)  # noqa: S102
    return ns["local_models_url"]


@pytest.mark.parametrize("environ,expected", URL_CASES)
def test_the_one_reader_order(environ, expected) -> None:
    assert endpoint.base_url(environ) == expected


@pytest.mark.parametrize("environ,expected", URL_CASES)
def test_the_container_twin_answers_the_same_table(environ, expected) -> None:
    # Its last-resort default still says ``localhost``: inside a Linux container
    # that costs nothing, and the wording is part of the image's identity (a
    # change would rebuild it on every install).
    assert same_service_address(_container_twin()(environ), expected)


def test_stated_url_is_the_env_legs_only() -> None:
    assert endpoint.stated_url({}) is None
    assert endpoint.stated_url({"OLLAMA_URL": "http://old:2"}) is None
    assert endpoint.stated_url({"LOCAL_MODELS_URL": "http://n:1", "OLLAMA_URL": "http://o:2"}) == "http://n:1"


def test_the_default_matches_the_service_registry() -> None:
    assert endpoint.DEFAULT_PORT == se.DEFAULT_PORTS["local_models"]
    assert endpoint.DEFAULT_URL == se.render_url("local_models", None)


def test_the_reader_reads_the_process_env(monkeypatch) -> None:
    monkeypatch.setenv("LOCAL_MODELS_URL", "http://proc-new:3")
    monkeypatch.setenv("OLLAMA_URL", "http://proc-old:4")
    assert endpoint.base_url() == "http://proc-new:3"
    monkeypatch.delenv("LOCAL_MODELS_URL")
    assert endpoint.base_url() == endpoint.DEFAULT_URL


def test_transport_env_projects_the_new_names_only() -> None:
    env = se.transport_env({})
    assert env["LOCAL_MODELS_URL"] == "http://127.0.0.1:11435"
    assert env["LOCAL_MODELS_PORT"] == "11435"
    assert "OLLAMA_URL" not in env and "OLLAMA_PORT" not in env


# ─── stale OLLAMA_URL in project files: preserved, inert ────────────────


def test_a_stale_ollama_url_is_kept_and_the_new_key_wins(tmp_path: Path) -> None:
    """The projection deliberately PRESERVES a pre-v0.2.111 ``OLLAMA_URL``
    (non-canonical keys are never touched) and writes ``LOCAL_MODELS_URL``
    beside it; the one reader answers the new key only."""
    from vco_lib.config_projection import apply_project_env

    claude = tmp_path / ".claude"
    claude.mkdir()
    local = claude / "settings.local.json"
    local.write_text(json.dumps({"env": {"OLLAMA_URL": "http://stale:11435"}}), encoding="utf-8")
    before = json.loads(local.read_text())["env"]
    assert endpoint.base_url(before) == endpoint.DEFAULT_URL

    bundle = {
        "canonical_env": {
            "KG_COLLECTION": "TestKG", "PROJECT_NAME": "Test", "ACTIVE_EMBEDDING": "qwen3",
            "WEAVIATE_URL": "http://127.0.0.1:8081", "WEAVIATE_PORT": "8081",
            "LOCAL_MODELS_URL": "http://row-host:21435", "LOCAL_MODELS_PORT": "21435",
        },
        "project_id": "test-id",
        "project_root": tmp_path,
    }
    apply_project_env(bundle, surfaces=["claude_settings_json"])
    after = json.loads(local.read_text())["env"]
    assert after["LOCAL_MODELS_URL"] == "http://row-host:21435"
    assert after["LOCAL_MODELS_PORT"] == "21435"
    assert after["OLLAMA_URL"] == "http://stale:11435", "a non-canonical key is never touched"
    assert endpoint.base_url(after) == "http://row-host:21435"


# ─── infrastructure/.env (§3.3) ─────────────────────────────────────────


def _row(mode="vco_managed", host="localhost", port=11435, mount=None):
    return SimpleNamespace(mode=mode, host=host, port=port, scheme="http",
                           data_mount=mount, grpc_port=None, container_name=None)


def _env(infra: Path) -> str:
    return (infra / ".env").read_text(encoding="utf-8")


def test_an_outside_user_port_line_is_renamed_and_kept(tmp_path: Path, capsys) -> None:
    """PLAN-CHECK F4: a user who moved the port by hand keeps it — with no
    local_models row the row states nothing, so the renamed line stays."""
    infra = tmp_path
    (infra / ".env").write_text(
        "# mine\nOLLAMA_PORT=12000\nVCT_OLLAMA_DATA_SOURCE=/data/ollama\n", encoding="utf-8")
    result = compose_env.write_service_keys(infra, {}, runtime="podman")
    text = _env(infra)
    assert "LOCAL_MODELS_PORT=12000" in text
    assert "OLLAMA_PORT" not in text
    assert "VCT_OLLAMA_DATA_SOURCE=/data/ollama" in text, "class-B knobs are not renamed"
    assert result.renamed == [
        "infrastructure/.env: renamed OLLAMA_PORT=12000 to LOCAL_MODELS_PORT=12000 (v0.2.111)"]
    assert "renamed OLLAMA_PORT=12000" in capsys.readouterr().err
    # Idempotent: a second run finds nothing to rename and changes nothing.
    again = compose_env.write_service_keys(infra, {}, runtime="podman")
    assert again.renamed == [] and again.action == "unchanged" and _env(infra) == text


def test_an_old_line_is_left_when_the_new_name_is_assigned(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "LOCAL_MODELS_PORT=13000\nOLLAMA_PORT=12000\nCODE_EMBED_OLLAMA_URL=http://h:1\n", encoding="utf-8")
    reports = compose_env.rename_env_key_lines(tmp_path)
    text = _env(tmp_path)
    assert "LOCAL_MODELS_PORT=13000" in text and "OLLAMA_PORT=12000" in text
    assert "CODE_EMBED_LOCAL_MODELS_URL=http://h:1" in text
    assert any("OLLAMA_PORT=12000 left as is" in r for r in reports)
    assert any("renamed CODE_EMBED_OLLAMA_URL=http://h:1" in r for r in reports)
    assert compose_env.rename_env_key_lines(tmp_path) == [r for r in reports if "left as is" in r]


def test_a_pre_v0111_block_is_rewritten_under_the_new_names(tmp_path: Path) -> None:
    begin, end = compose_env._SERVICE_BLOCK_BEGIN, compose_env._SERVICE_BLOCK_END
    (tmp_path / ".env").write_text(
        f"{begin}\nOLLAMA_PORT=11436\nCODE_EMBED_OLLAMA_URL=http://gpu:1\n{end}\n", encoding="utf-8")
    # No local_models row: both keys are CARRIED — under their new names.
    result = compose_env.write_service_keys(tmp_path, {}, runtime="podman")
    text = _env(tmp_path)
    assert "LOCAL_MODELS_PORT=11436" in text
    assert "CODE_EMBED_LOCAL_MODELS_URL=http://gpu:1" in text
    assert "OLLAMA_PORT" not in text and "CODE_EMBED_OLLAMA_URL" not in text
    assert result.carried["LOCAL_MODELS_PORT"] == "11436"
    # With a vco_managed row the row states the port.
    compose_env.write_service_keys(tmp_path, {"local_models": _row(port=11437)}, runtime="podman")
    assert "LOCAL_MODELS_PORT=11437" in _env(tmp_path)


# ── PN-1 H2: a row with no ``backend`` attribute is container-backed ────


def test_a_duck_typed_row_without_backend_reads_as_container() -> None:
    """The ``Mapping[str, Any]`` row contract is duck-typed: a row that has no
    ``backend`` attribute states exactly what a container-backed row does."""
    bind = {"kind": "bind", "source": "/srv/models"}
    duck = {"local_models": _row(port=11437, mount=bind),
            "weaviate": _row(mode="adopted_container", port=8090)}
    explicit = {s: SimpleNamespace(**vars(r), backend="container") for s, r in duck.items()}
    values, notes = compose_env.service_key_values(duck, runtime="podman")
    assert (values, notes) == compose_env.service_key_values(explicit, runtime="podman")
    assert values["LOCAL_MODELS_PORT"] == "11437"
    assert values["VCT_OLLAMA_DATA_SOURCE"] == "/srv/models"
    assert compose_env.CODE_EMBED_LOCAL_MODELS_URL_KEY not in values
    # The carried data knobs: a mount-less container-backed row keeps them.
    assert compose_env._carried_keys(duck, values) == compose_env._carried_keys(explicit, values)
    assert "VCT_WEAVIATE_DATA_SOURCE" in compose_env._carried_keys(duck, values)


def test_write_service_keys_accepts_a_row_without_backend(tmp_path: Path) -> None:
    begin, end = compose_env._SERVICE_BLOCK_BEGIN, compose_env._SERVICE_BLOCK_END
    (tmp_path / ".env").write_text(f"{begin}\nVCT_OLLAMA_VOLUME_NAME=keep_me\n{end}\n",
                                   encoding="utf-8")
    result = compose_env.write_service_keys(
        tmp_path, {"local_models": _row(mode="adopted_container", port=11438)}, runtime="podman")
    text = _env(tmp_path)
    assert "VCT_OLLAMA_VOLUME_NAME=keep_me" in text          # carried: container-backed, no mount
    assert result.carried.get("VCT_OLLAMA_VOLUME_NAME") == "keep_me"


def test_a_native_row_still_carries_no_data_knob(tmp_path: Path) -> None:
    """The native behaviour PN-1 shipped is unchanged by the getattr default."""
    native = SimpleNamespace(**vars(_row(port=11439)), backend="native")
    values, _notes = compose_env.service_key_values({"local_models": native}, runtime="podman")
    assert "LOCAL_MODELS_PORT" not in values
    assert values[compose_env.CODE_EMBED_LOCAL_MODELS_URL_KEY].endswith(":11439")
    carried = compose_env._carried_keys({"local_models": native}, values)
    assert not set(compose_env.DATA_KNOBS["local_models"]) & set(carried)


def test_the_compose_file_reads_the_new_names() -> None:
    text = (REPO / "infrastructure" / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"${VCT_BIND_HOST:-127.0.0.1}:${LOCAL_MODELS_PORT:-11435}:11434"' in text
    assert 'LOCAL_MODELS_URL: "${CODE_EMBED_LOCAL_MODELS_URL:-http://vco_local_models:11434}"' in text
    assert "${OLLAMA_PORT" not in text and "${CODE_EMBED_OLLAMA_URL" not in text
    assert compose_env.SERVICE_PORT_KEYS["local_models"] == "LOCAL_MODELS_PORT"


# ─── D8: the install record ─────────────────────────────────────────────


def _cfg():
    return {"text_model": "qwen3-embedding:0.6b", "code_backend": "gpu", "code_model": "codesage"}


def test_the_record_is_written_under_the_new_name_only(tmp_path: Path) -> None:
    epp.record_profile(tmp_path, _cfg(), ["qwen3.5:9b"])
    assert (tmp_path / ".claude" / "state" / "local_models_profile.json").is_file()
    assert not (tmp_path / ".claude" / "state" / "ollama_pull_profile.json").exists()
    assert epp.read_record(tmp_path)["capability_tier"] == ["qwen3.5:9b"]


def test_the_old_record_is_read_while_the_new_one_is_absent(tmp_path: Path) -> None:
    old = tmp_path / ".claude" / "state" / "ollama_pull_profile.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"code_model": "jina-old"}), encoding="utf-8")
    assert epp.read_record(tmp_path) == {"code_model": "jina-old"}
    # The new record wins as soon as it exists.
    epp.record_profile(tmp_path, _cfg(), [])
    assert epp.read_record(tmp_path)["code_model"] == "codesage"
    # An unreadable new record is None — never a silent fall back.
    (tmp_path / ".claude" / "state" / "local_models_profile.json").write_text("{", encoding="utf-8")
    assert epp.read_record(tmp_path) is None
