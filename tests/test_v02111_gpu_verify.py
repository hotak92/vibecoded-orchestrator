# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 PN-4 — does the local model server really use its GPU?

L1 (the backend lists a device of the row's kind) and L2 (the doctor's
test load offloads layers) of :mod:`vco_lib.gpu_verify`, the session-start
check and the doctor probe. The ``llama-server`` output is REAL: captured from the
pinned b13043 CUDA image on a Linux + NVIDIA host
(``tests/fixtures/v02111_gpu_verify/README.md`` names each command). Every
process and network dependency is injected — nothing here runs a container.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from vco_lib import doctor_infra
from vco_lib import gpu_verify as gv
from tests.common.child_env import child_env

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "v02111_gpu_verify"
CUDA_DEVICES = (FIXTURES / "list_devices_cuda.txt").read_text(encoding="utf-8")
NO_DEVICES = (FIXTURES / "list_devices_none.txt").read_text(encoding="utf-8")
TEST_LOAD_CUDA = (FIXTURES / "test_load_cuda.txt").read_text(encoding="utf-8")
TEST_LOAD_NGL0 = (FIXTURES / "test_load_ngl0.txt").read_text(encoding="utf-8")
TEST_LOAD_NO_DEVICE = (FIXTURES / "test_load_no_device.txt").read_text(encoding="utf-8")
LLVMPIPE = "  Vulkan0: llvmpipe (LLVM 15.0.6, 256 bits) (1024 MiB, 512 MiB free)"


def _names(output):
    devices = gv.parse_device_list(output)
    return None if devices is None else [d.name for d in devices]


def _cp(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, out, err)


def test_recorded_gpu_row_takes_backend_from_the_endpoint_row(tmp_path, monkeypatch):
    from vco_lib import embedding_pull_plan as epp
    from vco_lib import service_endpoints as se

    epp.record_runtime(tmp_path, {"backend": "native", "gpu": "cuda", "exe": "/rt/llama-server"})
    container = se.EndpointRow("local_models", "vco_managed", 11435, "install_probe")
    monkeypatch.setattr(se, "load_rows", lambda *_args: {"local_models": container})
    row = gv.recorded_gpu_row([tmp_path])
    assert row["backend"] == "container"
    assert "exe" not in row and "gpu" not in row

    native = se.EndpointRow("local_models", "vco_managed", 11435, "install_probe", backend="native")
    monkeypatch.setattr(se, "load_rows", lambda *_args: {"local_models": native})
    row = gv.recorded_gpu_row([tmp_path])
    assert (row["backend"], row["gpu"], row["exe"]) == ("native", "cuda", "/rt/llama-server")


# ── L1: the --list-devices parser ───────────────────────────────────────────


def test_real_cuda_list_is_a_cuda_device():
    assert _names(CUDA_DEVICES) == ["CUDA0"]
    verdict = gv.parse_l1(CUDA_DEVICES, "cuda")
    assert verdict.kind == gv.GPU_OK
    assert verdict.evidence == "CUDA0"
    assert gv.l1_deferral_entry(verdict, gpu="cuda") is None


def test_real_none_list_emits_gpu_unavailable():
    assert _names(NO_DEVICES) == []
    verdict = gv.parse_l1(NO_DEVICES, "cuda")
    assert verdict.kind == gv.GPU_MISSING
    entry = gv.l1_deferral_entry(verdict, gpu="cuda", runtime="podman",
                                 container="vco_local_models")
    assert entry is not None
    assert entry.condition_id == "local_models_gpu_unavailable"
    assert "podman exec vco_local_models /app/llama-server --list-devices" in entry.command_to_apply


def test_wrong_prefix_only_never_satisfies_a_cuda_row():
    output = f"Available devices:\n{LLVMPIPE}\n"
    assert _names(output) == ["Vulkan0"]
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


# ── L2: the doctor's test load (owner ruling 2026-12-16) ────────────────────

#: The registry's smallest row file a test models_dir holds (any registered
#: file works; the test picks by the registry's own sizes).
SMALL_FILE = "Qwen3.5-0.8B-Q4_K_M.gguf"


