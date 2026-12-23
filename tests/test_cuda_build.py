# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The CUDA build of code_embed and the RL reranker follows the GPU (v0.2.112).

CUDA 12.6 PyTorch has no kernels for an RTX 50 card and CUDA 12.8 PyTorch has
none for Maxwell / Pascal / Volta, so ``vco_lib.cuda_build`` picks: compute
capability 10.0 and above gets 12.8, everything else (unknown included) the
12.6 build VCO always shipped. No GPU, engine or network here: ``nvidia-smi``
is a fake.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from vco_lib import (
    code_embed_image,
    compose_env,
    compose_image_prepull,
    cuda_build,
    gpu_device,
    install_embed_concurrency,
    install_env,
)
from vco_lib.cuda_build import CU126, CU128

ROOT = Path(__file__).resolve().parent.parent
SERVICE = ROOT / "claude_mcp_servers" / "code_embedding_service"
RL_DOCKERFILE = ROOT / "claude_mcp_servers" / "rl_reranker" / "Dockerfile"
KEY = "CODE_EMBED_DOCKERFILE"


# ─── the decision ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("cap,build", [
    ("5.2", CU126), ("7.5", CU126), ("8.9", CU126), ("9.0", CU126),
    ("10.0", CU128), ("12.0", CU128), (" 12.0 ", CU128),
    (None, CU126), ("", CU126), ("[N/A]", CU126), ("12", CU126), ("99.x", CU126),
])
def test_the_build_for_a_compute_capability(cap, build):
    assert cuda_build.build_for_compute_cap(cap) == build


def _nvidia_smi(monkeypatch, cards, *, knows_compute_cap=True):
    """``cards``: ``(name, MiB, bus, compute_cap)``; ``None`` = no tool."""
    def probe(cmd, timeout=10):
        if cmd[0] != "nvidia-smi" or cards is None:
            return None
        if "compute_cap" in cmd[1]:
            if not knows_compute_cap:
                return None
            return "".join(f"00000000:{bus}, {cap}\n" for _n, _m, bus, cap in cards)
        return "".join(f"{i}, {n}, {m}, 00000000:{bus}\n"
                       for i, (n, m, bus, _c) in enumerate(cards))

    monkeypatch.setattr(gpu_device, "_run_probe", probe)


RTX_4070 = ("NVIDIA GeForce RTX 4070", 12282, "01:00.0", "8.9")
RTX_5060 = ("NVIDIA GeForce RTX 5060 Ti", 16311, "02:00.0", "12.0")
RTX_3090 = ("NVIDIA GeForce RTX 3090", 24576, "03:00.0", "8.6")


@pytest.mark.parametrize("cards,build,cap", [
    ([RTX_4070], CU126, "8.9"),
    ([RTX_5060], CU128, "12.0"),
    # Two generations in one machine: the card select_gpu_device picks counts.
    ([RTX_4070, RTX_5060], CU128, "12.0"),
    ([RTX_5060, RTX_3090], CU126, "8.6"),
])
def test_the_selected_card_decides(monkeypatch, cards, build, cap):
    _nvidia_smi(monkeypatch, cards)
    answer = cuda_build.detect()
    assert (answer.build, answer.known, answer.compute_cap) == (build, True, cap)
    assert cuda_build.detect_known_build() == build


@pytest.mark.parametrize("cards,knows", [
    (None, True), ([], True), ([RTX_5060], False), ([(*RTX_5060[:3], "[N/A]")], True),
])
def test_an_unreadable_gpu_is_the_default_and_says_so(monkeypatch, cards, knows):
    _nvidia_smi(monkeypatch, cards, knows_compute_cap=knows)
    answer = cuda_build.detect()
    assert (answer.build, answer.known) == (CU126, False)
    assert cuda_build.detect_known_build() is None


def test_a_probe_that_raises_is_unknown(monkeypatch):
    def boom():
        raise RuntimeError("driver")

    monkeypatch.setattr(gpu_device, "enumerate_gpus", boom)
    assert cuda_build.detect() == cuda_build.CudaBuild(CU126, False)


