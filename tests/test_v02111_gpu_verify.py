# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 PN-4 — does the local model server really use its GPU?

L1 (the backend lists a device of the row's kind) and L2 (a loaded model
offloaded layers) of :mod:`vco_lib.gpu_verify`, the session-start check and
the doctor probe. The ``llama-server`` output is REAL: captured from the
pinned b13043 CUDA image on a Linux + NVIDIA host
(``tests/fixtures/v02111_gpu_verify/README.md`` names each command). Every
process and network dependency is injected — nothing here runs a container.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from vco_lib import doctor_infra
from vco_lib import gpu_verify as gv

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "v02111_gpu_verify"
CUDA_DEVICES = (FIXTURES / "list_devices_cuda.txt").read_text(encoding="utf-8")
NO_DEVICES = (FIXTURES / "list_devices_none.txt").read_text(encoding="utf-8")
MODELS_V4 = (FIXTURES / "models_verbosity4.json").read_text(encoding="utf-8")
LOG_V4 = (FIXTURES / "router_log_verbosity4.txt").read_text(encoding="utf-8")
MODELS_DEFAULT = (FIXTURES / "models_default.json").read_text(encoding="utf-8")
LOG_DEFAULT = (FIXTURES / "router_log_default.txt").read_text(encoding="utf-8")
#: The child port of the verbosity-4 capture (its /models args, its log tag).
PORT_V4 = "37039"
LLVMPIPE = "  Vulkan0: llvmpipe (LLVM 15.0.6, 256 bits) (1024 MiB, 512 MiB free)"


def _cp(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, out, err)


def _models(*args, port=PORT_V4, model_id="chat"):
    argv = ["/app/llama-server", "--port", port, *args]
    return {"data": [{"id": model_id, "status": {"value": "loaded", "args": argv}}]}


def _with_args(models_json: str, args: list) -> dict:
    payload = json.loads(models_json)
    payload["data"][0]["status"]["args"] = args
    return payload


# ── L1: the --list-devices parser ───────────────────────────────────────────


def test_real_cuda_list_is_a_cuda_device():
    assert gv.parse_list_devices(CUDA_DEVICES) == ["CUDA0"]
    verdict = gv.parse_l1(CUDA_DEVICES, "cuda")
    assert verdict.kind == gv.GPU_OK
    assert verdict.evidence == "CUDA0"
    assert gv.l1_deferral_entry(verdict, gpu="cuda") is None


def test_real_none_list_emits_gpu_unavailable():
    assert gv.parse_list_devices(NO_DEVICES) == []
    verdict = gv.parse_l1(NO_DEVICES, "cuda")
    assert verdict.kind == gv.GPU_MISSING
    entry = gv.l1_deferral_entry(verdict, gpu="cuda", runtime="podman",
                                 container="vco_local_models")
    assert entry is not None
    assert entry.condition_id == "local_models_gpu_unavailable"
    assert "podman exec vco_local_models /app/llama-server --list-devices" in entry.command_to_apply


def test_wrong_prefix_only_never_satisfies_a_cuda_row():
    output = f"Available devices:\n{LLVMPIPE}\n"
    assert gv.parse_list_devices(output) == ["Vulkan0"]
    assert gv.parse_l1(output, "cuda").kind == gv.GPU_MISSING


def test_expected_prefix_among_several_devices_passes():
    output = "Available devices:\n" + LLVMPIPE + "\n" + CUDA_DEVICES.splitlines()[1] + "\n"
    verdict = gv.parse_l1(output, "cuda")
    assert verdict.kind == gv.GPU_OK
    assert verdict.evidence == "CUDA0"


@pytest.mark.parametrize("gpu,name", [
    ("cuda", "CUDA0"), ("hip", "ROCm0"), ("hip", "HIP0"), ("vulkan", "Vulkan1"),
    ("metal", "MTL0"), ("metal", "Metal"),
])
def test_each_gpu_kind_accepts_its_device_names(gpu, name):
    output = f"Available devices:\n  {name}: some GPU (8192 MiB, 4096 MiB free)\n"
    assert gv.parse_l1(output, gpu).kind == gv.GPU_OK