class FakeProc:
    """A Popen stand-in: yields *lines*; with ``block`` it then waits until it
    is killed (a server that keeps running). Records terminate/kill."""

    def __init__(self, lines, *, block=False, pid=7001):
        self._lines = list(lines)
        self._block = block
        self._stopped = threading.Event()
        self.pid = pid
        self.terminated = self.killed = False
        self._exhausted = False
        self.stdout = self._stream()

    def _stream(self):
        for line in self._lines:
            if self._stopped.is_set():
                return
            yield line + "\n"
        if self._block:
            self._stopped.wait(5)
        self._exhausted = True

    def poll(self):
        if self._stopped.is_set() or (self._exhausted and not self._block):
            return 0
        return None

    def terminate(self):
        self.terminated = True
        self._stopped.set()

    def kill(self):
        self.killed = True
        self._stopped.set()

    def wait(self, timeout=None):
        if self._block and not self._stopped.wait(0.05):
            raise subprocess.TimeoutExpired("fake", timeout or 0)
        return 0


def _models_dir(tmp_path, *files):
    d = tmp_path / "local-models"
    d.mkdir(exist_ok=True)
    for name in files or (SMALL_FILE,):
        (d / name).write_bytes(b"GGUF")
    return d


def _container_test_load(tmp_path, lines, *, block=True, pid_line="vco-gpu-test-load pid 4242",
                         timeout_s: float = 60, models_dir=None):
    spawned, runs = [], []
    procs = []

    def spawn(argv):
        spawned.append(list(argv))
        proc = FakeProc(([pid_line] if pid_line else []) + list(lines), block=block)
        procs.append(proc)
        return proc

    def run(argv, **_kwargs):
        runs.append(list(argv))
        if procs:
            procs[-1]._stopped.set()  # the in-container group kill ends the exec client
        return _cp(argv)

    verdict = gv.probe_l2_test_load(
        "cuda", backend="container", runtime="podman", container="vco_local_models",
        models_dir=models_dir if models_dir is not None else _models_dir(tmp_path),
        spawn=spawn, run=run, which=lambda n: n, timeout_s=timeout_s)
    return verdict, spawned, runs, procs


def _never_targets_the_running_server(*argvs):
    for argv in argvs:
        joined = " ".join(argv)
        for verb in ("restart", "stop", "rm", "kill vco_local_models", "pause"):
            assert f"podman {verb}" not in joined and f" {verb} vco_local_models" not in joined
        if "-c" in argv and gv._CONTAINER_STOP in argv:
            assert argv[-1] != "1"


def test_test_load_flags_are_the_b13043_ones():
    args = gv.test_load_args("/models/x.gguf")
    assert args[:2] == ["-m", "/models/x.gguf"]
    for flag, value in (("--n-gpu-layers", "99"), ("--verbosity", "4"), ("--fit", "off"),
                        ("--port", "0"), ("--host", "127.0.0.1")):
        assert args[args.index(flag) + 1] == value


def test_real_cuda_test_load_passes_and_stops_only_its_own_process(tmp_path):
    verdict, spawned, runs, procs = _container_test_load(tmp_path, TEST_LOAD_CUDA.splitlines())
    assert verdict.kind == gv.GPU_OK
    assert verdict.evidence == "offloaded 25/25 layers to GPU"
    assert gv.l2_deferral_entry(verdict) is None
    (argv,) = spawned
    assert argv[:5] == ["podman", "exec", "vco_local_models", "/bin/sh", "-c"]
    assert argv[argv.index("-m") + 1] == f"/models/{SMALL_FILE}"
    # The stop targets the test load's own process group (pid 4242), never
    # pid 1 (the running server), and nothing restarts or stops the container.
    assert runs == [["podman", "exec", "vco_local_models", "/bin/sh", "-c", gv._CONTAINER_STOP,
                     "vco-gpu-test-load-stop", "4242"]]
    _never_targets_the_running_server(argv, *runs)
    assert procs[0].poll() is not None