def test_the_cli_prints_what_the_launcher_parses(monkeypatch, capsys):
    """MUST MATCH ``services/cuda_build.rs::CudaBuild`` (``build``, ``known``)."""
    _nvidia_smi(monkeypatch, [RTX_5060])
    assert cuda_build._main(["--json"]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert (reply["build"], reply["known"]) == ("cu128", True)


def test_install_stamps_the_build_on_nvidia_only(monkeypatch):
    _nvidia_smi(monkeypatch, [RTX_5060])

    class Host:
        vram_gb, ram_gb, has_gpu, gpu_vendor = 16.0, 32.0, True, "nvidia"

    cfg: dict = {}
    install_embed_concurrency.finalize_embed_config_for_host(cfg, Host())
    assert cfg["cuda_build"] == CU128
    Host.gpu_vendor = "amd"
    cfg = {}
    install_embed_concurrency.finalize_embed_config_for_host(cfg, Host())
    assert "cuda_build" not in cfg


# ─── infrastructure/.env ────────────────────────────────────────────────────


def _cfg(build):
    return {"code_backend": "gpu", "gpu_vendor": "nvidia", "cuda_build": build}


@pytest.mark.parametrize("line,build,after", [
    # a new install
    (None, CU126, "Dockerfile.cuda"),
    (None, CU128, "Dockerfile.cuda128"),
    (None, None, "Dockerfile.cuda"),
    # an RTX 50 install from before the second build; an RTX 40 one stays
    ("Dockerfile.cuda", CU128, "Dockerfile.cuda128"),
    ("Dockerfile.cuda", CU126, "Dockerfile.cuda"),
    # the GPU was replaced by an older one
    ("Dockerfile.cuda128", CU126, "Dockerfile.cuda"),
    # one unreadable probe does not undo an earlier answer
    ("Dockerfile.cuda128", None, "Dockerfile.cuda128"),
    # the user's own choice
    ("Dockerfile", CU128, "Dockerfile"),
    ("Dockerfile.mine", CU126, "Dockerfile.mine"),
])
def test_the_env_line_after_an_update(monkeypatch, tmp_path, line, build, after):
    monkeypatch.delenv(KEY, raising=False)
    env = tmp_path / ".env"
    if line is not None:
        env.write_text(f"KEEP=1\n{KEY}={line}\n", encoding="utf-8")
    ok, msg = compose_env.write_infrastructure_env(tmp_path, _cfg(build))
    assert ok, msg
    lines = env.read_text(encoding="utf-8").splitlines()
    assert [ln for ln in lines if ln.startswith(KEY)] == [f"{KEY}={after}"]
    assert line is None or "KEEP=1" in lines


def test_an_exported_user_value_is_not_overridden(monkeypatch, tmp_path):
    monkeypatch.setenv(KEY, "Dockerfile.mine")
    assert KEY not in compose_env.compose_substitution_env(_cfg(CU128), infra_dir=tmp_path)
    # VCO's own value, exported by a sourced root .env, does not pin the build.
    monkeypatch.setenv(KEY, "Dockerfile.cuda")
    env = compose_env.compose_substitution_env(_cfg(CU128), infra_dir=tmp_path)
    assert env[KEY] == "Dockerfile.cuda128"


@pytest.mark.parametrize("build,name", [(CU128, "Dockerfile.cuda128"), (None, "Dockerfile.cuda")])
def test_a_new_root_env_names_the_same_dockerfile(build, name):
    tail = install_env.render_install_env_tail(
        {**_cfg(build), "text_model": "t", "text_dims": 1, "code_model": "c", "code_dims": 1},
        weaviate_grpc_port="1", code_embed_port="2", telemetry_enabled=False)
    assert f"{KEY}={name}\n" in tail


# ─── the rebuild after a GPU change ─────────────────────────────────────────


@pytest.mark.parametrize("served,expected,verdict", [
    ("cu126", CU126, code_embed_image.CURRENT),
    ("cu126", CU128, code_embed_image.STALE),
    ("cu128", CU126, code_embed_image.STALE),
    (None, CU126, code_embed_image.STALE),       # the CPU image on an NVIDIA host
    ("cu126", None, code_embed_image.CURRENT),   # a user Dockerfile: nothing to compare
])
def test_the_running_build_is_compared_with_the_gpu(served, expected, verdict):
    health = {"status": "ok", "source_sha": "a", "cuda_build": served}
    assert code_embed_image.served_state("a", health, expected).verdict == verdict


def test_the_installer_rebuilds_the_image_for_a_new_gpu(monkeypatch, tmp_path):
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setattr(code_embed_image, "checkout_source_sha", lambda _r: "a")
    monkeypatch.setattr(code_embed_image, "probe_health", lambda *_a, **_k: {
        "status": "ok", "source_sha": "a", "cuda_build": "cu126"})

    def plan(expected):
        return code_embed_image.plan_rebuild(
            decisions=None, has_gpu=True, force_separate=False, install_root=tmp_path, url="u",
            services_to_start=[], services_to_recreate=[], adopt_action="adopt",
            managed_probe="m", embed_config=_cfg(expected))

    assert plan(CU128).build and plan(CU128).recreate == ("code_embed",)
    assert not plan(CU126).build


def test_without_an_explicit_build_the_env_file_decides(monkeypatch, tmp_path):
    """The doctor and the session hook compare with what compose would build."""
    monkeypatch.delenv(KEY, raising=False)
    (tmp_path / "infrastructure").mkdir()
    (tmp_path / "infrastructure" / ".env").write_text(f"{KEY}=Dockerfile.cuda128\n")
    health = {"status": "ok", "source_sha": "a", "cuda_build": "cu126"}
    state = code_embed_image.image_state(tmp_path, health=health, expected_sha="a")
    assert state.is_stale and "cu128" in state.summary


def test_the_service_reports_its_build(monkeypatch):
    import asyncio

    from claude_mcp_servers.code_embedding_service import server

    monkeypatch.setenv("VCO_CUDA_BUILD", "cu128")
    assert asyncio.run(server.health())["cuda_build"] == "cu128"
    monkeypatch.delenv("VCO_CUDA_BUILD")
    assert asyncio.run(server.health())["cuda_build"] is None


def test_the_disk_estimate_reads_the_next_dockerfile_only(monkeypatch):
    """Moving to the other base pulls it: the old one must not count as cached."""
    monkeypatch.setenv(KEY, "Dockerfile.cuda128")
    name = compose_image_prepull._next_dockerfile(SERVICE)
    bases = compose_image_prepull.dockerfile_bases(SERVICE, name)
    assert len(bases) == 1 and "cuda12.8" in bases[0]


# ─── the Dockerfiles ────────────────────────────────────────────────────────


def _instructions(name: str) -> list[str]:
    text = (SERVICE / name).read_text(encoding="utf-8").replace("\\\n", " ")
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


def test_the_two_code_embed_builds_differ_only_where_they_must():
    old, new = _instructions("Dockerfile.cuda"), _instructions("Dockerfile.cuda128")
    assert old[0] == "FROM docker.io/pytorch/pytorch:2.6.0-cuda12.6-cudnn9-runtime"
    assert "-cuda12.8-" in new[0]
    assert "ENV VCO_CUDA_BUILD=cu126" in old and "ENV VCO_CUDA_BUILD=cu128" in new
    same = [ln.replace(" --break-system-packages", "").replace("=cu128", "=cu126") for ln in new[1:]]
    assert same == old[1:]


def test_every_build_has_a_dockerfile():
    for name in cuda_build.CODE_EMBED_DOCKERFILES.values():
        assert (SERVICE / name).is_file()


def _rl_install_step(*, variant: str, cuda_build_arg: str):
    """Run the reranker Dockerfile's per-variant RUN with a recording pip."""
    text = RL_DOCKERFILE.read_text(encoding="utf-8")
    body = re.search(r'^RUN (if \[ "\$VARIANT" = "cpu" \].*?\n    fi)$', text, re.S | re.M)
    assert body is not None
    done = subprocess.run(
        ["sh", "-c", 'pip() { echo "$*"; }\n' + body.group(1)],
        env={**os.environ, "VARIANT": variant, "CUDA_BUILD": cuda_build_arg},
        capture_output=True, text=True)
    return done, done.stdout.splitlines()


_needs_sh = pytest.mark.skipif(shutil.which("sh") is None, reason="no sh to run the step with")


@_needs_sh
def test_both_reranker_cuda_builds_install_the_same_things():
    runs = {}
    for build in cuda_build.CODE_EMBED_DOCKERFILES:
        done, runs[build] = _rl_install_step(variant="cuda", cuda_build_arg=build)
        assert done.returncode == 0, done.stderr
        assert f"https://download.pytorch.org/whl/{build} torch==2.11.0+{build}" in runs[build][0]
        assert "-r /build/requirements.txt" in runs[build][1]
    assert [ln.replace(CU128, CU126) for ln in runs[CU128]] == runs[CU126]


@_needs_sh
def test_an_unknown_reranker_cuda_build_stops_the_build():
    done, pip = _rl_install_step(variant="cuda", cuda_build_arg="cu999")
    assert done.returncode != 0 and "cu999" in done.stderr and pip == []


def test_the_reranker_default_is_the_build_it_always_had():
    text = RL_DOCKERFILE.read_text(encoding="utf-8")
    assert "\nARG CUDA_BUILD=cu126\n" in text
    # Re-declared after FROM, or the stage reads it as empty.
    assert "ARG CUDA_BUILD\n" in text.split("AS builder", 1)[1].split("RUN if", 1)[0]