@pytest.mark.parametrize("output", [
    "", "this is not a device list", "Available devices:\n", "Available devices:\n  garbage\n",
    "Available devices:\n  (none)\n" + CUDA_DEVICES.splitlines()[1] + "\n",
])
def test_unreadable_output_is_unknown_and_writes_nothing(output):
    verdict = gv.parse_l1(output, "cuda")
    assert verdict.kind == gv.GPU_UNKNOWN
    assert gv.l1_deferral_entry(verdict, gpu="cuda") is None


def test_cpu_row_spawns_no_probe(tmp_path):
    def run(argv, **_kwargs):
        raise AssertionError(f"a CPU row spawned {argv}")

    assert gv.probe_l1("cpu", exe=tmp_path / "llama-server", run=run).kind == gv.GPU_SKIP
    assert gv.probe_l1("cpu", runtime="podman", run=run).kind == gv.GPU_SKIP


def test_native_and_container_probes_share_the_parser():
    calls = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        return _cp(argv, out=CUDA_DEVICES)

    assert gv.probe_l1("cuda", exe="/rt/llama-server", run=run).kind == gv.GPU_OK
    assert calls[-1] == ["/rt/llama-server", "--list-devices"]
    assert gv.probe_l1("cuda", runtime="podman", container="vco_local_models",
                       run=run, which=lambda name: name).kind == gv.GPU_OK
    assert calls[-1] == ["podman", "exec", "vco_local_models", "/app/llama-server", "--list-devices"]