def test_real_zero_layer_line_emits_not_offloading(tmp_path):
    verdict, _spawned, runs, _procs = _container_test_load(tmp_path, TEST_LOAD_NGL0.splitlines())
    assert verdict.kind == gv.GPU_NOT_OFFLOADING
    assert verdict.evidence == "offloaded 0/25 layers to GPU"
    entry = gv.l2_deferral_entry(verdict, gpu="cuda")
    assert entry is not None and entry.condition_id == "local_models_gpu_not_offloading"
    assert entry.command_to_apply == "vco doctor"
    assert runs and runs[0][-1] == "4242"


def test_real_no_device_load_has_no_line_and_is_unknown_at_once(tmp_path):
    # b13043 without a usable GPU prints NO offload line; the load finishing
    # ("model loaded") ends the read at once — UNKNOWN, never a failure.
    verdict, _spawned, runs, _procs = _container_test_load(
        tmp_path, TEST_LOAD_NO_DEVICE.splitlines(), timeout_s=60)
    assert verdict.kind == gv.GPU_UNKNOWN
    assert "no usable GPU found" in verdict.detail
    assert gv.l2_deferral_entry(verdict) is None
    assert runs and runs[0][-1] == "4242"


def test_a_load_failure_is_unknown(tmp_path):
    fail = "0.00.170.814 E srv    load_model: failed to load model, '/models/x.gguf'"
    verdict, *_ = _container_test_load(tmp_path, [fail], block=False)
    assert verdict.kind == gv.GPU_UNKNOWN and "did not load" in verdict.detail


def test_timeout_stops_the_test_load_and_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(gv, "_TEST_LOAD_MIN_S", 0)
    verdict, _spawned, runs, procs = _container_test_load(
        tmp_path, ["0.00.1 I load_tensors: loading model tensors"], timeout_s=0.3)
    assert verdict.kind == gv.GPU_UNKNOWN and "no offload line within" in verdict.detail
    assert [r[-1] for r in runs] == ["4242"]  # its own group was stopped
    assert procs[0].poll() is not None


def test_native_timeout_kills_the_child_it_spawned(tmp_path, monkeypatch):
    monkeypatch.setattr(gv, "_TEST_LOAD_MIN_S", 0)
    procs, runs = [], []

    def spawn(argv):
        procs.append(FakeProc(["loading"], block=True))
        return procs[-1]

    verdict = gv.probe_l2_test_load(
        "vulkan", backend="native", exe="/rt/llama-server", models_dir=_models_dir(tmp_path),
        spawn=spawn, run=lambda argv, **_kw: runs.append(argv), timeout_s=0.3)
    assert verdict.kind == gv.GPU_UNKNOWN
    assert procs[0].terminated
    assert runs == []  # natively nothing but its own process is signalled


def test_native_test_load_uses_the_placed_binary_and_host_paths(tmp_path):
    spawned = []
    models = _models_dir(tmp_path)

    def spawn(argv):
        spawned.append(list(argv))
        return FakeProc(TEST_LOAD_CUDA.splitlines(), block=True)

    verdict = gv.probe_l2_test_load("cuda", backend="native", exe="/rt/llama-server",
                                    models_dir=models, spawn=spawn)
    assert verdict.kind == gv.GPU_OK
    assert spawned[0][0] == "/rt/llama-server"
    assert spawned[0][2] == str(models / SMALL_FILE)


def test_a_pid_line_of_1_is_never_signalled(tmp_path):
    verdict, _spawned, runs, procs = _container_test_load(
        tmp_path, TEST_LOAD_CUDA.splitlines(), pid_line="vco-gpu-test-load pid 1")
    assert verdict.kind == gv.GPU_OK
    assert runs == []
    assert procs[0].killed  # only the local exec client is ended


def test_cpu_row_spawns_no_test_load(tmp_path):
    verdict = gv.probe_l2_test_load("cpu", models_dir=_models_dir(tmp_path),
                                    spawn=lambda argv: pytest.fail("spawned on a CPU row"),
                                    run=lambda *a, **k: pytest.fail("ran on a CPU row"))
    assert verdict.kind == gv.GPU_SKIP


