# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P2 — VCO's local model server runs llama.cpp ``llama-server``.

Pins: the router preset is generated from the model registry (one home) and
the committed file matches it; the compose service and every GPU overlay run
the pinned llama.cpp images with the preset and the Ollama store mounted
read-only; the liveness / presence / inventory readers speak the router's
``/v1/models``; the functional health evidence (probe body, classifier,
progress snapshot, unload) is llama-server's; the AMD overlay falls back to
Vulkan without ROCm; the disk guard sizes a first pull of the new repository.
PN-2 also pins the native/container preset path mapper and the native launch
descriptor's parity with the compose router command.

No test contacts a real server, container runtime or Weaviate.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.common.fake_llama_server import FakeModel, fake_llama_server  # noqa: E402
from vco_lib import compose_image_prepull as prepull  # noqa: E402
from vco_lib import compose_provider as cp  # noqa: E402
from vco_lib import local_models_ops as op  # noqa: E402
from vco_lib import service_adoption as sa  # noqa: E402
from vco_lib import service_detection as sd  # noqa: E402
from vco_lib import service_lifecycle as sl  # noqa: E402
from vco_lib.local_model_server import health  # noqa: E402
from vco_lib.local_model_server import preset as ps  # noqa: E402
from vco_lib.local_model_server import registry  # noqa: E402

INFRA = REPO_ROOT / "infrastructure"
QWEN = "qwen3-embedding:0.6b"
JINA = "unclemusclez/jina-embeddings-v2-base-code:latest"
DIGEST = re.compile(r"^ghcr\.io/ggml-org/llama\.cpp:(server(?:-[a-z]+)?)@sha256:[0-9a-f]{64}$")


@pytest.fixture(autouse=True)
def _wire_test_key(monkeypatch):
    from vco_lib.local_model_server import api_key

    monkeypatch.setattr(api_key, "auth_headers_for", lambda _url, row=None: api_key.auth_headers())


def _compose(name: str) -> dict:
    return yaml.safe_load((INFRA / name).read_text(encoding="utf-8"))


def _service(name: str) -> dict:
    return _compose(name)["services"]["local_models"]


# ── the preset: generated from the registry, committed, never hand-written ──


def test_the_committed_preset_is_the_registry_rendering():
    assert ps.PRESET_FILE.read_text(encoding="utf-8") == ps.render_preset()
    assert ps.main(["check"]) == 0


def test_a_stale_preset_file_is_reported(tmp_path, capsys):
    stale = tmp_path / "local-models.ini"
    stale.write_text(ps.render_preset().replace("c = 10240", "c = 2048"), encoding="utf-8")
    assert ps.main(["check", "--file", str(stale)]) == 1
    assert "stale" in capsys.readouterr().err