def test_a_probe_that_fails_to_run_is_unknown():
    def failing(argv, **_kwargs):
        return _cp(argv, rc=125, err="Error: no container with name or ID vco_local_models")

    def raising(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    for run in (failing, raising):
        verdict = gv.probe_l1("cuda", runtime="podman", container="vco_local_models",
                              run=run, which=lambda name: name)
        assert verdict.kind == gv.GPU_UNKNOWN
        assert gv.l1_deferral_entry(verdict) is None


# ── L2: /models child args + the child's own log ────────────────────────────


def test_real_verbosity4_capture_passes():
    verdict = gv.check_l2(MODELS_V4, LOG_V4, "cuda")
    assert verdict.kind == gv.GPU_OK
    assert "offloaded 25/25 layers to GPU" in verdict.evidence


def test_real_default_verbosity_capture_cannot_confirm_and_writes_nothing():
    # b13043 prints no offload line at the default verbosity: UNKNOWN, never
    # a false "not offloading" row on a server that is on the GPU.
    verdict = gv.check_l2(MODELS_DEFAULT, LOG_DEFAULT, "cuda")
    assert verdict.kind == gv.GPU_UNKNOWN
    assert gv.l2_deferral_entry(verdict) is None


@pytest.mark.parametrize("args", [
    ["/app/llama-server", "--port", PORT_V4],
    ["/app/llama-server", "--port", PORT_V4, "-ngl", "0"],
    ["/app/llama-server", "--port", PORT_V4, "--n-gpu-layers", "0"],
    ["/app/llama-server", "--port", PORT_V4, "--n-gpu-layers=0"],
])
def test_missing_or_zero_layer_arg_emits_not_offloading(args):
    verdict = gv.check_l2(_with_args(MODELS_V4, args), LOG_V4, "cuda")
    assert verdict.kind == gv.GPU_NOT_OFFLOADING
    entry = gv.l2_deferral_entry(verdict, gpu="cuda", runtime="podman", container="vco_local_models")
    assert entry is not None
    assert entry.condition_id == "local_models_gpu_not_offloading"
    assert "podman logs vco_local_models" in entry.command_to_apply


def test_zero_layers_offloaded_in_the_childs_log_emits_not_offloading():
    log = LOG_V4.replace("offloaded 25/25 layers", "offloaded 0/25 layers")
    assert gv.check_l2(MODELS_V4, log, "cuda").kind == gv.GPU_NOT_OFFLOADING


def test_the_latest_load_of_the_child_decides():
    reload_cpu = f"[{PORT_V4}] 0.09.000.000 I load_tensors: offloaded 0/25 layers to GPU\n"
    assert gv.check_l2(MODELS_V4, LOG_V4 + reload_cpu, "cuda").kind == gv.GPU_NOT_OFFLOADING


def test_another_childs_offload_line_does_not_prove_this_child():
    other = LOG_V4.replace(f"[{PORT_V4}]", "[40001]")
    assert gv.check_l2(MODELS_V4, other, "cuda").kind == gv.GPU_UNKNOWN


def test_nothing_loaded_or_unreadable_models_is_unknown():
    unloaded = json.loads(MODELS_V4)
    unloaded["data"][0]["status"]["value"] = "unloaded"
    for models in (unloaded, "not json", {"object": "list"}):
        assert gv.check_l2(models, LOG_V4, "cuda").kind == gv.GPU_UNKNOWN


def test_probe_l2_reads_models_and_the_container_log():
    calls = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        return _cp(argv, err=LOG_V4)  # the server logs to stderr

    verdict = gv.probe_l2("cuda", runtime="podman", container="vco_local_models",
                          base_url="http://127.0.0.1:1", run=run, which=lambda n: n,
                          fetch=lambda url: MODELS_V4 if url == "http://127.0.0.1:1/models" else None)
    assert verdict.kind == gv.GPU_OK
    assert calls == [["podman", "logs", "vco_local_models"]]


# ── which GPU the row expects ───────────────────────────────────────────────


@pytest.mark.parametrize("image,kind", [
    ("ghcr.io/ggml-org/llama.cpp:server-cuda@sha256:6bbf", "cuda"),
    ("ghcr.io/ggml-org/llama.cpp:server-rocm@sha256:05ab", "hip"),
    ("ghcr.io/ggml-org/llama.cpp:server-vulkan@sha256:03f4", "vulkan"),
    ("ghcr.io/ggml-org/llama.cpp:server@sha256:fd34", "cpu"),
    ("docker.io/ollama/ollama:0.40.5", None),
])
def test_container_row_takes_its_gpu_from_the_running_image(image, kind):
    run = lambda argv, **_kw: _cp(argv, out=image + "\n")  # noqa: E731
    assert gv.container_gpu_kind("podman", "vco_local_models", run=run, which=lambda n: n) == kind


def test_a_container_row_ignores_a_stray_exe_key():
    calls = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        return _cp(argv, out=CUDA_DEVICES)

    gv.verify_gpu({"gpu": "cuda", "backend": "container", "exe": "/stale/llama-server",
                   "container_name": "vco_local_models"},
                  include_l0=False, include_l2=False, run=run, which=lambda n: n)
    assert calls == [["podman", "exec", "vco_local_models", "/app/llama-server", "--list-devices"]]


# ── session start ───────────────────────────────────────────────────────────


def _container_run(calls, *, devices=CUDA_DEVICES, image="ghcr.io/ggml-org/llama.cpp:server-cuda@sha256:x"):
    def run(argv, **_kwargs):
        calls.append(list(argv))
        if "inspect" in argv and "{{.Config.Image}}" in argv:
            return _cp(argv, out=image)
        if "inspect" in argv:
            return _cp(argv, out=json.dumps([{"PathOnHost": "/dev/nvidia0",
                                               "PathInContainer": "/dev/nvidia0"}]))
        if "exec" in argv:
            return _cp(argv, out=devices)
        raise AssertionError(f"unexpected probe: {argv}")

    return run


def test_session_cpu_row_spawns_nothing_and_caches_skip(tmp_path):
    calls = []
    cache = tmp_path / ".claude" / "state" / "local_models_gpu.json"
    verdict = gv.session({"gpu": "cpu"}, run=_container_run(calls), state_path=cache)
    assert verdict.kind == gv.GPU_SKIP
    assert calls == []
    assert json.loads(cache.read_text(encoding="utf-8"))["kind"] == gv.GPU_SKIP


def test_session_gpu_row_runs_l0_and_l1_never_l2(tmp_path):
    calls, cache = [], tmp_path / "cache.json"
    verdict = gv.session({"backend": "container", "container_name": "vco_local_models"},
                         runtime="podman", run=_container_run(calls), which=lambda n: n,
                         state_path=cache, platform_name="Linux")
    assert verdict.kind == gv.GPU_OK
    assert calls[0][-1] == "vco_local_models" and "{{.Config.Image}}" in calls[0]
    assert any("exec" in call for call in calls)
    assert not any("logs" in call for call in calls)
    payload = json.loads(cache.read_text(encoding="utf-8"))
    assert payload["kind"] == gv.GPU_OK and payload["gpu"] == "cuda" and payload["time"]
    assert "CUDA0" in payload["detail"]


def test_session_l1_none_emits_the_l1_id_and_caches_missing(tmp_path):
    calls, emitted, resolved = [], [], []
    verdict = gv.session({"gpu": "cuda", "backend": "container"}, runtime="podman",
                         run=_container_run(calls, devices=NO_DEVICES), which=lambda n: n,
                         state_path=tmp_path / "cache.json", platform_name="Linux",
                         emit=emitted.append, resolve=resolved.append)
    assert verdict.kind == gv.GPU_MISSING
    assert [entry.condition_id for entry in emitted] == ["local_models_gpu_unavailable"]
    assert resolved == ["compose_gpu_device_missing"]  # L0 was fine
    assert json.loads((tmp_path / "cache.json").read_text())["kind"] == gv.GPU_MISSING


def test_session_l1_ok_resolves_the_l1_id(tmp_path):
    resolved = []
    gv.session({"gpu": "cuda", "backend": "native", "exe": "/rt/llama-server"},
               run=lambda argv, **_kw: _cp(argv, out=CUDA_DEVICES),
               state_path=tmp_path / "c.json", platform_name="Windows", resolve=resolved.append)
    assert resolved == ["local_models_gpu_unavailable"]


def test_session_unknown_neither_emits_nor_replaces_the_cache(tmp_path):
    cache = tmp_path / "cache.json"
    cache.write_text("prior verdict", encoding="utf-8")
    emitted, resolved = [], []
    verdict = gv.session({"gpu": "cuda", "backend": "native", "exe": "/rt/llama-server"},
                         run=lambda argv, **_kw: _cp(argv, out="garbage"), state_path=cache,
                         platform_name="Darwin", emit=emitted.append, resolve=resolved.append)
    assert verdict.kind == gv.GPU_UNKNOWN
    assert emitted == [] and resolved == []
    assert cache.read_text(encoding="utf-8") == "prior verdict"


def test_session_cli_writes_the_install_roots_cache_and_ledger(tmp_path, monkeypatch):
    root = tmp_path / "install"
    (root / "state" / "install").mkdir(parents=True)
    record = root / ".claude" / "state" / "local_models_profile.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"backend": "native", "gpu": "cuda",
                                  "exe": str(tmp_path / "rt" / "llama-server")}), encoding="utf-8")
    calls = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        return _cp(argv, out=NO_DEVICES)

    monkeypatch.setattr(gv._tsd, "run", run)
    assert gv.main(["--session", "--install-root", str(root), "--runtime", "podman", "--json"]) == 0
    assert calls == [[str(tmp_path / "rt" / "llama-server"), "--list-devices"]]
    cache = json.loads((root / ".claude" / "state" / "local_models_gpu.json").read_text())
    assert cache["kind"] == gv.GPU_MISSING
    ledger = (root / ".claude" / "context" / "UPDATE_DEFERRED.md").read_text(encoding="utf-8")
    assert "local_models_gpu_unavailable" in ledger