def test_no_model_file_is_unknown_and_spawns_nothing(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    for models_dir in (empty, None):
        verdict = gv.probe_l2_test_load("cuda", models_dir=models_dir,
                                        spawn=lambda argv: pytest.fail("spawned without a model"))
        assert verdict.kind == gv.GPU_UNKNOWN
        assert gv.l2_deferral_entry(verdict) is None


def test_the_smallest_present_loadable_model_is_picked(tmp_path):
    spec = lambda name, size, ok=True: SimpleNamespace(  # noqa: E731
        file=name, size_bytes=size, loads_on_pinned_build=ok, served_as=name)
    specs = [spec("big.gguf", 900), spec("tiny-broken.gguf", 10, ok=False),
             spec("small.gguf", 100), spec("absent.gguf", 1)]
    d = _models_dir(tmp_path, "big.gguf", "tiny-broken.gguf", "small.gguf")
    assert gv.smallest_present_model(d, specs).file == "small.gguf"
    # The real registry: of two present embedders the smaller file wins.
    d2 = tmp_path / "real"
    d2.mkdir()
    for name in ("qwen3-embedding-0.6b.gguf", "jina-embeddings-v2-base-code.gguf"):
        (d2 / name).write_bytes(b"")
    assert gv.smallest_present_model(d2).file == "jina-embeddings-v2-base-code.gguf"


def test_the_doctor_bound_leaves_no_room_so_nothing_is_spawned(tmp_path):
    import time as _time

    from vco_lib import probe_bound

    with probe_bound.bounded(_time.monotonic() + 5, threading.Event()):
        verdict = gv.probe_l2_test_load("cuda", models_dir=_models_dir(tmp_path),
                                        spawn=lambda argv: pytest.fail("spawned past the bound"))
    assert verdict.kind == gv.GPU_UNKNOWN and "not run" in verdict.detail


def test_verify_gpu_skips_l2_after_an_l1_with_no_device(tmp_path):
    verdicts = gv.verify_gpu({"gpu": "cuda", "backend": "container", "models_dir": str(_models_dir(tmp_path))},
                             include_l0=False, include_l2=True, run=lambda argv, **_k: _cp(argv, out=NO_DEVICES),
                             which=lambda n: n, spawn=lambda argv: pytest.fail("test load after L1 missing"))
    assert [(v.layer, v.kind) for v in verdicts] == [("L1", gv.GPU_MISSING), ("L2", gv.GPU_UNKNOWN)]


def test_real_test_load_on_the_pinned_image_is_documented():
    readme = (FIXTURES / "README.md").read_text(encoding="utf-8")
    for name in ("test_load_cuda.txt", "test_load_ngl0.txt", "test_load_no_device.txt"):
        assert name in readme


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


def test_session_unknown_neither_emits_nor_resolves_and_replaces_a_stale_cache(tmp_path):
    """A check that could not tell leaves the ledger alone (emit nothing,
    resolve nothing) but DOES replace the cached verdict with its own
    ``unknown``. Keeping the prior verdict there (the first PN-6 rule) left a
    stale ``missing`` warning — or a stale ``ok`` — on the Services page for
    as long as the check kept failing (Kimi review 2026-12-16); the page
    renders ``unknown`` as no pill."""
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"kind": gv.GPU_MISSING, "detail": "stale"}), encoding="utf-8")
    emitted, resolved = [], []
    verdict = gv.session({"gpu": "cuda", "backend": "native", "exe": "/rt/llama-server"},
                         run=lambda argv, **_kw: _cp(argv, out="garbage"), state_path=cache,
                         platform_name="Darwin", emit=emitted.append, resolve=resolved.append)
    assert verdict.kind == gv.GPU_UNKNOWN
    assert emitted == [] and resolved == []
    payload = json.loads(cache.read_text(encoding="utf-8"))
    assert payload["kind"] == gv.GPU_UNKNOWN and payload["time"]