def _sections(text: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    current = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            current = out.setdefault(line.strip("[]"), {})
        elif current is not None:
            key, _, value = line.partition("=")
            current[key.strip()] = value.strip()
    return out


def test_every_registry_row_is_one_section_with_its_window_and_flags():
    sections = _sections(ps.render_preset())
    assert sections["*"]["fit"] == "off", "the window must never float with free memory"
    for spec in registry.load_registry():
        sec = sections[spec.served_as]
        assert sec["model"] == ps.container_model_path(spec)
        assert sec["c"] == str(spec.context)
        assert sec["np"] == "1" and sec["n-gpu-layers"] == "99"
        if spec.is_embedding:
            # A pooled embedding must fit ONE ubatch: b = ub = c (review L1).
            assert sec["embeddings"] == "true"
            assert sec["b"] == sec["ub"] == sec["c"]
            assert sec["pooling"] == spec.pooling
            assert "reasoning" not in sec
        else:
            assert "embeddings" not in sec
            # Server half of "no thinking where VCO needs none" (P0 §4.4).
            assert sec["reasoning"] == "off"
            assert sec["temp"] == "1"


def test_every_model_is_read_from_models_whatever_its_sources():
    """One path per row (owner 2026-12-14): the embedders VCO used under
    Ollama are linked or downloaded into ``/models`` like every other file,
    so the preset never names a blob in the store mount.

    RED-PROOF: the pre-change preset read qwen and jina at
    ``/root/.ollama/models/blobs/sha256-<digest>``."""
    sections = _sections(ps.PRESET_FILE.read_text(encoding="utf-8"))
    for spec in registry.load_registry():
        assert ps.container_model_path(spec) == f"/models/{spec.file}", spec.id
        assert sections[spec.served_as]["model"] == f"/models/{spec.file}", spec.id
    assert ps.OLLAMA_STORE_MOUNT not in ps.render_preset()


# The container bytes before the native mapper existed. This is deliberately
# independent of the generator: changing a flag or a model line cannot be made
# green by regenerating the committed file.
CONTAINER_PRESET_SHA256 = "de1dc9f9b21bb2768e8da077a61a78f87d9b4f2f2a43d4d0b5cd2516242289da"


def test_the_container_rendering_is_byte_identical_to_the_pre_native_one():
    text = ps.render_preset()
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == CONTAINER_PRESET_SHA256
    assert ps.PRESET_FILE.read_bytes() == text.encode("utf-8")


def test_native_rendering_changes_only_model_lines_and_preserves_spaces(tmp_path):
    models_dir = tmp_path / "models with spaces"
    specs = registry.load_registry()
    native = ps.render_preset(
        specs,
        path_mapper=lambda spec: ps.native_model_path(spec, models_dir),
    )
    container_lines = ps.render_preset(specs).splitlines()
    native_lines = native.splitlines()
    assert len(native_lines) == len(container_lines)

    changed: list[int] = []
    for number, (container, host) in enumerate(zip(container_lines, native_lines, strict=True)):
        if container == host:
            continue
        assert container.startswith("model = ") and host.startswith("model = "), (number, container, host)
        spec = specs[len(changed)]
        assert host == f"model = {models_dir / spec.file}"
        assert container == f"model = {ps.MODELS_MOUNT}/{spec.file}"
        changed.append(number)
    assert len(changed) == len(specs), "every registry row moved to its provisioned host file"
    assert str(models_dir) in native and " " in str(models_dir)


@pytest.mark.parametrize(("platform", "host"), [
    ("win32", "0.0.0.0"), ("darwin", "0.0.0.0"), ("linux", "127.0.0.1"),
])
def test_native_launch_descriptor_equals_the_compose_command(tmp_path, platform, host):
    """The native argv IS the compose router command except these values:

    * ``--models-preset``: the host path of the native preset (the container
      reads its mounted copy);
    * ``--port``: the ``local_models`` endpoint row's HOST port (what every
      client's ``LOCAL_MODELS_URL`` names) — the container listens on 11434
      only because compose publishes it on the row's port;
    * ``--api-key-file``: the HOST path of the machine's key (the container
      reads the same file mounted at ``api_key.CONTAINER_KEY_PATH``);
    * ``--host`` — only where no VM-hosted container needs to reach it
      (v0.2.111 NETX, owner ruling 2026-12-16): on Windows and macOS the
      native server binds ``0.0.0.0`` like the container (a container in the
      engine's VM never reaches host loopback; the server is key-gated);
      elsewhere ``127.0.0.1``.
    """
    from vco_lib.local_model_server import api_key, launch

    models_dir = tmp_path / "models with spaces"
    executable = tmp_path / "runtime with spaces" / "llama-server"
    key_file = tmp_path / "keys with spaces" / "local-models.key"
    descriptor = launch.native_launch_descriptor(
        executable,
        models_dir,
        port=11435,
        env={"VCO_TEST_NATIVE": "value with spaces"},
        api_key_file=key_file,
        platform=platform,
    )

    compose = list(_service("docker-compose.yml")["command"])
    assert compose[compose.index("--host") + 1] == "0.0.0.0", "the container keeps 0.0.0.0"
    assert compose[compose.index("--port") + 1] == str(ps.CONTAINER_PORT)
    assert compose[compose.index("--api-key-file") + 1] == api_key.CONTAINER_KEY_PATH
    expected = list(compose)
    expected[expected.index("--models-preset") + 1] = str(models_dir / launch.NATIVE_PRESET_FILENAME)
    expected[expected.index("--host") + 1] = host
    expected[expected.index("--port") + 1] = "11435"
    expected[expected.index("--api-key-file") + 1] = str(key_file)
    assert list(descriptor.argv) == expected
    differing = [i for i, (a, b) in enumerate(zip(compose, descriptor.argv)) if a != b]
    flags = ["--models-preset", "--port", "--api-key-file"] + ([] if host == "0.0.0.0" else ["--host"])
    assert sorted(compose[i - 1] for i in differing) == sorted(flags)
    assert launch.native_host(platform) == host
    assert descriptor.exe == str(executable)
    assert descriptor.cwd == str(executable.parent)
    assert descriptor.port == 11435
    assert descriptor.env == {"VCO_TEST_NATIVE": "value with spaces"}


def test_native_launch_descriptor_names_the_machine_key_file_never_the_key(tmp_path):
    """v0.2.111 NETX: by default the descriptor names the machine key's PATH
    (``api_key.key_path()``); the key itself is in neither argv nor
    ``launch.json``."""
    from vco_lib.local_model_server import api_key, launch

    descriptor = launch.native_launch_descriptor(tmp_path / "llama-server", tmp_path, port=11435)
    argv = list(descriptor.argv)
    assert argv[argv.index("--api-key-file") + 1] == str(api_key.key_path())
    path = launch.write_native_launch(descriptor, tmp_path)
    text = path.read_text(encoding="utf-8")
    assert api_key.read_key() not in text
    assert api_key.read_key() not in " ".join(argv)


@pytest.mark.parametrize("port", [11435, 23456])
def test_native_launch_descriptor_listens_on_the_given_port(tmp_path, port):
    from vco_lib.local_model_server import launch

    descriptor = launch.native_launch_descriptor(tmp_path / "llama-server", tmp_path, port=port)
    argv = list(descriptor.argv)
    assert descriptor.port == port and argv[argv.index("--port") + 1] == str(port)
    with pytest.raises(ValueError):
        launch.native_launch_descriptor(tmp_path / "llama-server", tmp_path, port=0)


def test_native_launch_descriptor_writes_the_supervisor_json(tmp_path):
    from vco_lib.local_model_server import launch

    models_dir = tmp_path / "state with spaces" / "local-models"
    descriptor = launch.native_launch_descriptor(
        tmp_path / "runtime with spaces" / "llama-server",
        models_dir,
        port=11435,
    )

    path = launch.write_native_launch(descriptor, models_dir)

    assert path == models_dir / launch.LAUNCH_FILENAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert set(payload) == {"exe", "argv", "env", "cwd", "port"}
    assert payload == descriptor.to_dict()
    assert payload["argv"][1] == str(models_dir / launch.NATIVE_PRESET_FILENAME)
    assert payload["env"] == {} and payload["port"] == 11435


def test_an_unknown_source_or_sampling_key_is_a_broken_install():
    from vco_lib.local_model_server import provision_plan as pp

    spec = registry.lookup("qwen3.5:9b")
    assert spec is not None
    with pytest.raises(pp.ProvisionError, match="broken install"):
        pp.parse_source("s3:bucket/x", spec)
    with pytest.raises(RuntimeError):
        ps._section(dataclasses.replace(spec, sampling={"min_p": 0.1}))


def test_the_servers_own_idle_timer_is_off_and_the_hub_is_the_one_owner():
    """v0.2.111 (owner 2026-12-11: "it is the keep-alive"): ONE owner of idle
    unloading — the background hub, which alone knows the Preferences idle
    time (``never`` included) and the Keep loaded list. The router preset
    turns llama-server's own ``sleep-idle-seconds`` off (``-1``, the server's
    "disabled"): measured on build b13119, that timer ran in each model's
    child whatever the hub did and released the weights when it fired, so any
    value would unload a model the user said to keep. Pinned in the renderer
    AND the committed file every container bind-mounts; and nothing derives
    the preset from the lifetime table any more.

    RED-PROOF: on the pre-change tree both read ``2700``."""
    assert ps.SLEEP_IDLE_DISABLED == -1
    assert _sections(ps.render_preset())["*"]["sleep-idle-seconds"] == "-1"
    assert _sections(ps.PRESET_FILE.read_text(encoding="utf-8"))["*"]["sleep-idle-seconds"] == "-1"
    assert "sleep_idle_seconds" not in vars(ps) and "duration_seconds" not in vars(ps)
    # The compose service still mounts that file: the value above is what runs.
    assert "./local-models.ini:/etc/vco/local-models.ini:ro" in _service("docker-compose.yml")["volumes"]


# ── compose: the service, every overlay, and the constants they share ───────


def test_the_service_runs_the_pinned_router_with_the_preset_and_a_read_only_store():
    svc = _service("docker-compose.yml")
    m = DIGEST.match(svc["image"])
    assert m and m.group(1) == "server", svc["image"]
    assert svc["container_name"] == "vco_local_models"
    cmd = svc["command"]
    assert cmd[cmd.index("--models-preset") + 1] == ps.PRESET_CONTAINER_PATH
    assert cmd[cmd.index("--port") + 1] == str(ps.CONTAINER_PORT)
    assert svc["ports"] == [f"${{VCT_BIND_HOST:-127.0.0.1}}:${{LOCAL_MODELS_PORT:-11435}}:{ps.CONTAINER_PORT}"]
    assert f"${{VCT_OLLAMA_DATA_SOURCE:-ollama_data}}:{ps.OLLAMA_STORE_MOUNT}:ro" in svc["volumes"]
    assert f"./local-models.ini:{ps.PRESET_CONTAINER_PATH}:ro" in svc["volumes"]
    assert not any(str(k).startswith("OLLAMA_") for k in (svc.get("environment") or {}))
    assert sa.CONTAINER_MOUNT_TARGETS["local_models"] == ps.OLLAMA_STORE_MOUNT
    assert sd.CONTAINER_PORTS["local_models"] == ps.CONTAINER_PORT


def test_legacy_compose_uses_the_same_identity_and_models_mount():
    doc = yaml.safe_load(
        (REPO_ROOT / "claude_mcp_servers" / "compose.yaml").read_text(encoding="utf-8")
    )
    svc = doc["services"]["local_models"]
    assert svc["container_name"] == "vco_local_models"
    assert "${VCT_LOCAL_MODELS_SOURCE:-local_models}:/models:ro" in svc["volumes"]
    assert "ollama_models:/root/.ollama:ro" in svc["volumes"]
    assert doc["volumes"]["local_models"]["name"] == "vco_local_models_data"
    assert doc["volumes"]["ollama_models"]["name"] == "vco_ollama_models"


@pytest.mark.parametrize(("overlay", "variant"), [
    ("docker-compose.gpu.yml", "server-cuda"),
    ("podman-compose.gpu.yml", "server-cuda"),
    ("docker-compose.rocm.yml", "server-rocm"),
    ("podman-compose.rocm.yml", "server-rocm"),
    ("docker-compose.amd-rocm.yml", "server-rocm"),
    ("podman-compose.amd-rocm.yml", "server-rocm"),
    ("docker-compose.vulkan.yml", "server-vulkan"),
    ("podman-compose.vulkan.yml", "server-vulkan"),
])
def test_every_gpu_overlay_swaps_in_the_matching_llama_cpp_image(overlay, variant):
    svc = _service(overlay)
    m = DIGEST.match(svc["image"])
    assert m and m.group(1) == variant, svc["image"]
    devices = " ".join(svc.get("devices") or []) + json.dumps(svc.get("deploy") or {})
    assert ("nvidia" in devices) if variant == "server-cuda" else ("/dev/dri" in devices)
    if variant == "server-rocm":
        assert "/dev/kfd" in devices
    if variant == "server-vulkan":
        assert "/dev/kfd" not in devices, "Vulkan is the overlay for a host WITHOUT ROCm"


def test_no_compose_file_still_runs_ollama_and_every_pin_has_a_disk_size():
    pins = set()
    for path in sorted(INFRA.glob("*compose*.yml")):
        text = path.read_text(encoding="utf-8")
        assert "ollama/ollama" not in text, path.name
        svc = ((yaml.safe_load(text) or {}).get("services") or {}).get("local_models") or {}
        if "image" in svc:
            pins.add(svc["image"].split("@", 1)[0])
    assert pins == set(prepull.NOMINAL_IMAGE_BYTES), pins


def test_the_liveness_path_is_one_value_in_python_and_rust():
    rust = (REPO_ROOT / "launcher/src-tauri/vct-launcher-core/src/services/service_status.rs").read_text()
    m = re.search(r'CoreService::LocalModels => "([^"]+)"', rust)
    assert m is not None
    assert sd._HEALTH_PATHS["local_models"] == sa.HEALTH_PATHS["local_models"] == m.group(1) == op.MODELS_LIST_PATH


# ── AMD: ROCm with the compute node, Vulkan without it ──────────────────────


def test_amd_backend_follows_the_host_device_nodes(tmp_path):
    assert cp.amd_gpu_backend(tmp_path) is None
    (tmp_path / "dri").mkdir()
    assert cp.amd_gpu_backend(tmp_path) == cp.AMD_BACKEND_VULKAN
    (tmp_path / "kfd").write_text("")
    assert cp.amd_gpu_backend(tmp_path) == cp.AMD_BACKEND_ROCM


def test_an_amd_host_without_rocm_gets_the_vulkan_overlay_first():
    prov = cp.provider_from_form("standalone", runtime="podman")
    assert cp.overlay_for_provider(prov, "amd", INFRA, amd_backend="vulkan") == "podman-compose.vulkan.yml"
    assert cp.overlay_for_provider(prov, "amd", INFRA, amd_backend="rocm") == "podman-compose.rocm.yml"
    assert cp.overlay_candidates(prov, "nvidia") == ("podman-compose.gpu.yml",)


def test_an_amd_host_without_any_gpu_node_gets_no_overlay(tmp_path, capsys, monkeypatch):
    """Review round 2 (L1-L1): ``None`` is CPU — never the ROCm overlay whose
    ``/dev/kfd`` device would stop the container from starting."""
    from vco_lib import install_services_up as isu

    prov = cp.provider_from_form("standalone", runtime="podman")
    nodes = tmp_path / "dev"
    nodes.mkdir()
    real = cp.amd_gpu_backend
    monkeypatch.setattr(cp, "amd_gpu_backend", lambda dev_dir=None: real(nodes))
    assert cp.overlay_candidates(prov, "amd") == ()
    assert cp.overlay_for_provider(prov, "amd") is None
    assert cp.overlay_for_provider(prov, "amd", INFRA) is None
    plan = SimpleNamespace(has_gpu=True, gpu_vendor="amd", infra_dir=INFRA, runtime="podman")
    assert isu._gpu_overlay_args(plan, SimpleNamespace(), prov) == []  # type: ignore[arg-type]
    assert "neither /dev/kfd" in capsys.readouterr().out


# ── pre-pull: the overlay's image, and a disk estimate for a new repository ─


def test_the_pin_read_for_a_gpu_chain_is_the_overlays_image():
    base = sa.pinned_image("local_models", REPO_ROOT) or ""
    cuda = sa.pinned_image("local_models", REPO_ROOT, gpu_overlay="docker-compose.gpu.yml") or ""
    vulkan = prepull.pinned_for_overlay("podman-compose.vulkan.yml")("local_models", REPO_ROOT) or ""
    assert base.split("@")[0].endswith(":server")
    assert cuda.split("@")[0].endswith(":server-cuda")
    assert vulkan.split("@")[0].endswith(":server-vulkan")


def test_a_first_pull_of_the_new_repository_is_sized_from_the_recorded_size(tmp_path):
    cuda = _service("docker-compose.gpu.yml")["image"]

    def run(argv, **_kw):
        if argv[1:3] == ["image", "ls"]:
            return SimpleNamespace(returncode=0, stdout="docker.io/ollama/ollama:0.40.5 abc\n", stderr="")
        if argv[1] == "info":
            return SimpleNamespace(returncode=0, stdout=str(tmp_path), stderr="")
        return SimpleNamespace(returncode=0, stdout="10700000000", stderr="")

    short = prepull.pull_space_shortfall("local_models", "podman", cuda, run=run,
                                         free=lambda _p: 3 * 1024 ** 3)
    assert short is not None and short.need_bytes > prepull.NOMINAL_IMAGE_BYTES[cuda.split("@")[0]]
    assert prepull.pull_space_shortfall("local_models", "podman", cuda, run=run,
                                        free=lambda _p: 50 * 1024 ** 3) is None


# ── presence: the router lists a model it cannot read without a window ─────


def test_presence_counts_only_models_whose_file_the_router_could_read():
    models = (FakeModel("qwen3-embedding-0.6b", 1024, 10240),
              FakeModel("qwen3.5-9b", 0, 8192, status="unloaded", readable=False))
    with fake_llama_server(models) as fake:
        op.wait_ready(fake.url, timeout_s=5)
        present, missing = op.verify_present(fake.url, [QWEN, "qwen3.5:9b"])
        assert (present, missing) == ([QWEN], ["qwen3.5:9b"])
        assert fake.ollama_wire_calls() == []
        lines: list[str] = []
        res = op.ensure(fake.url, [QWEN, "qwen3.5:9b"], out=lines.append)
        assert res.present == [QWEN]
        assert "/models/Qwen3.5-9B-Q4_K_M.gguf" in res.failed["qwen3.5:9b"]
        with pytest.raises(op.OllamaPullError):
            op.ensure(fake.url, ["qwen3.5:9b"], load_bearing=["qwen3.5:9b"], out=lines.append)


def test_a_provisioning_step_is_called_for_a_missing_model_only():
    calls: list[str] = []
    models = (FakeModel("qwen3-embedding-0.6b", 1024, 10240),
              FakeModel("jina-embeddings-v2-base-code", 768, 2048, readable=False))
    with fake_llama_server(models) as fake:
        def provision(model):
            calls.append(model)
            fake.models["jina-embeddings-v2-base-code"].readable = True

        res = op.ensure(fake.url, [QWEN, JINA], out=lambda _l: None, provision=provision)
    assert calls == [JINA] and res.pulled == [JINA] and not res.failed


def test_an_ollama_listing_is_a_listing_but_its_tags_are_not_present():
    body = {"object": "list", "data": [{"id": "qwen3-embedding:0.6b", "owned_by": "library"}]}
    # Review round 2 (L1-M2): the embed path sends the served name, which an
    # Ollama does not serve — its tag never counts as present.
    assert health.readable_models(body) == frozenset()
    assert health.readable_models({"models": []}) is None


def test_the_recreate_inventory_is_the_readable_model_set():
    body = {"data": [
        {"id": "qwen3-embedding-0.6b", "owned_by": "llamacpp", "context_length": 32768},
        {"id": "qwen3.5-9b", "owned_by": "llamacpp"},
    ]}
    seen = []

    def fetch(url, _timeout):
        seen.append(url)
        return body

    assert sl._ollama_models(11435, fetch) == frozenset({QWEN})
    assert seen == ["http://localhost:11435/v1/models"]


def test_detection_recognises_vcos_llama_server_and_maps_served_names():
    body = json.dumps({"data": [
        {"id": "qwen3-embedding-0.6b", "owned_by": "llamacpp", "context_length": 32768}]})

    def fetch(url, _timeout):
        assert url.endswith("/v1/models")
        return sd.HttpResponse(200, body)

    probe = sd.probe_endpoint("local_models", "http://localhost:11435", fetch=fetch)
    assert probe.is_service and probe.vco_markers == (QWEN,)
    assert "llama-server" in probe.detail
    # Review round 2 (L1-L2): a user's own llama.cpp container or server is
    # not VCO's local model server — only VCO's names/labels or its preset.
    llama_container = SimpleNamespace(labels={}, image="ghcr.io/ggml-org/llama.cpp:server-cuda",
                                      name="something_else")
    assert sd.service_of_container(llama_container) is None  # type: ignore[arg-type]
    vco_named = SimpleNamespace(labels={}, image="ghcr.io/ggml-org/llama.cpp:server-cuda",
                                name="vco_ollama")
    assert sd.service_of_container(vco_named) == "local_models"  # type: ignore[arg-type]
    own_body = json.dumps({"data": [{"id": "my-llama-3", "owned_by": "llamacpp",
                                     "context_length": 8192}]})
    other = sd.probe_endpoint("local_models", "http://localhost:8080",
                              fetch=lambda _u, _t: sd.HttpResponse(200, own_body))
    assert not other.is_service and "without VCO's model preset" in other.detail


# ── functional health on llama-server evidence (review M2) ─────────────────


@pytest.mark.parametrize(("status", "body", "expected"), [
    (200, {"data": [{"embedding": [0.1, 0.2], "index": 0}]}, health.READY),
    (200, {"data": [{"embedding": [0.0, 0.0], "index": 0}]}, health.LOAD_CRASHED),
    (200, '{"data": [{"embedding": [NaN], "index": 0}]}', health.LOAD_CRASHED),
    (200, {"data": []}, health.UNKNOWN),
    (503, {"error": {"code": 503, "message": "Loading model", "type": "unavailable_error"}}, health.BUSY),
    (500, {"error": {"code": 500, "message": "model name=qwen3-embedding-0.6b failed to load",
                     "type": "server_error"}}, health.MODEL_UNLOADABLE),
    (500, {"error": {"code": 500, "message": "child process has terminated (signal: 11)",
                     "type": "server_error"}}, health.LOAD_CRASHED),
    (500, {"error": {"code": 500, "message": "Failed to initialize NVML: Driver/library version mismatch",
                     "type": "server_error"}}, health.DRIVER_MISMATCH),
    (500, {"error": {"code": 500, "message": "something else", "type": "server_error"}}, health.UNKNOWN),
    (400, {"error": {"code": 400, "message": "model 'nope' not found",
                     "type": "invalid_request_error"}}, health.MODEL_MISSING),
    (400, {"error": {"code": 400, "message": "request (12002 tokens) exceeds the available context "
                     "size (10240 tokens)", "type": "exceed_context_size_error"}}, health.MISCONFIGURED),
    (404, {"error": {"code": 404, "message": "File Not Found", "type": "not_found_error"}}, health.UNKNOWN),
])
def test_llama_server_answers_are_classified(status, body, expected):
    text = body if isinstance(body, str) else json.dumps(body)
    assert health.classify_embed_answer(status, text, model=QWEN)[0] == expected


def test_a_raised_backend_error_is_classified_on_structure():
    from vco_lib.local_model_server import llamacpp
    from vco_lib.local_model_server.provider import (
        InvalidEmbeddingError,
        LocalModelUnreachable,
    )

    crash = llamacpp.http_error(500, '{"error":{"message":"model name=x failed to load",'
                                     '"type":"server_error"}}', model=QWEN)
    overflow = llamacpp.http_error(400, '{"error":{"message":"too long",'
                                        '"type":"exceed_context_size_error"}}', model=QWEN)
    assert op.classify_ollama_exception(crash)[0] == health.MODEL_UNLOADABLE
    died = llamacpp.http_error(500, '{"error":{"message":"process has terminated",'
                                    '"type":"server_error"}}', model=QWEN)
    assert op.classify_ollama_exception(died)[0] == health.LOAD_CRASHED
    assert op.classify_ollama_exception(overflow)[0] == health.MISCONFIGURED
    assert op.classify_ollama_exception(InvalidEmbeddingError("zero"))[0] == health.LOAD_CRASHED
    assert op.classify_ollama_exception(LocalModelUnreachable("refused"))[0] == health.UNAVAILABLE


def test_the_probe_is_one_v1_embedding_with_the_embed_paths_own_body():
    with fake_llama_server() as fake:
        state, _ = op.ollama_embed_verdict(fake.url, QWEN, timeout_s=30, driver_probe=lambda: False)
        assert state == health.READY
        assert fake.paths("POST") == ["/v1/embeddings"]
        assert fake.bodies("/v1/embeddings") == [{"model": "qwen3-embedding-0.6b", "input": "health"}]
        assert fake.ollama_wire_calls() == []


def test_the_activity_snapshot_never_asks_an_unloaded_model_for_its_slots():
    models = (FakeModel("qwen3-embedding-0.6b", 1024, 10240),
              FakeModel("jina-embeddings-v2-base-code", 768, 2048, status="unloaded"),
              FakeModel("snowflake-arctic-embed2", 1024, 4096, status="sleeping"))
    with fake_llama_server(models) as fake:
        before = op.server_activity(fake.url)
        assert before == {"qwen3-embedding-0.6b": ("loaded", ((0, 0, False),)),
                          "jina-embeddings-v2-base-code": ("unloaded", None),
                          "snowflake-arctic-embed2": ("sleeping", None)}
        assert [p for p in fake.paths("GET") if p.startswith("/slots")] == [
            "/slots?model=qwen3-embedding-0.6b"]
        op.ollama_embed_verdict(fake.url, QWEN, driver_probe=lambda: False)
        assert op.server_activity(fake.url) != before, "a served task is progress"


class _Http:
    """Embed answers from a script; GET from a fake server's listing."""

    def __init__(self, answers, get=None):
        self.answers = list(answers)
        self.get = get

    def post_json(self, url, payload, timeout):
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(status_code=answer[0], text=json.dumps(answer[1]))

    def get_json(self, url, timeout):
        if self.get is None:
            raise urllib.error.URLError("no listing")
        return self.get(url)


BUSY_503 = (503, {"error": {"code": 503, "message": "Loading model", "type": "unavailable_error"}})


def _old():
    return op.ContainerRun(exists=True, running=True, started_at=0.0)


def test_a_503_is_busy_on_a_young_container_and_a_strike_on_an_old_one():
    young = op.ollama_embed_verdict(
        "http://x", QWEN, http=_Http([BUSY_503]), driver_probe=lambda: False,
        container=lambda: op.ContainerRun(exists=True, running=True, started_at=900.0),
        now=lambda: 1_000.0, activity=lambda: None)
    assert young[0] == health.BUSY
    old = op.ollama_embed_verdict(
        "http://x", QWEN, http=_Http([BUSY_503]), driver_probe=lambda: False,
        container=_old, now=lambda: 100_000.0, activity=lambda: {"q": ("loading", None)})
    assert old[0] == health.STALLED, "a 503 alone on an old container is a strike, never a restart"


def test_progress_while_waiting_is_busy_never_a_strike():
    readings = iter([{"q": ("loaded", ((0, 4, True),))}, {"q": ("loaded", ((0, 9, True),))}])
    state, why = op.ollama_embed_verdict(
        "http://x", QWEN, http=_Http([TimeoutError("queue")]), driver_probe=lambda: False,
        container=_old, now=lambda: 100_000.0, activity=lambda: next(readings))
    assert state == health.BUSY and "serving a queue" in why


def test_the_unload_asks_the_router_to_unload_loaded_and_loading_models_only():
    models = (FakeModel("qwen3-embedding-0.6b", 1024, 10240),
              FakeModel("jina-embeddings-v2-base-code", 768, 2048, status="loading"),
              FakeModel("snowflake-arctic-embed2", 1024, 4096, status="unloaded"))
    with fake_llama_server(models) as fake:
        assert op.unload_server_models(fake.url) == ["jina-embeddings-v2-base-code",
                                                     "qwen3-embedding-0.6b"]
        assert fake.bodies("/models/unload") == [{"model": "jina-embeddings-v2-base-code"},
                                                 {"model": "qwen3-embedding-0.6b"}]
    assert op.unload_server_models("http://127.0.0.1:9") == []


# ── v0.2.111 (the keep-loaded lane): loading on demand, tolerated end to end ──
#
# Measured live on build b13119 (the pin until 2026-12-15; b13043 answers the
# same), CUDA image, 2026-12-13: a request
# for an UNLOADED model loads it on demand (0.6-1.1 s for the KG embedder on the
# dev machine) and answers 200; the router answers /health 200 while a child
# loads, and a second request for the loading model WAITS and answers 200 (no
# 503). The hub's own half is pinned in Rust (a `loading` model is busy and is
# never unloaded nor woken). These two are verification pins of behaviour no
# code of the lane changed: green before and after.


def test_an_old_containers_first_request_pays_the_load_and_is_ready(tmp_path):
    """A cold model is not a strike. The probe's own request loads the model,
    the answer is a real embedding, the reading shows it loaded, and the heal
    decision reaches no container verb."""
    models = (FakeModel("qwen3-embedding-0.6b", 1024, 10240, status="unloaded"),)
    with fake_llama_server(models) as fake:
        assert op.server_activity(fake.url) == {"qwen3-embedding-0.6b": ("unloaded", None)}
        assert not [p for p in fake.paths("GET") if p.startswith("/slots")], \
            "an unloaded model is never asked for its slots (that would load it)"
        state, why = op.ollama_embed_verdict(
            fake.url, QWEN, timeout_s=30, container=_old, now=lambda: 100_000.0,
            driver_probe=lambda: False)
        assert state == health.READY, why
        assert op.server_activity(fake.url) == {"qwen3-embedding-0.6b": ("loaded", ((0, 1, False),))}
        # The request itself loaded it: no load route, no unload, no Ollama wire.
        assert fake.paths("POST") == ["/v1/embeddings"]
        assert fake.ollama_wire_calls() == []
    assert _heal(state, why, tmp_path)[0] == health.READY


def test_a_load_the_probe_started_is_progress_never_a_strike():
    """An old container, a probe that outlasts its timeout because the model is
    still loading, and the reading showing the model went from `unloaded` to
    `loading` meanwhile: that is progress — BUSY, not a STALLED strike."""
    readings = iter([{"qwen3-embedding-0.6b": ("unloaded", None)},
                     {"qwen3-embedding-0.6b": ("loading", None)}])
    state, why = op.ollama_embed_verdict(
        "http://x", QWEN, http=_Http([TimeoutError("cold load")]), driver_probe=lambda: False,
        container=_old, now=lambda: 100_000.0, activity=lambda: next(readings))
    assert state == health.BUSY, why


def test_the_misconfigured_remedy_names_the_preset_not_a_pull():
    from vco_lib import embed_outage as eo

    text = eo.ollama_remedy(QWEN, state=health.MISCONFIGURED)
    assert "local-models.ini" in text and "pull" not in text.lower()
    missing = eo.ollama_remedy(QWEN, state=health.MODEL_MISSING)
    assert "embedding_pull_plan ensure" in missing and "Ollama" not in missing


# ── review round 2 (L1-H1): a model the server cannot load is never a restart ─

ARCTIC = "snowflake-arctic-embed2:latest"
# No shipped row is unloadable any more (arctic's replacement file loads), so
# the "the table marks it unloadable" behaviour is exercised on a SYNTHETIC row.
UNLOADABLE = "test/unloadable-embed:latest"
LOAD_FAILED = {"error": {"code": 500, "message": "model name=qwen3-embedding-0.6b failed to load",
                         "type": "server_error"}}


def _heal(verdict, why, tmp_path):
    """The heal decision with every destructive verb wired to fail the test."""
    def boom(*_a, **_k):
        pytest.fail("the heal reached a container verb")

    return op.heal_owned_local_models(
        verdict, why, tmp_path, "podman", None, vct_root=tmp_path, auto_restart=True,
        paused=False, now=lambda: 1_000_000.0, run=boom, find=boom, identity=boom,
        unload=boom, reprobe=boom)


def test_an_unloadable_model_is_its_own_verdict_and_never_restarts(tmp_path):
    models = (FakeModel("qwen3-embedding-0.6b", 1024, 10240, loads=False),
              FakeModel("jina-embeddings-v2-base-code", 768, 2048))
    with fake_llama_server(models) as fake:
        state, why = op.ollama_embed_verdict(fake.url, QWEN, timeout_s=30,
                                             driver_probe=lambda: False)
        assert state == health.MODEL_UNLOADABLE, why
        # The router does not say why the child died: the text names both
        # causes (round 3 A1-L1) and the router's own failed-start record.
        assert "usually its file" in why and "GPU memory was briefly exhausted" in why, why
        assert "exit code 1" in why
        # Other models keep serving.
        assert op.ollama_embed_verdict(fake.url, JINA, timeout_s=30,
                                       driver_probe=lambda: False)[0] == health.READY
    action, _detail = _heal(state, why, tmp_path)
    assert action == "not_restartable"


def test_a_load_failure_for_a_missing_file_is_model_missing_naming_the_path(tmp_path):
    models = (FakeModel("qwen3-embedding-0.6b", 1024, 10240, readable=False),)
    with fake_llama_server(models) as fake:
        state, why = op.ollama_embed_verdict(fake.url, QWEN, timeout_s=30,
                                             driver_probe=lambda: False)
    assert state == health.MODEL_MISSING
    assert "/models/qwen3-embedding-0.6b.gguf" in why
    assert _heal(state, why, tmp_path)[0] == "not_restartable"


@pytest.fixture
def unloadable_row(monkeypatch):
    """Add ONE synthetic unloadable row to the table for the test's duration."""
    real = registry.load_registry
    base = next(spec for spec in real() if spec.id == ARCTIC)
    row = dataclasses.replace(base, id=UNLOADABLE, aliases=(), served_as="test-unloadable-embed",
                              file="test-unloadable-embed.gguf",
                              sources=(registry.Candidate("hf:test/unloadable/test-unloadable-embed.gguf",
                                                          "f" * 64, 1),),
                              loads_on_pinned_build=False)
    monkeypatch.setattr(registry, "load_registry", lambda: (*real(), row))
    return row


def test_a_model_the_table_marks_unloadable_is_decided_without_a_probe(tmp_path, unloadable_row):
    spec = registry.lookup(UNLOADABLE)
    assert spec is not None and spec.loads_on_pinned_build is False
    with fake_llama_server() as fake:
        state, why = op.ollama_embed_verdict(fake.url, UNLOADABLE, timeout_s=30,
                                             driver_probe=lambda: False)
        assert fake.paths("POST") == [], "no child is started for a known-unloadable model"
        # Listed with a readable header, still never present.
        assert UNLOADABLE not in op.list_present(fake.url)
        res = op.ensure(fake.url, [UNLOADABLE], out=lambda _l: None)
    assert state == health.MODEL_UNLOADABLE and "records it as not loading" in why
    assert "records it as not loading" in res.failed[UNLOADABLE]
    assert _heal(state, why, tmp_path)[0] == "not_restartable"


def test_a_query_path_load_failure_requests_no_heal(tmp_path):
    from vco_lib.local_model_server import llamacpp

    failed = llamacpp.http_error(500, json.dumps(LOAD_FAILED), model=QWEN)
    assert op.classify_ollama_exception(failed)[0] == health.MODEL_UNLOADABLE
    assert op.request_ollama_heal(failed, vct_root=tmp_path, model=QWEN) is False
    assert not op.ollama_heal_marker_path(tmp_path).exists()


def test_the_unloadable_remedy_offers_no_restart_for_a_model_the_table_marks(unloadable_row):
    from vco_lib import embed_outage as eo

    text = eo.ollama_remedy(UNLOADABLE, state=health.MODEL_UNLOADABLE)
    assert "restart cannot fix it" in text and "restart vco_local_models" not in text
    assert "choose another embedding model" in text.lower()
    assert "GPU memory" not in text
    why = health.unloadable_text(UNLOADABLE)
    assert "restart cannot fix it" in why and "GPU memory" not in why


# ── review round 3 (A1-L1): a load failure the table does not explain ─────


def test_an_unexplained_load_failure_names_both_causes_and_one_manual_restart(
        tmp_path, unloadable_row):
    """The router's 500 "failed to load" does not say why the child died:
    usually the file (a restart re-reads it unchanged), but a child that ran
    out of GPU memory fails the same way and one restart can clear that. The
    words say so; VCO itself still never restarts over it."""
    from vco_lib import embed_outage as eo

    state, why = health.classify_embed_answer(500, json.dumps(LOAD_FAILED), model=QWEN)
    assert state == health.MODEL_UNLOADABLE
    assert "restart cannot fix it" not in why
    assert "usually its file" in why and "GPU memory was briefly exhausted" in why
    assert "one restart of the server can clear it" in why

    text = eo.ollama_remedy(QWEN, state=health.MODEL_UNLOADABLE)
    assert text.count("restart vco_local_models") == 1, text
    assert "if this model loaded before" in text
    assert "embedding_pull_plan ensure" in text
    assert "never restarts the server over it itself" in text
    # The verdict is unchanged: never an automatic restart.
    assert _heal(state, why, tmp_path)[0] == "not_restartable"
    assert not health.table_marks_unloadable(QWEN)
    assert not health.table_marks_unloadable(ARCTIC)
    assert health.table_marks_unloadable(UNLOADABLE)



def test_the_registry_column_must_be_a_boolean():
    row = {"id": "m", "role": "embed", "served_as": "m", "file": "m.gguf",
           "sources": [{"location": "hf:x/y/m.gguf", "sha256": "a" * 64, "size_bytes": 1}],
           "context": 8, "ubatch": 8, "batch": 8,
           "pooling": "mean", "dim": 4, "slot": "s", "embd_normalize": 2, "tier": "t",
           "loads_on_pinned_build": "no"}
    with pytest.raises(RuntimeError, match="loads_on_pinned_build"):
        registry.parse_registry({"schema": 1, "model": [row]})


# ── review round 2 (L1-M1): no reader asks VCO's server an Ollama route ─────


def test_the_watchdog_probes_the_one_listing_in_both_siblings():
    hooks = REPO_ROOT / "templates" / "hooks"
    sh = (hooks / "verify-container-ports.sh").read_text(encoding="utf-8")
    ps1 = (hooks / "verify-container-ports.ps1").read_text(encoding="utf-8")
    want = sa.HEALTH_PATHS["local_models"]
    assert want == op.MODELS_LIST_PATH == sl._MODELS_LIST_PATH  # one constant (L1-L3)
    for name in ("vco_local_models", "vco_ollama", "ollama", "ollama_claude"):
        # v0.2.111 NETX: "httpkey" — the listing is probed WITH the server's key.
        assert f'"{name}|$LOCAL_MODELS_PROBE_PORT|httpkey|{want}"' in sh
        assert re.search(rf'Name = "{name}";\s+Port = \$ol; Kind = "httpkey"; Endpoint = "{want}"', ps1)
    assert "|/api/" not in sh and "Endpoint = \"/api/" not in ps1


# ── review round 2 (L1-M2): an adopted Ollama is never "present" ────────────

OLLAMA_LISTING = {"object": "list", "data": [
    {"id": "qwen3-embedding:0.6b", "object": "model", "owned_by": "library"},
    {"id": "qwen3.5:9b", "object": "model", "owned_by": "library"}]}
OLLAMA_404 = (404, {"error": {"message": "model 'qwen3-embedding-0.6b' not found",
                              "type": "not_found_error", "param": None, "code": None}})


def _ollama_get(url):
    """GET answers of Ollama 0.40.5 (measured 2026-12-11, throwaway container)."""
    if url.endswith("/v1/models"):
        return OLLAMA_LISTING
    if url.endswith("/api/version"):
        return {"version": "0.40.5"}
    raise urllib.error.URLError("404 page not found")


def test_an_adopted_ollama_listing_counts_only_under_the_name_vco_sends():
    assert health.readable_models(OLLAMA_LISTING) == frozenset()
    assert health.listing_runtime(OLLAMA_LISTING) == health.RUNTIME_FOREIGN
    served = {"data": [{"id": "qwen3-embedding-0.6b", "owned_by": "someone"}]}
    assert health.readable_models(served) == frozenset({QWEN})
    assert health.listed_models(OLLAMA_LISTING) == frozenset({QWEN, "qwen3.5:9b"})


def test_ensure_against_an_adopted_ollama_defers_naming_it():
    http = _Http([], get=_ollama_get)
    lines: list[str] = []
    with pytest.raises(op.OllamaPullError) as err:
        op.ensure("http://x", [QWEN], load_bearing=[QWEN], http=http, out=lines.append,
                  provision=lambda _m: pytest.fail("provisioned into a foreign server"))
    assert "Ollama 0.40.5" in err.value.failed[QWEN]
    assert any("NOT SERVED" in line for line in lines)


def test_the_probe_reports_an_adopted_ollama_as_foreign_and_never_restarts(tmp_path):
    state, why = op.ollama_embed_verdict(
        "http://x", QWEN, http=_Http([OLLAMA_404], get=_ollama_get),
        driver_probe=lambda: pytest.fail("a foreign server is not a driver question"),
        activity=lambda: None)
    assert state == health.FOREIGN_SERVER and "Ollama 0.40.5" in why
    assert _heal(state, why, tmp_path)[0] == "not_restartable"
    from vco_lib import embed_outage as eo

    assert "use-vco-copy --service local_models" in eo.ollama_remedy(QWEN, state=state)