def test_session_cli_writes_no_ledger_outside_an_installed_clone(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    record = root / ".claude" / "state" / "local_models_profile.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"backend": "native", "gpu": "cuda", "exe": "/rt/llama-server"}))
    monkeypatch.setattr(gv._tsd, "run", lambda argv, **_kw: _cp(argv, out=NO_DEVICES))
    assert gv.main(["--session", "--install-root", str(root), "--runtime", "podman"]) == 0
    assert not (root / ".claude" / "context" / "UPDATE_DEFERRED.md").exists()
    assert (root / ".claude" / "state" / "local_models_gpu.json").exists()


# ── vco doctor ──────────────────────────────────────────────────────────────


def _doctor_run(calls, *, log=LOG_V4, devices=CUDA_DEVICES):
    base = _container_run(calls, devices=devices)

    def run(argv, **kwargs):
        if "logs" in argv:
            calls.append(list(argv))
            return _cp(argv, err=log)
        return base(argv, **kwargs)

    return run


def _install_root(tmp_path: Path) -> Path:
    (tmp_path / "vco_lib").mkdir(exist_ok=True)
    (tmp_path / "vco_lib" / "__init__.py").write_text("")
    return tmp_path


def _doctor_findings(tmp_path, row, *, devices=CUDA_DEVICES, models: Any = MODELS_V4, calls=None):
    from vco_lib import doctor

    calls = [] if calls is None else calls
    res = doctor.DoctorResolvers(local_models_gpu=lambda: doctor_infra.default_local_models_gpu(
        row=row, runtime="podman", run=_doctor_run(calls, devices=devices), which=lambda n: n,
        fetch=lambda _url: models, platform_name="Linux"))
    return doctor_infra.probe_local_models_gpu(_install_root(tmp_path), res, {})


def _report(tmp_path, findings):
    from vco_lib import doctor

    return doctor.DoctorReport(folder=tmp_path, scope=doctor.SCOPE_FULL, findings=findings)


def test_doctor_runs_l0_l1_and_l2_on_demand(tmp_path):
    calls = []
    findings = _doctor_findings(tmp_path, {"backend": "container", "container_name": "vco_local_models"},
                                calls=calls)
    assert [(f.probe, f.status) for f in findings] == [
        ("local_models_gpu_l0", "ok"), ("local_models_gpu_l1", "ok"), ("local_models_gpu_l2", "ok"),
    ]
    assert [f.condition_id for f in findings] == [
        "compose_gpu_device_missing", "local_models_gpu_unavailable", "local_models_gpu_not_offloading",
    ]
    assert ["podman", "logs", "vco_local_models"] in calls


def test_doctor_emits_only_the_l2_row_it_owns(tmp_path):
    from vco_lib import doctor

    findings = _doctor_findings(
        tmp_path, {"gpu": "cuda", "backend": "container", "container_name": "vco_local_models"},
        devices=NO_DEVICES, models=_with_args(MODELS_V4, ["/app/llama-server", "--port", PORT_V4]))
    assert [f.status for f in findings] == ["ok", "problem", "problem"]
    assert "podman exec vco_local_models" in findings[1].command
    entries = doctor.deferral_entries_for(_report(tmp_path, findings))
    # L1's row belongs to the session check / install: reported, not re-emitted.
    assert [e.condition_id for e in entries] == ["local_models_gpu_not_offloading"]
    assert "podman logs vco_local_models" in entries[0].command_to_apply


def test_doctor_resolves_the_l2_row_when_l2_is_ok(tmp_path):
    from vco_lib import doctor

    findings = _doctor_findings(tmp_path, {"gpu": "cuda", "backend": "container"})
    assert doctor.healthy_condition_ids(_report(tmp_path, findings)) == [
        "local_models_gpu_not_offloading"]


def test_doctor_probe_is_install_root_only(tmp_path):
    from vco_lib import doctor

    res = doctor.DoctorResolvers(local_models_gpu=lambda: pytest.fail("probed a non-root folder"))
    assert doctor_infra.probe_local_models_gpu(tmp_path, res, {}) == []


def test_doctor_registers_the_probe_full_only():
    from vco_lib import doctor

    fn, scopes = doctor.PROBES["local_models_gpu"]
    assert fn is doctor.probe_local_models_gpu
    assert scopes == (doctor.SCOPE_FULL,)


def test_new_deferral_ids_are_registered_action_required():
    from vco_lib import deferral_registry as dr

    for cid in ("local_models_gpu_not_offloading", "local_models_native_unsupervised"):
        assert dr.matches_registered_pattern(cid)
        assert dr.disposition_for(cid) == "action_required"