def test_session_unknown_overwrites_an_ok_verdict_too(tmp_path):
    """The stale-pill fix is not only for warnings: an ``ok`` of an earlier
    session must not outlive a check that could not confirm it."""
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"kind": gv.GPU_OK}), encoding="utf-8")
    gv.session({"gpu": "cuda", "backend": "native", "exe": "/rt/llama-server"},
               run=lambda argv, **_kw: _cp(argv, out="garbage"), state_path=cache,
               platform_name="Darwin")
    assert json.loads(cache.read_text(encoding="utf-8"))["kind"] == gv.GPU_UNKNOWN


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
    from vco_lib import service_endpoints as se

    endpoint = se.EndpointRow("local_models", "vco_managed", 11435, "install_probe", backend="native")
    monkeypatch.setattr(se, "load_rows", lambda *_args: {"local_models": endpoint})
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


def _install_root(tmp_path: Path) -> Path:
    (tmp_path / "vco_lib").mkdir(exist_ok=True)
    (tmp_path / "vco_lib" / "__init__.py").write_text("")
    return tmp_path


def _doctor_findings(tmp_path, row, *, devices=CUDA_DEVICES, load=TEST_LOAD_CUDA, calls=None,
                     spawned=None, test_load=True):
    from vco_lib import doctor

    calls = [] if calls is None else calls
    spawned = [] if spawned is None else spawned
    base_run = _container_run(calls, devices=devices)

    def run(argv, **kwargs):
        if gv._CONTAINER_STOP in argv:
            calls.append(list(argv))
            return _cp(argv)
        return base_run(argv, **kwargs)

    def spawn(argv):
        spawned.append(list(argv))
        return FakeProc(["vco-gpu-test-load pid 4242", *load.splitlines()], block=False)

    row = {"models_dir": str(_models_dir(tmp_path)), **row}
    res = doctor.DoctorResolvers(local_models_gpu=lambda *, test_load: doctor_infra.default_local_models_gpu(
        test_load=test_load, row=row, runtime="podman", run=run, which=lambda n: n,
        spawn=spawn, platform_name="Linux"))
    ctx = {doctor.CTX_GPU_TEST_LOAD: True} if test_load else {}
    return doctor_infra.probe_local_models_gpu(_install_root(tmp_path), res, ctx)


def _report(tmp_path, findings):
    from vco_lib import doctor

    return doctor.DoctorReport(folder=tmp_path, scope=doctor.SCOPE_FULL, findings=findings)


def test_vco_doctor_runs_l0_l1_and_the_l2_test_load(tmp_path):
    calls, spawned = [], []
    findings = _doctor_findings(tmp_path, {"backend": "container", "container_name": "vco_local_models"},
                                calls=calls, spawned=spawned)
    assert [(f.probe, f.status) for f in findings] == [
        ("local_models_gpu_l0", "ok"), ("local_models_gpu_l1", "ok"), ("local_models_gpu_l2", "ok"),
    ]
    assert [f.condition_id for f in findings] == [
        "compose_gpu_device_missing", "local_models_gpu_unavailable", "local_models_gpu_not_offloading",
    ]
    assert len(spawned) == 1 and "--verbosity" in spawned[0]
    assert not any("logs" in call for call in calls)  # the running server's log is never read


def test_without_the_on_demand_flag_the_doctor_runs_no_test_load(tmp_path):
    # install's doctor phase (and any caller but `vco doctor`): L0 + L1 only.
    spawned = []
    findings = _doctor_findings(tmp_path, {"gpu": "cuda", "backend": "container"},
                                spawned=spawned, test_load=False)
    assert [f.probe for f in findings] == ["local_models_gpu_l0", "local_models_gpu_l1"]
    assert spawned == []


def test_doctor_emits_only_the_l2_row_it_owns(tmp_path):
    from vco_lib import doctor

    findings = _doctor_findings(
        tmp_path, {"gpu": "cuda", "backend": "container", "container_name": "vco_local_models"},
        load=TEST_LOAD_NGL0)
    assert [f.status for f in findings] == ["ok", "ok", "problem"]
    entries = doctor.deferral_entries_for(_report(tmp_path, findings))
    assert [e.condition_id for e in entries] == ["local_models_gpu_not_offloading"]
    assert "offloaded 0/25 layers to GPU" in entries[0].detected


def test_doctor_reports_l1_without_re_emitting_it_and_runs_no_l2(tmp_path):
    from vco_lib import doctor

    spawned = []
    findings = _doctor_findings(
        tmp_path, {"gpu": "cuda", "backend": "container", "container_name": "vco_local_models"},
        devices=NO_DEVICES, spawned=spawned)
    assert [f.status for f in findings] == ["ok", "problem", "unknown"]
    assert "podman exec vco_local_models" in findings[1].command
    # L1's row belongs to the session check / install: reported, not re-emitted.
    assert doctor.deferral_entries_for(_report(tmp_path, findings)) == []
    assert spawned == []


def test_doctor_resolves_the_l2_row_when_l2_is_ok(tmp_path):
    from vco_lib import doctor

    findings = _doctor_findings(tmp_path, {"gpu": "cuda", "backend": "container"})
    assert doctor.healthy_condition_ids(_report(tmp_path, findings)) == [
        "local_models_gpu_not_offloading"]


def test_an_unknown_test_load_neither_emits_nor_resolves(tmp_path):
    from vco_lib import doctor

    findings = _doctor_findings(tmp_path, {"gpu": "cuda", "backend": "container"},
                                load=TEST_LOAD_NO_DEVICE)
    assert findings[-1].status == "unknown"
    report = _report(tmp_path, findings)
    assert doctor.deferral_entries_for(report) == []
    assert "local_models_gpu_not_offloading" not in doctor.healthy_condition_ids(report)


def _doctor_args(**kw) -> argparse.Namespace:
    from vco_lib import doctor

    parser = argparse.ArgumentParser()
    doctor.add_arguments(parser)
    args = parser.parse_args([])
    for key, value in kw.items():
        setattr(args, key, value)
    return args


def test_the_vco_doctor_cli_is_the_caller_that_asks_for_the_test_load(tmp_path, monkeypatch):
    from vco_lib import doctor

    seen = []

    def fake_run_and_report(folder, **kwargs):
        seen.append(kwargs.get("context"))
        return doctor.DoctorReport(folder=folder, scope=doctor.SCOPE_FULL)

    def fake_run_doctor(folder, *, scope, context=None, **_kw):
        seen.append(context)
        return doctor.DoctorReport(folder=folder, scope=scope)

    monkeypatch.setattr(doctor, "run_and_report", fake_run_and_report)
    monkeypatch.setattr(doctor, "run_doctor", fake_run_doctor)
    monkeypatch.setattr(doctor, "supply_missing_install_context", lambda *_a: None)
    monkeypatch.setattr(doctor, "emit_findings", lambda *_a, **_k: [])
    doctor.run_from_args(_doctor_args(folder=tmp_path, emit=False))
    doctor.run_from_args(_doctor_args(folder=tmp_path, json=True, emit=False))
    assert [bool(c and c.get(doctor.CTX_GPU_TEST_LOAD)) for c in seen] == [True, True]


def test_install_doctor_phase_does_not_ask_for_the_test_load(monkeypatch, tmp_path):
    import install

    from vco_lib import doctor

    seen = []
    monkeypatch.setattr(doctor, "run_and_report",
                        lambda folder, **kw: seen.append(kw.get("context")) or
                        doctor.DoctorReport(folder=folder, scope=doctor.SCOPE_FULL))
    monkeypatch.setattr(install, "_bootstrap_build_envelope", lambda _folder: {})
    install._run_doctor_phase(install.DeferralReport(), tmp_path, args=argparse.Namespace())
    assert len(seen) == 1 and doctor.CTX_GPU_TEST_LOAD not in (seen[0] or {})


def test_doctor_probe_is_install_root_only(tmp_path):
    from vco_lib import doctor

    res = doctor.DoctorResolvers(local_models_gpu=lambda **_kw: pytest.fail("probed a non-root folder"))
    assert doctor_infra.probe_local_models_gpu(tmp_path, res, {doctor.CTX_GPU_TEST_LOAD: True}) == []


def test_doctor_registers_the_probe_full_only():
    from vco_lib import doctor

    fn, scopes = doctor.PROBES["local_models_gpu"]
    assert fn is doctor.probe_local_models_gpu
    assert scopes == (doctor.SCOPE_FULL,)


def test_the_gpu_compose_recipe_uses_the_platform_formatter():
    from unittest import mock

    with mock.patch("vco_lib.compose_env.manual_compose_command", return_value="FORMATTED") as formatter:
        recipe = gv._recipe("podman", "vco_local_models", "nvidia", Path("/infra"), "rerun")
    assert formatter.call_count == 1
    assert "FORMATTED" in recipe


def test_new_deferral_ids_are_registered_action_required():
    from vco_lib import deferral_registry as dr

    for cid in ("local_models_runtime_missing", "local_models_gpu_unavailable",
                "local_models_gpu_not_offloading", "local_models_native_unsupervised"):
        assert dr.matches_registered_pattern(cid)
        assert dr.disposition_for(cid) == "action_required"


# ── PN-3/PN-4 fix round (Kimi review 2026-12-16) ────────────────────────────

#: Software Vulkan implementations: Mesa's llvmpipe (the shape PN-4's fixture
#: above already used), Mesa lavapipe's own device name, and Google's
#: SwiftShader. Each is a CPU rasterizer that registers as a Vulkan device.
SOFTWARE_VULKAN = (
    LLVMPIPE,
    "  Vulkan0: llvmpipe (LLVM 17.0.6, 256 bits) (32000 MiB, 31000 MiB free)",
    "  Vulkan0: lavapipe (LLVM 15.0.6, 256 bits) (1024 MiB, 512 MiB free)",
    "  Vulkan0: SwiftShader Device (Subzero) (1024 MiB, 1024 MiB free)",
)


@pytest.mark.parametrize("line", SOFTWARE_VULKAN)
def test_a_software_vulkan_device_never_satisfies_a_vulkan_row(line):
    output = "Available devices:\n" + line + "\n"
    verdict = gv.parse_l1(output, "vulkan")
    assert verdict.kind == gv.GPU_MISSING
    assert "software" in verdict.detail
    assert gv.l1_deferral_entry(verdict, gpu="vulkan") is not None


def test_a_hardware_vulkan_device_beside_llvmpipe_still_passes():
    output = ("Available devices:\n" + LLVMPIPE + "\n"
              "  Vulkan1: AMD Radeon RX 7900 XTX (RADV NAVI31) (24560 MiB, 24000 MiB free)\n")
    verdict = gv.parse_l1(output, "vulkan")
    assert verdict.kind == gv.GPU_OK and verdict.evidence == "Vulkan1"


def test_the_parser_keeps_each_devices_description():
    devices = gv.parse_device_list("Available devices:\n" + LLVMPIPE + "\n")
    assert devices == [gv.ListedDevice("Vulkan0", "llvmpipe (LLVM 15.0.6, 256 bits)")]
    assert devices is not None and gv.is_software_device(devices[0])


def test_a_device_list_from_a_failed_run_is_unknown():
    verdict = gv.parse_l1(CUDA_DEVICES, "cuda", returncode=1)
    assert verdict.kind == gv.GPU_UNKNOWN and "exit 1" in verdict.detail
    assert gv.l1_deferral_entry(verdict, gpu="cuda") is None


def test_session_cpu_skip_resolves_no_gpu_condition(tmp_path):
    # PN-3 records gpu=cpu after a GPU build listed no device and the CPU
    # build was placed; that CPU row's SKIP is no evidence the GPU works.
    resolved, emitted = [], []
    verdict = gv.session({"backend": "native", "gpu": "cpu", "exe": "/rt/llama-server"},
                         state_path=tmp_path / "c.json", platform_name="Windows",
                         run=lambda argv, **_kw: pytest.fail(f"spawned {argv}"),
                         emit=emitted.append, resolve=resolved.append)
    assert verdict.kind == gv.GPU_SKIP
    assert resolved == [] and emitted == []


def test_doctor_cpu_row_skip_resolves_nothing(tmp_path):
    from vco_lib import doctor

    findings = _doctor_findings(tmp_path, {"gpu": "cpu", "backend": "native", "exe": "/rt/llama-server"})
    assert [f.status for f in findings] == ["ok", "ok"]  # SKIP is not a problem to report…
    report = _report(tmp_path, findings)
    assert doctor.healthy_condition_ids(report) == []  # …and not evidence the GPU works
    assert doctor.deferral_entries_for(report) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_native_test_load_stop_ends_the_whole_process_group(tmp_path, monkeypatch):
    """A REAL child that started a descendant: stopping the test load must
    end both (the default spawn puts them in their own process group)."""
    monkeypatch.setattr(gv, "_TEST_LOAD_MIN_S", 0)
    pid_file = tmp_path / "descendant.pid"
    exe = tmp_path / "llama-server"
    exe.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > '{pid_file}'\necho loading\nwait\n",
                   encoding="utf-8")
    exe.chmod(0o755)
    verdict = gv.probe_l2_test_load("cuda", backend="native", exe=str(exe),
                                    models_dir=_models_dir(tmp_path), timeout_s=1.0)
    assert verdict.kind == gv.GPU_UNKNOWN
    descendant = int(pid_file.read_text(encoding="utf-8").strip())
    assert _gone(descendant), f"descendant {descendant} of the test load survived"


def _gone(pid: int, wait_s: float = 5.0) -> bool:
    import os
    import time

    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:  # a zombie awaiting its (re)parent's reap is already gone
            if Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].startswith("Z"):
                return True
        except (OSError, IndexError):
            pass
        time.sleep(0.05)
    try:
        os.kill(pid, 9)  # never leave the test's own sleeper behind
    except ProcessLookupError:
        pass
    return False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_a_child_in_our_own_group_is_never_group_signalled():
    """`stop_process_group` signals a group only when it provably is the
    child's OWN (started with a new session): a child sharing our group is
    stopped alone, so the caller's own group is never signalled."""
    from vco_lib import hook_supervisor as hs

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=child_env())
    try:
        assert hs._owned_group(proc) is None
        assert hs.stop_process_group(proc, grace_s=5) == ""
        assert proc.returncode is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("installed", [False, True])
def test_session_cli_writes_its_cache_only_on_an_installed_clone(tmp_path, monkeypatch, installed):
    """A bare checkout (no ``state/install/``, no ``.claude/state/``) records
    nothing: no verdict cache, so the session hook never grows a ``.claude/``
    there; an installed clone gets the cache the Services page reads."""
    if installed:
        (tmp_path / "state" / "install").mkdir(parents=True)
    seen = {}

    def fake_session(row, *, runtime, state_path, emit, resolve):
        seen["state_path"], seen["emit"] = state_path, emit
        if state_path is not None:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{}")
        return gv.GPUVerdict("ok", "fake")

    monkeypatch.setattr(gv, "session", fake_session)
    assert gv.main(["--session", "--install-root", str(tmp_path), "--runtime", "podman", "--json"]) == 0
    if installed:
        assert seen["state_path"] == gv.local_models_gpu_state_path(tmp_path)
        assert seen["emit"] is not None
        assert (tmp_path / gv.GPU_STATE_REL).is_file()
    else:
        assert seen["state_path"] is None and seen["emit"] is None
        assert not (tmp_path / ".claude").exists()


def test_macos_b13043_device_list_with_an_accelerator_row_is_a_metal_ok() -> None:
    """Real ``llama-server --list-devices`` output of b13043 on a hosted macOS
    runner (v0.2.111 native CI, macos-15): an accelerator row is listed beside
    the Metal device and must not turn the L1 verdict away from OK."""
    from vco_lib import gpu_verify  # noqa: PLC0415

    text = (
        "Available devices:\n"
        "  MTL0: Apple Paravirtual device (4778 MiB, 4778 MiB free)\n"
        "  BLAS: Accelerate (0 MiB, 0 MiB free)\n"
    )
    devices = gpu_verify.parse_device_list(text)
    assert [d.name for d in devices or []] == ["MTL0", "BLAS"]
    verdict = gpu_verify.l1_verdict(devices, "metal")
    assert verdict.kind == gpu_verify.GPU_OK, verdict
    assert "MTL0" in verdict.evidence and "BLAS" not in verdict.evidence
